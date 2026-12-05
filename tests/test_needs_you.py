"""Needs you in plain words: Decide, Do and FYI; Later; Go with all
recommendations; Walk me through it (2026-12-04).

The tab listed every item under its project with its raw title -- a review
title, a code path -- and the owner had to open each to learn what it was
for. Now each card says what it is, why it matters and what happens if it is
ignored (plain.py, written once per item and cached on the task), sorted into
what only the owner can decide, what only the owner can do, and what is
waiting on something else; with the operator's suggestion as the card's one
primary button, a Later that every device honours, one confirmed bulk "go
with all", and a button that starts the walkthrough in the operator's thread.
"""

import json
import logging
import re
import shutil
import subprocess
import tempfile
import time
import types
from pathlib import Path
from unittest.mock import MagicMock

from harness import *  # noqa: F401,F403


def _store():
    import tasks as T
    return T.TaskStore(Path(tempfile.mkdtemp()) / "t.json")


def _world():
    """A real store with one item for each section, and some recommendations:
    (store, ids, unmerged rows, plan, operator thread)."""
    import tasks as T
    st = _store()
    ids = {}

    def make(key, title, state, **kw):
        path = {T.PROPOSED: [], T.AWAITING_APPROVAL: [T.RUNNING, T.AWAITING_APPROVAL],
                T.NEEDS_INPUT: [T.RUNNING, T.NEEDS_INPUT], T.FAILED: [T.RUNNING, T.FAILED],
                T.DONE: [T.RUNNING, T.DONE], T.CANCELLED: [T.CANCELLED]}[state]
        first = T.PROPOSED if state in (T.PROPOSED, T.CANCELLED) else T.QUEUED
        t = st.create(kw.pop("goal", title + "\nEdit visualizer.py: add `foo()`."), title=title,
                      state=first, role=kw.pop("role", "implementor"), project=kw.pop("project", "alpha"),
                      source="ideation", driver="queue")
        for s in path:
            st.transition(t["id"], s, kw.pop("why", "") if s == state else "")
        if kw:
            st.update(t["id"], **kw)
        ids[key] = t["id"]
        return t["id"]

    make("proposal", "Retry loadProducts() on SKError in PaywallView.swift", T.PROPOSED)
    make("approval", "Review: unread.py badge predicate", T.AWAITING_APPROVAL,
         result={"review": {"ok": True, "summary": "clean"}})
    make("failed", "refetch_bars.py exit 1", T.FAILED, why="ReadTimeout", project="beta")
    make("step", "Publish App Privacy answers", T.NEEDS_INPUT, why="yours",
         needs_user={"action": "1. Open App Store Connect 2. Tick Purchase History 3. Press Publish",
                     "why": "the subscriptions record purchases"})
    make("release", "Ship the widget", T.NEEDS_INPUT, why="yours",
         needs_user={"action": "!release cadence ios", "why": "a release is yours", "release": True})
    make("held", "Completion photos", T.AWAITING_APPROVAL,
         held_base={"kind": "tests", "sha": "abc", "approved": True, "at": 1.0})
    make("blocker", "A blocker still running", T.PROPOSED)
    make("waits", "Waits on the blocker", T.AWAITING_APPROVAL, blocked_on=[])
    st.update(ids["waits"], blocked_on=[ids["blocker"]])
    make("kept", "Old study branch", T.CANCELLED, why="dismissed")
    for key, action, why in (("proposal", "accept", "small, and removes the likely rejection"),
                             ("approval", "approve", "review passed"),
                             ("failed", "retry", "a network timeout"),
                             ("step", "resolve", "press once published")):
        rec = st.get(ids[key])
        r, err = T.make_recommendation(action, why, "operator", rec["state"], since=T.entered(rec))
        assert not err, err
        st.update(ids[key], recommendation=r)
    unmerged = [{"id": ids["kept"], "commits": 1, "branch": "silkworm/" + ids["kept"], "local": False,
                 "remote": "origin", "reason": "dropped", "why": "dropped, but a remote copy of it was left behind",
                 "stranded": True}]
    plan = {"id": "pl_9", "thread": "D1:op", "at": 50.0,
            "entries": [{"n": 1, "name": "trader-launchd-reinstall", "args": []}]}
    return st, ids, unmerged, plan, "D1:op"


