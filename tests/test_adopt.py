"""Runs a restarted bot takes over instead of waiting for (claude_runner's spool).

A deploy used to drain: stop claiming, then wait -- up to two hours -- for
every running turn to end, because a restart cut the bot off from its
children's output pipes and the replies were lost. A spooled run writes its
output to a file instead, and the restarted bot reads that file from the
start (`adopt`): the same result, delivered once, with nothing waited for.
"""

from harness import *  # noqa: F401,F403

import signal
import textwrap
import threading
from unittest.mock import MagicMock

import claude_runner as R


def _slow_claude(d: Path, *, pause: float = 1.5, text: str = "the answer") -> str:
    """A `claude` that reads its prompt, says it started, works for `pause`
    seconds, then answers -- counting each time it ran in `ran`.

    It ignores stdin, so it cannot show that a run survives its stdin closing
    (the old bot's pipe going away). That was checked live on the mini
    2026-12-24 against claude 2.1.353 with `--input-format stream-json`: the
    parent was SIGKILLed once just after init and once during a `sleep 20`
    Bash call; both runs carried on, ran a further tool call 20s later,
    wrote `result` (success) and exited."""
    init = json.dumps({"type": "system", "subtype": "init", "session_id": "S-adopt"})
    tool = json.dumps({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}]}})
    res = json.dumps({"type": "result", "result": text, "session_id": "S-adopt",
                      "total_cost_usd": 0.25, "duration_ms": 1500, "num_turns": 2})
    exe = d / "claude"
    exe.write_text(textwrap.dedent(f"""\
        #!/bin/sh
        cat >/dev/null &
        echo run >> "{d / 'ran'}"
        printf '%s\\n' '{init}'
        sleep {pause / 2}
        printf '%s\\n' '{tool}'
        sleep {pause / 2}
        printf '%s\\n' '{res}'
        """))
    exe.chmod(0o755)
    return str(exe)


#: The old bot, as a process of its own: starts a spooled run and reads it
#: until it is killed.
_OLD_BOT = textwrap.dedent("""\
    import sys
    sys.path.insert(0, sys.argv[1])
    import claude_runner as R
    R.run_turn("do the thing", binary=sys.argv[2], cwd=sys.argv[3], permission_args=[],
               spool_dir=sys.argv[4], spool_meta={"task": "tsk_x", "kind": "task"},
               new_session_id="sess-adopt-1")
    """)


def _start_old(d: Path, exe: str, spool: Path):
    script = d / "old.py"
    script.write_text(_OLD_BOT)
    return subprocess.Popen([sys.executable, str(script), str(BASE), exe, str(d), str(spool)],
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)


def _wait_for(cond, timeout=15.0):
    end = time.time() + timeout
    while time.time() < end:
        v = cond()
        if v:
            return v
        time.sleep(0.05)
    return cond()


def test_a_spooled_run_reads_like_a_piped_one_and_cleans_up():
    print("\nspool: a run whose output goes to a file ends as one read from a pipe")
    d = Path(tempfile.mkdtemp())
    spool = d / "runs"
    exe = _slow_claude(d, pause=0.3)
    seen = {}
    res = R.run_turn("go", binary=exe, cwd=str(d), permission_args=[], spool_dir=spool,
                     spool_meta={"task": "tsk_1"},
                     on_start=lambda h: seen.update(spool=dict(h.spool or {})),
                     on_init=lambda sid: seen.update(sid=sid))
    check("the result's text is read from the file", res.text == "the answer", res.text)
    check("so are its cost and session", res.cost_usd == 0.25 and res.session_id == "S-adopt")
    check("on_init heard the session", seen.get("sid") == "S-adopt")
    rec = seen.get("spool") or {}
    check("the handle carried the run's record, with the caller's meta",
          rec.get("meta") == {"task": "tsk_1"} and rec.get("pid") and rec.get("session"))
    check("record and output are gone once it was read to the end",
          not list(spool.iterdir()), [p.name for p in spool.iterdir()])


