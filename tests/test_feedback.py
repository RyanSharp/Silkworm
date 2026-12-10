"""In-app feedback in the operator's sweep (feedback.py).

Run by tests/run.py with every other tests/test_*.py; see tests/harness.py."""

from harness import *  # noqa: F401,F403

import types


def _fb():
    import feedback
    return feedback


def _item(n, at, sender="Andrew", body="weekly group discussions?", ver="1.2.1 (49)"):
    return {"id": f"00000000-0000-0000-0000-{n:012d}", "created_at": at,
            "sender": sender, "app_version": ver, "body": body}


class _FakeDB:
    """A feedback table, read the way fetch_supabase reads one: newer than the
    watermark (created_at, then id), oldest first, at most `limit`."""

    def __init__(self, rows, fail=None):
        self.rows, self.fail, self.marks = list(rows), fail, []

    def __call__(self, src, mark, limit):
        self.marks.append(mark)
        if self.fail:
            raise self.fail
        key = (mark["created_at"], mark["id"]) if mark else ("", "")
        new = sorted((r for r in self.rows if (r["created_at"], r["id"]) > key),
                     key=lambda r: (r["created_at"], r["id"]))
        return new[:limit]


SRC = [{"project": "mondays", "app": "Mondays", "kind": "supabase", "ref": "x" * 20}]


def test_feedback_shows_each_item_once_and_only_after_a_post():
    F = _fb()
    print("\nin-app feedback: new items once, the watermark moving only after a post")
    tmp = Path(tempfile.mkdtemp())
    marks = F.Watermarks(tmp / "feedback.json")
    db = _FakeDB([_item(1, "2026-10-05T12:56:00+00:00", "Stephanie Song", "This is test feedback"),
                  _item(2, "2026-11-23T18:16:29.635188+00:00")])
    first = F.check(SRC, marks, {"supabase": db})
    check("the first sweep reads everything, from no watermark",
          db.marks == [None] and [i["sender"] for i in first[0]["items"]]
          == ["Stephanie Song", "Andrew"] and first[0]["error"] is None, str(first))
    again = F.check(SRC, marks, {"supabase": db})
    check("a sweep that did not post leaves the watermark, so it shows them again",
          len(again[0]["items"]) == 2 and not (tmp / "feedback.json").exists())
    moved = marks.advance(again)
    check("a posted sweep moves it to the last item shown", moved == ["mondays"]
          and marks.mark("mondays")["id"].endswith("2")
          and marks.mark("mondays")["created_at"] == "2026-11-23T18:16:29.635188+00:00")
    check("saved with jsonstore (a .prev beside it)",
          (tmp / "feedback.json.prev").exists())
    nothing = F.check(SRC, marks, {"supabase": db})
    check("the next sweep reads from it and finds nothing", nothing[0]["items"] == []
          and db.marks[-1]["id"].endswith("2"))
    check("nothing new is silence: no block, no context",
          not F.wanted(nothing) and F.block(nothing) == "" and F.context(nothing) == "")
    check("and nothing to move", marks.advance(nothing) == [])

    # Same microsecond: the id breaks the tie, so neither is lost nor repeated.
    db.rows.append(_item(3, "2026-11-23T18:16:29.635188+00:00", "Ryan", "same instant"))
    tie = F.check(SRC, marks, {"supabase": db})
    check("an item sent in the same microsecond as the watermark still shows",
          [i["sender"] for i in tie[0]["items"]] == ["Ryan"])

    # More than fits: the rest wait, in order, for the next posted sweep.
    many = F.Watermarks(tmp / "many.json")
    big = _FakeDB([_item(n, f"2026-12-01T00:00:{n:02d}+00:00") for n in range(1, 8)])
    got = F.check(SRC, many, {"supabase": big}, limit=3)
    check("at most the limit shown, and it says more wait",
          len(got[0]["items"]) == 3 and got[0]["more"]
          and "waits for the next sweep" in F.block(got))
    many.advance(got)
    nxt = F.check(SRC, many, {"supabase": big}, limit=3)
    check("the next sweep picks up where it stopped",
          [i["id"][-1] for i in nxt[0]["items"]] == ["4", "5", "6"])


