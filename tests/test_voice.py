"""Talk mode's backend: the reply's text as it streams (claude_runner on_text),
cutting it into sentences and clauses to speak (voice.Chunker), stopping a
spoken turn (voice.VoiceTurn.stop, /voice-cancel), and a spoken question
landing in its thread exactly as a typed one does (bot.handle_voice through
deliver_web_message and handle_prompt).

The speech service itself (speech_service.py: whisper.cpp and Kokoro) runs
under its own Python and is faked here; `silkworm voice probe` exercises the
real one. Run by tests/run.py; see tests/harness.py."""

from harness import *  # noqa: F401,F403

import base64
import io
import re
import json
import os
import threading
import wave

import claude_runner as CR
import voice


def _wav(seconds=1.0, rate=16000, channels=1, width=2) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(width)
        w.setframerate(rate)
        w.writeframes(b"\x00" * int(seconds * rate) * channels * width)
    return buf.getvalue()


def _se(ev: dict) -> dict:
    return {"type": "stream_event", "event": ev}


def _delta(text, index=0) -> dict:
    return _se({"type": "content_block_delta", "index": index,
                "delta": {"type": "text_delta", "text": text}})


# --- the reply's text as it streams --------------------------------------------

def test_text_delta_reads_only_text_deltas():
    print("\nclaude_runner.text_delta: a content_block_delta's text, nothing else")
    check("a text delta is its text", CR.text_delta(_delta("Tea is")) == "Tea is")
    others = [
        _se({"type": "content_block_delta", "index": 1,
             "delta": {"type": "input_json_delta", "partial_json": "{\"command\""}}),
        _se({"type": "content_block_delta", "index": 0,
             "delta": {"type": "thinking_delta", "thinking": "hmm"}}),
        _se({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
        _se({"type": "content_block_stop", "index": 0}),
        _se({"type": "message_stop"}),
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Tea is made."}]}},
        _delta(""), {"type": "stream_event"}, {},
    ]
    check("tool input, thinking, block starts and stops, the full assistant "
          "message and empty deltas are not text",
          [CR.text_delta(e) for e in others] == [None] * len(others),
          str([CR.text_delta(e) for e in others]))


def test_text_stream_marks_the_end_of_a_text_block():
    print("\nclaude_runner.TextStream: deltas, then a paragraph break when a text block stops")
    s = CR.TextStream()
    got = [s.read(e) for e in (
        _se({"type": "content_block_start", "index": 0, "content_block": {"type": "text"}}),
        _delta("Let me check", 0), _delta(" the board.", 0),
        _se({"type": "content_block_stop", "index": 0}),
        _se({"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use"}}),
        _se({"type": "content_block_stop", "index": 1}),
        _se({"type": "content_block_stop", "index": 0}))]
    check("each delta, BLOCK_END once at the text block's stop, nothing for the tool block",
          got == [None, "Let me check", " the board.", CR.BLOCK_END, None, None, None], str(got))


FAKE_STREAM = r'''#!/bin/sh
echo "$@" > "$FAKE_ARGS"
cat > /dev/null
cat <<'EOF'
{"type":"system","subtype":"init","session_id":"s1"}
{"type":"stream_event","event":{"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}}
{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"Two things"}}}
{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":" need you."}}}
{"type":"assistant","message":{"content":[{"type":"text","text":"Two things need you."}]}}
{"type":"stream_event","event":{"type":"content_block_stop","index":0}}
{"type":"stream_event","event":{"type":"content_block_start","index":1,"content_block":{"type":"tool_use","name":"Bash"}}}
{"type":"stream_event","event":{"type":"content_block_delta","index":1,"delta":{"type":"input_json_delta","partial_json":"{}"}}}
{"type":"assistant","message":{"content":[{"type":"tool_use","name":"Bash","input":{"command":"silkworm tasks"}}]}}
{"type":"stream_event","event":{"type":"content_block_stop","index":1}}
{"type":"result","subtype":"success","result":"Two things need you.","session_id":"s1","total_cost_usd":0.01}
EOF
'''


def test_run_turn_hands_on_text_each_delta_once():
    print("\nrun_turn(on_text=): the deltas, once each; never the full assistant text again")
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        fake = d / "claude"
        fake.write_text(FAKE_STREAM)
        fake.chmod(0o755)
        env = dict(os.environ, FAKE_ARGS=str(d / "args"))
        heard, tools = [], []
        r = CR.run_turn("hi", binary=str(fake), cwd=str(d), permission_args=[], env=env,
                        on_text=heard.append, on_activity=lambda n, i: tools.append(n))
        args = (d / "args").read_text()
        check("--include-partial-messages is asked for", "--include-partial-messages" in args, args)
        check("on_text heard the two deltas and the block's end, nothing else",
              heard == ["Two things", " need you.", CR.BLOCK_END], str(heard))
        check("the tool is still reported, once", tools == ["Bash"], str(tools))
        check("the turn's reply is the result's", r.text == "Two things need you.", r.text)
        CR.run_turn("hi", binary=str(fake), cwd=str(d), permission_args=[], env=env)
        check("without on_text the partial stream is not asked for",
              "--include-partial-messages" not in (d / "args").read_text())
        boom = []

        def bad(t):
            boom.append(t)
            raise RuntimeError("listener broke")
        r = CR.run_turn("hi", binary=str(fake), cwd=str(d), permission_args=[], env=env,
                        on_text=bad)
        check("a listener that raises costs the turn nothing",
              r.text == "Two things need you." and len(boom) == 3, f"{r.text!r} {boom}")


# --- what is spoken -----------------------------------------------------------------

def test_chunker_cuts_sentences_as_they_complete():
    print("\nvoice.Chunker: whole sentences as the deltas complete them; the rest at flush")
    c = voice.Chunker()
    out = []
    for d in ["Two thi", "ngs need you", ". The Mondays", " build is at 1.4.2 and waiting.",
              " Want me to", " release it?"]:
        out.append(c.feed(d))
    check("a sentence comes out as soon as the space after its full stop arrives; "
          "a decimal point (1.4.2) is not an end",
          out == [[], [], ["Two things need you."], [],
                  ["The Mondays build is at 1.4.2 and waiting."], []], str(out))
    check("the last sentence, with no space after it, comes at flush",
          c.flush() == ["Want me to release it?"])
    check("and flush leaves nothing behind", c.flush() == [] and c.feed("") == [])
    c = voice.Chunker()
    check("a block's end (BLOCK_END) ends the sentence without waiting for more",
          c.feed("Let me check the board") == [] and c.feed(CR.BLOCK_END) == ["Let me check the board"])
    c = voice.Chunker()
    said = c.feed("**Two** things: `tsk_1` is *ready*.\n\n- First item. ") + c.flush()
    check("markdown and code marks are not read aloud",
          said == ["Two things: tsk_1 is ready.", "First item."], str(said))
    check("punctuation alone is not spoken", voice.Chunker().feed("... ") == [])


def test_clauses_cut_long_sentences_at_about_90_characters():
    print("\nvoice.clauses: a long sentence a clause at a time, short ones whole")
    short = "Nothing needs you right now."
    check("a sentence under the limit stays whole", voice.clauses(short) == [short])
    long = ("Yes, the Mondays build passed review and is waiting for your release, "
            "which I recommend doing today before noon.")
    got = voice.clauses(long)
    check("cut at the comma, the short opening clause ('Yes,') kept with the next",
          got == ["Yes, the Mondays build passed review and is waiting for your release,",
                  "which I recommend doing today before noon."], str(got))
    quoted = ('A clear, friendly choice is "Talk Mode," since it tells people right away '
              'that they can just speak to the dashboard.')
    got = voice.clauses(quoted)
    check("a comma inside a closing quote is a place to cut too",
          got == ['A clear, friendly choice is "Talk Mode,"',
                  "since it tells people right away that they can just speak to the dashboard."],
          str(got))
    run_on = "word " * 40
    check("a sentence with nowhere to cut stays whole rather than breaking mid-phrase",
          voice.clauses(run_on) == [run_on.strip()])
    check("nothing out of nothing", voice.clauses("  ") == [])
    pieces = voice.clauses("Alpha beta gamma delta, " * 12 + "end.")
    check("no piece is far over the limit when there are commas to cut at",
          all(len(p) <= voice.CLAUSE_AT + 30 for p in pieces) and len(pieces) > 2,
          str([len(p) for p in pieces]))
    check("and nothing is lost", " ".join(pieces) == ("Alpha beta gamma delta, " * 12 + "end."))


def test_vocab_tool_lines_and_wav_checks():
    print("\nvoice: whisper's vocabulary, the spoken tool lines, and what audio is accepted")
    v = voice.vocab_prompt(["Mondays", "Fathom", "mondays", "", None, "Silk  Swing"])
    check("project titles join the fixed words, once each, spaces tidied",
          v.startswith(voice.VOCAB_WORDS) and v.count("Mondays") == 1
          and "Fathom" in v and "Silk Swing" in v and v.endswith("."), v)
    check("the prompt never outgrows whisper's", len(voice.vocab_prompt(["x" * 50] * 100))
          <= voice.VOCAB_MAX)
    check("a silkworm board command is 'checking the board'",
          voice.tool_line("Bash", {"command": "./bin/silkworm tasks --all"}) == "Checking the board.")
    check("git, Read and an unknown tool get their own lines",
          (voice.tool_line("Bash", {"command": "git log -3"}),
           voice.tool_line("Read", {"file_path": "x"}),
           voice.tool_line("Mystery", None))
          == ("Looking at the code history.", "Reading a file.", "Working on it."))
    check("a 16 kHz mono 16-bit WAV is accepted, with its length",
          abs(voice.check_wav(_wav(2.5)) - 2.5) < 0.01)
    for bad, why in ((_wav(1, rate=44100), "44100"), (_wav(1, channels=2), "2 channel"),
                     (b"not a wav", "not a WAV"), (_wav(0), "empty"),
                     (_wav(voice.MAX_SECONDS + 1), "the most is")):
        try:
            voice.check_wav(bad)
            check(f"refused ({why})", False)
        except ValueError as e:
            check(f"refused, saying why ({why})", why in str(e), str(e))


# --- a spoken turn, faked speech -------------------------------------------------

class FakeSpeech:
    def __init__(self, heard="what needs me today"):
        self.heard = heard
        self.said = []
        self.stt_prompts = []

    def stt(self, wav, prompt=""):
        self.stt_prompts.append(prompt)
        return self.heard

    def tts(self, text):
        self.said.append(text)
        return {"id": f"{len(self.said):016x}", "seconds": 1.0}

    def acks(self):
        return [{"id": "a" * 16, "text": "On it.", "seconds": 0.6}]


def test_voice_turn_streams_stt_ack_sentences_and_status():
    print("\nVoiceTurn.run: stt, ack, each sentence with its audio, a status line for a quiet tool, done")
    events = []
    clock = [0.0]
    speech = FakeSpeech()
    turn = voice.VoiceTurn(speech, events.append, clock=lambda: clock[0])
    sent = []

    def deliver(text, hooks):
        sent.append((text, hooks["prefix"]))

        def run():
            hooks["on_start"](types.SimpleNamespace(stop=lambda grace=5.0: None))
            hooks["on_text"]("Let me check the board.")
            hooks["on_text"](CR.BLOCK_END)
            hooks["on_activity"]("Bash", {"command": "silkworm tasks"})
            clock[0] += voice.STATUS_AFTER_S + 1      # the tool runs quietly
            _wait(lambda: any(e.get("stage") == "status" for e in events), 3)
            hooks["on_text"]("Two things need you. The first is")
            hooks["on_text"](" a release.")
            hooks["done"].set()
        threading.Thread(target=run, daemon=True).start()
        return {"ok": True, "key": "D1:1.0", "ref": "9.9"}
    timings = turn.run(_wav(1), vocab="Silkworm.", deliver=deliver, acks=speech.acks())
    stages = [e["stage"] for e in events]
    check("events in order: start, stt, ack, sent, then speech, done last",
          stages[:4] == ["start", "stt", "ack", "sent"] and stages[-1] == "done", str(stages))
    check("the text sent is what was heard, with the voice rules as the prefix",
          sent == [("what needs me today", voice.VOICE_RULES)], str(sent))
    check("whisper got the vocabulary prompt", speech.stt_prompts == ["Silkworm."])
    spoken = [(e["stage"], e["text"]) for e in events if e["stage"] in ("sentence", "status")]
    check("what it said before the tool, a status line while it ran, then the answer",
          spoken == [("sentence", "Let me check the board."), ("status", "Checking the board."),
                     ("sentence", "Two things need you."), ("sentence", "The first is a release.")],
          str(spoken))
    check("each spoken line carries its clip's URL on the bot",
          all(e["audio"].startswith("/voice/audio/") and e["audio"].endswith(".wav")
              for e in events if e["stage"] in ("ack", "sentence", "status")))
    check("timings per stage are in done and returned",
          {"stt_done", "ack_sent", "first_text", "first_sentence_audio", "turn_done", "total"}
          <= set(timings) and events[-1]["timings"] == timings, str(timings))

    events.clear()
    turn = voice.VoiceTurn(FakeSpeech(heard="  "), events.append)
    turn.run(_wav(1), vocab="", deliver=lambda t, h: check("never sent", False) or {})
    check("heard nothing: no turn, done says so",
          [e["stage"] for e in events] == ["start", "stt", "done"]
          and events[-1].get("error") == "heard nothing", str(events))
    events.clear()
    turn = voice.VoiceTurn(FakeSpeech(), events.append)
    turn.run(_wav(1), vocab="", deliver=lambda t, h: {"ok": False, "error": "unknown thread"})
    check("a refused send ends the turn with the refusal",
          events[-1].get("error") == "unknown thread", str(events[-1]))
    events.clear()
    turn = voice.VoiceTurn(FakeSpeech(), events.append)

    def silent(text, hooks):
        hooks["done"].set()
        return {"ok": True}
    turn.run(_wav(1), vocab="", deliver=silent)
    check("a turn that said nothing to speak says so aloud rather than going quiet",
          [e["text"] for e in events if e["stage"] == "sentence"]
          == ["I didn't get a spoken answer. The thread has what happened."])


# Reads its prompt, as the CLI does, then works (quietly) for a minute.
SLEEPER = "#!/bin/sh\ncat > /dev/null\nexec sleep 60\n"


def test_cancel_stops_the_run_within_a_second():
    print("\n/voice-cancel: the claude run is gone within a second, nothing more is said")
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        fake = d / "claude"
        fake.write_text(SLEEPER)
        fake.chmod(0o755)
        events = []
        turns = voice.Turns()
        turn = voice.VoiceTurn(FakeSpeech(), events.append)
        turns.add(turn)
        started = threading.Event()
        box = {}

        def deliver(text, hooks):
            def run():
                try:
                    CR.run_turn(hooks["prefix"] + text, binary=str(fake), cwd=str(d),
                                permission_args=[], on_text=hooks["on_text"],
                                on_start=lambda h: (hooks["on_start"](h), box.update(h=h),
                                                    started.set()))
                except CR.ClaudeStopped:
                    box["stopped"] = True
                except BaseException as e:     # anything else is the failure
                    box["error"] = repr(e)
                finally:
                    hooks["done"].set()
            threading.Thread(target=run, daemon=True).start()
            return {"ok": True}
        runner = threading.Thread(target=turn.run, args=(_wav(1),),
                                  kwargs={"vocab": "", "deliver": deliver}, daemon=True)
        runner.start()
        check("the run started", started.wait(5))
        proc = box["h"].proc
        t = time.monotonic()
        check("cancel finds the turn by its id", turns.cancel(turn.id))
        check("and returns at once", time.monotonic() - t < 0.2)
        gone = _wait(lambda: proc.poll() is not None, 1.5)
        took = time.monotonic() - t
        check(f"the claude child is gone within a second ({took:.2f}s)", gone and took < 1.2)
        runner.join(5)
        check("the voice turn ends, marked cancelled", not runner.is_alive()
              and events[-1]["stage"] == "done" and events[-1]["timings"]["cancelled"])
        check("the run ended as stopped", _wait(lambda: box.get("stopped") is True, 3), str(box))
        check("nothing was spoken after the cancel",
              not [e for e in events if e["stage"] in ("sentence", "status")], str(events))
        check("an unknown id cancels nothing", turns.cancel("nope") is False)

    # A cancel that lands before the run has started (still transcribing, or
    # queued behind the thread's running turn) stops it the moment it starts.
    stops = []
    turn = voice.VoiceTurn(FakeSpeech(), lambda e: True)
    turn.stop()
    turn.attach(types.SimpleNamespace(stop=lambda grace=5.0: stops.append(grace)))
    check("a run that starts after the cancel is stopped at once",
          _wait(lambda: stops == [voice.VoiceTurn.STOP_GRACE_S], 2), str(stops))

    # The page hanging up (barge-in, the tab closed) is a cancel.
    stops.clear()
    turn = voice.VoiceTurn(FakeSpeech(), lambda e: False)
    turn.attach(types.SimpleNamespace(stop=lambda grace=5.0: stops.append(grace)))
    turn.emit({"stage": "sentence"})
    check("an emit the page no longer reads stops the turn",
          turn.cancelled.is_set() and _wait(lambda: stops != [], 2))


# --- a spoken question lands in its thread like a typed one -----------------------

def _voice_bot(tmp: Path, speech):
    bot = _web_bot(tmp)
    deliver = bot.web.__globals__["deliver_web_message"]
    run_turns = []
    hv = _bot_func("handle_voice", voice=voice, SPEECH=speech, VOICE_TURNS=voice.Turns(),
                   VOICE_SPOKEN=voice.Spoken(),
                   deliver_web_message=deliver, voice_acks=lambda: speech.acks(),
                   voice_vocab=lambda: "Silkworm.", OPERATOR=types.SimpleNamespace(thread=lambda: "D1:1.0"),
                   THREAD_KEY_RE=re.compile(r"[A-Z0-9]+:[0-9.]+"), base64=base64,
                   binascii=__import__("binascii"), json=json, log=logging.getLogger("t"),
                   dashowner=types.SimpleNamespace(from_visualizer=lambda c, s, p: (False, "not the visualizer")),
                   WEB_PEER_PROBE=None)
    return bot, hv, run_turns


def test_a_voice_turn_lands_in_the_thread_like_a_typed_one():
    print("\nhandle_voice: what you said is the thread's message, task and turn, as typed")
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        speech = FakeSpeech(heard="What needs me today?")
        bot, handle_voice, _ = _voice_bot(d, speech)
        prompt_fn = bot.hooks["prompt"]
        # The real handle_prompt; its fake run_turn streams the reply's text.
        real_run = prompt_fn.__globals__["run_turn"]
        seen_kwargs = []

        def run_turn(prompt, session_id=None, **kw):
            seen_kwargs.append(kw)
            if kw.get("on_start"):
                kw["on_start"](types.SimpleNamespace(stop=lambda grace=5.0: None, interactive=False))
            if kw.get("on_text"):
                kw["on_text"]("Nothing needs you right now.")
                kw["on_text"](CR.BLOCK_END)
            return real_run(prompt, session_id=session_id, **kw)
        prompt_fn.__globals__["run_turn"] = run_turn
        # Neither thread has earlier Slack history to read in.
        prompt_fn.__globals__["thread_context"] = lambda *a: ""
        bot.store.update("D1:1.0", title="operator")
        bot.store.update("D1:2.0", title="typed")

        events = []
        handle_voice({"audio": base64.b64encode(_wav(2)).decode()}, events.append)
        typed = bot.web({"key": "D1:2.0", "text": "What needs me today?"})
        check("the typed one was sent", typed.get("ok"), str(typed))
        _wait(lambda: len(bot.tasks.by_thread("D1:2.0")) == 1
              and bot.tasks.by_thread("D1:2.0")[0]["state"] == "done", 5)

        stages = [e["stage"] for e in events]
        check("the voice turn streamed through to done", stages[-1] == "done"
              and "sent" in stages and not events[-1].get("error"), str(events))
        sent = next(e for e in events if e["stage"] == "sent")
        check("into the operator's home thread by default", sent["key"] == "D1:1.0", str(sent))

        def echo(key):
            return [p["text"] for p in bot.posted
                    if p.get("thread_ts") == key.split(":")[1] and "text" in p
                    and "What needs me" in p["text"]]
        check("the message posted in the thread is what you said, exactly as typed",
              echo("D1:1.0") == echo("D1:2.0") and echo("D1:1.0"),
              f"{echo('D1:1.0')} vs {echo('D1:2.0')}")
        v_task, t_task = bot.tasks.by_thread("D1:1.0")[0], bot.tasks.by_thread("D1:2.0")[0]
        same = ("title", "goal", "role", "source", "state", "project")
        check("its task is the typed one's: " + ", ".join(same),
              all(v_task.get(f) == t_task.get(f) for f in same),
              str({f: (v_task.get(f), t_task.get(f)) for f in same}))
        check("the voice rules are nowhere in the task", "Spoken by voice" not in json.dumps(v_task))
        voice_prompt = next(p["prompt"] for p in bot.prompts if "Spoken by voice" in p["prompt"])
        typed_prompt = next(p["prompt"] for p in bot.prompts if "Spoken by voice" not in p["prompt"])
        check("the turn's prompt is the typed one's with the voice rules ahead of it",
              voice_prompt == voice.VOICE_RULES + "\n\n" + typed_prompt, repr(voice_prompt))
        check("the reply's text streamed in was spoken",
              [e["text"] for e in events if e["stage"] == "sentence"]
              == ["Nothing needs you right now."], str(events))
        check("only the spoken turn asked for the streamed text",
              sum(1 for kw in seen_kwargs if kw.get("on_text")) == 1)
        check("the reply landed in the thread as the typed one's did",
              sum(1 for p in bot.posted if str(p.get("update") or "").startswith("the reply"))
              == 2, str(bot.posted))

        events.clear()
        handle_voice({"audio": base64.b64encode(_wav(1)).decode(), "key": "D1:2.0",
                      "dashboard_owner": {"user": "U_ME"}}, events.append)
        check("a dashboard_owner on a connection the visualizer did not open is dropped",
              not any("_web_owner" in str(t) and "U_ME" in str(t)
                      for t in bot.tasks.by_thread("D1:2.0")))
        check("a key names another thread", any(e.get("key") == "D1:2.0" for e in events), str(events))
        for payload, why in (({"audio": "!!"}, "base64"),
                             ({"audio": base64.b64encode(_wav(1, rate=8000)).decode()}, "16 kHz"),
                             ({"audio": base64.b64encode(_wav(1)).decode(), "key": "nope"}, "unknown thread")):
            events.clear()
            handle_voice(payload, events.append)
            check(f"refused before anything runs: {why}",
                  [e["stage"] for e in events] == ["done"] and events[0]["error"], str(events))


def test_the_voice_rules_sit_right_before_the_question_after_the_history():
    print("\nhandle_prompt: in a fresh session, the spoken-reply rules follow the thread's history")
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        speech = FakeSpeech(heard="What needs me today?")
        bot, handle_voice, _ = _voice_bot(d, speech)
        prompt_fn = bot.hooks["prompt"]
        history = "Earlier in this thread:\n" + "a long message about the kitchen.\n" * 400
        asked = []
        prompt_fn.__globals__["thread_context"] = lambda *a: (asked.append(a), history)[1]
        bot.store.update("D1:1.0", title="operator")

        events = []
        handle_voice({"audio": base64.b64encode(_wav(2)).decode()}, events.append)
        check("the voice turn streamed through to done",
              events and events[-1]["stage"] == "done" and not events[-1].get("error"), str(events))
        check("the thread's history was read in", asked, "thread_context never called")
        prompt = next(p["prompt"] for p in bot.prompts if "Spoken by voice" in p["prompt"])
        h, r, q = (prompt.find(history), prompt.find(voice.VOICE_RULES),
                   prompt.find("What needs me today?"))
        check("the prompt opens with the history", h == 0, repr(prompt[:80]))
        check("the rules come after the history, not ahead of it",
              r > h + len(history) - 1, f"history at {h}, rules at {r}")
        check("and right before the question, nothing between them",
              prompt[r:q] == voice.VOICE_RULES + "\n\n", repr(prompt[r - 40:q + 30]))


def test_a_voice_turn_waits_behind_a_running_turn_rather_than_being_sent_into_it():
    print("\nhandle_prompt: a spoken question is never sent into the thread's running turn")
    src = (Path(__file__).resolve().parent.parent / "bot.py").read_text()
    tree = ast.parse(src)
    fn = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "handle_prompt")
    body = ast.unparse(fn)
    check("the injection is skipped for a voice message",
          "if lock.locked() and (not text.startswith('!')) and (not voice_hooks):" in body)
    check("only a web message carries voice hooks",
          "voice_hooks = event.get('_voice') or {} if event.get('_web') else {}" in body)