def test_spool_files_nobody_can_read_do_not_pile_up():
    print("\nspool: output files that no run will read are removed")
    d = Path(tempfile.mkdtemp())
    spool = d / "runs"
    try:
        R.run_turn("go", binary=str(d / "no-such-claude"), cwd=str(d), permission_args=[],
                   spool_dir=spool)
        raised = False
    except R.ClaudeError:
        raised = True
    check("a child that never started leaves no output files",
          raised and not list(spool.iterdir()), [p.name for p in spool.iterdir()])
    (spool / "a1.out").write_text("x")
    (spool / "a1.err").write_text("")
    (spool / "b2.out").write_text("y")
    (spool / "b2.json").write_text("{not json")
    (spool / "c3.out").write_text("z")
    gone = R.sweep_strays(spool, keep=[spool / "c3.out"])
    left = sorted(p.name for p in spool.iterdir())
    check("output no record names is swept; a record's, even unreadable, is kept",
          gone == 2 and left == ["b2.json", "b2.out", "c3.out"], (gone, left))


def test_a_restarted_bot_takes_over_a_run_its_predecessor_left():
    print("\nadopt: the run a killed reader left is read to its end by the next one")
    d = Path(tempfile.mkdtemp())
    spool = d / "runs"
    exe = _slow_claude(d, pause=3)
    old = _start_old(d, exe, spool)
    try:
        recs = _wait_for(lambda: R.list_runs(spool))
        check("the old reader wrote a record", len(recs or []) == 1)
        rec = (recs or [{}])[0]
        mode = os.stat(rec["path"]).st_mode & 0o777 if rec.get("path") else 0
        check("the record is readable by this user only", mode == 0o600, oct(mode))
        _wait_for(lambda: (d / "ran").exists() and (d / "ran").read_text())
        old.send_signal(signal.SIGKILL)       # the restart
        old.wait(10)
        check("the child outlived its reader", R.run_alive(rec))
        check("the record outlived it too", len(R.list_runs(spool)) == 1)
        events = []
        started = []
        res = R.run_turn("do the thing", adopt=rec, binary="unused", cwd=str(d),
                         permission_args=[],
                         on_start=lambda h: started.append(h),
                         on_init=lambda sid: events.append(("init", sid)),
                         on_activity=lambda n, i: events.append(("tool", n)))
        check("the adopted run's answer is the run's answer", res.text == "the answer", res.text)
        check("its session and cost come through", res.session_id == "S-adopt"
              and res.cost_usd == 0.25)
        check("everything it said is heard, from the start",
              ("init", "S-adopt") in events and ("tool", "Bash") in events, events)
        h = started[0] if started else None
        check("the handle says it was adopted, and takes no message sent in",
              h is not None and h.adopted and h.inject("more") is None
              and "does not take" in h.refusal())
        check("the child ran exactly once", (d / "ran").read_text().count("run") == 1)
        check("the record is gone once it was read", not R.list_runs(spool))
    finally:
        if old.poll() is None:
            old.kill()


def test_a_run_that_finished_while_nobody_read_it_is_still_delivered():
    print("\nadopt: a run that ended during the restart is read from its file")
    d = Path(tempfile.mkdtemp())
    spool = d / "runs"
    exe = _slow_claude(d, pause=0.6)
    old = _start_old(d, exe, spool)
    recs = _wait_for(lambda: R.list_runs(spool))
    old.send_signal(signal.SIGKILL)
    old.wait(10)
    rec = (recs or [{}])[0]
    _wait_for(lambda: not R.run_alive(rec), timeout=10)
    check("its child has finished", not R.run_alive(rec))
    res = R.run_turn("x", adopt=rec, binary="unused", cwd=str(d), permission_args=[])
    check("the answer is still there to deliver", res.text == "the answer", res.text)
    check("and it is forgotten afterwards", not R.list_runs(spool))


def test_an_adopted_run_without_its_output_says_so():
    print("\nadopt: a record whose output file is gone is an error, and is dropped")
    d = Path(tempfile.mkdtemp())
    rec = R.write_run(d, {"id": "r1", "pid": 999999, "session": "s", "out": str(d / "r1.out"),
                          "err": str(d / "r1.err"), "started": time.time()})
    try:
        R.run_turn("x", adopt=rec, binary="unused", cwd=str(d), permission_args=[])
        raised = ""
    except R.ClaudeError as e:
        raised = str(e)
    check("it raises, saying the output is gone", "output file is gone" in raised, raised)
    check("and the record is removed", not R.list_runs(d))


