"""Give a queued task its own checkout, so it cannot disturb yours.

A queued task used to run in the repository you work in. That meant it could
leave your working tree dirty, half-edited or on another branch, and it had to
queue behind any conversation about the same repo -- two agents in one checkout
fight over more than files, since one running `git checkout` moves the ground
under the other.

A worktree is a second working tree over the same object store: its own files
and its own branch, sharing history. So a task gets somewhere private to work,
your checkout is untouchable from it, and the two no longer serialise.

Deliberately *not* used for conversations. A worktree cannot see uncommitted
work in your main tree, so "fix the thing I'm working on" would find nothing
there. Isolation is right for self-contained work and wrong for iterating with
you -- so each task records that decision when it is made (`isolate` in
tasks.py). It is not read off `driver`: a restart hands an orphaned Slack
message to the queue runner so it is not lost, and being run by the runner must
not change where it runs.

Nothing here destroys work: a worktree holding uncommitted changes is left on
disk and reported rather than removed. A project's generated paths -- files its
own build rewrites, like Cadence's Info.plists -- are not work, and are put back
as committed when a task checkout goes (see `changes`).
"""

import logging
import shutil
import subprocess
import threading
import time
from pathlib import Path

import discard

log = logging.getLogger("silkworm.worktrees")

#: Outside any repository, so it is never scanned, committed or walked by a
#: task that thinks it is looking at its own project.
ROOT = Path.home() / "workspace" / ".worktrees"

#: Where Xcode puts a project's build output: one `<Project>-<hash>` folder per
#: checkout, named for nothing a person would recognise. A task checkout of an
#: iOS project leaves several GB here, and nothing else ever removes it once
#: the checkout is gone -- 129 GB of folders for task copies that no longer
#: existed, before release() started taking them with it.
DERIVED_DATA = Path.home() / "Library" / "Developer" / "Xcode" / "DerivedData"

BRANCH_PREFIX = "silkworm/"
SEP = "--"          # repo name and task id both contain '-' and '_'


def _git(cwd, *args, timeout: int = 180):
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True,
                          text=True, timeout=timeout)


def is_repo(path) -> bool:
    """True for a repo root, including another worktree (.git is a file there)."""
    try:
        return (Path(path) / ".git").exists()
    except Exception:
        return False


def base_ref(repo, fetch: bool = True, prefer: str = "",
             fallback: str = "HEAD") -> str:
    """What to branch from: `prefer` if it exists, else the default branch.

    A project is not always working on main. The trader sits on a research
    branch eighteen commits ahead of it, and branching off main there would
    quietly drop all of that and build on the wrong baseline -- so a project
    can name its own base. Fresh main stays the default, per the usual rule
    about not stacking branches.

    Fetch is best-effort: being offline should mean branching from a slightly
    stale base, not failing to start the task at all.

    The remote-tracking ref is preferred, but only while it is actually the
    more advanced of the two -- see `_local_if_ahead`.

    `fallback` is what comes back when none of the candidates exist, and it is
    the caller's call because the two callers want opposite things. Starting a
    task from "HEAD" is a fine last resort -- somewhere to branch from beats
    not running at all. Landing onto it is not: see merge.land, which asks for
    "" so it can refuse instead of guessing.
    """
    if fetch:
        try:
            _git(repo, "fetch", "--quiet", "origin", timeout=60)
        except Exception:
            log.info("fetch failed for %s; branching from what is local", repo)
    candidates = []
    if prefer:
        candidates += [f"origin/{prefer}", prefer]
    candidates += ["origin/HEAD", "origin/main", "origin/master", "main", "master"]
    for ref in candidates:
        if _git(repo, "rev-parse", "--verify", "--quiet", ref).returncode == 0:
            return _local_if_ahead(repo, ref)
    return fallback