def test_feedback_failure_is_said_never_taken_for_none():
    F = _fb()
    print("\nin-app feedback: a failure to look is said as one")
    tmp = Path(tempfile.mkdtemp())
    marks = F.Watermarks(tmp / "feedback.json")
    down = _FakeDB([], fail=F.Unavailable("the database did not answer within 30s"))
    res = F.check(SRC, marks, {"supabase": down})
    check("an unreachable database is an error, not an empty list",
          res[0]["error"] and res[0]["items"] == [] and F.wanted(res))
    check("the sweep says it couldn't check",
          "Couldn't check Mondays feedback: the database did not answer" in F.block(res))
    check("and the operator is told too, without being asked for suggestions",
          "Couldn't check Mondays feedback" in F.context(res)
          and "FEEDBACK F<n>" not in F.context(res))
    check("and the watermark stays", marks.advance(res) == [] and marks.mark("mondays") is None)
    bug = F.check(SRC, marks, {"supabase": _FakeDB([], fail=KeyError("x"))})
    check("a bug in a reader is still a failure, not silence",
          bug[0]["error"] == "KeyError" and "Couldn't check" in F.block(bug))
    none = F.check([{**SRC[0], "kind": "carrier-pigeon"}], marks, {"supabase": down})
    check("a kind nobody reads says so", "no reader" in (none[0]["error"] or ""))


def test_feedback_block_carries_the_operators_suggestions():
    F = _fb()
    print("\nin-app feedback: Silkworm lists the items; the operator only suggests")
    res = [{"project": "mondays", "app": "Mondays", "more": False, "error": None,
            "items": [_item(1, "2026-10-05T12:56:00+00:00", "Stephanie Song", "This is test feedback",
                            "1.0 (32) · iPhone16,1 · iOS 26.7.1"),
                      _item(2, "2026-11-23T18:16:29+00:00", body="x" * 2000)]}]
    ctx = F.context(res)
    check("the operator reads each item, numbered, and how to answer",
          "F1. Mondays — Stephanie Song" in ctx and "F2. Mondays — Andrew" in ctx
          and "FEEDBACK F<n>:" in ctx and "never file a task" in ctx)
    reply = ("Landed tsk_1.\n*Needs you:*\n1. Approve the Cadence release?\n"
             "FEEDBACK F1: reply — it's a test, thank her\n"
             "*FEEDBACK F2: bigger idea to discuss — comments change the format*")
    rest, said = F.split_suggestions(reply)
    check("its FEEDBACK lines are taken out of the reply",
          "FEEDBACK" not in rest and rest.endswith("Approve the Cadence release?"), rest)
    check("and read by item", said == {"F1": "reply — it's a test, thank her",
                                       "F2": "bigger idea to discuss — comments change the format"},
          str(said))
    blk = F.block(res, said)
    lines = blk.splitlines()
    check("a New feedback block, one line per item, with sender, app version, time",
          lines[0] == "*New feedback:*" and lines[1].startswith(
              "F1. Stephanie Song · Mondays · iPhone · 1.0 (32) · iPhone 15 Pro [iPhone16,1] · iOS 26.7.1 · Oct ")
          and "→ reply — it's a test" in lines[1], blk)
    check("long text cut sanely", len(lines[2]) < 600 and "…" in lines[2], str(len(lines[2])))
    check("an item with no suggestion still shows",
          "(no suggestion given)" in F.block(res, {"F1": "reply"}))
    import operator_role as O
    long = "\n".join(f"- landed tsk_{i:04d}: something" for i in range(400)) + "\n*Needs you:* x"
    brief = "\n".join(f"- project{i}: ok" for i in range(200))
    body = O.compose_sweep(brief, long, 3700, tail=blk)
    check("the block is kept whole beneath a long brief and reply cut to one message",
          body.endswith(blk) and len(body) <= 3700 and "Needs you" in body, str(len(body)))

    # The reviewer's case: eight long items, a long brief and reply. What the
    # message cannot show must not be marked seen.
    many = [{"project": "mondays", "app": "Mondays", "more": False, "error": None,
             "items": [_item(n, f"2026-12-01T00:00:{n:02d}+00:00", body="y" * 400)
                       for n in range(1, 9)]}]
    text, shown = F.render(many, {}, limit=F.BLOCK_MAX)
    n_shown = len(shown[0]["items"])
    check("a block too long for its room shows what fits, in order, and says the rest wait",
          0 < n_shown < 8 and len(text) <= F.BLOCK_MAX and shown[0]["more"]
          and "waits for the next sweep" in text
          and all(f"F{i}. " in text for i in range(1, n_shown + 1))
          and f"F{n_shown + 1}. " not in text, f"{n_shown} {len(text)}")
    tmp = Path(tempfile.mkdtemp())
    wm = F.Watermarks(tmp / "fb.json")
    wm.advance(shown)
    check("and the watermark stops at the last one shown",
          wm.mark("mondays")["id"].endswith(str(n_shown)))
    body = O.compose_sweep(brief, long, 3700, tail=text)
    check("every item the block shows is in the posted message",
          all(f"F{i}. " in body for i in range(1, n_shown + 1)))

    # Suggestions the operator writes bulleted or bold are read; prose is not.
    for line in ("- FEEDBACK F1: reply — x", "**FEEDBACK F1:** reply — x",
                 "• FEEDBACK F1 — reply — x", "`FEEDBACK F1: reply — x`"):
        r, got = F.split_suggestions("done.\n" + line, ["F1"])
        check(f"suggestion read from {line!r}", got == {"F1": "reply — x"} and r == "done.",
              f"{got} {r!r}")
    prose = "Feedback 2. the old form got fixed\nfeedback f1: lower case"
    check("ordinary prose about feedback is left alone",
          F.split_suggestions(prose, ["F1", "F2"]) == (prose, {}))
    check("with nothing shown, no line is taken from the reply",
          F.split_suggestions("FEEDBACK F1: reply", []) == ("FEEDBACK F1: reply", {}))
    check("a label not shown is left in the reply",
          F.split_suggestions("FEEDBACK F9: reply", ["F1"]) == ("FEEDBACK F9: reply", {}))


