"""The dashboard's thread list as one-line rows, and the Tasks sheet list-first.

Run by tests/run.py with every other tests/test_*.py; see tests/harness.py."""

from harness import *  # noqa: F401,F403


# --- the row's preview line: stored when a turn ends -------------------------
# A row shows the newest reply's first line. It is kept on the session record
# when the turn ends (store.add_cost), so the list never reads a transcript per
# poll to show it.

def test_reply_line_is_stored_at_turn_end():
    import store as S
    import schema
    print("\nthe newest reply's first line, kept on the record when its turn ends")
    rl = S.reply_line
    check("the first line worth reading, markdown marks off",
          rl("\n\n## **Done.** The `x` ran\nmore") == "Done. The x ran", rl("\n\n## **Done.** The `x` ran\nmore"))
    check("a rule, a fence and blanks are skipped; a list mark comes off",
          rl("---\n```\nx = 1\n```\n\n- item one\n- two") == "item one", rl("---\n```\nx = 1\n```\n\n- item one"))
    check("a quote and a numbered list's marks come off too",
          rl("> 1. quoted step") == "quoted step", rl("> 1. quoted step"))
    check("whitespace is collapsed", rl("  a   b\tc  ") == "a b c")
    long = rl("w" * 500)
    check("cut at REPLY_LINE_MAX, ending in an ellipsis",
          len(long) == S.REPLY_LINE_MAX and long.endswith("…"), len(long))
    check("a fenced block is not the preview: the first line after it is",
          rl("```\ncode here\n```\nAfter the code") == "After the code", rl("```\ncode here\n```\nAfter"))
    check("a link reads as its words, a table row as its cells",
          rl("See [the PR](https://x/y) now") == "See the PR now" and rl("| a | b |\n|---|---|") == "a · b")
    check("nothing to read is empty, not an error",
          rl(None) == "" and rl("") == "" and rl("  \n\n") == "" and rl(42) == "")
    check("the schema declares it, unknown when absent", "last_reply" in schema.FIELDS
          and schema.FIELDS["last_reply"][0] is None)
    st = tmp_store()
    st.update("D1:1.0", title="t")
    st.add_cost("D1:1.0", 0.10, "sid", reply="**All green.** 7005 passed.\n\nDetails…")
    rec = st.get("D1:1.0")
    check("add_cost keeps it as last_reply", rec.get("last_reply") == "All green. 7005 passed.", rec)
    check("...and still counts the turn as it did", rec.get("turns") == 1 and abs(rec.get("cost") - 0.10) < 1e-9, rec)
    st.add_cost("D1:1.0", 0.20, "sid", reply="\n  \n")
    check("a turn that answered nothing leaves the last one", st.get("D1:1.0").get("last_reply")
          == "All green. 7005 passed.", st.get("D1:1.0"))
    st.add_cost("D1:1.0", 0.30, "sid")
    check("...as does a caller that sends none", st.get("D1:1.0").get("last_reply") == "All green. 7005 passed.")
    st.add_cost("D1:1.0", 0.40, "sid", reply="Second answer")
    check("the next reply replaces it", st.get("D1:1.0").get("last_reply") == "Second answer")
    check("it survives a reload from disk", SessionStore(st._path).get("D1:1.0").get("last_reply") == "Second answer")
    # Both places a turn ends hand the reply over.
    tree = ast.parse((BASE / "bot.py").read_text())
    adds = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            and n.func.attr == "add_cost"]
    check("every add_cost in bot.py passes the turn's reply",
          len(adds) >= 2 and all(any(k.arg == "reply" and ("result.text" in ast.unparse(k.value)
                                                          or ast.unparse(k.value) == "None if quiet else shown")
                                     for k in n.keywords) for n in adds), [ast.unparse(n) for n in adds])
    src = (BASE / "bot.py").read_text()
    # A sweep's reply is shown without its FEEDBACK suggestion lines
    # (tests/test_feedback.py); anything else is the reply as it came.
    check("...but a quiet check-in, which posts nothing, is no reply: the list keeps the last one",
          "reply=None if quiet else shown" in src
          and "else result.text)" in src[src.index("shown = (feedback.split_suggestions"):][:300]
          and 'quiet = task.get("source") == "defer" and result.text.strip() == defer.QUIET' in src)


