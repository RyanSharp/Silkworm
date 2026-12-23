"""Land a task's branch on the project's base, or explain why it did not.

Everything here is evidence rather than judgement. A branch lands only when it
has been shown to work *after* being brought up to date -- not when it worked
alone, and not when an agent believes it is fine.

The order matters, and each step exists because of something that actually
happened:

  rebase   -- eight branches accumulated off one base, so "it passed on my
              branch" says nothing about whether it passes on today's main.
  retest   -- two agents once implemented the same fix independently. Each
              passed alone. Only running the suite after combining them could
              have caught that.
  ci       -- for a project with `ci_gate`, push the rebased commit as
              silkworm/<task id> and wait for its GitHub workflows (ci.py).
              Cadence's ran on a different runner only after main had been
              pushed, and three kinds of red reached main that way.
  recheck  -- the base must still be on the commit the branch was rebased
              onto, or the thing that passed is not the thing being merged.
  merge    -- fast-forward only, so history stays linear and the merge itself
              cannot introduce a resolution nobody reviewed.
  retest   -- again, on the base, because a fast-forward can still break a
              repository whose tests depend on files outside the diff.
  revert   -- if that fails, put the base back exactly where it was. A broken
              main is much worse than an unlanded branch.
  publish  -- if the project asks for it, push the base, so origin and the
              local branch cannot drift apart. A refused push leaves the
              landing where it is and says so: the work is proven by this
              point, and being ahead of origin is no longer fatal.

It refuses rather than guesses: a dirty checkout, a conflicting rebase or a
missing test command all stop the landing and hand it back with a reason.
"""

import contextlib
import functools
import logging
import subprocess
import time
from pathlib import Path

import branches
import ci
import verify
import worktrees

log = logging.getLogger("silkworm.merge")


def _git(cwd, *args, timeout: int = 300):
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True,
                          text=True, timeout=timeout)


#: A landing whose tests fail only where the base fails them too, with no
#: change on it: held until the base passes, not refused. See basered.py.
BASE_FAILING = "base-failing"

#: A landing whose suite passed in its worktree and then failed in the
#: project's own checkout on the identical commit -- and fails the same tests
#: there with the branch taken back out. The failure is the checkout's
#: (untracked or live files, .env, data/), not the change's: held until the
#: checkout passes, not refused. See basered.py's checkout section.
CHECKOUT_FAILING = "checkout-failing"

#: Not tried: the task's own work lands only on your approval (roles.awaits_owner,
#: or bot.live_gate: its branch changes live configuration or live order code),
#: and this landing was the project's auto-merge, not you.
OWNER_APPROVAL = "owner-approval"

#: Refused before any git work: the branch carries another task's commits, and
#: that task has not earned a landing of its own (bot.stacked_refusal).
STACKED = "stacked"

#: Not refused but held: the only reason was a carried task that is still
#: queued, running or under review. The landing is kept -- approved, if it was
#: -- and goes again by itself, rebased onto the base, once that task lands
#: (bot.release_held_stacked). Nothing for a person to do meanwhile.
STACKED_HELD = "stacked-held"

#: A landing that broke the base and whose reset back then failed: the base
#: is left on the merged, failing tree. Needs a person, never a hold.
RESET_FAILED = "reset-failed"


def _fail(stage: str, detail: str) -> dict:
    return {"landed": False, "stage": stage, "detail": detail.strip()[-600:]}


def _tests_failed(stage: str, why: str, result: dict) -> dict:
    """A refusal over a failing suite, leading with which checks failed.

    The tail alone named nothing: the output is stdout then stderr, so its last
    600 characters were the suite's own logging. Seven landings were refused
    at tests-after-merge on that and not one record said which test. The
    failures are read off the whole output -- verify.run does it before
    trimming, a caller's own run_tests may not -- and the tail follows, for a
    run that failed without naming a check (a launch failure, a timeout).
    """
    output = str(result.get("output", ""))
    # By name, every one, for comparing with the base's (basered.py). From the
    # run's own list where it has one: that was read off the whole output.
    failed = list(result.get("failed") or verify.failed_tests(output))
    if result.get("timed_out"):
        # Say it hung before anything else: both details below keep only the
        # end of the output, and its first line -- "did not finish within
        # Ns" -- would be cut, leaving a hang looking like a plain failure.
        head, _, rest = output.partition("\n")
        why = f"{why}: {head or verify.TIMED_OUT}"
        output = rest[-400:]
    named = (result.get("failures") or verify.failures(output)).strip()
    if not named:
        return {**_fail(stage, f"{why}:\n{output}"), "failed": failed}
    # Under 800 in all: summary() quotes the detail's last 800 characters, and
    # a longer one would lose its head -- the reason and the failures -- there.
    return {"landed": False, "stage": stage, "failed": failed,
            "detail": f"{why}:\n{named[:450]}\n--- output tail ---\n"
                      + output.strip()[-250:]}


