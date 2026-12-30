"""The Trader view's Research tab: trader's research catalog and study docs.

trader's scripts/research_catalog.py writes data/research/catalog.json for the
dashboard, and its study write-ups live in docs/. trader_research.py reads
them (read-only, cached on the file, the last good kept on failure) and the
page draws them. The fixture is the real thing: tests/fixtures/trader_research
is a copy of trader's catalog.json and study docs as trader wrote them.
"""
import re

from harness import *  # noqa: F401,F403

RESEARCH = BASE / "tests" / "fixtures" / "trader_research"


def _research_root() -> Path:
    """A scratch trader checkout holding the fixture's catalog and docs."""
    root = Path(tempfile.mkdtemp()) / "trader"
    shutil.copytree(RESEARCH, root)
    return root


def _png() -> bytes:
    import zlib
    import struct
    raw = b"\x00\xff\x00\x00"
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def test_research_reader():
    import trader_research as R
    print("\ntrader_research reads trader's catalog and study docs, and nothing else")
    real = json.loads((RESEARCH / "data" / "research" / "catalog.json").read_text())
    root = _research_root()
    now = [1000.0]
    clock = lambda: now[0]
    R.reset()
    try:
        a = R.library(str(root), clock)
        lib = a.get("catalog") or {}
        check("the library answers every entry the catalog has", a["ok"] and len(lib["entries"]) == len(real["entries"]) == 60,
              a.get("error"))
        check("...with the catalog's own top-level facts",
              lib.get("generated_at") == real["generated_at"] and lib.get("halt_pct") == 0.40
              and lib.get("metric_keys") == real["metric_keys"])
        curves = [k for e in lib["entries"] for c in ("strategy", "comparator")
                  for k in R.CURVE_ARRAYS if (e.get("series") or {}).get(c) and k in e["series"][c]]
        check("...but not its curves (the list and the map need none)", not curves, curves[:3])
        check("...so it is a fraction of the file",
              len(json.dumps(lib)) < len(json.dumps(real)) / 3, (len(json.dumps(lib)), len(json.dumps(real))))
        lb = next(e for e in lib["entries"] if e["id"] == "LIVE-BOOK")
        check("a curve's description and point count are kept",
              lb["series"]["strategy"]["label"] == real["entries"][0]["series"]["strategy"]["label"]
              and lb["series"]["strategy"]["points"] == len(real["entries"][0]["series"]["strategy"]["dates"])
              and lb["series"]["live"]["computed"] == real["entries"][0]["series"]["live"]["computed"])
        e = R.entry(str(root), "LIVE-BOOK", clock)
        check("one entry comes whole, curves included",
              e["ok"] and e["entry"] == real["entries"][0] and not e["stale"])
        check("an unknown entry says so", R.entry(str(root), "NOPE", clock) == {
            "ok": False, "error": "no entry 'NOPE' in data/research/catalog.json"})

        # The reports: trader's dated docs, newest first, results before their
        # pre-registration; nothing undated in docs/.
        (root / "docs" / "CLAUDE_notes.md").write_text("# not a study\n")
        (root / "docs" / "ml_console.md").write_text("# a design note, undated\n")
        (root / "docs" / "notes_2026-12-28.txt").write_text("not markdown\n")
        (root / "docs" / "linked_2026-12-29.md").symlink_to(root / "docs" / "CLAUDE_notes.md")
        reps = a["reports"] if False else R.reports(root)
        names = [r["name"] for r in reps]
        check("the reports are the study docs, each one", sorted(names) == sorted(
            p.name for p in (RESEARCH / "docs").glob("*.md")) and len(names) == 12, names)
        # A new study listed by its dated name alone -- no code change.
        new = root / "docs" / "halt_levers_ibkr_2026-12-28.md"
        new.write_text("# Halt levers under IBKR costs\n")
        (root / "docs" / "halt_levers_ibkr_prereg_2026-12-28.md").write_text("# Pre-registration\n")
        later = R.reports(root)
        check("a new dated study doc and its pre-registration appear without a code change",
              [r["name"] for r in later][:2] == ["halt_levers_ibkr_2026-12-28.md", "halt_levers_ibkr_prereg_2026-12-28.md"]
              and later[0]["title"] == "Halt levers under IBKR costs" and later[1]["kind"] == "pre-registration"
              and R.report(str(root), "halt_levers_ibkr_2026-12-28.md")["ok"], [r["name"] for r in later][:3])
        new.unlink(); (root / "docs" / "halt_levers_ibkr_prereg_2026-12-28.md").unlink()
        check("newest first", [r["date"] for r in reps] == sorted((r["date"] for r in reps), reverse=True))
        check("on one date the results come before their pre-registration",
              names.index("book_volscale_2026-11-27.md") < names.index("book_volscale_prereg_2026-11-27.md")
              and next(r for r in reps if r["name"] == "eap_8k_2026-11-27_prereg.md")["kind"] == "pre-registration")
        check("each with its own title, from its first heading",
              reps[0] == {"name": "research_digest_2026-11-29.md", "date": "2026-11-29", "kind": "study",
                          "title": "Trader research digest: what we run, what we tried, what we learned (2026-11-29)",
                          "bytes": (RESEARCH / "docs" / "research_digest_2026-11-29.md").stat().st_size}, reps[0])
        r = R.report(str(root), "research_digest_2026-11-29.md")
        check("a report is its markdown, and the pictures it names",
              r["ok"] and r["text"] == (RESEARCH / "docs" / "research_digest_2026-11-29.md").read_text()
              and r["images"] == [f"research_digest_2026-11-29/{n}.png" for n in ("drawdown", "equity", "scatter", "sleeve_halt")])
        for bad in ("../data/research/catalog.json", "CLAUDE_notes.md", "/etc/passwd", ".hidden.md",
                    "ml_console.md", "linked_2026-12-29.md", "notes_2026-12-28.txt", "",
                    "docs/research_digest_2026-11-29.md"):
            if R.report(str(root), bad)["ok"]:
                check(f"only listed docs are read ({bad!r})", False)
                break
        else:
            check("only a listed doc is read: no path, no other file", True)

        # Pictures: only one a listed doc names, inside docs/, of a picture type.
        pics = root / "docs" / "research_digest_2026-11-29"
        pics.mkdir()
        (pics / "equity.png").write_bytes(_png())
        (pics / "scatter.svg").write_text("<svg onload='alert(1)'/>")
        (pics / "other.png").write_bytes(_png())
        got = R.asset(str(root), "research_digest_2026-11-29.md", "research_digest_2026-11-29/equity.png")
        check("a picture the doc names is served as what it is", got == (_png(), "image/png"))
        saved_max = R.MAX_REPORT_BYTES
        R.MAX_REPORT_BYTES = 1000
        try:
            check("a doc too large to send is not read for its pictures either",
                  R.asset(str(root), "research_digest_2026-11-29.md", "research_digest_2026-11-29/equity.png") is None)
        finally:
            R.MAX_REPORT_BYTES = saved_max
        doc = root / "docs" / "research_digest_2026-11-29.md"
        doc.write_text(doc.read_text() + "\n![x](research_digest_2026-11-29/scatter.svg)\n![y](../data/research/catalog.json)\n")
        refused = [p for p in ("research_digest_2026-11-29/other.png", "research_digest_2026-11-29/scatter.svg",
                               "../data/research/catalog.json", "/etc/hosts")
                   if R.asset(str(root), "research_digest_2026-11-29.md", p) is not None]
        check("...and nothing else: not an unnamed picture, an SVG, or a path out of docs/", not refused, refused)
        check("a picture is only served for a listed doc",
              R.asset(str(root), "CLAUDE_notes.md", "research_digest_2026-11-29/equity.png") is None)
        (root / "docs" / "outside").symlink_to(root / "data")
        doc.write_text(doc.read_text() + "\n![z](outside/research/x.png)\n")
        (root / "data" / "research" / "x.png").write_bytes(_png())
        check("a link out of docs/ is not followed",
              R.asset(str(root), "research_digest_2026-11-29.md", "outside/research/x.png") is None)

        # The cache: one stat when nothing changed, a re-read when the file does.
        reads = []
        saved = R._read_catalog
        R._read_catalog = lambda rt: (reads.append(rt), saved(rt))[1]
        try:
            for _ in range(3):
                R.library(str(root), clock)
                R.entry(str(root), "MOM-SLEEVE", clock)
            check("an unchanged catalog is not read again", reads == [])
            cat = root / "data" / "research" / "catalog.json"
            good_text = cat.read_text()
            cat.write_text("{not json")
            now[0] = 2000.0
            b = R.library(str(root), clock)
            check("a catalog that changes is read again", len(reads) == 1)
            check("a broken catalog says why, and keeps the last good one and its age",
                  not b["ok"] and "is not valid JSON" in b["error"] and b["last_good"] == lib
                  and b["last_good_at"] == 1000.0 and len(b["reports"]) == 12, b.get("error"))
            st = R.entry(str(root), "MOM-SLEEVE", clock)
            check("...and a strategy page still opens, marked stale", st["ok"] and st["stale"])
            cat.write_text(json.dumps({"schema_version": 2, "entries": []}))
            check("a schema it doesn't know is refused by name",
                  R.library(str(root), clock)["error"] == "data/research/catalog.json is schema_version 2; this page reads 1")
            cat.write_text(json.dumps({"schema_version": 1, "entries": [{"id": "A"}, {"name": "no id"}, 3]}))
            c = R.library(str(root), clock)
            check("entries it cannot key are left out and counted",
                  c["ok"] and [e["id"] for e in c["catalog"]["entries"]] == ["A"]
                  and c["catalog"]["unreadable_entries"] == 2)
            cat.unlink()
            d = R.library(str(root), clock)
            check("no catalog says where it should be and what builds it",
                  not d["ok"] and "data/research/catalog.json is not in" in d["error"]
                  and "scripts/research_catalog.py" in d["error"])
            cat.write_text(good_text)
            check("and it recovers when the file is back", R.library(str(root), clock)["ok"])
        finally:
            R._read_catalog = saved
        R.reset()
        none = R.library("", clock)
        check("no trader project says so", not none["ok"] and "projects.json" in none["error"]
              and none["last_good"] is None)
        check("...for a page and a report too", not R.entry("", "X", clock)["ok"] and not R.report("", "x.md")["ok"]
              and R.asset("", "x.md", "a.png") is None)
    finally:
        R.reset()
    src = (BASE / "trader_research.py").read_text()
    tree = ast.parse(src)
    imported = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))
                for a in (n.names if isinstance(n, ast.Import) else [ast.alias(n.module or "")])}
    check("it imports the standard library only -- no trader code",
          imported <= {"__future__", "json", "re", "threading", "pathlib"}, imported)
    writes = [n for n in ast.walk(tree) if isinstance(n, ast.Attribute)
              and n.attr in ("write_text", "write_bytes", "unlink", "rename", "replace", "mkdir", "touch")]
    check("...and writes, moves or deletes nothing", not writes and "subprocess" not in src
          and '"w"' not in src and "'w'" not in src)


