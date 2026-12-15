"""A message sent while a turn runs goes into that turn (claude_runner's
RunHandle.inject, bot.inject_into_turn) -- once, and never also queued.

The real CLI (2.1.325, checked live 2026-12-12): with --input-format
stream-json and stdin left open, a message written while the turn works is
folded into it at its next step (one result answers both); one written while
the final answer is being produced runs as a further turn of the same
process, with a result of its own. --replay-user-messages echoes each message
back at the moment the CLI takes it. The fake below behaves the same way,
stepping only when the test opens a gate, so nothing here races.
"""

from harness import *  # noqa: F401,F403

import threading

import claude_runner as CR
import delivery

FAKE = r'''#!/usr/bin/env python3
import json, os, sys, time, threading, queue
gate = os.environ["FAKE_GATE"]
log = open(os.environ["FAKE_LOG"], "a")
mode = os.environ.get("FAKE_MODE", "fold")
lines = queue.Queue()
def reader():
    for line in sys.stdin:
        lines.put(line)
    lines.put(None)
threading.Thread(target=reader, daemon=True).start()
def out(obj):
    sys.stdout.write(json.dumps(obj) + "\n"); sys.stdout.flush()
def take(line):
    text = json.loads(line)["message"]["content"]
    log.write(text + "\n"); log.flush()
    out({"type": "user", "isReplay": True, "message": {"role": "user", "content": text}})
    return text
def wait_gate(n):
    while not os.path.exists(f"{gate}.{n}"):
        time.sleep(0.01)
first = lines.get()
out({"type": "system", "subtype": "init", "session_id": "S1"})
said = [take(first)]
out({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash", "input": {}}]}})
wait_gate(1)
if mode == "die":
    sys.exit(3)                     # killed before taking anything written
if mode == "fold":
    # The next step: whatever arrived meanwhile is part of this turn.
    while True:
        try:
            line = lines.get(timeout=0.2)
        except queue.Empty:
            break
        if line is None:
            break
        said.append(take(line))
if mode == "background":
    # As the real CLI does with an agent or background shell still going:
    # the answer comes, the process stays up for the work.
    out({"type": "system", "subtype": "background_tasks_changed",
         "tasks": [{"task_id": "b1", "task_type": "local_agent"}]})
out({"type": "result", "result": "ANSWER " + " | ".join(said), "session_id": "S1",
     "total_cost_usd": 0.5, "duration_ms": 10, "num_turns": 1})
if mode == "background":
    # Messages written meanwhile are further turns; gate 2 ends the work,
    # and the CLI runs a turn of its own for its result.
    notified = False
    while True:
        try:
            line = lines.get(timeout=0.05)
        except queue.Empty:
            line = ""
        if line is None:
            break
        if line:
            text = take(line)
            out({"type": "system", "subtype": "init", "session_id": "S1"})
            out({"type": "result", "result": "AGAIN " + text, "session_id": "S1",
                 "total_cost_usd": 0.75, "duration_ms": 5, "num_turns": 1})
        elif not notified and os.path.exists(f"{gate}.2"):
            notified = True
            out({"type": "system", "subtype": "task_notification", "task_id": "b1"})
            out({"type": "system", "subtype": "background_tasks_changed", "tasks": []})
            out({"type": "system", "subtype": "init", "session_id": "S1"})
            out({"type": "result", "result": "NOTIFIED", "session_id": "S1",
                 "total_cost_usd": 0.9, "duration_ms": 5, "num_turns": 1})
    log.write("EOF\n"); log.flush()
    sys.exit(0)
# Then a further turn for anything still to come, until stdin closes.
n = 2
while True:
    line = lines.get()
    if line is None:
        break
    if mode == "mute":
        continue                    # takes it without saying so; no answer
    if mode == "slow":
        # Gets to the message only once the input has closed: what was
        # written is still in the pipe, so it is read and answered all the
        # same -- after the grace timer gave up on it.
        rest = [line]
        while True:
            nxt = lines.get()
            if nxt is None:
                break
            rest.append(nxt)
        for line in rest:
            text = take(line)
            out({"type": "result", "result": "AGAIN " + text, "session_id": "S1",
                 "total_cost_usd": 0.75, "duration_ms": 5, "num_turns": 1})
        break
    text = take(line)
    n += 1
    if mode == "late_error" or (mode == "second_error" and n > 3) \
            or (mode == "middle_error" and n == 4):
        out({"type": "result", "result": "usage limit", "is_error": True,
             "session_id": "S1", "total_cost_usd": 0.75, "duration_ms": 5, "num_turns": 1})
        continue
    out({"type": "result", "result": "" if mode == "empty_further" else "AGAIN " + text,
         "session_id": "S1", "total_cost_usd": 0.75, "duration_ms": 5, "num_turns": 1})
log.write("EOF\n"); log.flush()
'''