def _named_failures(result: dict) -> list[str]:
    """The tests a run failed, by name; empty for a pass or an unnamed failure."""
    if not result or result.get("ok"):
        return []
    return list(result.get("failed")
                or verify.failed_tests(str(result.get("output", ""))))


def _checkout_owns(after_merge: dict, at_base: dict) -> bool:
    """Whether a post-merge failure is the checkout's rather than the branch's.

    True only when the checkout, put back to the base with no branch on it,
    still fails every test the merge failed, by name. A base that passes there
    -- or fails other tests, or fails without naming any, or could not be run
    at all -- leaves the failure where it was: on the branch.
    """
    if not at_base or not at_base.get("ran", True) or at_base.get("ok"):
        return False
    if verify.launch_failure(at_base):
        return False
    mine = set(_named_failures(after_merge))
    return bool(mine) and mine <= set(_named_failures(at_base))


def _checkout_detail(base_name: str, before: str, failed) -> str:
    shown = ", ".join(failed[:6]) + (f" and {len(failed) - 6} more"
                                     if len(failed) > 6 else "")
    return (f"{shown[:280]} failed in the {base_name!r} checkout after the fast-forward, "
            f"and fail there just the same at {before[:8]} with the branch taken "
            f"back out. The worktree's run of the identical tree passed, so the "
            f"failure belongs to the checkout -- its untracked or live files, "
            f".env, data/ -- not to this branch. Nothing was merged; it lands "
            f"again once the checkout passes.")


def _on_origin(repo, base_name: str) -> str:
    """What commit origin has the base on, or "" if it cannot be asked.

    Deliberately the remote itself rather than the remote-tracking ref: this is
    used to settle whether a push that reported failure actually took, and a
    stale `origin/main` is exactly what cannot answer that.
    """
    try:
        r = _git(repo, "ls-remote", "origin", f"refs/heads/{base_name}",
                 timeout=120)
    except (subprocess.TimeoutExpired, OSError):
        # Any failure to ask is the same answer: origin cannot confirm it.
        # Raising instead would be worse than useless here -- see the note on
        # the push, which is the only caller.
        return ""
    out = r.stdout.split() if r.returncode == 0 else []
    return out[0].strip() if out else ""


def _touches_held(repo, before: str, branch: str, held) -> list[str]:
    """Which of the base's locally-regenerated files the landing would change."""
    if not held:
        return []
    # --no-renames: a rename is listed as its new path alone, which would let
    # a branch moving a held file away slip past this.
    r = _git(repo, "diff", "--name-only", "--no-renames", "-z", before, branch)
    touched = {p for p in r.stdout.split("\0") if p}
    return sorted(p for p in held if p in touched)


def _refuse_held(base_name: str, paths) -> dict:
    return _fail("base-generated",
                 f"the change modifies {', '.join(paths)}, which the {base_name!r} "
                 f"checkout holds regenerated by a local build. Fast-forwarding "
                 f"would overwrite those local copies, so nothing was merged. "
                 f"Rebuild or restore them yourself in the checkout, then land again.")


def _dirty(repo, generated) -> dict | None:
    """A base-dirty refusal if the checkout has uncommitted tracked work."""
    dirty = worktrees.changes(repo, generated=generated, untracked="no")
    if dirty is None:
        return _fail("base-dirty",
                     "git could not say whether the checkout has uncommitted "
                     "changes, so nothing was merged")
    if dirty:
        shown = ", ".join(dirty[:6]) + (f" and {len(dirty) - 6} more"
                                        if len(dirty) > 6 else "")
        return _fail("base-dirty",
                     f"the checkout has uncommitted changes ({shown}), so "
                     "nothing was merged")
    return None


def _cleans_ci_branch(fn):
    """Delete the CI gate's pushed branch from origin once a landing is over.

    It would read as unmerged work there for ever. A timeout keeps it, so
    landing again resumes waiting on the runs it already started; so does a
    delete that failed, under `ci_pushed`, for Drop to try again.
    """
    @functools.wraps(fn)
    def run(worktree, repo, *args, ci_gate=None, **kwargs):
        try:
            out = fn(worktree, repo, *args, ci_gate=ci_gate, **kwargs)
        except BaseException:
            if ci_gate is not None and ci_gate.pushed:
                ci_gate.done(repo)
            raise
        if ci_gate is not None and (ci_gate.pushed or out.get("ci") is not None):
            if out.get("stage") != ci.TIMEOUT:
                gone = ci_gate.done(repo)
                if out.get("ci") is not None:
                    out["ci"] = {**out["ci"], "deleted": gone}
            out["ci_pushed"] = ci_gate.pushed
        return out
    return run