# --- what is never said, and turns that go wrong --------------------------------
# From review and a live run (2026-12-15): a turn with no tools wrote its tool
# calls out as text, in a loop, and every line of it was read aloud.

def test_markup_paths_lists_and_length_are_handled():
    print("\nvoice.Chunker: tool-call markup unsaid, paths said as 'a file', list "
          "markers kept with their item, nothing too long for speech")
    c = voice.Chunker()
    said = (c.feed('Let me look. <invoke name="Bash"> <parameter name="command">cat '
                   '/Users/me/x/y.md;')
            + c.feed(" ls -la</parameter> </invoke> Done, see ~/workspace/a/b.py for it. ")
            + c.flush())
    check("nothing inside the markup, across sentence pieces, is spoken",
          said == ["Let me look.", "Done, see a file for it."], str(said))
    c = voice.Chunker()
    said = c.feed("Two things. 1. The release. 2. The review. ") + c.flush()
    check("'1.' is a list marker, not a sentence of its own",
          said == ["Two things.", "The release.", "The review."], str(said))
    c = voice.Chunker()
    long = " ".join(["word"] * 200)
    pieces = c.feed(long) + c.flush()
    check("a piece with nowhere to cut is cut between words, under what speech takes",
          all(len(p) <= voice.PIECE_MAX for p in pieces) and " ".join(pieces) == long,
          str([len(p) for p in pieces]))


