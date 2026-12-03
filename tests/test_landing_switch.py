"""Landing into a checkout parked on another branch.

Mondays' fix for its own failing main (tsk_90ccef3504) passed review on
2026-11-29 and was refused with "the checkout is on 'android-1.0', not 'main'",
in a checkout with nothing uncommitted in it. A clean checkout nobody is using
is switched to the base for the merge and put back; a dirty one, or one in use,
is still refused.

Run by tests/run.py with every other tests/test_*.py; see tests/harness.py."""

from harness import *  # noqa: F401,F403
import contextlib
import time
from claude_runner import ClaudeStopped


def _mondays_rig():
    """A repo whose checkout sits clean on android-1.0, and a fix for main."""
    root = Path(tempfile.mkdtemp())
    repo = root / "repo"; repo.mkdir()

    def g(cwd, *a):
        return subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t",
                               *a], cwd=str(cwd), capture_output=True, text=True)

    g(repo, "init", "-q", "-b", "main")
    (repo / "v.txt").write_text("1\n")
    # A file each build rewrites, the way Cadence's Info.plists are: modified
    # in the checkout, configured as generated, the same on both branches.
    (repo / "Info.plist").write_text("committed\n")
    g(repo, "add", "-A"); g(repo, "commit", "-qm", "base")
    # The Android branch differs from main, so checking main out really does
    # change the tree -- otherwise "it was put back" could not be told apart
    # from "it never moved".
    g(repo, "checkout", "-q", "-b", "android-1.0")
    (repo / "android.txt").write_text("kotlin\n")
    g(repo, "add", "-A"); g(repo, "commit", "-qm", "android")
    (repo / "Info.plist").write_text("injected keys\n")

    def fix(name="silkworm/tsk_90ccef3504"):
        wt = root / name.replace("/", "_")
        g(repo, "worktree", "add", "-q", "-b", name, str(wt), "main")
        (wt / "fix.txt").write_text("the fix for main\n")
        g(wt, "add", "-A"); g(wt, "commit", "-qm", name)
        return wt, name

    return root, repo, g, fix