@_cleans_ci_branch
def land(worktree, repo, branch: str, base: str, run_tests,
         publish: bool = False, on_merge=None, generated=None,
         ci_gate=None, switch=None, hold=None) -> dict:
    """Rebase, retest, fast-forward, retest, and revert if that broke it.

    `run_tests(cwd)` is injected so the caller owns what "the tests" means and
    this stays testable without one.

    `publish` pushes the base to origin once everything else has passed. It is
    the project's decision, not this module's: see the note on the push itself.

    `on_merge(base_name, before)` is called just before the fast-forward, the
    first step that moves the base. A process killed after that point leaves
    the base moved and the post-merge suite unfinished, with no reset coming,
    so whoever cleans up after a restart needs to know it got this far and
    what the base was before. If it cannot be told, nothing is merged. A
    landing that switched the checkout (see `switch`) also passes
    `switched_from=`, the branch to put it back on.

    `generated` is the project's generated paths (None asks
    worktrees.generated_lookup). The base checkout is where the person builds,
    so those files sit modified there permanently, holding injected keys. They
    do not make the base dirty, and nothing here ever writes them: a landing
    that would have to change one is refused instead.

    `ci_gate` is a ci.Gate for a project whose GitHub CI must pass first, or
    None. It pushes the rebased commit as the task's own branch, never the
    base, and waits; nothing below it -- the fast-forward, the push of the
    base -- happens unless every required workflow is green. The wait lets go
    of the checkout (the gate's `outside`), so the checkout is asked again
    afterwards whether it is still clean and still on the base.

    `switch()` is how a checkout parked on another branch gets landed into.
    None refuses it, as every landing used to. Otherwise it is asked whether
    the checkout is free to move -- None if it is, else why not -- and, if it
    is and the checkout is clean, the base is checked out for the fast-forward
    and the suite after it, then the checkout goes back to the branch it was
    on. Mondays' checkout sat on `android-1.0`, clean, and the fix for its own
    failing main was refused there with nothing anyone could do but switch
    by hand. If going back fails, the checkout is left on the base and the
    result says so (`returned` False).

    `hold()` is a context manager held from just before that last ask until
    the checkout is back on its own branch: the caller's way of keeping new
    work out of it while it is on the base -- turns that take no repo_guard,
    the operator's, wait on it. A `claude` session a person starts there in
    that time is beyond any lock, so `switch()` is asked once more before
    going back; if something is in it now, it is left on the base rather than
    switched under it, and the result says so (`returned` False).
    """
    # Tracked changes only. Running the suite leaves build droppings --
    # __pycache__, .pytest_cache, coverage files -- in the very checkout it
    # tested, so counting untracked files meant the first landing succeeded and
    # every one after it refused as "dirty". Untracked files are safe anyway:
    # a fast-forward that would overwrite one is refused by git itself.
    #
    # Uncommitted edits to tracked files are a different matter: they are
    # someone's work in progress, and merging over them makes a revert
    # ambiguous.
    #
    # Less the project's generated files: Cadence's local builds rewrite both
    # Info.plists, so its checkout is never clean in that sense, and six
    # landings in a row refused here over files no landing touches.
    generated = (worktrees.generated_for(repo) if generated is None
                 else list(generated))
    dirty = _dirty(repo, generated)
    if dirty:
        return dirty
    held = worktrees.generated_changes(repo, generated)

    # Best-effort, and only so the base can be *named* from an up-to-date
    # remote: what gets merged is decided below, from the local checkout.
    _git(repo, "fetch", "--quiet", "origin", timeout=120)

    # Resolved exactly once, so the guard below and the rebase target below
    # that cannot disagree about what the base is. A project that has not named
    # one gets the default branch, the same way a worktree does. Passing the
    # empty string straight through meant `git rebase ''` -- "fatal: invalid
    # upstream" -- which refused every landing on every project that had not
    # set a base, which is most of them.
    #
    # `fallback=""` rather than base_ref's usual "HEAD", because landing wants
    # the opposite of what starting a task wants. "HEAD" resolves to whatever
    # branch this checkout is parked on, which makes the guard below compare a
    # name against itself and pass every time; and `git rebase HEAD` inside the
    # worktree rebases it onto itself, a no-op. So a repository with no main,
    # no master and no remote would land unrebased and unchallenged onto some
    # feature branch someone happened to leave checked out. Refuse instead:
    # there is no answer here worth guessing at.
    ref = worktrees.base_ref(repo, fetch=False, prefer=base, fallback="")
    if not ref:
        return _fail("base-unresolved",
                     "no base branch could be resolved: this repository has no "
                     "main, no master and no remote to ask. Name one in the "
                     "project's scope to land work here.")
    # Named the way the unmerged survey names it, rather than by a second copy
    # of the same resolution. Both had to cope with `origin/HEAD` being a
    # symbolic ref -- splitting it on "/" gives "HEAD", not the branch it
    # points at, which refused a landing once -- and only one of them was ever
    # fixed for the other half: a branch name may hold slashes, so taking the
    # last segment turned a base of `origin/research/point-in-time-universe`
    # into `universe`.
    #
    # That divergence is worse here than it was in the survey, because this
    # name is not only a label. It is the branch that gets pushed. A project
    # based on `research/main`, in a checkout parked on `main`, passed the
    # guard below comparing "main" against "main" and then merged and pushed
    # `main` -- the wrong branch, on a shared remote, reported as a clean
    # landing. Measured exactly that way before this line changed.
    base_name = branches.base_name(repo, ref)
    on = _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
    # Where the checkout started: the branch it is put back on, and the one it
    # must still be on after a CI wait that let go of it.
    home = on
    away = on != base_name
    if away:
        refusal = _may_switch(repo, on, base_name, switch)
        if refusal:
            return refusal

    # *The* commit, read once: what gets rebased onto and what gets
    # fast-forwarded have to be the same thing, or landing locks itself out
    # after its first success.
    #
    # `base_ref` prefers the remote-tracking ref, which is right for *starting*
    # work -- fresh origin/main is the base a new branch should be cut from --
    # and wrong here. A landing is published only if the project asked for it,
    # so the first branch to land leaves the local base ahead of origin; every
    # later branch, rebased onto origin/main, could then no longer fast-forward
    # a local base that had moved past it, and refused at `merge` for ever.
    # That is not a hypothesis: measured in this repository, local main twelve
    # commits ahead of origin and thirteen `silkworm/tsk_*` branches unmerged
    # behind it.
    #
    # So the base is the local branch this checkout is on, pinned to its exact
    # commit. That holds whether or not the project publishes: publishing makes
    # the two refs agree *usually*, which would only turn a permanent lockout
    # into an intermittent one.
    #
    # `base_ref` no longer prefers the remote while the local branch is ahead
    # of it, which closes that lockout a second time and from the other end --
    # so the paragraph above describes a failure this line can no longer reach
    # through `base_ref` alone. It stays because the two fixes cover different
    # ground. A base that has *diverged* from its remote, one moved by a person
    # between the fetch and here, or a `_local_if_ahead` whose git calls failed
    # and so fell back to the remote, all still hand back a ref that is not the
    # commit `git merge --ff-only` will merge into. Reading the commit once, off
    # the checkout being merged into, is the only form of that answer which
    # cannot be wrong.
    #
    # A checkout parked on another branch has not been switched yet (that
    # waits until the merge itself; see below), so there it is the base's own
    # ref that is read -- the same commit `merge --ff-only` will move.
    before = _git(repo, "rev-parse", "--verify", "-q",
                  f"refs/heads/{base_name}" if away else "HEAD").stdout.strip()
    if not before:
        return _fail("base-branch",
                     f"could not read the commit {base_name!r} is on")

    # 1. bring the work up to date with the commit it will be merged into
    reb = _git(worktree, "rebase", before)
    if reb.returncode != 0:
        # Read before the abort, which forgets them. Whoever catches the branch
        # up -- the implementor it is sent back to, or a person -- starts from
        # which files clashed and with what, not from "it conflicts". Only the
        # commit the rebase stopped on: later ones may clash too, and the
        # rebase they are told to run will say so.
        conflicts = [f for f in _git(worktree, "diff", "--name-only",
                                     "--diff-filter=U").stdout.splitlines() if f]
        _git(worktree, "rebase", "--abort")
        # Both streams: git writes the CONFLICT lines to stdout and its advice
        # to stderr, so `stderr or stdout` kept the advice and lost the one
        # thing worth reading. And without the advice (hint:) lines, which
        # only take room in the detail's last 600 characters.
        said = "\n".join(line for line in (reb.stderr + "\n" + reb.stdout).splitlines()
                         if line.strip() and not line.startswith("hint:"))
        return {**_fail("rebase", said + "\nrebase onto the base conflicts"),
                "conflicts": conflicts, "base": base_name, "onto": before}

    # Before spending a suite run on it: a landing that would overwrite the
    # base's own regenerated files cannot go ahead whatever the tests say.
    clash = _touches_held(repo, before, branch, held)
    if clash:
        return {**_refuse_held(base_name, clash), "base": base_name}

    # 2. prove it still works *after* being brought up to date
    after_rebase = run_tests(worktree)
    if not after_rebase.get("ok"):
        return {**_tests_failed("tests-after-rebase",
                                "the change passes alone but not on top of the current base",
                                after_rebase),
                "base": base_name, "onto": before}

    # 2b. and, where the project says so, prove it on GitHub's runners too --
    # before anything moves the base, let alone pushes it.
    ci_record = None
    ci_note = ""
    if ci_gate is not None and ci_gate.want:
        commit = _git(worktree, "rev-parse", "HEAD").stdout.strip()
        gate = ci_gate.run(worktree, repo, base_name, before, commit)
        ci_record = gate.get("ci") or {}
        if not gate.get("ok"):
            return {**_fail(gate["stage"], gate["detail"]), "base": base_name,
                    "onto": before, "ci": ci_record,
                    "retryable": bool(gate.get("retryable"))}
        ci_note = gate.get("detail") or ""
        # The wait let go of the checkout; whoever used it meanwhile may have
        # left it with work in progress or on another branch.
        dirty = _dirty(repo, generated)
        if dirty:
            return {**dirty, "base": base_name, "ci": ci_record}
        on = _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        if on != home:
            return {**_fail("base-branch",
                            f"the checkout moved to {on!r}, not {home!r}, "
                            f"while CI ran"), "ci": ci_record}
        # And the branch must still be the commit CI passed: the fast-forward
        # below goes by its name, and forty minutes is long enough for
        # something to have moved it.
        tip = _git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{branch}").stdout.strip()
        if tip != commit:
            return {**_fail("branch-moved",
                            f"{branch} moved from {commit[:8]} (the commit CI "
                            f"passed) to {tip[:8] or 'nowhere'} while CI ran, so "
                            f"nothing was merged"), "base": base_name, "ci": ci_record}

    # 3. the tested commit must be the commit that gets merged. Running the
    # suite takes minutes, and another landing (or a person) moving the base in
    # that window means what was proven is not what would ship. `--ff-only`
    # would refuse that, but only in git's own words, under a message that also
    # read as "the base moved" when the real cause was the mismatch above. Name
    # both commits instead, so the two cannot be confused again.
    now = _git(repo, "rev-parse", "--verify", "-q",
               f"refs/heads/{base_name}" if away else "HEAD").stdout.strip()
    if now != before:
        return _fail("base-moved",
                     f"{base_name!r} was at {before[:8]} when the branch was "
                     f"rebased onto it and is at {now[:8]} now, so the tested "
                     f"commit is not the one that would be merged")

    if not away:
        return _merge(repo, branch, base_name, before, run_tests, publish,
                      on_merge, generated, ci_record, ci_note)

    # Only now, with everything that can happen outside the checkout done:
    # the CI wait above lets go of it, and a turn let back into its own
    # checkout must find it on its own branch, not on the base. Asked again,
    # because that wait is long enough for someone to have started using it --
    # inside `hold`, so nothing of ours can start between the ask and the
    # switch, or while it is switched.
    with (hold() if hold else contextlib.nullcontext()):
        return _switched_merge(repo, branch, base_name, before, run_tests,
                               publish, on_merge, generated, ci_record,
                               ci_note, home, switch)


