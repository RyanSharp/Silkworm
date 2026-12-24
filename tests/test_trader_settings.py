"""The Trader page's Settings card (trader_settings.py; visualizer
/api/trader/settings; the page's stHtml/stSave): values only the owner types,
written to trader's .env under an allowlist, backed up first, and never sent
back anywhere. Every value here is fake, built at run time."""

from harness import *  # noqa: F401,F403

import contextlib
import io
import logging
import re
import stat
import threading as _threading
import urllib.error
import urllib.request

# Fakes, assembled so no secret-shaped literal sits in the source.
FAKE_EMAIL = "owner.fake" + "@" + "example.com"
FAKE_TOKEN = "sk-" + "ant-" + "oat01-" + "Zq7" * 14
OTHER_SECRET = "fake" + "-api-" + "key-" + "9" * 12

ENV_TEXT = ("# trader settings\n"
            f"ANTHROPIC_API_KEY={OTHER_SECRET}\n"
            "BROKER=ibkr\n"
            "export MOMENTUM_UNIVERSE=static\n"
            "IBKR_PORT=4002")          # no final newline, as a hand-edited file may be


def _trader(tmp: Path = None) -> Path:
    root = Path(tmp or tempfile.mkdtemp()) / "trader"
    (root / "data").mkdir(parents=True)
    (root / ".env").write_text(ENV_TEXT)
    os.chmod(root / ".env", 0o644)
    return root


def _mode(p: Path) -> int:
    return stat.S_IMODE(p.stat().st_mode)


def test_trader_settings_validate_and_mask():
    import trader_settings as S
    print("\nthe card's fields: a plausible email, a setup-token, and a masked hint")
    check("an email is accepted", S.valid_email(FAKE_EMAIL))
    check("non-emails are refused", not any(S.valid_email(x) for x in (
        "", "owner", "a@b", "a b@example.com", 'a"@example.com', "a@example.com\nX=1",
        "a@example..com", "@example.com", "x" * 70 + "@example.com")))
    check("a setup-token is accepted", S.valid_token(FAKE_TOKEN))
    check("anything else as a token is refused", not any(S.valid_token(x) for x in (
        "", "sk-ant-short", "hello world", FAKE_TOKEN + "\nX=1", FAKE_TOKEN + '"', "ghp_" + "a" * 40)))
    check("the hint is the first letter and the domain", S.mask_email("TraderJoe research " + FAKE_EMAIL) == "o…@example.com",
          S.mask_email(FAKE_EMAIL))
    check("edgar writes one key, with the prefix",
          S.updates_for("edgar", " " + FAKE_EMAIL + " ") == {"EDGAR_USER_AGENT": "TraderJoe research " + FAKE_EMAIL})
    check("claude writes the token and the headless backend",
          S.updates_for("claude", FAKE_TOKEN) == {"LLM_BACKEND": "headless", "CLAUDE_CODE_OAUTH_TOKEN": FAKE_TOKEN})
    for field, bad in (("edgar", "not-an-email " + OTHER_SECRET), ("claude", OTHER_SECRET), ("nope", FAKE_TOKEN)):
        try:
            S.updates_for(field, bad)
            check(f"{field}: refused", False)
        except S.Refused as e:
            check(f"{field}: refused, without the value in the reason", bad not in str(e) and OTHER_SECRET not in str(e), str(e))


