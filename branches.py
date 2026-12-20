"""Say out loud when finished work is sitting on a branch nobody merged.

A task that makes commits makes them on `silkworm/<task-id>`, in its own
worktree. The worktree is released when the turn ends; the branch outlives it.
That was the whole design -- and the only record that the branch existed was
one line in a Slack reply, which scrolls away.

So eight tasks completed, the board recorded eight `done`, and eight fixes sat
on eight branches that were never merged. None of those bugs were fixed in the
bot actually running. Two of the eight were the *same* fix, proposed on
different nights and implemented twice, because the first one never landed and
so the gap was still there for the next night's pass to find. That second
implementation cost a session and a reviewer to rediscover something already
written down.

Nothing here merges or pushes anything -- see DESIGN.md on why opening pull
requests is deliberately out of scope. This mostly answers the question the
system could not previously answer: *what is finished and not in the base?* The
one thing it deletes is the other half of that answer -- a finished task's
branch that is already entirely in the base -- see `prune_merged`.

Merge state is asked of git rather than stored, because it changes without us:
you land a branch by hand and a stored flag would still say unmerged. What is
stored on the task is only what git cannot recover later -- the branch it used
and the base it was cut from.

Deliberately local: no fetch. A dashboard panel must not wait on the network,
and the cost of being slightly behind is naming a branch that someone else
already merged, which is a great deal better than staying silent about one
nobody did. Remote-tracking refs are read all the same -- they are on disk,
and a branch that was pushed and then lost its local copy is the case where
the commits survive and the row does not.
"""

import logging
import subprocess
from pathlib import Path

import discard
import roles
import tasks
import worktrees

log = logging.getLogger("silkworm.branches")

#: A task in one of these still owns its branch: it is working there now, or is
#: about to, or is waiting on a review that will. Every other state has stopped
#: moving on its own, which makes its commits either landed or stranded.
#:
#: Stated as the in-flight set rather than the finished one on purpose: a state
#: added later then errs towards being surveyed, and the failure mode of this
#: module is naming a branch too eagerly, not hiding one.
IN_FLIGHT = (tasks.PROPOSED, tasks.QUEUED, tasks.RUNNING, tasks.BLOCKED)


#: Why a stopped task's branch still holds unmerged commits: the survey row's
#: `reason`, and the words for it (`why`).
#:
#: The first four are branches nothing will ever land on its own. Approve and
#: the landing gate are the only ways into the base, and none of these goes
#: through them: an unreviewed role's work may not land without a review, and
#: a dismissed or superseded task's work was never approved at all. They used
#: to sit on the unmerged strip with no reason and nothing asking for a
#: decision, which is how the strip filled up. So they are flagged on Needs
#: you, each with Drop and Refile-to-land (`STRANDED`).
REASONS = {
    "unreviewed": "finished by a role that is never reviewed, so it cannot land as it is",
    "dismissed": "its task was dismissed with commits still on its branch",
    "superseded": "its task was superseded with commits still on its branch",
    "dropped": "dropped, but a remote copy of it was left behind",
    "refused": "its landing was refused",
    "unlanded": "finished and never landed",
    "failed": "its task failed with commits on its branch",
}
STRANDED = ("unreviewed", "dismissed", "superseded", "dropped")


def _ended_why(rec: dict) -> str:
    """The detail of the event that put a record in its current state."""
    ev = [e for e in rec.get("events") or []
          if isinstance(e, dict) and e.get("kind") == rec.get("state")]
    return str((ev[-1] if ev else {}).get("detail") or "")


def reason_for(rec: dict) -> str:
    """Why this stopped task's branch is still unmerged (a REASONS key).

    Read from the record alone, as git already said the branch holds work.
    A cancelled task is superseded when its cancelling event says so
    (tasks.supersede_failed, a duplicate) and otherwise dismissed. A done task
    by a role that is never reviewed is that first (bot.unreviewed_role says
    Land would refuse it), whatever its landing said; then a recorded landing
    that did not land is a refusal, or a drop when the drop left a copy.
    """
    state = rec.get("state")
    if state == tasks.CANCELLED:
        why = _ended_why(rec).lower()
        return "superseded" if ("supersed" in why or "duplicate" in why) else "dismissed"
    if state == tasks.FAILED:
        return "failed"
    landing = (rec.get("result") or {}).get("landing") or {}
    if not roles.needs_review(rec.get("role") or "assistant"):
        return "unreviewed"
    if landing.get("stage") == "dropped":
        return "dropped"
    if landing.get("stage") and not landing.get("landed"):
        return "refused"
    return "unlanded"


class _Failed:
    """What a git call that could not even start looks like to a caller."""
    returncode, stdout, stderr = 1, "", "git could not be run"


def _git(cwd, *args, timeout: int = 30):
    """Never raises. One unreadable or wedged repository must cost that
    repository's row, not the whole survey -- this runs behind a dashboard
    panel and inside the nightly goal, and neither may fail on it."""
    try:
        return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True,
                              text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("git %s in %s: %s", args[0] if args else "?", cwd, e)
        return _Failed()


def name_for(task: dict) -> str:
    """The branch this task's commits would be on.

    Falls back to the convention when the record predates the field. Every
    task that ever ran in a worktree used `silkworm/<id>`, so the eight
    branches that prompted this are findable without a migration -- and a
    branch that is not there simply drops out of the survey.
    """
    return (task.get("branch") or "").strip() or \
        f"{worktrees.BRANCH_PREFIX}{task.get('id') or ''}"