def _switched_merge(repo, branch, base_name, before, run_tests, publish,
                    on_merge, generated, ci_record, ci_note, home, switch):
    """land()'s steps 4-6 in a checkout switched from `home` to the base."""
    refusal = _may_switch(repo, home, base_name, switch)
    if refusal:
        return {**refusal, "base": base_name}
    co = _checkout(repo, base_name)
    if co.returncode != 0 or _git(repo, "rev-parse", "HEAD").stdout.strip() != before:
        _checkout(repo, home)
        return {**_fail("base-branch",
                        f"the checkout is on {home!r}, and checking out "
                        f"{base_name!r} for the merge failed, so nothing was "
                        f"merged:\n" + (co.stderr or co.stdout).strip()[-400:]),
                "base": base_name}
    log.info("landing %s: switched %s from %r to %r", branch, repo, home, base_name)
    out = None
    try:
        out = _merge(repo, branch, base_name, before, run_tests, publish,
                     on_merge, generated, ci_record, ci_note, home=home)
    finally:
        back = _go_back(repo, home, base_name, switch)
        note = back.pop("note")
        if out is not None:
            out.update(back)
            out["detail"] = ((out.get("detail") or "").rstrip() + "\n"
                             + note).strip()
        else:
            log.error("landing %s raised with %s switched to %r; %s",
                      branch, repo, base_name, note)
    return out


