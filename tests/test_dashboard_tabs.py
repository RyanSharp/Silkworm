"""The phone's tab bar, the alert line and its actions, and !deploy.

Run by tests/run.py with every other tests/test_*.py; see tests/harness.py.

On a phone the sections used to be a row of unlabelled emoji in the header
(⚠ 📋 🗂 ✏️ 🔍 ⋯) with three counts that disagreed, plus a Needs you / Threads /
Playground segment over the list. Now they are one tab bar at the bottom, and
the alerts are one line (on every width) that opens into a row each with the
thing to do next. These drive the page's own script, in the shared DOM
harness, through the very handlers a tap runs."""

import re
import threading

from harness import *  # noqa: F401,F403


TABS_DRIVER = r"""
let CONFIRM = true;
const asked = [];
globalThis.confirm = m => { asked.push(m); return CONFIRM; };
// The spend page's read is refused (its own tests draw it): only where it opens matters here.
answer = (url, b) => url === "/api/send"
  ? {ok: true, ref: "r1", replies: [":hourglass_flowing_sand: Deploying main after this turn"]}
  : b && b.action === "spend" ? {ok: false, error: "not in this harness"}
  : url.startsWith("/api/session?") ? {messages: [], cursor: 1, live: null}
  : url.startsWith("/api/artifacts") ? []
  : BASE(url);
(0, eval)(SRC + `
;globalThis.__t = {phoneTab, tabNow, tabSync, moreSheetOpen, moreGo, openLink, setHome, renderAlerts,
  toggleAlerts, alertAct, deployAsk, alertParts, homeTab: () => homeTab, showUnreadTotal,
  setOpHome: k => { operatorHome = k; }, setNeed: n => { needServer = n; needServerAt = Date.now() + 1; },   // the bot's, newer than the inbox's
  setLast: s => { lastSessions = s; }, getActive: () => active, spend: () => spendOpen,
  setDeskNav: f => { deskNav = f; }, setTaskPage: id => { taskPageId = id; }, setJump: f => { jumpTo = f; }};`);
const T = globalThis.__t, out = {};
const flushAsync = async () => { for (let i = 0; i < 8; i++) await new Promise(r => setImmediate(r)); };
// Every tab's element, as the markup has them (byId makes them on demand).
for (const k of ["inbox", "threads", "projects", "tasks", "more"]) byId("tb-" + k).className = "tab";
const state = () => ({tab: T.tabNow(), title: byId("tabtitle").textContent,
  on: ["inbox", "threads", "projects", "tasks", "more"].filter(k => byId("tb-" + k).classList.contains("on")),
  selected: byId("tb-" + T.tabNow()).getAttribute("aria-selected"),
  panels: ["taskmodal", "boardmodal", "tradermodal", "learnmodal"].filter(id => byId(id).style.display === "flex"),
  threads: body.classList.contains("home-threads"), more: T.moreSheetOpen()});
(async () => {
  T.tabSync();
  out.start = state();
  T.phoneTab("threads"); await flushAsync(); out.threads = state();
  T.phoneTab("tasks"); await flushAsync(); out.tasks = state();
  T.phoneTab("projects"); await flushAsync(); out.projects = state();
  T.phoneTab("more"); out.moreOpen = state();
  T.phoneTab("more"); out.moreClosedAgain = state();
  T.phoneTab("more"); T.moreGo("trader"); await flushAsync(); out.trader = state();
  out.traderRow = byId("mr-trader").classList.contains("on");
  // A task's own page (on the board, the task panel shut) is Tasks'.
  T.setTaskPage("tsk_x"); byId("boardmodal").style.display = "flex"; T.tabSync(); out.taskPage = state();
  T.setTaskPage(null);
  T.phoneTab("inbox"); await flushAsync(); out.inbox = state();
  // The Needs-you tab's count is the badge's own.
  T.setNeed(8); T.showUnreadTotal([]);
  out.count = {tab: byId("tbc-inbox").textContent, title: document.title};
  T.setNeed(0); T.showUnreadTotal([]); out.countNone = byId("tbc-inbox").textContent;
  // Deep links land on their tab.
  const link = async s => { await T.openLink(new URLSearchParams(s)); await flushAsync(); return state(); };
  out.links = {};
  for (const s of ["view=tasks", "view=threads", "view=projects", "view=inbox", "view=trader", "view=learnings",
                   "view=spend", "view=board&slug=all"]) {
    T.phoneTab("inbox"); await flushAsync();
    out.links[s] = await link(s);
  }
  T.phoneTab("tasks"); await flushAsync();
  out.links["modal=alerts"] = await link("modal=alerts");
  out.links["modal=more"] = await link("modal=more");
  T.phoneTab("more");
  // A thread from a link: read in place of the bar (the CSS hides the bar).
  T.setLast([{key: "C1:1.0", title: "One", kind: "thread", project: "", summary: "", events: [], turns: 0,
             cost: 0, updated: 1, files: 0, resume_cmd: "claude --resume x", slack_link: "https://x", running: false}]);
  await T.openLink(new URLSearchParams("thread=C1:1.0")); await flushAsync();
  out.threadLink = {reading: body.classList.contains("reading"), active: (T.getActive() || {}).key || null};

  // --- the alert line ---
  const sess = [{key: "C1:2.0", title: "Stuck one", kind: "task", turn: {stalled: true, age_s: 900, silent_s: 900}},
                {key: "C1:3.0", title: "Pricey", cost_flag: {ratio: 6, last: 1, median: 0.1}}];
  const rev = {state: "stale", behind: 2, started: "0ea27a9c11", head: "50c90d80aa", message: "running 0ea27a9c — 2 commits behind the checkout's 50c90d80"};
  T.renderAlerts(sess, {ready: true, connected: true}, rev);
  out.closed = byId("alertbar").innerHTML;
  out.inboxRows = byId("inboxalerts").innerHTML;
  // A phone's capped rows: faded at the bottom while more are below, not at the end or when all fit.
  const ia = byId("inboxalerts"), fade = (sh, st, ch) => {
    ia.scrollHeight = sh; ia.scrollTop = st; ia.clientHeight = ch;
    T.renderAlerts(sess, {ready: true, connected: true}, rev);
    const before = ia.classList.contains("more");
    (ia.listeners.scroll || []).forEach(f => f());
    return before;
  };
  out.fade = {below: fade(320, 0, 190), atEnd: fade(320, 130, 190), fits: fade(190, 0, 190),
              scrolled: (ia.scrollTop = 0, ia.scrollHeight = 320, (ia.listeners.scroll || []).forEach(f => f()),
                         ia.classList.contains("more")),
              oneListener: (ia.listeners.scroll || []).length};
  T.toggleAlerts();
  out.opened = byId("alertbar").innerHTML;
  T.renderAlerts(sess, {ready: true, connected: true}, rev);           // a poll redraws it: still open
  out.stillOpen = byId("alertbar").innerHTML.includes('aria-expanded="true"');
  T.toggleAlerts();
  out.closedAgain = byId("alertbar").innerHTML.includes('aria-expanded="false"');
  // Open: the thread; Spend: the spend page -- through the handlers a tap runs.
  const nav = [], jumps = [];
  T.setDeskNav(k => nav.push(k)); T.setJump(k => jumps.push(k));
  T.toggleAlerts(true);
  T.alertAct("open", "C1:2.0");
  T.alertAct("spend", "C1:3.0");
  out.acts = {nav, jumps, closed: byId("alertbar").innerHTML.includes('aria-expanded="false"')};
  // Deploy…: asks first; no operator thread, nothing sent.
  const sends = () => calls.filter(c => c.url === "/api/send").map(c => c.body);
  T.setOpHome("");
  out.noHome = {ok: await T.deployAsk(), sent: sends().length, toast: toastEl.text};
  T.setOpHome("C9:9.9");
  CONFIRM = false;
  out.declined = {ok: await T.alertAct("deploy", ""), sent: sends().length, asked: asked.slice(-1)[0] || ""};
  CONFIRM = true;
  out.deployed = {ok: await T.alertAct("deploy", ""), sent: sends(), toast: toastEl.text};
  // Every width: the same line; no alerts, nothing at all.
  T.renderAlerts([], {}, {state: "current"});
  out.none = byId("alertbar").innerHTML + byId("inboxalerts").innerHTML;
  T.toggleAlerts(true);
  out.noneOpen = byId("alertbar").innerHTML;
  process.stdout.write(JSON.stringify(out));
})().catch(e => { console.error(e && e.stack || e); process.exit(1); });
"""


