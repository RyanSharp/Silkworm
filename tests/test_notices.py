"""Every notice the dashboard and its pushes produce can be put away or clears itself.

Run by tests/run.py with every other tests/test_*.py; see tests/harness.py.

The owner had notices they could not dismiss: the alert rows at the top of
Needs you (the code behind main, a stalled turn, a cost spike, Slack down),
the "Updated — tap to reload" banner, and phone notifications that stayed in
the notification centre after what they were about was dealt with -- plus
pushes about things that needed nothing (a landing that landed, a task run's
narration). These drive the page's own script in the shared DOM harness, and
push.py's message builders and send path directly."""

import re
import threading
import urllib.request

from harness import *  # noqa: F401,F403


# --- dismissals.py: the store ---------------------------------------------------

def test_dismissals_store_holds_until_the_fingerprint_changes():
    import dismissals as D
    print("\na dismissed alert is kept on the mini, by id and fingerprint, and forgotten after a month")
    tmp = Path(tempfile.mkdtemp())
    now = [1000.0]
    d = D.Dismissals(tmp / D.NAME, clock=lambda: now[0])
    check("nothing dismissed at first", d.active() == {})
    check("dismiss stores id -> fingerprint", d.dismiss("stalled:C1:2.0", "turnA")
          and d.active() == {"stalled:C1:2.0": "turnA"})
    again = D.Dismissals(tmp / D.NAME, clock=lambda: now[0])
    check("read back from dismissed.json (another device's dashboard sees it)",
          again.active() == {"stalled:C1:2.0": "turnA"})
    check("dismissing again moves it to the new fingerprint",
          d.dismiss("stalled:C1:2.0", "turnB") and d.active()["stalled:C1:2.0"] == "turnB")
    check("undo brings it back", d.undo("stalled:C1:2.0") and d.active() == {})
    check("undo of nothing is no", d.undo("nope") is False)
    check("an empty or oversized id is refused",
          d.dismiss("", "x") is False and d.dismiss("x" * (D.ID_MAX + 1), "x") is False)
    d.dismiss("deploy", "h1")
    now[0] += D.MAX_AGE_S + 1
    check("a month on it is no longer in force", d.active() == {})
    d.dismiss("cost:C1:3.0", "7")
    check("...and the next write drops it from the file",
          "deploy" not in json.loads((tmp / D.NAME).read_text()))
    bad = tmp / "broken" / D.NAME
    bad.parent.mkdir()
    bad.write_text("{not json")
    (bad.parent / (D.NAME + ".prev")).write_text("{nor")
    b = D.Dismissals(bad)
    check("unreadable: nothing is put away, nothing written over it",
          b.active() == {} and b.dismiss("deploy", "x") is False and bad.read_text() == "{not json")


