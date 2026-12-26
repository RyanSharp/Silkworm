"""The Trader view's Companies tab: trader's company profiles, read-only.

trader's trader/companies/profile.py writes data/companies/index.json and
data/companies/<TICKER>.json (schema: trader docs/companies_schema.md).
trader_companies.py reads them (read-only, cached on the file, the last good
kept on failure, a ticker never made into a path as given) and the page draws
them. The fixture is the real thing: tests/fixtures/trader_companies is a copy
of trader's index and three of its profiles (CAT; BRK.B, with a dot and no
market cap or peers; XOM, with no fiscal years) as trader wrote them.
"""
import re

from harness import *  # noqa: F401,F403

COMPANIES = BASE / "tests" / "fixtures" / "trader_companies"
CDIR = COMPANIES / "data" / "companies"


def _companies_root() -> Path:
    """A scratch trader checkout holding the fixture's profiles."""
    root = Path(tempfile.mkdtemp()) / "trader"
    shutil.copytree(COMPANIES, root)
    return root


def test_companies_reader():
    import trader_companies as C
    print("\ntrader_companies reads trader's company profiles, and nothing else")
    real_idx = json.loads((CDIR / "index.json").read_text())
    real_cat = json.loads((CDIR / "CAT.json").read_text())
    root = _companies_root()
    cdir = root / "data" / "companies"
    now = [1000.0]
    clock = lambda: now[0]
    C.reset()
    try:
        a = C.index(str(root), clock)
        check("the index answers every company it lists",
              a["ok"] and a["index"]["companies"] == real_idx["companies"] and len(a["index"]["companies"]) == 50, a.get("error"))
        check("...with the index's own facts", a["index"]["built_at"] == real_idx["built_at"]
              and a["index"]["unreadable_companies"] == 0)
        c = C.company(str(root), "CAT", clock)
        check("one company comes whole, as trader wrote it",
              c["ok"] and c["company"] == real_cat and not c.get("stale") and c["listed"]["ticker"] == "CAT")
        b = C.company(str(root), "BRK.B", clock)
        check("a ticker with a dot (BRK.B) reads its own file",
              b["ok"] and b["company"]["ticker"] == "BRK.B" and b["company"]["valuation"]["market_cap"] is None)

        # Bad tickers: never a path, never a read outside data/companies.
        (root / "secret.json").write_text(json.dumps({"schema_version": 1, "ticker": "X"}))
        bad = ["../CAT", "cat", "CAT/..", "", "..", ".", "A" * 11, "CAT.json", None, 3, "C\nAT", "CAT\n",
               "../../secret", "%2e%2e", "CAT ", " CAT", "C-AT", "ÇAT"]
        let_in = [t for t in bad if C.company(str(root), t, clock)["ok"]]
        check("a bad ticker is refused before anything is read", not let_in, let_in)
        check("...and says what a ticker is", C.company(str(root), "../CAT", clock).get("error")
              == "not a ticker: capitals and dots only, at most 10")
        check("a well-formed ticker the index doesn't list is refused by name",
              C.company(str(root), "ZZZZ", clock) == {"ok": False, "error": "ZZZZ is not in data/companies/index.json"})
        reads = []
        saved_read = C._read
        C._read = lambda p, *r: (reads.append(p), saved_read(p, *r))[1]
        try:
            C.company(str(root), "..", clock)
            C.company(str(root), "ZZZZ", clock)
        finally:
            C._read = saved_read
        check("...neither reads any profile", all(p.name == "index.json" for p in reads), reads)

        # A listed company whose file is missing (the fixture has 3 of 50).
        m = C.company(str(root), "AAPL", clock)
        check("a listed company with no file says where it should be and what writes it",
              not m["ok"] and m.get("error") == "data/companies/AAPL.json is not there -- trader writes it with trader/companies/profile.py",
              m.get("error"))

        # The cache: one stat when nothing changed, a re-read when the file does.
        reads = []
        C._read = lambda p, *r: (reads.append(p), saved_read(p, *r))[1]
        try:
            for _ in range(3):
                C.index(str(root), clock)
                C.company(str(root), "CAT", clock)
            check("unchanged files are not read again", reads == [], reads)
            cat = cdir / "CAT.json"
            good = cat.read_text()
            cat.write_text("{not json")
            now[0] = 2000.0
            s = C.company(str(root), "CAT", clock)
            check("a profile that changes is read again", [p.name for p in reads] == ["CAT.json"], reads)
            check("bad JSON says why, and keeps the last good profile and its age",
                  s["ok"] and s.get("stale") and "CAT.json is not valid JSON" in (s.get("error") or "")
                  and s["company"] == real_cat and s["last_good_at"] == 1000.0, s.get("error"))
            cat.write_text(json.dumps({**real_cat, "schema_version": 2}))
            check("a schema it doesn't know is refused by name",
                  C.company(str(root), "CAT", clock).get("error") == "data/companies/CAT.json is schema_version 2; this page reads 1")
            cat.write_text(json.dumps({**real_cat, "ticker": "DE"}))
            check("a file holding another company's profile is refused",
                  C.company(str(root), "CAT", clock).get("error") == "data/companies/CAT.json is the profile of 'DE', not CAT")
            cat.write_text("[1, 2]")
            check("a file that is not an object is refused",
                  C.company(str(root), "CAT", clock).get("error") == "data/companies/CAT.json is not a JSON object")
            cat.write_text(good)
            check("and it recovers when the file is good again",
                  C.company(str(root), "CAT", clock) == {"ok": True, "company": real_cat, "listed": c["listed"]})
            saved_max = C.MAX_COMPANY_BYTES
            C.MAX_COMPANY_BYTES = 1000
            cat.write_text(good + " ")
            try:
                big = C.company(str(root), "CAT", clock)
                check("a profile larger than the cap is not read", big.get("stale")
                      and "larger than" in (big.get("error") or ""), big.get("error"))
            finally:
                C.MAX_COMPANY_BYTES = saved_max
                cat.write_text(good)
        finally:
            C._read = saved_read

        # Never followed: a profile that is a link, even to a good profile.
        C.reset()
        x = cdir / "XOM.json"
        x.unlink()
        x.symlink_to(cdir / "CAT.json")
        check("a profile that is a symlink is not read", not C.company(str(root), "XOM", clock)["ok"])
        x.unlink()
        shutil.copyfile(CDIR / "XOM.json", x)

        # An index entry for a build that failed, with no good profile.
        idx = json.loads(json.dumps(real_idx))
        idx["companies"].append({"ticker": "NEW", "error": "no CIK for NEW in company_tickers.json"})
        idx["companies"] += [{"ticker": "../x"}, {"name": "no ticker"}, 7]
        (cdir / "index.json").write_text(json.dumps(idx))
        n = C.company(str(root), "NEW", clock)
        check("a failed build with no profile carries the index's own reason",
              not n["ok"] and (n.get("error") or "").endswith("the index says: no CIK for NEW in company_tickers.json"), n.get("error"))
        ix = C.index(str(root), clock)
        check("index entries it cannot key are left out and counted",
              ix["ok"] and ix["index"]["unreadable_companies"] == 3 and len(ix["index"]["companies"]) == 51)

        # The index: broken, wrong schema, gone -- the last good kept.
        good_idx = (cdir / "index.json").read_text()
        (cdir / "index.json").write_text("{nope")
        now[0] = 3000.0
        bi = C.index(str(root), clock)
        check("a broken index says why, and keeps the last good one and its age",
              not bi["ok"] and "index.json is not valid JSON" in (bi.get("error") or "") and bi["last_good"] == ix["index"]
              and bi["last_good_at"] == 2000.0, bi.get("error"))
        check("...and a company page still opens from the last good index", C.company(str(root), "CAT", clock)["ok"])
        (cdir / "index.json").write_text(json.dumps({"schema_version": 2, "companies": []}))
        check("an index schema it doesn't know is refused by name",
              C.index(str(root), clock).get("error") == "data/companies/index.json is schema_version 2; this page reads 1")
        (cdir / "index.json").write_text(json.dumps({"schema_version": 1}))
        check("an index with no companies list is refused",
              C.index(str(root), clock).get("error") == "data/companies/index.json has no companies list")
        (cdir / "index.json").unlink()
        gone = C.index(str(root), clock)
        check("no index says where it should be", not gone["ok"] and "data/companies/index.json is not there" in (gone.get("error") or ""))
        (cdir / "index.json").write_text(good_idx)
        check("and it recovers when the index is back", C.index(str(root), clock)["ok"])
        C.reset()
        shutil.rmtree(cdir)
        fresh = C.company(str(root), "CAT", clock)
        check("with no index ever read, a company page says so",
              not fresh["ok"] and "index.json is not there" in (fresh.get("error") or ""))
        C.reset()
        # Eviction: a full cache drops the oldest profile, never the index.
        saved_cap = C.MAX_CACHED
        C.MAX_CACHED = 3
        try:
            C.reset()
            r2 = _companies_root()
            C.index(str(r2), clock)
            for t in ("CAT", "BRK.B", "XOM"):
                C.company(str(r2), t, clock)
            keys = list(C._cache)
            check("a full cache keeps the index and drops the oldest profile",
                  len(keys) == 3 and any(k.endswith("/index.json") for k in keys)
                  and not any(k.endswith("/CAT.json") for k in keys), keys)
        finally:
            C.MAX_CACHED = saved_cap
            C.reset()
        none = C.index("", clock)
        check("no trader project says so", not none["ok"] and "projects.json" in none["error"] and none["last_good"] is None
              and not C.company("", "CAT", clock)["ok"])
    finally:
        C.reset()
    src = (BASE / "trader_companies.py").read_text()
    tree = ast.parse(src)
    imported = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))
                for a in (n.names if isinstance(n, ast.Import) else [ast.alias(n.module or "")])}
    check("it imports the standard library only -- no trader code",
          imported <= {"__future__", "json", "re", "threading", "pathlib"}, imported)
    writes = [n for n in ast.walk(tree) if isinstance(n, ast.Attribute)
              and n.attr in ("write_text", "write_bytes", "unlink", "rename", "replace", "mkdir", "touch", "symlink_to")]
    check("...and writes, moves or deletes nothing", not writes and "subprocess" not in src
          and '"w"' not in src and "'w'" not in src)