def _run_tabs():
    import re
    import visualizer as V
    js = re.search(r"<script>(.*?)</script>", V.PAGE, re.S).group(1)
    node = shutil.which("node")
    if not node:
        return None, "node not installed"
    head = MOTION_HARNESS[:MOTION_HARNESS.index("(0, eval)(SRC")]
    d = Path(tempfile.mkdtemp())
    (d / "dash.js").write_text(js)
    (d / "drive.js").write_text(head + TABS_DRIVER)
    p = subprocess.run([node, str(d / "drive.js"), str(d / "dash.js"), ""],
                       capture_output=True, text=True, timeout=90)
    if p.returncode != 0:
        return None, p.stderr.strip()[-900:]
    return json.loads(p.stdout), ""


def test_phone_tab_bar_switches_sections():
    print("\na phone's sections are one tab bar: each tab opens its section, the lit tab follows what is open")
    o, err = _run_tabs()
    check("the tab harness runs the page's script", o is not None, err)
    if o is None:
        return
    check("it opens on Needs you, the header naming it",
          o["start"]["tab"] == "inbox" and o["start"]["title"] == "Needs you" and o["start"]["on"] == ["inbox"]
          and o["start"]["selected"] == "true", str(o["start"]))
    check("Threads: the list, its tab lit and named",
          o["threads"]["threads"] and o["threads"]["on"] == ["threads"] and o["threads"]["title"] == "Threads",
          str(o["threads"]))
    check("Tasks: the task panel, only its tab lit",
          o["tasks"]["panels"] == ["taskmodal"] and o["tasks"]["on"] == ["tasks"] and o["tasks"]["title"] == "Tasks",
          str(o["tasks"]))
    check("Projects: the board's overview, the task panel shut",
          o["projects"]["panels"] == ["boardmodal"] and o["projects"]["on"] == ["projects"], str(o["projects"]))
    check("More opens its sheet over what is open, and a second tap shuts it",
          o["moreOpen"]["more"] and o["moreOpen"]["on"] == ["more"]
          and not o["moreClosedAgain"]["more"] and o["moreClosedAgain"]["on"] == ["projects"],
          f'{o["moreOpen"]} {o["moreClosedAgain"]}')
    check("a row of More (Trader) opens it, More stays lit and the header names it",
          o["trader"]["panels"] == ["tradermodal"] and o["trader"]["on"] == ["more"]
          and o["trader"]["title"] == "Trader" and not o["trader"]["more"] and o["traderRow"], str(o["trader"]))
    check("a task's own page lights Tasks, not Projects", o["taskPage"]["on"] == ["tasks"]
          and o["taskPage"]["title"] == "Tasks", str(o["taskPage"]))
    check("Needs you from anywhere: every panel shut, the inbox shown",
          o["inbox"]["panels"] == [] and o["inbox"]["on"] == ["inbox"] and not o["inbox"]["threads"], str(o["inbox"]))
    check("the Needs-you tab shows the badge's own count, and none at zero",
          o["count"]["tab"] == "8" and o["count"]["title"].startswith("(8)") and o["countNone"] == "",
          str(o["count"]))