def test_research_routes():
    import threading as _th
    import urllib.request as _u
    import urllib.error as _ue
    sys.argv = ["x"]
    import visualizer as V
    import trader_research as R
    print("\n/api/trader/research, /api/trader/report and /api/trader/asset only read")
    root = _research_root()
    pics = root / "docs" / "research_digest_2026-11-29"
    pics.mkdir()
    (pics / "equity.png").write_bytes(_png())
    saved = V.trader_cwd
    V.trader_cwd = lambda: str(root)
    R.reset()
    srv = V.make_server("127.0.0.1", 0)
    _th.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def get(path, headers=None):
        req = _u.Request(base + path, headers=headers or {})
        try:
            with _u.urlopen(req, timeout=10) as r:
                return r.status, dict(r.headers), r.read()
        except _ue.HTTPError as e:
            return e.code, dict(e.headers), e.read()
    try:
        st, h, body = get("/api/trader/research")
        lib = json.loads(body)
        check("GET /api/trader/research is the library, with an ETag",
              st == 200 and lib["ok"] and len(lib["catalog"]["entries"]) == 60 and len(lib["reports"]) == 12 and h.get("ETag"))
        st2, _, _ = get("/api/trader/research", {"If-None-Match": h["ETag"]})
        check("asked again with that ETag it is a 304", st2 == 304, st2)
        st, _, body = get("/api/trader/research?entry=MOM-SLEEVE")
        e = json.loads(body)
        check("?entry= is one entry with its curves", st == 200 and e["ok"] and e["entry"]["id"] == "MOM-SLEEVE"
              and len(e["entry"]["series"]["strategy"]["growth"]) > 100)
        st, _, body = get("/api/trader/report?name=eap_8k_2026-11-27.md")
        check("/api/trader/report is a study doc", st == 200 and json.loads(body)["text"].startswith("# "))
        st, _, body = get("/api/trader/report?name=..%2FCLAUDE.md")
        check("...and only a listed one", st == 200 and not json.loads(body)["ok"])
        st, h, body = get("/api/trader/asset?name=research_digest_2026-11-29.md&path=research_digest_2026-11-29%2Fequity.png")
        check("/api/trader/asset serves a picture a doc names, as an image, nosniff",
              st == 200 and body == _png() and h.get("Content-Type") == "image/png"
              and h.get("X-Content-Type-Options") == "nosniff")
        st, _, _ = get("/api/trader/asset?name=research_digest_2026-11-29.md&path=..%2Fdata%2Fresearch%2Fcatalog.json")
        check("...and 404s anything else", st == 404, st)
        for path in ("/api/trader/research", "/api/trader/report", "/api/trader/asset"):
            req = _u.Request(base + path, data=b"{}", method="POST", headers={"Content-Type": "application/json"})
            try:
                _u.urlopen(req, timeout=10)
                code = 200
            except _ue.HTTPError as err:
                code = err.code
            if code != 404:
                check(f"there is no POST {path}", False, code)
                break
        else:
            check("none of them takes a POST", True)
    finally:
        srv.shutdown()
        V.trader_cwd = saved
        R.reset()
    tree = ast.parse((BASE / "visualizer.py").read_text())
    post = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "do_POST")
    # One trader route only, the Settings card's (tests/test_trader_settings.py).
    src_ = ast.unparse(post)
    rest = (src_.replace("url.path == '/api/trader/settings'", "").replace("self._trader_settings(payload)", "")
            .replace("url.path == '/api/trader/ml'", "").replace("self._trader_ml(payload)", ""))
    check("do_POST still names no trader route but the Settings card's and the ML console's",
          src_.count("'/api/trader/settings'") == 1 and src_.count("'/api/trader/ml'") == 1 and "trader" not in rest)