def test_a_run_is_alive_only_while_its_own_process_is():
    print("\nadopt: a pid is the run's only while it still runs the run's session")
    check("a pid that does not exist is not alive",
          not R.run_alive({"pid": 999999, "session": "s"}))
    check("a live pid running something else is not the run",
          not R.run_alive({"pid": os.getpid(), "session": "not-on-my-command-line-xyz"}))
    p = subprocess.Popen(["sleep", "30"])
    try:
        check("a live pid with the session on its command line is",
              R.run_alive({"pid": p.pid, "session": "30"}))
    finally:
        p.kill()
        p.wait()


def test_stopping_an_adopted_run_stops_its_child():
    print("\nadopt: !stop on a run taken over still stops its process group")
    d = Path(tempfile.mkdtemp())
    spool = d / "runs"
    exe = _slow_claude(d, pause=20)
    old = _start_old(d, exe, spool)
    recs = _wait_for(lambda: R.list_runs(spool))
    old.send_signal(signal.SIGKILL)
    old.wait(10)
    rec = (recs or [{}])[0]
    handles = []

    def stop_soon(h):
        handles.append(h)
        threading.Timer(0.5, h.stop).start()
    try:
        R.run_turn("x", adopt=rec, binary="unused", cwd=str(d), permission_args=[],
                   on_start=stop_soon)
        raised = None
    except R.ClaudeStopped as e:
        raised = e
    check("the adopted turn ends as stopped", isinstance(raised, R.ClaudeStopped), repr(raised))
    check("its child is gone", _wait_for(lambda: not R.run_alive(rec), timeout=10))


# --- the bot itself, restarted under running work --------------------------------

import smoke  # noqa: E402

_FAKE_CLAUDE = r"""#!/bin/sh
D="__DIR__"
sid=""; prev=""
for a in "$@"; do
  if [ "$prev" = "--session-id" ] || [ "$prev" = "--resume" ]; then sid="$a"; fi
  prev="$a"
done
case " $* " in
  *" --input-format "*) IFS= read -r prompt ;;
  *) prompt=$(cat) ;;
esac
case "$prompt" in *HOLD*) hold=1 ;; *) hold=0 ;; esac
echo "start $sid $hold" >> "$D/starts"
printf '{"type":"system","subtype":"init","session_id":"%s"}\n' "$sid"
printf '{"type":"assistant","message":{"content":[{"type":"tool_use","id":"t1","name":"Bash","input":{"command":"ls"}}]}}\n'
if [ "$hold" = 1 ]; then while [ ! -f "$D/go" ]; do sleep 0.1; done; fi
printf '{"type":"result","result":"REPLY-%s-%s","session_id":"%s","total_cost_usd":0.01,"duration_ms":5,"num_turns":1}\n' "$hold" "$sid" "$sid"
"""


class _Slack:
    """Slack on loopback that remembers what it was told: every method with
    its text, and a fresh ts for every message, as Slack gives."""

    def __init__(self):
        import itertools
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from urllib.parse import parse_qs
        self.said: list = []
        said, n = self.said, itertools.count(1)

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
                try:
                    data = json.loads(body) if body.strip().startswith("{") else \
                        {k: v[0] for k, v in parse_qs(body).items()}
                except ValueError:
                    data = {}
                method = self.path.rsplit("/", 1)[-1].split("?")[0]
                said.append((method, str(data.get("text") or "")))
                out = dict(smoke.FAKE_SLACK, ts=f"1700000000.{next(n):06d}",
                           channel=data.get("channel") or "D0TEST")
                raw = json.dumps(out).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            do_GET = do_POST

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/api/"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def texts(self, needle: str) -> list:
        return [(m, t) for m, t in self.said if needle in t]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def _boot_bot(home: Path, env: dict, port: int):
    se = open(home / "bot.err.log", "ab")
    so = open(home / "bot.log", "ab")
    p = subprocess.Popen([sys.executable, str(BASE / "bot.py")], cwd=str(home), env=env,
                         stdin=subprocess.DEVNULL, stdout=so, stderr=se,
                         start_new_session=True)
    up = _wait_for(lambda: _call(port, "/status", {}).get("online"), timeout=90)
    return p, bool(up)


def _call(port: int, path: str, payload: dict) -> dict:
    import urllib.request
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}",
                                 data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read())
    except Exception as e:
        return {"error": repr(e)}