def _fake(mode="fold"):
    d = Path(tempfile.mkdtemp())
    bin_ = d / "claude"
    bin_.write_text(FAKE.replace("#!/usr/bin/env python3", "#!" + sys.executable, 1))
    bin_.chmod(0o755)
    env = {**os.environ, "FAKE_GATE": str(d / "gate"), "FAKE_LOG": str(d / "log"),
           "FAKE_MODE": mode}
    return d, bin_, env


def _run(mode, during, after=None):
    """Run a turn on the fake; `during(handle, open_gate)` runs on the test's
    thread while the turn is held at its first tool call."""
    d, bin_, env = _fake(mode)
    started = threading.Event()
    box = {}

    def on_start(h):
        box["h"] = h
        started.set()

    def go():
        try:
            box["r"] = CR.run_turn("first", binary=str(bin_), cwd=str(d), permission_args=[],
                                   env=env, interactive=True, on_start=on_start)
        except Exception as e:      # noqa: BLE001
            box["e"] = e

    t = threading.Thread(target=go, daemon=True)
    t.start()
    started.wait(10)
    # Held at the tool call until the gate opens: the first prompt is taken.
    for _ in range(500):
        if (d / "log").exists() and "first" in (d / "log").read_text():
            break
        time.sleep(0.01)

    def open_gate(n=1):
        (d / f"gate.{n}").write_text("")
    during(box["h"], open_gate)
    t.join(20)
    box["log"] = (d / "log").read_text().splitlines() if (d / "log").exists() else []
    box["alive"] = t.is_alive()
    return box


def test_inject_folds_into_running_turn():
    print("\na message written while the turn works is taken into it, once")
    got = {}

    def during(h, open_gate):
        got["inj"] = h.inject("the secret is PINEAPPLE")
        open_gate()
        got["state"] = got["inj"].wait(10) if got["inj"] else None
    box = _run("fold", during)
    check("run finished", not box["alive"] and "r" in box, str(box.get("e")))
    check("inject accepted while the turn runs", got["inj"] is not None)
    check("the CLI took it (echo)", got["state"] == CR.Injection.TAKEN, str(got["state"]))
    r = box.get("r")
    check("one turn's answer covers both", r and r.text == "ANSWER first | the secret is PINEAPPLE",
          repr(r and r.text))
    check("delivered exactly once", box["log"].count("the secret is PINEAPPLE") == 1, box["log"])
    check("run reports everything answered", box["h"].ok and box["h"].ended.is_set())
    check("stdin closed after the answer", box["log"][-1:] == ["EOF"], box["log"])
    check("closed run refuses a late message", box["h"].inject("too late") is None)


def test_inject_late_runs_as_further_turn():
    print("\na message written as the answer is produced is a further turn of the run")
    got = {}

    def during(h, open_gate):
        got["inj"] = h.inject("one more thing")
        open_gate()             # 'late': the fake answers without folding it in
        got["state"] = got["inj"].wait(10)
    box = _run("late", during)
    r = box.get("r")
    check("taken", got["state"] == CR.Injection.TAKEN, got["state"])
    check("both answers reach the reply",
          r and r.text == "ANSWER first\n\nAGAIN one more thing", repr(r and r.text))
    check("session's running total is the last result's", r and r.cost_usd == 0.75)
    check("durations add up", r and r.duration_ms == 15)
    check("delivered exactly once", box["log"].count("one more thing") == 1, box["log"])


def test_inject_dropped_when_run_dies():
    print("\na message the run never took goes back to be queued")
    got = {}

    def during(h, open_gate):
        got["inj"] = h.inject("are you there")
        open_gate()             # 'die': exits without reading it
        got["state"] = got["inj"].wait(10)
    box = _run("die", during)
    check("the run failed", isinstance(box.get("e"), CR.ClaudeError), repr(box.get("e")))
    check("not taken: dropped", got["state"] == CR.Injection.DROPPED, got["state"])
    check("run reports not answered", box["h"].ended.is_set() and not box["h"].ok)
    check("never reached the session", "are you there" not in box["log"], box["log"])
    check("its handle takes nothing more", box["h"].inject("again") is None)


def test_inject_failed_further_turn_keeps_answer():
    print("\na further turn that fails keeps the turn's own answer, and says so")
    got = {}

    def during(h, open_gate):
        got["inj"] = h.inject("one more thing")
        open_gate()
        got["state"] = got["inj"].wait(10)
    box = _run("late_error", during)
    r = box.get("r")
    check("no error raised: the turn answered", r is not None, repr(box.get("e")))
    check("its answer is the reply", r and r.text == "ANSWER first", repr(r and r.text))
    check("taken, but not answered: ok is false", got["state"] == CR.Injection.TAKEN
          and box["h"].ended.is_set() and not box["h"].ok)
    check("...and the message itself is unanswered", not got["inj"].answered)