def test_trader_settings_save_backs_up_and_changes_only_its_lines():
    import trader_settings as S
    print("\na save backs .env up (0600, dated), rewrites only its lines, atomically, at 0600")
    root = _trader()
    env = root / ".env"
    before = env.read_bytes()
    r = S.save(root, "edgar", FAKE_EMAIL, clock=lambda: 1766600000.0)
    check("the save worked", r.get("ok"), r)
    backups = sorted((root / "data" / "env-backups").glob("env.*.bak"))
    check("one dated backup under data/env-backups/", len(backups) == 1
          and re.fullmatch(r"env\.\d{8}-\d{6}\.bak", backups[0].name), [b.name for b in backups])
    check("the backup is the file as it was, readable only by the owner",
          backups[0].read_bytes() == before and _mode(backups[0]) == 0o600, oct(_mode(backups[0])))
    check("the backup folder is private", _mode(root / "data" / "env-backups") == 0o700)
    after = env.read_text()
    check(".env is now 0600", _mode(env) == 0o600, oct(_mode(env)))
    check("every other line is byte-for-byte as it was",
          after.startswith(ENV_TEXT + "\n") and after.count(OTHER_SECRET) == 1, after)
    check("the contact line is added, quoted",
          after.endswith(f'EDGAR_USER_AGENT="TraderJoe research {FAKE_EMAIL}"\n'), after[-80:])
    check("no temp file is left beside .env", sorted(p.name for p in root.iterdir()) == [".env", "data"],
          sorted(p.name for p in root.iterdir()))
    # A second save of the same key changes that line in place.
    other = "second" + "@" + "example.org"
    r2 = S.save(root, "edgar", other, clock=lambda: 1766600000.0)
    after2 = env.read_text()
    check("a second save rewrites the line in place, never a second line",
          r2.get("ok") and after2.count("EDGAR_USER_AGENT") == 1 and other in after2 and FAKE_EMAIL not in after2)
    check("and makes its own backup (same second: a -1 name)",
          len(list((root / "data" / "env-backups").glob("env.*.bak"))) == 2)
    r3 = S.save(root, "claude", FAKE_TOKEN)
    after3 = env.read_text()
    check("the login writes its token and LLM_BACKEND=headless",
          r3.get("ok") and f"CLAUDE_CODE_OAUTH_TOKEN={FAKE_TOKEN}\n" in after3 and "LLM_BACKEND=headless\n" in after3)
    check("an existing `export` line keeps its export", "export MOMENTUM_UNIVERSE=static\n" in after3)
    # dotenv reads back what was meant.
    try:
        from dotenv import dotenv_values
        vals = dotenv_values(env)
        check("python-dotenv (what trader uses) reads the values as meant",
              vals.get("EDGAR_USER_AGENT") == "TraderJoe research " + other
              and vals.get("CLAUDE_CODE_OAUTH_TOKEN") == FAKE_TOKEN and vals.get("LLM_BACKEND") == "headless"
              and vals.get("ANTHROPIC_API_KEY") == OTHER_SECRET)
    except ImportError:
        check("python-dotenv is installed in the test interpreter", False)