def _tasks(home: Path) -> dict:
    try:
        return json.loads((home / "tasks.json").read_text())
    except (OSError, ValueError):
        return {}


def test_a_message_waits_for_its_threads_taken_over_run_to_be_picked_up():
    print("\nwait_for_adopted: a new message does not resume a session a taken-over run still uses")
    keys = {"C1:1.0"}
    ns = lift("wait_for_adopted", "ADOPT_WAIT_S", ADOPTING_KEYS=keys)
    lock = threading.Lock()
    t = [0.0]
    said = []
    progress = types.SimpleNamespace(update=lambda text, **k: said.append(text))

    def sleep(s):
        t[0] += s
        if t[0] >= 3:                   # a worker picks the run up: it holds the lock
            lock.acquire()
    waited = ns["wait_for_adopted"]("C1:1.0", lock, progress, clock=lambda: t[0], sleep=sleep)
    check("it waits until the run's handler holds the thread", waited and lock.locked()
          and 3 <= t[0] < 4, t[0])
    check("and says why", said and "restart took over" in said[0], said)
    lock.release()
    t[0] = 0.0
    check("another thread's message does not wait",
          ns["wait_for_adopted"]("C2:1.0", lock, None, clock=lambda: t[0], sleep=sleep) is False
          and t[0] == 0)
    t[0] = 0.0
    check("nor does it wait for ever",
          ns["wait_for_adopted"]("C1:1.0", lock, None, clock=lambda: t[0],
                                 sleep=lambda s: t.__setitem__(0, t[0] + s), limit=60)
          and 60 <= t[0] < 61, t[0])

    print("\nadopt_done: a taken-over run's handler leaves nothing behind, however it returns")
    tasks_, keys = {"tsk_a": "C1:1.0", "tsk_b": "C1:1.0", "tsk_c": "C2:1.0"}, {"C1:1.0", "C2:1.0"}
    ns = lift("adopt_done", ADOPTING_TASKS=tasks_, ADOPTING_KEYS=keys)
    ns["adopt_done"]("C1:1.0", "tsk_a")
    check("a thread stays held while another of its runs is still being taken over",
          "C1:1.0" in keys and "tsk_a" not in tasks_)
    ns["adopt_done"]("C1:1.0", "tsk_b")
    ns["adopt_done"]("C1:1.0", "tsk_b")
    check("and is released with its last one, twice over harmlessly",
          keys == {"C2:1.0"} and tasks_ == {"tsk_c": "C2:1.0"}, (keys, tasks_))

    tasks_, keys = {"tsk_q": "C3:1.0"}, {"C3:1.0"}
    queue = [({"id": "tsk_q"}, {"meta": {"key": "C3:1.0"}})]

    class Idle(BaseException):          # the worker catches Exception and carries on
        pass

    def take(lane):
        if queue:
            return queue.pop()
        raise Idle()
    worker = lift("_task_worker", "adopt_done", stub=lambda n: MagicMock(name=n),
                  ADOPTING_TASKS=tasks_, ADOPTING_KEYS=keys, take_adopted=take,
                  execute_task=lambda task, adopt=None: None)["_task_worker"]
    try:
        worker(0)
    except Idle:
        pass
    check("a worker's taken-over task that returned before its turn is off the books",
          not keys and not tasks_, (keys, tasks_))