def _may_switch(repo, on: str, base_name: str, switch) -> dict | None:
    """A base-branch refusal unless the checkout on `on` may be moved."""
    if switch is None:
        return _fail("base-branch",
                     f"the checkout is on {on!r}, not {base_name!r}")
    if on in ("", "HEAD"):
        return _fail("base-branch",
                     f"the checkout is not on a branch (detached at "
                     f"{_git(repo, 'rev-parse', '--short', 'HEAD').stdout.strip() or '?'}), "
                     f"so it is not switched to {base_name!r} and back")
    try:
        why = switch()
    except Exception as exc:
        why = f"could not tell whether it is in use ({exc})"
    if not why:
        why = _ignored_on_base(repo, base_name)
    if why:
        return _fail("base-branch",
                     f"the checkout is on {on!r}, not {base_name!r}, and is "
                     f"not switched for the landing: {why}")
    return None


def _ignored_on_base(repo, base_name: str) -> str | None:
    """Why switching would lose an ignored file, or None.

    Git treats ignored files as expendable: checking out a branch that tracks
    one overwrites the local copy without a word, and checking the original
    branch out again then deletes it. `local.properties`, a keys file -- the
    person's own, gone, with both checkouts reporting success. The dirty check
    never sees them, so they are asked about here.
    """
    ign = _git(repo, "ls-files", "-z", "--others", "--ignored", "--exclude-standard")
    tree = _git(repo, "ls-tree", "-r", "-z", "--name-only", f"refs/heads/{base_name}")
    if ign.returncode != 0 or tree.returncode != 0:
        return "git could not list its ignored files"
    hit = sorted(set(filter(None, ign.stdout.split("\0")))
                 & set(filter(None, tree.stdout.split("\0"))))
    if hit:
        shown = ", ".join(hit[:4]) + (f" and {len(hit) - 4} more" if len(hit) > 4 else "")
        return (f"it has ignored files that {base_name!r} tracks ({shown}), which "
                f"switching would overwrite and switching back would delete")
    return None