def _local_if_ahead(repo, ref: str) -> str:
    """`ref`, unless the local branch under it has commits the remote lacks.

    Preferring the remote is right when it is the more advanced of the two,
    which is the normal case: it is what everyone else can see. It is wrong
    when the local branch is ahead, and that happens routinely -- landing
    fast-forwards the local base, and publishing it is the project's choice, so
    a project that does not publish (or whose push was refused) has landed work
    that exists only here.

    Cutting the next task from the remote then hands it a baseline missing work
    that has already landed. Measured: origin twelve commits behind local main,
    and two tasks independently implementing the same fix because neither could
    see the other's landing.

    Strictly ahead only. If the two have diverged -- each holding commits the
    other does not -- the remote is still the shared truth, and branching from
    local would build on something nobody else has.
    """
    if not ref.startswith("origin/"):
        return ref
    # `origin/HEAD` is symbolic: it names `origin/main`, not a branch called
    # HEAD, so the local counterpart has to be read off what it resolves to.
    resolved = _git(repo, "rev-parse", "--abbrev-ref", ref).stdout.strip() or ref
    name = resolved.split("/", 1)[1] if resolved.startswith("origin/") else resolved
    if not name or name == "HEAD":
        return ref
    if _git(repo, "rev-parse", "--verify", "--quiet", name).returncode != 0:
        return ref
    if _git(repo, "merge-base", "--is-ancestor", resolved, name).returncode != 0:
        return ref        # diverged, or local is behind: the remote still wins
    if _git(repo, "rev-list", "--count",
            f"{resolved}..{name}").stdout.strip() in ("", "0"):
        return ref        # identical, so say it the usual way
    log.info("%s is ahead of %s; branching from the local branch", name, resolved)
    return name


def path_for(repo, task_id: str, label: str = "") -> Path:
    """Where a task's checkout goes. `label` says what it is for.

    The task id is always last: the sweep reads it back out of the directory
    name, so anything in front of it is decoration and anything behind it would
    be mistaken for it.
    """
    name = Path(repo).name + SEP + (label + SEP if label else "") + task_id
    return ROOT / name


def task_of(path) -> str:
    """The task id in a worktree directory name, whatever its label.

    Three names come out of this module: `repo--taskid` for a task's own
    checkout, and `repo--land--taskid` / `repo--review--taskid` for the ones a
    landing and a review borrow. Reading from the front turns the labelled ones
    into "land--tsk_..." or "review--tsk_...", which is no task id; the id is
    always the last segment.
    """
    name = Path(path).name
    return name.rsplit(SEP, 1)[1] if SEP in name else ""


#: `git worktree add` takes a repository-level lock while it writes refs, so
#: two workers starting at once make one of them fail. Creation is a second or
#: two; serialising just that costs nothing and keeps the tasks themselves
#: parallel. Observed directly: three concurrent tasks, two failed to get a
#: worktree and silently fell back to sharing the main checkout.
_create_locks: dict = {}
_create_guard = threading.Lock()


def _repo_create_lock(repo):
    with _create_guard:
        return _create_locks.setdefault(str(Path(repo).resolve()), threading.Lock())


def not_a_base(name: str) -> bool:
    """Whether `name` is a task's branch, which nothing is ever cut from."""
    name = (name or "").strip()
    for prefix in ("refs/heads/", "refs/remotes/origin/", "origin/"):
        if name.startswith(prefix):
            name = name[len(prefix):]
    return name.startswith(BRANCH_PREFIX)