def test_sessions_payload_has_the_row_fields():
    import inspect
    sys.argv = ["x"]
    import visualizer as V
    print("\nthe sessions list sends the stored reply line and the next check-in, read from no transcript")
    tmp = Path(tempfile.mkdtemp())
    now = time.time()
    (tmp / "sessions.json").write_text(json.dumps({
        "D1:1.0": {"session_id": "sa", "title": "A", "updated": now, "last_reply": "Shipped it."},
        "D1:2.0": {"session_id": "sb", "title": "B", "updated": now - 60, "summary": "old summary"},
        "D1:3.0": {"session_id": "sc", "title": "C", "updated": now - 120}}))
    (tmp / "tasks.json").write_text(json.dumps({
        "tsk_w1": {"id": "tsk_w1", "source": "defer", "thread": "D1:2.0", "state": "blocked",
                   "retry_at": now + 3600, "goal": "check the build"},
        "tsk_w2": {"id": "tsk_w2", "source": "defer", "thread": "D1:2.0", "state": "blocked",
                   "retry_at": now + 600, "goal": "check sooner"},
        "tsk_w3": {"id": "tsk_w3", "source": "defer", "thread": "D1:3.0", "state": "done",
                   "retry_at": now - 600, "goal": "done already"},
        "tsk_x": {"id": "tsk_x", "source": "ui", "thread": "D1:1.0", "state": "blocked",
                  "retry_at": now + 60, "goal": "not a wake-up"}}))
    saved = (V.SESSIONS_FILE, V.TASKS_FILE, V.PROJECTS_DIR, V.bot_call, V.find_transcript)
    reads = []
    try:
        V.SESSIONS_FILE, V.TASKS_FILE, V.PROJECTS_DIR = tmp / "sessions.json", tmp / "tasks.json", tmp / "none"
        V._wakes.update(sig=None, goals={}, due={})
        V._seen.clear()
        V.bot_call = lambda path, payload, timeout=1.0: {}
        real = saved[4]
        V.find_transcript = lambda sid: (reads.append(sid), real(sid))[1]
        rows = {r["key"]: r for r in V.load_sessions()["sessions"]}
        check("a stored reply line is sent as last_reply", rows["D1:1.0"]["last_reply"] == "Shipped it.", rows["D1:1.0"])
        check("none stored is empty (the page falls back), the summary still sent",
              rows["D1:2.0"]["last_reply"] == "" and rows["D1:2.0"]["summary"] == "old summary")
        check("the soonest waiting wake-up is the thread's check-in",
              abs((rows["D1:2.0"]["check_in"] or 0) - (now + 600)) < 1e-6, rows["D1:2.0"]["check_in"])
        check("a fired one, or a task that is not a wake-up, is no check-in",
              rows["D1:3.0"]["check_in"] is None and rows["D1:1.0"]["check_in"] is None,
              (rows["D1:3.0"]["check_in"], rows["D1:1.0"]["check_in"]))
        check("wake_goals still reads the same cache", "check the build" in V.wake_goals("D1:2.0")
              and V.wake_goals("D1:1.0") == frozenset())
        # The preview is the record's: one transcript lookup per row is the
        # unread count's and has_transcript's, as before -- none added for it.
        before = len(reads)
        V.load_sessions()
        per_poll = len(reads) - before
        src = inspect.getsource(V.load_sessions)
        check("last_reply comes from the record, never a transcript",
              '"last_reply": entry.get("last_reply") or ""' in src, src[:200])
        check("...so a poll looks up transcripts as it did before: per row, the unread count's and has_transcript's",
              per_poll == 2 * 3, per_poll)
    finally:
        V.SESSIONS_FILE, V.TASKS_FILE, V.PROJECTS_DIR, V.bot_call, V.find_transcript = saved
        V._wakes.update(sig=None, goals={}, due={})
        V._seen.clear()


# --- the page: rows, the filter chips, the Tasks sheet --------------------------