def _checkout(repo, ref: str):
    """`git checkout` that reports a timeout as a failure instead of raising."""
    try:
        return _git(repo, "checkout", "--quiet", ref)
    except (subprocess.TimeoutExpired, OSError) as exc:
        return subprocess.CompletedProcess([], 1, "", f"git checkout {ref}: {exc}")


#: How long going back waits for whatever is in a switched checkout to leave
#: before leaving it on the base instead: GO_BACK_TRIES asks, GO_BACK_WAIT_S
#: apart. Long enough for the bot's own passers-by -- a thread summary runs
#: `claude -p` in a task's home checkout for up to 90 seconds -- and for a
#: ps/lsof race that read as "could not check" to read again; a person's own
#: session is still there at the end.
GO_BACK_TRIES = 19
GO_BACK_WAIT_S = 10.0


def _still_in_use(switch) -> str | None:
    """What is in the checkout once anything passing through has gone."""
    why = None
    for n in range(max(1, GO_BACK_TRIES)):
        if n:
            time.sleep(GO_BACK_WAIT_S)
        try:
            why = switch()
        except Exception as exc:
            why = f"could not tell whether it is in use ({exc})"
        if not why:
            return None
    return why


def _go_back(repo, home: str, base_name: str, switch=None) -> dict:
    """Return a switched checkout to `home`; say so if it could not be.

    Not if someone started working in it while it was on the base and is
    still there after waiting (see GO_BACK_TRIES): switching then would move
    the ground under them, the very thing `switch()` exists to prevent. Not
    knowing, for that long, counts as in use, as it does before switching.
    """
    if switch is not None:
        why = _still_in_use(switch)
        if why:
            log.error("not putting %s back on %r after landing: %s",
                      repo, home, why)
            return {"switched_from": home, "returned": False,
                    "note": f"The checkout was on {home!r} and was switched to "
                            f"{base_name!r} for the landing, but was NOT put "
                            f"back, so it is left on {base_name!r}: something "
                            f"started in it meanwhile ({why}). Check it out "
                            f"again yourself once that is done."}
    co = _checkout(repo, home)
    if co.returncode == 0 and \
            _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() == home:
        return {"switched_from": home, "returned": True,
                "note": f"The checkout was on {home!r}; it was switched to "
                        f"{base_name!r} for the landing and put back."}
    why = (co.stderr or co.stdout).strip()[-300:]
    log.error("could not put %s back on %r after landing: %s", repo, home, why)
    return {"switched_from": home, "returned": False,
            "note": f"The checkout was on {home!r} and was switched to "
                    f"{base_name!r} for the landing, but could NOT be put back, "
                    f"so it is left on {base_name!r}: {why or 'git did not say why'}"}