def test_failed_further_turn_sends_back_only_its_own_message():
    print("\na failed further turn leaves answered what an earlier result answered")
    got = {}

    def during(h, open_gate):
        got["a"] = h.inject("first extra")
        got["b"] = h.inject("second extra")
        open_gate()             # each runs as a further turn; the second fails
        got["sa"] = got["a"].wait(10)
        got["sb"] = got["b"].wait(10)
    box = _run("second_error", during)
    r = box.get("r")
    check("run finished with a reply", not box["alive"] and r is not None, repr(box.get("e")))
    check("both taken", got["sa"] == got["sb"] == CR.Injection.TAKEN, (got["sa"], got["sb"]))
    check("the answered one is in the reply",
          r and r.text == "ANSWER first\n\nAGAIN first extra", repr(r and r.text))
    check("the run as a whole is not all answered", box["h"].ended.is_set() and not box["h"].ok)
    check("the first message is answered", got["a"].answered is True)
    check("the second, whose turn failed, is not", got["b"].answered is False)


def test_failed_further_turn_not_answered_by_a_later_one():
    print("\na later further turn's answer does not count for the one that failed before it")
    got = {}

    def during(h, open_gate):
        got["i"] = [h.inject(t) for t in ("extra a", "extra b", "extra c")]
        open_gate()             # a answered, b fails, c (still in the pipe) answered
        got["s"] = [i.wait(10) for i in got["i"]]
    box = _run("middle_error", during)
    r = box.get("r")
    check("run finished with a reply", not box["alive"] and r is not None, repr(box.get("e")))
    check("all three taken", got["s"] == [CR.Injection.TAKEN] * 3, got["s"])
    check("answers for a and c only",
          r and r.text == "ANSWER first\n\nAGAIN extra a\n\nAGAIN extra c", repr(r and r.text))
    check("a and c answered, b not",
          [i.answered for i in got["i"]] == [True, False, True], [i.answered for i in got["i"]])


def test_empty_further_turn_answers_visibly():
    print("\na further turn that succeeds saying nothing answers its message, visibly")
    got = {}

    def during(h, open_gate):
        got["inj"] = h.inject("just do it quietly")
        open_gate()             # answered by a further turn whose result is empty
        got["state"] = got["inj"].wait(10)
    box = _run("empty_further", during)
    r = box.get("r")
    check("run finished with a reply", not box["alive"] and r is not None, repr(box.get("e")))
    check("taken", got["state"] == CR.Injection.TAKEN, got["state"])
    check("answered: not sent again", got["inj"].answered is True and box["h"].ok)
    check("the reply shows it got an empty answer",
          r and r.text == "ANSWER first\n\n" + CR.NO_OUTPUT, repr(r and r.text))


def test_untaken_message_does_not_hold_run_open():
    print("\na message the CLI never says it took does not keep a finished run open")
    old = CR.ECHO_GRACE_S
    CR.ECHO_GRACE_S = 0.3
    got = {}
    try:
        def during(h, open_gate):
            got["inj"] = h.inject("lost in the post")
            open_gate()
            got["state"] = got["inj"].wait(10)
        t0 = time.monotonic()
        box = _run("mute", during)
        took = time.monotonic() - t0
    finally:
        CR.ECHO_GRACE_S = old
    check("the run ended", not box["alive"] and "r" in box, repr(box.get("e")))
    check("well before any idle limit", took < 15, took)
    check("the message went back: dropped", got["state"] == CR.Injection.DROPPED, got["state"])
    r = box.get("r")
    check("its answer stands", r is not None and r.text == "ANSWER first", repr(r and r.text))


def test_message_taken_after_grace_is_not_dropped():
    print("\na message the CLI reads after the grace timer closed the input is taken, not dropped")
    old = CR.ECHO_GRACE_S
    CR.ECHO_GRACE_S = 0.3
    got = {}
    try:
        def during(h, open_gate):
            got["inj"] = h.inject("still in the pipe")
            open_gate()
            got["state"] = got["inj"].wait(10)
        box = _run("slow", during)
    finally:
        CR.ECHO_GRACE_S = old
    check("the run ended", not box["alive"] and "r" in box, repr(box.get("e")))
    check("the CLI read and answered it", box["log"].count("still in the pipe") == 1, box["log"])
    check("so it counts as taken, not sent back",
          got["state"] == CR.Injection.TAKEN, got["state"])
    r = box.get("r")
    check("its answer is in the reply",
          r is not None and r.text == "ANSWER first\n\nAGAIN still in the pipe", repr(r and r.text))
    check("run reports everything answered", box["h"].ok)