def test_companies_routes():
    import threading as _th
    import urllib.request as _u
    import urllib.error as _ue
    sys.argv = ["x"]
    import visualizer as V
    import trader_companies as C
    print("\n/api/trader/companies only reads")
    root = _companies_root()
    saved = V.trader_cwd
    V.trader_cwd = lambda: str(root)
    C.reset()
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
        st, h, body = get("/api/trader/companies")
        idx = json.loads(body)
        check("GET /api/trader/companies is the index, with an ETag",
              st == 200 and idx["ok"] and len(idx["index"]["companies"]) == 50 and h.get("ETag"))
        st2, _, _ = get("/api/trader/companies", {"If-None-Match": h["ETag"]})
        check("asked again with that ETag it is a 304", st2 == 304, st2)
        st, _, body = get("/api/trader/companies?ticker=CAT")
        c = json.loads(body)
        check("?ticker= is one company's profile", st == 200 and c["ok"]
              and c["company"] == json.loads((CDIR / "CAT.json").read_text()))
        st, _, body = get("/api/trader/companies?ticker=BRK.B")
        check("...BRK.B too", json.loads(body)["ok"])
        for t in ("..%2Fsecret", "cat", "%2E%2E", "CAT%2F..", "ZZZZ"):
            st, _, body = get("/api/trader/companies?ticker=" + t)
            if st != 200 or json.loads(body)["ok"]:
                check(f"a bad ticker is refused ({t})", False)
                break
        else:
            check("a bad ticker is refused, as an answer not an error page", True)
        req = _u.Request(base + "/api/trader/companies", data=b"{}", method="POST", headers={"Content-Type": "application/json"})
        try:
            _u.urlopen(req, timeout=10)
            code = 200
        except _ue.HTTPError as err:
            code = err.code
        check("it takes no POST", code == 404, code)
    finally:
        srv.shutdown()
        V.trader_cwd = saved
        C.reset()
    tree = ast.parse((BASE / "visualizer.py").read_text())
    post = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "do_POST")
    # Two trader routes only: the Settings card's (tests/test_trader_settings.py)
    # and the ML console's (tests/test_trader_ml.py). Nothing for Companies.
    src_ = ast.unparse(post)
    rest = (src_.replace("url.path == '/api/trader/settings'", "").replace("self._trader_settings(payload)", "")
            .replace("url.path == '/api/trader/ml'", "").replace("self._trader_ml(payload)", ""))
    check("do_POST still names no trader route but the Settings card's and the ML console's",
          src_.count("'/api/trader/settings'") == 1 and src_.count("'/api/trader/ml'") == 1 and "trader" not in rest)


