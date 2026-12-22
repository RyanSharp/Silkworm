"""A long thread opens fast: the transcript is parsed once and then read only
where it grew, the page is sent its newest turns, and earlier history comes as
the reader scrolls up to it.

Run by tests/run.py with every other tests/test_*.py; see tests/harness.py."""

from harness import *  # noqa: F401,F403

# The Mondays thread (C0BHXCFM9FA:1788047977.035029) was the case: a 204MB
# transcript of 26,540 lines -- 9,390 messages, 3,436 tool calls -- sent whole
# on every open (8.7MB of JSON, 2.1MB gzipped) and drawn whole (33,000
# elements, 125 images): 2.5s to first paint on the phone, up to 7s on the
# desktop layout. Measured again with `bin/dashshots --thread-perf KEY`.


def _turns(n, offset=0, stamp="2026-12-01T10:00:00Z"):
    """`n` turns as transcript lines: the owner's words, a tool call, its
    result, the reply -- four messages each -- with noise lines between that
    are no message (API request records), as a real transcript has."""
    out = []
    for i in range(offset, offset + n):
        out.append(json.dumps({"type": "user", "timestamp": stamp,
                               "message": {"content": [{"type": "text", "text": f"ask {i}"}]}}))
        out.append(json.dumps({"type": "api-request", "body": {"type": "user", "x": "y" * 50}},
                              separators=(",", ":")))
        out.append(json.dumps({"type": "assistant", "timestamp": stamp,
                               "message": {"content": [{"type": "tool_use", "id": f"t{i}",
                                                        "name": "Bash", "input": {"command": f"ls {i}"}}]}},
                              separators=(",", ":")))     # compact, as Claude Code writes them
        out.append(json.dumps({"type": "user", "timestamp": stamp,
                               "message": {"content": [{"type": "tool_result", "tool_use_id": f"t{i}",
                                                        "content": f"out {i}"}]}}))
        out.append(json.dumps({"type": "assistant", "timestamp": stamp,
                               "message": {"content": [{"type": "text", "text": f"done {i}"}]}}))
    return "".join(x + "\n" for x in out)


def _setup(text):
    import visualizer as V
    d = Path(tempfile.mkdtemp())
    proj = d / "projects"
    (proj / "-a").mkdir(parents=True)
    tp = proj / "-a" / "sid-long.jsonl"
    tp.write_text(text)
    saved = (V.PROJECTS_DIR, V.INDEX_RECHECK_S, V.SESSIONS_FILE, V.bot_call)
    V.PROJECTS_DIR, V.INDEX_RECHECK_S = proj, 0
    V._tcache.clear()

    def restore():
        V.PROJECTS_DIR, V.INDEX_RECHECK_S, V.SESSIONS_FILE, V.bot_call = saved
        V._tcache.clear()
    return V, d, tp, restore


def _asks(msgs):
    return [m["blocks"][0]["text"] for m in msgs if m["role"] == "user" and m["blocks"][0]["type"] == "text"]


def test_transcript_windows():
    print("\na long transcript is sent a window at a time: its newest turns, then those before")
    V, d, tp, restore = _setup(_turns(100))
    try:
        full = V.load_transcript("sid-long")["messages"]
        check("the whole read is every message, the noise lines skipped",
              len(full) == 400 and _asks(full)[:2] == ["ask 0", "ask 1"], len(full))
        t = V.load_transcript("sid-long", 0, tail=50)
        check("tail: the newest, from the start of a turn, numbered in the whole",
              t["total"] == 400 and t["start"] <= 350 and t["start"] % 4 == 0
              and t["messages"] == full[t["start"]:] and t["cursor"] == tp.stat().st_size,
              {k: t.get(k) for k in ("start", "total", "cursor")})
        got, start = list(t["messages"]), t["start"]
        pages = 0
        while start > 0:
            e = V.load_transcript("sid-long", before=start, limit=50)
            check(f"before={start}: the messages just before, from a turn's start" if pages == 0 else
                  "every earlier page is the messages just before, from a turn's start",
                  e["start"] < start and e["start"] % 4 == 0 and e["messages"] == full[e["start"]:start],
                  {k: e.get(k) for k in ("start", "total")}) if pages in (0, 1) else None
            got, start = e["messages"] + got, e["start"]
            pages += 1
            if pages > 20:
                break
        check("scrolling all the way up gives back the whole transcript, each message once",
              got == full and pages == 7, pages)
        none = V.load_transcript("sid-long", before=0, limit=50)
        check("before the first message there is nothing", none["messages"] == [] and none["start"] == 0)
        # A turn longer than four windows is cut, rather than sent whole.
        long_turn = json.dumps({"type": "user", "timestamp": "2026-12-01T10:00:00Z",
                                "message": {"content": [{"type": "text", "text": "big ask"}]}}) + "\n"
        for i in range(300):
            long_turn += json.dumps({"type": "assistant", "timestamp": "2026-12-01T10:00:00Z",
                                     "message": {"content": [{"type": "text", "text": f"step {i}"}]}}) + "\n"
        tp.write_text(long_turn)
        cut = V.load_transcript("sid-long", 0, tail=20)
        check("a turn longer than four windows is cut at the window, not sent whole",
              cut["total"] == 301 and cut["start"] == 281 and len(cut["messages"]) == 20,
              {k: cut.get(k) for k in ("start", "total")})
    finally:
        restore()


