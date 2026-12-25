"""The suite itself: every module imported, every test run.

Run by tests/run.py with every other tests/test_*.py; see tests/harness.py."""

from harness import *  # noqa: F401,F403


# --- a module used but never imported ----------------------------------------
# `retry` was used in fail_or_retry and never imported, so every transient
# failure raised NameError instead of being requeued. Its own tests passed:
# they exercised retry.py directly and checked bot.py as *text*, which cannot
# tell a used name from an imported one.

def test_modules_are_imported():
    print("\nevery module a file uses is imported")
    siblings = {p.stem for p in BASE.glob("*.py")}
    for path in sorted(BASE.glob("*.py")):
        tree = ast.parse(path.read_text())
        imported, bound = set(), set()
        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                imported |= {(a.asname or a.name).split(".")[0] for a in n.names}
            elif isinstance(n, ast.ImportFrom):
                imported |= {a.asname or a.name for a in n.names}
            elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                bound.add(n.name)
            elif isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store):
                bound.add(n.id)
            elif isinstance(n, ast.arg):
                bound.add(n.arg)
        used = {n.value.id for n in ast.walk(tree)
                if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name)}
        missing = sorted((used & siblings) - imported - bound - {path.stem})
        check(f"{path.name} imports every sibling module it uses", not missing,
              f"uses but never imports: {', '.join(missing)}")

    # And every test this file defines is actually run. The list below __main__
    # used to be hand-maintained, so a test could be written, pass on its own, and never
    # run in the suite -- which is how test_every_open_state_has_a_button first
    # went in: 970 checks passed without it. A test nothing calls is worse than
    # no test, because it reads as cover.
    # Every tests/test_*.py, read as source: top level, class bodies and
    # module-level blocks, not every nested def -- a helper named test_* inside
    # another test is not a test. async too -- a plain FunctionDef check would
    # let `async def test_x` past, and the runner cannot await one anyway.
    names = [n for path in suite_files() for n in defined_tests(ast.parse(path.read_text()))]
    # Names the runner actually discovers, not every name defined: the list
    # below __main__ was replaced by discover(), and a def that lands below the
    # guard is still not bound when it looks.
    listed = {fn.__name__ for fn in discover()}
    check("this file defines tests at all", len(names) > 40, f"found {len(names)}")
    # Python takes the last of two same-named defs and says nothing. That is a
    # silent regression with a green suite -- the shadowed test simply stops
    # running -- and a set of names cannot see it.
    dupes = sorted({n for n in names if names.count(n) > 1})
    check("no test is defined twice", not dupes,
          f"shadowed, so only the last one runs: {', '.join(dupes)}")
    unrun = sorted(set(names) - listed)
    check("every test this file defines is one the runner discovers", not unrun,
          f"defined but never run: {', '.join(unrun)}")


# --- no test is defined and then never run ------------------------------------
# For as long as the suite ran a hand-written list, a test added to this file
# but left off that list never ran, said nothing about it, and left the total
# looking healthy. Discovery removed the list; this covers the last way a test
# defined here could still fail to run.

def test_every_test_runs():
    print("\nevery test defined here is actually run")
    # Each file's tests, read back from its source. A name in two files counts
    # twice here, which is as much a shadowing as two defs in one file.
    defined = [n for path in suite_files() for n in defined_tests(ast.parse(path.read_text()))]
    # Without this, a parse that found nothing would leave the check below
    # passing over an empty list.
    check("this file's tests can be read back from its source", len(defined) > 1,
          "found no test definitions to compare against")
    dupes = sorted({n for n in defined if defined.count(n) > 1})
    check("no test is defined twice, shadowing the earlier one", not dupes,
          f"defined more than once: {', '.join(dupes)}")
    missing = sorted(set(defined) - {fn.__name__ for fn in discover()})
    check("every test_* defined in this file is discovered and run", not missing,
          f"never runs: {', '.join(missing)} — defined below the __main__ guard?")


# --- the run's scratch is removed, however the run ends ----------------------
# The suite made thousands of temp folders, git repos and fake stores and
# removed almost none: ~30 GB in /var/folders on the mini, ~10 GB a day.
# tests/run.py now gives the whole run one root and removes it at the end. These
# run the real run.main in a child, with a stand-in test list, and look for the
# root afterwards -- after a pass, a failed check, an exception, sys.exit, a
# SIGTERM and a Ctrl-C.

_SCRATCH_DRIVER = r'''
import os, subprocess, sys, tempfile, time
sys.path.insert(0, sys.argv[1])
import harness, run
mode = sys.argv[2]

def test_scratch():
    d = tempfile.mkdtemp()
    open(os.path.join(d, "f"), "w").write("x")
    child = subprocess.run([sys.executable, "-c", "import tempfile; print(tempfile.mkdtemp())"],
                           capture_output=True, text=True).stdout.strip()
    import worktrees
    print("ROOT", tempfile.gettempdir(), flush=True)
    print("MADE", d, flush=True)
    print("CHILD", child, flush=True)
    print("WT", worktrees.ROOT, worktrees.DERIVED_DATA, flush=True)
    if mode == "fail":
        harness.check("a failing check", False)
    elif mode == "raise":
        raise RuntimeError("boom")
    elif mode == "exit":
        sys.exit(0)
    elif mode == "wait":
        print("WAITING", flush=True)
        time.sleep(60)

harness.collect = lambda: ([test_scratch], [])
sys.exit(run.main([]))
'''