def test_phone_deep_links_open_their_tab():
    print("\na deep link lands on its tab: ?view=, ?modal=alerts, and ?thread= reads in place of the bar")
    o, err = _run_tabs()
    if o is None:
        check("the tab harness runs the page's script", False, err)
        return
    want = {"view=tasks": ("tasks", ["taskmodal"]), "view=threads": ("threads", []),
            "view=projects": ("projects", ["boardmodal"]), "view=inbox": ("inbox", []),
            "view=trader": ("more", ["tradermodal"]), "view=learnings": ("more", ["learnmodal"]),
            "view=spend": ("more", ["boardmodal"]), "view=board&slug=all": ("projects", ["boardmodal"]),
            "modal=alerts": ("inbox", []), "modal=more": ("more", [])}
    for link, (tab, panels) in want.items():
        got = o["links"][link]
        check(f"?{link} opens the {tab} tab", got["tab"] == tab and got["on"] == [tab] and got["panels"] == panels,
              str(got))
    check("?view=trader and ?view=spend name their section in the header",
          o["links"]["view=trader"]["title"] == "Trader" and o["links"]["view=spend"]["title"] == "Spend",
          f'{o["links"]["view=trader"]["title"]} {o["links"]["view=spend"]["title"]}')
    check("?thread= opens the thread itself (the bar is hidden while reading)",
          o["threadLink"] == {"reading": True, "active": "C1:1.0"}, str(o["threadLink"]))