COMPANIES_DRIVER = r"""
// Draws the Companies tab with the page's own functions, from trader's real
// profiles, against a stub DOM -- and records every request.
const fs = require("fs");
const src = fs.readFileSync(process.argv[2], "utf8");
const dir = process.argv[3];
const read = n => JSON.parse(fs.readFileSync(dir + "/" + n, "utf8"));
const idx = read("index.json"), CAT = read("CAT.json"), BRK = read("BRK.B.json"), XOM = read("XOM.json");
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
const asked = [];
const profiles = {CAT, "BRK.B": BRK, XOM};
globalThis.fetch = async (url, opts) => {
  asked.push({url, method: (opts && opts.method) || "GET", body: !!(opts && opts.body)});
  let out = {ok: true};
  if (url === "/api/trader/companies") out = {ok: true, index: idx};
  else if (url.startsWith("/api/trader/companies?ticker=")) {
    const t = decodeURIComponent(url.split("=")[1]);
    out = profiles[t] ? {ok: true, company: profiles[t], listed: idx.companies.find(c => c.ticker === t)} : {ok: false, error: "not there"};
  } else if (url === "/api/trader") out = {ok: false, error: "status not asked for here"};
  else if (url.startsWith("/api/sessions")) out = {sessions: [], slack: {}};
  else if (url.startsWith("/api/stats")) out = {total_cost: 0, cache_rate: null, threads: 0, days: [], models: []};
  return {status: 200, headers: {get: () => null}, json: async () => out};
};
(0, eval)(src + `;globalThis.__t = {cpHtml, cpListPage, cpRows, cpCompanyPage, cpClick, cpInput, cpMoney, cpPct, cpFix,
  cpX, cpInt, cpPrice, traderHtml, openLink, traderIsOpen, deskQuery, refreshCompanies, trTab};
  globalThis.__set = o => { if ("answer" in o) cpAnswer = o.answer; if ("tab" in o) traderTab = o.tab;
    if ("docs" in o) Object.assign(cpDocs, o.docs); if ("view" in o) cpView = o.view; if ("q" in o) cpQuery = o.q; };
  globalThis.__get = () => ({view: cpView, q: cpQuery, tab: traderTab, docs: Object.keys(cpDocs)});`);
const T = globalThis.__t, set = globalThis.__set, tick = () => new Promise(r => setImmediate(r));
const page = (d, extra) => { set({docs: {[d.ticker]: Object.assign({ok: true, company: d, listed: idx.companies.find(c => c.ticker === d.ticker)}, extra || {})}});
  return T.cpCompanyPage(d.ticker); };
const copy = o => JSON.parse(JSON.stringify(o));
(async () => {
  const out = {};
  set({answer: {ok: true, index: idx}, tab: "companies"});
  out.list = T.cpListPage();
  out.byTab = T.traderHtml({ok: true, doc: {v: 1, sections: {}}}, 0, "companies");
  set({q: "berkshire"}); out.search = T.cpRows();
  set({q: "zzzz-none"}); out.nothing = T.cpRows();
  set({q: ""});
  out.cat = page(CAT);
  out.brk = page(BRK);
  out.xom = page(XOM);
  out.loading = (set({docs: {AAPL: undefined}}), T.cpCompanyPage("AAPL"));
  out.failed = (set({docs: {ZZ: {ok: false, error: "data/companies/ZZ.json is not there"}}}), T.cpCompanyPage("ZZ"));
  out.stale = page(CAT, {stale: true, error: "data/companies/CAT.json is not valid JSON", last_good_at: Date.now() / 1000 - 3600});

  // Which numbers may appear: every number in the profile (its trace aside),
  // through each of the page's formats, and every figure in its strings.
  const allowed = new Set(), digits = s => String(s).match(/\d+(?:[.,]\d+)*/g) || [];
  const fmts = [T.cpMoney, v => T.cpPct(v, true), v => T.cpPct(v, false), v => T.cpFix(v, 0), v => T.cpFix(v, 1),
    v => T.cpFix(v, 2), T.cpX, T.cpInt, T.cpPrice, v => v.toFixed(2)];
  const walk = (x, k) => {
    if (k === "trace") return;
    if (typeof x === "number") { for (const f of fmts) for (const t of digits(f(x))) allowed.add(t); }
    else if (typeof x === "string") { for (const t of digits(x)) allowed.add(t); }
    else if (Array.isArray(x)) { allowed.add(String(x.length)); x.forEach(y => walk(y)); }
    else if (x && typeof x === "object") { allowed.add(String(Object.keys(x).length)); for (const kk of Object.keys(x)) walk(x[kk], kk); }
  };
  walk(CAT);
  allowed.add(String(Object.keys(CAT.trace).length));
  out.allowed = [...allowed];

  // A profile whose derived figures disagree with their inputs: the page
  // must show trader's figures, not work its own out.
  const p = copy(CAT);
  p.valuation.market_cap = 1.111e12; p.valuation.pe = 77.7; p.valuation.pcf = 3.33;
  p.peers.median_pe = 11.1; p.peers.pe_vs_median = -0.444;
  p.financials.latest_quarter.revenue_yoy = 0.555;
  p.momentum.below_52w_high = -0.666; p.momentum.sleeve_rank = 7; p.momentum.universe_size = 99;
  p.momentum.risk_adjusted = 4.56; p.momentum.ret_12_1 = 0.321;
  p.financials.annual[4].net_margin = 0.987; p.financials.annual[4].cash_minus_net_income = -123e6;
  p.price_history.points[p.price_history.points.length - 1].company = 9.87;
  out.poisoned = page(p);

  // A summary that passed and insiders that were read (CAT has neither today).
  const f = copy(CAT);
  f.summary = {status: "ok", reason: null, prompt_version: "v1",
    sentences: [{text: "Caterpillar makes construction and mining machinery.", paragraphs: ["1", "3"]},
                {text: "It sells through independent dealers.", paragraphs: ["2"]}],
    refused: [{text: "It is the best machine maker.", reason: "'best' is not in paragraphs 1"}],
    paragraphs: {"1": "Caterpillar Inc. is the world's leading manufacturer of construction and mining equipment.",
                 "2": "Our products are sold through a worldwide network of independent dealers.", "3": "Mining."},
    source: CAT.summary.source};
  f.insiders = {since: "2025-12-10", status: "partial", reason: "3 of 40 Form 4 filings not read: HTTP 403 from www.sec.gov",
    buy_value: 250000, sell_value: 4321000, amendments_not_read: true, transactions: [
      {filed: "2026-11-20", txn_date: "2026-11-18", owner: "Umpleby D James III", roles: ["director", "officer"], officer_title: "Chairman & CEO",
       code: "S", kind: "sale", shares: 7500, price: 576.13, value: 4321000, owned_after: 123456, plan_10b5_1: true,
       accession: "0001", url: "https://www.sec.gov/Archives/x.xml", file: "f.xml", index: 0},
      {filed: "2026-10-02", txn_date: "2026-10-01", owner: "Doe Jane", roles: ["director"], officer_title: null,
       code: "P", kind: "purchase", shares: 500, price: 500, value: 250000, owned_after: 9876, plan_10b5_1: null,
       accession: "0002", url: "https://www.sec.gov/Archives/y.xml", file: "g.xml", index: 1}]};
  f.company.on_watchlist = true; f.company.watch_note = "dealer inventory cycle";
  f.company.held_by_sleeves = ["momentum"];
  f.momentum.would_hold = true; f.momentum.would_hold_reason = "yes: ranks 3 of 50";
  out.full = page(f);
  set({q: ""});

  // Filing and model text is untrusted: everything escaped, only https links.
  const evil = '<img src=x onerror=alert(1)>"';
  const e = copy(f);
  e.company.name = evil; e.company.watch_note = evil; e.company.sic_description = evil; e.company.exchange = evil;
  e.summary.sentences[0].text = evil; e.summary.sentences[0].paragraphs = ['1"><img src=x>'];
  e.summary.paragraphs["1"] = evil; e.summary.refused[0].reason = evil; e.summary.source.url = "javascript:alert(1)";
  e.insiders.transactions[0].owner = evil; e.insiders.transactions[0].roles = [evil]; e.insiders.reason = evil;
  e.insiders.transactions[0].url = 'https://x" onmouseover="alert(1)';
  e.events.items[0].plain = evil; e.events.items[0].url = "javascript:alert(1)"; e.events.items[0].topic = evil;
  e.events.items[1].items[0].name = evil;
  e.peers.rule = evil; e.peers.members[0].name = evil; e.momentum.would_hold_reason = evil; e.momentum.would_hold_note = evil;
  e.unknown = [{field: evil, reason: evil}]; e.price_history.base_date = evil;
  out.escaped = page(e);
  const ei = copy(idx); ei.companies[0].name = evil; ei.companies[0].gaps = [evil]; ei.companies[0].last_error = evil;
  ei.companies[0].summary_status = evil; ei.companies[1].name = {x: 1}; ei.companies[1].as_of = [1];
  set({answer: {ok: true, index: ei}}); out.escapedList = T.cpListPage();
  // Odd shapes: nothing NaN, undefined or [object Object].
  const odd = {schema_version: 1, ticker: "ODD"};
  out.odd = page(odd) + page({schema_version: 1, ticker: "ODD2", company: null, valuation: "x", financials: {annual: [null, 3, {}]},
    peers: {members: [null]}, momentum: [], price_history: {points: [null, {date: "2026-01-01", company: "x"}]},
    events: {items: [null, {}]}, insiders: {transactions: [null, {}]}, summary: {status: "ok", sentences: [null, {}], refused: [null]}, unknown: [null]});
  set({answer: {ok: false, error: "data/companies/index.json is not valid JSON"}}); out.noIndex = T.cpHtml();
  set({answer: {ok: false, error: "data/companies/index.json is not valid JSON", last_good: idx, last_good_at: Date.now() / 1000 - 7200}});
  set({view: {ticker: null}}); out.staleIndex = T.cpHtml();

  // Its buttons: from the view's one click listener, only ever GETs.
  set({answer: {ok: true, index: idx}, view: {ticker: null}});
  for (let i = 0; i < 10; i++) await tick();
  asked.length = 0;
  const target = (attrs) => { const x = el("t"); Object.assign(x.attrs, attrs); return {closest: s => s === "[data-cp]" ? x : null}; };
  set({docs: {CAT: undefined}});
  T.cpClick({target: target({"data-cp": "open", "data-t": "CAT"})});
  for (let i = 0; i < 4; i++) await tick();
  out.afterOpen = Object.assign(globalThis.__get(), {html: byId("trbody").innerHTML.slice(0, 3000)});
  set({docs: {CAT: {ok: true, company: f, listed: idx.companies.find(c => c.ticker === "CAT")}}});
  out.para = T.cpClick({target: target({"data-cp": "para", "data-n": "1"})});
  out.parasAfterRedraw = T.cpCompanyPage("CAT");     // the next poll's redraw
  T.cpClick({target: target({"data-cp": "list"})});
  out.afterList = globalThis.__get().view;
  out.notOurs = T.cpClick({target: {closest: () => null}});
  const input = el("q"); input.attrs["data-cpf"] = "q"; input.value = "caterpillar";
  T.cpInput({target: input});
  out.filtered = byId("cplist").innerHTML;
  set({q: ""});
  // Deep links.
  await T.openLink(new URLSearchParams("view=trader&tab=companies&t=BRK.B"));
  for (let i = 0; i < 6; i++) await tick();
  out.link = {open: T.traderIsOpen(), state: globalThis.__get(), html: byId("trbody").innerHTML.slice(0, 3000), query: T.deskQuery().toString()};
  await T.openLink(new URLSearchParams("view=trader&tab=companies&t=..%2Fx"));
  for (let i = 0; i < 6; i++) await tick();
  out.badLink = globalThis.__get().view;
  await T.refreshCompanies(true);
  for (let i = 0; i < 6; i++) await tick();
  out.asked = asked;
  console.log(JSON.stringify(out));
})();
"""