RESEARCH_DRIVER = r"""
// Draws the Research tab with the page's own functions, from trader's real
// catalog and study docs, against a stub DOM -- and records every request.
const fs = require("fs");
const src = fs.readFileSync(process.argv[2], "utf8");
const root = process.argv[3];
const cat = JSON.parse(fs.readFileSync(root + "/data/research/catalog.json", "utf8"));
const docs = fs.readdirSync(root + "/docs").filter(n => n.endsWith(".md")).sort();
process.on("unhandledRejection", e => { console.error(e); process.exit(1); });
function el(id) {
  return {id, textContent: "", value: "", innerHTML: "", style: {}, dataset: {}, children: [], className: "",
    attrs: {}, setAttribute(k, v) { this.attrs[k] = v; }, getAttribute(k) { return this.attrs[k]; },
    classList: {add() {}, remove() {}, toggle() {}, contains() { return false; }},
    appendChild(c) { return c; }, addEventListener(k, f) { (this.on = this.on || {})[k] = f; },
    querySelector() { return null; }, querySelectorAll() { return []; }, focus() {}};
}
const els = {};
const byId = id => els[id] || (els[id] = el(id));
globalThis.document = {getElementById: byId, createElement: () => el("new"), hidden: false,
  querySelector: () => null, querySelectorAll: () => [], addEventListener() {}, body: el("body")};
globalThis.window = {addEventListener() {}, location: {search: ""}, innerWidth: +process.argv[4]};
globalThis.setInterval = () => 0;
globalThis.setTimeout = () => 0;
const slim = e => { const c = JSON.parse(JSON.stringify(e));
  for (const k of ["strategy", "comparator"]) if (c.series && c.series[k]) for (const a of ["dates", "growth", "drawdown", "rolling_sharpe_1y"]) delete c.series[k][a];
  return c; };
const reports = docs.map(n => ({name: n, title: n, date: (n.match(/\d{4}-\d{2}-\d{2}/) || [""])[0],
  kind: n.includes("prereg") ? "pre-registration" : "study"})).sort((a, b) => b.date.localeCompare(a.date));
const library = {ok: true, catalog: Object.assign({}, cat, {entries: cat.entries.map(slim)}), reports};
const asked = [];
let failLibrary = false;
globalThis.fetch = async (url, opts) => {
  asked.push({url, method: (opts && opts.method) || "GET", body: !!(opts && opts.body)});
  let out = {ok: true};
  if (url === "/api/trader/research") out = failLibrary ? {ok: false, error: "data/research/catalog.json is not valid JSON"} : library;
  else if (url.startsWith("/api/trader/research?entry=")) {
    const id = decodeURIComponent(url.split("=")[1]);
    const e = cat.entries.find(x => x.id === id);
    out = e ? {ok: true, entry: e} : {ok: false, error: "no entry " + id};
  } else if (url.startsWith("/api/trader/report?name=")) {
    const n = decodeURIComponent(url.split("=")[1]);
    out = docs.includes(n) ? {ok: true, name: n, date: "2026-11-29", kind: "study", text: fs.readFileSync(root + "/docs/" + n, "utf8")} : {ok: false, error: "not a study doc"};
  } else if (url === "/api/trader") out = {ok: false, error: "status not asked for here"};
  else if (url.startsWith("/api/sessions")) out = {sessions: [], slack: {}};
  else if (url.startsWith("/api/stats")) out = {total_cost: 0, cache_rate: null, threads: 0, days: [], models: []};
  return {status: 200, headers: {get: () => null}, json: async () => out};
};
(0, eval)(src + `;globalThis.__t = {rsHtml, rsLibraryPage, rsRows, rsEntryPage, rsComparePage, rsMapPage,
  rsReportsPage, rsReportPage, rsMd, rsClick, rsInput, rsToggleCmp, rsMatches, traderHtml, openLink, trTab,
  traderIsOpen, deskQuery, refreshResearch, RS_VERDICTS};
  globalThis.__set = o => { if ("answer" in o) rsAnswer = o.answer; if ("tab" in o) traderTab = o.tab;
    if ("cmp" in o) rsCmp = o.cmp; if ("entries" in o) Object.assign(rsEntries, o.entries);
    if ("view" in o) rsView = o.view; if ("filter" in o) rsFilter = o.filter; if ("reports" in o) Object.assign(rsReports, o.reports); };
  globalThis.__get = () => ({view: rsView, cmp: rsCmp, filter: rsFilter, entries: Object.keys(rsEntries).filter(k => rsEntries[k]), tab: traderTab});`);
const T = globalThis.__t, set = globalThis.__set, tick = () => new Promise(r => setImmediate(r));
(async () => {
  const out = {};
  set({answer: library, tab: "research"});
  out.library = T.rsLibraryPage();
  out.byTab = T.traderHtml({ok: true, doc: {v: 1, sections: {}}}, 0, "research");
  const rows = f => { set({filter: f}); return T.rsRows(); };
  out.momentum = rows({family: "momentum", verdict: "", q: ""});
  out.failed = rows({family: "", verdict: "fail", q: ""});
  out.search = rows({family: "", verdict: "", q: "overnight spy"});
  out.nothing = rows({family: "", verdict: "", q: "zzzz-no-such-idea"});
  set({filter: {family: "", verdict: "", q: ""}});
  out.matchCounts = {momentum: cat.entries.filter(e => e.family === "momentum").length,
    fail: cat.entries.filter(e => e.status === "fail").length,
    overnight: cat.entries.filter(e => T.rsMatches(e, {q: "overnight spy"})).length};
  // Every strategy's own page, before and after its curves arrive.
  out.pagesLoading = {}; out.pages = {};
  for (const e of cat.entries) out.pagesLoading[e.id] = T.rsEntryPage(e.id);
  set({entries: Object.fromEntries(cat.entries.map(e => [e.id, {ok: true, entry: e}]))});
  for (const e of cat.entries) out.pages[e.id] = T.rsEntryPage(e.id);
  out.unknownPage = T.rsEntryPage("NO-SUCH");
  set({cmp: [{id: "LIVE-BOOK", slot: 1}, {id: "M1-RISKADJ", slot: 2}, {id: "Q-P2B", slot: 3}, {id: "T1-C1", slot: 4}]});
  out.compare = T.rsComparePage();
  set({cmp: [{id: "LIVE-BOOK", slot: 1}, {id: "Q-P2B", slot: 3}]});
  out.compareTwo = T.rsComparePage();
  set({cmp: [{id: "LIVE-BOOK", slot: 1}]});
  out.compareOne = T.rsComparePage();
  set({cmp: [{id: "LIVE-BOOK", slot: 1}, {id: "M2-BHM", slot: 2}, {id: "Q-P2B", slot: 3}]});
  out.compareNoCurve = T.rsComparePage();
  set({cmp: []});
  out.map = T.rsMapPage();
  out.reports = T.rsReportsPage();
  out.md = {};
  for (const n of docs) out.md[n] = T.rsMd(fs.readFileSync(root + "/docs/" + n, "utf8"), n);
  out.reportLoading = T.rsReportPage("research_digest_2026-11-29.md");
  // Strings from the catalog or a doc are text, never markup.
  const evil = '<img src=x onerror=alert(1)>"';
  const bad = JSON.parse(JSON.stringify(cat.entries[0]));
  bad.name = evil; bad.what_it_is = evil; bad.verdict.reason = evil; bad.family = evil;
  bad.rules.signal = evil; bad.metrics.sharpe.basis = evil; bad.sources.scripts = [evil];
  bad.series.strategy.label = evil; bad.status = evil;
  set({answer: {ok: true, catalog: {entries: [bad]}, reports}, entries: {[bad.id]: {ok: true, entry: bad}}});
  out.escaped = T.rsLibraryPage() + T.rsEntryPage(bad.id) + T.rsMapPage()
    + T.rsMd("# " + evil + "\n\n" + evil + " [x](javascript:alert(1)) ![p](../../etc/x.png) | a |\n|---|\n| " + evil + " |\n", "research_digest_2026-11-29.md");
  // A picture's alt text must not open a link inside its own attribute (the
  // review's payload), and emphasis must not reach into a link's address.
  set({answer: library});
  out.altLink = T.rsMd("![[t](p.png) z](https://x/src='x'onerror='alert(1)')\n", "research_digest_2026-11-29.md");
  out.emphHref = T.rsMd("[y](https://e/_z_) and x *a [b](https://e.com/*c) d* and ![q](a_b_.png)\n", "research_digest_2026-11-29.md");
  out.docLink = T.rsMd("see [the book study](docs/book_volscale_2026-11-27.md) and [gone](docs/nope.md)\n", "research_digest_2026-11-29.md");
  // Missing data: no catalog at all, a failure beside the last good one, odd entries.
  set({answer: {ok: false, error: "data/research/catalog.json is not in /x"}});
  out.noCatalog = T.rsHtml();
  set({answer: {ok: false, error: "data/research/catalog.json is not valid JSON", last_good: library.catalog, last_good_at: Date.now() / 1000 - 7200, reports}});
  out.stale = T.rsHtml();
  const odd = {id: "ODD"};
  set({answer: {ok: true, catalog: {entries: [odd, {id: "ODD2", metrics: {sharpe: {value: "x"}}, series: {strategy: {dates: ["2020-01-01"], growth: [null]}}}]}, reports: []},
       entries: {ODD: {ok: true, entry: odd}, ODD2: {ok: true, entry: {id: "ODD2", series: {strategy: {dates: ["2020-01-01"], growth: [null], drawdown: [], rolling_sharpe_1y: []}}}}}});
  out.odd = T.rsLibraryPage() + T.rsEntryPage("ODD") + T.rsEntryPage("ODD2") + T.rsMapPage() + T.rsComparePage() + T.rsReportsPage();
  // Its buttons: from the view's one click listener, only ever GETs.
  set({answer: library, cmp: [], view: {page: "library", id: null, doc: null}});
  const target = (attrs) => { const e = el("t"); Object.assign(e.attrs, attrs); return {closest: s => s === "[data-rs]" ? e : null}; };
  for (let i = 0; i < 20; i++) await tick();
  asked.length = 0;
  T.rsClick({target: target({"data-rs": "open", "data-id": "T1-C1"})});
  await tick(); await tick();
  out.afterOpen = globalThis.__get();
  T.rsClick({target: target({"data-rs": "cmp", "data-id": "Q-P2B"})});
  T.rsClick({target: target({"data-rs": "cmp", "data-id": "LIVE-BOOK"})});
  T.rsClick({target: target({"data-rs": "cmp", "data-id": "M1-RISKADJ"})});
  T.rsClick({target: target({"data-rs": "cmp", "data-id": "LIVE-BOOK"})});
  T.rsClick({target: target({"data-rs": "cmp", "data-id": "MOM-SLEEVE"})});
  await tick(); await tick();
  out.cmpSlots = globalThis.__get().cmp;
  T.rsClick({target: target({"data-rs": "page", "data-page": "map"})});
  out.afterPage = globalThis.__get().view;
  T.rsClick({target: target({"data-rs": "report", "data-doc": "eap_8k_2026-11-27.md"})});
  await tick(); await tick();
  out.afterReport = globalThis.__get().view;
  out.reportDrawn = byId("trbody").innerHTML;
  out.notOurs = T.rsClick({target: {closest: () => null}});
  // The filters redraw only the list under them.
  T.rsClick({target: target({"data-rs": "page", "data-page": "library"})});
  const input = el("q"); input.attrs["data-rsf"] = "q"; input.value = "momentum";
  T.rsInput({target: input});
  out.filtered = byId("rslist").innerHTML;
  out.filterState = globalThis.__get().filter;
  // Deep links open each page.
  out.links = {};
  for (const [k, q] of [["entry", "view=trader&tab=research&rs=entry&id=MOM-SLEEVE"],
                        ["compare", "view=trader&tab=research&rs=compare&ids=LIVE-BOOK,T1-C1"],
                        ["map", "view=trader&tab=research&rs=map"],
                        ["report", "view=trader&tab=research&rs=report&doc=book_volscale_2026-11-27.md"]]) {
    await T.openLink(new URLSearchParams(q));
    for (let i = 0; i < 6; i++) await tick();
    out.links[k] = {open: T.traderIsOpen(), state: globalThis.__get(), html: byId("trbody").innerHTML.slice(0, 4000),
                    query: T.deskQuery().toString()};
  }
  // A compare link opened while the tab was read a moment ago still loads
  // its curves; a refresh re-asks the open page's entry.
  set({entries: Object.fromEntries(globalThis.__get().entries.map(k => [k, undefined]))});
  asked.length = 0;
  await T.openLink(new URLSearchParams("view=trader&tab=research&rs=compare&ids=Q-P2B,Q-P2B,H6-ROTATION"));
  for (let i = 0; i < 6; i++) await tick();
  out.cmpLink = {asked: asked.map(a => a.url), cmp: globalThis.__get().cmp};
  asked.length = 0;
  await T.refreshResearch(true);
  for (let i = 0; i < 6; i++) await tick();
  out.refreshAsked = asked.map(a => a.url);
  // The compare picker fires input then change: one add, not two.
  set({cmp: []});
  const pick = el("pick"); pick.attrs["data-rsf"] = "add"; pick.value = "T1-C1";
  T.rsInput({type: "input", target: pick}); T.rsInput({type: "change", target: pick});
  out.pickOnce = globalThis.__get().cmp;
  failLibrary = true;
  await T.openLink(new URLSearchParams("view=trader&tab=research&rs=map"));
  await T.refreshResearch(true);                    // a pull to refresh
  for (let i = 0; i < 6; i++) await tick();
  out.failedRefresh = byId("trbody").innerHTML.slice(0, 6000);
  out.asked = asked;
  console.log(JSON.stringify(out));
})();
"""