def test_alert_line_expands_into_rows_with_actions():
    print("\nthe alerts are one line with their count, opened into a row each with what to do next")
    o, err = _run_tabs()
    if o is None:
        check("the tab harness runs the page's script", False, err)
        return
    closed = o["closed"]
    check("closed: one line -- the count, the first alert's words, the rest counted",
          '<span class="an">3</span>' in closed and 'aria-expanded="false"' in closed
          and "<b>Running code is 2 commits behind main</b> · 1 thread stalled · 1 cost spike" in closed
          and re.search(r'class="alist" id="alist" hidden', closed) is not None, closed[:400])
    opened = o["opened"]
    check("opened: a row each, with its action",
          'aria-expanded="true"' in opened and opened.count('class="arow ') == 3
          and "alertAct('deploy', '')\">Deploy…<" in opened
          and "alertAct('open', 'C1:2.0')\">Open<" in opened
          and "alertAct('spend', 'C1:3.0')\">Spend<" in opened, opened)
    check("the deploy row says what runs, what main is, and what deploying means here",
          "running 0ea27a9c · main is 50c90d80 · deploys once nothing is running" in opened, opened)
    check("a stalled task run says it is one, and how long it has been silent",
          "task run · stalled · silent 15m" in opened, opened)
    check("a poll's redraw keeps it open; the line shuts it again", o["stillOpen"] and o["closedAgain"])
    check("on a phone the same rows sit at the top of Needs you",
          o["inboxRows"].count('class="arow ') == 3 and "Deploy…" in o["inboxRows"])
    check("Open opens the thread, Spend the spend page, and the line shuts",
          o["acts"]["jumps"] == ["C1:2.0"] and o["acts"]["nav"] == ["spend"] and o["acts"]["closed"], str(o["acts"]))
    check("Deploy… with no operator thread sends nothing and says where it would report",
          o["noHome"]["ok"] is False and o["noHome"]["sent"] == 0 and "operator" in o["noHome"]["toast"],
          str(o["noHome"]))
    check("Deploy… asks first; declined, nothing is sent",
          o["declined"]["ok"] is False and o["declined"]["sent"] == 0
          and "silkworm deploy --after-turn" in o["declined"]["asked"], str(o["declined"]))
    sent = o["deployed"]["sent"]
    check("confirmed, it sends !deploy to the operator's thread through /api/send, once",
          o["deployed"]["ok"] is True and len(sent) == 1 and sent[0]["key"] == "C9:9.9"
          and sent[0]["text"] == "!deploy" and sent[0]["client_id"], str(sent))
    check("...and shows what the bot answered, without Slack's emoji codes",
          "Deploying main after this turn" in o["deployed"]["toast"] and ":hourglass" not in o["deployed"]["toast"],
          o["deployed"]["toast"])
    check("a phone's capped alert rows fade at the bottom only while more are scrolled below (and one scroll listener)",
          o["fade"] == {"below": True, "atEnd": False, "fits": False, "scrolled": True, "oneListener": 1}, str(o["fade"]))
    check("no alerts: no line, no rows, and nothing to open", o["none"] == "" and o["noneOpen"] == "",
          o["none"] + o["noneOpen"])