def test_dismiss_route_and_sessions_carry_dismissals():
    import visualizer as V
    print("\nPOST /api/dismiss keeps a dismissal on the mini; /api/sessions hands it to every device")
    check("/api/dismiss is a route the gate tests enumerate", "/api/dismiss" in _viz_routes("do_POST"))
    saved = (V.LOOPBACK, V.TOKEN, V.SESSIONS_FILE, V.PROJECTS_DIR, V.ENV_FILE, V.bot_call)
    tmp = Path(tempfile.mkdtemp())
    (tmp / "projects").mkdir()
    (tmp / "sessions.json").write_text(json.dumps({"D1:1.0": {"session_id": "sa", "title": "A",
                                                               "updated": time.time()}}))
    srv = None
    try:
        V.LOOPBACK, V.TOKEN = True, ""
        V.SESSIONS_FILE, V.PROJECTS_DIR = tmp / "sessions.json", tmp / "projects"
        V.ENV_FILE = tmp / "no.env"
        V._dismissed.clear()
        V.bot_call = lambda path, payload, timeout=1.0: {}
        check("nothing dismissed: the list says so", V.load_sessions()["dismissed"] == {})
        srv = V.make_server("127.0.0.1", 0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        def post(body):
            req = urllib.request.Request(f"http://127.0.0.1:{srv.server_address[1]}/api/dismiss", method="POST",
                                         data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=5) as r:
                return json.loads(r.read())
        ans = post({"action": "dismiss", "id": "deploy", "fp": "stale:h1:s1"})
        check("dismiss is stored and answered with what is dismissed",
              ans.get("ok") and ans.get("dismissed") == {"deploy": "stale:h1:s1"}, ans)
        V._dismissed.clear()                     # the other device's dashboard, as it were
        check("...and read back on the next /api/sessions",
              V.load_sessions()["dismissed"] == {"deploy": "stale:h1:s1"})
        check("an id that is not a string is refused", post({"action": "dismiss", "id": 3, "fp": ""})["ok"] is False)
        check("an unknown action is refused", post({"action": "burn", "id": "deploy", "fp": ""})["ok"] is False)
        ans = post({"action": "undo", "id": "deploy", "fp": ""})
        check("undo takes it back", ans.get("ok") and ans.get("dismissed") == {}, ans)
    finally:
        if srv:
            srv.shutdown()
        V.LOOPBACK, V.TOKEN, V.SESSIONS_FILE, V.PROJECTS_DIR, V.ENV_FILE, V.bot_call = saved
        V._dismissed.clear()
    check("dismissed.json is the owner's state: gitignored",
          "dismissed.json" in (BASE / ".gitignore").read_text().split())


def test_alert_fingerprints_come_from_the_server():
    import visualizer as V
    print("\nthe stalled and cost alerts name the occurrence they are about")
    started = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() - 4000))
    t = V.turn_health({"pending": {"started": started, "session_id": "s"}}, set(), written=lambda s: None)
    check("a turn says when it started (the stalled alert's fingerprint)", t["started"] == started, str(t))
    c = V.cost_anomaly({"costs": [.4, .5, .45, .5, .48, 5.0]})
    check("a cost spike says which turn it is (the cost alert's fingerprint)", c["n"] == 6, str(c))


# --- push.py: tags, and nothing about what needs nothing ------------------------

def test_every_push_carries_a_tag_per_item():
    import push
    print("\nevery notification carries a tag, one per item, so a newer one replaces the older")
    msgs = {
        "task": push.needs_you({"id": "tsk_a", "state": "awaiting_approval", "title": "Fix"}),
        "reply": push.reply_message("D1:1.0", "tsk_r", "Garden"),
        "health": push.health_message({"project": "saga", "check": "ci", "summary": "red"}, {"id": "tsk_h"}),
        "land": push.landing_message({"id": "tsk_l", "title": "x"}, {"landed": False, "stage": "rebase"}),
        "deploy": push.deploy_message("Deployed", "", "D1:2.0"),
        "digest": push.digest_message("Today", "D1:3.0"),
        "summary": push.summary_message([{"title": "a"}, {"title": "b"}]),
    }
    want = {"task": "task-tsk_a", "reply": "thread-D1:1.0", "health": "health-saga-ci", "land": "land-tsk_l",
            "deploy": "deploy", "digest": "digest", "summary": "quiet-summary"}
    for k, m in msgs.items():
        wired = json.loads(push.wire(m))
        check(f"{k}: tagged {want[k]} on the wire", wired.get("tag") == want[k], str(wired))
    check("two replies in one thread share a tag (the newer replaces the older)",
          push.reply_message("D1:1.0", "tsk_r2")["tag"] == msgs["reply"]["tag"])
    check("two tasks do not", push.needs_you({"id": "tsk_b", "state": "failed"})["tag"] != msgs["task"]["tag"])
    bare = json.loads(push.wire({"title": "t", "body": "b", "url": "/?thread=D9:9.9"}))
    check("one made without a tag gets one from where it opens", bare.get("tag", "").startswith("url-"), str(bare))
    check("...the same for the same place",
          bare.get("tag") == json.loads(push.wire({"title": "u", "url": "/?thread=D9:9.9"}))["tag"])
    check("the wire carries only what the worker shows, and nothing else",
          set(json.loads(push.wire(dict(msgs["task"])))) == {"title", "body", "url", "tag"})