def _no_junk(html: str) -> list:
    """NaN, undefined or a bare null drawn as a value (catalog prose aside)."""
    text = re.sub(r"<[^>]+>", " ", html)
    return [w for w in ("NaN", "undefined", "[object Object]") if w in text] + \
        [m.group(0) for m in re.finditer(r"(?:^|[\s>(])null(?:%|pp|\s*[·|)]|\s*$)", text)]


def test_research_tab_draws_the_catalog():
    sys.argv = ["x"]
    import visualizer as V
    print("\nthe Research tab draws trader's real catalog and study docs, and only reads")
    js = re.search(r"<script>(.*?)</script>", V.PAGE, re.S).group(1)
    for name in ("rsHtml", "rsLibraryPage", "rsEntryPage", "rsComparePage", "rsMapPage", "rsReportsPage",
                 "rsReportPage", "rsMd", "rsChart", "refreshResearch", "rsClick"):
        check(f"{name}() is defined", re.search(rf"function\s+{name}\b", js) is not None)
    check("the Trader view has a Research tab", '<button id="trtab-research" class="tr-tab" role="tab" onclick="trTab(\'research\')">Research</button>' in V.PAGE
          and '["research", "Research"]' in js)
    block = js[js.index("// --- trader research"):js.index("// --- projects overview")]
    check("the tab's script posts nothing and calls no action",
          "POST" not in block and "taskCall" not in block and "taskAction" not in block and "bot_call" not in block
          and block.count("fetch(") == 0 and set(re.findall(r'readJSON\("([^"?]+)', block)) == {
              "/api/trader/research", "/api/trader/report"}, re.findall(r'readJSON\("([^"]+)', block))
    shots = (BASE / "bin" / "dashshots").read_text()
    check("bin/dashshots photographs it, phone and laptop, light and dark",
          '("research-map", "/?view=trader&tab=research&rs=map")' in shots and '"light-research-entry"' in shots
          and "RESEARCH_FIXTURE" in shots)
    node = shutil.which("node")
    if not node:
        node_missing("cannot run the page's own javascript")
        return
    d = Path(tempfile.mkdtemp())
    (d / "dash.js").write_text(js)
    (d / "drive.js").write_text(RESEARCH_DRIVER)
    outs = {}
    for w in ("375", "1280"):
        p = subprocess.run([node, str(d / "drive.js"), str(d / "dash.js"), str(RESEARCH), w],
                           capture_output=True, text=True, timeout=120, env=dict(os.environ, TZ="America/Los_Angeles"))
        if p.returncode != 0:
            check(f"the Research tab's javascript runs at {w}", False, p.stderr.strip()[-1200:])
            return
        outs[w] = json.loads(p.stdout)
    o = outs["1280"]
    cat = json.loads((RESEARCH / "data" / "research" / "catalog.json").read_text())
    E = {e["id"]: e for e in cat["entries"]}
    ICON = '<span aria-hidden="true">'

    # (1) the library
    lib = o["library"]
    check("the library has a row for every strategy", lib.count('class="rs-row"') == 60 and "60 of 60" in lib)
    check("the Research tab is drawn from traderHtml too, without the status document",
          o["byTab"].count('class="rs-row"') == 60)
    check("each row: name, family, verdict, headline figures",
          all(f'data-rs="open" data-id="{i}"' in lib for i in E) and "Momentum sleeve" in lib or "momentum" in lib)
    check("verdicts are an icon and a word, never colour alone",
          f'<span class="tr-st bad" title="verdict: failed">{ICON}✕</span> failed</span>' in lib
          and f'<span class="tr-st ok" title="verdict: live">{ICON}●</span> live</span>' in lib
          and all(v[2] for v in [["", "", "x"]]))
    lb = E["LIVE-BOOK"]
    row = lib[lib.index('data-id="LIVE-BOOK"'):lib.index('data-id="MOM-SLEEVE"')]
    check("the live book's row carries its Sharpe, CAGR, worst fall and margin from the catalog",
          "<b>0.56</b>" in row and "<b>9.0%</b>" in row and "<b>−31.7%</b>" in row and "<b>+2.0pp</b>" in row,
          re.sub(r"<[^>]+>", " ", row)[:400])
    qp = lib[lib.index('data-id="Q-P2B"'):]
    check("a monthly-harness margin is shown as an upper bound (≤)", "<b>≤ +14.8pp</b>" in qp[:3000])
    check("a strategy with no curve says so instead of offering compare",
          'title="the engine curves were cached under /tmp/bhm_engine_cache' in lib and "no curve" in lib)
    check("filter by family", o["momentum"].count('class="rs-row"') == o["matchCounts"]["momentum"] == 11
          and f'{o["matchCounts"]["momentum"]} of 60' in o["momentum"])
    check("filter by verdict", o["failed"].count('class="rs-row"') == o["matchCounts"]["fail"] == 24)
    check("search across names, ideas and reasons",
          o["search"].count('class="rs-row"') == o["matchCounts"]["overnight"] >= 1 and "O3-OVERNIGHT-SPY" in o["search"])
    check("no match says so, with a way back", "Nothing matches" in o["nothing"] and 'data-rs="clear"' in o["nothing"])
    check("the filters offer each family and verdict with its count",
          '<option value="momentum">momentum (11)</option>' in lib and '<option value="fail">failed (24)</option>' in lib)

    # (2) a strategy's own page, for all 60
    junk = {i: _no_junk(h) for i, h in o["pages"].items() if _no_junk(h)}
    check("every strategy's page draws with no NaN, undefined or null", not junk, list(junk.items())[:3])
    check("...and before its curves arrive it says it is reading them",
          all("Reading its curves…" in h for h in o["pagesLoading"].values()))
    with_curve = [i for i, e in E.items() if e["series"]["strategy"]]
    no_curve = [i for i, e in E.items() if not e["series"]["strategy"]]
    young = [i for i in with_curve if not any(v is not None for v in E[i]["series"]["strategy"]["rolling_sharpe_1y"])]
    want = lambda i: 3 - (i in young) + (1 if E[i]["series"].get("live") else 0)
    check("a strategy with a curve: growth of $1, drawdown and rolling Sharpe, each against its comparator",
          all(o["pages"][i].count('<svg class="rs-chart"') == want(i) for i in with_curve)
          and all(o["pages"][i].count('class="ln s0 dash"') == want(i) for i in with_curve if E[i]["series"]["comparator"]),
          [i for i in with_curve if o["pages"][i].count('<svg class="rs-chart"') != want(i)])
    check("a shadow under a year old says why it has no rolling Sharpe yet",
          sorted(young) == ["SH-BLEND", "SH-C1", "SH-MOM-RISKADJ"]
          and all("less than a year of data so far" in o["pages"][i] for i in young), young)
    check("the drawdown chart carries the 40% halt line",
          all('<text class="reft"' in o["pages"][i] and ">40% halt</text>" in o["pages"][i] for i in with_curve))
    m = o["pages"]["M2-BHM"]
    check("a strategy with no curve: each chart says 'not reported' and the catalog's reason",
          all(o["pages"][i].count(f'{ICON}?</span> not reported</span>') >= 3 for i in no_curve)
          and "rank_by=&#39;residual_bhm&#39;" not in m and "rank_by='residual_bhm'" in m
          and '<svg class="rs-chart"' not in m)
    p = o["pages"]["MOM-SLEEVE"]
    e = E["MOM-SLEEVE"]
    check("the page says what it is, why it might and might not work, in the catalog's words",
          esc_has(p, e["what_it_is"]) and esc_has(p, e["why_it_might_work"]) and esc_has(p, e["why_it_might_not"]))
    check("...the rules as tested and the data window",
          all(esc_has(p, e["rules"][k]) for k in ("universe", "signal", "rebalance", "sizing"))
          and esc_has(p, e["data"]["window"]) and esc_has(p, e["data"]["harness"]))
    check("...the verdict and its reason", esc_has(p, e["verdict"]["reason"]) and "<b>Verdict:</b>" in p)
    check("...a metrics table with every metric key, its source on hover",
          all(f"<th>{V_label}</th>" in p for V_label in ("Sharpe", "CAGR (a year)", "Room to the 40% halt", "Turnover"))
          and p.count("<tr data-tip=") >= len(cat["metric_keys"]))
    miss = [(i, k) for i, en in E.items() for k in cat["metric_keys"]
            if en["metrics"][k]["value"] is None and en["metrics"][k].get("missing")]
    i, k = miss[0]
    check("a missing metric is 'not reported' with the catalog's reason",
          "not reported — " in o["pages"][i] and esc_has(o["pages"][i], E[i]["metrics"][k]["missing"]))
    check("its sources: a listed study doc opens in the dashboard, other paths are shown",
          'data-rs="report" data-doc="research_digest_2026-11-29.md"' in p and "scripts/" in p
          and esc_has(p, e["sources"]["commit"]["subject"]))
    lbp = o["pages"]["LIVE-BOOK"]
    check("the live book adds its paper trading since the reset, against SPY",
          "Paper trading since the reset" in lbp and lbp.count('<svg class="rs-chart"') == 4
          and "−1.6%" in lbp and esc_has(lbp, lb["series"]["live"]["note"]))
    check("a book notes that the halt reads each sleeve, and which binds",
          "the momentum sleeve binds" in lbp)
    check("a chart has a table view, and hover words on its bands",
          '<details class="tr-tbl"><summary>table' in p and 'data-tip="2008-' in p and '<line class="xh"' in p)
    check("an unknown strategy says so", "not in the catalog" in o["unknownPage"])
    phone = outs["375"]["pages"]["MOM-SLEEVE"]
    vb = lambda h: [int(x) for x in re.findall(r'<svg class="rs-chart" viewBox="0 0 (\d+) ', h)]
    check("charts are drawn for the width they're seen at (phone narrower, same text size)",
          vb(phone) and vb(p) and max(vb(phone)) <= 340 < min(vb(p)), (vb(phone), vb(p)))

    # (3) compare
    c = o["compare"]
    check("compare overlays four strategies, each its own colour, with a legend",
          c.count('<svg class="rs-chart"') == 3 and all(f'class="ln s{n}"' in c for n in (1, 2, 3, 4))
          and c.count('<i class="sw s') >= 4 + 4 and 'class="rs-legend"' in c)
    check("growth is re-based to $1 at the first date all of them share",
          re.search(r"Each re-based to \$1 at 20\d\d-\d\d(-\d\d)?, the first date all of them share", c) is not None)
    check("mixed harnesses and resolutions are called out",
          "monthly ones are smoother" in c and "not strictly comparable" in c)
    check("...with a side-by-side metrics table", "Side by side" in c and c.count('<td class="r"><span class="tr-st') == 4)
    check("a removed strategy leaves the others' colours alone",
          'class="ln s1"' in o["compareTwo"] and 'class="ln s3"' in o["compareTwo"] and 'class="ln s2"' not in o["compareTwo"])
    check("fewer than two says how to pick", "Pick two to four" in o["compareOne"])
    check("one without a curve is named, with why, and the rest still compare",
          "no curve" in o["compareNoCurve"] and "bhm_engine_cache" in o["compareNoCurve"]
          and o["compareNoCurve"].count('<svg class="rs-chart"') == 3)

    # (4) the map
    mp = o["map"]
    plotted = [i for i, en in E.items() if en["metrics"]["sharpe"]["value"] is not None
               and (en["metrics"]["halt_margin_pp"]["value"] is not None
                    or (en["metrics"]["extra"].get("halt_margin_upper_bound_pp") or {}).get("value") is not None)]
    check("the map has a dot for every idea with a Sharpe and a margin, each opening its page",
          mp.count('<g class="pt" data-rs="open"') == len(plotted) and all(f'data-id="{i}"' in mp for i in plotted),
          (mp.count('<g class="pt"'), len(plotted)))
    # By the margin's own basis: T1-C1 and M6 are monthly studies quoting an engine sleeve's margin.
    monthly = [i for i in plotted if "monthly harness" in (E[i]["metrics"]["halt_margin_pp"].get("basis") or "").lower()]
    check("monthly-harness margins are hollow (an upper bound), the rest filled",
          mp.count(' hollow" cx=') == len(monthly) and len(monthly) > 10
          and 'data-id="T1-C1"' in mp and "T1-C1" not in monthly, (mp.count(' hollow" cx='), len(monthly)))
    check("the 40% halt is the zero line, labelled", "40% halt: below would have tripped" in mp)
    check("groups have a legend with counts, and a table view",
          "kept or still running (" in mp and "failed its test (" in mp and "table (" + str(len(plotted)) + " plotted" in mp)
    check("ideas it cannot place are listed, with why", f"{60 - len(plotted)} not plotted" in mp)
    check("the live book is labelled on the map", ">live book</text>" in mp)

    # (5) reports
    r = o["reports"]
    names = re.findall(r'data-rs="docs" data-doc="([^"]+)"', r)
    check("the reports list every study doc, newest first, each opening in the Docs tab",
          len(names) == 12 and names[0] == "research_digest_2026-11-29.md" and names[-1].startswith("quant_landscape_2026-11-17"))
    md = o["md"]
    tables = {n: len(re.findall(r"^\s*\|?\s*:?-{3,}:?\s*\|", (RESEARCH / "docs" / n).read_text(), re.M)) for n in md}
    check("every doc renders: its tables as tables, no stray markdown pipes or fences",
          all(md[n].count("<table>") >= tables[n] for n in md)
          and not any(re.search(r"^\|[- :|]+\|$", re.sub(r"<[^>]+>", "\n", h), re.M) for h in md.values())
          and not any("```" in h for h in md.values()), {n: (md[n].count("<table>"), tables[n]) for n in md})
    dg = md["research_digest_2026-11-29.md"]
    check("headings, lists, code and emphasis render",
          "<h2>" in dg and "<ul>" in dg and "<code>" in dg and "<b>" in dg)
    check("a doc's pictures come from /api/trader/asset, for that doc",
          dg.count('src="/api/trader/asset?name=research_digest_2026-11-29.md&amp;path=research_digest_2026-11-29%2F') == 4)
    check("no doc draws NaN, undefined or a bare null", not [n for n, h in md.items() if _no_junk(h)])

    # escaping and missing data
    ev = o["escaped"]
    check("catalog and doc strings are escaped, never markup",
          "<img src=x" not in ev and "&lt;img src=x onerror=alert(1)&gt;&quot;" in ev
          and 'href="javascript' not in ev and "../../etc" not in ev.split("[picture")[0][-200:])
    alt = o["altLink"]
    check("a picture's alt text cannot open a link inside its own attribute (no handler reaches markup)",
          not re.search(r"<[^>]*onerror", alt) and "<a " not in alt
          and re.search(r'<img class="rs-img" data-rssec="picture" alt="\[t" src="/api/trader/asset[^"]*">', alt) is not None, alt)
    eh = o["emphHref"]
    check("emphasis never reaches into an address",
          'href="https://e/_z_"' in eh and 'href="https://e.com/*c"' in eh
          and "path=a_b_.png" in eh and "<i>z</i>" not in eh, eh)
    check("a link to a listed doc opens it here; any other is its path, as text",
          'data-rs="report" data-doc="book_volscale_2026-11-27.md">the book study</button>' in o["docLink"]
          and "gone <span" in o["docLink"] and "docs/nope.md" in o["docLink"])
    check("a compare link loads each curve, once each, even right after a read",
          [c["id"] for c in o["cmpLink"]["cmp"]] == ["Q-P2B", "H6-ROTATION"]
          and "/api/trader/research?entry=Q-P2B" in o["cmpLink"]["asked"]
          and "/api/trader/research?entry=H6-ROTATION" in o["cmpLink"]["asked"], o["cmpLink"])
    check("a refresh asks again for what is open (a 304 when unchanged), so a rebuilt catalog reaches it",
          "/api/trader/research" in o["refreshAsked"] and "/api/trader/research?entry=Q-P2B" in o["refreshAsked"],
          o["refreshAsked"])
    check("the compare picker adds once, though it fires input and change",
          [c["id"] for c in o["pickOnce"]] == ["T1-C1"], o["pickOnce"])
    check("no catalog: the tab says why, never a blank page",
          "research catalog unavailable:" in o["noCatalog"] and "is not in /x" in o["noCatalog"]
          and "Nothing has been read since" in o["noCatalog"])
    check("a failure keeps the last good catalog beside the reason, and its age",
          "not valid JSON" in o["stale"] and "last catalog read, 2h old" in o["stale"]
          and o["stale"].count('class="rs-row"') == 60)
    check("an entry with nothing in it still draws, with no NaN/undefined/null", not _no_junk(o["odd"])
          and "not reported" in o["odd"] and "the curve has no values" in o["odd"])

    # its buttons and deep links
    check("tapping a row opens its page and reads its curves",
          o["afterOpen"]["view"] == {"page": "entry", "id": "T1-C1", "doc": None} and "T1-C1" in o["afterOpen"]["entries"])
    check("compare keeps each strategy's colour slot; the fifth is refused",
          o["cmpSlots"] == [{"id": "Q-P2B", "slot": 1}, {"id": "M1-RISKADJ", "slot": 3}, {"id": "MOM-SLEEVE", "slot": 2}],
          o["cmpSlots"])
    check("sub-page and report buttons change only what is drawn",
          o["afterPage"]["page"] == "map" and o["afterReport"] == {"page": "report", "id": None, "doc": "eap_8k_2026-11-27.md"}
          and '<article class="rs-doc">' in o["reportDrawn"])
    check("a click that isn't one of its buttons is left to the tooltip", o["notOurs"] is False)
    check("typing in search redraws the list under it", o["filterState"]["q"] == "momentum"
          and 'class="rs-row"' in o["filtered"] and "of 60" in o["filtered"])
    L = o["links"]
    check("?view=trader&tab=research&rs=… opens each page",
          all(L[k]["open"] for k in L) and L["entry"]["state"]["view"]["id"] == "MOM-SLEEVE"
          and "Momentum" in L["entry"]["html"] and L["map"]["state"]["view"]["page"] == "map"
          and [c["id"] for c in L["compare"]["state"]["cmp"]] == ["LIVE-BOOK", "T1-C1"]
          and L["report"]["state"]["view"]["doc"] == "book_volscale_2026-11-27.md")
    check("...and the address names what is open, to come back to",
          "rs=entry" in L["entry"]["query"] and "id=MOM-SLEEVE" in L["entry"]["query"]
          and "ids=LIVE-BOOK%2CT1-C1" in L["compare"]["query"] and "doc=book_volscale_2026-11-27.md" in L["report"]["query"])
    check("a later failed read keeps what it had, and says so",
          "research catalog unavailable:" in o["failedRefresh"] and 'class="rs-chart rs-map"' in o["failedRefresh"])
    asked = [a for a in o["asked"] if "/api/trader" in a["url"] or a["method"] != "GET" or a["body"]]
    check("every request it made was a GET with no body, of the research routes or the status",
          asked and all(a["method"] == "GET" and not a["body"]
                        and re.match(r"^/api/trader(/research(\?entry=[\w-]+)?|/report\?name=[\w.%-]+)?$", a["url"]) for a in asked),
          [a for a in asked if a["method"] != "GET"][:3])


def esc_has(html: str, text: str) -> bool:
    """Whether `text` is in `html` as the page escapes it."""
    e = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
    return e in html