def test_inject_while_background_work_runs():
    print("\na turn that answered but still has background work going takes a message sent in")
    got = {}

    def during(h, open_gate):
        open_gate()             # it answers, with an agent still going
        for _ in range(500):
            if h.background:
                break
            time.sleep(0.01)
        time.sleep(0.3)         # well past its result
        got["bg"] = h.background
        got["why"] = h.refusal()
        got["inj"] = h.inject("also check the join case")
        got["state"] = got["inj"].wait(10) if got["inj"] else None
        open_gate(2)            # the agent finishes
    box = _run("background", during)
    r = box.get("r")
    check("the run saw its background work", got["bg"] == 1, got["bg"])
    check("it would take a message", got["why"] == "", got["why"])
    check("written into the run, not refused", got["inj"] is not None)
    check("the CLI took it", got["state"] == CR.Injection.TAKEN, got["state"])
    check("answered as a further turn, and the work's own turn still runs",
          r and r.text == "ANSWER first\n\nAGAIN also check the join case\n\nNOTIFIED",
          repr(r and r.text))
    check("delivered exactly once", box["log"].count("also check the join case") == 1, box["log"])
    check("run finished once the work's turn answered", not box["alive"] and box["log"][-1:] == ["EOF"],
          box["log"])
    check("everything answered", box["h"].ok and got["inj"] and got["inj"].answered)


def test_background_end_closes_input_without_message():
    print("\nwith nothing sent in, the run ends once its background work's turn answers")
    got = {}

    def during(h, open_gate):
        open_gate()
        for _ in range(500):
            if h.background:
                break
            time.sleep(0.01)
        open_gate(2)
    box = _run("background", during)
    r = box.get("r")
    check("ended", not box["alive"] and "r" in box, str(box.get("e")))
    check("both answers in the reply", r and r.text == "ANSWER first\n\nNOTIFIED", repr(r and r.text))
    check("a closed run says why it refuses",
          box["h"].inject("late") is None and box["h"].refusal(), box["h"].refusal())


def test_refusal_reasons():
    print("\na handle says why it would refuse a message")
    h = CR.RunHandle(proc=types.SimpleNamespace(poll=lambda: None), interactive=False)
    check("not interactive", "does not take" in h.refusal(), h.refusal())
    h = CR.RunHandle(proc=types.SimpleNamespace(poll=lambda: None, stdin=io.StringIO()),
                     interactive=True)
    check("open: none", h.refusal() == "")
    h.close_input(why="the running turn has answered and is finishing")
    check("closed after its answer", h.refusal() == "the running turn has answered and is finishing",
          h.refusal())
    h = CR.RunHandle(proc=types.SimpleNamespace(poll=lambda: 0), interactive=True)
    check("exited", "ended" in h.refusal(), h.refusal())


def test_inject_not_offered_by_plain_runs():
    print("\nruns that read no more input refuse injection")
    h = RunHandle(proc=None)
    check("non-interactive handle refuses", h.inject("hello") is None)
    import inspect
    check("interactive is off by default",
          inspect.signature(CR.run_turn).parameters["interactive"].default is False)


def test_inject_racing_close_never_loses_or_doubles():
    print("\nmessages racing the end of the run: each taken or dropped, never both")
    got = {"injs": []}

    def during(h, open_gate):
        stop = threading.Event()

        def spam():
            i = 0
            while not stop.is_set() and i < 30:
                inj = h.inject(f"m{i}")
                if inj is None:
                    return
                got["injs"].append(inj)
                i += 1
                time.sleep(0.002)
        t = threading.Thread(target=spam, daemon=True)
        t.start()
        time.sleep(0.05)
        open_gate()
        t.join(15)
        stop.set()
    box = _run("fold", during)
    states = [i.wait(10) for i in got["injs"]]
    check("run finished", not box["alive"] and "r" in box, repr(box.get("e")))
    check("several written", len(got["injs"]) >= 3, len(got["injs"]))
    check("every written message was taken",
          all(s == CR.Injection.TAKEN for s in states), states)
    taken = [i.text for i in got["injs"]]
    check("each delivered exactly once",
          all(box["log"].count(t) == 1 for t in taken), box["log"])
    check("nothing delivered that was not handed over",
          set(box["log"]) - {"first", "EOF"} == set(taken))