def create(repo, task_id: str, fetch: bool = True, base: str = "") -> Path | None:
    """A fresh worktree for this task, or None if one could not be made.

    Returning None is a soft failure on purpose: the caller falls back to the
    main checkout, which is what happened before this existed.
    """
    repo = Path(repo)
    if not is_repo(repo):
        return None
    path = path_for(repo, task_id)
    if path.exists():
        return path
    ROOT.mkdir(parents=True, exist_ok=True)
    branch = f"{BRANCH_PREFIX}{task_id}"
    if not_a_base(base):
        # Never another task's branch, whoever asks. A branch cut from one
        # carries its unlanded commits, and landing it is refused as stacked
        # -- three trader tasks stranded that way on 2026-12-12. A task that
        # needs another's code waits for it to land (deps.py); its own branch
        # is reattached by attach(), never created from.
        log.warning("not cutting %s from task branch %r; using the project's base",
                    branch, base)
        base = ""
    with _repo_create_lock(repo):
        base = base_ref(repo, fetch, prefer=base)
        r = _git(repo, "worktree", "add", "-b", branch, str(path), base)
        if r.returncode != 0:
            # `worktree add -b` creates the branch first and the working tree
            # second, so a failure at the second step leaves the branch behind
            # -- and a naive retry then fails forever with "a branch named X
            # already exists". Clear it before trying again.
            time.sleep(1.5)
            _git(repo, "worktree", "prune")
            # Through discard, because "the branch already exists" is one of
            # the reasons this step fails -- and then the branch being cleared
            # is not the half-made one, it is somebody's finished work.
            discard.drop(repo, branch)
            r = _git(repo, "worktree", "add", "-b", branch, str(path), base)
        if r.returncode != 0:
            # Still failed: do not leave a half-made branch lying around for a
            # later run to trip over.
            discard.drop(repo, branch)
    if r.returncode != 0:
        # Tail, not head: git puts "Preparing worktree..." progress on stderr,
        # so logging the first 300 characters captured that and hid the actual
        # error underneath it.
        log.warning("could not create a worktree for %s: %s",
                    repo, (r.stderr or "").strip()[-300:])
        return None
    log.info("worktree %s on %s (from %s)", path, branch, base)
    return path


def attach(repo, task_id: str, branch: str, label: str = "land",
           detach: bool = False) -> Path | None:
    """A checkout of an existing branch, for work that has already been done.

    Landing happens after the review, by which time the task's own worktree is
    long released -- but its branch survives. Reattaching the branch rather
    than creating one is what lets the work be rebased and retested later.

    The review needs exactly the same thing, and for a sharper reason: the work
    it has to read was committed inside a worktree that no longer exists, so
    without this it stands in the main checkout and reviews a tree the change
    never reached. `label` is only so that `git worktree list` says which of
    the two a directory is.

    `detach` is for a reader. Git lets one checkout hold a branch, so taking
    it fails whenever another checkout still does -- an implementor's, kept
    because something in it was left uncommitted -- and two Cadence reviews
    failed five times each on exactly that. A review never commits; the
    commit at the branch's tip is all it needs, and that it can always have.
    """
    repo = Path(repo)
    if not is_repo(repo):
        return None
    if _git(repo, "rev-parse", "--verify", "--quiet", branch).returncode != 0:
        return None
    path = path_for(repo, task_id, label)
    if path.exists():
        # Only if it is what was asked for. A directory left behind by a
        # release that could not remove it, or by a prune that dropped the
        # admin entry and not the tree, would otherwise be handed to a review
        # as the work it is auditing -- and the landing, which attaches under
        # a different name, would go ahead and merge on the strength of it.
        if detach:
            # Detached, "what was asked for" is the branch's tip, untouched:
            # an older commit would be reviewed as the current work.
            tip = _git(repo, "rev-parse", branch).stdout.strip()
            ok = (_git(path, "rev-parse", "HEAD").stdout.strip() == tip
                  and not is_dirty(path))
            return path if ok else None
        return path if branch_of(path) == branch else None
    ROOT.mkdir(parents=True, exist_ok=True)
    with _repo_create_lock(repo):
        r = _git(repo, "worktree", "add", *(["--detach"] if detach else []),
                 str(path), branch)
    if r.returncode != 0:
        log.warning("could not attach %s for landing: %s",
                    branch, (r.stderr or "").strip()[-300:])
        return None
    return path


def _real(path) -> str:
    import os
    return os.path.realpath(str(path))