def test_trader_settings_concurrent_saves_lose_nothing():
    import trader_settings as S
    print("\nsaves arriving together run one at a time: none fails, none undoes another")
    root = _trader()
    results = []
    def one(i):
        field, value = (("edgar", f"n{i}@example.com") if i % 2 else ("claude", FAKE_TOKEN[:-2] + f"{i:02d}"))
        results.append(S.save(root, field, value))
    ts = [_threading.Thread(target=one, args=(i,)) for i in range(12)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(30)
    text = (root / ".env").read_text()
    check("every save worked", len(results) == 12 and all(r.get("ok") for r in results),
          [r.get("error") for r in results if not r.get("ok")])
    check("each key is on one line, every other line intact", text.count("EDGAR_USER_AGENT=") == 1
          and text.count("CLAUDE_CODE_OAUTH_TOKEN=") == 1 and text.count("LLM_BACKEND=") == 1
          and text.startswith(ENV_TEXT + "\n"), text)
    check("one backup per save", len(list((root / "data" / "env-backups").glob("env.*.bak"))) == 12)
    check("no temp file is left", not list(root.glob(".env.settings-*")))


def test_trader_settings_refuses_any_other_key():
    import trader_settings as S
    print("\nonly the allowlisted keys can ever be written; a refusal writes nothing")
    root = _trader()
    env = root / ".env"
    before = env.read_bytes()
    for updates in ({"MOMENTUM_UNIVERSE": "pit"}, {"ANTHROPIC_API_KEY": "x" * 20},
                    {"EDGAR_USER_AGENT": "ok", "IBKR_PORT": "4001"}, {"LLM_BACKEND": "a\nIBKR_PORT=1"},
                    {"EDGAR_USER_AGENT": 'a"b'}, {}):
        try:
            S.write_keys(root, updates)
            check(f"{sorted(updates)}: refused", False)
        except S.Refused:
            check(f"{sorted(updates)}: refused", True)
    check("nothing changed and nothing was backed up", env.read_bytes() == before
          and not (root / "data" / "env-backups").exists())
    check("the allowlist is exactly three keys",
          S.ALLOWED_KEYS == {"EDGAR_USER_AGENT", "LLM_BACKEND", "CLAUDE_CODE_OAUTH_TOKEN"})
    # A key set twice, a symlinked .env or backup folder: fix by hand.
    (root / ".env").write_text("EDGAR_USER_AGENT=a\nEDGAR_USER_AGENT=b\n")
    r = S.save(root, "edgar", FAKE_EMAIL)
    check("a key on two lines is refused", not r["ok"] and "2 lines" in r["error"], r)
    root2 = _trader()
    (root2 / "data" / "env-backups").symlink_to(tempfile.mkdtemp())
    r = S.save(root2, "edgar", FAKE_EMAIL)
    check("a symlinked backup folder is refused", not r["ok"] and "symlink" in r["error"], r)
    root3 = _trader()
    real = root3 / "real.env"
    real.write_text("X=1\n")
    (root3 / ".env").unlink()
    (root3 / ".env").symlink_to(real)
    r = S.save(root3, "edgar", FAKE_EMAIL)
    check("a symlinked .env is refused", not r["ok"] and real.read_text() == "X=1\n", r)


def test_trader_settings_status_never_holds_a_value():
    import trader_settings as S
    print("\nthe card's status: set / not set, when, a masked hint -- never a value")
    root = _trader()
    s0 = S.status(root)
    check("nothing set yet", s0["ok"] and not s0["edgar"]["set"] and not s0["claude"]["set"]
          and s0["env_private"] is False, s0)
    S.save(root, "edgar", FAKE_EMAIL)
    r = S.save(root, "claude", FAKE_TOKEN)
    s = S.status(root)
    blob = json.dumps(s) + json.dumps(r)
    check("both set, with when, the contact masked", s["edgar"]["set"] and s["edgar"]["at"]
          and s["edgar"]["hint"] == "o…@example.com" and s["claude"]["set"] and s["claude"]["headless"]
          and s["env_private"], s)
    check("no value, not the email, not the token, not another key's secret, in status or the save's answer",
          FAKE_EMAIL not in blob and FAKE_TOKEN not in blob and FAKE_TOKEN[8:30] not in blob
          and OTHER_SECRET not in blob and "owner.fake" not in blob, blob)
    saved = (root / "data" / "env-backups" / S.SAVED).read_text()
    check("the saved-at record holds times only", FAKE_EMAIL not in saved and FAKE_TOKEN not in saved
          and set(json.loads(saved)) == {"edgar", "claude"}, saved)
    # Set by hand, before the card: set, no time, and no email in it is said.
    root2 = _trader()
    (root2 / ".env").write_text('EDGAR_USER_AGENT="TraderJoe research"\n')
    s2 = S.status(root2)["edgar"]
    check("a contact set by hand without an email is flagged", s2["set"] and not s2["contact"] and not s2["at"], s2)


def _server(root: Path, owner):
    import visualizer as V
    saved = (V.trader_cwd, V.bot_call, V.Handler._owner)
    asked = []
    V.trader_cwd = lambda: str(root)
    V.bot_call = lambda path, payload, timeout=1.0: asked.append((path, json.loads(json.dumps(payload)))) or {
        "ok": True, "task": {"id": "tsk_0123456789"}}
    if owner is not None:
        V.Handler._owner = lambda self: owner
    srv = V.make_server("127.0.0.1", 0)
    _threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def call(body=None, method="POST", headers=None):
        h = dict({"Content-Type": "application/json"}, **(headers or {}))
        r = urllib.request.Request(base + "/api/trader/settings", headers=h, method=method,
                                   data=json.dumps(body).encode() if body is not None else None)
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, resp.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def stop():
        srv.shutdown()
        V.trader_cwd, V.bot_call, V.Handler._owner = saved
    return call, asked, stop


@contextlib.contextmanager
def _captured():
    """Everything the process says meanwhile: stdout, stderr and logging."""
    out = io.StringIO()
    h = logging.StreamHandler(out)
    root = logging.getLogger()
    root.addHandler(h)
    level = root.level
    root.setLevel(logging.DEBUG)
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            yield out
    finally:
        root.removeHandler(h)
        root.setLevel(level)


def test_trader_settings_route_owner_only_and_never_echoes():
    sys.argv = ["x"]
    import visualizer as V
    print("\n/api/trader/settings: POST from the owner only; no answer, log or task holds a value")
    root = _trader()
    env = root / ".env"
    before = env.read_bytes()
    # A plain loopback caller -- the CLI, an agent in a Silkworm turn -- is no owner.
    call, asked, stop = _server(root, owner=None)
    try:
        with _captured() as out:
            c, body = call({"action": "save", "field": "edgar", "value": FAKE_EMAIL})
            c2, body2 = call({"action": "refresh"})
        check("a loopback (agent) save is refused and writes nothing",
              '"ok": false' in body and env.read_bytes() == before
              and not (root / "data" / "env-backups").exists(), body)
        check("so is a loopback refresh", '"ok": false' in body2 and not asked, body2)
        check("the refusal's log line holds no value", FAKE_EMAIL not in out.getvalue(), out.getvalue())
        (root / ".env").write_text(ENV_TEXT + f'\nEDGAR_USER_AGENT="TraderJoe research {FAKE_EMAIL}"\n')
        c3, got3 = call(method="GET")
        g3 = json.loads(got3)
        check("a loopback GET learns set / not set, not even the masked contact",
              c3 == 200 and g3["edgar"]["set"] and g3["edgar"]["hint"] == "" and "example.com" not in got3, got3)
        (root / ".env").write_bytes(before)
    finally:
        stop()
    call, asked, stop = _server(root, owner=("you@example.com", ""))
    try:
        with _captured() as out:
            c, body = call({"action": "save", "field": "edgar", "value": FAKE_EMAIL})
            check("the owner's save works", c == 200 and '"ok": true' in body
                  and FAKE_EMAIL in env.read_text(), body)
            c, body_tok = call({"action": "save", "field": "claude", "value": FAKE_TOKEN})
            check("so does the login", '"ok": true' in body_tok and FAKE_TOKEN in env.read_text(), body_tok)
            c, bad = call({"action": "save", "field": "claude", "value": OTHER_SECRET})
            check("a bad value is refused without being echoed", '"ok": false' in bad and OTHER_SECRET not in bad, bad)
            c, other = call({"action": "save", "field": "ANTHROPIC_API_KEY", "value": FAKE_TOKEN})
            check("a field that isn't on the card is refused", '"ok": false' in other
                  and env.read_text().count(OTHER_SECRET) == 1, other)
            c, got = call(method="GET")
            check("GET answers status, the owner with the masked contact", c == 200 and '"set": true' in got
                  and json.loads(got)["edgar"]["hint"] == "o…@example.com", got)
            c, ref = call({"action": "refresh", "value": FAKE_TOKEN, "goal": "echo " + FAKE_EMAIL})
            check("the refresh queues the fixed trader task, nothing the page sent",
                  '"ok": true' in ref and "tsk_0123456789" in ref and len(asked) == 1
                  and asked[0][0] == "/tasks" and asked[0][1]["project"] == "trader"
                  and asked[0][1]["state"] == "queued" and asked[0][1]["role"] == "assistant", asked)
        said = out.getvalue()
        answers = body + body_tok + bad + other + got + ref
        task_text = json.dumps(asked)
        for name, text in (("an answer", answers), ("the logs", said), ("the queued task", task_text)):
            check(f"no value in {name}", FAKE_EMAIL not in text and FAKE_TOKEN not in text
                  and FAKE_TOKEN[12:40] not in text and OTHER_SECRET not in text, text[:600])
        check("the refresh goal is the fixed one", asked[0][1]["goal"] == V.trader_settings.REFRESH_GOAL)
        import scoping
        check("and passes the filing rules", scoping.validate(V.trader_settings.REFRESH_GOAL) == "")
    finally:
        stop()
    # Through serve, the dashboard's cross-site and Tailscale gates come first.
    saved = (V.proxied, V.tailnet_refusal)
    call, asked, stop = _server(root, owner=("you@example.com", ""))
    try:
        V.proxied = lambda h: True
        V.tailnet_refusal = lambda h: ""
        mark = env.read_bytes()
        c, _ = call({"action": "save", "field": "edgar", "value": FAKE_EMAIL},
                    headers={"Sec-Fetch-Site": "cross-site", "Origin": "https://evil.example"})
        check("a cross-site POST through serve is refused (CSRF)", c == 403 and env.read_bytes() == mark, c)
        V.tailnet_refusal = lambda h: "Refused: not the owner's login"
        c, _ = call({"action": "save", "field": "edgar", "value": FAKE_EMAIL}, headers={"Sec-Fetch-Site": "same-origin"})
        check("someone else's Tailscale login is refused", c == 403 and env.read_bytes() == mark, c)
    finally:
        V.proxied, V.tailnet_refusal = saved
        stop()


SETTINGS_DRIVER = r"""
// The Settings tab, drawn and saved with the page's own functions against a stub DOM.
const fs = require("fs");
const src = fs.readFileSync(process.argv[2], "utf8");
const [email, token] = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
process.on("unhandledRejection", e => { console.error(e); process.exit(1); });
function el(id) {
  return {id, textContent: "", value: "", innerHTML: "", style: {}, dataset: {}, children: [], className: "",
    attrs: {}, setAttribute(k, v) { this.attrs[k] = v; }, getAttribute(k) { return this.attrs[k]; },
    classList: {add() {}, remove() {}, toggle() {}, contains() { return false; }},
    appendChild(c) { return c; }, addEventListener() {}, querySelector() { return null; },
    querySelectorAll() { return []; }, focus() {}};
}
const els = {};
const byId = id => els[id] || (els[id] = el(id));
globalThis.document = {getElementById: byId, createElement: () => el("new"), hidden: false,
  querySelector: () => null, querySelectorAll: () => [], addEventListener() {}, body: el("body")};
globalThis.window = {addEventListener() {}, location: {search: ""}, innerWidth: 1280};
globalThis.setInterval = () => 0;
globalThis.setTimeout = () => 0;
const posted = [];
const status = {ok: true, env: true, env_private: true,
  edgar: {set: true, at: "2026-12-24T10:00:00-0800", hint: "o…@example.com", contact: true},
  claude: {set: true, at: "2026-12-24T10:01:00-0800", headless: true}};
globalThis.fetch = async (url, opts) => {
  if (opts && opts.method === "POST" && url === "/api/trader/settings") posted.push({url, body: JSON.parse(opts.body)});
  let out = {ok: true};
  if (url === "/api/trader/settings" && opts && opts.method === "POST")
    out = JSON.parse(opts.body).action === "save" ? {ok: true, backup: "env.20261224-100000.bak", status}
        : {ok: true, task: "tsk_0123456789"};
  else if (url === "/api/trader/settings") out = {ok: true, env: true, env_private: false,
    edgar: {set: false}, claude: {set: false}};
  if (url.startsWith("/api/sessions")) out = {sessions: [], slack: {}};
  if (url.startsWith("/api/stats")) out = {total_cost: 0, cache_rate: null, threads: 0, days: [], models: []};
  return {status: 200, headers: {get: () => null}, json: async () => out};
};
(0, eval)(src + `;globalThis.__t = {traderHtml, trTab, stSave, stRefresh, refreshSettings, toggleTrader, TRADER_TABS};`);
const T = globalThis.__t, tick = () => new Promise(r => setImmediate(r));
(async () => {
  const out = {};
  out.tabs = T.TRADER_TABS.map(x => x[0]);
  out.empty = T.traderHtml(null, 0, "settings");
  T.toggleTrader();
  T.trTab("settings");
  await T.refreshSettings();
  for (let i = 0; i < 10; i++) await tick();
  out.notSet = T.traderHtml(null, 0, "settings");
  // The owner types, a poll comes, then they save.
  byId("trbody").innerHTML = out.notSet;
  byId("st-edgar").value = email;
  await T.refreshSettings();
  out.typedSurvives = byId("st-edgar").value === email;
  await T.stSave("edgar");
  out.inputCleared = byId("st-edgar").value;
  byId("st-claude").value = token;
  await T.stSave("claude");
  out.tokenCleared = byId("st-claude").value;
  out.msg = byId("st-msg").innerHTML;
  out.states = byId("st-edgar-state").innerHTML + "|" + byId("st-claude-state").innerHTML;
  await T.stRefresh();
  out.refreshMsg = byId("st-msg").innerHTML;
  out.full = T.traderHtml(null, 0, "settings");
  out.posted = posted;
  out.everything = JSON.stringify(Object.values(els).map(e => e.innerHTML + "|" + e.textContent));
  console.log(JSON.stringify(out));
})();
"""


def test_trader_settings_page_sends_once_and_shows_nothing_back():
    sys.argv = ["x"]
    import visualizer as V
    print("\nthe Settings tab: the value goes out once, the field is cleared, nothing is drawn back")
    js = re.search(r"<script>(.*?)</script>", V.PAGE, re.S).group(1)
    check("the Settings tab button is on the page",
          '''<button id="trtab-settings" class="tr-tab" role="tab" onclick="trTab('settings')">Settings</button>''' in V.PAGE)
    check("the login field is a password field, never autofilled",
          'id="st-claude" type="password" autocomplete="off"' in js and "<form" not in js[js.index("function stHtml"):js.index("function stDraw")])
    node = shutil.which("node")
    if not node:
        node_missing("cannot run the page's own javascript")
        return
    d = Path(tempfile.mkdtemp())
    (d / "dash.js").write_text(js)
    (d / "drive.js").write_text(SETTINGS_DRIVER)
    (d / "vals.json").write_text(json.dumps([FAKE_EMAIL, FAKE_TOKEN]))
    p = subprocess.run([node, str(d / "drive.js"), str(d / "dash.js"), str(d / "vals.json")],
                       capture_output=True, text=True, timeout=60, env=dict(os.environ, TZ="America/Los_Angeles"))
    if p.returncode != 0:
        check("the Settings tab's javascript runs", False, p.stderr.strip()[-800:])
        return
    o = json.loads(p.stdout)
    check("Settings is the last Trader tab", o["tabs"][-1] == "settings", o["tabs"])
    check("before any answer it says it's reading", "reading…" in o["empty"], o["empty"][:300])
    check("not set: both fields say so, and the file's loose mode is flagged",
          o["notSet"].count("not set</span>") == 2 and "isn't mode 0600" in o["notSet"], o["notSet"][:1500])
    check("a poll while typing leaves the typed value in place", o["typedSurvives"])
    check("each field is cleared once sent", o["inputCleared"] == "" and o["tokenCleared"] == "")
    posts = [x["body"] for x in o["posted"]]
    check("each value was posted once, to the settings route",
          posts[:2] == [{"action": "save", "field": "edgar", "value": FAKE_EMAIL},
                        {"action": "save", "field": "claude", "value": FAKE_TOKEN}]
          and all(x["url"] == "/api/trader/settings" for x in o["posted"]), posts)
    check("after a save: set, when, the masked contact, the backup and a refresh button",
          "o…@example.com" in o["states"] and o["states"].count("set</span>") == 2
          and "env.20261224-100000.bak" in o["msg"] and "stRefresh()" in o["msg"], o["states"] + o["msg"])
    check("the refresh posts no value", posts[2] == {"action": "refresh"} and "Queued tsk_0123456789" in o["refreshMsg"],
          posts[2:])
    check("no value is drawn anywhere on the page",
          FAKE_EMAIL not in o["everything"] and FAKE_TOKEN not in o["everything"]
          and FAKE_EMAIL not in o["full"] and FAKE_TOKEN not in o["full"])