def test_inject_at_start_waits_for_first_prompt():
    print("\na message sent as the run starts goes in after its own prompt")
    d, bin_, env = _fake("fold")
    box = {}

    def on_start(h):
        box["h"] = h

        def send():
            box["inj"] = h.inject("early")
        t = threading.Thread(target=send, daemon=True)
        t.start()
        # Let it get as far as it can before the prompt is written.
        for _ in range(200):
            if h._waiting:
                break
            time.sleep(0.005)
        time.sleep(0.2)
        box["t"] = t

    def go():
        try:
            box["r"] = CR.run_turn("first", binary=str(bin_), cwd=str(d), permission_args=[],
                                   env=env, interactive=True, on_start=on_start)
        except Exception as e:      # noqa: BLE001
            box["e"] = e

    t = threading.Thread(target=go, daemon=True)
    t.start()
    for _ in range(500):
        if "t" in box and not box["t"].is_alive():
            break
        time.sleep(0.01)
    (d / "gate.1").write_text("")
    t.join(20)
    log_ = (d / "log").read_text().splitlines() if (d / "log").exists() else []
    check("run finished", not t.is_alive() and "r" in box, repr(box.get("e")))
    check("the turn's own prompt is read first", log_[:1] == ["first"], log_)
    check("the early message is taken whole, after it",
          log_[1:2] == ["early"] and box.get("inj") is not None
          and box["inj"].wait(5) == CR.Injection.TAKEN, log_)


def test_delivery_counts_midturn_messages():
    print("\na message taken mid-turn is a prompt the session holds")
    d = Path(tempfile.mkdtemp())
    path = d / "t.jsonl"
    entries = [
        {"type": "user", "uuid": "u1", "timestamp": "2026-12-12T10:00:00Z",
         "message": {"role": "user", "content": "first"}},
        {"type": "assistant", "uuid": "a1", "message": {"model": "m", "content": [
            {"type": "tool_use", "name": "Bash", "input": {}}]}},
        # Real shape (CLI 2.1.325): the absorbed message is an attachment.
        {"type": "attachment", "uuid": "q1", "timestamp": "2026-12-12T10:00:05Z",
         "attachment": {"type": "queued_command", "prompt": "the secret is X",
                        "commandMode": "prompt"}},
        {"type": "attachment", "uuid": "q2", "timestamp": "2026-12-12T10:00:06Z",
         "attachment": {"type": "queued_command", "prompt": "<task-notification>x",
                        "commandMode": "task-notification"}},
    ]
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\n")
    hit = delivery.find(path, "the secret is X", 0)
    check("found in the session", hit and hit["uuid"] == "q1", hit)
    check("not yet answered", delivery.carried(path, "q1") is False)
    check("a job notification is not the owner's",
          delivery.find(path, "<task-notification>x", 0) is None)
    with open(path, "a") as f:
        f.write(json.dumps({"type": "assistant", "uuid": "a2",
                            "message": {"model": "m", "content": [{"type": "text", "text": "X"}]}}) + "\n")
    check("answered once the turn replies", delivery.carried(path, "q1") is True)


def test_dashboard_marks_midturn_message():
    print("\nthe dashboard shows a mid-turn message as yours, marked")
    import visualizer as V
    d = Path(tempfile.mkdtemp())
    path = d / "t.jsonl"
    entries = [
        {"type": "user", "timestamp": "2026-12-12T10:00:00Z",
         "message": {"role": "user", "content": "first"}},
        {"type": "attachment", "timestamp": "2026-12-12T10:00:05Z",
         "attachment": {"type": "queued_command", "prompt": "the secret is X",
                        "commandMode": "prompt"}},
        {"type": "attachment", "timestamp": "2026-12-12T10:00:06Z",
         "attachment": {"type": "queued_command", "prompt": "<task-notification>x",
                        "commandMode": "task-notification"}},
    ]
    path.write_text("\n".join(json.dumps(e) for e in entries) + "\n")
    old = V.find_transcript
    V.find_transcript = lambda sid: path
    try:
        whole = V.load_transcript("S")["messages"]
        paged = V.load_transcript("S", cursor=0)["messages"]
    finally:
        V.find_transcript = old
    for name, msgs in (("whole read", whole), ("paged read", paged)):
        users = [m for m in msgs if m["role"] == "user"]
        check(f"{name}: two of yours, no notification",
              [m["blocks"][0]["text"] for m in users] == ["first", "the secret is X"], users)
        check(f"{name}: only the mid-turn one is marked",
              [bool(m.get("midturn")) for m in users] == [False, True])
    page = V.PAGE if hasattr(V, "PAGE") else Path(V.__file__).read_text()
    check("page labels it", "sent into the running turn" in page)


def _injector(running, store_rec=None, transcript=None):
    """bot.inject_into_turn, lifted with stand-ins for the stores."""
    tasks_ = {"T1": {"session_id": "S1"}, "T2": {}}
    moves = []

    class TS:
        def get(self, tid):
            return tasks_.get(tid)

        def update(self, tid, **kw):
            tasks_.setdefault(tid, {}).update(kw)

    class SS:
        def get(self, key):
            return store_rec or {"pending": {"session_id": "S1"}}

    class Hv:
        @staticmethod
        def find_transcript(sid):
            return transcript

    import tasks as T
    fn = lift("inject_into_turn", RUNNING={"k": running} if running else {},
              store=SS(), task_store=TS(), harvester=Hv, delivery=delivery,
              Injection=CR.Injection, tasks=T,
              task_state=lambda tid, st, detail="": moves.append((tid, st)),
              log=logging.getLogger("t"))["inject_into_turn"]
    return fn, tasks_, moves