class _FlakySpeech(FakeSpeech):
    def tts(self, text):
        if "boom" in text:
            raise KeyError("id")          # not a SpeechError
        return super().tts(text)


def test_a_turn_that_goes_wrong_still_ends_and_says_so():
    print("\nVoiceTurn: a send that raises, a failed clip, a long answer, a hang-up at the ack")
    events = []

    def raising(text, hooks):
        raise RuntimeError("can't start new thread")
    turn = voice.VoiceTurn(FakeSpeech(), events.append)
    turn.run(_wav(1), vocab="", deliver=raising)
    check("a send that raises ends the turn with done and the reason",
          events[-1]["stage"] == "done" and "failed sending" in events[-1].get("error", ""),
          str(events[-1]))
    check("and its speech thread is gone", _wait(lambda: not any(
        t.name == "voice-tts" and t.is_alive() for t in threading.enumerate()), 2))

    events.clear()
    turn = voice.VoiceTurn(_FlakySpeech(), events.append)

    def talk(text, hooks):
        hooks["on_text"]("This goes boom. This is fine. ")
        hooks["done"].set()
        return {"ok": True}
    turn.run(_wav(1), vocab="", deliver=talk)
    check("a clip that fails is one error; the next sentence is still spoken",
          [e["stage"] for e in events if e["stage"] in ("error", "sentence")]
          == ["error", "sentence"] and events[-1]["stage"] == "done", str(events))

    events.clear()
    speech = FakeSpeech()
    turn = voice.VoiceTurn(speech, events.append)

    def ramble(text, hooks):
        for i in range(voice.MAX_PIECES + 10):
            hooks["on_text"](f"Sentence number {i}. ")
        hooks["done"].set()
        return {"ok": True}
    turn.run(_wav(1), vocab="", deliver=ramble)
    spoken = [e["text"] for e in events if e["stage"] in ("sentence", "status")]
    check(f"at most {voice.MAX_PIECES} sentences, then 'more in the thread', then quiet",
          len(spoken) == voice.MAX_PIECES + 1 and spoken[-1] == "There's more in the thread.",
          f"{len(spoken)} {spoken[-2:]}")

    sent = []

    def emit(e):
        events.append(e)
        return e.get("stage") != "ack"          # hangs up as the ack goes
    turn = voice.VoiceTurn(FakeSpeech(), emit)
    turn.run(_wav(1), vocab="", acks=FakeSpeech().acks(),
             deliver=lambda t, h: sent.append(t) or h["done"].set() or {"ok": True})
    check("hung up as the ack went: nothing is sent to the thread", sent == [], str(sent))


