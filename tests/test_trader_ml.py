"""The Trader view's ML console: trader's scripts/ml_console.py run from the dashboard.

trader_ml.py runs the CLI (trader docs/ml_console.md) with arguments it has
checked -- never a shell, a spec only on stdin, the one free text (an unseal's
reason) one argv element -- caches its reads briefly, and keeps named
presets. POST /api/trader/ml is its one route, reads included, held to the
cross-site checks even on loopback; unseal and promote are the owner's only.

The fixtures are the real thing: tests/fixtures/trader_ml holds what trader's
CLI printed for the two smoke runs of 2026-12-26 (describe, list, status,
result, a promote preview, the first 1,300 sessions of each run's curves).
The fake CLI below answers from them and records every argv and stdin.
"""
import re
import threading

from harness import *  # noqa: F401,F403

FIX = BASE / "tests" / "fixtures" / "trader_ml"
J1 = "j20261226T0838269849918f84"           # tom, defaults
J2 = "j20261226T085102094384a150"           # dip_n10 + tom blend

FAKE_CLI = r'''
import json, os, sys
from pathlib import Path
here = Path(__file__).resolve().parents[1]
fix = Path(os.environ["MLC_FIX"])
args = sys.argv[1:]
stdin = sys.stdin.read() if args[-1:] == ["-"] else None
with open(here / "calls.jsonl", "a") as f:
    f.write(json.dumps({"argv": args, "stdin": stdin, "pythonpath": os.environ.get("PYTHONPATH")}) + "\n")
mode = (here / "mode").read_text().strip() if (here / "mode").exists() else ""
if mode == "hang":
    import time; time.sleep(30)
if mode == "garbage":
    print("not json"); sys.exit(0)
def out(o, code=0):
    print(json.dumps(o)); sys.exit(code)
cmd, rest = args[0], args[1:]
if cmd in ("describe", "list"):
    out(json.loads((fix / f"{cmd}.json").read_text()))
if cmd in ("result", "curves") and rest[0] == "jrunning0001":
    # trader's answers for a run not done: state + result null; curves {}.
    done = (here / "jrunning-done").exists()
    src = fix / f"{cmd}_{J2}.json"
    if done:
        out(json.loads(src.read_text()))
    out({"job_id": rest[0], "state": "running", "error": None, "result": None} if cmd == "result" else {})
if cmd in ("status", "result", "curves"):
    p = fix / f"{cmd}_{rest[0]}.json"
    if p.exists():
        out(json.loads(p.read_text()))
    out({"ok": False, "errors": [f"no job {rest[0]}"]}, 2)
if cmd == "trials":
    out(json.loads((fix / "trials_tom.json").read_text()))
if cmd in ("validate", "submit"):
    spec = json.loads(stdin)
    if not spec.get("strategies"):
        out({"ok": False, "errors": ["strategies: required"]}, 2)
    out({"ok": True, "spec": spec} if cmd == "validate" else {"job_id": "j20261226T1200000000abcd", "state": "queued"})
if cmd == "cancel":
    out({"job_id": rest[0], "state": "cancelled"})
if cmd == "promote":
    d = json.loads((fix / f"promote_{J2}.json").read_text())
    d["filed"] = "--file" in rest and mode != "nofile"
    if "--file" in rest:
        d["returncode"] = 1 if mode == "nofile" else 0
    out(d)
if cmd == "unseal":
    out({"strategy": rest[0], "unsealed": True, "reason": rest[1].split("=", 1)[1]})
if cmd == "worker":
    out({"worker": "started"})
if cmd == "ledger":
    out({"records": 6, "ok": True, "problems": []})
out({"ok": False, "errors": ["?"]}, 2)
'''.replace("J2", repr(J2))


def _fake_trader() -> Path:
    import trader_ml as M
    # The fake's own .venv, never the real research venv on this machine.
    M.RESEARCH_PY = Path(tempfile.mkdtemp()) / "no-trader-ml" / "python"
    root = Path(tempfile.mkdtemp()) / "trader"
    (root / "scripts").mkdir(parents=True)
    (root / ".venv" / "bin").mkdir(parents=True)
    (root / "scripts" / "ml_console.py").write_text(FAKE_CLI)
    os.symlink(sys.executable, root / ".venv" / "bin" / "python3")
    return root


def _calls(root: Path) -> list:
    p = root / "calls.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def test_ml_argv_gate():
    import trader_ml as M
    print("\ntrader_ml runs only the console's own commands, each in its exact shape")
    good = [["describe"], ["list"], ["ledger"], ["validate", "-"], ["submit", "-"], ["status", J1], ["result", J2],
            ["curves", J1], ["cancel", J1], ["trials", "tom"], ["trials", "dip_n10+tom"], ["promote", J1],
            ["promote", J1, "--file"], ["unseal", "tom", "--reason=the study is pre-registered now"], ["worker"],
            ["unseal", "tom", "--reason=--root=/tmp/x"]]
    check("every API shape passes", all(M.check_argv(a) == "" for a in good), [a for a in good if M.check_argv(a)])
    bad = [[], ["_worker"], ["_run", J1], ["worker", "x"], ["describe", "x"], ["--root", "/tmp", "list"], ["list", "--root=/x"],
           ["submit", "spec.json"], ["submit", "/etc/passwd"], ["validate"], ["status", "../x"], ["status", J1 + ";rm"],
           ["status", "j1"], ["result", J1, J2], ["cancel", "-"], ["trials", "Tom"], ["trials", "tom; ls"],
           ["trials", "+tom"], ["promote", J1, "--file", "x"], ["promote", J1, "--verify"],
           ["unseal", "tom"], ["unseal", "tom", "--reason="], ["unseal", "tom", "--reason=a\nb"],
           ["unseal", "tom", "--reason", "two elements"], ["unseal", "../tom", "--reason=why"],
           ["unseal", "tom", "--reason=" + "x" * 501], ["unseal", "tom", "--reason=ok", "extra"],
           ["ledger", "--verify"], ["describe; ls"], [3], "describe"]
    let_in = [a for a in bad if not M.check_argv(a)]
    check("anything else is refused before a process starts", not let_in, let_in)