def _merge(repo, branch: str, base_name: str, before: str, run_tests,
           publish: bool, on_merge, generated, ci_record, ci_note,
           home: str = "") -> dict:
    """Steps 4 to 6 of land(), in a checkout already on the base at `before`."""
    # 4. fast-forward only: no merge commit resolving anything unreviewed.
    # Checkpoint first: past this line a restart can no longer be read as
    # "nothing was merged", and only a record written beforehand can say so.
    # Asked again: a build in the checkout during the suite run can have
    # regenerated files that were clean when the landing started.
    clash = _touches_held(repo, before, branch,
                          worktrees.generated_changes(repo, generated))
    if clash:
        return {**_refuse_held(base_name, clash), "base": base_name}
    if on_merge:
        try:
            # A switched checkout's own branch goes in the checkpoint too: a
            # restart from here on never runs the `finally` that puts it back.
            if home:
                on_merge(base_name, before, switched_from=home)
            else:
                on_merge(base_name, before)
        except Exception as exc:
            return _fail("checkpoint",
                         f"could not record that the merge was starting ({exc}), "
                         "so nothing was merged")
    ff = _git(repo, "merge", "--ff-only", branch)
    if ff.returncode != 0:
        return _fail("merge", (ff.stderr or ff.stdout) +
                     f"\n{branch} is not a fast-forward of {base_name!r} at "
                     f"{before[:8]}, so nothing was merged")

    # 5. and prove the base itself is still sound
    after_merge = run_tests(repo)
    if not after_merge.get("ok"):
        # `reset --hard` would also put the regenerated files back as
        # committed, losing the keys in them. The fast-forward did not touch
        # them (refused above if it would have), so what is on disk is the
        # person's own copy: kept aside in memory, and written back after.
        #
        # `--keep` first: it moves back while leaving local edits to files the
        # merge did not change exactly as they are -- staged, deleted, whatever
        # -- so nothing has to be rewritten. It refuses if the suite left
        # changes in files the merge did change; then it is `--hard`, with the
        # generated files read aside and written back.
        if worktrees.generated_changes(repo, generated):
            kept = _git(repo, "reset", "--keep", before).returncode == 0
        else:
            kept = False
        if not kept:
            keep = {}
            for rel in worktrees.generated_changes(repo, generated):
                try:
                    keep[rel] = (Path(repo) / rel).read_bytes()
                except OSError:
                    pass
            _git(repo, "reset", "--hard", before)
            for rel, data in keep.items():
                try:
                    (Path(repo) / rel).write_bytes(data)
                except OSError:
                    log.exception("could not put back %s after the reset", rel)
        # Neither reset's word is taken for it: a held index.lock, a file the
        # checkout cannot write -- and the base is still the merged, failing
        # tree. Testing it again at 5b would then be testing the merge, not
        # the base, and could hold the landing as the checkout's own failure;
        # and "it was put back" would be untrue. Say what is true instead.
        now = _git(repo, "rev-parse", "HEAD").stdout.strip()
        if now != before:
            log.error("landing %s broke %s and the reset back to %s failed; "
                      "it is at %s", branch, base_name, before[:8], now[:8] or "?")
            return {**_tests_failed(
                        RESET_FAILED,
                        f"merging broke the base, and it could NOT be put back: "
                        f"{base_name!r} is still at {now[:8] or 'an unreadable HEAD'}, "
                        f"not {before[:8]} -- reset it by hand",
                        after_merge),
                    "base": base_name, "onto": before}
        # 5b. Who broke it? The tree that just failed here is the tree that
        # passed in the worktree at step 2, file for file, so a failure only
        # here can come from what this checkout has and the worktree does not
        # -- untracked files, live data, a .env -- rather than from the change.
        # On 2026-11-17 three unrelated trader branches, one changing only a
        # docstring, were each refused here as having broken main over one
        # test that read the checkout's live paper report.
        #
        # So ask the checkout once more, back at `before`, without the branch.
        # Only on this path: a landing that passed step 5 pays nothing for it.
        # And only when it fails *every* test the merge failed (by name) does
        # the blame move: a test the base passes here is one the branch broke,
        # and a run that names nothing cannot be compared, so both stay the
        # branch's -- the same rule basered.only_failing_on_base keeps.
        at_base = run_tests(repo)
        if _checkout_owns(after_merge, at_base):
            failed = _named_failures(after_merge)
            log.error("landing %s: %s fails %s in its checkout with or without "
                      "the branch; the checkout's, not the branch's", branch,
                      base_name, ", ".join(failed[:4]))
            return {"landed": False, "stage": CHECKOUT_FAILING, "failed": failed,
                    "checkout_failed": _named_failures(at_base),
                    "base": base_name, "onto": before,
                    "detail": _checkout_detail(base_name, before, failed)}
        log.error("landing %s broke %s; reset back to %s", branch, base_name, before[:8])
        return {**_tests_failed("tests-after-merge",
                                "merging broke the base, so it was put back",
                                after_merge),
                "base": base_name, "onto": before}

    head = _git(repo, "rev-parse", "HEAD").stdout.strip()

    # 6. and, if the project asks for it, publish the base.
    #
    # Landing only ever moved the *local* branch, which left origin behind by
    # one commit per landing. That is not only a tidiness problem. A task's
    # worktree is cut from `origin/HEAD`, so an implementor could not see work
    # that had already landed -- and two tasks independently implemented the
    # same fix, at roughly four and a half dollars each plus a reviewer each.
    # Publishing is what keeps the two in step, and so what stops that.
    #
    # Deliberately last, and deliberately after the post-merge suite. A base
    # that turns out to be broken is reset; publishing before proving it would
    # mean undoing a push, which is a force-push on a shared branch and a much
    # worse position than an unlanded branch.
    #
    # Off by default, per project. Pushing to a shared remote is an outward act
    # and the only step here that cannot be taken back quietly. This is not the
    # pull-request question DESIGN.md rules out -- nothing is proposed to
    # anyone -- but it is still a decision about someone else's repository, so
    # it is theirs to make.
    published, note = False, ""
    if publish:
        try:
            push = _git(repo, "push", "origin", base_name, timeout=300)
            failed, why = push.returncode != 0, (push.stderr or push.stdout)
        except (subprocess.TimeoutExpired, OSError) as exc:
            # A push that timed out is genuinely ambiguous: it may have been
            # accepted and the acknowledgement lost. Guessing either way is
            # wrong, so it is settled below by asking origin.
            #
            # Caught rather than raised, and this is the one place in `land`
            # where that matters. Every other step that can fail runs *before*
            # the fast-forward, so an exception there costs nothing but a
            # refused landing. By here the base has already moved: raising
            # would leave the work on the base while the caller recorded
            # "landing errored" and never wrote `result.landed`, which is the
            # only record that a task's commits reached the base at all. The
            # landing happened; the most that can be wrong is whether it was
            # published, and that is what the note is for.
            failed = True
            why = ("the push timed out" if isinstance(exc, subprocess.TimeoutExpired)
                   else f"the push could not be run: {exc}")
        # Ask origin rather than trust the exit code, because a push can fail
        # *after* the remote accepted it -- and reporting that as unpublished
        # sends someone looking for a divergence that is not there.
        if failed and _on_origin(repo, base_name) == head:
            log.warning("push of %s reported failure but origin has %s; "
                        "treating it as published", base_name, head[:8])
            failed = False
        published = not failed
        if failed:
            # The landing stands, and says it was not pushed.
            #
            # Undoing it instead is tempting -- a base that did not publish is
            # out of step with origin, which is the state this whole change
            # exists to prevent. It is still the worse of the two. By this
            # point the work has passed the suite twice, and discarding that
            # over an unreachable remote means paying for both runs again to
            # reach the same commit.
            #
            # What made local-ahead worth undoing was that it was fatal, and it
            # no longer is: the merge above targets this checkout's own commit
            # rather than the remote-tracking ref, and `worktrees.base_ref`
            # cuts the next task from a local base that is ahead of its remote.
            # Neither the lockout nor the stale-baseline cost survives, so
            # being ahead of origin is a fact to report, not a reason to throw
            # work away.
            #
            # Resetting can also invert the divergence, which is strictly
            # worse. If the push did reach origin but the acknowledgement was
            # lost *and* `ls-remote` cannot confirm it, putting the base back
            # leaves origin ahead of local -- the one direction that pushing
            # again does not fix.
            note = (f"{base_name!r} landed but could not be pushed, so it is "
                    f"ahead of origin until someone pushes it:\n"
                    + str(why).strip()[-400:])
            log.error("landed %s on %s but could not publish: %s",
                      branch, base_name, str(why).strip()[-200:])

    log.info("landed %s on %s (%s..%s)%s", branch, base_name, before[:8],
             head[:8], " and published" if published else "")
    if ci_note:
        note = ci_note + (f"\n{note}" if note else "")
    out = {"landed": True, "stage": "done", "base": base_name,
           "before": before, "head": head, "published": published,
           "detail": note}
    if ci_record is not None:
        out["ci"] = ci_record
    return out