def test_status_waits_for_the_tools_own_silence_and_heartbeats_notice_a_hangup():
    print("\nVoiceTurn: the status line counts from the tool's start; a quiet wait heartbeats")
    clock = [100.0]
    turn = voice.VoiceTurn(FakeSpeech(), lambda e: True, clock=lambda: clock[0])
    turn.chunker = voice.Chunker()
    turn._said_at = 90.0                     # the ack, ten seconds ago (thinking)
    turn.on_activity("Bash", {"command": "silkworm tasks"})
    turn._status_tick()
    check("a tool that has just started is not announced", not turn._lines, str(turn._lines))
    clock[0] += voice.STATUS_AFTER_S + 0.1
    turn._status_tick()
    check("four seconds into it, it is", turn._lines == [("status", "Checking the board.")])

    events, stops = [], []
    clock = [0.0]

    def emit(e):
        events.append(e)
        return e.get("stage") != "wait"      # the page is gone
    turn = voice.VoiceTurn(FakeSpeech(), emit, clock=lambda: clock[0])

    def queued(text, hooks):
        def later():
            hooks["on_start"](types.SimpleNamespace(stop=lambda grace=5.0: stops.append(1)))
            end = time.monotonic() + 3          # bounded: a broken heartbeat fails, not hangs
            while not turn.cancelled.is_set() and time.monotonic() < end:
                clock[0] += 0.5
                time.sleep(0.05)
            hooks["done"].set()
        threading.Thread(target=later, daemon=True).start()
        return {"ok": True}
    turn.run(_wav(1), vocab="", deliver=queued)
    check("waiting quietly, the stream says so; the failed write stops the turn",
          any(e["stage"] == "wait" for e in events) and turn.cancelled.is_set()
          and _wait(lambda: stops, 2), str([e["stage"] for e in events]))