def base_pref(task: dict, scope_for=None) -> str:
    """The base branch a task's work is measured against, landed on, and
    rerun from: its project's base *now*, not the one copied onto the task.

    A task copies its project's scope when it is filed, and that copy is a
    snapshot. trader named `research/point-in-time-universe` as its base until
    that branch was merged and the setting cleared -- and every task filed
    before then went on naming it: eleven reviewed tasks were refused landing
    because "the checkout is on 'main'", and the survey measured thirty-nine
    branches against the old base, five times the backlog `git cherry main`
    reports. So a task with a project asks the project (`scope_for`, which is
    `ProjectStore.scope_for`), and "" -- the default branch -- when the project
    names none. Only a task with no project has nothing to ask and keeps the
    value it was filed with.
    """
    project = (task.get("project") or "").strip()
    if project and scope_for is not None:
        return ((scope_for(project) or {}).get("branch") or "").strip()
    return ((task.get("scope") or {}).get("branch") or "").strip()


def repo_for(task: dict) -> Path | None:
    """The checkout this task's branch lives in, if it has one.

    `scope.cwd` is where the task ran, which for a repo-backed project is the
    repository itself -- the worktree path is kept separately and is gone by
    now. A project with no repo (a trip, a kitchen) has a directory but no
    branches, so it is filtered out by asking the filesystem rather than by
    trusting `scope.repo`, which `!project` leaves empty.
    """
    scope = task.get("scope") or {}
    for candidate in (scope.get("repo"), scope.get("cwd")):
        if candidate and worktrees.is_repo(candidate):
            return Path(candidate)
    return None


def _remotes(repo) -> list:
    """The remotes configured here, or none if git cannot be asked.

    Asked rather than pattern-matched out of the ref paths: `git remote add
    my/remote <url>` is accepted, so the first path segment under
    `refs/remotes/` is not reliably the remote's name.
    """
    r = _git(repo, "remote")
    return r.stdout.split() if r.returncode == 0 else []


#: The two places a branch can be, spelled once. A remote-tracking ref is a
#: copy of somebody's branch and not a branch you can check out, but it is
#: every bit as much a place finished commits are sitting.
_HEADS, _REMOTES = "refs/heads/", "refs/remotes/"


def existing(repo) -> dict:
    """Every silkworm branch in this repo, wherever its copies are.

    Keyed by branch name, so `silkworm/tsk_x` is one entry whether it is local,
    on a remote, or both. Each entry carries every ref that holds it, its tip,
    and whether a local branch of that name exists at all.

    Remotes are included because a branch with no local ref was invisible
    here, and this module's whole failure mode is meant to be naming a branch
    too eagerly rather than hiding one. A local ref is not permanent: a
    worktree release can recreate it from a stale base, a sweep or a hand can
    delete it, and branches in this repo have been observed reset to a
    pre-work commit between turns. Push first and any of those leaves the
    commits safe on origin and the branch gone from the survey --
    `origin/silkworm/tsk_e37a60256d`, one commit not in main, named by the
    dashboard, by `silkworm status` and by the nightly note in none of the
    three.

    Still one call for the whole repo. The alternative -- asking per task -- is
    a subprocess per record, and this runs behind a dashboard panel.
    """
    # One literal prefix per remote, rather than one `refs/remotes/*/...`
    # glob. Measured: for-each-ref matches a glob with WM_PATHNAME, so `*` is
    # a single path segment -- `origin/silkworm/a/b` and any remote whose own
    # name holds a slash both fell outside it, while the local pattern is a
    # literal prefix and matches however deep the name goes. That asymmetry
    # is a half-blind survey of exactly the kind this module is here to stop.
    # Longest first, so a remote called `up` cannot claim a ref belonging to
    # one called `up/stream`.
    known = sorted(_remotes(repo), key=len, reverse=True)
    pats = [f"{_HEADS}{worktrees.BRANCH_PREFIX}"]
    pats += [f"{_REMOTES}{name}/{worktrees.BRANCH_PREFIX}" for name in known]
    # And a one-segment glob besides, for refs left under `refs/remotes/` by a
    # remote that is no longer configured. Those hold commits too, and the rule
    # here is never to hide one; the name of a remote that does not exist can
    # only be guessed at, so it is guessed at from the path.
    pats.append(f"{_REMOTES}*/{worktrees.BRANCH_PREFIX}*")
    r = _git(repo, "for-each-ref", "--format=%(refname) %(objectname)", *pats)
    if r.returncode != 0:
        log.warning("could not list branches in %s: %s", repo,
                    (r.stderr or "").strip()[-200:])
        return {}
    out: dict = {}
    for line in r.stdout.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        ref, sha = parts
        if ref.startswith(_HEADS):
            name, remote = ref[len(_HEADS):], ""
        else:
            # The remote is taken from the pattern that asked for the ref
            # rather than guessed from the path, since `git remote add
            # my/remote <url>` is accepted and a partition on the first
            # slash would file its branches under "my".
            remote = next((n for n in known
                           if ref.startswith(f"{_REMOTES}{n}/")), "")
            if remote:
                name = ref[len(_REMOTES) + len(remote) + 1:]
            else:
                # No configured remote owns it. One segment is then the only
                # reading available, and a leftover is better named roughly
                # than dropped.
                remote, _, name = ref[len(_REMOTES):].partition("/")
                if not remote or not name:
                    continue
        if not name.startswith(worktrees.BRANCH_PREFIX):
            continue
        e = out.setdefault(name, {"refs": [], "sha": "", "remote": "",
                                  "local": False})
        e["refs"].append(ref)
        if remote:
            # Several remotes can hold the same branch, and the row shows one
            # name. Prefer origin, which is the one everything else here means
            # by "the remote"; otherwise whichever git listed first.
            if not e["remote"] or remote == "origin":
                e["remote"] = remote
        else:
            # The local copy is the one a landing would use, so it names the
            # tip when there is one; a remote-only branch has only the other.
            e["local"], e["sha"] = True, sha
        if not e["sha"]:
            e["sha"] = sha
    for e in out.values():
        e["refs"] = tuple(e["refs"])
    return out