def test_transcript_cache_reads_only_appends():
    print("\nthe transcript is parsed once, then only what was appended is read")
    V, d, tp, restore = _setup(_turns(10))
    real = V._scan
    scans = []
    V._scan = lambda p, start, wakes=frozenset(): scans.append(start) or real(p, start, wakes)
    try:
        a = V.load_transcript("sid-long", 0, tail=8)
        b = V.load_transcript("sid-long", 0, tail=8)
        check("read twice, the file is parsed once", scans == [0] and a == b, scans)
        size = tp.stat().st_size
        with open(tp, "a") as f:
            f.write(_turns(1, offset=10))
        c = V.load_transcript("sid-long", a["cursor"])
        check("appended to, only the new bytes are read, and only they are sent",
              scans == [0, size] and _asks(c["messages"]) == ["ask 10"] and len(c["messages"]) == 4
              and not c["reset"], (scans, len(c["messages"])))
        check("and the message numbers carry on from the whole",
              V.load_transcript("sid-long", 0, tail=4)["start"] == 40)
        # Rewritten in place, as long or longer: no append, so read from the top.
        # Two reads of a growing transcript at once: the second waited on the
        # first, which read past the size the second would have seen.
        import threading
        before = V.load_transcript("sid-long", 0)
        rec = next(r for k, r in V._tcache.items() if k[0] == str(tp))
        rec["lock"].acquire()
        res = {}
        th = threading.Thread(target=lambda: res.update(r=V.load_transcript("sid-long", before["cursor"])))
        th.start()
        time.sleep(0.2)                       # waiting on the lock
        with open(tp, "a") as f:
            f.write(_turns(1, offset=11))
        got, off, _ = V._scan(tp, rec["offset"], frozenset())
        for src, m in got:                    # what the first read does, holding it
            rec["srcs"].append(src)
            rec["msgs"].append(m)
        rec.update(offset=off, sig=V._tail_sig(tp, off), mtime=tp.stat().st_mtime_ns)
        n = len(scans)
        rec["lock"].release()
        th.join(10)
        r2 = res.get("r") or {}
        check("a read that waited on another's is no reset, and parses nothing again",
              r2.get("reset") is False and _asks(r2.get("messages") or []) == ["ask 11"] and len(scans) == n,
              (r2.get("reset"), _asks(r2.get("messages") or []), scans[n:]))
        tp.write_text(_turns(12, offset=50))
        r = V.load_transcript("sid-long")
        check("a transcript rewritten in place is reread from the top, not added to",
              _asks(r["messages"])[:2] == ["ask 50", "ask 51"] and len(r["messages"]) == 48,
              _asks(r["messages"])[:3])
        tp.write_text(_turns(1, offset=90))
        s = V.load_transcript("sid-long", r.get("cursor") or 10_000)
        check("one replaced by a shorter file says reset and starts over",
              s["reset"] and _asks(s["messages"]) == ["ask 90"], (s["reset"], _asks(s["messages"])))
        # Kept: only the few most recently read.
        for i in range(V.TRANSCRIPT_CACHE_MAX + 2):
            p = tp.parent / f"sid-x{i}.jsonl"
            p.write_text(_turns(1))
            V.load_transcript(f"sid-x{i}")
        check("only the most recently read transcripts are kept",
              len(V._tcache) == V.TRANSCRIPT_CACHE_MAX, len(V._tcache))
    finally:
        V._scan = real
        restore()