def test_phone_tab_bar_markup_and_css():
    import visualizer as V
    print("\nthe tab bar's markup and rules: five labelled line-icon tabs, safe-area padding, phone only")
    page = V.PAGE
    css = re.search(r"<style>(.*?)</style>", page, re.S).group(1)
    at = css.index("@media (max-width: 1023px)")
    desktop, phone = css[:at], css[at:]
    bar = page[page.index('<div id="tabbar"'):page.index('<div id="tip">')]
    labels = re.findall(r'<span class="tbl">([^<]+)</span>', bar)
    check("five tabs, labelled: Needs you, Threads, Projects, Tasks, More",
          labels == ["Needs you", "Threads", "Projects", "Tasks", "More"], str(labels))
    check("each a line icon drawn in currentColor (the tokens' colours), no emoji",
          bar.count('<svg class="ico"') == 5 and not re.search(r"[\U0001F300-\U0001FAFF]", bar)
          and ".ico { fill: none; stroke: currentColor;" in phone)
    check("the Needs-you tab carries the one count", bar.count('id="tbc-inbox"') == 1)
    check("the bar clears the home indicator and the sides",
          re.search(r"#tabbar \{[^}]*padding: [^;]*var\(--safe-b\)", phone) is not None
          and "env(safe-area-inset-left)" in phone)
    check("panels stop above it, so it can switch away from them -- not while reading or typing, when it is gone",
          "body:not(.reading):not(.kb) :is(#taskmodal, #boardmodal, #learnmodal, #tradermodal, #playmodal, #calmodal, #convmodal, #docmodal) "
          "{ bottom: var(--tabbar-h); }" in phone
          and "body.reading #tabbar, body.kb #tabbar { display: none; }" in phone)
    check("a laptop never sees it (its sidebar is untouched)",
          "#tabbar, #moresheet, #inboxalerts, #chathead, #tabtitle { display: none; }" in desktop
          and 'id="sidenav"' in page and "#tabbar" not in css[css.index("/* --- desktop (min-width: 1024px)"):at])
    more = page[page.index('<div id="moresheet"'):]
    more = more[:more.index("</div>\n</div>")]
    check("More holds Trader, Conversations, Playground, Calendar, Docs, Spend, Learnings and Settings",
          re.findall(r"moreGo\('(\w+)'\)", more) == ["trader", "conversations", "playground", "calendar", "docs", "spend", "learnings", "settings"])
    check("the header's emoji row and the list's segment are gone",
          'id="hometabs"' not in page and 'id="alertslot"' not in page and 'id="menubtn"' not in page
          and 'id="alertsheet"' not in page)
    check("Search and New thread are the header's two icon buttons on a phone",
          re.search(r'phoneonly hsearch" onclick="toggleSearch\(\)"[^>]*><svg class="ico"', page) is not None
          and re.search(r'phoneonly" onclick="newThreadForm\(\)"[^>]*><svg class="ico"', page) is not None)
    check("the logo's size and backdrop are the logo's only, not the icon buttons' (light mode drew them as squares)",
          "header > svg { width: 40px; height: 26px; flex: none; background: var(--logo-bg);" in css
          and not re.search(r"(?<![>] )header svg \{", css))
    check("the thread's title gets two lines on a phone",
          re.search(r"#chathead \.ctitle b \{[^}]*-webkit-line-clamp: 2;", phone) is not None)