def _build(st, unmerged, plan, op, snoozes=None, now=None):
    import inbox as I
    return I.build(st.all().values(), unmerged_rows=unmerged, plan=plan, operator_thread=op,
                   project_titles={"alpha": "Alpha", "beta": "Beta"}, snoozes=snoozes, now=now)


def test_needs_you_sections_and_badge_count():
    import inbox as I
    print("\nNeeds you in Decide, Do and FYI; the badge counts Decide and Do")
    st, ids, unmerged, plan, op = _world()
    b = _build(st, unmerged, plan, op)
    where = {i["id"]: s["name"] for s in b["sections"] for i in s["items"]}
    check("the sections, in order", [s["name"] for s in b["sections"]] == ["decide", "do", "fyi"]
          and [s["title"] for s in b["sections"]] == ["Decide", "Do", "FYI"])
    check("Decide: a proposal, an approval, a failure, a release (a yes or no), the ops plan",
          all(where.get(ids[k]) == "decide" for k in ("proposal", "approval", "failed", "release"))
          and where.get("pl_9") == "decide", str(where))
    check("Do: a step only you can take in the real world", where.get(ids["step"]) == "do")
    check("FYI: work held behind its base, behind another task, and a kept remote branch",
          all(where.get(ids[k]) == "fyi" for k in ("held", "waits", "kept")), str(where))
    check("every item still shows: nothing is dropped to make fewer cards",
          len(where) == len(b["groups"] and [i for g in b["groups"] for i in g["items"]]))
    counts = {s["name"]: s["count"] for s in b["sections"]}
    check("each section counts its own", all(counts[s["name"]] == len(s["items"]) for s in b["sections"]))
    check("the badge's count is Decide and Do; FYI is its own count",
          b["count"] == counts["decide"] + counts["do"] and b["fyi"] == counts["fyi"]
          and all(i["counted"] == (i["section"] != "fyi") for s in b["sections"] for i in s["items"]))
    fy = next(i for s in b["sections"] for i in s["items"] if i["id"] == ids["waits"])
    check("an FYI card says what it waits on", ids["blocker"] in fy["waits"]
          and "waiting" in fy["plain"]["what"].lower(), str(fy["plain"]))
    check("the operator's thread is handed to the page for the walkthrough", b["operator_thread"] == op)
    s, why = I.section_of("approval", {"held_base": {"approved": False}}, {})
    check("an approval held but not yet approved is still yours to approve", s == "decide")