def _scratch_run(mode, sig=None, sigint_ignored=False):
    import signal as _signal
    drv = Path(tempfile.mkdtemp()) / "driver.py"
    drv.write_text(_SCRATCH_DRIVER)
    # sigint_ignored: start the run the way a shell's `cmd &` does, with
    # SIGINT already SIG_IGN -- Python then installs no Ctrl-C handler of its own.
    pre = (lambda: _signal.signal(_signal.SIGINT, _signal.SIG_IGN)) if sigint_ignored else None
    p = subprocess.Popen([sys.executable, str(drv), str(TESTS), mode], preexec_fn=pre,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    lines = []
    if sig is not None:
        deadline = time.time() + 30
        while time.time() < deadline:
            line = p.stdout.readline()
            if not line:
                break
            lines.append(line)
            if line.startswith("WAITING"):
                p.send_signal(sig)
                break
    try:
        out, _ = p.communicate(timeout=60)
    except subprocess.TimeoutExpired:
        p.kill()
        out, _ = p.communicate()
    out = "".join(lines) + (out or "")
    seen = {}
    for line in out.splitlines():
        k, _, v = line.partition(" ")
        if k in ("ROOT", "MADE", "CHILD", "WT"):
            seen[k] = v
    return p.returncode, seen, out


def test_the_run_removes_its_scratch_however_it_ends():
    import signal as _signal
    print("\nthe run's temp root is gone afterwards: pass, failure, exception, exit, SIGTERM, Ctrl-C,"
          " and Ctrl-C to a run started in the background (SIGINT inherited as ignored)")
    outer = Path(tempfile.gettempdir()).resolve()
    cases = [("pass", None, 0, False), ("fail", None, 1, False), ("raise", None, 1, False),
             ("exit", None, 1, False), ("wait", _signal.SIGTERM, None, False),
             ("wait", _signal.SIGINT, None, False), ("wait", _signal.SIGINT, None, True)]
    for mode, sig, want_rc, bg in cases:
        what = mode if sig is None else _signal.Signals(sig).name
        what += " (SIGINT inherited ignored)" if bg else ""
        rc, seen, out = _scratch_run(mode, sig, sigint_ignored=bg)
        root = seen.get("ROOT", "")
        check(f"{what}: the test ran inside a fresh root", bool(root) and Path(root) != outer
              and Path(root).name.startswith("silkworm-tests-"), out[-600:])
        if not root:
            continue
        check(f"{what}: its folders, and a child process's, were made inside the root",
              seen.get("MADE", "").startswith(root + "/") and seen.get("CHILD", "").startswith(root + "/"),
              str(seen))
        wt = seen.get("WT", "").split()
        check(f"{what}: task worktrees and DerivedData point inside the root, not the real ones",
              len(wt) == 2 and all(w.startswith(root + "/") for w in wt), str(seen))
        check(f"{what}: the root is gone afterwards", not Path(root).exists(), root)
        if want_rc is not None:
            check(f"{what}: exits {want_rc}", rc == want_rc, f"rc={rc}\n{out[-600:]}")
        else:
            check(f"{what}: a signalled run does not exit green", rc != 0, f"rc={rc}")
            # it ended on the signal, not on a SIGKILL after the driver's 60s sleep
            check(f"{what}: the run stopped on the signal itself", rc != -9, f"rc={rc}\n{out[-600:]}")


def test_a_killed_runs_root_is_removed_by_the_next():
    import signal as _signal
    import run as R
    print("\na SIGKILLed run's root goes at the next run; nothing else does")
    rc, seen, out = _scratch_run("wait", _signal.SIGKILL)
    root = seen.get("ROOT", "")
    check("a SIGKILLed run leaves its root (nothing can catch SIGKILL)",
          bool(root) and Path(root).exists(), out[-400:])
    tmp = Path(root).parent if root else Path(tempfile.mkdtemp())
    foreign = tmp / (R.PREFIX + "noowner"); foreign.mkdir(exist_ok=True)
    (foreign / "keep").write_text("x")
    live = tmp / (R.PREFIX + "live"); live.mkdir(exist_ok=True)
    (live / R.OWNER).write_text(str(os.getppid()))   # alive, and not this process
    other = tmp / "not-ours"; other.mkdir(exist_ok=True)
    (other / R.OWNER).write_text("999999")
    gone = R.sweep_dead_roots(tmp)
    check("the next run removes it", bool(root) and not Path(root).exists(), str(gone))
    check("a root with no owner file is kept", foreign.exists())
    check("a live run's root is kept", live.exists())
    check("a folder not named like a root is kept", other.exists())