def derived_data_for(worktree, root=None) -> list[Path]:
    """The DerivedData folders Xcode built for projects inside `worktree`.

    Read from each folder's own info.plist (WorkspacePath), never guessed from
    its name: the hash in the name is Xcode's business, and a folder belonging
    to the user's own checkout -- or to a sibling task's -- must never match.
    Folders without a readable info.plist are left alone, as are Xcode's shared
    caches (ModuleCache.noindex and friends) and anything that is not a plain
    directory.
    """
    import plistlib
    root = Path(root or DERIVED_DATA)
    mine = _real(worktree).rstrip("/")
    if not mine or mine == "/":
        return []
    found = []
    try:
        entries = list(root.iterdir())
    except OSError:
        return []
    for d in entries:
        if d.is_symlink() or not d.is_dir() or d.name.endswith(".noindex"):
            continue
        try:
            with open(d / "info.plist", "rb") as f:
                where = plistlib.load(f).get("WorkspacePath")
        except (OSError, ValueError, plistlib.InvalidFileException):
            continue
        if not isinstance(where, str) or not where.startswith("/"):
            continue                # Xcode writes absolute paths; anything else is not ours
        w = _real(where)
        if w == mine or w.startswith(mine + "/"):
            found.append(d)
    return found


def drop_derived_data(worktree, root=None) -> list[Path]:
    """Remove what derived_data_for finds. Only once the checkout itself is gone.

    Called after the worktree has been removed, so nothing can be building into
    these folders any more. Returns what was removed.
    """
    gone = []
    for d in derived_data_for(worktree, root):
        shutil.rmtree(d, ignore_errors=True)
        if not d.exists():
            gone.append(d)
            log.info("removed DerivedData %s for released checkout %s", d.name, worktree)
    return gone


def drop_scratch(repo, path) -> bool:
    """Remove a detached checkout that was only ever read, whatever is in it.

    For checkouts nobody works in -- a base commit run through its suite to
    see whether it fails on its own (basered.py). The suite leaves its
    droppings behind, and release() would keep the tree over them as if they
    were somebody's afternoon; nothing in here can be, since nothing was ever
    written to it but by the suite. Never for a task's own checkout.
    """
    path = Path(path)
    if not path.exists():
        return True
    where = _real(path)
    r = _git(repo, "worktree", "remove", "--force", str(path))
    if r.returncode != 0:
        shutil.rmtree(path, ignore_errors=True)
        _git(repo, "worktree", "prune")
    if path.exists():
        return False
    drop_derived_data(where)
    return True