def test_no_push_for_what_needs_nothing():
    import push
    print("\nno notification for what the owner cannot act on")
    check("a landing that landed says nothing (it is in the thread and the digest)",
          push.landing_message({"id": "t"}, {"landed": True, "stage": "landed", "head": "abc"}) is None)
    check("nor work that was already on its base",
          push.landing_message({"id": "t"}, {"landed": False, "stage": "nothing-to-land"}) is None)
    check("a refused landing still does", push.landing_message({"id": "t"}, {"landed": False, "stage": "rebase"}))
    check("a reply in a task run's thread says nothing (its needs-you move does)",
          push.reply_message("D1:1.0", "tsk_r", thread_kind="task") is None)
    check("a reply in a conversation still does",
          push.reply_message("D1:1.0", "tsk_r", thread_kind="thread") is not None)
    check("a task approved and held while its base fails says nothing",
          push.needs_you({"id": "t", "state": "awaiting_approval",
                          "held_base": {"approved": True}}) is None)
    open_ = {"tsk_x": {"id": "tsk_x", "state": "running"}, "tsk_rv": {"id": "tsk_rv", "state": "done"}}
    check("nor one waiting on a task still open (checked when it sends, against the store)",
          push.actionable({"id": "t", "state": "failed", "blocked_on": ["tsk_x"]}, open_.get) is False)
    check("a blocked_on naming a review that has finished is no wait: it is sent",
          push.actionable({"id": "t", "state": "awaiting_approval", "blocked_on": ["tsk_rv"]}, open_.get) is True
          and push.needs_you({"id": "t", "state": "awaiting_approval", "blocked_on": ["tsk_rv"]}) is not None)
    check("...nor one naming a task no longer in the store",
          push.actionable({"id": "t", "state": "failed", "blocked_on": ["tsk_gone"]}, open_.get) is True)
    check("a held one not yet approved is still yours to approve",
          push.needs_you({"id": "t", "state": "awaiting_approval", "held_base": {"approved": False}}) is not None)


def test_refused_landing_sent_back_by_itself_is_not_sent():
    import push
    from test_push_unread import _push_rig
    print("\na refused landing the bot sends back by itself has moved on before it would be sent")
    rig = _push_rig(Path(tempfile.mkdtemp()), settle=0.05)
    t = rig.ts.create("land me", title="Land me", role="implementor")
    if rig.ts.get(t["id"])["state"] != rig.T.QUEUED:
        rig.ts.transition(t["id"], rig.T.QUEUED)
    rig.ts.transition(t["id"], rig.T.RUNNING)
    rig.ts.transition(t["id"], rig.T.AWAITING_APPROVAL)
    rec = rig.ts.get(t["id"])
    msg = dict(push.landing_message(rec, {"landed": False, "stage": "rebase", "head": "h"}), at=time.time())
    rig.ts.transition(t["id"], rig.T.QUEUED)            # sent back by itself
    rig.service.calls.clear()
    out = rig.notifier.deliver(dict(msg))
    check("moved on: not sent", out["skipped"] == "moved on" and not rig.service.calls, str(out))
    msg2 = dict(push.landing_message(rig.ts.get(t["id"]), {"landed": False, "stage": "conflict", "head": "h2"}),
                at=time.time())
    out = rig.notifier.deliver(dict(msg2))
    check("still where it was: sent", out["sent"] == 1, str(out))
    held = rig.ts.create("held", title="Held", role="implementor")
    if rig.ts.get(held["id"])["state"] != rig.T.QUEUED:
        rig.ts.transition(held["id"], rig.T.QUEUED)
    rig.ts.transition(held["id"], rig.T.RUNNING)
    rig.ts.transition(held["id"], rig.T.FAILED)
    msg3 = dict(push.needs_you(rig.ts.get(held["id"])), at=time.time())
    other = rig.ts.create("other", title="Other", role="implementor")   # queued: still open
    rig.ts.update(held["id"], blocked_on=[other["id"]])  # waiting on another by the time it sends
    before = len(rig.service.calls)
    out = rig.notifier.deliver(msg3)
    check("a needs-you move whose task is waiting on others by the time it sends is not sent",
          len(rig.service.calls) == before and out["skipped"] == "moved on", str(out))
    reviewed = rig.ts.create("reviewed", title="Reviewed", role="implementor")
    review = rig.ts.create("review it", title="Review", role="reviewer")
    for tid, path in ((review["id"], (rig.T.RUNNING, rig.T.DONE)),
                      (reviewed["id"], (rig.T.RUNNING, rig.T.AWAITING_APPROVAL))):
        if rig.ts.get(tid)["state"] != rig.T.QUEUED:
            rig.ts.transition(tid, rig.T.QUEUED)
        for st in path:
            rig.ts.transition(tid, st)
    rig.ts.update(reviewed["id"], blocked_on=[review["id"]])   # as resolve_review leaves it
    # (Its first send was claimed when it moved; this is that send's checks again.)
    out = rig.notifier.deliver(dict(push.needs_you(rig.ts.get(reviewed["id"])), at=time.time(), dedupe=""))
    check("a reviewed task parked for approval, its finished review still in blocked_on, is sent",
          out["sent"] == 1, str(out))