def test_ml_runs_the_cli():
    import trader_ml as M
    print("\nthe CLI is run as argv, a spec on stdin, a timeout that kills its group")
    root = _fake_trader()
    os.environ["MLC_FIX"] = str(FIX)
    try:
        doc, why = M.run_cli(str(root), ["describe"])
        check("describe comes back as trader printed it", why == "" and doc == json.loads((FIX / "describe.json").read_text()), why)
        c = _calls(root)[-1]
        check("...run with PYTHONPATH at the trader checkout, under its .venv",
              c["argv"] == ["describe"] and c["pythonpath"] == str(root))
        doc, why = M.run_cli(str(root), ["submit", "-"], stdin=json.dumps({"strategies": [{"name": "tom", "weight": 1}]}))
        check("submit sends the spec on stdin", doc.get("job_id") and json.loads(_calls(root)[-1]["stdin"])["strategies"][0]["name"] == "tom")
        doc, why = M.run_cli(str(root), ["status", "jnotreal00"])
        check("a refused request (exit 2) is handed on as trader's own words",
              doc == {"ok": False, "errors": ["no job jnotreal00"]}, (doc, why))
        n = len(_calls(root))
        doc, why = M.run_cli(str(root), ["status", "../../x"])
        check("a bad argv never starts the CLI", doc is None and why == "not a job id" and len(_calls(root)) == n)
        (root / "mode").write_text("garbage")
        doc, why = M.run_cli(str(root), ["list"])
        check("output that is not JSON says so", doc is None and "without JSON" in why, why)
        (root / "mode").write_text("hang")
        t0 = time.time()
        doc, why = M.run_cli(str(root), ["list"], timeout=1.5)
        check("a hung CLI is killed at its timeout", doc is None and "timed out" in why and time.time() - t0 < 10, why)
        (root / "mode").unlink()
        rp = Path(tempfile.mkdtemp()) / "python"
        os.symlink(sys.executable, rp)
        saved_rp, M.RESEARCH_PY = M.RESEARCH_PY, rp
        try:
            check("the research venv is used when it is there (trader refuses gbt without scikit-learn)",
                  M.python_for(root) == rp)
        finally:
            M.RESEARCH_PY = saved_rp
        check("...else the checkout's .venv", M.python_for(root) == root / ".venv" / "bin" / "python3")
        check("no checkout, no script, no venv: each says why",
              M.run_cli("", ["list"])[1].startswith("no 'trader' project")
              and "is not in" in M.run_cli(str(root.parent), ["list"])[1])
    finally:
        os.environ.pop("MLC_FIX", None)


