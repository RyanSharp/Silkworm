"""Run Silkworm's regression suite: every test_* in tests/test_*.py.

    python3 tests/run.py                 # the whole suite (`silkworm test`)
    python3 tests/run.py test_health     # only these files' tests

Discovery and its guards are in harness.collect(). Anything that makes the
list of tests untrustworthy -- no tests, an empty test file, a def a __main__
guard hides, a name defined twice in a file or once in each of two -- fails the
run before a single test runs, even when only some files were asked for.
"""

import contextlib
import os
import shutil
import signal
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


class Interrupted(BaseException):
    """SIGTERM or SIGHUP mid-run. A BaseException other than SystemExit, so
    the per-test catch below cannot swallow it and carry on regardless."""


PREFIX = "silkworm-tests-"
OWNER = ".owner-pid"


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:          # exists, someone else's
        return True
    return True


def sweep_dead_roots(tmp=None) -> list:
    """Remove roots left by runs that were SIGKILLed -- a verification timeout
    or a stopped turn's follow-up kill -- and only those: a root whose owner
    file names a process that no longer exists. A root without that file (made
    before this existed, or by anything else) is never touched, and a live
    run's root never is."""
    tmp = Path(tmp or tempfile.gettempdir())
    gone = []
    try:
        entries = list(tmp.glob(PREFIX + "*"))
    except OSError:
        return gone
    for d in entries:
        if d.is_symlink() or not d.is_dir():
            continue
        try:
            pid = int((d / OWNER).read_text().strip())
        except (OSError, ValueError):
            continue
        if pid > 0 and pid != os.getpid() and not _alive(pid):
            shutil.rmtree(d, ignore_errors=True)
            gone.append(d)
    return gone


@contextlib.contextmanager
def scratch_root():
    """One temp folder for the whole run, gone when the run ends -- however.

    The suite makes thousands of scratch folders, git repos and fake stores,
    almost all through tempfile, and removed almost none of them: about 10 GB
    a day of /var/folders on the mini. Rather than ask every test to tidy up,
    the run hands every one of them a temp dir inside this root. tempfile reads
    `tempfile.tempdir` in this process and TMPDIR in every child it starts
    (git, a fake claude, a booted bot), so both point here; task worktrees and
    Xcode's DerivedData are redirected here too, so no test can reach the real
    ones. The root is removed on a pass, a failure, an exception, Ctrl-C,
    SIGTERM or SIGHUP. Only SIGKILL can leave it behind -- and the next run
    removes it, by the pid it records (sweep_dead_roots).
    """
    sweep_dead_roots()
    root = Path(tempfile.mkdtemp(prefix=PREFIX)).resolve()
    (root / OWNER).write_text(str(os.getpid()))
    saved_env, saved_dir = os.environ.get("TMPDIR"), tempfile.tempdir
    saved_sig = {}

    def interrupted(signum, _frame):
        raise Interrupted(signal.Signals(signum).name)

    for s in (signal.SIGTERM, signal.SIGHUP):
        try:
            saved_sig[s] = signal.signal(s, interrupted)
        except (ValueError, OSError):          # not the main thread
            pass
    # Ctrl-C too, explicitly. A process started with SIGINT ignored -- any
    # shell's `cmd &` background job does that, and so did the parallel and
    # full-suite runs -- inherits SIG_IGN, and Python then never installs its
    # KeyboardInterrupt handler: a Ctrl-C was silently dropped, the run carried
    # on until something SIGKILLed it, and the root stayed behind.
    try:
        saved_sig[signal.SIGINT] = signal.signal(signal.SIGINT, signal.default_int_handler)
    except (ValueError, OSError):
        pass
    os.environ["TMPDIR"] = str(root)
    tempfile.tempdir = str(root)
    try:
        yield root
    finally:
        # A second Ctrl-C or SIGTERM while this runs must not cut it short.
        quiet = {}
        for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            try:
                quiet[s] = signal.signal(s, signal.SIG_IGN)
            except (ValueError, OSError):
                pass
        try:
            tempfile.tempdir = saved_dir
            if saved_env is None:
                os.environ.pop("TMPDIR", None)
            else:
                os.environ["TMPDIR"] = saved_env
            shutil.rmtree(root, ignore_errors=True)
            if root.exists():                   # a child was still writing; once more
                shutil.rmtree(root, ignore_errors=True)
        finally:
            for s, h in quiet.items():
                signal.signal(s, saved_sig.get(s, h))


def main(argv) -> int:
    with scratch_root() as root:
        import harness   # after the root is in place: nothing may predate it
        import worktrees
        worktrees.ROOT = root / "worktrees"
        worktrees.DERIVED_DATA = root / "DerivedData"
        try:
            return run(harness, argv)
        except (Interrupted, KeyboardInterrupt) as exc:
            print(f"\ninterrupted by {exc or 'Ctrl-C'}; scratch removed")
            return 130


def run(harness, argv) -> int:
    tests, problems = harness.collect()
    if problems:
        for p in problems:
            print(f"  ✘ {p}")
        print(f"\nthe suite cannot be trusted to run every test: {len(problems)} problem(s)")
        return 1
    if argv:
        wanted = {a[:-3] if a.endswith(".py") else a for a in (Path(a).name for a in argv)}
        known = {p.stem for p in harness.suite_files()}
        unknown = sorted(wanted - known)
        if unknown:
            print(f"  ✘ no such test file: {', '.join(unknown)}")
            return 1
        tests = [t for t in tests if t.__module__ in wanted]
    for t in tests:
        try:
            t()
        except (Exception, SystemExit) as exc:     # a sys.exit(0) must not end the run green
            harness.FAILED.append(f"{t.__name__} raised {exc!r}")
            print(f"  ✘ {t.__name__} raised {exc!r}")
    print(f"\n{len(harness.PASSED)} passed, {len(harness.FAILED)} failed")
    for f in harness.FAILED:
        print(f"  FAILED: {f}")
    return 1 if harness.FAILED else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