def test_deploy_command_runs_deploy_after_turn():
    import types
    print("\n!deploy runs `silkworm deploy --after-turn` for the thread, off the handler, and reports")
    ran, posted = [], []

    def runner(argv, env):
        ran.append((argv, env))
        return types.SimpleNamespace(returncode=0, stdout="\x1b[33m🪱 silkworm:\x1b[0m deploy /x (after this turn)\n"
                                     "  ✔ handed off to pid 42, detached\n", stderr="")
    env = {"SLACK_BOT_TOKEN": "xoxb-1", "SLACK_APP_TOKEN": "xapp-1", "CLAUDE_CODE_OAUTH_TOKEN": "t",
           "ANTHROPIC_API_KEY": "k", "PATH": "/bin", "SILKWORM_THREAD": "C1:1.0"}
    asked = []
    ns = lift({"deploy_command", "deploy_noop_refusal", "deploy_env", "_deploy_asking", "DEPLOY_CHECK_S",
               "_DEPLOY_SECRET", "_ANSI"},
              absent=("_deploy_run",),
              claude_env=lambda key: dict(env, SILKWORM_THREAD=key), SILKWORM_BIN="/x/bin/silkworm",
              BASE_DIR=Path("/x"), REVISION={"sha": "a" * 40},
              revision=types.SimpleNamespace(state=lambda path, started, ttl=30: (
                  asked.append(ttl), {"state": "stale", "behind": 2, "head": "b" * 40})[1]),
              log=types.SimpleNamespace(exception=lambda *a, **k: None))
    done = threading.Event()
    reply = ns["deploy_command"]("C9:9.9", lambda t: (posted.append(t), done.set()), runner=runner)
    done.wait(10)
    check("it says at once what will happen, and where", "Deploying main after this turn" in reply
          and "posted here" in reply, reply)
    check("it asks for the revision fresh, not the dashboard's 30s memo", asked == [0], str(asked))
    check("it runs exactly `silkworm deploy --after-turn`",
          [r[0] for r in ran] == [["/x/bin/silkworm", "deploy", "--after-turn"]], str(ran))
    e = ran[0][1] if ran else {}
    check("as a turn in that thread, so the deploy waits for it and posts its outcome there",
          e.get("SILKWORM_THREAD") == "C9:9.9")
    check("never with the bot's credentials", not any(k in e for k in (
        "SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY")) and e.get("PATH"),
          str(sorted(e)))
    check("what the checks came to is posted, without terminal colours",
          len(posted) == 1 and "handed off to pid 42" in posted[0] and "\x1b" not in posted[0]
          and posted[0].startswith(":rocket:"), str(posted))

    # A refusal (a red suite, a dirty checkout) is posted as one.
    posted.clear()
    done.clear()
    ns["deploy_command"]("C9:9.9", lambda t: (posted.append(t), done.set()), runner=lambda a, e: types.SimpleNamespace(
        returncode=1, stdout="  ✘ the test suite fails — run: silkworm test\n", stderr=""))
    done.wait(10)
    check("a refused deploy is posted as not deploying, with why",
          posted and posted[0].startswith(":x: Not deploying") and "test suite fails" in posted[0], str(posted))

    # One at a time while the checks run.
    gate, started = threading.Event(), threading.Event()

    def slow(argv, env):
        started.set()
        gate.wait(10)
        return types.SimpleNamespace(returncode=0, stdout="ok", stderr="")
    done.clear()
    first = ns["deploy_command"]("C9:9.9", lambda t: done.set(), runner=slow)
    started.wait(10)
    second = ns["deploy_command"]("C9:9.9", lambda t: None, runner=runner)
    gate.set()
    done.wait(10)
    check("a second !deploy while the first's checks run starts nothing",
          "Deploying" in first and "still running its checks" in second, second)


def test_deploy_command_refuses_only_when_nothing_to_deploy():
    import types
    print("\n!deploy refuses a no-op (main is what is running) and nothing else")
    ran = []
    ns = lift({"deploy_command", "deploy_noop_refusal", "deploy_env", "_deploy_asking", "DEPLOY_CHECK_S",
               "_DEPLOY_SECRET", "_ANSI"},
              absent=("_deploy_run",),
              claude_env=lambda key: {"SILKWORM_THREAD": key}, SILKWORM_BIN="/x/bin/silkworm",
              BASE_DIR=Path("/x"), REVISION={}, revision=None,
              log=types.SimpleNamespace(exception=lambda *a, **k: None))

    def runner(argv, env):
        ran.append(argv)
        return types.SimpleNamespace(returncode=0, stdout="ok", stderr="")

    def ask(rev):
        done = threading.Event()
        before = len(ran)
        reply = ns["deploy_command"]("C9:9.9", lambda t: done.set(), runner=runner,
                                     revision_now=lambda: rev)
        if "Deploying" in reply:
            done.wait(10)
        return reply, len(ran) > before

    reply, started = ask({"state": "current", "head": "c" * 40})
    check("current: nothing to deploy, no suite, no restart",
          not started and "Nothing to deploy" in reply and "cccccccc" in reply, reply)
    reply, started = ask({"state": "current", "head": "c" * 40})
    check("and the refusal does not hold the one-at-a-time lock", not started and "still running" not in reply,
          reply)
    for rev, what in (({"state": "stale", "behind": 3}, "stale"),
                      ({"state": "stale", "behind": 0}, "stale with no counted gap"),
                      ({"state": "unknown", "why": "dirty-boot"}, "unknown (a dirty boot)"),
                      ({}, "no answer")):
        reply, started = ask(rev)
        check(f"{what}: it goes ahead", started and "Deploying" in reply, reply)

    def broken():
        raise RuntimeError("git gone")
    done = threading.Event()
    reply = ns["deploy_command"]("C9:9.9", lambda t: done.set(), runner=runner, revision_now=broken)
    done.wait(10)
    check("a revision read that fails does not block the deploy", "Deploying" in reply, reply)