# --- the page: every alert surface ---------------------------------------------

NOTICES_DRIVER = r"""
const notes = [];
const badges = [];
const note = (tag, timestamp = 1) => { const n = {tag, timestamp, closed: false, close() { this.closed = true; }}; notes.push(n); return n; };
Object.defineProperty(globalThis, "navigator", {value: {vibrate() { return true; },
  setAppBadge: async n => { badges.push(n); }, clearAppBadge: async () => { badges.push("clear"); },
  serviceWorker: {register: async () => ({}), addEventListener() {}, getRegistration: async () => ({getNotifications: async () => notes.filter(n => !n.closed)})}},
  configurable: true});
const replaced = [];
globalThis.location.replace = u => { replaced.push(u); };
let DISMISS = {ok: true};
const dismissPosts = [];
answer = (url, b) => {
  if (url === "/api/dismiss") { dismissPosts.push(b); return DISMISS; }
  return BASE(url);
};
(0, eval)(SRC + `
;globalThis.__n = {renderAlerts, dismissAlert, undismissAlert, noticeBuild, dismissUpdate, toast,
  settleNotifications, showUnreadTotal, setLast: s => { lastSessions = s; }, setInbox: d => { inboxData = d; },
  dismissed: () => dismissedAlerts, setRead: t => { listAt = t; needInboxAt = t; }, setNeed: n => { needServer = n; needServerAt = Date.now() + 1; }};`);
const N = globalThis.__n, out = {};
const flushAsync = async () => { for (let i = 0; i < 8; i++) await new Promise(r => setImmediate(r)); };
const ids = () => [...byId("inboxalerts").innerHTML.matchAll(/class="arow [a-z]+" data-alert="[a-z]+" data-aid="([^"]*)"/g)].map(m => m[1]);
const line = () => byId("alertbar").innerHTML;
const S = (started, n) => [
  {key: "C1:2.0", title: "Stuck", kind: "thread", turn: {stalled: true, started, silent_s: 900, age_s: 900}},
  {key: "C1:3.0", title: "Pricey", kind: "thread", cost_flag: {ratio: 9, n, last: 1, median: .1}}];
const REV = head => ({state: "stale", behind: 2, head, started: "0ea27a9c11"});
(async () => {
  await flushAsync();                     // the page's own first reads (an empty list) land first
  // --- the alert rows ---
  N.renderAlerts(S("A", 7), {ready: true, connected: false, down_for: 60}, REV("h1"), {});
  out.start = {ids: ids(), xs: (byId("inboxalerts").innerHTML.match(/onclick="dismissAlert\(this\)"/g) || []).length,
               count: (line().match(/<span class="an">(\d+)<\/span>/) || [])[1]};
  await N.dismissAlert({dataset: {aid: "stalled:C1:2.0", fp: "A"}});
  out.afterX = {ids: ids(), count: (line().match(/<span class="an">(\d+)<\/span>/) || [])[1],
                post: dismissPosts[0], toast: toastEl.text};
  // A poll that left before the × was pressed answers with the old map: the row stays away.
  N.renderAlerts(S("A", 7), {ready: true, connected: false, down_for: 60}, REV("h1"), {});
  out.stalePoll = ids();
  // The next poll: the server's map (as another device would get it).
  N.renderAlerts(S("A", 7), {ready: true, connected: false, down_for: 60}, REV("h1"), {"stalled:C1:2.0": "A"});
  out.poll = ids();
  // A new occurrence: another turn stalled -- a new fingerprint, so it shows.
  N.renderAlerts(S("B", 7), {ready: true, connected: false, down_for: 60}, REV("h1"), {"stalled:C1:2.0": "A"});
  out.newTurn = ids();
  // Deploy dismissed; more lands on main: back.
  await N.dismissAlert({dataset: {aid: "deploy", fp: "stale:h1:0ea27a9c11"}});
  out.deployGone = ids();
  N.renderAlerts(S("B", 7), {ready: true, connected: false, down_for: 60}, REV("h2"), N.dismissed());
  out.deployBack = ids();
  // Slack reconnects, the turn finishes, the cost flag goes: cleared by themselves.
  N.renderAlerts([{key: "C1:2.0", title: "Stuck", kind: "thread"}], {ready: true, connected: true}, {state: "current"}, {});
  out.cleared = {ids: ids(), line: line()};
  // Undo.
  N.renderAlerts(S("A", 7), {ready: true, connected: true}, {state: "current"}, {});
  await N.dismissAlert({dataset: {aid: "cost:C1:3.0", fp: "7"}});
  out.costGone = ids();
  await N.undismissAlert("cost:C1:3.0");
  out.undo = {ids: ids(), post: dismissPosts[dismissPosts.length - 1]};
  // The mini refuses: it stays, and says so.
  DISMISS = {ok: false, error: "dismissed.json is unreadable"};
  await N.dismissAlert({dataset: {aid: "cost:C1:3.0", fp: "7"}});
  out.refused = {ids: ids(), toast: toastEl.text};
  DISMISS = {ok: true};

  // --- the reload banner ---
  const bar = byId("updbar");
  byId("reply").value = "half a thought";             // mid-draft: it waits as a banner
  N.noticeBuild("b2");
  out.bannerOn = bar.classList.contains("on");
  N.dismissUpdate();
  out.bannerX = bar.classList.contains("on");
  N.noticeBuild("b2");
  out.bannerSameBuild = bar.classList.contains("on");
  N.noticeBuild("b3");
  out.bannerNewBuild = bar.classList.contains("on");
  byId("reply").value = "";

  // --- toasts ---
  N.toast("Saved", 60000);
  out.toastShown = toastEl.style.display;
  toastEl.onclick({target: toastEl});
  runTimers(now + 250);
  out.toastTapped = toastEl.style.display;
  N.toast("Hidden", 60000, {undo: () => {}});
  out.undoTap = toastEl.onclick === null;

  // --- the phone's notifications ---
  for (const t of ["thread-C1:1.0", "thread-C1:2.0", "task-tsk_a", "task-tsk_b", "land-tsk_c", "deploy",
                   "digest", "health-saga-ci", "quiet-summary"]) note(t);
  N.setLast([{key: "C1:1.0", kind: "thread", unread: 0}, {key: "C1:2.0", kind: "thread", unread: 3}]);
  N.setInbox({sections: [{name: "decide", items: [{id: "tsk_a", kind: "approval"}]}]});
  N.setRead(Date.now());
  // Newer than the last read: not known to be dealt with, whatever the list says.
  const late = [note("thread-C1:1.0", Date.now() + 60000), note("task-tsk_z", Date.now() + 60000)];
  note("thread-C9:9.9");                       // a thread the list does not have (yet)
  document.hidden = true;
  out.hiddenClosed = await N.settleNotifications();
  document.hidden = false;
  out.closed = await N.settleNotifications();
  out.open = notes.filter(n => !n.closed).map(n => n.tag);
  for (const n of late) n.close();
  // Not focused (a tab left open, unattended): the informational ones wait.
  note("deploy"); document.hasFocus = () => false;
  await N.settleNotifications();
  out.unfocused = notes.filter(n => !n.closed).map(n => n.tag);
  document.hasFocus = () => true;
  // Read the thread, act on the task: theirs go too.
  N.setLast([{key: "C1:1.0", kind: "thread", unread: 0}, {key: "C1:2.0", kind: "thread", unread: 0}]);
  N.setInbox({sections: [{name: "decide", items: []}]});
  await N.settleNotifications();
  out.allDealt = notes.filter(n => !n.closed).map(n => n.tag);
  // Later: the task leaves the sections for `snoozed` -- off Needs you, so its
  // notification goes, though the inbox still carries the item.
  const snz = note("task-tsk_s");
  const sItem = {id: "tsk_s", kind: "approval", state: "awaiting_approval"};
  N.setInbox({sections: [{name: "decide", items: [sItem]}], snoozed: []});
  N.setRead(Date.now());
  await N.settleNotifications();
  out.snoozeBefore = snz.closed;
  N.setInbox({sections: [{name: "decide", items: []}], snoozed: [Object.assign({snooze: {until: "change"}}, sItem)]});
  N.setRead(Date.now());
  await N.settleNotifications();
  out.snoozeAfter = snz.closed;
  // The badge clears when nothing is left, through the same path.
  N.setNeed(2); N.showUnreadTotal([{key: "C1:2.0", kind: "thread", unread: 0}]);
  N.setNeed(0); N.showUnreadTotal([{key: "C1:2.0", kind: "thread", unread: 0}]);
  await flushAsync();
  out.badges = badges;
  process.stdout.write(JSON.stringify(out));
})().catch(e => { console.error(e && e.stack || e); process.exit(1); });
"""