def test_needs_you_plain_cards():
    import inbox as I
    import plain as P
    import tasks as T
    print("\nplain-English cards: what, why, if ignored; written once, cached, and again when reworded")
    st, ids, unmerged, plan, op = _world()
    b = _build(st, unmerged, plan, op)
    items = {i["id"]: i for s in b["sections"] for i in s["items"]}
    pr = items[ids["proposal"]]
    check("before a model writes one, the card says its kind's own words: never the raw title or code",
          pr["plain"]["pending"] and pr["plain"]["what"] and "PaywallView" not in json.dumps(pr["plain"])
          and "loadProducts" not in json.dumps(pr["plain"]), str(pr["plain"]))
    check("and the raw title is still on the item, for Details", pr["title"].startswith("Retry loadProducts()"))
    stp = items[ids["step"]]["plain"]
    check("a Do card's numbered steps come from the step left for you",
          stp["steps"] == ["Open App Store Connect", "Tick Purchase History", "Press Publish"], str(stp))
    st.set_plain(ids["release"], {"what": "Ship it.", "why": "Users wait.", "ignored": "No release.",
                                  "steps": ["Type the release"], "key": P.key_for(st.get(ids["release"]), "question"),
                                  "at": 1.0})
    cached = next(i for s in _build(st, unmerged, plan, op)["sections"] for i in s["items"] if i["id"] == ids["release"])
    check("a written card on a decision shows no steps either", cached["plain"]["what"] == "Ship it."
          and cached["plain"]["steps"] == [], str(cached["plain"]))
    check("and the model is not asked for steps there", "an empty list" in P.prompt_for(
        st.get(ids["release"]), "question", steps=False))
    rl = items[ids["release"]]["plain"]
    check("a decision's fallback never shows the agent's own step as yours (a release, a git recipe)",
          rl["steps"] == [] and "!release" not in json.dumps(rl), str(rl))
    asked = []

    def run(prompt):
        asked.append(prompt)
        return ('Here: {"what": "Make the paywall try again when the store is slow `PaywallView.swift`.",'
                ' "why": "App Review rejected the last version.", "ignored": "The next one may be too.",'
                ' "steps": []}')
    rec = st.get(ids["proposal"])
    card = P.generate(rec, "proposal", run, project="alpha", now=5.0)
    check("the model is told the goal and asked for plain JSON, after the item",
          len(asked) == 1 and "Edit visualizer.py" in asked[0] and asked[0].index("<goal>") < asked[0].index("Write JSON"))
    check("its card is kept without code-shaped words", card and "PaywallView" not in card["what"]
          and "`" not in card["what"] and card["what"].startswith("Make the paywall"), str(card))
    before = st.get(ids["proposal"])["updated"]
    st.set_plain(ids["proposal"], card)
    check("stored on the task without making it look freshly touched",
          st.get(ids["proposal"])["updated"] == before and st.get(ids["proposal"])["plain"]["key"] == card["key"])
    b = _build(st, unmerged, plan, op)
    pr = next(i for s in b["sections"] for i in s["items"] if i["id"] == ids["proposal"])
    check("the card now reads the model's words, not pending", not pr["plain"]["pending"]
          and pr["plain"]["what"] == card["what"])
    check("not stale while its words are unchanged; a recommendation does not reword it",
          not P.stale(st.get(ids["proposal"]), "proposal"))
    st.edit(ids["proposal"], {"goal": "A different goal entirely"}, by="you")
    check("reworded, it is stale and shows the kind's words until written again",
          P.stale(st.get(ids["proposal"]), "proposal")
          and P.for_item(st.get(ids["proposal"]), "proposal", "alpha")["pending"])
    check("a different kind of item is a different card", P.key_for(rec, "proposal") != P.key_for(rec, "approval"))
    check("a reply that is not a card is refused, not stored",
          P.parse("sorry") is None and P.parse('{"what": "x"}') is None
          and P.parse('{"what": "a", "why": "b", "ignored": "c", "steps": "nope"}') is None)
    check("a health decision and the plan carry plain words of their own",
          all(not i["plain"]["pending"] for i in I.decision_items(
              [{"project": "m", "check": "app-store", "status": "warn", "summary": "1.3 waits"}],
              registry={"app-store": types.SimpleNamespace(decision=lambda r: "submit 1.3")}))
          and I.plan_item(plan)["plain"]["what"].startswith("The operator wants to run 1"))
    _ = T


def test_needs_you_plain_writer_runs_once_per_wording():
    import plain as P
    import tasks as T
    print("\nthe bot writes each card once, in the background, with the summary model")
    st, ids, unmerged, plan, op = _world()
    runs = []

    class FakeSub:
        @staticmethod
        def run(argv, input="", **kw):
            runs.append((argv, input))
            return types.SimpleNamespace(stdout=json.dumps({
                "what": "A plain sentence.", "why": "It matters.", "ignored": "Nothing breaks.", "steps": []}))

    started = []

    class SyncThread:
        """A thread that runs when the test says, after want_plain has let
        go of its lock -- as a real one would get to run."""
        def __init__(self, target=None, **_):
            self.target = target

        def start(self):
            started.append(self.target)

    def want(items):
        n = ns["want_plain"](items)
        while started:
            started.pop(0)()
        return n
    ns = dict(task_store=st, plain=P, SUMMARY_MODEL="haiku", CLAUDE_BIN="claude", CLAUDE_CWD=Path("/tmp"),
              claude_env=lambda: {}, subprocess=FakeSub, threading=types.SimpleNamespace(
                  Thread=SyncThread, Lock=__import__("threading").Lock), time=time,
              log=logging.getLogger("t"), OrderedDict=__import__("collections").OrderedDict)
    lift("want_plain", "_plain_writer", "_plain_want", "_plain_lock", "_plain_failed", "_plain_busy",
         "PLAIN_RETRY_S", ns=ns)
    b = _build(st, unmerged, plan, op)
    shown = [i for s in b["sections"] for i in s["items"]]
    pending = [i for i in shown if i["plain"]["pending"] and i["kind"] in P.KIND_SAYS]
    n = want(shown)
    check("every task item still in its kind's words is asked for, once each",
          n == len(pending) and len(runs) == len(pending) and runs[0][0][:4] == ["claude", "-p", "--model", "haiku"],
          (n, len(runs), len(pending)))
    check("each written to its task", all(not P.stale(st.get(i["id"]), i["kind"]) for i in pending))
    again = want([i for s in _build(st, unmerged, plan, op)["sections"] for i in s["items"]])
    check("asked again, nothing is re-written: a poll never runs the model", again == 0 and len(runs) == len(pending))
    st.edit(ids["proposal"], {"title": "A new title"}, by="you")
    want([i for s in _build(st, unmerged, plan, op)["sections"] for i in s["items"]])
    check("reworded, that one card (only) is written again", len(runs) == len(pending) + 1)
    FakeSub.run = staticmethod(lambda argv, input="", **kw: (runs.append(1), types.SimpleNamespace(stdout="no"))[1])
    st.update(ids["approval"], title="Another title")
    want([i for s in _build(st, unmerged, plan, op)["sections"] for i in s["items"]])
    k = len(runs)
    want([i for s in _build(st, unmerged, plan, op)["sections"] for i in s["items"]])
    check("a card the model could not write is not retried on every poll", len(runs) == k
          and P.stale(st.get(ids["approval"]), "approval"))
    ns["SUMMARY_MODEL"] = ""
    check("with no summary model configured, nothing is asked", want(
        [i for s in _build(st, unmerged, plan, op)["sections"] for i in s["items"]]) == 0)
    _ = T