def _cp_junk(html: str) -> list:
    text = re.sub(r"<[^>]+>", " ", html)
    return [w for w in ("NaN", "undefined", "[object Object]", "Infinity") if w in text] + \
        [m.group(0) for m in re.finditer(r"(?:^|[\s>(])null(?:%|×|\s*[·|)]|\s*$)", text)]


#: Words on the page that carry a figure of their own, not a value: what a
#: row is, never a number read from the profile.
LABELS = (r"12-1 month", r"52-week", r"10b5-1", r"1-year", r"1 year", r"8-Ks", r"10-K/10-Q", r"10-K", r"10-Q",
          r"Form 4s?", r"4/A", r"126-bar", r"126/21", r"21 bars", r"252 bars", r"Growth of 1", r"every 5th",
          r"Item 1", r"Q1−Q3", r"Q4", r"fiscal year's four quarters", r"←")


def test_companies_tab_draws_the_profiles():
    sys.argv = ["x"]
    import visualizer as V
    print("\nthe Companies tab draws trader's real profiles, only reads, and shows trader's numbers")
    js = re.search(r"<script>(.*?)</script>", V.PAGE, re.S).group(1)
    for name in ("cpHtml", "cpListPage", "cpCompanyPage", "cpSummary", "cpPriceCard", "cpFinancials", "cpPeers",
                 "cpMomentum", "cpEvents", "cpInsiders", "cpUnknown", "refreshCompanies", "cpClick"):
        check(f"{name}() is defined", re.search(rf"function\s+{name}\b", js) is not None)
    check("the Trader view has a Companies tab beside Research",
          '''<button id="trtab-research" class="tr-tab" role="tab" onclick="trTab('research')">Research</button>'''
          '''<button id="trtab-companies" class="tr-tab" role="tab" onclick="trTab('companies')">Companies</button>''' in V.PAGE
          and '["research", "Research"], ["companies", "Companies"]' in js)
    block = js[js.index("// --- trader companies"):js.index("// --- trader research")]
    check("the tab's script posts nothing and calls no action",
          "POST" not in block and "taskCall" not in block and "taskAction" not in block and "bot_call" not in block
          and block.count("fetch(") == 0 and set(re.findall(r'readJSON\("([^"?]+)', block)) == {"/api/trader/companies"},
          re.findall(r'readJSON\("([^"]+)', block))
    check("...and its buttons only open, go back, search and scroll",
          set(re.findall(r'data-cp="([a-z]+)"', block)) == {"open", "list", "clear", "para"}, set(re.findall(r'data-cp="([a-z]+)"', block)))
    shots = (BASE / "bin" / "dashshots").read_text()
    check("bin/dashshots photographs it, CAT's page and BRK.B's gaps",
          '("companies-cat", "/?view=trader&tab=companies&t=CAT")' in shots and '"companies-brk"' in shots
          and "COMPANIES_FIXTURE" in shots)
    node = shutil.which("node")
    if not node:
        # Couldn't run is not passed: without node none of the page checks
        # below (syntax, every number from the JSON, escaping) would run.
        check("node is installed (the Companies tab's own code is run here)", False)
        return
    d = Path(tempfile.mkdtemp())
    (d / "dash.js").write_text(js)
    (d / "drive.js").write_text(COMPANIES_DRIVER)
    chk = subprocess.run([node, "--check", str(d / "dash.js")], capture_output=True, text=True, timeout=60)
    check("node --check passes on the page's javascript", chk.returncode == 0, chk.stderr[-600:])
    outs = {}
    for w in ("375", "1280"):
        p = subprocess.run([node, str(d / "drive.js"), str(d / "dash.js"), str(CDIR), w],
                           capture_output=True, text=True, timeout=120, env=dict(os.environ, TZ="America/Los_Angeles"))
        if p.returncode != 0:
            check(f"the Companies tab's javascript runs at {w}", False, p.stderr.strip()[-1200:])
            return
        outs[w] = json.loads(p.stdout)
    o = outs["1280"]
    idx = json.loads((CDIR / "index.json").read_text())
    cat = json.loads((CDIR / "CAT.json").read_text())

    # (1) the list
    lst = o["list"]
    check("the list has a row for every company in the index",
          lst.count('class="rs-row cp-row"') == len(idx["companies"]) == 50 and "50 of 50" in lst
          and all(f'data-cp="open" data-t="{c["ticker"]}"' in lst for c in idx["companies"]))
    check("the tab is drawn from traderHtml too, without the status document",
          o["byTab"].count('class="rs-row cp-row"') == 50)
    row = lst[lst.index('data-t="BRK.B"'):lst.index('data-t="CAT"')]
    check("each row: name, ticker, live universe, its summary and insider status as written, and its gaps",
          "BERKSHIRE HATHAWAY INC" in row and "live universe" in row and "summary unavailable" in row
          and "insiders unavailable" in row and '<span class="mono">valuation.market_cap</span>' in row
          and '<span class="mono">peers</span>' in row, re.sub(r"<[^>]+>", " ", row)[:500])
    check("search narrows the list", o["search"].count('class="rs-row cp-row"') == 1 and "BRK.B" in o["search"])
    check("no match says so, with a way back", "No company matches" in o["nothing"] and 'data-cp="clear"' in o["nothing"])

    # (2) CAT's page, every section
    c = o["cat"]
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", re.sub(r"<svg.*?</svg>", " ", c, flags=re.S)))
    for want in ("CATERPILLAR INC", "NYSE", "CIK 0000018230", "$530.20", "$242.6B", "27.3×", "peer median 25.3×",
                 "+8.0% vs median", "−0.8%", "43.6%", "SPY correlation 0.64", "−50.0%", "high $1,060.41 on 2026-06-30",
                 "+17.3%", "quarter ended 2026-09-30"):
        if want not in text:
            check(f"CAT's header and tiles show {want}", False, text[:1500])
            break
    else:
        check("CAT's header and tiles: market cap, P/E vs peer median, 12-1, vol + SPY corr, vs 52w high, revenue YoY", True)
    check("what it does: the summary's status and reason as written",
          "summary unavailable" in text and "10-K not read: HTTP 403 from www.sec.gov" in text
          and f'href="{cat["summary"]["source"]["url"]}"' in c)
    check("price vs SPY: a growth-of-1 chart with a legend, a crosshair tooltip and a table view",
          c.count('<svg class="rs-chart"') == 1 and '<i class="sw s1"></i>CAT' in c and '<i class="sw s2"></i>SPY' in c
          and c.count('class="xh"') > 20 and "data-tip=" in c and f"Table view ({len(cat['price_history']['points'])} closes)" in c)
    tips = re.findall(r'data-tip="([^"]+)"', c)
    pts = {p["date"]: p for p in cat["price_history"]["points"]}
    bad_tip = [t for t in tips if not (lambda m: m and m.group(1) in pts and f"{pts[m.group(1)]['company']:.2f}×" == m.group(2)
                                       and f"{pts[m.group(1)]['spy']:.2f}×" == m.group(3))(
        re.fullmatch(r"(\S+) · CAT: ([\d.]+×) · SPY: ([\d.]+×)", t))]
    check("...each tooltip is one stored close's two values", tips and not bad_tip, bad_tip[:3])
    check("financial trend: every fiscal year, the derived-Q4 mark and the latest quarter",
          all(y["fiscal_year_end"] in c for y in cat["financials"]["annual"]) and "$51.0B*" in text and "$67.6B " in text
          and "13.1%" in text and "Latest quarter, ended 2026-09-30" in text)
    check("valuation vs peers: each peer, the median and how they were picked",
          all(f"<b>{m['ticker']}</b>" in c for m in cat["peers"]["members"]) and "Peer median P/E 25.3×" in text
          and "How the peers were picked: SIC 3531 in data/fundamentals/sic_codes.json" in text)
    check("momentum & risk: rank, drawdown dates, and would_hold's reason and note as written",
          "42 of 50" in text and "peak 2026-06-30, trough 2026-11-20" in text
          and "no: its 126/21 return is not positive" in text and cat["momentum"]["would_hold_note"] in text)
    check("recent events: each filing, linked, with its items and topic",
          all(f'href="{x["url"]}"' in c for x in cat["events"]["items"]) and 'title="Quarterly or annual results released">2.02</span>' in c
          and ">earnings</span>" in c)
    check("insiders: the status and reason as written (today, SEC's 403)",
          "Form 4s unavailable" in text and "40 of 40 Form 4 filings not read: HTTP 403 from www.sec.gov" in text
          and "Filings not read are not the same as insiders not trading" in text)
    check("the unknown list says when nothing is missing", "Nothing: every field was read." in text)
    check("and where it came from", f"{len(cat['trace'])} numbers, each traced" in text)

    # Every number shown is read from the profile, not worked out here.
    allowed = set(o["allowed"])
    shown = re.sub(r"<svg.*?</svg>", " ", c, flags=re.S)
    shown = re.sub(r"<[^>]+>", " ", shown).replace("&amp;", "&")
    for lab in LABELS:
        shown = re.sub(lab, " ", shown)
    stray = sorted({t for t in re.findall(r"\d+(?:[.,]\d+)*", shown) if t not in allowed})
    check("every figure on CAT's page is a value in CAT.json (the chart's axis aside)", not stray, stray[:20])
    pz = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", re.sub(r"<svg.*?</svg>", " ", o["poisoned"], flags=re.S)))
    missing = [w for w in ("$1.1T", "77.7×", "P/CF 3.3×", "peer median 11.1×", "−44.4% vs median", "+55.5%", "−66.6%",
                           "7 of 99", "4.56", "+32.1%", "98.7%", "−$123.0M ⚠") if w not in pz]
    check("given figures that disagree with their inputs, the page shows trader's, not its own sums",
          not missing and "9.87× CAT" in o["poisoned"], missing)
    check("...the market cap is not shares × close, the P/E not cap ÷ income",
          "$242.6B" not in pz and "27.3×" not in pz)

    # A summary that passed and insiders that were read.
    f = o["full"]
    ft = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", f))
    check("each sentence links to its source paragraphs",
          'data-cp="para" data-n="1"' in f and 'data-cp="para" data-n="3"' in f and 'data-cp="para" data-n="2"' in f
          and 'data-cppara="1"' in f and "Source paragraphs (3)" in f)
    check("refused sentences are folded away, each with its reason",
          '<details class="cp-refused"><summary>Refused sentences (1)</summary>' in f
          and "It is the best machine maker." in ft and "'best' is not in paragraphs 1" in ft)
    check("insiders: name, role and title, 10b5-1, held after, as the forms say",
          "Umpleby D James III" in ft and "director, officer" in ft and "Chairman &amp; CEO" in f
          and "123,456" in ft and "9,876" in ft and "$4.3M" in ft and "$250.0K" in ft and "$576.13" in ft
          and "<b>purchase</b>" in f and ">yes</td>" in f and 'title="the form predates the 10b5-1 box"' in f
          and "Form 4s partial" in ft and "3 of 40 Form 4 filings not read" in ft and "amended forms (4/A) exist" in ft)
    check("watchlist, its note and the sleeve holding it",
          "on watchlist" in ft and "Watchlist note: dealer inventory cycle" in ft and "held by momentum" in ft)

    # Gaps: what the profile couldn't read, with its own reasons.
    b = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", o["brk"]))
    check("BRK.B: no market cap and no peers, each with the profile's reason",
          "not reported Market cap no shares-outstanding count filed in the 400 days to the as-of date" in b
          and "no peers no SIC code or no market cap for the company" in b
          and "valuation.market_cap : no shares-outstanding count filed in the 400 days to the as-of date" in b, b[:1200])
    x = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", o["xom"]))
    check("XOM: no fiscal years, and why", "not reported no annual net income in fundamentals/ni.parquet" in x
          and "financials.annual : no annual net income in fundamentals/ni.parquet" in x, x[:600])
    junk = {k: _cp_junk(o[k]) for k in ("cat", "brk", "xom", "full", "odd", "list") if _cp_junk(o[k])}
    check("no NaN, undefined, [object Object] or null drawn, odd shapes included", not junk, junk)
    check("a page still loading, or failed, says so", "Reading AAPL's profile…" in o["loading"]
          and "profile unavailable" in o["failed"] and "data/companies/ZZ.json is not there" in o["failed"])
    check("a stale profile says why and how old",
          "profile unreadable now:" in o["stale"] and "data/companies/CAT.json is not valid JSON" in o["stale"]
          and "Below is the last good profile, " in o["stale"], o["stale"][:600])
    check("no index says why; a stale one shows the last good beside the reason",
          "company index unavailable:" in o["noIndex"] and "nothing older to show" in o["noIndex"]
          and "Below is the last index read" in o["staleIndex"] and o["staleIndex"].count('class="rs-row cp-row"') == 50)

    # Escaping.
    ev = o["escaped"] + o["escapedList"]
    check("filing and model text is text, never markup",
          "<img" not in ev and "onerror=alert" not in ev.replace("onerror=alert(1)&gt;", "")
          and 'href="javascript' not in ev and 'onmouseover="' not in ev and '"><img' not in ev)
    check("...and is still shown, escaped", "&lt;img src=x onerror=alert(1)&gt;&quot;" in o["escaped"]
          and "&lt;img src=x onerror=alert(1)&gt;&quot;" in o["escapedList"])

    # Buttons, deep links, requests.
    check("opening a company asks for it by ticker and draws its page",
          o["afterOpen"]["view"] == {"ticker": "CAT"} and "CATERPILLAR INC" in o["afterOpen"]["html"])
    check("a followed [n] keeps the source paragraphs open through the next redraw",
          '<details class="cp-paras" open>' in o["parasAfterRedraw"])
    check("off-schema text (an object for a name) shows as nothing, not [object Object]",
        "[object Object]" not in o["escapedList"] and 'data-t="AMAT"' in o["escapedList"])
    check("the buttons are the tab's, and go back", o["para"] is True and o["afterList"] == {"ticker": None}
          and o["notOurs"] is False)
    check("search redraws only the list under it", o["filtered"].count('class="rs-row cp-row"') == 1 and "CAT" in o["filtered"])
    check("a deep link opens a company's page (BRK.B)", o["link"]["open"] and o["link"]["state"]["view"] == {"ticker": "BRK.B"}
          and "BERKSHIRE HATHAWAY INC" in o["link"]["html"] and "tab=companies" in o["link"]["query"]
          and "t=BRK.B" in o["link"]["query"])
    check("a deep link that is not a ticker opens the list", o["badLink"] == {"ticker": None})
    urls = {a["url"] for a in o["asked"] if a["url"].startswith("/api/trader/companies")}
    check("it asked only GETs: the index and a company by ticker",
          all(a["method"] == "GET" and not a["body"] for a in o["asked"])
          and urls == {"/api/trader/companies", "/api/trader/companies?ticker=CAT", "/api/trader/companies?ticker=BRK.B"}, urls)
    p = outs["375"]
    check("on a phone it draws the same page", p["cat"].count('<svg class="rs-chart"') == 1
          and p["list"].count('class="rs-row cp-row"') == 50 and not _cp_junk(p["cat"]))