def test_deploy_command_is_dispatched():
    print("\n!deploy is handle_command's, so Slack and the dashboard reach it the same way")
    src = (Path(__file__).resolve().parent.parent / "bot.py").read_text()
    body = src[src.index("def handle_command("):]
    body = body[:body.index("\ndef ")]
    check("handle_command routes exactly !deploy to deploy_command",
          'elif lower == "!deploy":' in body and "deploy_command(key," in body)
    check("and !help lists it", "`!deploy`" in src[src.index('HELP = """'):src.index('HELP = """') + 4000])


def test_deploy_timeout_stops_the_whole_check():
    import os
    import time
    print("\n!deploy's checks past their time are stopped whole: bin/silkworm and the suite it started")
    d = Path(tempfile.mkdtemp())
    pidfile = d / "child.pid"
    ns = lift({"_deploy_run"}, BASE_DIR=d, DEPLOY_CHECK_S=1)
    t0 = time.monotonic()
    raised = False
    try:
        # A parent that starts a long child (as bin/silkworm starts tests/run.py) and waits.
        ns["_deploy_run"](["/bin/sh", "-c", f"sleep 60 & echo $! > {pidfile}; wait"], dict(os.environ))
    except subprocess.TimeoutExpired:
        raised = True
    took = time.monotonic() - t0
    check("it times out (and says so), not waits the child out", raised and took < 20, f"{raised} {took:.1f}s")
    pid = int(pidfile.read_text().strip()) if pidfile.exists() else 0
    alive = True
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            alive = False
            break
        time.sleep(0.1)
    check("the child it started is stopped too", pid and not alive, str(pid))


def test_app_shell_never_scrolls():
    import visualizer as V
    print("\nthe app shell is fixed: the page never scrolls or bounces, each scroller stops at its own ends")
    css = re.search(r"<style>(.*?)</style>", V.PAGE, re.S).group(1)
    at = css.index("@media (max-width: 1023px)")
    shell = re.search(r"(?m)^  html, body \{([^}]*)\}", css)
    check("html and body: the screen's height, nothing to scroll, no rubber-band (every width)",
          shell is not None and shell.start() < at
          and all(d in shell.group(1) for d in ("height: 100%;", "overflow: hidden;", "overscroll-behavior: none;")),
          shell.group(0) if shell else "no html, body rule")
    rule = re.search(r"(?m)^  (nav, main,[^{]*)\{ overscroll-behavior: contain; \}", css[:at])
    sel = rule.group(1) if rule else ""
    for want in ("nav", "main", "#bdetail", "#filesheet .fsbox", ".mv-stage", ".mv-side",
                 "#taskmodal", "#boardmodal", "#learnmodal", "#tradermodal", "#playmodal", "#calmodal", "#convmodal", "#docmodal"):
        check(f"{want} keeps its overscroll to itself", want in sel, sel)
    phone = css[at:]
    check("Needs you, the sheets and the attachments drawer contain theirs on a phone",
          re.search(r"#inboxphone \{[^}]*overscroll-behavior: contain;", phone) is not None
          and "-webkit-overflow-scrolling: touch; overscroll-behavior: contain;" in phone
          and re.search(r"#drawerbody \{[^}]*overscroll-behavior: contain;", css) is not None)
    check("the laptop's alert list, which the page used to scroll to, scrolls inside itself",
          re.search(r"\.alist \{[^}]*max-height: 50dvh; overflow-y: auto; overscroll-behavior: contain;", css)
          is not None)
    check("the phone's alert rows at the top of Needs you are capped and scroll inside, so a short phone keeps its list",
          re.search(r"#inboxalerts:not\(:empty\) \{[^}]*max-height: 28dvh; overflow-y: auto; "
                    r"overscroll-behavior: contain;", phone) is not None)
    check("no other rule lets the page scroll again",
          not re.search(r"(?m)^\s*(html|body|html, body) \{[^}]*overflow(-y)?: (auto|scroll|visible)", css))