def test_ml_handle_actions():
    import trader_ml as M
    print("\nthe route's actions: cached reads, writes that forget the cache, unseal's confirmation, presets")
    root = _fake_trader()
    base = Path(tempfile.mkdtemp())
    os.environ["MLC_FIX"] = str(FIX)
    now = [1000.0]
    clock = lambda: now[0]
    M._cache.clear()
    try:
        a = M.handle("describe", {}, str(root), base, clock)
        b = M.handle("describe", {}, str(root), base, clock)
        check("describe is read once and served from the cache", a["ok"] and a is b
              and sum(1 for c in _calls(root) if c["argv"] == ["describe"]) == 1)
        o = M.handle("overview", {}, str(root), base, clock)
        check("overview is the job list (with nothing running, no status calls)", o["ok"] and len(o["doc"]["jobs"]) == 2 and o["status"] == {})
        now[0] += 1
        M.handle("overview", {}, str(root), base, clock)
        lists = sum(1 for c in _calls(root) if c["argv"] == ["list"])
        check("...cached for a moment", lists == 1, lists)
        now[0] += 5
        M.handle("overview", {}, str(root), base, clock)
        check("...and read again after its TTL", sum(1 for c in _calls(root) if c["argv"] == ["list"]) == 2)
        r = M.handle("result", {"job": J2}, str(root), base, clock)
        check("a result is trader's, honesty block and all", r["ok"] and r["doc"]["honesty_now"]["p_holm"] == 1.0
              and r["doc"]["honesty_now"]["trials_total"] == 18)
        cv = M.handle("curves", {"job": J2}, str(root), base, clock)["doc"]
        check("curves are thinned for the chart: growth and drawdown, every series",
              cv["points"] <= M.CURVE_POINTS and cv["of"] == 1300 and set(cv["growth"]) == {
                  "tuned", "untuned", "spy", "tom.tuned", "tom.untuned", "dip_n10.tuned", "dip_n10.untuned"})
        raw = json.loads((FIX / f"curves_{J2}.json").read_text())
        peak, deep = 0, 0
        for v in raw["spy"]:
            peak = max(peak, v); deep = min(deep, v / peak - 1)
        check("...no trough is lost in the thinning (the deepest SPY drawdown kept exactly)",
              abs(min(x for x in cv["drawdown"]["spy"] if x is not None) - deep) < 1e-12)
        check("...and the last point is the last session", cv["dates"][-1] == raw["dates"][-1]
              and abs(cv["growth"]["tuned"][-1] - raw["tuned"][-1]) < 1e-12)
        n = len(_calls(root))
        bad = [M.handle(act, {"job": j}, str(root), base, clock) for act in ("status", "result", "curves", "cancel", "promote", "promote_preview")
               for j in ("../x", "", None, 3, J1 + "\n", "j1")]
        check("a bad job id is refused, and nothing runs", all(not x["ok"] for x in bad) and len(_calls(root)) == n)
        check("trials take a strategy key only", not M.handle("trials", {"key": "tom;ls"}, str(root), base, clock)["ok"]
              and M.handle("trials", {"key": "dip_n10+tom"}, str(root), base, clock)["ok"])

        # Writes.
        check("validate and submit need a spec object", not M.handle("submit", {"spec": "x"}, str(root), base, clock)["ok"]
              and not M.handle("validate", {}, str(root), base, clock)["ok"])
        v = M.handle("validate", {"spec": {}}, str(root), base, clock)
        check("trader's refusal comes back with its errors", not v["ok"] and v["errors"] == ["strategies: required"], v)
        M.handle("overview", {}, str(root), base, clock)
        before = sum(1 for c in _calls(root) if c["argv"] == ["list"])
        s = M.handle("submit", {"spec": {"strategies": [{"name": "tom", "weight": 1}]}}, str(root), base, clock)
        M.handle("overview", {}, str(root), base, clock)
        check("submit queues, and the job list is read fresh after it", s["ok"] and s["doc"]["job_id"]
              and sum(1 for c in _calls(root) if c["argv"] == ["list"]) == before + 1)
        check("cancel runs cancel <job>", M.handle("cancel", {"job": J1}, str(root), base, clock)["ok"]
              and _calls(root)[-1]["argv"] == ["cancel", J1])
        pv = M.handle("promote_preview", {"job": J2}, str(root), base, clock)
        check("a promote preview files nothing (no --file)", pv["ok"] and pv["doc"]["filed"] is False
              and _calls(root)[-1]["argv"] == ["promote", J2])
        pf = M.handle("promote", {"job": J2}, str(root), base, clock)
        check("promote files through the CLI (--file), as a proposal", pf["ok"] and _calls(root)[-1]["argv"] == ["promote", J2, "--file"]
              and "--propose" in pf["doc"]["argv"])
        n = len(_calls(root))
        u1 = M.handle("unseal", {"strategy": "tom", "reason": "the study is pre-registered now"}, str(root), base, clock)
        u2 = M.handle("unseal", {"strategy": "tom", "reason": "short", "confirm": "unseal tom"}, str(root), base, clock)
        u3 = M.handle("unseal", {"strategy": "tom", "reason": "the study is pre-registered now", "confirm": "unseal dip_n10"}, str(root), base, clock)
        u4 = M.handle("unseal", {"strategy": "../tom", "reason": "the study is pre-registered now", "confirm": "unseal ../tom"}, str(root), base, clock)
        check("unseal is refused without the dialog's confirmation, a reason, or a real name -- and nothing runs",
              not (u1["ok"] or u2["ok"] or u3["ok"] or u4["ok"]) and len(_calls(root)) == n, (u1, u2, u3))
        u = M.handle("unseal", {"strategy": "tom", "reason": "pre-registered\nstudy; rm -rf /", "confirm": "unseal tom"}, str(root), base, clock)
        check("with them it runs, the reason one argv element with its control characters gone",
              u["ok"] and _calls(root)[-1]["argv"] == ["unseal", "tom", "--reason=pre-registeredstudy; rm -rf /"], _calls(root)[-1])
        check("an unknown action is refused", M.handle("_run", {}, str(root), base, clock) == {"ok": False, "error": "unknown action"})
        w = M.handle("worker", {}, str(root), base, clock)
        check("worker starts trader's worker (no spec, no trial)", w["ok"] and _calls(root)[-1]["argv"] == ["worker"])

        # Review fixes (each failed before its fix).
        n0 = len(_calls(root))
        pr = M.handle("result", {"job": "jrunning0001"}, str(root), base, clock)
        pc = M.handle("curves", {"job": "jrunning0001"}, str(root), base, clock)
        check("a run not done has no result or curves yet: said so, pending",
              not pr["ok"] and pr.get("pending") and pr["state"] == "running" and not pc["ok"] and pc.get("pending"), (pr, pc))
        (root / "jrunning-done").write_text("1")
        now[0] += 1
        dr = M.handle("result", {"job": "jrunning0001"}, str(root), base, clock)
        dc = M.handle("curves", {"job": "jrunning0001"}, str(root), base, clock)
        check("...and never cached: the moment it is done, the result and curves are there",
              dr["ok"] and dr["doc"]["state"] == "done" and dc["ok"] and dc["doc"]["points"] > 0, (dr.get("error"), dc.get("error")))
        (root / "mode").write_text("nofile")
        nf = M.handle("promote", {"job": J2}, str(root), base, clock)
        check("a promote trader could not file (filed: false, exit 0) is not called filed",
              not nf["ok"] and "nothing was filed" in nf["error"] and "exited 1" in nf["error"], nf)
        (root / "mode").write_text("garbage")
        M.forget("ledger")
        now[0] += 100
        bad1 = M.handle("ledger", {}, str(root), base, clock)
        (root / "mode").unlink()
        now[0] += M.FAIL_TTL + 1
        good1 = M.handle("ledger", {}, str(root), base, clock)
        check("a failed read is cached only briefly, not for the read's whole TTL",
              not bad1["ok"] and good1["ok"] and M.FAIL_TTL < M.TTL["ledger"], (bad1, good1))
        nan = M.handle("submit", {"spec": {"strategies": [{"name": "tom", "weight": float("nan")}]}}, str(root), base, clock)
        check("a spec holding NaN is refused, not a crashed request", not nan["ok"] and "NaN" in nan["error"])

        # Presets.
        spec = {"strategies": [{"name": "tom", "weight": 1}], "model": {"kind": "gbt"}}
        p = M.handle("preset_save", {"name": "tom gbt", "spec": spec}, str(root), base, clock)
        check("a preset is saved and listed", p["ok"] and p["presets"] == [{"name": "tom gbt", "spec": spec, "saved_at": now[0]}])
        check("...in ml_presets.json beside the bot's state", json.loads((base / "ml_presets.json").read_text())["presets"]["tom gbt"]["spec"] == spec)
        bads = [M.handle("preset_save", {"name": n, "spec": spec}, str(root), base, clock) for n in ("", "../x", "a/b", "<b>", "x" * 61)]
        check("a bad name is refused", all(not x["ok"] for x in bads))
        check("a preset must be a spec object", not M.handle("preset_save", {"name": "x", "spec": [1]}, str(root), base, clock)["ok"])
        check("presets reads them back", M.handle("presets", {}, str(root), base, clock)["presets"][0]["name"] == "tom gbt")
        check("delete removes it", M.handle("preset_delete", {"name": "tom gbt"}, str(root), base, clock)["presets"] == []
              and not M.handle("preset_delete", {"name": "nope"}, str(root), base, clock)["ok"])
    finally:
        os.environ.pop("MLC_FIX", None)
        M._cache.clear()
    r = subprocess.run(["git", "check-ignore", "-q", "ml_presets.json"], cwd=BASE)
    check("ml_presets.json is gitignored", r.returncode == 0)


