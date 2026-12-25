"""The dashboard's page drawn by a real layout engine (bin/layoutprobe.swift,
an offscreen WKWebView): for checks node's stand-in DOM cannot make, such as
whether anything on the Needs you tab is wider than a phone's screen.

The page is the real PAGE with fetch stubbed to never answer (nothing polls
in), and the probe script draws what it is handed with the page's own
functions before measuring.
"""

import hashlib
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
SRC = BASE / "bin" / "layoutprobe.swift"
CACHE = Path.home() / ".cache" / "silkworm-layoutprobe"

#: Ahead of the page's own script: no request ever answers, so the page draws
#: nothing of its own over what the probe draws.
STUB = """<script>
window.fetch = () => new Promise(() => {});
window.EventSource = undefined;
try { Object.defineProperty(navigator, "serviceWorker", {value: undefined}); } catch (e) {}
</script>"""


def binary() -> tuple[Path | None, str]:
    """The compiled probe (built once per source version), or why not."""
    swiftc = shutil.which("swiftc")
    if not swiftc:
        return None, "swiftc is not installed"
    tag = hashlib.sha256(SRC.read_bytes()).hexdigest()[:12]
    out = CACHE / f"layoutprobe-{tag}"
    if not out.exists():
        CACHE.mkdir(parents=True, exist_ok=True)
        tmp = out.with_suffix(".tmp")
        p = subprocess.run([swiftc, "-O", str(SRC), "-o", str(tmp)], capture_output=True, text=True, timeout=600)
        if p.returncode != 0:
            return None, "could not compile bin/layoutprobe.swift: " + p.stderr[-600:]
        tmp.replace(out)
    return out, ""


def page_html() -> str:
    import visualizer as V
    page = V.PAGE
    i = page.index("\n<script>\n")
    return page[:i] + "\n" + STUB + page[i:]


#: Draws `FIX` (an inbox answer) as Needs you, every Details opened, and
#: reports what reaches past the viewport: the document, the tab's own box,
#: and each element drawn outside it (not counting what sits inside a box
#: that scrolls or clips sideways on its own).
MEASURE = r"""
(function (FIX) {
  if (FIX.__plan) planView = FIX.__plan;
  if (FIX.__alerts) { alertList = FIX.__alerts; drawAlerts(); }
  inboxShowSnoozed = true;
  inboxData = FIX;
  drawInbox(FIX);
  const phone = innerWidth < 1024;
  const box = document.getElementById(phone ? "inboxphone" : "inbox");
  if (!box) return {error: "no Needs-you box"};
  for (const d of box.querySelectorAll("details.iraw")) d.open = true;
  const vw = document.documentElement.clientWidth;
  const clips = el => { for (let p = el.parentElement; p && p !== box && p.id !== "inboxalerts"; p = p.parentElement) {
      const o = getComputedStyle(p).overflowX; if (o !== "visible") return true; } return false; };
  const name = el => el.tagName.toLowerCase() + (el.id ? "#" + el.id : "")
    + (el.className && typeof el.className === "string" ? "." + el.className.trim().split(/\s+/).join(".") : "");
  const wide = [];
  const scope = phone ? [box, document.getElementById("inboxalerts")] : [box];
  for (const el of scope.flatMap(b => b ? [...b.querySelectorAll("*")] : [])) {
    if (!el.getClientRects().length || clips(el)) continue;
    const r = el.getBoundingClientRect();
    if (r.right > vw + 0.5 || r.left < -0.5)
      wide.push({el: name(el), left: Math.round(r.left), right: Math.round(r.right),
                 text: (el.textContent || "").trim().slice(0, 60)});
  }
  // Text overflows the box it is in without widening it (a long token in a
  // box that does not wrap it): measured on the text itself.
  for (const root of scope) { if (!root) continue;
  const tw = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  for (let t = tw.nextNode(); t; t = tw.nextNode()) {
    const el = t.parentElement;
    if (!el || !t.textContent.trim() || !el.getClientRects().length || clips(t)) continue;
    const rg = document.createRange(); rg.selectNodeContents(t);
    for (const r of rg.getClientRects())
      if (r.right > vw + 0.5 || r.left < -0.5) {
        wide.push({el: "text in " + name(el), left: Math.round(r.left), right: Math.round(r.right),
                   text: t.textContent.trim().slice(0, 60)});
        break;
      }
  } }
  const br = box.getBoundingClientRect();
  return {vw, phone, cards: box.querySelectorAll(".icard").length,
          docWidth: document.documentElement.scrollWidth,
          box: {scrollWidth: box.scrollWidth, clientWidth: box.clientWidth,
                left: Math.round(br.left), right: Math.round(br.right)},
          wide: wide.slice(0, 40), nwide: wide.length};
})(__FIX__)
"""


def measure(inbox: dict, width: int, height: int = 800, wait: float = 1.5) -> dict:
    """How Needs you lays out at `width` with `inbox` drawn; raises on a
    probe that could not run (say why, don't pass)."""
    exe, why = binary()
    if exe is None:
        raise RuntimeError(why)
    d = Path(tempfile.mkdtemp())
    try:
        (d / "page.html").write_text(page_html())
        (d / "measure.js").write_text(MEASURE.replace("__FIX__", json.dumps(inbox)))
        p = subprocess.run([str(exe), str(d / "page.html"), str(width), str(height), str(wait), str(d / "measure.js")],
                           capture_output=True, text=True, timeout=120)
    finally:
        shutil.rmtree(d, ignore_errors=True)
    if p.returncode != 0:
        raise RuntimeError(f"layoutprobe exited {p.returncode}: {p.stderr[-600:]}")
    return json.loads(p.stdout)