def _on(g, repo):
    return g(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip()


def test_a_clean_checkout_on_another_branch_is_switched_and_put_back():
    import merge as M, verify as V
    print("\nlanding into a clean checkout parked on another branch (the Mondays case)")
    root, repo, g, fix = _mondays_rig()
    main_was = g(repo, "rev-parse", "main").stdout.strip()
    android_was = g(repo, "rev-parse", "android-1.0").stdout.strip()
    wt, name = fix()
    seen = []

    def tests(cwd):
        if str(cwd) == str(repo):
            seen.append((_on(g, repo), (repo / "fix.txt").exists()))
        return V.run("true", cwd)

    # Without a switch hook it refuses exactly as it did on 2026-11-29.
    r = M.land(wt, repo, name, "main", tests, generated=["Info.plist"])
    check("with no switch hook it is still refused as base-branch",
          not r["landed"] and r["stage"] == "base-branch"
          and "android-1.0" in r["detail"], str(r)[:300])

    asked = []
    r = M.land(wt, repo, name, "main", tests, generated=["Info.plist"],
               switch=lambda: asked.append(1) or None)
    check("the clean, unused checkout lands",
          r.get("landed") is True, f"{r.get('stage')}: {str(r.get('detail'))[:300]}")
    check("main holds the fix",
          g(repo, "rev-parse", "main").stdout.strip()
          == g(repo, "rev-parse", name).stdout.strip() != main_was)
    check("the post-merge suite ran in the checkout on main, with the fix",
          seen == [("main", True)], str(seen))
    check("the checkout is back on android-1.0", _on(g, repo) == "android-1.0")
    check("android-1.0 itself did not move",
          g(repo, "rev-parse", "android-1.0").stdout.strip() == android_was)
    check("its own tree is back: the Android file is there, the fix is not",
          (repo / "android.txt").exists() and not (repo / "fix.txt").exists())
    check("the regenerated file kept its local copy across both switches",
          (repo / "Info.plist").read_text() == "injected keys\n")
    check("the result says it switched and put it back",
          r.get("switched_from") == "android-1.0" and r.get("returned") is True
          and "put back" in r.get("detail", ""), str(r)[:300])
    check("whether it was in use was asked before the suite, before switching, "
          "and before switching back",
          len(asked) == 3, str(asked))


def test_a_switched_landing_that_breaks_main_is_reset_and_put_back():
    import merge as M, verify as V
    print("\na switched landing that breaks main is reset, and the checkout put back")
    root, repo, g, fix = _mondays_rig()
    main_was = g(repo, "rev-parse", "main").stdout.strip()
    wt, name = fix()
    r = M.land(wt, repo, name, "main",
               lambda cwd: V.run("true" if str(cwd) != str(repo) else "false", cwd),
               generated=["Info.plist"], switch=lambda: None)
    check("refused after the merge",
          not r["landed"] and r["stage"] in ("tests-after-merge", M.CHECKOUT_FAILING),
          str(r)[:300])
    check("main is back where it was", g(repo, "rev-parse", "main").stdout.strip() == main_was)
    check("and the checkout is back on android-1.0",
          _on(g, repo) == "android-1.0" and r.get("returned") is True, str(r)[:300])


def test_a_dirty_checkout_on_another_branch_is_still_refused():
    import merge as M, verify as V
    print("\na checkout on another branch with uncommitted work is not switched")
    root, repo, g, fix = _mondays_rig()
    main_was = g(repo, "rev-parse", "main").stdout.strip()
    (repo / "android.txt").write_text("someone's edit\n")
    wt, name = fix()
    asked = []
    r = M.land(wt, repo, name, "main", lambda cwd: V.run("true", cwd),
               generated=["Info.plist"], switch=lambda: asked.append(1) or None)
    check("refused as base-dirty", not r["landed"] and r["stage"] == "base-dirty",
          str(r)[:300])
    check("still on android-1.0 with the edit in place",
          _on(g, repo) == "android-1.0"
          and (repo / "android.txt").read_text() == "someone's edit\n")
    check("main unmoved", g(repo, "rev-parse", "main").stdout.strip() == main_was)


def test_a_checkout_in_use_is_still_refused():
    import merge as M, verify as V
    print("\na checkout on another branch that is in use is not switched")
    root, repo, g, fix = _mondays_rig()
    main_was = g(repo, "rev-parse", "main").stdout.strip()
    wt, name = fix()
    ran = []

    def tests(cwd):
        ran.append(str(cwd))
        return V.run("true", cwd)

    r = M.land(wt, repo, name, "main", tests, generated=["Info.plist"],
               switch=lambda: "1 turn running in it")
    check("refused as base-branch, saying why",
          not r["landed"] and r["stage"] == "base-branch"
          and "1 turn running in it" in r["detail"], str(r)[:300])
    check("before a suite run was spent on it", ran == [], str(ran))
    check("not switched, main unmoved",
          _on(g, repo) == "android-1.0"
          and g(repo, "rev-parse", "main").stdout.strip() == main_was)

    # Free when the landing starts, taken by the time it would switch.
    answers = iter([None, "a claude session is running in it (pid 42)"])
    r = M.land(wt, repo, name, "main", tests, generated=["Info.plist"],
               switch=lambda: next(answers))
    check("asked again just before switching, and refused then",
          not r["landed"] and r["stage"] == "base-branch"
          and "pid 42" in r["detail"], str(r)[:300])
    check("still not switched, main still unmoved",
          _on(g, repo) == "android-1.0"
          and g(repo, "rev-parse", "main").stdout.strip() == main_was)

    def boom():
        raise RuntimeError("ps failed")
    r = M.land(wt, repo, name, "main", tests, generated=["Info.plist"], switch=boom)
    check("a hook that cannot answer counts as in use",
          not r["landed"] and r["stage"] == "base-branch" and "ps failed" in r["detail"],
          str(r)[:300])

    g(repo, "checkout", "-q", "--detach")
    r = M.land(wt, repo, name, "main", tests, generated=["Info.plist"],
               switch=lambda: None)
    check("a detached checkout is not switched",
          not r["landed"] and r["stage"] == "base-branch" and "detached" in r["detail"],
          str(r)[:300])


def test_a_checkout_that_cannot_go_back_is_left_on_the_base_and_says_so():
    import merge as M, verify as V
    print("\na switched checkout that cannot be put back says it is on the base")
    root, repo, g, fix = _mondays_rig()
    wt, name = fix()
    lock = repo / ".git" / "index.lock"

    def tests(cwd):
        out = V.run("true", cwd)
        if str(cwd) == str(repo):
            lock.write_text("")             # a git process holding the index
        return out

    try:
        r = M.land(wt, repo, name, "main", tests, generated=["Info.plist"],
                   switch=lambda: None)
    finally:
        lock.unlink(missing_ok=True)
    check("the landing itself stands", r.get("landed") is True, str(r)[:300])
    check("the checkout is left on main", _on(g, repo) == "main")
    check("and the result says so, never that it was put back",
          r.get("returned") is False and "could NOT be put back" in r.get("detail", "")
          and "left on 'main'" in r["detail"], str(r.get("detail"))[:300])


def test_checkout_in_use_sees_turns_and_claude_sessions():
    print("\nwhether a checkout is in use: our turns, and any claude session in it")
    import threading
    root = Path(tempfile.mkdtemp())
    repo = root / "repo"; (repo / "android").mkdir(parents=True)
    other = root / "other"; other.mkdir()
    ns = lift("_checkout_users", "_checkout_users_guard", "_switched_checkouts",
              "_checkout_switched", "_under", "_checkout_wait", "SWITCHED_WAIT_NOTE",
              "using_checkout", "checkout_in_use", threading=threading,
              RUNNING={}, RUNNING_TASKS={}, ClaudeStopped=ClaudeStopped)
    use, in_use = ns["using_checkout"], ns["checkout_in_use"]

    check("nothing running: free", in_use(repo, cwds={}) is None)
    with use(repo / "android"):
        check("a turn below it makes it in use",
              "1 turn running" in (in_use(repo, cwds={}) or ""))
        with use(repo):
            check("two turns are counted", "2 turns" in (in_use(repo, cwds={}) or ""))
    check("and released when they end", in_use(repo, cwds={}) is None)
    with use(other):
        check("a turn elsewhere does not count", in_use(repo, cwds={}) is None)
    check("a claude session in it does",
          "pid 7" in (in_use(repo, cwds={7: str(repo)}) or ""))
    check("or in a directory inside it",
          "pid 8" in (in_use(repo, cwds={8: str(repo / "android")}) or ""))
    check("but not in a sibling whose name merely starts the same",
          in_use(repo, cwds={9: str(root / "repo-old")}) is None)
    import procs
    real = procs.claude_cwds
    procs.claude_cwds = lambda: None
    ns["procs"] = procs
    try:
        check("ps/lsof failing reads as in use",
              "could not check" in (in_use(repo) or ""))
    finally:
        procs.claude_cwds = real


def test_landing_and_turns_are_wired_to_the_in_use_check():
    print("\nthe bot passes the in-use check to merge.land, and turns register")
    src = (BASE / "bot.py").read_text()
    land = src[src.index("def land_if_ready("):src.index("_landing_serial: dict")]
    check("land_if_ready hands merge.land the switch hook",
          "switch=lambda: checkout_in_use(cwd)" in land)
    check("and the hold that keeps turns out while it is switched",
          "hold=lambda: switched_checkout(cwd)" in land)
    check("both turn paths count themselves in their checkout, stoppably",
          "with lock, guard, using_checkout(cwd, progress, key, task_id):" in src
          and "with lock, guard, using_checkout(cwd, progress, key, tid):" in src)


def test_an_ignored_file_the_base_tracks_stops_the_switch():
    import merge as M, verify as V
    print("\nan ignored local file the base tracks would be overwritten, then deleted")
    root, repo, g, fix = _mondays_rig()
    # main tracks keys.properties; android-1.0 ignores it and the person keeps
    # their own copy there.
    g(repo, "checkout", "-q", "main")
    (repo / "keys.properties").write_text("tracked-on-main\n")
    g(repo, "add", "-A"); g(repo, "commit", "-qm", "main tracks keys")
    g(repo, "checkout", "-q", "android-1.0")
    (repo / ".gitignore").write_text("keys.properties\n")
    g(repo, "add", ".gitignore"); g(repo, "commit", "-qm", "ignore keys")
    (repo / "keys.properties").write_text("MY KEYS\n")
    wt, name = fix()
    r = M.land(wt, repo, name, "main", lambda cwd: V.run("true", cwd),
               generated=["Info.plist"], switch=lambda: None)
    check("refused as base-branch, naming the file",
          not r["landed"] and r["stage"] == "base-branch"
          and "keys.properties" in r["detail"], str(r)[:300])
    check("the person's copy is untouched and the checkout never moved",
          (repo / "keys.properties").exists()
          and (repo / "keys.properties").read_text() == "MY KEYS\n"
          and _on(g, repo) == "android-1.0")
    # An ignored file the base does not track is no reason to refuse.
    (repo / "keys.properties").unlink()
    g(repo, "checkout", "-q", "main"); g(repo, "rm", "-q", "keys.properties")
    g(repo, "commit", "-qm", "main stops tracking keys")
    g(repo, "checkout", "-q", "android-1.0")
    (repo / "keys.properties").write_text("MY KEYS\n")
    wt2, name2 = fix("silkworm/tsk_second")
    r = M.land(wt2, repo, name2, "main", lambda cwd: V.run("true", cwd),
               generated=["Info.plist"], switch=lambda: None)
    check("but one the base does not track lands, and survives both switches",
          r.get("landed") is True and _on(g, repo) == "android-1.0"
          and (repo / "keys.properties").read_text() == "MY KEYS\n", str(r)[:300])


def test_a_switched_landing_checkpoints_the_branch_to_go_back_to():
    import merge as M, verify as V
    print("\nthe checkpoint before the merge names the branch to put the checkout back on")
    root, repo, g, fix = _mondays_rig()
    wt, name = fix()
    marks = []
    r = M.land(wt, repo, name, "main", lambda cwd: V.run("true", cwd),
               generated=["Info.plist"], switch=lambda: None,
               on_merge=lambda b, before, **kw: marks.append((b, kw)))
    check("landed", r.get("landed") is True, str(r)[:300])
    check("on_merge was told where the checkout came from",
          marks == [("main", {"switched_from": "android-1.0"})], str(marks))
    # An unswitched landing calls it exactly as before.
    wt2, name2 = fix("silkworm/tsk_plain")
    g(repo, "checkout", "-q", "main")
    marks.clear()
    M.land(wt2, repo, name2, "main", lambda cwd: V.run("true", cwd),
           generated=["Info.plist"], on_merge=lambda b, before: marks.append(b))
    check("a landing that did not switch calls on_merge with two arguments",
          marks == ["main"], str(marks))

    ns = lift("_switched_note")
    note = ns["_switched_note"]({"switched_from": "android-1.0", "base": "main"})
    check("a restart's note says the checkout may still be on the base",
          "android-1.0" in note and "may still be on 'main'" in note, note)
    check("and says nothing for a landing that did not switch",
          ns["_switched_note"]({"base": "main"}) == "")
    src = (BASE / "bot.py").read_text()
    check("the bot's checkpoint and record keep switched_from",
          '"switched_from": switched_from' in src
          and '"switched_from", "returned")' in src
          and "+ _switched_note(landing)" in src)


def test_a_session_started_on_the_base_is_not_switched_back_under():
    import merge as M, verify as V
    print("\nsomething started in the checkout while it was on the base: left there")
    root, repo, g, fix = _mondays_rig()
    wt, name = fix()
    state = {"on_base": False, "held": []}

    def tests(cwd):
        if str(cwd) == str(repo):
            state["on_base"] = True         # a person's claude starts here now
        return V.run("true", cwd)

    def switch():
        return "a claude session is running in it (pid 42)" if state["on_base"] else None

    @contextlib.contextmanager
    def hold():
        state["held"].append("in")
        try:
            yield
        finally:
            state["held"].append("out")

    tries, wait = M.GO_BACK_TRIES, M.GO_BACK_WAIT_S
    M.GO_BACK_TRIES, M.GO_BACK_WAIT_S = 3, 0
    try:
        r = M.land(wt, repo, name, "main", tests, generated=["Info.plist"],
                   switch=switch, hold=hold)
    finally:
        M.GO_BACK_TRIES, M.GO_BACK_WAIT_S = tries, wait
    check("the landing itself stands", r.get("landed") is True, str(r)[:300])
    check("the checkout is left on main, not switched under the session",
          _on(g, repo) == "main")
    check("and the result says why, never that it was put back",
          r.get("returned") is False and "NOT put back" in r.get("detail", "")
          and "pid 42" in r["detail"], str(r.get("detail"))[:400])
    check("the hold was taken and let go exactly once", state["held"] == ["in", "out"],
          str(state["held"]))


def test_a_hold_is_only_taken_to_switch():
    import merge as M, verify as V
    print("\nthe hold is taken around a switch, and let go when it is refused")
    root, repo, g, fix = _mondays_rig()
    wt, name = fix()
    held = []

    @contextlib.contextmanager
    def hold():
        held.append("in")
        try:
            yield
        finally:
            held.append("out")

    answers = iter([None, "1 turn running in it"])
    r = M.land(wt, repo, name, "main", lambda c: V.run("true", c),
               generated=["Info.plist"], switch=lambda: next(answers), hold=hold)
    check("refused at the last ask", r["stage"] == "base-branch", str(r)[:300])
    check("the hold was taken for that ask and let go", held == ["in", "out"], str(held))


def test_turns_wait_while_a_landing_has_their_checkout_switched():
    print("\na turn starting in a switched checkout waits until it is back")
    import threading
    root = Path(tempfile.mkdtemp())
    repo = root / "repo"; (repo / "android").mkdir(parents=True)
    other = root / "repo-old"; other.mkdir()
    ns = lift("_checkout_users", "_checkout_users_guard", "_switched_checkouts",
              "_checkout_switched", "_under", "_checkout_wait", "SWITCHED_WAIT_NOTE",
              "using_checkout", "switched_checkout", "checkout_in_use",
              threading=threading, RUNNING={}, RUNNING_TASKS={},
              ClaudeStopped=ClaudeStopped)
    use, switched, in_use = (ns["using_checkout"], ns["switched_checkout"],
                             ns["checkout_in_use"])
    started = threading.Event()

    def turn(where):
        with use(where):
            started.set()

    with switched(repo):
        t = threading.Thread(target=turn, args=(repo / "android",), daemon=True)
        t.start()
        check("a turn below it does not start while it is switched",
              not started.wait(0.3))
        check("and is not counted as in use while it waits",
              in_use(repo, cwds={}) is None)
        sib = threading.Event()
        threading.Thread(target=lambda: (use(other).__enter__(), sib.set()),
                         daemon=True).start()
        check("a turn in a sibling with a similar name is not held", sib.wait(2))
    check("it starts once the checkout is back", started.wait(2))
    t.join(2)
    check("and its count is gone when it ends", in_use(repo, cwds={}) is None)


def test_a_turn_held_by_a_switched_checkout_says_so_and_can_be_stopped():
    print("\na turn waiting out a landing shows it, and !stop / cancel end the wait")
    import threading
    root = Path(tempfile.mkdtemp())
    repo = root / "repo"; repo.mkdir()
    running, running_tasks = {}, {}
    ns = lift("_checkout_users", "_checkout_users_guard", "_switched_checkouts",
              "_checkout_switched", "_under", "_checkout_wait", "SWITCHED_WAIT_NOTE",
              "using_checkout", "switched_checkout", "checkout_in_use",
              threading=threading, RUNNING=running, RUNNING_TASKS=running_tasks,
              ClaudeStopped=ClaudeStopped)
    use, switched, in_use = (ns["using_checkout"], ns["switched_checkout"],
                             ns["checkout_in_use"])

    class Progress:
        def __init__(self):
            self.notes = []

        def update(self, text, force=False):
            self.notes.append((text, force))

    def turn(progress, key, tid, out):
        try:
            with use(repo, progress, key, tid):
                out.append("ran")
        except ClaudeStopped:
            out.append("stopped")

    with switched(repo):
        # Stopped by thread key, as !stop and /release do.
        p1, out1 = Progress(), []
        t1 = threading.Thread(target=turn, args=(p1, "C:1", "tsk_a", out1), daemon=True)
        t1.start()
        deadline = time.time() + 2
        while "C:1" not in running and time.time() < deadline:
            time.sleep(0.01)
        check("a waiting turn says why on its progress message",
              any("landing" in n and "!stop" in n for n, _ in p1.notes), str(p1.notes))
        check("forced past the throttle, so a note just before cannot swallow it",
              all(f for _, f in p1.notes), str(p1.notes))
        check("and stands in RUNNING and RUNNING_TASKS while it waits",
              "C:1" in running and "tsk_a" in running_tasks)
        running["C:1"].stop()
        t1.join(2)
        check("!stop ends the wait as a stopped turn, without running it",
              out1 == ["stopped"], str(out1))
        check("and takes it off the books", not running and not running_tasks)
        check("a stopped wait never counted as in use", in_use(repo, cwds={}) is None)

        # Stopped by task id, as the dashboard's cancel does.
        p2, out2 = Progress(), []
        t2 = threading.Thread(target=turn, args=(p2, "C:2", "tsk_b", out2), daemon=True)
        t2.start()
        deadline = time.time() + 2
        while "tsk_b" not in running_tasks and time.time() < deadline:
            time.sleep(0.01)
        running_tasks["tsk_b"].stop()
        t2.join(2)
        check("cancelling the task ends it too", out2 == ["stopped"], str(out2))

        # Something else already in RUNNING under the key is left alone.
        other = object()
        running["C:3"] = other
        p3, out3 = Progress(), []
        t3 = threading.Thread(target=turn, args=(p3, "C:3", "", out3), daemon=True)
        t3.start()
        deadline = time.time() + 2
        while not p3.notes and time.time() < deadline:
            time.sleep(0.01)
    t3.join(2)
    check("a turn that was not stopped runs once the checkout is back",
          out3 == ["ran"], str(out3))
    check("and an entry it did not put in RUNNING is not removed",
          running.get("C:3") is other)

    # A free checkout: no note, nothing registered.
    p4, out4 = Progress(), []
    running.clear()
    turn(p4, "C:4", "tsk_d", out4)
    check("a free checkout runs at once, silently, off the books",
          out4 == ["ran"] and not p4.notes and not running and not running_tasks)


def test_the_wait_can_be_ended_from_every_stop_path():
    print("\nthe dashboard cancel and /release reach a turn waiting out a landing")
    src = (BASE / "bot.py").read_text()
    cancel = src[src.index("if target == tasks.CANCELLED and current == tasks.RUNNING:"):][:900]
    check("cancelling a still-queued conversation turn stops its waiter",
          "current == tasks.QUEUED and tid in RUNNING_TASKS" in cancel
          and "stop_task(tid)" in cancel.split("tasks.QUEUED", 1)[1][:300])
    release = src[src.index("def handle_release("):src.index("def handle_release(") + 5000]
    check("/release takes only the handle it stopped off RUNNING",
          "RUNNING.get(key) is handle" in release
          and "\n    RUNNING.pop(key, None)" not in release)
    use = src[src.index("def using_checkout("):src.index("def switched_checkout(")]
    note = use.index("progress.update(SWITCHED_WAIT_NOTE")
    check("the note is posted outside the checkout lock",
          use.rfind("with _checkout_switched:", 0, note) < use.rfind("if waiter:", 0, note))
    pm = src[src.index("class ProgressMessage"):src.index("def finalize", src.index("class ProgressMessage"))]
    check("ProgressMessage.update can be forced past its throttle",
          "force: bool = False" in pm and "not force and" in pm)


def test_something_passing_through_does_not_strand_the_checkout():
    import merge as M, verify as V
    print("\na summary or a ps race in a switched checkout is waited out, not obeyed")
    root, repo, g, fix = _mondays_rig()
    wt, name = fix()
    state = {"on_base": False}
    # The bot's own thread summary, then an lsof race: both gone a moment later.
    passing = iter(["a claude session is running in it (pid 7)",
                    "could not check for claude sessions running in it"])

    def tests(cwd):
        if str(cwd) == str(repo):
            state["on_base"] = True
        return V.run("true", cwd)

    def switch():
        return next(passing, None) if state["on_base"] else None

    tries, wait = M.GO_BACK_TRIES, M.GO_BACK_WAIT_S
    M.GO_BACK_TRIES, M.GO_BACK_WAIT_S = 5, 0
    try:
        r = M.land(wt, repo, name, "main", tests, generated=["Info.plist"],
                   switch=switch)
    finally:
        M.GO_BACK_TRIES, M.GO_BACK_WAIT_S = tries, wait
    check("the landing stands", r.get("landed") is True, str(r)[:300])
    check("and the checkout is put back once they have gone",
          _on(g, repo) == "android-1.0" and r.get("returned") is True,
          str(r.get("detail"))[:300])
    check("the go-back waits long enough for a 90-second summary",
          (M.GO_BACK_TRIES - 1) * M.GO_BACK_WAIT_S >= 90 + M.GO_BACK_WAIT_S)