def _unlanded_patches(repo, base: str, ref: str) -> dict:
    """{commit: patch id} for the commits on `ref` that `base` lacks, by
    content -- `git cherry`'s "+" lines, so work already landed under other
    hashes does not count. {} if git cannot say."""
    r = _git(repo, "cherry", base, ref, timeout=60)
    if r.returncode != 0:
        return {}
    shas = [ln[2:].strip() for ln in r.stdout.splitlines() if ln.startswith("+ ")]
    if not shas:
        return {}
    out = {sha: "" for sha in shas}
    try:
        shown = subprocess.run(["git", "show", "--no-color", "--format=commit %H", *shas],
                               cwd=str(repo), capture_output=True, timeout=60)
        ids = subprocess.run(["git", "patch-id", "--stable"], cwd=str(repo),
                             input=shown.stdout, capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        log.warning("patch ids in %s: %s", repo, e)
        return out
    for line in ids.stdout.decode("utf-8", "replace").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] in out:
            out[parts[1]] = parts[0]
    return out


def shared_written(repo, base: str, branch: str, other: str) -> list:
    """When each change `branch` shares with the branch named `other` was
    first written: one author time (epoch seconds) per shared change, None
    where git cannot say.

    The earliest copy on either side, every copy of `other` included: a change
    copied by re-committing it (a checkout of its files, a squash, a cherry-pick
    without its commit) gets a new author time on the copy, but the original
    keeps the time it was written -- which is what says whose run wrote it.
    Author time, not commit time: a rebase rewrites the commit time and keeps
    the author time. Matched as stacked_on matches, by commit and patch id."""
    refs = [other]
    e = existing(repo).get(other)
    if e:
        refs = list(dict.fromkeys(e["refs"])) or refs
    mine = _unlanded_patches(repo, base, branch)
    groups: dict = {}                       # one entry per shared change
    for ref in refs:
        for sha, pid in _unlanded_patches(repo, base, ref).items():
            if sha in mine:
                key = sha
            elif pid and pid in mine.values():
                key = next(m for m, p in mine.items() if p == pid)
            else:
                continue
            groups.setdefault(key, {key}).add(sha)
    every = sorted({s for g in groups.values() for s in g})
    when: dict = {}
    if every:
        r = _git(repo, "show", "-s", "--format=%H %at", *every, timeout=60)
        if r.returncode == 0:
            for line in r.stdout.splitlines():
                parts = line.split()
                if len(parts) == 2 and parts[1].isdigit():
                    when[parts[0]] = float(parts[1])
    out = []
    for g in groups.values():
        times = [when.get(s) for s in g]
        out.append(None if None in times else min(times))
    return out


def stacked_on(repo, branch: str, base: str) -> dict:
    """Which other task branches `branch` was built on top of, unlanded.

    {other branch name: [short hashes of its commits found in `branch`]}.

    A follow-up cut from its parent's branch rather than the base holds the
    parent's commits, so landing the follow-up lands the parent -- whatever
    the parent was waiting on. Matched by commit and by patch id, so a parent
    rebased since (a refused landing rebases it) is still recognised. Only
    the parent's commits the base lacks count: work of its that already
    landed is nobody's concern here.
    """
    mine = _unlanded_patches(repo, base, branch)
    if not mine:
        return {}
    my_ids = {pid: sha for sha, pid in mine.items() if pid}
    found: dict = {}
    full: dict = {}
    for name, e in existing(repo).items():
        if name == branch:
            continue
        # Each copy: a remote-only parent counts as much as a local one.
        # Shared commits only count when this branch is not itself wholly
        # inside the other: then the other was stacked on *this* one, and what
        # they share is this branch's work. Otherwise the shared commits are
        # the other's -- even if it has gained commits since this was cut from
        # it (a send-back adds them), which is why a partial overlap counts.
        whole, hits = False, []
        for ref in e["refs"]:
            theirs = _unlanded_patches(repo, base, ref)
            matched = [sha if sha in mine else my_ids.get(pid) if pid else None
                       for sha, pid in theirs.items()]
            shared = [h for h in matched if h]
            if not shared:
                continue
            their_ids = {pid for pid in theirs.values() if pid}
            if all(sha in theirs or (pid and pid in their_ids) for sha, pid in mine.items()):
                continue                    # stacked on this one, not under it
            whole = whole or all(matched)
            hits += [h[:8] for h in shared if h[:8] not in hits]
        if hits:
            (full if whole else found)[name] = hits
    # A branch this one wholly contains is the one it was cut from; siblings
    # cut from that same branch share its commits too, and naming them would
    # blame the wrong task. They are named only when no such branch is left.
    return full or found