def test_ml_route():
    import urllib.request as _u
    import urllib.error as _ue
    sys.argv = ["x"]
    import visualizer as V
    import trader_ml as M
    print("\nPOST /api/trader/ml: JSON only, cross-site checks even on loopback, unseal and promote the owner's")
    root = _fake_trader()
    os.environ["MLC_FIX"] = str(FIX)
    saved = (V.trader_cwd, V.Handler._owner, V.BASE_DIR)
    V.trader_cwd = lambda: str(root)
    V.BASE_DIR = Path(tempfile.mkdtemp())
    owner = [None]
    V.Handler._owner = lambda self: (owner[0], "" if owner[0] else "not the owner")
    M._cache.clear()
    srv = V.make_server("127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def post(body, headers=None, method="POST"):
        h = {"Content-Type": "application/json"}
        h.update(headers or {})
        req = _u.Request(base + "/api/trader/ml", data=json.dumps(body).encode() if method == "POST" else None,
                         method=method, headers=h)
        try:
            with _u.urlopen(req, timeout=20) as r:
                return r.status, json.loads(r.read() or b"null")
        except _ue.HTTPError as e:
            return e.code, e.read()
    try:
        st, a = post({"action": "describe"})
        check("a JSON POST from loopback reads", st == 200 and a["ok"] and a["doc"]["schema_version"] == 1)
        st, a = post({"action": "describe"}, {"Content-Type": "text/plain"})
        check("a text/plain POST is refused, even from loopback (a form a page could send)",
              a == {"ok": False, "error": "Refused: a remote POST must be application/json."}, a)
        st, a = post({"action": "describe"}, {"Origin": "https://evil.example"})
        check("a POST from another origin is refused", not a["ok"] and "evil.example" in a["error"], a)
        st, a = post({"action": "describe"}, {"Sec-Fetch-Site": "cross-site"})
        check("a cross-site POST is refused", not a["ok"] and "cross-site" in a["error"], a)
        st, a = post({"action": "describe"}, {"Origin": base})
        check("...its own origin is not", a["ok"], a)
        st, _ = post({}, method="GET")
        check("there is no GET /api/trader/ml", st == 404, st)
        st, a = post({"action": "_run"})
        check("an action not in the API is refused", a == {"ok": False, "error": "unknown action"})
        st, a = post({"action": "submit", "spec": {"strategies": [{"name": "tom", "weight": 1}]}})
        check("loopback may submit (the CLI's own word: one more trial)", a["ok"] and a["doc"]["job_id"])
        n = len(_calls(root))
        st, a = post({"action": "unseal", "strategy": "tom", "reason": "the study is pre-registered now", "confirm": "unseal tom"})
        st2, b = post({"action": "promote", "job": J2})
        check("unseal and promote are refused from loopback, and nothing runs",
              not a["ok"] and "unseal" in a["error"] and not b["ok"] and len(_calls(root)) == n, (a, b))
        prox = {"X-Forwarded-For": "100.64.0.2", "Tailscale-User-Login": "owner@example.com"}
        saved_login = V.tailscale_login
        V.tailscale_login = lambda: "owner@example.com"
        try:
            st, a = post({"action": "cancel", "job": J1}, prox)
            check("through serve, a write needs the owner", not a["ok"] and "only the owner" in a["error"], a)
            st, a = post({"action": "describe"}, prox)
            check("...a read does not", a["ok"], a)
            owner[0] = "owner@example.com"
            st, a = post({"action": "unseal", "strategy": "tom", "reason": "the study is pre-registered now", "confirm": "unseal tom"}, prox)
            check("the owner can unseal (with the dialog's confirmation)", a["ok"] and _calls(root)[-1]["argv"][:2] == ["unseal", "tom"], a)
            st, a = post({"action": "promote", "job": J2}, prox)
            check("...and promote (a proposal, through the CLI)", a["ok"] and _calls(root)[-1]["argv"] == ["promote", J2, "--file"])
        finally:
            V.tailscale_login = saved_login
    finally:
        srv.shutdown()
        V.trader_cwd, V.Handler._owner, V.BASE_DIR = saved
        os.environ.pop("MLC_FIX", None)
        M._cache.clear()


ML_DRIVER = r"""
// Draws the ML console with the page's own functions, from trader's real
// CLI output, against a stub DOM -- and records every request.
const fs = require("fs");
const src = fs.readFileSync(process.argv[2], "utf8");
const dir = process.argv[3];
const read = n => JSON.parse(fs.readFileSync(dir + "/" + n, "utf8"));
const J1 = "j20261226T0838269849918f84", J2 = "j20261226T085102094384a150";
const DESC = read("describe.json"), LIST = read("list.json");
const RES = {[J1]: read(`result_${J1}.json`), [J2]: read(`result_${J2}.json`)};
const PROMOTE = read(`promote_${J2}.json`);
process.on("unhandledRejection", e => { console.error(e); process.exit(1); });
function el(id) {
  return {id, textContent: "", value: "", innerHTML: "", style: {}, dataset: {}, children: [], className: "", checked: false,
    attrs: {}, setAttribute(k, v) { this.attrs[k] = v; }, getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; },
    classList: {add() {}, remove() {}, toggle() {}, contains() { return false; }},
    appendChild(c) { return c; }, addEventListener(k, f) { (this.on = this.on || {})[k] = f; },
    querySelector() { return null; }, querySelectorAll() { return []; }, focus() {}, closest() { return null; }};
}
const els = {};
const byId = id => els[id] || (els[id] = el(id));
const qs = {};
globalThis.document = {getElementById: byId, createElement: () => el("new"), hidden: false,
  querySelector: s => qs[s] || null, querySelectorAll: () => [], addEventListener() {}, body: el("body")};
globalThis.window = {addEventListener() {}, location: {search: ""}, innerWidth: +process.argv[4]};
globalThis.setInterval = () => 0;
globalThis.setTimeout = () => 0;
globalThis.clearTimeout = () => 0;
const posted = [];
let curves = {};
let desc = DESC, results = RES, promoteFails = false, overview = LIST;
globalThis.fetch = async (url, opts) => {
  let out = {ok: true};
  if (url === "/api/trader/ml") {
    const b = JSON.parse(opts.body);
    posted.push(Object.assign({method: opts.method, ctype: opts.headers["Content-Type"]}, b));
    if (b.action === "describe") out = {ok: true, doc: desc};
    else if (b.action === "overview") out = {ok: true, doc: overview, status: {}};
    else if (b.action === "presets") out = {ok: true, presets: [{name: "blend", spec: {strategies: [{name: "tom", weight: 0.5}, {name: "trend", weight: 0.5}], model: {kind: "gbt"}}}]};
    else if (b.action === "result") out = b.job === "jrun000001" ? {ok: false, pending: true, state: "running", error: "no result yet"}
      : results[b.job] ? {ok: true, doc: results[b.job]} : {ok: false, error: "no job"};
    else if (b.action === "curves") out = b.job === "jrun000001" ? {ok: false, pending: true, state: "running", error: "no curves yet"}
      : curves[b.job] ? {ok: true, doc: curves[b.job]} : {ok: false, error: "no curves"};
    else if (b.action === "trials") out = {ok: true, doc: {submitted: 2, completed: 2, failed: 0, cancelled: 0, results: []}};
    else if (b.action === "promote_preview") out = {ok: true, doc: Object.assign({}, PROMOTE, {filed: false})};
    else if (b.action === "promote") out = promoteFails ? {ok: false, error: "trader could not file it (silkworm task exited 1); nothing was filed", doc: Object.assign({}, PROMOTE, {filed: false})}
      : {ok: true, doc: Object.assign({}, PROMOTE, {filed: true})};
    else if (b.action === "submit") out = {ok: true, doc: {job_id: "j20261226T1200000000abcd", state: "queued"}};
    else if (b.action === "unseal") out = {ok: true, doc: {strategy: b.strategy}};
    else out = {ok: true, doc: {}};
  } else if (url === "/api/trader") out = {ok: false, error: "status not asked for here"};
  else if (url.startsWith("/api/sessions")) out = {sessions: [], slack: {}};
  else if (url.startsWith("/api/stats")) out = {total_cost: 0, cache_rate: null, threads: 0, days: [], models: []};
  else posted.push({url, method: (opts && opts.method) || "GET"});
  return {status: 200, headers: {get: () => null}, json: async () => out};
};
(0, eval)(src + `;globalThis.__t = {mlHtml, mlNewPage, mlRunsPage, mlResultPage, mlComparePage, mlBuild, mlClick, mlInputEv,
  mlLoad, refreshML, traderHtml, openLink, traderIsOpen, deskQuery, trTab, mlDialogHtml, thin: null};
  globalThis.__set = o => { if ("tab" in o) traderTab = o.tab; if ("view" in o) mlView = o.view; if ("spec" in o) mlSpec = o.spec;
    if ("cmp" in o) mlCmp = o.cmp; if ("dialog" in o) mlDialog = o.dialog; if ("desc" in o) mlDesc = o.desc;
    if ("res" in o) Object.assign(mlResults, o.res); if ("curves" in o) Object.assign(mlCurves, o.curves); if ("arm" in o) mlArm = o.arm;
    if (o.clear) { for (const k of Object.keys(mlResults)) delete mlResults[k]; for (const k of Object.keys(mlCurves)) delete mlCurves[k]; } };
  globalThis.__get = () => ({view: mlView, spec: mlSpec, cmp: mlCmp, dialog: mlDialog, msg: mlMsg, arm: mlArm,
    results: Object.keys(mlResults), curves: Object.keys(mlCurves)});`);
const T = globalThis.__t, set = globalThis.__set, get = globalThis.__get, tick = () => new Promise(r => setImmediate(r));
const settle = async () => { for (let i = 0; i < 12; i++) await tick(); };
const target = attrs => { const x = el("t"); Object.assign(x.attrs, attrs); return {closest: s => s === "[data-ml]" ? x : null}; };
const input = (attrs, props) => { const x = el("i"); Object.assign(x.attrs, attrs); Object.assign(x, props || {}); return x; };
(async () => {
  const out = {};
  curves = JSON.parse(process.argv[5]);
  // Open the tab the way a link does.
  await T.openLink(new URLSearchParams("view=trader&tab=ml"));
  await settle();
  out.runs = byId("trbody").innerHTML;
  out.query0 = T.deskQuery().toString();
  // (1) the form, from describe
  T.mlClick({target: target({"data-ml": "page", "data-page": "new"})});
  await settle();
  out.form = T.mlNewPage();
  out.specDefault = T.mlBuild();
  // change levers through the inputs
  T.mlInputEv({type: "change", target: input({"data-mlf": "model.kind"}, {value: "gbt"})});
  T.mlInputEv({type: "change", target: input({"data-mlf": "label.cost_bp"}, {value: "12.5"})});
  T.mlInputEv({type: "change", target: input({"data-mlf": "features.macro"}, {type: "checkbox", checked: true})});
  T.mlInputEv({type: "change", target: input({"data-mlf": "model.lr_C"}, {value: "1"})});   // = default: not sent
  T.mlInputEv({type: "change", target: input({"data-mls": "pick", "data-name": "tom"}, {type: "checkbox", checked: true})});
  out.specChanged = T.mlBuild();
  out.formChanged = T.mlNewPage();
  // a sleeve-only lever chosen, then an ETF-only strategy set: it drops out of the spec
  T.mlInputEv({type: "change", target: input({"data-mlf": "features.earnings"}, {type: "checkbox", checked: true})});
  out.specEarnings = T.mlBuild();
  T.mlInputEv({type: "change", target: input({"data-mls": "weight", "data-name": "tom"}, {value: "0.8"})});
  out.formBadSum = T.mlNewPage();
  T.mlClick({target: target({"data-ml": "even"})});
  out.specEven = T.mlBuild();
  // a lever trader adds tomorrow appears with no change here
  const d2 = JSON.parse(JSON.stringify(DESC));
  d2.levers.splice(5, 0, {key: "label.new_knob", type: "float", default: 0.5, min: 0, max: 2, unit: "x", help: "a lever added later", applies_to: ["etf_pattern", "sleeve"]},
                         {key: "policy.mode_x", type: "weird_type", default: "a", help: "an unknown type", applies_to: ["etf_pattern"]});
  set({desc: {ok: true, doc: d2}});
  out.formNew = T.mlNewPage();
  set({desc: {ok: true, doc: DESC}});
  // presets
  set({spec: {}});
  qs["[data-mlp=pick]"] = {value: "blend"};
  T.mlClick({target: target({"data-ml": "preset-load"})});
  out.specPreset = T.mlBuild();
  qs["[data-mlp=name]"] = {value: "my spec"};
  posted.length = 0;
  T.mlClick({target: target({"data-ml": "preset-save"})});
  await settle();
  out.presetPost = posted.filter(p => p.action === "preset_save");
  // submit: two steps
  posted.length = 0;
  T.mlClick({target: target({"data-ml": "submit"})});
  out.armed = T.mlNewPage();
  out.postedAfterArm = posted.filter(p => p.action === "submit").length;
  T.mlClick({target: target({"data-ml": "submit-go"})});
  await settle();
  out.submitPost = posted.filter(p => p.action === "submit");
  out.afterSubmit = get();
  // (3) a result
  set({curves: {[J2]: {ok: true, doc: curves[J2]}, [J1]: {ok: true, doc: curves[J1]}}, res: {[J1]: {ok: true, doc: RES[J1]}, [J2]: {ok: true, doc: RES[J2]}}});
  out.result = T.mlResultPage(J2);
  out.result1 = T.mlResultPage(J1);
  const post = JSON.parse(JSON.stringify(RES[J1]));
  post.holdout.post_unseal = true; post.holdout.unsealed = ["tom"]; post.label = "POST-UNSEAL: read the holdout";
  post.honesty_now.post_unseal = true; post.warnings = ["FRED VIXCLS could not be fetched: left blank"];
  set({res: {jpost000001: {ok: true, doc: post}}});
  out.post = T.mlResultPage("jpost000001");
  // the deep link to a result
  await T.openLink(new URLSearchParams(`view=trader&tab=ml&ml=result&job=${J2}`));
  await settle();
  out.linkResult = {view: get().view, query: T.deskQuery().toString()};
  // unseal: dialog, then a post that carries the confirmation
  posted.length = 0;
  T.mlClick({target: target({"data-ml": "unseal", "data-strategy": "tom"})});
  out.dialog = T.mlDialogHtml();
  T.mlInputEv({type: "input", target: input({"data-mld": "reason"}, {value: "pre-registered the study first"})});
  T.mlClick({target: target({"data-ml": "unseal-go"})});
  await settle();
  out.unsealPost = posted.filter(p => p.action === "unseal");
  // promote: a preview first, then the filing
  posted.length = 0;
  T.mlClick({target: target({"data-ml": "promote", "data-job": J2})});
  await settle();
  out.promoteDialog = T.mlDialogHtml();
  out.promoteBefore = posted.map(p => p.action);
  T.mlClick({target: target({"data-ml": "promote-go"})});
  T.mlClick({target: target({"data-ml": "promote-go"})});     // a double tap
  await settle();
  out.promoteAfter = posted.map(p => p.action);
  out.promoteFiled = T.mlDialogHtml();
  // a filing trader says failed is not "Filed"
  promoteFails = true;
  set({dialog: null});
  T.mlClick({target: target({"data-ml": "promote", "data-job": J2})});
  await settle();
  T.mlClick({target: target({"data-ml": "promote-go"})});
  await settle();
  out.promoteFailed = T.mlDialogHtml();
  promoteFails = false;
  set({dialog: null});
  // unseal: a double tap posts once
  posted.length = 0;
  set({dialog: {kind: "unseal", strategy: "dip_n10", reason: "the study is pre-registered now"}});
  T.mlClick({target: target({"data-ml": "unseal-go"})});
  T.mlClick({target: target({"data-ml": "unseal-go"})});
  await settle();
  out.unsealTwice = posted.filter(p => p.action === "unseal").length;
  // a poll doesn't redraw over an open dialog (the reason being typed)
  set({dialog: {kind: "unseal", strategy: "tom", reason: "typing"}, view: {page: "runs", job: null}});
  byId("trbody").innerHTML = "MARK";
  await T.refreshML(false); await settle();
  out.pollUnderDialog = byId("trbody").innerHTML;
  set({dialog: null});
  // a run not done: its pending result is not kept, so the next poll asks again
  T.mlClick({target: target({"data-ml": "open", "data-job": "jrun000001"})});
  await settle();
  out.pendingKept = get().results.includes("jrun000001") || get().curves.includes("jrun000001");
  // a result with no spec doesn't break compare
  set({cmp: [J1, "jnospec001"], res: {jnospec001: {ok: true, doc: {state: "done"}}}});
  try { out.compareNoSpec = T.mlComparePage(); } catch (err) { out.compareNoSpec = "THREW " + err; }
  // a run that ends re-reads every result (the honesty counted now moves)
  set({view: {page: "runs", job: null}, cmp: []});
  await T.refreshML(false); await settle();
  posted.length = 0;
  overview = Object.assign({}, LIST, {jobs: LIST.jobs.concat([{job_id: "jnew000001", state: "done", strategy_key: "tom", submitted: "2026-12-26T16:19:03+00:00"}])});
  await T.refreshML(false); await settle();
  out.rereadAfterEnd = posted.filter(p => p.action === "result").map(p => p.job);
  out.runsHonest = T.mlRunsPage();
  overview = LIST;
  // a form group the owner opened stays open through a redraw
  set({view: {page: "new", job: null}, spec: {}});
  const sum = el("s"); sum.attrs["data-mlg"] = "label"; sum.attrs["data-open"] = "0";
  T.mlClick({target: {closest: q => q === "[data-mlg]" ? sum : null}});
  out.groupOpen = T.mlNewPage();
  // a deep link to a run while the tab is already open reads it now
  set({clear: true});
  posted.length = 0;
  await T.openLink(new URLSearchParams(`view=trader&tab=ml&ml=result&job=${J1}`));
  await settle();
  out.deepWhileOpen = posted.filter(p => p.action === "result").map(p => p.job);
  // (4) compare
  set({cmp: [J1, J2], curves: {[J2]: {ok: true, doc: curves[J2]}, [J1]: {ok: true, doc: curves[J1]}}, res: {[J1]: {ok: true, doc: RES[J1]}, [J2]: {ok: true, doc: RES[J2]}}});
  out.compare = T.mlComparePage();
  // escaping: every string from trader is text
  const evil = '<img src=x onerror=alert(1)>"';
  const e = JSON.parse(JSON.stringify(RES[J2]));
  e.spec.note = evil; e.honesty_now.holdout_seen_by_prior_studies = evil; e.warnings = [evil]; e.strategy_key = evil;
  e.strategies[evil] = e.strategies.tom; e.spy.source = evil; e.costs = evil;
  set({res: {jevil00001: {ok: true, doc: e}}});
  out.escaped = T.mlResultPage("jevil00001");
  const de = JSON.parse(JSON.stringify(DESC));
  de.levers[1].help = evil; de.strategies[0].description = evil; de.levers[2].allowed = [evil, "default"];
  set({desc: {ok: true, doc: de}, spec: {}});
  out.escapedForm = T.mlNewPage();
  set({desc: {ok: true, doc: DESC}});
  // odd shapes
  set({res: {jodd000001: {ok: true, doc: {spec: null, book: [], strategies: {x: null}, honesty: "x"}}}});
  out.odd = T.mlResultPage("jodd000001");
  set({desc: {ok: false, error: "scripts/ml_console.py is not in /x yet"}, view: {page: "new", job: null}});
  out.noDesc = T.mlHtml();
  out.posts = posted;
  console.log(JSON.stringify(out));
})();
"""


def test_ml_tab_draws():
    sys.argv = ["x"]
    import visualizer as V
    import trader_ml as M
    print("\nthe ML tab draws its form from describe, the results honestly, and posts only to /api/trader/ml")
    js = re.search(r"<script>(.*?)</script>", V.PAGE, re.S).group(1)
    check("the Trader view has an ML console tab", '''onclick="trTab('ml')">ML console</button>''' in V.PAGE
          and '["ml", "ML console"]' in js)
    block = js[js.index("// --- trader ML console"):js.index("// --- trader companies")]
    check("the tab's script fetches only /api/trader/ml, by POST of JSON",
          block.count("fetch(") == 1 and 'fetch("/api/trader/ml", {method: "POST", headers: {"Content-Type": "application/json"}' in block
          and "readJSON(" not in block and "taskCall" not in block and "bot_call" not in block)
    acts = set(re.findall(r'action: "([a-z_]+)"', block))
    check("...and asks only the route's actions", acts <= (M.READS | M.WRITES) and {"submit", "unseal", "promote", "describe"} <= acts, acts)
    node = shutil.which("node")
    if not node:
        node_missing("cannot run the ML tab's own javascript")
        return
    d = Path(tempfile.mkdtemp())
    (d / "dash.js").write_text(js)
    (d / "drive.js").write_text(ML_DRIVER)
    chk = subprocess.run([node, "--check", str(d / "dash.js")], capture_output=True, text=True, timeout=60)
    check("node --check passes on the page's javascript", chk.returncode == 0, chk.stderr[-600:])
    curves = {j: M.thin_curves(json.loads((FIX / f"curves_{j}.json").read_text())) for j in (J1, J2)}
    (d / "curves.json").write_text(json.dumps(curves))
    outs = {}
    for w in ("375", "1280"):
        p = subprocess.run([node, str(d / "drive.js"), str(d / "dash.js"), str(FIX), w, json.dumps(curves)],
                           capture_output=True, text=True, timeout=120, env=dict(os.environ, TZ="America/Los_Angeles"))
        if p.returncode != 0:
            check(f"the ML tab's javascript runs at {w}", False, p.stderr.strip()[-1500:])
            return
        outs[w] = json.loads(p.stdout)
    o = outs["1280"]
    desc = json.loads((FIX / "describe.json").read_text())
    r2 = json.loads((FIX / f"result_{J2}.json").read_text())
    text = lambda h: re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", re.sub(r"<svg.*?</svg>", " ", h, flags=re.S)))

    # (2) the runs
    check("the runs list both real runs, newest first, with tuned / untuned Sharpe",
          o["runs"].index(J2) < o["runs"].index(J1) and "0.56 / 0.58" in o["runs"] and "0.41 / 0.45" in o["runs"], text(o["runs"])[:800])
    check("...and the tab says every run is a trial", "Every run you submit is a trial" in o["runs"])

    # (1) the form
    f = o["form"]
    keys = [l["key"] for l in desc["levers"]]
    shown = re.findall(r'data-lever="([^"]+)"', f)
    na = re.findall(r"Not for the chosen strategies: ([^<]+)<", f)
    na_keys = [k.strip() for x in na for k in x.split(",")]
    check("every lever describe gives is on the form (or named as not for the chosen strategies)",
          set(shown) | set(na_keys) == set(keys), sorted(set(keys) - set(shown) - set(na_keys)))
    check("...the sleeve-only levers set aside while only an ETF pattern is chosen",
          {"features.fundamentals", "features.earnings", "policy.replace_skipped"} <= set(na_keys))
    check("...bounds, units, defaults and help from describe", "0–50 bp" in f and "default: absolute" in f
          and "round-trip cost taken off the labelled return" in f and "0–252 sessions" in f)
    check("...the paid source shown, disabled, with its reason",
          re.search(r'data-lever="features.estimates".*?needs owner approval', f, re.S) is not None
          and re.search(r'data-mlf="features.estimates"[^>]*disabled', f) is not None)
    check("the default spec is just the strategies (trader fills in the rest)",
          o["specDefault"] == {"schema_version": 1, "strategies": [{"name": "dip_n10", "weight": 1}]}, o["specDefault"])
    check("a changed lever is sent, one set back to its default is not",
          o["specChanged"] == {"schema_version": 1, "strategies": [{"name": "dip_n10", "weight": 0.5}, {"name": "tom", "weight": 0.5}],
                               "label": {"cost_bp": 12.5}, "features": {"macro": True}, "model": {"kind": "gbt"}}, o["specChanged"])
    check("...and is marked changed, with a reset", 'data-lever="model.kind"' in o["formChanged"]
          and 'data-ml="reset" data-key="model.kind"' in o["formChanged"])
    check("a lever for no chosen strategy (earnings, sleeve only) stays out of the spec",
          "earnings" not in o["specEarnings"].get("features", {}), o["specEarnings"])
    check("blend weights that don't add up to 1 are flagged before submitting",
          "weights add up to 1.30, not 1" in o["formBadSum"] and re.search(r'data-ml="submit" disabled', o["formBadSum"]))
    check("even weights fixes them", o["specEven"]["strategies"] == [{"name": "dip_n10", "weight": 0.5}, {"name": "tom", "weight": 0.5}])
    check("a lever trader adds later appears, typed, bounded and explained, with no page change",
          'data-lever="label.new_knob"' in o["formNew"] and "0–2 x" in o["formNew"] and "a lever added later" in o["formNew"]
          and 'data-lever="policy.mode_x"' in o["formNew"] and 'data-mlf="policy.mode_x"' in o["formNew"])
    check("a preset loads into the form", o["specPreset"] == {"schema_version": 1, "strategies": [{"name": "tom", "weight": 0.5}, {"name": "trend", "weight": 0.5}],
                                                             "model": {"kind": "gbt"}}, o["specPreset"])
    check("...and saving one posts its name and the spec", [(p["name"], p["spec"]) for p in o["presetPost"]] == [("my spec", o["specPreset"])])
    check("submitting takes two steps, the second naming the trial it adds",
          o["postedAfterArm"] == 0 and "Yes, run it: one more trial of tom+trend" in o["armed"]
          and len(o["submitPost"]) == 1 and o["submitPost"][0]["spec"] == o["specPreset"])
    check("...then the runs page, saying it is queued and a trial", o["afterSubmit"]["view"]["page"] == "runs"
          and "j20261226T1200000000abcd" in o["afterSubmit"]["msg"]["text"] and "trial" in o["afterSubmit"]["msg"]["text"])

    # (3) a result: honesty first
    r = o["result"]
    rt = text(r)
    h = r2["honesty_now"]
    honest_at = r.index('data-honest="1"')
    check("the honesty block comes before every number", honest_at < r.index('class="rs-heads"') < r.index("Growth of $1"))
    check("...trials, Holm and Deflated Sharpe over all trials, as trader counted them",
          f"one of {h['trials_total']} trials of dip_n10+tom" in rt and "2 console runs completed, plus 16 from the pre-registered studies" in rt
          and "Holm-adjusted p = 1.000 over 18 trials" in rt and "not significant after Holm" in rt
          and "Deflated Sharpe 0.96 : the probability its true Sharpe beats 0.13" in rt, rt[:1500])
    check("...the sealed holdout, and that prior studies read it", "sealed tom from 2024-12-26, dip_n10 from 2024-12-26" in rt
          and "read bars to 2024-12-24" in rt and "the holdout is not untouched by research" in rt)
    check("the tables: tuned, untuned, SPY and vol-matched SPY, both halves, worst loss",
          all(w in rt for w in ("tuned book 0.56 0.70 0.45 2.4% 2.2% −4.2% −1.4% −2.1%", "untuned book 0.58 0.69 0.46",
                                "SPY 0.56 0.38 0.79", "SPY at the tuned book's vol (×0.11) 0.56", "−51.9%")), rt[rt.find("Tuned, untuned"):][:900])
    check("...each strategy's trades kept, AUC per half and 40% halt margin",
          "406 / 406" in rt and "739 / 739" in rt and "0.50 · 0.52 · 0.50" in rt and "32.4pp" in rt and "35.6pp" in rt)
    check("growth and drawdown charts with legends, a tooltip layer and a table view",
          r.count('<svg class="rs-chart"') >= 4 and '<i class="sw s1"></i>tuned book' in r and '<i class="sw s0 dash"></i>untuned book' in r
          and 'class="sw s2"></i>SPY' in r and 'data-tip="' in r and r.count('<details class="tr-tbl">') >= 4)
    check("a blend draws each sleeve's own drawdown (the line the halt reads)", "Drawdown: tom" in r and "Drawdown: dip_n10" in r)
    check("what changed vs the run before", "What changed vs" in r and J1 in r and "label.mode" in r and "relative" in rt and "policy.sizing" in r)
    check("promote is a proposal, unseal a confirmed, named, once-only action",
          'data-ml="promote"' in r and "never switches a shadow or the live book" in rt
          and 'data-ml="unseal" data-strategy="tom"' in r and 'data-ml="unseal" data-strategy="dip_n10"' in r)
    check("a single-strategy run says its drawdown is the halt's line", "One strategy: this is its sleeve" in o["result1"])
    pt = text(o["post"])
    check("a result after unsealing is labelled, at the top", "POST-UNSEAL" in o["post"][:o["post"].index('class="rs-heads"')]
          and "POST-UNSEAL: read the holdout" in pt and "unsealed: tom" in pt and 'data-strategy="tom"' not in o["post"])
    check("...and its warnings are shown", "FRED VIXCLS could not be fetched" in pt)
    check("a result has a deep link", o["linkResult"]["view"] == {"page": "result", "job": J2}
          and f"ml=result&job={J2}" in o["linkResult"]["query"], o["linkResult"])

    # unseal and promote
    dlg = text(o["dialog"])
    check("the unseal dialog names the consequence", "cannot be undone" in dlg and "every later tom result is labelled POST-UNSEAL" in dlg
          and "once per strategy" in dlg and 'data-ml="unseal-go" disabled' in o["dialog"])
    check("...and posts the strategy, the reason and the dialog's confirmation",
          o["unsealPost"] == [{"method": "POST", "ctype": "application/json", "action": "unseal", "strategy": "tom",
                               "reason": "pre-registered the study first", "confirm": "unseal tom"}], o["unsealPost"])
    check("promote shows what it will file before filing", o["promoteBefore"] == ["promote_preview"]
          and "Owner decision (research only, nothing has changed)" in o["promoteDialog"] and "proposed" in o["promoteDialog"])
    check("...and files only on the second click", o["promoteAfter"] == ["promote_preview", "promote"] and "Filed: it waits for you" in o["promoteFiled"])

    # (4) compare
    c, ct = o["compare"], text(o["compare"])
    check("compare puts runs side by side, honesty included", "Side by side" in c and "0.41 / 0.45" in ct and "0.56 / 0.58" in ct
          and "Holm p" in ct and "trials of its strategy" in ct and c.count('<svg class="rs-chart"') == 1
          and '<i class="sw s1"></i>' in c and '<i class="sw s2"></i>' in c)
    check("...and what differs between their specs", "What differs between the specs" in c and "policy.sizing" in c and "phi" in ct)

    # Escaping and odd shapes.
    for k in ("escaped", "escapedForm"):
        check(f"trader's text is text, never markup ({k})", "<img src=x" not in o[k] and "&lt;img src=x" in o[k])
    bad = [k for k in ("runs", "form", "result", "result1", "post", "compare", "odd", "noDesc", "formNew")
           if re.search(r"\bNaN\b|\bundefined\b|\[object Object\]", text(o[k]))]
    check("nothing NaN, undefined or [object Object] on any page", not bad, bad)
    check("no console says why", "console unavailable" in o["noDesc"] and "is not in /x yet" in o["noDesc"])
    check("every request was a JSON POST to /api/trader/ml",
          all(p.get("method") == "POST" and p.get("ctype") == "application/json" for p in o["posts"]) and not any("url" in p for p in o["posts"]))
    check("review fix: a pending result or curves is never kept (re-asked until the run is done)", o["pendingKept"] is False)
    check("review fix: promote reports Filed only when trader says filed: true",
          "Not filed:" in o["promoteFailed"] and "Filed: it waits" not in o["promoteFailed"] and "nothing was filed" in o["promoteFailed"])
    check("review fix: a double tap files one proposal and unseals once",
          o["promoteAfter"].count("promote") == 1 and o["unsealTwice"] == 1, (o["promoteAfter"], o["unsealTwice"]))
    check("review fix: a poll doesn't redraw over an open dialog", o["pollUnderDialog"] == "MARK")
    check("review fix: compare draws a result with no spec instead of throwing",
          not o["compareNoSpec"].startswith("THREW") and "Side by side" in o["compareNoSpec"], o["compareNoSpec"][:200])
    check("review fix: when a run ends, every result is read again (its trials and Holm p move)",
          J1 in o["rereadAfterEnd"] and J2 in o["rereadAfterEnd"], o["rereadAfterEnd"])
    check("review fix: a form group the owner opened stays open", '<details class="ml-g" data-group="label" open>' in o["groupOpen"])
    check("review fix: a deep link to a run, with the tab open, reads it at once", J1 in o["deepWhileOpen"], o["deepWhileOpen"])
    check("review fix: the runs list shows each run's Holm p and trials beside its Sharpe",
          "Holm p 1.000 · 18 trials" in o["runsHonest"] and "Holm p 1.000 · 10 trials" in o["runsHonest"], text(o["runsHonest"])[:600])
    thr = re.search(r'<input id="ml-policy-threshold"[^>]*>', o["form"]).group(0)
    cost = re.search(r'<input id="ml-label-cost_bp"[^>]*>', o["form"]).group(0)
    check("review fix: a lever that can go negative gets no decimal keypad (no minus key on an iPhone)",
          "inputmode" not in thr and 'inputmode="decimal"' in cost, (thr, cost))
    p = outs["375"]
    check("on a phone it draws the same pages", "one of 18 trials" in text(p["result"]) and 'data-lever="model.kind"' in p["form"])