def needs_a_person(outcome: dict) -> bool:
    """True when a landing was actually tried against git and refused.

    The distinction this draws is the whole point of the outcome being a record
    rather than a sentence. "The project never asked us to merge" and "we
    rebased, it conflicted, and the branch is still sitting there" both used to
    arrive as a string the caller could only print, so both ended the task the
    same way -- `done`, with eleven commits across five branches that no base
    had. Only the second needs someone.
    """
    return (bool(outcome.get("eligible")) and not outcome.get("landed")
            # Held for the base, or for the checkout, each with its own one
            # item for the project: see basered.py.
            and outcome.get("stage") not in (BASE_FAILING, CHECKOUT_FAILING,
                                             STACKED_HELD))


def summary(result: dict, branch: str) -> str:
    """One line for the thread."""
    if result.get("landed"):
        # Whether it was published is worth a word: "landed" meaning local-only
        # is exactly the ambiguity that let origin drift a dozen commits behind
        # without anyone noticing.
        where = ("pushed to origin" if result.get("published")
                 else "local only, not pushed")
        line = (f":shipit: _Landed on *{result.get('base')}* "
                f"(`{result.get('head', '')[:8]}`, {where})._")
        # A push that was asked for and refused is not the same as one that was
        # never asked for. The landing stands either way, but only the first
        # leaves something for a person to do.
        if result.get("detail"):
            line += f"\n```\n{result['detail'][-800:]}\n```"
        return line
    if result.get("stage") == ci.WAITING:
        return f":hourglass_flowing_sand: _Waiting for CI: {result.get('detail', '')[-600:]}_"
    if result.get("stage") == ci.TIMEOUT:
        return (f":hourglass: _Not landed (CI timed out). Branch `{branch}` is "
                f"waiting; Land again to resume._\n```\n"
                f"{result.get('detail', '')[-800:]}\n```")
    if result.get("stage") in (BASE_FAILING, CHECKOUT_FAILING, STACKED_HELD):
        return f":pause_button: _Landing held: {result.get('detail', '')[-600:]}_"
    if not result.get("eligible", True):
        # Never reached git, so there is no branch waiting and no output to
        # quote -- just the reason it was never a candidate.
        return f":hand: _Not landed: {result.get('detail') or result.get('stage')}._"
    return (f":hand: _Not landed ({result.get('stage')}). Branch `{branch}` is "
            f"waiting for you._\n```\n{result.get('detail', '')[-800:]}\n```")