def retired(repo) -> set:
    """Every (branch, short sha) a human deliberately threw away.

    `discard.py` tags a branch tip before deleting the branch, so that the work
    survives gc; the tag is named `discarded/<date>/<branch>-<short sha>`. That
    tag is the record of a decision -- this tip is not wanted -- and the survey
    has to honour it, because the local branch being gone is no longer enough
    to keep it quiet.

    It was exactly enough before this module read remotes, and stopped being so
    the moment it did. `git branch -D` removes `refs/heads/` only, the survey
    deliberately never pushes, and `worktrees.base_ref` fetches without
    `--prune` -- so `refs/remotes/origin/silkworm/<id>` is recreated on every
    fetch for as long as the branch is on origin. Without this, discarding a
    branch that had ever been pushed would put it back in the panel, back in
    `silkworm status`, and back into every nightly prompt for that project, for
    ever, with nothing in the product able to clear it. Measured: the one
    remote-only branch in this checkout, `origin/silkworm/tsk_e37a60256d`, is
    the tip of `discarded/2026-09-12/silkworm/tsk_e37a60256d-e3541be`.

    Matched on branch *and* tip, not on either alone: the same branch name gets
    reused by a re-run -- four of the fifteen names in the 2026-09-12 reset
    appear twice with divergent tips -- and a tip that later gained commits is
    not the tip anyone retired.

    A repository that cannot be asked yields an empty set and so hides nothing,
    which is the direction this module errs in everywhere else.
    """
    r = _git(repo, "for-each-ref", "--format=%(refname:short)",
             f"refs/tags/{discard.NAMESPACE}/")
    if r.returncode != 0:
        log.warning("could not list discarded tags in %s: %s", repo,
                    (r.stderr or "").strip()[-200:])
        return set()
    out = set()
    for name in r.stdout.split():
        rest = name[len(discard.NAMESPACE) + 1:]
        # discarded/<date>/<branch>-<sha7>: the date is one segment, the
        # branch may hold slashes and hyphens, and the sha is always last.
        rest = rest.split("/", 1)[1] if "/" in rest else rest
        branch, _, sha7 = rest.rpartition("-")
        if branch and sha7:
            out.add((branch, sha7))
    return out


def exists(repo, branch: str) -> bool:
    """Whether `branch` is a local branch in `repo`."""
    return _git(repo, "rev-parse", "--verify", "--quiet",
                f"refs/heads/{branch}").returncode == 0


def nothing_to_land(repo, branch: str, base: str) -> str:
    """Why a task's branch has nothing to land, or "" if it has something.

    A branch the executor deleted as empty, or one whose every commit the base
    already holds, is a task that found its job done -- not a landing git
    refused. Answered before a landing goes looking for a checkout, because the
    absence of a branch used to reach the user as "not landed (attach)", a
    refusal asking for a person, seven times in one day.

    Every copy of the branch counts, as it does in `survey`. Asking about the
    local ref alone meant a branch reset to the base while origin still held
    its commits showed N commits and a Land button on the unmerged panel, and
    Land then answered "everything on its branch is already on the base" --
    the panel and the button disagreeing about the same branch. A copy a human
    discarded on purpose (`retired`) is not work waiting, here as there.

    An unresolvable base says nothing either way: "" lets the landing run and
    refuse with its own named stage rather than be waved through here.
    """
    found = existing(repo).get(branch)
    refs = _live(repo, branch, found, retired(repo))
    if not refs:
        return "its branch is gone: it made no commits the base did not already have"
    if not base:
        return ""
    if all(n == 0 for n in _waiting(repo, _both(base), refs).values()):
        return "everything on its branch is already on the base"
    return ""


def _live(repo, branch: str, found, gone) -> list:
    """The copies of `branch` that still count: all but remote ones discarded."""
    return [ref for ref in (found or {}).get("refs", ())
            if ref.startswith(_HEADS) or (branch, _tip(repo, ref)[:7]) not in gone]


def _waiting(repo, bases, refs) -> dict:
    """Per copy of a branch, the commits it holds that no base does.

    The one measure behind both the unmerged panel and Land's "nothing to
    land", so the row and the button cannot disagree about the same branch. A
    local ref is counted by hash; a remote copy by patch (`_unlanded`), since
    it is usually a push from before the landing rebased it, and its commits
    sit in the base under other hashes. The panel counting remote copies by
    hash showed a row and a Land button for work that had already landed,
    which Land then refused. None for a copy git would not measure.
    """
    return {ref: (ahead(repo, bases, ref) if ref.startswith(_HEADS)
                  else _unlanded(repo, bases, ref)) for ref in refs}


def _both(base: str) -> list:
    """The base and its local name: either copy holding the work is enough."""
    return [base, base.split("/", 1)[1] if base.startswith("origin/") else base]


def _tip(repo, ref: str) -> str:
    r = _git(repo, "rev-parse", "--verify", "--quiet", ref)
    return r.stdout.strip() if r.returncode == 0 else ""