ROWS_DRIVE = r"""
const sess = (key, extra) => Object.assign({key, title: "T " + key, kind: "thread", project: "", summary: "",
  last_reply: "", session_id: "s" + key, turns: 3, cost: 1.5, updated: Date.now() / 1000 - 3 * 3600,
  files: 0, events: [], running: false, resume_cmd: "", slack_link: "", hidden: false, unread: 0}, extra || {});
const flushAsync = async () => { for (let i = 0; i < 8; i++) await new Promise(r => setImmediate(r)); };
(async () => {
  const out = {};
  // The row renderer.
  out.reply = M.cardHtml(sess("D1:1.0", {last_reply: "Shipped <it>.", summary: "The user runs…",
                                         project: "mondays", unread: 2}));
  out.summaryOnly = M.cardHtml(sess("D1:2.0", {summary: "An older thread's summary"}));
  out.neither = M.cardHtml(sess("D1:3.0"));
  out.untitled = M.cardHtml(sess("D1:4.0", {title: ""}));
  out.running = M.cardHtml(sess("D1:5.0", {turn: {age_s: 39 * 60}}));
  out.checkin = M.cardHtml(sess("D1:6.0", {check_in: Date.now() / 1000 + 3600}));
  out.term = M.cardHtml(sess("D1:7.0", {checked_out: true, terminal_live: true}));
  out.taskRun = M.cardHtml(sess("D1:8.0", {kind: "task"}));
  out.fresh = M.cardHtml(sess("D1:9.0", {updated: Date.now() / 1000 - 5}));
  out.old = M.cardHtml(sess("D1:a.0", {updated: Date.now() / 1000 - 2 * 86400}));
  M.setOperator("D1:op");
  out.pinned = M.cardHtml(sess("D1:op", {title: "Operator", last_reply: "Ran the sweep."}));
  M.setOperator("");
  // The list draws them, keyed, and a row opens its thread.
  answer = (url, b) => url.startsWith("/api/sessions")
    ? {bot_online: true, sessions: [sess("A", {last_reply: "one", unread: 1}), sess("B", {last_reply: "two"}),
                                    sess("R", {kind: "task", last_reply: "run"})], slack: {}}
    : BASE(url, b);
  PHONE = false;                                // a laptop: Conversations too
  await M.loadList(); await flushAsync();
  out.kindLaptop = M.kind();
  out.listed = [...M.cards.keys()].filter(k => M.cards.get(k).parentNode);
  out.clsA = M.cards.get("A").className;
  out.bar = byId("kindfilter").innerHTML;
  // More: the rest of the filters; a choice there still works.
  M.setKind("task"); await flushAsync();
  out.barTask = byId("kindfilter").innerHTML;
  out.listedTask = [...M.cards.keys()].filter(k => M.cards.get(k).parentNode && M.cards.get(k).innerHTML.length);
  M.setKind("all"); await flushAsync();
  out.barAll = byId("kindfilter").innerHTML;
  M.setKind("thread"); await flushAsync();
  // More: a choice in it closes it before its action redraws the line;
  // open, it stays open across a redraw; a tap elsewhere closes it.
  M.setMore(true); await M.loadList(); await flushAsync();
  out.moreKept = /<details class="kmore" open/.test(byId("kindfilter").innerHTML);
  out.choicesClose = (byId("kindfilter").innerHTML.match(/onclick="(?!kmoreOpen=false;)/g) || []).length;
  fire("click", {target: byId("list")});
  out.closedByTapElsewhere = !M.moreOpen();
  // jumpTo finds a row by its key (the row carries no thread key text).
  const opened = [];
  M.cards.get("B").click = () => opened.push("B");
  M.jumpTo("B");
  out.jumped = opened;
  // The Tasks sheet: project chips with counts, the select gone.
  M.setProjects([{slug: "cadence", title: "cadence", needs: 2, open: 5},
                 {slug: "mondays", title: "mondays", needs: 0, open: 3},
                 {slug: "silkworm", title: "silkworm", needs: 1, open: 1}]);
  M.renderTaskChips();
  out.chips = byId("tprojchips").innerHTML;
  M.setTaskView("all"); await flushAsync();
  out.chipsAll = byId("tprojchips").innerHTML;
  const asked = calls.length;
  M.setTaskProject("mondays"); await flushAsync();
  out.picked = byId("tproj").value;
  out.chipsPicked = byId("tprojchips").innerHTML;
  out.askedFor = calls.slice(asked).filter(c => c.body && c.body.action === "list").map(c => c.body.project);
  M.setTaskView("attention"); await flushAsync();
  out.chipsPickedNeed = byId("tprojchips").innerHTML;
  M.setTaskProject(""); await flushAsync();
  out.cleared = byId("tproj").value;
  process.stdout.write(JSON.stringify(out));
})().catch(e => { console.error(e && e.stack || e); process.exit(1); });
"""