def _route(st, snz, unmerged, plan, op):
    import board as B
    import inbox as I
    import tasks as T
    ns = dict(task_store=st, tasks=T, board=B, inbox=I, SNOOZES=snz, want_plain=lambda items: 0,
              log=logging.getLogger("t"), time=time, board_survey=lambda: unmerged,
              board_survey_now=lambda: unmerged, health_rows=lambda: [],
              OPERATOR=types.SimpleNamespace(plan=lambda: plan, thread=lambda: op),
              project_store=types.SimpleNamespace(all=lambda: []), archived_projects=lambda: set())
    lift("handle_tasks", "snooze_item", ns=ns, stub=lambda free: MagicMock(name=free))
    return ns["handle_tasks"]


def test_needs_you_snooze():
    import inbox as I
    import operator_role as O
    import snoozes as S
    print("\nLater: a day, a week, or until it changes -- kept on the mini, out of the badge")
    st, ids, unmerged, plan, op = _world()
    path = Path(tempfile.mkdtemp()) / "snooze.json"
    snz = S.Snoozes(path)
    handle = _route(st, snz, unmerged, plan, op)
    before = handle({"action": "inbox"})
    r = handle({"action": "snooze", "id": ids["proposal"], "for": "day"})
    after = handle({"action": "inbox"})
    shown = {i["id"] for s in after["sections"] for i in s["items"]}
    check("snoozed for a day: off the list and the badge's count, listed as snoozed",
          r["ok"] and ids["proposal"] not in shown and after["count"] == before["count"] - 1
          and [x["id"] for x in after["snoozed"]] == [ids["proposal"]]
          and after["snoozed"][0]["snooze"]["for"] == "day", str(r))
    check("and the counts poll (the badge) agrees", handle({"action": "counts"})["need"] == after["count"])
    check("kept server-side, so another device sees it", ids["proposal"] in json.loads(path.read_text()))
    check("Later on something not on the list is refused",
          not handle({"action": "snooze", "id": "tsk_nope", "for": "day"})["ok"]
          and not handle({"action": "snooze", "id": ids["approval"], "for": "forever"})["ok"])
    b0 = _build(st, unmerged, plan, op)
    it = next(i for s in b0["sections"] for i in s["items"] if i["id"] == ids["approval"])
    rec, _ = I.make_snooze(it, "day", 1000.0)
    check("a day's snooze ends after a day", I.snoozed(it, {it["id"]: rec}, 1000.0 + 3600)
          and not I.snoozed(it, {it["id"]: rec}, 1000.0 + 86401))
    wk, _ = I.make_snooze(it, "week", 1000.0)
    check("a week's after a week", I.snoozed(it, {it["id"]: wk}, 1000.0 + 6 * 86400)
          and not I.snoozed(it, {it["id"]: wk}, 1000.0 + 7 * 86400 + 1))
    r = handle({"action": "snooze", "id": ids["approval"], "for": "change"})
    gone = {i["id"] for s in handle({"action": "inbox"})["sections"] for i in s["items"]}
    check("until it changes: away while nothing about it moves", r["ok"] and ids["approval"] not in gone)
    st.update(ids["approval"], result={"review": {"ok": False, "summary": "flagged on a second look"}})
    back = handle({"action": "inbox"})
    check("...and back the moment it does (a new review), its snooze forgotten",
          ids["approval"] in {i["id"] for s in back["sections"] for i in s["items"]}
          and ids["approval"] not in json.loads(path.read_text()))
    r = handle({"action": "unsnooze", "id": ids["proposal"]})
    check("Bring back puts a snoozed card back", r["ok"] and ids["proposal"] in
          {i["id"] for s in handle({"action": "inbox"})["sections"] for i in s["items"]})
    check("from inside a turn, the operator may not put your cards away unasked",
          O.tasks_guard("snooze", {"id": "t"}, {"state": "proposed"}) == ("accept", "t")
          and O.tasks_guard("unsnooze", {"id": "t"}, None) == ("accept", "t"))
    clock = [1000.0]
    sz = S.Snoozes(Path(tempfile.mkdtemp()) / "snooze.json", clock=lambda: clock[0])
    sz.put("tsk_gone", {"for": "change", "fp": "x", "at": 0.0})
    sz.prune(set(), set(), 1000.0)
    check("an item missing from one build keeps its snooze, however old the snooze",
          "tsk_gone" in sz.all() and sz.all()["tsk_gone"]["missing_at"] == 1000.0)
    clock[0] = 1000.0 + 31 * 86400
    sz.prune(set(), {"tsk_gone"}, clock[0])
    check("back on the list as snoozed, its missing mark is cleared", "missing_at" not in sz.all()["tsk_gone"])
    sz.prune(set(), set(), clock[0])
    clock[0] += 31 * 86400
    sz.prune(set(), set(), clock[0])
    check("gone from Needs you for a month since first seen missing, it is forgotten", "tsk_gone" not in sz.all())
    sz.put("tsk_new", {"for": "day", "until": clock[0] + 86400, "fp": "y", "at": clock[0]})
    sz.prune({"tsk_new"}, set(), clock[0] - 1)
    check("a Later saved after a list was built is not undone by that list's prune", "tsk_new" in sz.all())
    st2 = I.fingerprint({"kind": "stranded", "line": "x — 2 commits on silkworm/t", "id": "t"})
    check("a stranded branch's fingerprint does not move with the survey's commit wording",
          st2 == I.fingerprint({"kind": "stranded", "line": "x — unmeasured commits on origin/silkworm/t", "id": "t"}))
    bad = Path(tempfile.mkdtemp()) / "snooze.json"
    bad.write_text("{not json")
    try:
        bad_snz = S.Snoozes(bad)
        shown_all = bad_snz.all() == {}
    except Exception:
        shown_all = False
    check("an unreadable snooze file puts nothing away (every card shows)", shown_all)