class _Handle:
    def __init__(self, state, interactive=True, ok=True):
        self.interactive = interactive
        self.conversation_task = "T1"
        self.state = state
        self.written = []
        self.ok = ok
        self.ended = threading.Event()
        self.ended.set()

    def inject(self, text):
        if self.state is None:
            return None
        self.written.append(text)
        inj = CR.Injection(text)
        inj._settle(self.state)
        inj.answered = self.ok and self.state == CR.Injection.TAKEN
        return inj


def test_bot_injection_closes_message_task():
    print("\nthe bot closes a message the running turn took, against that turn")
    h = _Handle(CR.Injection.TAKEN)
    fn, ts, moves = _injector(h)
    wrote = []
    ok = fn("k", "hello", "T2", on_written=lambda: wrote.append(1))
    check("taken", ok is True)
    check("written once", h.written == ["hello"])
    check("watermark at write", wrote == [1])
    check("its task closed done", moves == [("T2", "running"), ("T2", "done")], moves)
    check("recorded against the turn",
          [a["task"] for a in ts["T1"].get("absorbed", [])] == ["T2"])
    check("result names the turn", ts["T2"]["result"]["injected_into"] == "T1")


def test_bot_falls_back_to_queue():
    print("\nno injectable turn, or not taken: the message queues as before")
    for name, h in (("no running turn", None),
                    ("a non-interactive run", _Handle(CR.Injection.TAKEN, interactive=False)),
                    ("input already closed", _Handle(None)),
                    ("dropped by the run", _Handle(CR.Injection.DROPPED))):
        fn, ts, moves = _injector(h)
        ok = fn("k", "hello", "T2")
        check(f"{name}: queued", ok is False)
        check(f"{name}: task untouched", moves == [] and not ts["T2"].get("injected"), ts["T2"])
        why = (ts["T2"].get("not_injected") or {}).get("why") or ""
        check(f"{name}: says why it was not sent in", len(why) > 10, ts["T2"])
    # A wake-up's run carries no conversation task: never injected into.
    h = _Handle(CR.Injection.TAKEN)
    h.conversation_task = ""
    fn, ts, moves = _injector(h)
    check("a run that is not your conversation's: queued",
          fn("k", "hello", "T2") is False and h.written == [])
    check("...saying so", "queued task" in (ts["T2"].get("not_injected") or {}).get("why", ""), ts["T2"])
    fn, ts, moves = _injector(types.SimpleNamespace(stopped=False, checkout_wait=True))
    check("a turn waiting on a landing: queued, saying so",
          fn("k", "hello", "T2") is False
          and "landing" in (ts["T2"].get("not_injected") or {}).get("why", ""), ts["T2"])
    h = _Handle(None)
    h.refusal = lambda: "the running turn has answered and is finishing"
    fn, ts, moves = _injector(h)
    fn("k", "hello", "T2")
    check("the handle's own reason is what it says",
          (ts["T2"].get("not_injected") or {}).get("why") == "the running turn has answered and is finishing", ts["T2"])


def test_bot_taken_but_unanswered_queues():
    print("\na message taken by a turn that then failed is queued, not closed")
    h = _Handle(CR.Injection.TAKEN, ok=False)
    fn, ts, moves = _injector(h)
    seen = []
    ok = fn("k", "hello", "T2", on_taken=lambda: seen.append(1))
    check("queued", ok is False)
    check("told it was taken first", seen == [1])
    check("its task not closed, not marked injected", moves == [] and not ts["T2"].get("injected"))
    check("nothing recorded against the turn", not ts["T1"].get("absorbed"))


def test_bot_answered_message_closed_though_later_turn_failed():
    print("\na message the run answered is closed, though a later further turn failed")
    h = _Handle(CR.Injection.TAKEN, ok=False)      # the run as a whole: not all answered

    def inject(text):
        h.written.append(text)
        inj = CR.Injection(text)
        inj._settle(CR.Injection.TAKEN)
        inj.answered = True                         # ...but this one was
        return inj
    h.inject = inject
    fn, ts, moves = _injector(h)
    check("not queued again", fn("k", "hello", "T2") is True)
    check("closed done, once", moves == [("T2", "running"), ("T2", "done")], moves)