def _unlanded(repo, bases, ref: str) -> int | None:
    """Commits on a remote copy that no base holds, even as a rebased copy.

    A remote copy is usually a push from before the landing rebased the
    branch: its commits are in the base under other hashes, and `ahead`, which
    compares hashes, counts every one of them. The local branch is then
    deleted as landed, and the stale copy alone would make Land recreate the
    branch from it and land the same work a second time -- a rebase that
    either empties out into a "landed" record for nothing, or conflicts with
    the very change it already is. Patch-equivalence is the question that
    tells those commits apart from real work. None when git would not say.
    """
    counts = []
    for b in bases:
        r = _git(repo, "rev-list", "--count", "--cherry-pick", "--right-only",
                 "--no-merges", f"{b}...{ref}")
        if r.returncode != 0:
            continue                  # a base copy that does not exist says nothing
        try:
            counts.append(int(r.stdout.strip()))
        except ValueError:
            return None
    return min(counts) if counts else None


def work_tip(repo, branch: str, bases) -> tuple:
    """(ref, sha) of the copy of `branch` holding its work, or ("", "").

    The copy Land would land, measured as the survey measures: the local
    branch when it has commits the base lacks (or git would not say), else
    the remote copy with the most -- origin first among equals -- leaving out
    copies discarded on purpose and stale copies already landed under other
    hashes. A local ref reset to the base while origin holds the work is the
    case this exists for: taking the local ref there hands over nothing.
    `bases` are the base's refs, as `base_for` gives them.
    """
    found = existing(repo).get(branch)
    refs = _live(repo, branch, found, retired(repo))
    if not refs:
        return "", ""
    bases = (bases,) if isinstance(bases, str) else tuple(bases or ())
    counts = _waiting(repo, bases, refs) if bases else {ref: None for ref in refs}
    local = f"{_HEADS}{branch}"
    if local in counts and counts[local] != 0:
        return local, _tip(repo, local)
    remote = [(n, ref.startswith(f"{_REMOTES}origin/"), ref) for ref, n in counts.items()
              if ref != local and n != 0]
    if not remote:
        return "", ""
    _, _, ref = max(remote, key=lambda x: ((x[0] if x[0] is not None else 0), x[1]))
    return ref, _tip(repo, ref)


def work_copies(repo, branch: str, bases) -> list:
    """Every copy of `branch` that holds work the base lacks: the local
    branch alone when it does (or git would not say), else each remote copy
    that does, measured as work_tip measures them.

    For a gate that must not read past any of them: where remote copies
    disagree, work_tip names one and restore_from_remote refuses, so a check
    that read only work_tip's copy could miss what another one changes.
    """
    found = existing(repo).get(branch)
    refs = _live(repo, branch, found, retired(repo))
    if not refs:
        return []
    bases = (bases,) if isinstance(bases, str) else tuple(bases or ())
    counts = _waiting(repo, bases, refs) if bases else {ref: None for ref in refs}
    local = f"{_HEADS}{branch}"
    if local in counts and counts[local] != 0:
        return [local]
    return [ref for ref, n in counts.items() if ref != local and n != 0]


def restore_from_remote(repo, branch: str, base: str) -> str:
    """Point the local branch at a remote copy's work when it has none of its own.

    `nothing_to_land` counts every copy of a branch, so a local ref reset to
    the base -- or deleted -- while origin still holds the commits is work to
    land. But a landing checks out the *local* branch, and that one is empty:
    it would rebase nothing, test nothing new and report a clean landing of
    nothing. So before the landing attaches, the local ref is moved to the
    remote copy that holds the work.

    Only when the local copy has nothing of its own. A local branch with
    commits the base lacks is the work, and is landed as it always was; a
    stale remote copy beside it -- pushed before a rebase, say -- is ignored
    rather than allowed to replace it. Moving an empty local ref loses nothing:
    every commit on it is already in the base.

    Returns "" when the local branch is ready to land (moved or already
    right), else why it could not be made so -- which needs a person, since
    the commits are there and git would not hand them over.
    """
    found = existing(repo).get(branch)
    if not found:
        return ""
    bases = _both(base) if base else []
    local = f"{_HEADS}{branch}"
    if found["local"]:
        mine = ahead(repo, bases, local) if bases else None
        if mine != 0:
            return ""                 # its own work, or git would not say: leave it
    gone = retired(repo)
    tips = {}
    for ref in found["refs"]:
        if ref == local:
            continue
        sha = _tip(repo, ref)
        if not sha or (branch, sha[:7]) in gone:
            continue
        if bases:
            n = _unlanded(repo, bases, ref)
            if n is None:
                return f"could not tell whether {ref} holds work the base lacks"
            if n == 0:
                continue              # already landed, if under other hashes
        tips.setdefault(sha, ref)
    if not tips:
        return ""
    # Several remotes may hold it. One tip that contains every other is the
    # whole of the work; anything else is copies that disagree, and choosing
    # between them is not this function's call.
    best = next((sha for sha in tips
                 if all(_git(repo, "merge-base", "--is-ancestor", other, sha).returncode == 0
                        for other in tips)), "")
    if not best:
        return (f"its remote copies disagree ({', '.join(sorted(tips.values()))}) "
                "and the local branch has none of their work")
    # `git branch -f` refuses a branch checked out in any worktree, which is
    # the refusal wanted: moving a ref under someone's checkout would turn
    # their clean tree into a pile of apparent edits.
    r = _git(repo, "branch", "--no-track", *(["-f"] if found["local"] else []),
             branch, best)
    if r.returncode != 0:
        return (f"could not point {branch} at {tips[best]}: "
                + (r.stderr or "").strip()[-200:])
    log.info("restored %s from %s (%s) before landing", branch, tips[best], best[:8])
    return ""