#: The page's own script, against inbox.build's answer: the sections, the
#: bulk confirm, Later and the walkthrough, as buttons send them.
def _driver():
    head = MOTION_HARNESS[:MOTION_HARNESS.index("(0, eval)(SRC")]
    return head + r"""
const FIX = JSON.parse(fs.readFileSync(process.argv[4], "utf8"));
const asked = [];
globalThis.confirm = m => { asked.push(m); return true; };
globalThis.prompt = m => { asked.push(m); return "a note"; };
let inboxAnswer = FIX;
answer = (url, b) => (b && b.action === "inbox") ? inboxAnswer
  : (b && (b.action === "snooze" || b.action === "unsnooze")) ? {ok: true, note: "Snoozed for a day"}
  : url === "/api/send" ? {ok: true, ref: "r1"}
  : url.startsWith("/api/session?") ? {ok: true, messages: [], files: [], running: false}
  : url.startsWith("/api/artifacts") ? []
  : (b && ["accept", "approve", "retry", "dismiss", "land"].includes(b.action))
    ? (b.id === FIX.__ids.failed ? {ok: false, error: "refused: quota"} : {ok: true, note: "ok"})
  : BASE(url);
(0, eval)(SRC + `
;globalThis.__m = {loadInbox, drawInbox, inboxHtml, goWithAll, runBulk, bulkPlan, snoozeItem, unsnoozeItem,
                   walkThrough, walkText, toggleSnoozed, setActive: k => { active = {key: k, title: "Operator", resume_cmd: "", slack_link: "", cwd: "", kind: "thread"}; },
                   modalOpen: () => document.getElementById("fmodal").style.display};`);
const M = globalThis.__m, out = {};
const flushAsync = async () => { for (let i = 0; i < 12; i++) await new Promise(r => setImmediate(r)); };
const posts = () => calls.filter(c => (c.url === "/api/tasks" || c.url === "/api/send") && c.body
  && !["inbox", "list", "attention", "counts", "holding", "unmerged"].includes(c.body.action))
  .map(c => Object.assign({url: c.url}, c.body));
(async () => {
  await M.loadInbox(); await flushAsync();
  out.desk = byId("inbox").innerHTML;
  out.count = byId("inboxcount").textContent;
  // --- Go with all recommendations ---
  let n = posts().length;
  M.goWithAll();
  out.modal = byId("fbox").innerHTML;
  out.modalShown = M.modalOpen();
  out.beforeConfirm = posts().slice(n);
  // Cancel: nothing sent.
  closeModal();
  out.afterCancel = posts().slice(n);
  M.goWithAll();
  await M.runBulk(); await flushAsync();
  out.bulk = posts().slice(n);
  out.bulkToast = toastEl._text || toastEl.textContent || toastEl.innerHTML || "";
  // --- Later ---
  n = posts().length;
  const b = E("BUTTON"); Object.assign(b.dataset, {snz: "week", id: FIX.__ids.approval});
  await M.snoozeItem(b); await flushAsync();
  out.snooze = posts().slice(n);
  n = posts().length;
  const u = E("BUTTON"); Object.assign(u.dataset, {id: FIX.__ids.proposal});
  await M.unsnoozeItem(u); await flushAsync();
  out.unsnooze = posts().slice(n);
  // the snoozed line, folded and open
  const withSnoozed = Object.assign({}, FIX, {snoozed: [Object.assign({}, FIX.sections[0].items[0],
    {snooze: {for: "change"}})]});
  out.snzFolded = M.inboxHtml(withSnoozed);
  M.toggleSnoozed();
  out.snzOpen = M.inboxHtml(withSnoozed);
  // --- Walk me through it ---
  n = posts().length;
  M.setActive(FIX.operator_thread);
  await M.walkThrough(); await flushAsync();
  out.walk = posts().slice(n);
  out.walkText = M.walkText(FIX);
  inboxAnswer = Object.assign({}, FIX, {operator_thread: ""});
  await M.loadInbox(); await flushAsync();
  out.noOpDesk = byId("inbox").innerHTML;
  n = posts().length;
  await M.walkThrough(); await flushAsync();
  out.walkNoOp = posts().slice(n);
  process.stdout.write(JSON.stringify(out));
})().catch(e => { console.error(e && e.stack || e); process.exit(1); });
"""