def _midturn_transcript(*after):
    """A transcript holding the mid-turn message "hello", then `after`."""
    d = Path(tempfile.mkdtemp())
    path = d / "t.jsonl"
    now = datetime.now(timezone.utc).isoformat()
    lines = [{"type": "attachment", "uuid": "q1", "timestamp": now,
              "attachment": {"type": "queued_command", "prompt": "hello",
                             "commandMode": "prompt"}}, *after]
    path.write_text("".join(json.dumps(e) + "\n" for e in lines))
    return path


_REPLY = {"type": "assistant", "uuid": "a1",
          "message": {"model": "claude-opus-5-5", "content": [{"type": "text", "text": "hi"}]}}


def test_bot_dropped_but_in_session_is_not_resent():
    print("\na message dropped as the run died, yet in the session and replied to, is not sent again")
    for name, ok in (("run succeeded", True), ("run failed", False)):
        fn, ts, moves = _injector(_Handle(CR.Injection.DROPPED, ok=ok),
                                  transcript=_midturn_transcript(_REPLY))
        check(f"{name}: treated as answered", fn("k", "hello", "T2") is True)
        check(f"{name}: closed, not queued", ("T2", "done") in moves, moves)


def test_bot_in_session_without_reply_is_queued():
    print("\na message found only in the session, with no reply after it, is queued though the run succeeded")
    for name, after in (("nothing after it", ()),
                        ("only a synthetic stand-in after it",
                         ({"type": "assistant", "uuid": "a1",
                           "message": {"model": "<synthetic>", "content": []}},)),
                        ("only a later prompt after it",
                         ({"type": "user", "uuid": "u2",
                           "timestamp": datetime.now(timezone.utc).isoformat(),
                           "message": {"content": "later"}},))):
        fn, ts, moves = _injector(_Handle(CR.Injection.DROPPED, ok=True),
                                  transcript=_midturn_transcript(*after))
        check(f"{name}: queued", fn("k", "hello", "T2") is False)
        check(f"{name}: not closed, not marked injected",
              moves == [] and not ts["T2"].get("injected"), (moves, ts["T2"]))
        check(f"{name}: nothing recorded against the turn", not ts["T1"].get("absorbed"))


def test_handle_prompt_wiring():
    print("\nhandle_prompt injects only plain messages, conversation turns only")
    src = (BASE / "bot.py").read_text()
    tree = ast.parse(src)
    hp = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "handle_prompt")
    body = ast.get_source_segment(src, hp)
    check("injection guarded against !commands (and spoken questions: test_voice.py)",
          'if lock.locked() and not text.startswith("!") and not voice_hooks:' in body)
    i_inj = body.index("inject_into_turn(key, own")
    check("tried before the turn queues behind the lock",
          i_inj < body.index("with lock, guard, using_checkout"))
    check("sends the message alone, not the thread context",
          "inject_into_turn(key, prompt" not in body)
    check("conversation turns are interactive, the operator's not",
          "interactive=role_name != roles.OPERATOR and not voice_hooks" in body)
    check("on_start marks the run as this conversation's",
          "handle.conversation_task = task_id" in body)
    ex = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "execute_task")
    exsrc = ast.get_source_segment(src, ex)
    check("execute_task never makes a run interactive", "interactive=" not in exsrc)
    check("an orphaned injected message checks the session first",
          'task.get("injected")' in exsrc and "delivery.find(" in exsrc)
    check("...in its own session, not the thread's",
          'session_id = inj["session_id"]' in exsrc)
    check("...once the turn it went into has exited",
          'wait_sid = resume_sid or (task.get("injected") or {}).get("session_id")' in exsrc
          and "procs.session_alive(wait_sid)" in exsrc)


class _LiveHandle:
    """A running conversation turn that takes what it is sent, and answers
    it -- or not (`ok`) -- when the test ends it."""
    interactive = True

    def __init__(self, ok=True):
        self.conversation_task = "T-running"
        self.ok = ok
        self.ended = threading.Event()
        self.sent = []

    def inject(self, text):
        self.sent.append(text)
        inj = CR.Injection(text)
        inj._settle(CR.Injection.TAKEN)
        inj.answered = self.ok
        return inj


def _midturn(ok):
    import tasks as T
    tmp = Path(tempfile.mkdtemp())
    bot = _web_bot(tmp)
    key = "D1:500.1"
    bot.store.update(key, session_id="sid-m", cwd=str(tmp))
    lock = bot.lock(key)
    lock.acquire()                         # a turn is running in this thread
    h = _LiveHandle(ok=ok)
    bot.running[key] = h
    r = bot.web({"key": key, "text": "also check the tests"})
    _wait(lambda: h.sent)
    return T, bot, key, lock, h, r