#: Long unbroken tokens of every kind Needs you shows: task ids, branch and
#: file paths, URLs, shas, plan commands, code spans, JSON.
LONG = {
    "id": "tsk_" + "0123456789abcdef" * 4,
    "path": "/Users/someone/workspace/.worktrees/Silkworm--tsk_defd6d237f/tests/fixtures/trader_status_real_with_a_very_long_name.json",
    "url": "https://slack.com/archives/D0BH336V73L/p1798037691828809?thread_ts=1798037691.828809&cid=D0BH336V73L&extra=" + "x" * 60,
    "sha": "33a7cd8e2f4b6c1d9a0e7f3b5c2d8a6e4f1b9c7d" * 2,
    "branch": "silkworm/tsk_00962f1529-and-a-branch-name-that-goes-on-and-on-without-any-break-at-all",
    "code": "`approve_" + "tsk_00962f1529" * 6 + "`",
    "word": "MOMENTUM_UNIVERSE_" + "PIT_POINT_IN_TIME_" * 6,
}


def long_inbox(base: dict | None = None) -> dict:
    """An inbox answer whose every field Needs you draws carries a long
    unbroken token: each kind of card, in Decide, Do and FYI, a snoozed one,
    the operator's plan (with a run's output), and an alert row."""
    L = LONG
    def item(kind, section, n, **kw):
        tid = L["id"][:-2] + f"{n:02d}"
        it = {"kind": kind, "label": kind.title() + " " + L["word"][:30], "id": tid, "state": "awaiting_approval",
              "role": "implementor", "project": "silkworm_" + L["word"].lower(),
              "project_title": "Silkworm " + L["word"],
              "title": f"Land {L['branch']} at {L['sha']}", "line": f"{L['path']} {L['url']}",
              "actions": ["approve", "rework", "dismiss", "refile", "drop", "discuss"],
              "recommendation": {"action": "approve", "by": "operator", "why": f"tests pass on {L['sha']} {L['code']}"},
              "round": "", "thread": "D0:1.0", "at": 1798037928.4, "section": section, "counted": section != "fyi",
              "plain": {"what": f"Approve {L['id']} {L['code']}", "why": f"It changes {L['path']}",
                        "ignored": f"{L['url']} stays {L['word']}",
                        "steps": [f"Open {L['url']}", f"Run {L['code']}", f"Check {L['sha']}"], "pending": False}}
        it.update(kw)
        return it
    plan_id = "plan_" + "2166ec5881" * 5
    plan_item = {"kind": "plan", "label": "Ops plan", "id": plan_id, "section": "decide", "counted": True,
                 "thread": "D0:1.0", "at": 1798037928.4, "project": "__operator__", "project_title": "The operator",
                 "title": "plan", "actions": [], "entries": [{"n": 1, "command": "x"}]}
    ents = [{"n": i, "command": f"trader-env-set {L['word']} {L['path']}", "description": f"sets {L['code']}",
             "changes": f"{L['branch']} -> {L['sha']}", "used": False, "result": None} for i in (1, 2)]
    ents.append({"n": 3, "command": f"approve {L['id']}", "description": "", "changes": "", "used": True,
                 "result": {"state": "failed", "exit": 1, "tail": f"Traceback {L['path']}\n{L['url']}\n" + L["word"] * 3}})
    plan = {"id": plan_id, "thread": "D0:1.0", "at": 1798037928.4, "status": "waiting", "runnable": True,
            "running": False, "entries": ents, "expires_at": 4102444800}
    decide = [plan_item, item("approval", "decide", 1), item("stranded", "decide", 2, actions=["refile", "drop"]),
              item("decision", "decide", 3, id="health:" + L["word"].lower() + ":" + L["branch"], actions=["discuss"])]
    do = [item("question", "do", 4, state="needs_input", actions=["resolve", "rework", "dismiss"])]
    fyi = [item("landing", "fyi", 5, recommendation=None)]
    snoozed = [item("proposal", "decide", 6, snooze={"for": "change"})]
    secs = [{"name": "decide", "title": "Decide", "says": "Yes or no calls only you make", "items": decide},
            {"name": "do", "title": "Do", "says": "Steps only you can take", "items": do},
            {"name": "fyi", "title": "FYI", "says": "Waiting on something else", "items": fyi}]
    out = {"ok": True, "sections": secs, "groups": [], "count": 5, "fyi": 1, "snoozed": snoozed, "shelved": 2,
           "operator_thread": "D0:1.0", "__plan": plan,
           "__alerts": [{"sev": "warn", "kind": "spend", "id": "a1", "fp": "f", "icon": "$",
                         "title": f"Spend on {L['branch']} 6× usual", "sub": L["path"],
                         "act": {"cls": "ghost", "run": "spend", "arg": "", "label": "Spend"}}]}
    if base:
        for s, b in zip(secs, base.get("sections") or []):
            s["items"] = (b.get("items") or []) + s["items"]
    return out