def test_needs_you_page_sections_bulk_snooze_walkthrough():
    import visualizer as V
    print("\nthe page: sections with counts, plain cards, Go with all (confirmed), Later, Walk me through it")
    st, ids, unmerged, plan, op = _world()
    built = _build(st, unmerged, plan, op)
    fix = json.loads(json.dumps({"ok": True, **built}))
    fix["__ids"] = ids
    js = re.search(r"<script>(.*?)</script>", V.PAGE, re.S).group(1)
    node = shutil.which("node")
    if not node:
        print("  … node not installed — cannot run the page's own javascript")
        return
    d = Path(tempfile.mkdtemp())
    (d / "dash.js").write_text(js)
    (d / "drive.js").write_text(_driver())
    (d / "fix.json").write_text(json.dumps(fix))
    p = subprocess.run([node, str(d / "drive.js"), str(d / "dash.js"), "", str(d / "fix.json")],
                       capture_output=True, text=True, timeout=90)
    if p.returncode != 0:
        check("the Needs-you driver runs the page's script", False, p.stderr.strip()[-900:])
        return
    o = json.loads(p.stdout)
    desk = o["desk"]

    def card(tid):
        m = re.search(r'<div class="icard[^"]*" data-id="%s".*?(?=<div class="icard|<div class="isec|<div class="isnzline|$)'
                      % re.escape(tid), desk, re.S)
        return m.group(0) if m else ""
    secs = re.findall(r'<div class="isec s-(\w+)" data-section="(\w+)"', desk)
    check("drawn in Decide, Do, FYI, each headed with its count and what it means",
          [x[1] for x in secs] == ["decide", "do", "fyi"]
          and all(f'{s["title"]}<span class="n">{s["count"]}</span>' in desk and s["says"] in desk
                  for s in built["sections"]), str(secs))
    check("a chip per section with its count, to jump to it",
          all(f'data-sec="{s["name"]}"' in desk and f'{s["title"]}<b>{s["count"]}</b>' in desk
              for s in built["sections"]))
    check("the header counts what is yours, FYI apart; the badge the same",
          f'<span class="n">{built["count"]} · {built["fyi"]} FYI</span>' in desk and o["count"] == str(built["count"]))
    a = card(ids["approval"])
    check("a card says what it is, why it matters and what happens if ignored",
          "<b>Why it matters:</b>" in a and "<b>If ignored:</b>" in a and 'class="iwhat' in a)
    check("the raw title is one tap away, under Details, not the card's headline",
          '<details class="iraw"><summary>Details</summary>' in a
          and a.index(">Review: unread.py badge predicate<") > a.index("<summary>Details</summary>")
          and a.count(">Review: unread.py badge predicate<") == 1)
    check("the operator's suggestion is the card's one primary button, its why beside it",
          re.search(r'<div class="irow"><button class="act rec" data-act="approve"', a)
          and "review passed" in a and len(re.findall(r'<button class="act[ "]', a)) == 1, a[:900])
    check("a Do card numbers its steps", '<ol class="isteps"><li>Open App Store Connect</li>' in card(ids["step"]))
    check("every card has Later: a day, a week, or until it changes",
          all(f'data-snz="{k}" data-id="{ids["proposal"]}"' in card(ids["proposal"]) for k in ("day", "week", "change")))
    check("Go with all names how many, and Walk me through it is offered",
          ">Go with all recommendations (3)<" in desk and 'id="walkbtn" onclick="walkThrough()"' in desk)
    m = o["modal"]
    # In the page's own order: the failure first, as Decide lists it.
    check("Go with all opens a confirm listing exactly what it will do, and sends nothing yet",
          o["modalShown"] == "flex" and o["beforeConfirm"] == [] and o["afterCancel"] == []
          and re.findall(r'<li data-id="([^"]+)"><b>(\w+)</b>', m)
          == [(ids["failed"], "Retry"), (ids["approval"], "Approve"), (ids["proposal"], "Accept")], m[:1200])
    check("with each one's plain words and why, and what it leaves for you (Done needs your step)",
          "small, and removes the likely rejection" in m and "Left for you" in m
          and ">Do all 3<" in m)
    check("confirmed, each goes as its own button's /tasks action, one by one",
          [(x["url"], x["action"], x["id"]) for x in o["bulk"]]
          == [("/api/tasks", "retry", ids["failed"]), ("/api/tasks", "approve", ids["approval"]),
              ("/api/tasks", "accept", ids["proposal"])], str(o["bulk"]))
    check("and a refusal is said, not hidden", "Done 2 of 3" in o["bulkToast"] and "refused: quota" in o["bulkToast"],
          o["bulkToast"])
    check("Later sends snooze with the item and how long",
          [(x["action"], x["id"], x.get("for")) for x in o["snooze"]] == [("snooze", ids["approval"], "week")], str(o["snooze"]))
    check("Bring back sends unsnooze", [(x["action"], x["id"]) for x in o["unsnooze"]] == [("unsnooze", ids["proposal"])])
    check("snoozed cards are a folded line, opened to a list with Bring back",
          "1 snoozed · " in o["snzFolded"] and "Bring back" not in o["snzFolded"]
          and "Bring back" in o["snzOpen"] and "until it changes" in o["snzOpen"])
    w = o["walk"]
    check("Walk me through it sends the walkthrough to the operator's thread",
          len(w) == 1 and w[0]["url"] == "/api/send" and w[0]["key"] == "D1:op"
          and "one item at a time" in w[0]["text"], str(w))
    check("...in the order the page shows, each item named with its section",
          f"{ids['proposal']} (Decide)" in o["walkText"] and f"{ids['step']} (Do)" in o["walkText"]
          and o["walkText"].index(ids["approval"]) < o["walkText"].index(ids["step"]) < o["walkText"].index(ids["held"]))
    check("with no operator thread, no walkthrough button, and nothing sent",
          'id="walkbtn"' not in o["noOpDesk"] and o["walkNoOp"] == [])