def test_transcript_scan_is_bounded():
    import tracemalloc
    print("\na transcript of screenshots is read a block at a time, each line made a message at once")
    big = "A" * 1_000_000          # a base64 screenshot in a tool's result
    lines = ""
    for i in range(60):
        lines += json.dumps({"type": "user", "timestamp": "2026-12-01T10:00:00Z", "message": {"content": [
            {"type": "tool_result", "tool_use_id": f"t{i}",
             "content": [{"type": "text", "text": "shot"},
                         {"type": "image", "source": {"type": "base64", "data": big}}]}]}}) + "\n"
    V, d, tp, restore = _setup(lines)
    try:
        tracemalloc.start()
        got = V.load_transcript("sid-long")
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        check("every result read", len(got["messages"]) == 60
              and got["messages"][0]["blocks"][0]["text"].strip() == "shot")
        # Read whole, or its entries all held until made messages, it is
        # twice the file and more.
        check("its peak memory is a block and a few lines, not the 60MB file",
              peak < 40_000_000, f"{peak / 1e6:.1f}MB")
        src = (BASE / "visualizer.py").read_text()
        check("lines that can be no message are skipped before json.loads",
              "_MAYBE_MESSAGE.search(chunk, pos, nl)" in src)
    finally:
        restore()


def test_thread_read_takes_a_tail():
    import threading
    import http.client
    print("\nthe open thread's first read is its newest turns; the route serves earlier pages")
    V, d, tp, restore = _setup(_turns(100))
    sessions = {"D1:1.1": {"session_id": "sid-long", "title": "long", "updated": time.time(), "cwd": "/tmp"}}
    (d / "sessions.json").write_text(json.dumps(sessions))
    V.SESSIONS_FILE = d / "sessions.json"
    V.bot_call = lambda path, payload, timeout=1.0: {"ok": True, "running": False, "turns": []}
    try:
        a = V.load_thread("D1:1.1", "", 0, tail=40)
        check("a first read with tail is the newest turns",
              a["start"] > 0 and a["total"] == 400 and len(a["messages"]) <= 44 and a["cursor"] > 0
              and a["reset"] is True, {k: a.get(k) for k in ("start", "total", "reset")})
        b = V.load_thread("D1:1.1", "sid-long", a["cursor"], tail=40)
        check("a later poll is only what is new, whatever tail says",
              b["messages"] == [] and b["reset"] is False)
        srv = V.make_server("127.0.0.1", 0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        port = srv.server_address[1]

        def get(path):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request("GET", path)
            r = conn.getresponse()
            return json.loads(r.read())
        first = get("/api/session?key=D1%3A1.1&id=&from=0&tail=40")
        check("GET with tail sends the window, not the whole",
              first["start"] == a["start"] and first["messages"] == a["messages"])
        e = get(f"/api/session?key=D1%3A1.1&id=sid-long&before={first['start']}&limit=40")
        check("GET with before sends the page just before it",
              e["start"] < first["start"] and len(e["messages"]) == first["start"] - e["start"]
              and _asks(e["messages"])[-1] == "ask " + str(first["start"] // 4 - 1), _asks(e["messages"])[-2:])
        whole = get("/api/session?key=D1%3A1.1&id=&from=0")
        check("without tail, the whole transcript as before", len(whole["messages"]) == 400)
        srv.shutdown()
    finally:
        restore()


PAGING_DRIVER = r"""
// The page's own script against a stub DOM with geometry: every element under
// #tmsgs is 50px tall, the thread's scroller is 600px; the transcript is a
// fake of the server's windows (tail, before) over 700 messages.
const fs = require("fs");
const src = fs.readFileSync(process.argv[2], "utf8");
process.on("unhandledRejection", e => { console.error(e); process.exit(1); });
const ROW = 50, HEAD = 100;
let main;
function el(id) {
  const e = {id, textContent: "", value: "", title: "", className: "", style: {}, dataset: {},
    children: [], _inner: "", parent: null, _cls: new Set(),
    get innerHTML() { return this._inner + this.children.map(c => c.innerHTML).join(""); },
    set innerHTML(v) { this._inner = v; for (const c of this.children) c.parent = null; this.children.length = 0; },
    get isConnected() { let p = this; while (p.parent) p = p.parent; return p === byId("tmsgs") || p === main; },
    classList: {add(c) { e._cls.add(c); }, remove(c) { e._cls.delete(c); },
                toggle(c, on) { (on === undefined ? !e._cls.has(c) : on) ? e._cls.add(c) : e._cls.delete(c); },
                contains(c) { return e._cls.has(c); }},
    appendChild(c) { return this.insertBefore(c, null); },
    insertBefore(c, ref) {
      if (c.parent) c.parent.children.splice(c.parent.children.indexOf(c), 1);
      c.parent = this;
      const i = ref ? this.children.indexOf(ref) : -1;
      if (i < 0) this.children.push(c); else this.children.splice(i, 0, c);
      globalThis.__inserts = (globalThis.__inserts || 0) + (ref ? 1 : 0);
      return c;
    },
    remove() { if (this.parent) this.parent.children.splice(this.parent.children.indexOf(this), 1); this.parent = null; },
    addEventListener(k, f) { (this._on = this._on || {})[k] = f; },
    setAttribute() {}, insertAdjacentHTML(_, h) { this._inner += h; },
    focus() {}, scrollIntoView() {}, querySelector() { return null; }, querySelectorAll() { return []; },
    getBoundingClientRect() {
      const box = byId("tmsgs"), i = box.children.indexOf(this);
      if (this === main) return {top: 0, bottom: 600};
      if (i < 0) return {top: -1e6, bottom: -1e6};
      const top = HEAD + i * ROW - main.scrollTop;
      return {top, bottom: top + ROW};
    }};
  return e;
}
const els = {};
const byId = id => els[id] || (els[id] = el(id));
main = el("main");
main.scrollTop = 0; main.clientHeight = 600;
Object.defineProperty(main, "scrollHeight", {get: () => HEAD + byId("tmsgs").children.length * ROW});
globalThis.document = {getElementById: byId, createElement: () => el("new"), hidden: false,
  querySelector: q => (q === "main" ? main : null), querySelectorAll: () => [],
  addEventListener() {}, body: el("body")};
globalThis.window = {addEventListener() {}, location: {search: ""}};
globalThis.matchMedia = q => ({matches: false});
globalThis.setInterval = () => 0;
globalThis.setTimeout = () => 0;
globalThis.requestAnimationFrame = f => 0;
// The transcript: 175 turns of four messages -- the owner, a call, its
// result, the reply -- numbered from the top, as the server numbers them.
const ALL = [];
for (let t = 0; t < 175; t++) {
  ALL.push({role: "user", ts: "2026-12-01T10:00:00Z", blocks: [{type: "text", text: "ask " + t}]});
  ALL.push({role: "assistant", ts: "2026-12-01T10:00:01Z", blocks: [{type: "tool", name: "Bash", id: "c" + t, arg: "ls", input: "{}"}]});
  ALL.push({role: "user", ts: "2026-12-01T10:00:02Z", blocks: [{type: "tool_result", for: "c" + t, text: "out"}]});
  ALL.push({role: "assistant", ts: "2026-12-01T10:00:03Z", blocks: [{type: "text", text: "done " + t}]});
}
const turnStart = i => i === 0 || (ALL[i].role === "user" && ALL[i].blocks[0].type === "text");
const snap = i => { i = Math.max(0, i); while (i > 0 && !turnStart(i)) i--; return i; };
const sessions = [{key: "A:1", title: "long", kind: "thread", session_id: "s1", updated: 1,
                   turns: 175, cost: 0, resume_cmd: "x", slack_link: "y"}];
const reads = [];
let size = ALL.length, hold = null, failNext = false;
globalThis.fetch = async (url) => {
  let out = {ok: true};
  if (url.startsWith("/api/session?")) {
    reads.push(url);
    const q = new URLSearchParams(url.split("?")[1]);
    if (q.get("key") === "B:2" && !q.has("before")) {
      out = {session_id: "s2", messages: [{role: "user", ts: "2026-12-01T12:00:00Z",
             blocks: [{type: "text", text: "the other thread"}]}], start: 0, total: 1, cursor: 1,
             reset: false, live: {ok: true, running: false, turns: []}};
    } else if (q.has("before")) {
      if (hold) await hold;
      if (failNext) { failNext = false; return {status: 500, ok: false, headers: {get: () => null},
                                                json: async () => ({error: "boom"})}; }
      const b = +q.get("before"), s = snap(b - +q.get("limit"));
      out = {session_id: "s1", messages: ALL.slice(s, b), start: s, total: size};
    } else {
      const from = +q.get("from");
      const start = from === 0 ? (q.has("tail") ? snap(size - +q.get("tail")) : 0) : from;
      out = {session_id: "s1", messages: ALL.slice(start, size), start, total: size, cursor: size,
             reset: false, live: {ok: true, running: false, turns: []}};
    }
  } else if (url.startsWith("/api/sessions")) out = {bot_online: true, sessions, slack: {}};
  else if (url.startsWith("/api/artifacts")) out = [];
  else if (url.startsWith("/api/stats"))
    out = {total_cost: 1.5, cache_rate: 91, threads: 7, days: [{date: "2026-12-01", cache_read: 5, fresh_in: 2, out: 1}], models: []};
  return {status: 200, ok: true, headers: {get: () => null}, json: async () => out};
};
(0, eval)(src + `;globalThis.__c = {loadList, loadTranscript, loadEarlier, getT: () => tview,
  setActive(k) { active = lastSessions.find(s => s.key === k); }, ids: () => [...chatEls.keys()],
  open: id => toggleTools(id), isOpen: id => chatOpen.has(id)};`);
const tick = async n => { for (let i = 0; i < (n || 8); i++) await new Promise(r => setImmediate(r)); };
const scrolled = top => { main.scrollTop = top; main._on.scroll(); };
const box = byId("tmsgs");
const asks = () => box.children.filter(c => c._cls.has("cbubble") && /ask \d+/.test(c.innerHTML))
                           .map(c => +/ask (\d+)/.exec(c.innerHTML)[1]);
(async () => {
  const C = globalThis.__c, out = {};
  await C.loadList();
  C.setActive("A:1");
  await C.loadTranscript(true);
  const t = C.getT();
  out.first = {read: reads[0], start: t.start, held: t.msgs.length, items: box.children.length,
               ids: C.ids().slice(0, 3), button: byId("tearlier").innerHTML, asks: asks().slice(0, 2),
               atEnd: main.scrollTop + main.clientHeight >= main.scrollHeight - 1};
  // A tools line opened, then earlier history put above it: it stays open.
  const lastTools = C.ids().filter(k => box.children.find(c => c._cls.has("ctools"))).pop();
  const toolsId = [...C.ids()].reverse().find(k => k.endsWith(".0") && +k.split(".")[0] % 4 === 1);
  C.open(toolsId);
  // The reader scrolls up, to a message 200px from the top of the thread's box.
  const firstEl = box.children[0];
  scrolled(HEAD + 4 * ROW);                 // within EARLIER_AT of the top
  const anchorEl = box.children[4], anchorTop = anchorEl.getBoundingClientRect().top;
  await tick();
  const risen = box.children.slice(0, box.children.indexOf(firstEl)).filter(c => c._cls.has("enter")).length;
  out.second = {read: reads[reads.length - 1], start: t.start, held: t.msgs.length, risen,
                items: box.children.length, firstKept: box.children.includes(firstEl),
                firstMovedDown: box.children.indexOf(firstEl) > 0, inserted: globalThis.__inserts || 0,
                anchorTop: anchorEl.getBoundingClientRect().top, anchorWas: anchorTop,
                toolsStillOpen: C.isOpen(toolsId), button: byId("tearlier").innerHTML};
  // A read that fails: the button stays; scrolling does not ask again at once.
  failNext = true;
  scrolled(10); await tick();
  const failedReads = reads.length, failedStart = t.start;
  scrolled(9); await tick(); scrolled(8); await tick();
  out.failed = {again: reads.length - failedReads, start: t.start, kept: failedStart,
                button: byId("tearlier").innerHTML};
  t.earlierFailed = 0;                      // a while later
  // A poll while a page is on its way: new messages at the end; the page
  // lands after, above, and nothing is lost or doubled.
  let release; hold = new Promise(r => { release = r; });
  scrolled(10);
  const busyButton = byId("tearlier").innerHTML;
  ALL.push({role: "user", ts: "2026-12-01T11:00:00Z", blocks: [{type: "text", text: "ask 175"}]});
  size = ALL.length;
  await C.loadTranscript(false);
  release(); hold = null;
  await tick();
  out.third = {busyButton, start: t.start, last: asks().slice(-1)[0], held: t.msgs.length};
  // All the way up.
  for (let i = 0; i < 20 && t.start > 0; i++) { scrolled(5); await tick(); }
  const a = asks();
  out.all = {start: t.start, held: t.msgs.length, total: ALL.length, n: a.length,
             unique: new Set(a).size, inOrder: a.every((x, i) => i === 0 || x === a[i - 1] + 1),
             button: byId("tearlier").innerHTML, ids: new Set(C.ids()).size === C.ids().length,
             reads: reads.filter(r => r.includes("before=")).length};
  // Another thread opened mid-read: the page that lands late is dropped.
  sessions.push({key: "B:2", title: "other", kind: "thread", session_id: "s2", updated: 2, turns: 1,
                 cost: 0, resume_cmd: "x", slack_link: "y"});
  await C.loadList();
  C.setActive("A:1");
  await C.loadTranscript(true);
  hold = new Promise(r => { release = r; });
  scrolled(5);
  const before = C.getT();
  C.setActive("B:2");
  await C.loadTranscript(true);
  release(); hold = null;
  await tick();
  out.superseded = {oldStart: before.start, newKey: C.getT().key, newStart: C.getT().start,
                    held: C.getT().msgs.length, drawn: box.children.length,
                    shows: box.innerHTML.includes("the other thread"), leaked: /ask \d+/.test(box.innerHTML),
                    button: byId("tearlier").innerHTML};
  console.log(JSON.stringify(out));
})();
"""


def test_page_loads_earlier_history_on_scroll_up():
    import re
    import shutil
    import subprocess
    print("\nthe page draws a long thread's newest turns, and earlier ones as it is scrolled up")
    import visualizer as V
    node = shutil.which("node")
    if not node:
        node_missing("cannot run the page's paging")
        return
    js = re.search(r"<script>(.*?)</script>", V.PAGE, re.S).group(1)
    d = Path(tempfile.mkdtemp())
    (d / "dash.js").write_text(js)
    (d / "drive.js").write_text(PAGING_DRIVER)
    p = subprocess.run([node, str(d / "drive.js"), str(d / "dash.js")], capture_output=True, text=True,
                       timeout=60)
    if p.returncode != 0:
        check("the paging scenes run", False, (p.stderr or p.stdout).strip()[-800:])
        return
    o = json.loads(p.stdout)
    f = o["first"]
    check("the first read asks for the newest turns only",
          f["read"].endswith("&from=0&tail=" + str(V.TRANSCRIPT_PAGE)), f["read"])
    check("and holds only them: from a turn's start, numbered in the whole",
          f["start"] > 0 and f["start"] % 4 == 0 and f["held"] == 700 - f["start"] and f["asks"][0] == f["start"] // 4,
          f)
    check("item ids are the messages' numbers in the whole transcript",
          all(int(i.split(".")[0]) >= f["start"] for i in f["ids"]) and f["ids"][0].startswith(str(f["start"]) + "."),
          f["ids"])
    check("a button above says earlier messages wait, and how many",
          "Load earlier messages (" + str(f["start"]) + " more)" in f["button"], f["button"])
    check("it opens at the end", f["atEnd"])
    s = o["second"]
    check("scrolled near the top, the page before is read",
          "&before=" + str(f["start"]) + "&limit=" in s["read"] and s["start"] < f["start"]
          and s["held"] == 700 - s["start"], s)
    check("and put above what was there: the same elements, moved down, nothing redrawn",
          s["firstKept"] and s["firstMovedDown"] and s["inserted"] > 0 and s["items"] > f["items"], s)
    check("the message being read stays where it was on the screen",
          abs(s["anchorTop"] - s["anchorWas"]) < 1, (s["anchorWas"], s["anchorTop"]))
    check("an opened tools line stays open", s["toolsStillOpen"])
    check("earlier history put above does not rise in, as a new message does", s["risen"] == 0, s["risen"])
    fl = o["failed"]
    check("a page that fails to load: the button stays, and scrolling does not ask again at once",
          fl["again"] == 0 and fl["start"] == fl["kept"] and "Load earlier messages" in fl["button"], fl)
    t = o["third"]
    check("while a page loads the button says so", "Loading earlier messages" in t["busyButton"], t["busyButton"])
    check("a poll meanwhile appends; the page lands above; both kept",
          t["last"] == 175 and t["held"] == 701 - t["start"], t)
    a = o["all"]
    check("scrolled all the way up, every message is there once, in order",
          a["start"] == 0 and a["held"] == a["total"] and a["n"] == 176 and a["unique"] == 176 and a["inOrder"], a)
    check("then the button goes, and no id is drawn twice", a["button"] == "" and a["ids"], a)
    sup = o["superseded"]
    check("a page landing after another thread opened is dropped: the open thread shows only its own",
          sup["newKey"] == "B:2" and sup["held"] == 1 and sup["shows"] and not sup["leaked"]
          and sup["drawn"] == 1 and sup["button"] == "", sup)
    src = V.PAGE
    check("the server's page and the page's agree", "const CHAT_PAGE = " + str(V.TRANSCRIPT_PAGE) + ";" in src)


def test_long_transcripts_are_parsed_ahead():
    print("\nthe long transcripts of the threads last active are parsed ahead, in the background")
    V, d, tp, restore = _setup(_turns(40))
    small = tp.parent / "sid-small.jsonl"
    small.write_text(_turns(1))
    saved = V.WARM_MIN_BYTES, V.WARM_EVERY_S
    V.WARM_EVERY_S = 0
    try:
        V.WARM_MIN_BYTES = tp.stat().st_size
        entries = {"A:1": {"session_id": "sid-long", "updated": 2},
                   "B:2": {"session_id": "sid-small", "updated": 3},
                   "C:3": {"session_id": "sid-gone", "updated": 4},
                   "D:4": {"session_id": "sid-long", "updated": 5, "hidden": True}}
        started = V.warm_transcripts(entries)
        for _ in range(200):
            if V._warming.acquire(blocking=False):
                V._warming.release()
                break
            time.sleep(0.01)
        keys = [Path(k[0]).name for k in V._tcache]
        check("the long one is parsed ahead; the short one, and one with no transcript, are not",
              started and keys == ["sid-long.jsonl"], keys)
        check("parsed already, it is not started again", V.warm_transcripts(entries) is False)
        real = V._scan
        scans = []
        V._scan = lambda p, start, wakes=frozenset(): scans.append(start) or real(p, start, wakes)
        try:
            got = V.load_transcript("sid-long", 0, thread="A:1", tail=20)
        finally:
            V._scan = real
        check("and opening its thread reads nothing more", scans == [] and got["total"] == 160, scans)
        src = (BASE / "visualizer.py").read_text()
        ls = src[src.index("def load_sessions"):src.index("def load_sessions") + 1500]
        check("the thread list starts it", "warm_transcripts(entries)" in ls)
        V.WARM_EVERY_S, V._warm_at[0] = 60, 0
        V._tcache.clear()
        first, again = V.warm_transcripts(entries), V.warm_transcripts(entries)
        check("looked at once a while, not on every poll", first and again is False)
        for _ in range(200):
            if V._warming.acquire(blocking=False):
                V._warming.release()
                break
            time.sleep(0.01)
        V.WARM_EVERY_S = 0
        # More long ones than the cache keeps: the first few are parsed, once.
        V._tcache.clear()
        many = {}
        for i in range(6):
            (tp.parent / f"sid-big{i}.jsonl").write_text(_turns(40, offset=i))
            many[f"K:{i}"] = {"session_id": f"sid-big{i}", "updated": 100 - i}
        scans = []
        V._scan = lambda p, start, wakes=frozenset(): scans.append(Path(p).name) or real(p, start, wakes)
        try:
            for _ in range(5):
                V.warm_transcripts(many)
                for _ in range(200):
                    if V._warming.acquire(blocking=False):
                        V._warming.release()
                        break
                    time.sleep(0.01)
        finally:
            V._scan = real
        check("with more long ones than it keeps, the newest few are parsed once and stay",
              sorted(scans) == [f"sid-big{i}.jsonl" for i in range(V.TRANSCRIPT_CACHE_MAX - 1)], scans)
    finally:
        V.WARM_MIN_BYTES, V.WARM_EVERY_S = saved
        restore()