def test_thread_rows_and_task_chips_render():
    import re
    sys.argv = ["x"]
    import visualizer as V
    print("\nthe thread list as one-line rows, its chips, and the Tasks sheet's project chips")
    page = V.PAGE
    css = re.search(r"<style>(.*?)</style>", page, re.S).group(1)
    js = re.search(r"<script>(.*?)</script>", page, re.S).group(1)
    sheet = page[page.index('<div id="taskmodal"'):page.index('<div id="boardmodal"')]
    check("the Tasks sheet has no project <select>, chips instead",
          '<select id="tproj"' not in page and 'id="tprojchips"' in sheet and '<input type="hidden" id="tproj"' in sheet)
    check("the list comes before the footer: spend, nightly review, + New project, unregistered repos",
          sheet.index('id="tlist"') < sheet.index('class="tfoot"') < sheet.index('id="spend"')
          < sheet.index('id="nightly"') < sheet.index("newProjectForm()") < sheet.index('id="unregistered"'))
    check("the unmerged and holding strips sit right above the list",
          sheet.index('id="tprojchips"') < sheet.index('id="unmerged"') < sheet.index('id="holding"')
          < sheet.index('id="tlist"'))
    check("the explanatory paragraph is gone", "Work Silkworm is managing" not in page)
    check("the unmerged strip is one sideways line",
          re.search(r"#taskmodal #unmerged, #taskmodal #holding \{ flex-wrap: nowrap; overflow-x: auto;", css) is not None)
    check("a laptop's docked list still hides the footer and the strips",
          "body.tsplit #taskmodal .box > :is(.hint, .tfoot, #unmerged, #holding) { display: none; }" in css)
    check("rows have no raw thread key, summary block or turns/cost/model line",
          'class="subkey"' not in js and '<div class="summary">' not in js and "</b> turns" not in js)
    node = shutil.which("node")
    if not node:
        print("  … node not installed — the row renderer checked by text only")
        return
    dom = MOTION_HARNESS[:MOTION_HARNESS.index("(0, eval)(SRC")]
    expose = """
;globalThis.__m = {cardHtml, loadList, cards: cardEls, setKind, kind: () => threadKind, jumpTo,
  setOperator(k) { operatorHome = k; }, setMore(v) { kmoreOpen = v; }, moreOpen: () => kmoreOpen, renderTaskChips, setTaskProject, setTaskView,
  setProjects(rows) { projectRows = rows; }};"""
    d = Path(tempfile.mkdtemp())
    (d / "dash.js").write_text(js)
    (d / "drive.js").write_text(dom + "(0, eval)(SRC + " + json.dumps(expose) + ");\nconst M = globalThis.__m;\n"
                                + ROWS_DRIVE)
    p = subprocess.run([node, str(d / "drive.js"), str(d / "dash.js")], capture_output=True, text=True, timeout=90)
    if p.returncode != 0:
        check("the rows harness runs the page's script", False, p.stderr.strip()[-900:])
        return
    o = json.loads(p.stdout)
    r = o["reply"]
    check("a row: the dot, the title, its time, the last reply, then the project and how many new",
          r.startswith('<span class="u" aria-label="2 unread"></span><span class="ti">T D1:1.0</span>'
                       '<span class="tm"') and ">3h</span>" in r
          and '<span class="pv">Shipped &lt;it&gt;.</span>' in r
          and r.index('class="pv"') < r.index('class="mt"') < r.index("mondays") < r.index("2 new"), r)
    check("the last reply wins over the summary (the summary is the thread page's)",
          "The user runs" not in r, r)
    check("the project opens its page without opening the thread",
          "event.stopPropagation();openProjectPage('mondays')" in r, r)
    check("a row never shows the raw thread key", "D1:1.0</span>" not in r.replace("T D1:1.0</span>", ""), r)
    check("no reply stored yet: the summary is the fallback",
          '<span class="pv">An older thread&#39;s summary</span>' in o["summaryOnly"]
          or '<span class="pv">An older thread\'s summary</span>' in o["summaryOnly"], o["summaryOnly"])
    check("a row with nothing to mark is two lines: the × ends the preview's line, no third line",
          'class="mt"' not in o["summaryOnly"]
          and re.search(r'<span class="pv">[^<]*</span><button class="hidebtn"', o["summaryOnly"]) is not None,
          o["summaryOnly"])
    check("neither: it says so, quietly", '<span class="pv none">no reply yet</span>' in o["neither"], o["neither"])
    check("an unread-less row has an empty dot cell and no count",
          o["neither"].startswith('<span class="u"></span>') and " new<" not in o["neither"], o["neither"])
    check("untitled says so", '<span class="ti untitled">untitled</span>' in o["untitled"])
    check("running says for how long", '<span class="run">● running 39m</span>' in o["running"], o["running"])
    check("a waiting check-in is marked", "⏱ check-in " in o["checkin"], o["checkin"])
    check("a checked-out thread says where", "in terminal" in o["term"])
    check("a task run is marked as one", "task run" in o["taskRun"])
    check("times are short: now, 3h, 2d", ">now</span>" in o["fresh"] and ">2d</span>" in o["old"], (o["fresh"], o["old"]))
    check("the pinned row is marked pinned and has no ×",
          "📌 pinned" in o["pinned"] and "hidebtn" not in o["pinned"] and "Ran the sweep." in o["pinned"], o["pinned"])
    check("any other row has its ×", "hidebtn" in o["neither"] and "hideThread('D1:3.0', true, event)" in o["neither"])
    check("a laptop opens on Conversations, as the phone does", o["kindLaptop"] == "thread", o["kindLaptop"])
    check("so its list is the conversations, not the task runs",
          sorted(o["listed"]) == ["A", "B"], o["listed"])
    check("an unread row reads as unread", "isunread" in o["clsA"], o["clsA"])
    bar = o["bar"]
    front = bar.split('<details class="kmore"')[0]
    check("one line: Conversations and Unread, then More",
          "Conversations <b>2</b>" in front and "Unread <b>1</b>" in front and "Task runs" not in front
          and "All <b>" not in front and "More ▾" in bar, bar)
    menu = bar.split('<details class="kmore"')[1]
    check("All, Task runs, unread first and Mark all read are under More",
          "setKind('all')" in menu and "setKind('task')" in menu and "setUnreadFirst" in menu
          and "markAllRead()" in menu, menu)
    check("picking Task runs from More puts it in the line, on, and lists the runs",
          'class="on" onclick="kmoreOpen=false;setKind(\'task\')"' in o["barTask"].split('<details')[0]
          and o["listedTask"] == ["R"], (o["barTask"][:300], o["listedTask"]))
    allfront = o["barAll"].split('<details')[0]
    check("All picked: it leads in Conversations' place, so the line stays three chips",
          "All <b>3</b>" in allfront and "Conversations" not in allfront
          and allfront.count("<button") == 2, allfront)
    check("an open More stays open across a poll's redraw", o["moreKept"])
    check("every choice on the line and in More closes More first", o["choicesClose"] == 0, o["choicesClose"])
    check("a tap elsewhere closes it", o["closedByTapElsewhere"])
    check("jumpTo finds the row by its key", o["jumped"] == ["B"], o["jumped"])
    ch = o["chips"]
    check("project chips: All projects first, then those with something needing you, most first, with counts",
          ch.index("All projects") < ch.index("cadence <b>2</b>") < ch.index("silkworm <b>1</b>")
          and "mondays" not in ch and 'class="on" data-slug=""' in ch, ch)
    check("on All, the counts are what is open (mondays now shows)",
          "cadence <b>5</b>" in o["chipsAll"] and "mondays <b>3</b>" in o["chipsAll"], o["chipsAll"])
    check("a chip filters the list by its project", o["picked"] == "mondays" and o["askedFor"][-1:] == ["mondays"],
          (o["picked"], o["askedFor"]))
    check("...and is drawn on", 'class="on" data-slug="mondays"' in o["chipsPicked"], o["chipsPicked"])
    check("the project picked stays a chip even with nothing needing you",
          'class="on" data-slug="mondays"' in o["chipsPickedNeed"], o["chipsPickedNeed"])
    check("All projects clears it", o["cleared"] == "", o["cleared"])