def test_feedback_reader_is_select_only_and_keeps_secrets():
    F = _fb()
    print("\nin-app feedback: the reader only ever SELECTs, read-only, and leaks nothing")
    src = (BASE / "feedback.py").read_text()
    tree = ast.parse(src)
    docs = {id(n.body[0].value) for n in ast.walk(tree)
            if isinstance(n, (ast.Module, ast.FunctionDef, ast.ClassDef)) and n.body
            and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
    write = _re.compile(r"\b(insert|update|delete|merge|upsert|drop|alter|create|truncate|"
                        r"grant|revoke|copy|call|do|execute|perform|vacuum|lock|comment|"
                        r"refresh|reindex|cluster|notify|listen|set|reset|commit|"
                        r"savepoint|prepare|discard|import)\b", _re.I)
    sqlish = _re.compile(r"\b(select|from|where|begin|rollback|transaction|into|table)\b"
                        r"|\bpublic\.", _re.I)
    bad = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docs:
            if sqlish.search(n.value) and write.search(n.value):
                bad.append(n.value[:80])
    check("no SQL-looking string in feedback.py names a writing statement", not bad, str(bad))
    stmts = [s.strip().lower() for s in F.STATEMENTS]
    check("what psql runs is a read-only transaction around one SELECT, rolled back",
          stmts[0] == "begin transaction read only" and stmts[-1] == "rollback"
          and all(s.startswith("select ") for s in stmts[1:-1]) and len(stmts) == 3)
    check("with no second statement hidden in the SELECT", ";" not in F.SELECT)
    check("and the script is exactly those statements",
          [s.strip() for s in F.script().split(";") if s.strip()] == list(F.STATEMENTS))
    calls = [c for c in ast.walk(tree) if isinstance(c, ast.Call)
             and any(k.arg == "input" for k in c.keywords)]
    check("psql's only input is script()",
          len(calls) == 1 and all(isinstance(k.value, ast.Call) and getattr(k.value.func, "id", "")
                                  == "script" for k in calls[0].keywords if k.arg == "input"))
    check("the session defaults to read-only too",
          "default_transaction_read_only=on" in F.PGOPTIONS)

    home = Path(tempfile.mkdtemp())
    (home / ".supabase" / "projects").mkdir(parents=True)
    pw = "hunter2-" + "pw" * 6
    (home / ".supabase" / "projects" / ("r" * 20 + ".env")).write_text(
        f"SUPABASE_DB_HOST=pooler.example\nSUPABASE_DB_USER=postgres.r\n"
        f"SUPABASE_DB_PASSWORD={pw}\n")
    seen = {}

    def run(argv, **kw):
        seen.update(argv=argv, **kw)
        rows = [{"id": "a", "created_at": "2026-11-23T18:16:29.635188+00:00",
                 "app_version": "1.2.1", "body": "hi", "sender": None}]
        return types.SimpleNamespace(returncode=0, stdout=json.dumps(rows) + "\n", stderr="")
    got = F.fetch_supabase({"ref": "r" * 20}, {"created_at": "2026-10-05T00:00:00+00:00",
                                                "id": "z"}, home=home, run=run, psql="/bin/psql")
    check("rows come back as items, a missing name said as such",
          got == [{"id": "a", "created_at": "2026-11-23T18:16:29.635188+00:00",
                   "sender": "(no name)", "app_version": "1.2.1", "body": "hi"}], str(got))
    check("the password goes in the environment, never on the command line",
          pw not in " ".join(seen["argv"]) and seen["env"]["PGPASSWORD"] == pw)
    check("read-only options on the session, the script on stdin",
          seen["env"]["PGOPTIONS"] == F.PGOPTIONS and seen["input"] == F.script()
          and seen["argv"][-2:] == ["-f", "-"])
    check("the watermark passed as psql variables, not spliced into SQL",
          "since=2026-10-05T00:00:00+00:00" in seen["argv"] and "after_id=z" in seen["argv"]
          and "2026-10-05" not in seen["input"])

    def failing(argv, **kw):
        return types.SimpleNamespace(returncode=2, stdout="",
                                     stderr=f"psql: error: password authentication failed {pw}\n")
    try:
        F.fetch_supabase({"ref": "r" * 20}, None, home=home, run=failing, psql="/bin/psql")
        err = ""
    except F.Unavailable as e:
        err = str(e)
    check("a database error is Unavailable, with the password scrubbed",
          "authentication failed" in err and pw not in err, err)

    def hang(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 30)
    try:
        F.fetch_supabase({"ref": "r" * 20}, None, home=home, run=hang, psql="/bin/psql")
        err = ""
    except F.Unavailable as e:
        err = str(e)
    check("a hung database is Unavailable too", "did not answer" in err, err)
    try:
        F.fetch_supabase({"ref": "q" * 20}, None, home=home, run=run, psql="/bin/psql")
        err = ""
    except F.Unavailable as e:
        err = str(e)
    check("no credential file is Unavailable", "no credential file" in err, err)


def test_feedback_is_wired_into_the_sweep():
    F = _fb()
    print("\nin-app feedback: the sweep reads it, lists it, and moves on only once posted")
    tmp = Path(tempfile.mkdtemp())
    marks = F.Watermarks(tmp / "feedback.json")
    db = _FakeDB([_item(1, "2026-11-23T18:16:29+00:00")])
    fake = types.SimpleNamespace(**{k: getattr(F, k) for k in dir(F) if not k.startswith("__")})
    fake.sources = lambda: SRC
    fake.check = lambda srcs, state: F.check(srcs, state, {"supabase": db})
    shared = {}
    ns = lift("sweep_feedback", "sweep_feedback_block", "advance_feedback",
              feedback=fake, FEEDBACK=marks, SWEEP_FEEDBACK=shared)
    reply, blk, res = ns["sweep_feedback_block"]("tsk_s", "done.\nFEEDBACK F1: add to next release — easy")
    check("the sweep's message gets the block, with the suggestion",
          "*New feedback:*" in blk and "→ add to next release — easy" in blk and reply == "done.")
    ns["advance_feedback"](res, posted=False)
    check("a sweep that did not post does not move the watermark", marks.mark("mondays") is None)
    ns["advance_feedback"](res, posted=True)
    check("one that posted does", marks.mark("mondays") is not None)
    shared.clear()
    _, blk2, _ = ns["sweep_feedback_block"]("tsk_t", "done.")
    check("and the next sweep has nothing to say", blk2 == "")

    def boom(srcs, state):
        raise OSError("disk")
    fake.check = boom
    shared.clear()
    _, blk3, res3 = ns["sweep_feedback_block"]("tsk_u", "done.")
    check("a check that blew up is said in the sweep",
          "Couldn't check in-app feedback" in blk3, blk3)

    bot = (BASE / "bot.py").read_text()
    note = bot[bot.index("def operator_note("):]
    note = note[:note.index("\ndef ", 10)]
    check("the sweep's turn is told the new feedback",
          "feedback.context(sweep_feedback(" in note and "fresh=True" in note)
    body = bot[bot.index("        if role_name == roles.OPERATOR and operator_role.is_sweep(task):\n"
                         "            # The sweep promises"):]
    body = body[:body.index("            return\n")]
    check("execute_task posts the block with the reply, then moves the watermark only on a post",
          "sweep_feedback_block(tid, result.text)" in body
          and body.index("post_sweep(") < body.index("advance_feedback(")
          and "posted == 1" in body)
    import operator_role as O
    check("the operator's rules say feedback is the user's to act on",
          "acting on in-app feedback" in O.SWEEP_GOAL)


def test_feedback_config_and_state_file():
    F = _fb()
    print("\nin-app feedback: configured per project, its state gitignored")
    srcs = F.sources()
    check("Mondays configured in health.toml by its Supabase ref",
          srcs == [{"project": "mondays", "app": "Mondays", "kind": "supabase",
                    "ref": "twqhvixtqgdpwgmljnvm"}], str(srcs))
    check("a project plugs in with one table",
          [s["project"] for s in F.sources({"feedback": {"cadence": {"ref": "a" * 20},
                                                          "fathom": {"ref": "b" * 20}}})]
          == ["cadence", "fathom"])
    check("feedback.json is gitignored", subprocess.run(
        ["git", "check-ignore", "-q", F.STATE_NAME], cwd=BASE).returncode == 0)
    check("no credential in health.toml",
          not _re.search(r"PASSWORD|sb_secret|sbp_", (BASE / "health.toml").read_text()))


def test_feedback_lines_are_not_shown_twice_on_the_dashboard():
    import visualizer as V
    print("\nin-app feedback: the dashboard shows the note, not the operator's raw FEEDBACK lines")
    raw = "Swept.\n\n*Needs you:* nothing.\n\n- **FEEDBACK F1:** reply — thank them\nFEEDBACK F2: add to next release"
    tdir = Path(tempfile.mkdtemp())
    tr = tdir / "s.jsonl"
    tr.write_text("\n".join(json.dumps(e) for e in [
        {"type": "user", "timestamp": "t0", "message": {"content": "FEEDBACK F1: my words"}},
        {"type": "assistant", "timestamp": "t1",
         "message": {"content": [{"type": "text", "text": raw}]}},
        {"type": "assistant", "timestamp": "t2",
         "message": {"content": [{"type": "text", "text": "FEEDBACK F3: nothing else"},
                                 {"type": "tool_use", "id": "a", "name": "Bash",
                                  "input": {"command": "ls"}}]}},
    ]) + "\n")
    saved_find = V.find_transcript
    V.find_transcript = lambda sid: tr
    try:
        got = V.load_transcript("s")["messages"]
    finally:
        V.find_transcript = saved_find
    said = got[1]["blocks"][0]["text"]
    check("the sweep's reply keeps its prose and loses the FEEDBACK lines",
          "FEEDBACK" not in said and said.startswith("Swept.") and "Needs you" in said, said)
    check("a text block that was only FEEDBACK lines is dropped, the rest of the message kept",
          [b["type"] for b in got[2]["blocks"]] == ["tool"], str(got[2]))
    check("the owner's own words are never touched",
          got[0]["blocks"][0]["text"] == "FEEDBACK F1: my words", str(got[0]))
    check("ordinary prose mentioning feedback stays",
          V._as_shown("assistant", [{"type": "text", "text": "Feedback 2. the form"}])[0]["text"]
          == "Feedback 2. the form")
    viz = (BASE / "visualizer.py").read_text()
    check("search indexes the text as shown", "_as_shown(d[\"type\"], _block_list(" in viz)

    bot = (BASE / "bot.py").read_text()
    body = bot[bot.index("        if role_name == roles.OPERATOR and operator_role.is_sweep(task):\n"
                         "            # The sweep promises"):]
    body = body[:body.index("            return\n")]
    check("the sweep's task record keeps the reply without its FEEDBACK lines",
          '"text": reply[:4000]' in body and '"text": result.text' not in body)
    pre = bot[bot.index("quiet = task.get(\"source\") == \"defer\""):]
    pre = pre[:pre.index("uploaded = ")]
    check("so does the thread list's last-reply preview",
          "feedback.split_suggestions(result.text)" in pre and "reply=None if quiet else shown" in pre)


def test_feedback_block_keeps_failures_whole_with_several_projects_waiting():
    F = _fb()
    print("\nin-app feedback: a 'waits' note per project never pushes out a failure")
    apps = ["Mondays", "Cadence Planner", "Fathom Logic Puzzles", "Silk Swing Rope Arcade"]
    res = [{"project": a.lower(), "app": a, "more": False, "error": None,
            "items": [_item(n, f"2026-12-01T00:00:{n:02d}+00:00", body="z" * 400)
                      for n in range(1, 5)]} for a in apps]
    res.append({"project": "saga", "app": "Saga", "more": False, "items": [],
                "error": "connection refused by the Saga feedback source"})
    for limit in range(700, 1700, 37):
        text, shown = F.render(res, {}, limit=limit)
        check(f"limit {limit}: within room, every project's note and the failure whole",
              len(text) <= limit
              and text.endswith("Couldn't check Saga feedback: "
                                "connection refused by the Saga feedback source")
              and all(f"(more new {a} feedback waits for the next sweep)" in text
                      for a, r in zip(apps, shown) if r["more"]),
              f"{len(text)}\n{text[-300:]}")


def test_feedback_shows_device_names():
    F = _fb()
    print("\nin-app feedback: iPhone codes shown by name, raw code kept")
    ios = "1.2.1 (49) · iPhone18,2 · iOS 27.2.1"
    check("a known code gets its name, raw code in brackets",
          F.readable_version(ios) == "1.2.1 (49) · iPhone 17 Pro Max [iPhone18,2] · iOS 27.2.1",
          F.readable_version(ios))
    check("and is tagged iPhone", F.platform(ios) == "iPhone")
    for code, name in (("iPhone13,1", "iPhone 12 mini"), ("iPhone14,6", "iPhone SE (3rd generation)"),
                       ("iPhone17,5", "iPhone 16e"), ("iPhone18,4", "iPhone Air")):
        check(f"{code} is {name}", F.IPHONE_NAMES.get(code) == name)
    check("iPhone 12 through the 17 family are all named",
          {"iPhone 12", "iPhone 13", "iPhone 14", "iPhone 15", "iPhone 16", "iPhone 17"}
          <= set(F.IPHONE_NAMES.values()))
    unknown = "2.0 (60) · iPhone19,2 · iOS 28.0"
    check("an unknown code is shown raw, alone",
          F.readable_version(unknown) == unknown and F.platform(unknown) == "iPhone")
    android = "1.0 (1) · Google Pixel 8 · Android 16 (API 36)"
    check("Android passes through unchanged, tagged Android",
          F.readable_version(android) == android and F.platform(android) == "Android")
    for bad in ("", "1.2.1", "1.2.1 (49)·iPhone18,2", "iPhone18", "iPhone18,2x · iOS",
                "iPhone18,2,3", None, 42):
        got = F.readable_version(bad)
        check(f"malformed {bad!r} passes through", got == (bad if isinstance(bad, str) else ""),
              repr(got))
    check("no platform for a string that names none",
          F.platform("1.2.1") == "" and F.platform(None) == "" and F.platform("iPad14,1") == "")
    check("a bare code on its own is still named",
          F.readable_version("iPhone18,2") == "iPhone 17 Pro Max [iPhone18,2]"
          and F.platform("iPhone18,2") == "iPhone")
    res = [{"project": "mondays", "app": "Mondays", "more": False, "error": None,
            "items": [_item(1, "2026-12-01T10:00:00+00:00", ver=ios),
                      _item(2, "2026-12-01T11:00:00+00:00", ver=android),
                      _item(3, "2026-12-01T12:00:00+00:00", ver="1.2.1"),
                      _item(4, "2026-12-01T13:00:00+00:00", ver="")]}]
    blk = F.block(res).splitlines()
    check("the block shows the name and the platform",
          blk[1].startswith("F1. Andrew · Mondays · iPhone · 1.2.1 (49) · "
                            "iPhone 17 Pro Max [iPhone18,2] · iOS 27.2.1 · "), blk[1])
    check("Android in the block unchanged",
          blk[2].startswith(f"F2. Andrew · Mondays · Android · {android} · "), blk[2])
    check("no tag when none can be told", blk[3].startswith("F3. Andrew · Mondays 1.2.1 · "), blk[3])
    check("no version, nothing added", blk[4].startswith("F4. Andrew · Mondays · "), blk[4])
    check("what is stored is untouched", res[0]["items"][0]["app_version"] == ios)