def test_subagent_text_and_typed_messages_are_not_spoken():
    print("\nclaude_runner.TextStream skips a subagent's writing; a voice turn takes no typed message")
    s = CR.TextStream()
    sub = dict(_delta("I am the helper."), parent_tool_use_id="toolu_1")
    check("a stream_event with a parent tool use is not the reply", s.read(sub) is None)
    check("the reply's own delta still is", s.read(_delta("Mine.")) == "Mine.")
    src = (Path(__file__).resolve().parent.parent / "bot.py").read_text()
    check("a spoken question's run is not interactive, so nothing typed is answered aloud",
          "interactive=role_name != roles.OPERATOR and not voice_hooks" in src)


# --- its own voice, heard back, is never sent ------------------------------------

REPLY = ["On it.", "Yes, the Fathom update was approved this morning,",
         "and it went live on the App Store at nine.", "There's one review left in the thread."]


def test_is_echo_knows_its_own_voice_not_yours():
    print("\nvoice.is_echo: a transcript of what it just said is its own voice; your answers aren't")
    # What whisper makes of a muffled echo: words dropped, misheard, run together.
    for heard in ("Yes, the Fathom update was approved this morning.",
                  "the fathom update was approved this morning and it went live",
                  "And it went live on the app store at 9.",       # misheard "nine"
                  "theres one review left in the thread",
                  "There’s one review left in the thread."):       # a curly apostrophe
        check(f"its own voice: {heard!r}", voice.is_echo(heard, REPLY))
    for heard in ("Yes.", "Stop that.", "Yes, land it.", "What about Mondays?",
                  "is it approved or live",                         # some of its words: you
                  "yes the Fathom update morning live store review", # all its words, mostly scattered: you
                  "Was the Mondays update approved too?",          # some of its words, not most
                  "Deploy the bot now please", ""):
        check(f"you: {heard!r}", not voice.is_echo(heard, REPLY))
    check("nothing said lately: nothing is an echo",
          not voice.is_echo("Yes, the Fathom update was approved this morning.", []))