def _run_notices():
    import visualizer as V
    js = re.search(r"<script>(.*?)</script>", V.PAGE, re.S).group(1)
    node = shutil.which("node")
    if not node:
        return None, "node not installed"
    head = MOTION_HARNESS[:MOTION_HARNESS.index("(0, eval)(SRC")]
    d = Path(tempfile.mkdtemp())
    (d / "dash.js").write_text(js)
    (d / "drive.js").write_text(head + NOTICES_DRIVER)
    p = subprocess.run([node, str(d / "drive.js"), str(d / "dash.js"), ""],
                       capture_output=True, text=True, timeout=90)
    if p.returncode != 0:
        return None, p.stderr.strip()[-900:]
    return json.loads(p.stdout), ""


_NOTICES = {}


def _notices():
    if "o" not in _NOTICES:
        _NOTICES["o"], _NOTICES["err"] = _run_notices()
    return _NOTICES["o"], _NOTICES["err"]


def test_alert_rows_have_a_dismiss_that_stays_until_they_change():
    print("\nevery alert row has an ×: away on every device until the alert changes; gone by itself when it clears")
    o, err = _notices()
    check("the notices harness runs the page's script", o is not None, err)
    if o is None:
        return
    check("each of the four kinds of alert row has its ×",
          o["start"]["ids"] == ["deploy", "slack", "stalled:C1:2.0", "cost:C1:3.0"] and o["start"]["xs"] == 4
          and o["start"]["count"] == "4", str(o["start"]))
    check("× takes the row away at once, and the count with it",
          "stalled:C1:2.0" not in o["afterX"]["ids"] and o["afterX"]["count"] == "3", str(o["afterX"]))
    check("...posting its id and fingerprint to the mini",
          o["afterX"]["post"] == {"action": "dismiss", "id": "stalled:C1:2.0", "fp": "A"}, str(o["afterX"]["post"]))
    check("...with an Undo", "Dismissed until it changes" in o["afterX"]["toast"], o["afterX"]["toast"])
    check("a poll already on its way when × was pressed does not bring it back",
          "stalled:C1:2.0" not in o["stalePoll"], str(o["stalePoll"]))
    check("the next poll's map from the mini keeps it away", "stalled:C1:2.0" not in o["poll"], str(o["poll"]))
    check("a new occurrence (another turn stalled) shows again", "stalled:C1:2.0" in o["newTurn"], str(o["newTurn"]))
    check("the behind-main row dismissed goes; more on main brings it back",
          "deploy" not in o["deployGone"] and "deploy" in o["deployBack"], f'{o["deployGone"]} {o["deployBack"]}')
    check("what clears clears itself: no rows, no line", o["cleared"]["ids"] == [] and o["cleared"]["line"] == "",
          str(o["cleared"]))
    check("Undo brings it back, and tells the mini",
          "cost:C1:3.0" not in o["costGone"] and "cost:C1:3.0" in o["undo"]["ids"]
          and o["undo"]["post"] == {"action": "undo", "id": "cost:C1:3.0", "fp": ""}, str(o["undo"]))
    check("refused by the mini: the row stays, and it says why",
          "cost:C1:3.0" in o["refused"]["ids"] and "Not dismissed" in o["refused"]["toast"], str(o["refused"]))