def test_a_restart_under_a_turn_a_task_and_a_wakeup_finishes_each_once():
    """The acceptance test for adoption: three runs going -- a conversation
    turn, a queued task and a scheduled wake-up -- the bot SIGTERMed as
    launchd stops it, a new bot started on the same home. Each run is read
    to its end by the new bot and its reply delivered once; nothing is
    started again, resumed, recovered from a transcript or requeued."""
    print("\nadopt: the bot restarted under a running turn, task and wake-up")
    d = Path(tempfile.mkdtemp())
    home = d / "home"
    home.mkdir()
    fake = d / "claude"
    fake.write_text(_FAKE_CLAUDE.replace("__DIR__", str(d)))
    fake.chmod(0o755)
    slack = _Slack()
    port, viz = smoke.spare_port(), smoke.spare_port()
    env = smoke.boot_env(home, slack.url, port, viz)
    env.update(CLAUDE_BIN=str(fake), SILKWORM_HOME_CHANNEL="D0TEST",
               WAKE_WORKERS="1", TASK_WORKERS="1", REVIEW_WORKERS="1")
    (home / ".env").write_text(f"APPROVAL_PORT={port}\n")
    old = new = None

    def starts():
        try:
            return [ln.split() for ln in (d / "starts").read_text().splitlines()]
        except OSError:
            return []
    try:
        old, up = _boot_bot(home, env, port)
        check("the first bot boots", up, smoke.tail(home / "bot.err.log"))
        if not up:
            return
        # A thread for the wake-up, with a session of its own.
        b = _call(port, "/web-message", {"new": True, "text": "hello from thread B"})
        key_b = b.get("key") or ""
        _wait_for(lambda: any(t.get("thread") == key_b and t.get("state") == "done"
                              for t in _tasks(home).values()), timeout=30)
        w = _call(port, "/defer", {"key": key_b, "delay": "30s",
                                   "goal": "HOLD check on the build and report back"})
        a = _call(port, "/web-message", {"new": True, "text": "HOLD answer me please"})
        r = _call(port, "/tasks", {"action": "create", "role": "researcher",
                                   "goal": "HOLD research which of the two caching "
                                           "approaches suits the dashboard better, "
                                           "and say why in a short report"})
        check("the three were started", bool(key_b and w.get("ok") and a.get("key")
                                              and r.get("ok") is not False),
              f"{b} {w} {a} {r}")
        held = _wait_for(lambda: len([s for s in starts() if s[2] == "1"]) >= 3, timeout=90)
        check("all three runs are going", held, starts())
        spool = home / "runs"
        check("each is spooled", len(R.list_runs(spool)) == 3,
              [x.get("meta") for x in R.list_runs(spool)])
        st = _call(port, "/drain", {"action": "status"})
        check("the bot calls all three adoptable",
              st.get("adopts") and len([x for x in st.get("running") or []
                                        if x.get("adoptable")]) == 3, st)

        before = len(starts())
        old.send_signal(signal.SIGTERM)        # launchd stopping the job
        old.wait(30)
        check("the runs outlived the bot", all(R.run_alive(x) for x in R.list_runs(spool)))
        new, up = _boot_bot(home, env, port)
        check("the new bot boots", up, smoke.tail(home / "bot.err.log"))
        took = (_call(port, "/status", {}).get("adopted") or {})
        check("it took over the turn, and the task and the wake-up",
              len(took.get("prompts") or []) == 1 and len(took.get("tasks") or []) == 2, took)
        (d / "go").write_text("go")

        def settled():
            ts = _tasks(home)
            held_ids = [tid for tid, t in ts.items() if "HOLD" in (t.get("goal") or "")]
            return (len(held_ids) == 3 and all(ts[t].get("state") in ("done", "needs_input")
                                               for t in held_ids)) and ts
        ts = _wait_for(settled, timeout=90) or _tasks(home)
        held_tasks = {tid: t for tid, t in ts.items() if "HOLD" in (t.get("goal") or "")}
        check("each finished: the turn and the wake-up done, the research waiting on you",
              sorted(t.get("state") for t in held_tasks.values())
              == ["done", "done", "needs_input"],
              {k: (t.get("state"), t.get("source")) for k, t in held_tasks.items()})
        sids = [s[1] for s in starts() if s[2] == "1"]
        check("no run was started again after the restart (no resume, no retry)",
              len(sids) == 3 and len(set(sids)) == 3 and len(starts()) == before, starts())
        for sid in sids:
            got = slack.texts(f"REPLY-1-{sid}")
            check(f"its reply delivered exactly once ({sid[:8]})", len(got) == 1, got)
        check("nothing was recovered from a transcript or called interrupted",
              not slack.texts("Recovered after a restart")
              and not slack.texts("interrupted by a bot restart"))
        evs = [e.get("detail") or "" for t in held_tasks.values() for e in t.get("events") or []]
        check("and no task was requeued as interrupted",
              not [e for e in evs if "interrupted" in e or "requeued" in e], evs)
        check("the spool is empty", not R.list_runs(spool))
    finally:
        for p in (old, new):
            if p is not None and p.poll() is None:
                p.terminate()
                try:
                    p.wait(15)
                except subprocess.TimeoutExpired:
                    p.kill()
        (d / "go").write_text("go")
        slack.close()