def test_spoken_memory_and_what_the_page_sends():
    print("\nvoice.Spoken: what each thread said aloud, kept ECHO_WINDOW_S; the page's list kept short")
    t = [0.0]
    mem = voice.Spoken(window=120, clock=lambda: t[0])
    mem.record("D1:1.0", "Yes, it was approved.")
    t[0] = 60
    mem.record("D1:1.0", "It went live.")
    mem.record("D2:2.0", "Other thread.")
    check("per thread, in order", mem.recent("D1:1.0") == ["Yes, it was approved.", "It went live."]
          and mem.recent("D2:2.0") == ["Other thread."])
    t[0] = 150
    check("forgotten after the window", mem.recent("D1:1.0") == ["It went live."], mem.recent("D1:1.0"))
    t[0] = 1000
    check("all of it, in time", mem.recent("D1:1.0") == [] and mem.recent("D2:2.0") == [])
    got = voice.page_spoken(["a" * 5000, 3, None, " ", "ok"] + ["x"] * 100)
    check("the page's list: strings only, each cut short, the last few",
          len(got) <= voice.ECHO_PAGE_LINES and all(isinstance(x, str) for x in got)
          and max(len(x) for x in got) <= voice.ECHO_PAGE_CHARS, got[:3])
    check("anything but a list is nothing", voice.page_spoken("Yes it was") == []
          and voice.page_spoken({"a": 1}) == [])