def test_reload_banner_and_toasts_can_be_put_away():
    print("\nthe 'Updated — tap to reload' banner has an ×; a toast goes when tapped")
    o, err = _notices()
    if o is None:
        check("the notices harness runs the page's script", False, err)
        return
    check("a new build mid-draft shows the banner", o["bannerOn"] is True)
    check("× puts it away", o["bannerX"] is False)
    check("...and the same build does not bring it back", o["bannerSameBuild"] is False)
    check("a newer build does", o["bannerNewBuild"] is True)
    check("a toast tapped goes at once", o["toastShown"] == "block" and o["toastTapped"] == "none",
          f'{o["toastShown"]} -> {o["toastTapped"]}')
    check("one with an Undo is not taken away by a stray tap", o["undoTap"] is True)
    import visualizer as V
    check("the banner's × is in the markup", 'onclick="dismissUpdate()"' in V.PAGE
          and 'id="updbar"' in V.PAGE and 'onclick="applyUpdate()"' in V.PAGE)


def test_notifications_clear_when_what_they_were_about_is_dealt_with():
    print("\nthe phone's notifications close themselves once the dashboard has dealt with what they said")
    o, err = _notices()
    if o is None:
        check("the notices harness runs the page's script", False, err)
        return
    check("not while the page is out of sight", o["hiddenClosed"] == 0)
    check("on screen: a read thread's, a task off Needs you, and the informational ones close",
          o["closed"] == 7 and sorted(o["open"]) == ["task-tsk_a", "task-tsk_z", "thread-C1:1.0", "thread-C1:2.0",
                                                     "thread-C9:9.9"], f'{o["closed"]} {o["open"]}')
    check("...not one that came after the list or inbox was last read, nor a thread the list lacks",
          "task-tsk_z" in o["open"] and "thread-C9:9.9" in o["open"] and o["open"].count("thread-C1:1.0") == 1,
          str(o["open"]))
    check("the informational ones wait while the page does not have focus",
          "deploy" in o["unfocused"], str(o["unfocused"]))
    check("an unread thread's and a task still on Needs you stay until dealt with -- then go",
          o["allDealt"] == ["thread-C9:9.9"], str(o["allDealt"]))
    check("a task's notification stays while it is on Needs you, and closes once Later moves it to snoozed",
          o["snoozeBefore"] is False and o["snoozeAfter"] is True, f'{o["snoozeBefore"]} {o["snoozeAfter"]}')
    check("the app badge is set, and cleared when nothing is left", 2 in o["badges"]
          and o["badges"][-1] == "clear" and o["badges"].index(2) < len(o["badges"]) - 1, str(o["badges"]))


def test_service_worker_shows_one_notification_per_tag():
    import visualizer as V
    print("\nthe service worker shows each push under its tag, and tapping one opens what it is about")
    sw = V.SERVICE_WORKER.decode()
    check("showNotification is given the push's tag", "tag: d.tag || undefined" in sw)
    check("tapping closes it and opens its thread or task", "event.notification.close()" in sw
          and 'postMessage({type: "open", url})' in sw)