def ahead(repo, bases, branch) -> int | None:
    """Commits on `branch` that no copy of the base has, or None if git would
    not say.

    This is the whole merge test. A branch already contained in the base has
    nothing ahead of it, so asking `git branch --merged` as well was a second
    way to compute the same answer -- and a second way no test could tell
    apart from the first, which is how it survived unnoticed.

    `bases` is plural because a branch has two copies here, local and
    remote-tracking, and either one having the work means the work is not
    stranded. They drift in both directions: landing fast-forwards the local
    branch and does not push, and a pull request merged on the forge advances
    the remote one. Asking about a single ref got one of those two cases wrong
    whichever ref was chosen -- so ask about the commits no copy contains.

    `branch` is plural for the same reason and about the same two copies: a
    local ref reset to the base while origin still holds the commits is work
    that is sitting there, so the count is of everything on *any* copy of the
    branch and no copy of the base.

    None rather than a number when the call fails, because zero is the one
    answer that must never be invented here. `_git` never raises -- it returns
    a stub with empty stdout when the subprocess cannot run -- so a timeout,
    a wedged index or a missing git used to parse as "0 commits ahead", which
    `survey` reads as merged and drops. The one outcome this module exists to
    prevent, produced by a stopwatch. A caller that cannot show "unknown"
    should show the row anyway; it must not show nothing.
    """
    refs = (bases,) if isinstance(bases, str) else tuple(bases)
    tips = (branch,) if isinstance(branch, str) else tuple(branch)
    if not refs or not tips:
        return 0
    r = _git(repo, "rev-list", "--count", *tips, "--not", *refs)
    if r.returncode != 0:
        log.warning("could not count %s against %s in %s: %s", tips, refs,
                    repo, (r.stderr or "").strip()[-200:])
        return None
    try:
        return int(r.stdout.strip())
    except ValueError:
        log.warning("unreadable commit count for %s in %s: %r", tips, repo,
                    r.stdout[:80])
        return None


def survey(records, scope_for=None) -> list:
    """One row per stopped task whose branch still holds unmerged commits.

    Grouped by (repo, preferred base): the list of branches costs one call per
    group rather than one per task, and the base is resolved once. A project on
    a research branch and one on main are different groups, since "merged"
    means a different thing in each. The base is the project's current one
    (`base_pref`), so pass `scope_for`; without it a task falls back to the
    base it was filed with, which may have been cleared since.

    Rows are newest-first: the useful list is "what did last night leave?".
    """
    groups: dict = {}
    for rec in records:
        if rec.get("state") in IN_FLIGHT:
            continue
        # Its branch was renamed onto a task that took the work over (see
        # bot.rework_finished), which is the record that answers for it now. A
        # remote copy under the old name would otherwise list it twice.
        if (((rec.get("result") or {}).get("landing")) or {}).get("reworked_by"):
            continue
        repo = repo_for(rec)
        if not repo:
            continue
        pref = base_pref(rec, scope_for)
        groups.setdefault((str(repo), pref), []).append(rec)

    rows = []
    for (repo, pref), group in groups.items():
        live = existing(repo)
        wanted = {name_for(r): r for r in group}
        present = {name: rec for name, rec in wanted.items() if name in live}
        if not present:
            continue
        base, shown = base_for(repo, pref)
        gone = retired(repo)
        for name, rec in present.items():
            found = live[name]
            # Only the copies holding work count towards the number. A remote
            # copy discarded on purpose (`_live` drops it: nothing prunes the
            # remote-tracking ref, so without that the board could never
            # reach empty again) is not work, and nor is a stale remote copy
            # of work already landed under other hashes -- counting that by
            # hash is how such a branch kept a row and a Land button that Land
            # then refused (see `_waiting`). The same copies, measured the
            # same way, as `nothing_to_land`.
            counts = _waiting(repo, base, _live(repo, name, found, gone))
            # The number is what Land would land: the local copy's work when
            # it has some, else the largest remote copy (`restore_from_remote`).
            work = {ref: n for ref, n in counts.items() if n != 0}
            local = [n for ref, n in work.items() if ref.startswith(_HEADS)]
            if not work:
                count = 0
            elif local or None in work.values():
                count = local[0] if local else None
            else:
                count = max(work.values())
            if count == 0:
                # Everything on it is already in the base -- it was merged, by
                # us or by hand -- or it never held anything. Either way there
                # is nothing to land and nothing to say.
                #
                # Compared against zero rather than tested for truth, because
                # `ahead` also answers None: git was asked and would not say.
                # Reading that as "merged" is how a timeout used to delete a
                # branch from the one list that names it, so an unknown count
                # keeps its row and travels as None for the callers to show.
                continue
            rows.append({
                "id": rec.get("id") or "",
                "title": rec.get("title") or "",
                "project": rec.get("project") or "",
                "state": rec.get("state") or "",
                "branch": name,
                # The base this was measured against, never the one stored on
                # the record. That field means "what it was cut from, as
                # resolved at the time", which is a different question and may
                # answer differently -- and a row that counts against one ref
                # while printing the name of another is the whole bug this
                # module had.
                "base": shown,
                "commits": count,
                # Why it is still here (REASONS), and whether it is one only a
                # person can move on (STRANDED: Drop or Refile-to-land).
                "reason": (reason := reason_for(rec)),
                "why": REASONS.get(reason, ""),
                "stranded": reason in STRANDED,
                "repo": repo,
                "head": found["sha"][:8],
                # Where the branch actually is. A row with no local copy is
                # still work sitting unmerged, but it is not a branch anyone
                # can check out by that name, and saying so is the difference
                # between a useful row and a confusing one.
                "local": found["local"],
                "remote": found["remote"],
                "thread": rec.get("thread") or "",
                "updated": rec.get("updated") or rec.get("created") or 0,
                # What the last landing of it said, so a reader of this list
                # (`silkworm status --json`) sees why it is still here.
                "landing": {k: ((rec.get("result") or {}).get("landing") or {}).get(k) or ""
                            for k in ("stage", "detail")},
            })
    return sorted(rows, key=lambda r: -r["updated"])