def test_handle_prompt_sends_into_running_turn():
    print("\nyour message mid-turn goes into the running turn, and is never run again")
    T, bot, key, lock, h, r = _midturn(ok=True)
    check("written into the running turn, alone", h.sent == ["also check the tests"], h.sent)
    check("said so while it runs", _wait(lambda: any(
        "Sent into the running turn" in str(p.get("update") or "") for p in bot.posted)))
    h.ended.set()                          # the running turn replied
    mine = [t for t in bot.tasks.by_thread(key) if t.get("source_ref") == r["ref"]]
    check("its task closes done once that turn has answered",
          _wait(lambda: (bot.tasks.get(mine[0]["id"]) or {}).get("state") == T.DONE), mine)
    rec = bot.tasks.get(mine[0]["id"])
    check("recorded against the running turn",
          (rec.get("result") or {}).get("injected_into") == "T-running", rec.get("result"))
    lock.release()
    del bot.running[key]
    time.sleep(0.3)
    check("no turn of its own, before or after", not bot.prompts, bot.prompts)


def test_handle_prompt_unanswered_message_queues():
    print("\na message the running turn took but never answered runs as its own turn")
    T, bot, key, lock, h, r = _midturn(ok=False)
    h.ended.set()                          # the turn failed
    _wait(lambda: any("Queued behind" in str(p.get("update") or p.get("text") or "")
                      for p in bot.posted))
    check("not run while the turn holds the thread", not bot.prompts)
    del bot.running[key]
    lock.release()
    check("then it runs, once", _wait(lambda: len(bot.prompts) == 1)
          and bot.prompts[0]["prompt"] == "also check the tests", bot.prompts)
    time.sleep(0.3)
    check("and only once", len(bot.prompts) == 1, bot.prompts)


def test_handle_prompt_commands_never_injected():
    print("\n!commands mid-turn are not sent into the turn")
    tmp = Path(tempfile.mkdtemp())
    bot = _web_bot(tmp)
    key = "D1:600.1"
    bot.store.update(key, session_id="sid-c", cwd=str(tmp))
    lock = bot.lock(key)
    lock.acquire()
    h = _LiveHandle()
    bot.running[key] = h
    try:
        bot.web({"key": key, "text": "!help"})
        time.sleep(0.5)
        check("a command is never written into the turn", h.sent == [], h.sent)
    finally:
        lock.release()


def test_dashboard_says_why_a_message_queued():
    print("\na queued message says whether it is going into the running turn, or why not")
    import webthread
    import tasks as T
    base = {"driver": "inline", "source": "ui", "state": T.QUEUED}
    turns = [dict(base, id="a", source_ref="1.1"),
             dict(base, id="b", source_ref="1.2",
                  not_injected={"why": "the running turn has answered and is finishing", "at": 1}),
             dict(base, id="c", source_ref="1.3", injected={"into": "T1", "at": 1})]
    rows = {r["id"]: r for r in webthread.thread_state(turns, True)["queued"]}
    check("plain queued: no reason", "why" not in rows["a"] and "into" not in rows["a"], rows["a"])
    check("not sent in: the reason", rows["b"].get("why") ==
          "the running turn has answered and is finishing", rows["b"])
    check("being sent in: marked", rows["c"].get("into") == "sending" and "why" not in rows["c"], rows["c"])
    turns[2]["injected"]["taken"] = True
    rows = {r["id"]: r for r in webthread.thread_state(turns, True)["queued"]}
    check("taken by the turn: marked so", rows["c"].get("into") == "taken", rows["c"])
    page = Path(BASE / "visualizer.py").read_text()
    check("the queued note is the one shown, in the bubble and for others' messages",
          'if (t.state === "queued") return [queuedNote(t), false];' in page
          and "queuedNote(t), false," in page)
    # The page's own code, run.
    i, j = page.index("const QUEUED_NOTE"), page.index("function outBubble")
    js = page[i:j] + """
const rows = JSON.parse(process.argv[2]);
console.log(JSON.stringify(rows.map(queuedNote)));"""
    path = Path(tempfile.mkdtemp()) / "q.js"
    path.write_text(js)
    if not shutil.which("node"):
        node_missing("cannot run queuedNote")
        return
    out = subprocess.run(["node", str(path), json.dumps(
        [{"state": "queued"}, {"state": "queued", "why": "the running turn has answered and is finishing"},
         {"state": "queued", "into": "sending"}, {"state": "queued", "into": "taken"}])],
        capture_output=True, text=True)
    notes = json.loads(out.stdout or "null") or []
    check("plain queued reads as before", notes[:1] == ["queued — runs when the turn in progress finishes"],
          out.stdout + out.stderr)
    check("not sent in: says why", len(notes) > 1 and notes[1].endswith(
        "not sent into the running turn: the running turn has answered and is finishing"), notes)
    check("being sent in, then taken: each says so", notes[2:] ==
          ["sending into the running turn…", "sent into the running turn — its reply answers it"], notes)