def main_repo(worktree) -> Path | None:
    """The checkout a worktree belongs to."""
    r = _git(worktree, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if r.returncode != 0:
        return None
    common = Path(r.stdout.strip())          # .../repo/.git
    return common.parent if common.name == ".git" else None


#: Set by the bot: `fn(repo_root) -> [paths]`, the generated paths of the
#: project(s) living in that checkout. A hook rather than an argument so that
#: every caller deciding "does this checkout hold work" -- release, the sweep,
#: a review's reattach, the approve/dismiss handback, landing -- gets the same
#: answer without each having to know which project a directory belongs to.
generated_lookup = None


def generated_for(repo) -> list[str]:
    """The paths a project's own build regenerates, for the project at `repo`.

    Cadence's build rewrites both Info.plists through xcodegen, injecting keys
    that must never be committed. So every finished Cadence checkout looked
    dirty, was kept on disk as "uncommitted work", went on holding its branch
    -- and every landing refused because git will not check a branch out
    twice. Fourteen checkouts had piled up before anyone saw why.
    """
    fn = generated_lookup
    if not fn or not repo:
        return []
    try:
        return [str(p).strip() for p in (fn(Path(repo)) or []) if str(p).strip()]
    except Exception:
        log.exception("could not read the generated paths for %s", repo)
        return []


def _norm(path: str) -> str:
    path = path.strip()
    while path.startswith("./"):
        path = path[2:]
    return path.rstrip("/")


def is_generated(path: str, generated) -> bool:
    """True for a path listed as generated, or inside a listed directory."""
    p = _norm(path)
    for g in generated or ():
        g = _norm(g)
        if g and (p == g or p.startswith(g + "/")):
            return True
    return False


#: Status codes a regenerated file can show: modified, type-changed or
#: deleted, staged or not. Each is put back by `git checkout HEAD -- path`.
#: Not untracked, added, renamed or copied: those are something new, and a
#: new file is somebody's work however it is named.
_REGENERATED = set(" MDT")


def status(worktree, untracked: str = "normal") -> list[tuple[str, str]] | None:
    """(code, path) for every uncommitted entry, or None if git could not say.

    `-z`, so a path with a space or a quote in it comes back as itself rather
    than in git's C-quoting -- a quoted path would never match a generated one.
    """
    r = _git(worktree, "status", "--porcelain", "-z",
             f"--untracked-files={untracked}")
    if r.returncode != 0:
        return None
    out, fields, i = [], r.stdout.split("\0"), 0
    while i < len(fields):
        entry = fields[i]
        i += 1
        if len(entry) < 4:
            continue
        code, path = entry[:2], entry[3:]
        if "R" in code or "C" in code:
            i += 1                        # the next field is where it came from
        out.append((code, path))
    return out


#: Unmerged: a conflict is somebody's half-finished merge, never a build's.
_UNMERGED = ("DD", "AA")


def _ignorable(code: str, path: str, generated) -> bool:
    if "U" in code or code in _UNMERGED:
        return False
    return set(code) <= _REGENERATED and is_generated(path, generated)


def _generated_or_lookup(worktree, generated):
    if generated is not None:
        return list(generated)
    if not generated_lookup:
        return []
    try:
        return generated_for(main_repo(worktree) or worktree)
    except Exception:
        log.exception("could not tell which project %s belongs to", worktree)
        return []


def changes(worktree, generated=None, untracked: str = "normal") -> list[str] | None:
    """The uncommitted work this checkout holds, or None if git could not say.

    The one answer to "is there work in here", shared by everything that has
    to decide whether a checkout may go. The project's generated paths are not
    work: a build made them and the next build makes them again, so they are
    left out -- and only those, only as modifications of a tracked file.
    Untracked files and every other change still count exactly as before.

    `generated=None` asks `generated_lookup` for the project's list.
    `untracked="no"` is tracked changes only, which is what a base checkout's
    dirtiness means; "all" walks into untracked directories.
    """
    entries = status(worktree, untracked)
    if entries is None:
        return None
    generated = _generated_or_lookup(worktree, generated)
    return [p for c, p in entries if not _ignorable(c, p, generated)]


def generated_changes(worktree, generated=None) -> list[str]:
    """The generated paths this checkout holds modified -- the ignored half."""
    entries = status(worktree, "no") or []
    generated = _generated_or_lookup(worktree, generated)
    return [p for c, p in entries if _ignorable(c, p, generated)]


def discard_generated(worktree, generated=None) -> list[str]:
    """Put a task checkout's generated files back as committed. Returns them.

    Only ever for a checkout about to be removed. Never the base checkout:
    there those files hold the injected keys the person's own builds run on.
    """
    paths = generated_changes(worktree, generated)
    if paths:
        r = _git(worktree, "checkout", "HEAD", "--", *paths)
        if r.returncode != 0:
            log.warning("could not restore generated files in %s: %s",
                        worktree, (r.stderr or "").strip()[-200:])
    return paths


def is_dirty(worktree) -> bool:
    """Whether this checkout holds work. A checkout git cannot read is not."""
    return bool(changes(worktree))


def uncommitted(worktree) -> list[str]:
    """Paths with changes that no commit holds: modified, staged, or new and
    not ignored -- less the project's generated files. Empty if the checkout
    is clean or cannot be read."""
    return changes(worktree, untracked="all") or []


def checked_out_at(repo, branch: str) -> Path | None:
    """The checkout that has `branch` checked out, if any does."""
    r = _git(repo, "worktree", "list", "--porcelain")
    if r.returncode != 0:
        return None
    path, want = None, f"branch refs/heads/{branch}"
    for line in r.stdout.splitlines():
        if line.startswith("worktree "):
            path = Path(line[len("worktree "):])
        elif line.strip() == want and path is not None:
            return path
    return None


def free_branch(repo, branch: str, task_id: str) -> tuple[bool, str]:
    """Let go of `branch` where this task's own checkout still holds it.

    Returns (freed, why not). A landing reattaches the branch, and git will
    not check one branch out twice -- so a task checkout kept for holding
    nothing but regenerated files refused every landing as "could not check
    out". That checkout is this task's own and holds no work, so it is
    released here and the landing goes on. One holding real changes is kept,
    as release() always keeps it, and the refusal says where and what.
    """
    holder = checked_out_at(repo, branch)
    if holder is None:
        return False, ""
    own = path_for(repo, task_id)
    try:
        mine = holder.resolve() == own.resolve()
    except OSError:
        mine = False
    if not mine:
        return False, (f"could not check out {branch}: it is checked out in "
                       f"{holder}, which is not this task's own checkout")
    held = changes(holder)
    if held is None:
        return False, (f"could not check out {branch}: it is checked out in "
                       f"{holder}, and git could not say what that checkout holds")
    if held:
        shown = ", ".join(held[:8]) + (f" and {len(held) - 8} more" if len(held) > 8 else "")
        return False, (f"could not check out {branch}: this task's checkout "
                       f"{holder} still holds uncommitted changes ({shown}). "
                       f"Commit or remove them there, then land again.")
    removed, note = release(holder, delete_empty_branch=False)
    if not removed:
        return False, f"could not check out {branch}: its checkout {note}"
    log.info("released %s, which held %s with nothing but generated files",
             holder, branch)
    return True, ""


def branch_of(worktree) -> str:
    r = _git(worktree, "rev-parse", "--abbrev-ref", "HEAD")
    return r.stdout.strip() if r.returncode == 0 else ""


def fork_point(repo, branch: str, base: str = "") -> str:
    """The commit `branch` was cut from, as a sha, or "" if it cannot be found.

    A review needs a fixed point to diff against, and the base *branch* is not
    quite one. The name has to resolve wherever the reviewer happens to be
    standing, and `origin/HEAD` is unset in plenty of repositories -- while a
    reviewer whose opening command errors is back to reading the summary it was
    asked not to trust. A sha always resolves.

    It is also the fork point rather than the base branch's tip, which matters
    because the base moves while a task works: `main..HEAD` read from the main
    checkout would credit this task with other people's commits.
    """
    ref = base_ref(repo, fetch=False, prefer=base)
    r = _git(repo, "merge-base", ref, branch)
    return r.stdout.strip() if r.returncode == 0 else ""


def commits_on(worktree, base: str = "") -> int:
    """How many commits the task actually made.

    The base has to be resolved rather than assumed: `origin/HEAD` is unset in
    plenty of repositories, and rev-list against a ref that does not exist
    fails silently into "no commits" -- which reads as "the task did nothing".
    """
    ref = base
    if not ref:
        repo = main_repo(worktree)
        ref = base_ref(repo, fetch=False) if repo else "HEAD"
    r = _git(worktree, "rev-list", "--count", f"{ref}..HEAD")
    try:
        return int(r.stdout.strip())
    except ValueError:
        return 0


def release(worktree, delete_empty_branch: bool = True) -> tuple[bool, str]:
    """Tidy up after a task. Returns (removed, note for the reply).

    Uncommitted changes are never discarded -- the worktree is left where it is
    and named, because a task's unfinished work is still work.

    `delete_empty_branch` is what the caller knows about whose branch this is.
    The task's own executor knows the run is over and may tidy an empty branch
    away; the sweeper is guessing from a directory name and must not.
    """
    path = Path(worktree)
    if not path.exists():
        drop_derived_data(path)      # gone already; its build output need not stay
        return True, ""
    branch = branch_of(path)
    if is_dirty(path):
        return False, (f"left in place with uncommitted changes: `{path}` "
                       f"(branch `{branch}`)")
    repo = main_repo(path)
    made = commits_on(path, base_ref(repo, fetch=False) if repo else "")
    # What is left is regenerated build output, which `worktree remove` would
    # otherwise refuse over. Put it back as committed first; nothing else.
    discard_generated(path)
    where = _real(path)
    if repo:
        r = _git(repo, "worktree", "remove", str(path))
        if r.returncode != 0:
            log.warning("worktree remove failed: %s", (r.stderr or "").strip()[:200])
            return False, f"could not be removed: `{path}`"
    else:
        shutil.rmtree(path, ignore_errors=True)
        if path.exists():
            return False, f"could not be removed: `{path}`"
    # The checkout is gone; its Xcode build output would otherwise outlive it
    # by months, several GB at a time.
    drop_derived_data(where)
    if made:
        return True, f"branch `{branch}` ({made} commit{'s' if made != 1 else ''})"
    # A branch with nothing on it is not work, it is litter. Left alone they
    # accumulate one per run and make `git branch` useless. Two separate
    # things have to hold before one goes. The caller must be entitled to say
    # so -- the task's own executor knows the run is over, while the sweeper is
    # guessing from a directory name and must not. And discard checks that
    # claim against the refs rather than trusting the commit count above it:
    # `made` is counted from a base that has to be resolved, and a base that
    # resolves to nothing has read as "the task did nothing" before now.
    if delete_empty_branch and repo and branch.startswith(BRANCH_PREFIX):
        discard.drop(repo, branch)
    return True, ""


#: Nothing is swept until it has been sitting around this long. A genuinely
#: orphaned worktree is never urgent -- it costs some disk until the next pass
#: -- while a young one is very likely still being worked in. The sweep runs on
#: a guess (a task id parsed out of a directory name), and an hour of patience
#: is what stops that guess from costing anyone their afternoon.
MIN_AGE_S = 3600


def age_s(path) -> float:
    """How long ago this worktree was made, by the most recent evidence.

    Deliberately optimistic: whichever of the timestamps looks newest wins, so
    a tree the filesystem is unsure about is treated as young and left alone.
    """
    try:
        st = Path(path).stat()
    except OSError:
        return 0.0
    newest = max(st.st_mtime, st.st_ctime, getattr(st, "st_birthtime", 0))
    return max(0.0, time.time() - newest)


#: Held checkouts already named in the log. Two of these were announced 508
#: times over six days -- every half hour, to nobody, with nothing able to act
#: on the line. That is not reporting. The standing answer is holding.py, which
#: puts them in `silkworm status` and the dashboard where they can be looked at
#: on purpose; this set reduces the log to the one line that is actually news,
#: the first time a sweep meets a tree it must leave behind.
_announced: set = set()


def sweep(keep: set, min_age_s: float = MIN_AGE_S) -> int:
    """Remove worktrees no live task owns. Never touches a dirty one.

    A restart orphans whatever was running, and an orphaned worktree is
    invisible: it costs disk and clutters `git worktree list` while looking
    like nothing at all.

    Three things hold the sweep off, because it is guessing and the cost of
    guessing wrong is somebody's uncommitted afternoon: `keep` (the caller
    knows a task still owns this), a dirty tree, and youth. And it never
    deletes the branch -- an agent that has just committed and is running a
    long test suite has a clean tree for minutes at a time, which is exactly
    when losing both the checkout and the branch costs the most.
    """
    if not ROOT.exists():
        return 0
    # A tree that is never going to be swept does not become more urgent by
    # being mentioned again. Forget the ones that have gone, so a checkout
    # recreated and dirtied afresh is announced once more.
    here = {str(p) for p in ROOT.iterdir()}
    _announced.intersection_update(here)
    removed = 0
    for path in ROOT.iterdir():
        if not path.is_dir() or SEP not in path.name:
            continue
        # From the right, through task_of. A labelled checkout is
        # `<repo>--land--<id>` or `<repo>--review--<id>`, and splitting from the
        # front read the task id as "land--<id>", which matches no keep set.
        # One parse, shared with holding.py, so the two cannot disagree about
        # whose checkout this is. That fixes the parse, not the protection: a
        # landing's task is already done, so it is in no keep set however it is
        # spelled, and a clean landing checkout older than min_age_s can still
        # go. Claiming it while in use is tsk_68a2886ea0's fix, not yet landed.
        if task_of(path) in keep:
            continue
        if age_s(path) < min_age_s:
            continue
        if is_dirty(path):
            if str(path) not in _announced:
                _announced.add(str(path))
                log.info("leaving orphaned worktree with uncommitted work: %s "
                         "(it is listed by `silkworm status`)", path)
            continue
        ok, _ = release(path, delete_empty_branch=False)
        removed += int(ok)
        if ok:
            log.info("swept orphaned worktree %s", path)
    return removed