def contained(repo, bases, branch: str) -> bool:
    """True only when git confirms every commit on `branch` is in some base.

    Not `ahead(...) == 0`. `ahead` now answers None rather than zero when git
    fails, but a deleter should not rest on a caller remembering to tell those
    apart: this asks a yes/no question whose only "yes" is git saying so.
    """
    refs = (bases,) if isinstance(bases, str) else tuple(bases)
    return any(_git(repo, "merge-base", "--is-ancestor", branch, ref).returncode == 0
               for ref in refs)


def prune_merged(records, skip=(), scope_for=None) -> list:
    """Delete the branches of finished tasks that are already in the base.

    Landing removes its own branch: once it is in the base, the release
    after it counts no commits and drops it. Nothing removed a branch that
    reached the base any other way -- landed by hand, or by landing code from
    before it could tell a local base was ahead of origin -- so twenty-eight
    of them sat in this repository fully merged, burying the handful in
    `git branch` that still hold anything.

    Only `done` and `cancelled` tasks, which cannot move again. That is not
    quite the same as nobody coming back for the branch: Approve moves a task
    to `done` and *then* lands it, on another thread, for as long as the suite
    takes twice. `skip` is the caller's list of those -- a branch that goes in
    the middle of a landing whose post-merge tests then fail and reset the
    base is left with nothing holding it at all. A branch still checked out
    somewhere is refused by git itself. And the delete goes through
    `discard.drop`, so if the containment check were ever wrong the tip is
    tagged before it goes rather than lost. Returns the branches deleted.
    `scope_for` resolves each task's base as `survey` does.
    """
    groups: dict = {}
    for rec in records:
        if rec.get("state") not in tasks.TERMINAL or rec.get("id") in skip:
            continue
        repo = repo_for(rec)
        if not repo:
            continue
        pref = base_pref(rec, scope_for)
        groups.setdefault((str(repo), pref), []).append(rec)

    pruned = []
    for (repo, pref), group in groups.items():
        # One wedged repository costs its own branches, not every repository
        # after it on every pass: discard's git calls can raise.
        try:
            pruned += _prune_repo(repo, pref, group)
        except Exception:
            log.exception("could not prune merged branches in %s", repo)
    return pruned


def _prune_repo(repo, pref: str, group) -> list:
    live = existing(repo)
    # Local branches only. `existing` also reports copies that live solely on
    # a remote, which is right for a survey -- they are work sitting unmerged
    # -- and meaningless here: `discard.drop` deletes `refs/heads/`, and this
    # module never touches a remote.
    names = [n for n in {name_for(r) for r in group}
             if n in live and live[n]["local"]]
    if not names:
        return []
    base, _ = base_for(repo, pref)
    pruned = []
    for name in names:
        if not contained(repo, base, name):
            continue
        # Local only: containment was asked of the local branch, and a remote
        # copy holding work the base lacks is still work (`discard.drop`).
        deleted, tag, msg = discard.drop(repo, name, remote=False)
        if deleted:
            pruned.append(name)
            log.info("pruned merged branch %s in %s%s", name, repo,
                     f" (kept as {tag})" if tag else "")
        else:
            log.info("left merged branch %s in %s: %s", name, repo, msg)
    return pruned


def _full_ref(repo, ref: str) -> str:
    """Whatever `rev-parse --symbolic-full-name` makes of a ref.

    Often not a ref name at all, and both callers below are written to act only
    on the `refs/...` prefixes they recognise rather than on whatever comes
    back. It exits *zero with empty output* when a refname is ambiguous -- a
    branch and a tag sharing a name -- and returns the bare word "HEAD" when
    the checkout is detached. Treating either of those as an answer is how the
    naming below used to start guessing.
    """
    r = _git(repo, "rev-parse", "--symbolic-full-name", ref)
    return r.stdout.strip() if r.returncode == 0 else ""