def test_a_voice_turn_drops_a_transcript_of_its_own_reply():
    print("\nVoiceTurn.run / handle_voice: its own reply, transcribed, is dropped -- no stt line, "
          "no ack, nothing sent")
    events, sent = [], []
    turn = voice.VoiceTurn(FakeSpeech(heard="the Fathom update was approved this morning"), events.append)
    def deliver(text, hooks):
        # Were it sent, the turn ends at once (so a broken drop fails here, not hangs).
        sent.append(text)
        hooks["done"].set()
        return {"ok": True}
    turn.run(_wav(1), vocab="", deliver=deliver, acks=[{"id": "a" * 16, "text": "On it."}], spoken=REPLY)
    check("nothing sent", sent == [], sent)
    check("an echo line, then done 'heard itself'; no stt, no ack",
          [e["stage"] for e in events] == ["start", "echo", "done"]
          and events[-1]["error"] == "heard itself", events)
    # And through the bot: what one turn said is remembered for the next.
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        speech = FakeSpeech(heard="What needs me today?")
        bot, handle_voice, _ = _voice_bot(d, speech)
        prompt_fn = bot.hooks["prompt"]
        real_run = prompt_fn.__globals__["run_turn"]

        def run_turn(prompt, session_id=None, **kw):
            if kw.get("on_start"):
                kw["on_start"](types.SimpleNamespace(stop=lambda grace=5.0: None, interactive=False))
            if kw.get("on_text"):
                kw["on_text"]("Nothing needs you right now, the board is clear.")
                kw["on_text"](CR.BLOCK_END)
            return real_run(prompt, session_id=session_id, **kw)
        prompt_fn.__globals__["run_turn"] = run_turn
        prompt_fn.__globals__["thread_context"] = lambda *a: ""
        bot.store.update("D1:1.0", title="operator")
        first = []
        handle_voice({"audio": base64.b64encode(_wav(2)).decode()}, first.append)
        check("the first turn was answered", first and not first[-1].get("error"), first)
        _wait(lambda: bot.tasks.by_thread("D1:1.0")
              and bot.tasks.by_thread("D1:1.0")[0]["state"] == "done", 5)
        n_tasks, n_prompts = len(bot.tasks.by_thread("D1:1.0")), len(bot.prompts)
        speech.heard = "nothing needs you right now the board is clear"
        echo = []
        handle_voice({"audio": base64.b64encode(_wav(2)).decode()}, echo.append)
        check("the mic hearing that reply back (a page that sends no timing): dropped, as itself",
              [e["stage"] for e in echo] == ["start", "echo", "done"]
              and echo[-1]["error"] == "heard itself", echo)
        check("no message, no task, no turn", len(bot.tasks.by_thread("D1:1.0")) == n_tasks
              and len(bot.prompts) == n_prompts)
        # What the page says it played counts too (only to drop, never to send).
        speech.heard = "the update went live at nine this morning"
        page = []
        handle_voice({"audio": base64.b64encode(_wav(2)).decode(),
                      "spoken": ["The update went live at nine this morning."]}, page.append)
        check("a line the page played, heard back: dropped",
              [e["stage"] for e in page] == ["start", "echo", "done"], page)
        # The page says nothing was sounding as you spoke: you repeating its
        # words just after it finished ("...the board is clear") is you.
        speech.heard = "nothing needs you right now the board is clear"
        said = []
        handle_voice({"audio": base64.b64encode(_wav(2)).decode(), "spoken": []}, said.append)
        check("its words, when the page says nothing was sounding: sent (the page's timing decides)",
              "sent" in [e["stage"] for e in said] and not said[-1].get("error"), said)
        speech.heard = "Thanks, what about Mondays?"
        mine = []
        handle_voice({"audio": base64.b64encode(_wav(2)).decode()}, mine.append)
        check("then you, asking something new: sent as ever",
              "sent" in [e["stage"] for e in mine] and not mine[-1].get("error"), mine)