def base_name(repo, ref: str) -> str:
    """The branch a base ref names.

    `origin/HEAD` is a symbolic ref: splitting it on "/" gives "HEAD" rather
    than the branch it points at, which has already caused one landing to be
    refused. So resolve it to a full ref name and strip only what qualifies
    it -- the remote it came from, or `refs/heads/`.

    Taking the last segment instead was a second bug of the same shape: a
    branch name may hold slashes, and the trader's base
    `origin/research/point-in-time-universe` was reported as `universe`, which
    names no branch anyone can look up or measure against. So when the ref
    cannot be resolved -- ambiguous, detached, a wedged repository -- it is
    named exactly as it was asked for rather than chopped into a guess. An
    unlovely name that resolves beats a tidy one that does not.
    """
    full = _full_ref(repo, ref)
    for prefix in ("refs/heads/", "refs/tags/"):
        if full.startswith(prefix):
            return full[len(prefix):]
    if full.startswith("refs/remotes/"):
        # refs/remotes/<remote>/<branch>, and a remote name holds no slash,
        # so one split takes the remote off and leaves the rest intact.
        rest = full[len("refs/remotes/"):]
        return rest.split("/", 1)[1] if "/" in rest else rest
    return ref


def base_for(repo, prefer: str = "") -> tuple[tuple, str]:
    """Every ref that is the base, and the one name they all go by.

    `worktrees.base_ref` answers a different question -- what to *cut* new work
    from -- and for that it rightly prefers `origin/main`: fresh origin is
    where a new branch should start. Asked instead what a finished branch has
    already reached, one ref is not enough, because the base has two copies and
    they drift apart in both directions.

    Landing fast-forwards the *local* branch and deliberately does not push, so
    origin falls one commit behind per landing. Measured rather than supposed:
    origin/main twelve landings behind local main, and three branches whose
    commits were every one of them on main announced as "3 finished tasks on
    unmerged branches (21 commits)" -- one of those branches being main's own
    tip. That number reaches the dashboard, `silkworm status`, and the nightly
    ideator, which was told those gaps were "fixed on those branches and not on
    the base you are reading" about code sitting on the base it was reading.

    Preferring the local copy instead would only have turned the error round:
    a branch merged on the forge lands on `origin/main` alone, and every task
    fetches origin when its worktree is made, so that case is no rarer. Both
    refs are the same branch under the same name, so the row can name it and
    measure against all of it -- and `ahead` counts what no copy contains.
    """
    ref = worktrees.base_ref(repo, fetch=False, prefer=prefer)
    name = base_name(repo, ref)
    full = _full_ref(repo, ref)
    refs = []
    local = f"refs/heads/{name}"
    if _git(repo, "rev-parse", "--verify", "--quiet", local).returncode == 0:
        refs.append(local)
    if full.startswith("refs/remotes/") and full not in refs:
        refs.append(full)
    # Nothing resolved -- a tag, a detached checkout, a repository git could
    # not be run against. The ref as asked for is then the only thing the name
    # can mean, so naming and measuring still agree.
    return tuple(refs) or (ref,), name



def check_base(repo, branch: str) -> dict:
    """Whether `branch` can be a project's base: {ok, error, warning, default}.

    Refused when it names no branch here or on origin -- tasks would be cut
    from a fallback nobody chose. Allowed with a warning when everything on it
    is already on the default branch: that is a research branch that has been
    merged and left named, which is what trader's
    `research/point-in-time-universe` was for weeks, and every landing in
    between was refused because the checkout was on main. Read-only.
    """
    branch = (branch or "").strip()
    out = {"ok": False, "error": "", "warning": "", "default": ""}
    if not branch:
        out["error"] = "name a branch, or clear it to use the default"
        return out
    fmt = _git(repo, "check-ref-format", "--branch", branch)
    if fmt.returncode != 0:
        out["error"] = f"{branch!r} is not a valid branch name"
        return out
    have = [ref for ref in (f"refs/heads/{branch}", f"refs/remotes/origin/{branch}")
            if _git(repo, "rev-parse", "--verify", "--quiet", ref).returncode == 0]
    if not have:
        out["error"] = f"there is no branch {branch!r} in {repo}, locally or on origin"
        return out
    refs, default = base_for(repo)
    out.update(ok=True, default=default)
    if branch == default:
        return out
    if any(_git(repo, "merge-base", "--is-ancestor", have[0], ref).returncode == 0
           for ref in refs if ref not in have):
        out["warning"] = (f"{branch} is already merged into {default} -- it holds "
                          f"nothing {default} lacks, so tasks would build on and land "
                          f"onto a branch that has stopped moving instead of {default}. "
                          f"Clear the base to use {default}.")
    return out

def line(rows) -> str:
    """One line for `silkworm status` and the Slack-facing summary.

    A row whose count is None is counted as a branch and not as commits: git
    refused to measure it, and quietly folding that in as a zero would make the
    summary agree with the bug it is reporting.
    """
    if not rows:
        return ""
    counted = [r.get("commits") for r in rows if r.get("commits") is not None]
    unknown = len(rows) - len(counted)
    size = []
    if counted or not unknown:
        total = sum(counted)
        size.append(f"{total} commit{'s' if total != 1 else ''}")
    if unknown:
        size.append(f"{unknown} unmeasured")
    return (f"{len(rows)} finished task{'s' if len(rows) != 1 else ''} on "
            f"unmerged branch{'es' if len(rows) != 1 else ''} "
            f"({', '.join(size)})")
