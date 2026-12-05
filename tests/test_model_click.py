"""A .scad or .stl clicked in the dashboard opens in the Playground's 3D viewer
(modelclick.py; bot.open_model_file; visualizer /api/models; the page's
openModelFile and its chips) instead of downloading."""

from harness import *  # noqa: F401,F403

import hashlib
import re
import struct as _struct
import threading as _threading


def _cube_stl() -> bytes:
    out = bytearray(b"cube".ljust(80, b" ")) + _struct.pack("<I", 1)
    out += _struct.pack("<12fH", 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0)
    return bytes(out)


def _fake_openscad(work: Path) -> Path:
    """OpenSCAD's stand-in: run in the .scad's folder as the real one is. An
    `include <x>` / `use <x>` it cannot find beside the file fails as
    OpenSCAD does; BROKEN is a parse error; else one triangle. Each call is
    logged, with the folder it ran in."""
    cube = work / "cube.stl"
    cube.write_bytes(_cube_stl())
    sh = work / "openscad"
    sh.write_text(f"""#!/bin/sh
out=""
while [ $# -gt 1 ]; do
  if [ "$1" = "-o" ]; then out="$2"; fi
  shift
done
src="$1"
echo "$src" >> "{work}/calls.log"
for inc in $(grep -oE '^ *(include|use) *<[^>]*>' "$src" | sed -E 's/.*<(.*)>/\\1/'); do
  if [ ! -f "$inc" ]; then
    echo "WARNING: Can't open include file '$inc'." >&2
    echo "ERROR: Ignoring unknown variable 'w' in file $src, line 2" >&2
    exit 1
  fi
done
if grep -q BROKEN "$src"; then
  echo "ERROR: Parser error: syntax error in file $src, line 2 <script>x</script>" >&2
  exit 1
fi
sleep 0.2
cp "{cube}" "$out"
""")
    sh.chmod(0o755)
    return sh


def _calls(work: Path) -> int:
    f = work / "calls.log"
    return len(f.read_text().splitlines()) if f.exists() else 0


def test_open_file_renders_publishes_once_and_says_why_not():
    import mocks
    import modelclick
    print("\na clicked .scad is rendered and published once; the same bytes open that model again")
    work = Path(tempfile.mkdtemp())
    fake = str(_fake_openscad(work))
    art = work / "artifacts" / "D1__1.1"
    art.mkdir(parents=True)
    params = art / "1700000000-params.scad"
    params.write_text("w = 20;\n")
    riser = art / "1700000001-riser block.scad"
    riser.write_text("include <params.scad>\ncube([w, 10, 5]);\n")
    lone = art / "1700000002-lone.scad"
    lone.write_text("include <missing.scad>\ncube(w);\n")
    broken = art / "1700000003-broken.scad"
    broken.write_text("BROKEN\n")
    stl = art / "1700000004-tray.stl"
    stl.write_bytes(_cube_stl())
    notes = art / "1700000005-notes.txt"
    notes.write_text("hi")
    pruned = art / "1700000006-old.scad"
    pruned.write_text("cube(1);")
    rec = lambda p, name, ts, **kw: dict({"name": name, "path": str(p), "ts": ts, "direction": "out"}, **kw)
    sessions = {"D1:1.1": {"project": "benji", "files": [
        rec(params, "params.scad", 1), rec(riser, "riser block.scad", 2), rec(lone, "lone.scad", 3),
        rec(broken, "broken.scad", 4), rec(stl, "tray.stl", 5), rec(notes, "notes.txt", 6),
        rec(pruned, "old.scad", 7, pruned=8)]}}
    st = mocks.MockStore(work / "mocks")
    go = lambda p, **kw: modelclick.open_file(
        str(p), sessions, st, **dict({"project": "benji", "thread": "D1:1.1", "openscad": fake}, **kw))

    a = go(riser)
    check("first click: rendered and published, titled by the name it was sent with",
          a.get("ok") and not a["reused"] and a["title"] == "riser block" and a["version"] == 1
          and a["project"] == "benji" and a["link"] == f"/?view=playground&mock={a['id']}&v=1", a)
    m = st.get(a["id"]) or {}
    v = (m.get("versions") or [{}])[-1]
    check("as a 3D model of one part, by the dashboard, in its thread",
          m.get("kind") == "model" and [p["name"] for p in v.get("parts") or []] == ["riser-block"]
          and v.get("by") == "dashboard" and m.get("thread") == "D1:1.1", v)
    check("its source is recorded: the path and the sha256 of its bytes",
          v.get("source") == {"path": str(riser), "sha256": hashlib.sha256(riser.read_bytes()).hexdigest()},
          v.get("source"))
    check("its include was found beside it under the name it was sent with (one OpenSCAD run)",
          _calls(work) == 1, (work / "calls.log").read_text())

    b = go(riser)
    check("a repeat click opens the same model and version, rendering nothing",
          b.get("ok") and b["reused"] and (b["id"], b["version"]) == (a["id"], 1) and _calls(work) == 1, b)
    riser.write_text("include <params.scad>\ncube([w, 12, 5]);\n")
    c = go(riser)
    check("the file changed: a new version of the same model",
          c.get("ok") and not c["reused"] and c["id"] == a["id"] and c["version"] == 2 and _calls(work) == 2, c)
    check("and its old bytes still find version 1",
          mocks.find_source(st.load(), str(riser), v["source"]["sha256"]) == (a["id"], 1))

    n0 = len(st.load())
    e = go(broken)
    check("a broken .scad: OpenSCAD's own words come back, nothing published",
          not e.get("ok") and "OpenSCAD could not render broken.scad" in e["error"]
          and "Parser error: syntax error" in e.get("output", "") and len(st.load()) == n0, e)
    check("its scratch folder's path is not in what it said, however it was spelled",
          "silkworm-model-" not in e["output"] and "/private" not in e["output"], e["output"])
    e2 = go(lone)
    check("an include the thread doesn't hold fails as OpenSCAD says",
          not e2.get("ok") and "Can't open include file 'missing.scad'" in e2.get("output", ""), e2)

    t = go(stl, openscad=None)
    check("an .stl opens with no OpenSCAD at all",
          t.get("ok") and t["title"] == "tray" and (st.get(t["id"]) or {}).get("kind") == "model", t)
    check("a file no thread names is refused",
          go(work / "elsewhere.scad") == {"ok": False, "error": "not a file of any thread"})
    check("so is a thread's file that is not a model", "not a .scad or .stl" in go(notes).get("error", ""))
    check("and one pruned from disk", "no longer on disk" in go(pruned).get("error", ""))
    riser.write_text("include <params.scad>\ncube([w, 14, 5]);\n")
    check("a .scad with no OpenSCAD says it isn't installed",
          "OpenSCAD is not installed" in go(riser, openscad=None).get("error", ""))

    # Two clicks at once on a new file: one render, both opening it.
    riser.write_text("include <params.scad>\ncube([w, 16, 5]);\n")
    before, got = _calls(work), []
    ths = [_threading.Thread(target=lambda: got.append(go(riser))) for _ in range(2)]
    for th in ths:
        th.start()
    for th in ths:
        th.join(30)
    check("two clicks at once render it once and open the same version",
          len(got) == 2 and all(x.get("ok") for x in got) and len({(x["id"], x["version"]) for x in got}) == 1
          and sorted(x["reused"] for x in got) == [False, True] and _calls(work) == before + 1, got)


def test_an_older_file_renders_with_the_helpers_sent_beside_it():
    import mocks
    import modelclick
    print("\nan older .scad renders with the params it was sent with, not ones sent later")
    work = Path(tempfile.mkdtemp())
    fake = str(_fake_openscad(work))
    old_p, main, new_p = work / "1-params.scad", work / "2-main.scad", work / "3-params.scad"
    old_p.write_text("w = 1;\n")
    main.write_text("include <params.scad>\ncube(w);\n")
    new_p.write_text("w = 2; BROKEN\n")
    sessions = {"D1:1.1": {"files": [{"name": "params.scad", "path": str(old_p), "ts": 1000},
                                     {"name": "main.scad", "path": str(main), "ts": 1001},
                                     {"name": "params.scad", "path": str(new_p), "ts": 1000 + 86400}]}}
    got = modelclick.companions(sessions["D1:1.1"], str(main), 1001)
    check("only helpers stored by the clicked file's time count", got == [(old_p, "params.scad")], got)
    st = mocks.MockStore(work / "m")
    r = modelclick.open_file(str(main), sessions, st, openscad=fake)
    check("so it renders (the later, broken params is not read)", r.get("ok"), r)


def test_stage_puts_a_file_back_among_its_own():
    import models
    print("\nstaging: the thread's files under the names they were sent with, the newest of a name winning")
    work = Path(tempfile.mkdtemp())
    a1, a2 = work / "1-params.scad", work / "2-params.scad"
    a1.write_text("w = 1;")
    a2.write_text("w = 2;")
    link = work / "3-evil.scad"
    link.symlink_to("/etc/hosts")
    tgt = work / "4-My Part!.scad"
    tgt.write_text("include <params.scad>")
    out = models.stage(tgt, "My Part!.scad", [(a1, "params.scad"), (a2, "params.scad"),
                                              (link, "evil.scad"), (work / "x", "../up.scad"),
                                              (a1, ".hidden.scad"), (a1, "run.sh")], work / "s")
    names = sorted(p.name for p in (work / "s").iterdir())
    check("the target under its part's name, and its sent name; the newest params wins",
          out.name == "My-Part.scad" and (work / "s" / "params.scad").read_text() == "w = 2;"
          and names == ["My Part!.scad", "My-Part.scad", "params.scad"], names)
    other = work / "5-my-part.scad"
    other.write_text("// a helper of the thread's own")
    tgt2 = work / "6-my part.scad"
    tgt2.write_text("include <my-part.scad>")
    out2 = models.stage(tgt2, "my part.scad", [(other, "my-part.scad")], work / "s2")
    check("a helper whose name the part's would take is kept; the part is named apart",
          (work / "s2" / "my-part.scad").read_text() == "// a helper of the thread's own"
          and out2.name == "my-part-part.scad", out2.name)
    check("a part name from anything", models.safe_part("riser block (v2)") == "riser-block-v2"
          and models.safe_part("!!!") == "part")


def test_bot_open_model_file_picks_project_and_thread():
    import mocks
    print("\nbot /mocks open_file: the dashboard's only; the task's or the thread's project")
    work = Path(tempfile.mkdtemp())
    seen = []
    fake_click = types.SimpleNamespace(
        owner_of=__import__("modelclick").owner_of,
        open_file=lambda path, sessions, store, **kw: seen.append((path, kw)) or {"ok": True, "id": "m", "version": 1})
    sessions = {"D1:1.1": {"project": "benji", "files": [{"name": "a.scad", "path": "/x/a.scad"}]},
                "D9:9.9": {"project": "ops", "files": [{"name": "b.scad", "path": "/x/b.scad"}]}}
    ns = lift("handle_mocks", "mock_thread", "open_model_file", MOCKS=mocks.MockStore(work / "m"), mocks=mocks,
              modelclick=fake_click, models=types.SimpleNamespace(openscad_path=lambda: "/bin/openscad"),
              store=types.SimpleNamespace(all=lambda: sessions),
              task_store=types.SimpleNamespace(get=lambda t: {"project": "trader"} if t == "tsk_abc123" else None),
              OPERATOR=types.SimpleNamespace(thread=lambda: "D9:9.9"), log=logging.getLogger("test"),
              absent=("project_store",))
    h = ns["handle_mocks"]
    r = h({"action": "open_file", "path": "/x/a.scad"})
    check("a click opens it, in its thread's project and thread",
          r.get("ok") and seen[-1] == ("/x/a.scad", {"project": "benji", "thread": "D1:1.1", "task": "",
                                                     "openscad": "/bin/openscad"}), seen)
    h({"action": "open_file", "path": "/x/a.scad", "task": "tsk_abc123"})
    check("from a task page, in that task's project", seen[-1][1]["project"] == "trader"
          and seen[-1][1]["task"] == "tsk_abc123", seen[-1])
    h({"action": "open_file", "path": "/x/a.scad", "task": "tsk_nope00"})
    check("a task that isn't one is the thread's", seen[-1][1]["project"] == "benji" and seen[-1][1]["task"] == "")
    h({"action": "open_file", "path": "/x/b.scad"})
    check("never into the operator's thread", seen[-1][1]["thread"] == "" and seen[-1][1]["project"] == "ops")
    n = len(seen)
    r = h({"action": "open_file", "path": "/x/a.scad", "caller_role": "implementor", "caller_task": "tsk_1"})
    check("a turn's request is refused", not r["ok"] and len(seen) == n, r)
    r = h({"action": "open_file", "path": "/etc/passwd"})
    check("a path no thread names is refused", not r["ok"] and len(seen) == n, r)


def test_dashboard_route_is_an_authenticated_post_to_the_bot():
    import urllib.error
    import urllib.request
    print("\n/api/models: an authenticated POST, only for a thread's .scad/.stl, owner-checked through serve")
    sys.argv = ["x"]
    import visualizer as V
    work = Path(tempfile.mkdtemp())
    scad, txt = work / "1-a.scad", work / "2-a.txt"
    scad.write_text("cube(1);")
    txt.write_text("x")
    sess = work / "sessions.json"
    sess.write_text(json.dumps({"D1:1.1": {"files": [{"name": "a.scad", "path": str(scad)},
                                                    {"name": "a.txt", "path": str(txt)}]}}))
    saved = (V.SESSIONS_FILE, V.bot_call, V.proxied, V.tailnet_refusal, V.Handler._owner)
    asked = []
    V.SESSIONS_FILE = sess
    V.bot_call = lambda path, payload, timeout=1.0: asked.append((path, dict(payload), timeout)) or {
        "ok": True, "id": "a-1", "version": 1}
    srv = V.make_server("127.0.0.1", 0)
    _threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def post(body, headers=None, method="POST"):
        h = dict({"Content-Type": "application/json"}, **(headers or {}))
        r = urllib.request.Request(base + "/api/models", headers=h, method=method,
                                   data=json.dumps(body).encode() if method == "POST" else None)
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, json.loads(resp.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    try:
        c, r = post({"path": str(scad), "task": "tsk_abcdef12", "extra": "x"})
        check("a thread's .scad goes to the bot's /mocks open_file, its path and task only",
              c == 200 and r.get("ok") and asked == [("/mocks", {"action": "open_file", "path": str(scad),
                                                                  "task": "tsk_abcdef12"},
                                                      V.models.RENDER_TIMEOUT + 60)], asked)
        asked.clear()
        post({"path": str(scad), "task": "../../x"})
        check("a task that isn't an id is dropped", asked and asked[0][1]["task"] == "", asked)
        asked.clear()
        c, r = post({"path": str(txt)})
        check("a file that isn't a model is refused here", not r["ok"] and not asked, r)
        c, r = post({"path": "/etc/hosts"})
        check("so is a path no thread names", not r["ok"] and not asked, r)
        c, _ = post({}, method="GET")
        check("a GET is not a route", c == 404 and not asked, c)
        mock_like = {"Origin": "null", "Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "cors"}
        c, _ = post({"path": str(scad)}, mock_like)
        check("a mock's (sandboxed frame's) request is refused before any route", c == 403 and not asked, c)
        # Through serve: the owner's alone.
        V.proxied = lambda h: True
        V.tailnet_refusal = lambda h: ""
        V.Handler._owner = lambda self: (None, "not the owner")
        c, r = post({"path": str(scad)}, {"Sec-Fetch-Site": "same-origin"})
        check("through serve, someone not the owner is refused", not r["ok"] and not asked, r)
        V.Handler._owner = lambda self: ("you@example.com", "")
        c, r = post({"path": str(scad)}, {"Sec-Fetch-Site": "same-origin"})
        check("and the owner is let through", r.get("ok") and len(asked) == 1, r)
        c, _ = post({"path": str(scad)}, {"Sec-Fetch-Site": "cross-site", "Origin": "https://evil.example"})
        check("a cross-site POST through serve is refused (CSRF)", c == 403 and len(asked) == 1, c)
        asked.clear()
        V.proxied, V.tailnet_refusal = saved[2], saved[3]
        V.bot_call = lambda path, payload, timeout=1.0: {}
        c, r = post({"path": str(scad)})
        check("no answer from the bot is said, not a blank", not r["ok"] and r["error"], r)
    finally:
        srv.shutdown()
        V.SESSIONS_FILE, V.bot_call, V.proxied, V.tailnet_refusal, V.Handler._owner = saved


def test_page_opens_a_model_file_in_the_viewer():
    import subprocess as _sp
    print("\nthe page: a .scad/.stl chip opens the viewer (progress, the model, or OpenSCAD's error)")
    sys.argv = ["x"]
    import visualizer as V
    node = shutil.which("node")
    if not node:
        check("node is installed (the page's own code is run here)", False)
        return
    js = re.search(r"<script>(.*?)</script>", V.PAGE, re.S).group(1)
    prelude = r"""
const _els = {};
function _cls() { const s = new Set(); return {add(...a){a.forEach(x=>s.add(x))}, remove(...a){a.forEach(x=>s.delete(x))},
  toggle(x, on){ if (on === undefined ? !s.has(x) : on) s.add(x); else s.delete(x); return s.has(x); }, contains(x){return s.has(x)}}; }
function _el(id) {
  if (_els[id]) return _els[id];
  const e = {id, _inner: "", value: "", style: {}, dataset: {}, textContent: "",
    classList: _cls(), appendChild(){}, addEventListener(){}, setAttribute(){}, focus(){},
    clientWidth: 375, clientHeight: 600, querySelector: () => null, querySelectorAll: () => []};
  Object.defineProperty(e, "innerHTML", {get(){ return e._inner; }, set(v){ e._inner = v; }});
  return (_els[id] = e);
}
globalThis.addEventListener = () => {};
globalThis.document = {getElementById: _el, addEventListener(){}, documentElement: {dataset: {theme: "light"}},
  createElement: () => _el("_new"), querySelectorAll: () => [], querySelector: () => null, body: _el("body")};
globalThis.window = globalThis;
globalThis.location = {origin: "http://dash", href: "http://dash/", search: "", pathname: "/"};
globalThis.matchMedia = q => ({matches: false, addEventListener(){}, addListener(){}});
const _posts = [], _gets = [];
let _modelAnswer = null, _release = null;
const _mocks = {ok: true, sandbox: "allow-scripts", projects: ["benji"], mocks: [{id: "riser-1", title: "riser",
  project: "benji", kind: "model", updated: 1, comments: [], thread: "D1:1.1",
  versions: [{v: 1, kind: "model", url: "/mocks/raw/c/riser-1/1/index.html", created: 1, parts: []}]}]};
globalThis.fetch = async (url, opts) => {
  url = String(url);
  if (opts && opts.method === "POST") {
    _posts.push({url, body: JSON.parse(opts.body), ctype: opts.headers["Content-Type"]});
    if (url === "/api/models") { await new Promise(r => { _release = r; }); return {json: async () => _modelAnswer}; }
    return {json: async () => ({ok: true}), headers: {get: () => null}};
  }
  _gets.push(url);
  if (url.startsWith("/api/mocks")) return {status: 200, json: async () => _mocks, headers: {get: () => null}};
  return {status: 200, json: async () => ({sessions: [], tasks: []}), text: async () => "", headers: {get: () => null}};
};
globalThis.setInterval = () => 0;
globalThis.setTimeout = (f, ms) => 0;
globalThis.localStorage = {getItem: () => null, setItem(){}};
process.on("unhandledRejection", e => { console.error(e); });
"""
    drive = r"""
(async () => {
  const out = {};
  const tick = async () => { for (let i = 0; i < 6; i++) await new Promise(r => setImmediate(r)); };
  const f = {name: "riser.scad", path: "/a/1700-riser.scad", exists: true, size: 120, ts: 5, direction: "out"};
  out.chip = attachHtml(f);
  out.stlChip = attachHtml({name: "tray.STL", path: "/a/1-tray.STL", exists: true, size: 9});
  out.txt = attachHtml({name: "notes.txt", path: "/a/1-notes.txt", exists: true, size: 9});
  out.gone = attachHtml({name: "old.scad", path: "/a/1-old.scad", exists: false});
  taskPageId = "tsk_abc123";
  out.taskChip = attachHtml(f, "task");
  out.taskModels = taskModels({created: 0, finished: 100}, [f, {name: "x.png", path: "/a/x.png", exists: true, ts: 5},
    {name: "late.stl", path: "/a/late.stl", exists: true, ts: 9999}]).map(x => x.name);
  out.section = taskPageHtml({id: "tsk_abc123", title: "Riser", role: "implementor", state: "done",
    state_words: "finished", created: 0, finished: 100, timeline: []}, [], [], [f]);

  // The click: progress first, then the model.
  _modelAnswer = {ok: true, id: "riser-1", version: 1, reused: false};
  const p = openModelFile(f.path, "tsk_abc123");
  await tick();
  out.pendingOpen = _el("mockview").classList.contains("open") && _el("mockview").classList.contains("opening");
  out.pendingStage = _el("mvstage").innerHTML;
  out.pendingTitle = _el("mvtitle").innerHTML;
  out.post = _posts.find(x => x.url === "/api/models");
  _release();
  await p;
  await tick();
  out.after = {open: _el("mockview").classList.contains("open"), pending: _el("mockview").classList.contains("opening"),
    model: _el("mockview").classList.contains("model"), stage: _el("mvstage").innerHTML, mock: mockOpen};

  // A broken one: OpenSCAD's own words, escaped, with Try again and Download.
  _modelAnswer = {ok: false, error: "OpenSCAD could not render broken.scad (OpenSCAD exited 1)",
                  output: "ERROR: Parser error in file broken.scad, line 2 <script>x</script>"};
  const q = openModelFile("/a/1700-broken.scad", "");
  await tick();
  out.closedFirst = mockOpen === null;
  _release();
  await q;
  out.err = _el("mvstage").innerHTML;
  out.errOpen = _el("mockview").classList.contains("open") && _el("mockview").classList.contains("opening");

  // Closed while it renders: its answer is not shown.
  _modelAnswer = {ok: true, id: "riser-1", version: 1};
  const s = openModelFile(f.path, "");
  await tick();
  closeMock();
  _release();
  await s;
  out.staleIgnored = !_el("mockview").classList.contains("open") && mockOpen === null
    && !_el("mockview").classList.contains("opening");
  console.log(JSON.stringify(out));
})();
"""
    f = Path(tempfile.mkdtemp()) / "click.js"
    f.write_text(prelude + js + drive)
    r = _sp.run([node, str(f)], capture_output=True, text=True, timeout=60)
    if r.returncode != 0 or not r.stdout.strip():
        check("the page's code runs", False, (r.stderr or r.stdout)[-1500:])
        return
    out = json.loads(r.stdout.strip().splitlines()[-1])
    chip = out["chip"]
    check("a .scad chip is a button that opens it, not a download link",
          'class="fchip mchip"' in chip and 'onclick="openModelFile(this.dataset.path, this.dataset.task)"' in chip
          and 'data-path="/a/1700-riser.scad"' in chip and not chip.startswith("<a"), chip)
    check("and keeps a Download on the chip",
          'class="mdl" href="/download?path=%2Fa%2F1700-riser.scad" download="riser.scad"' in chip, chip)
    check("an .stl (any case) is the same", "openModelFile" in out["stlChip"], out["stlChip"])
    check("any other file still downloads", out["txt"].startswith('<a class="fchip"') and "openModelFile" not in out["txt"])
    check("one no longer on disk opens nothing", "openModelFile" not in out["gone"], out["gone"])
    check("on a task page the chip names the task", 'data-task="tsk_abc123"' in out["taskChip"], out["taskChip"])
    check("the task page lists its run's models", out["taskModels"] == ["riser.scad"], out["taskModels"])
    check("in a 3D models section of chips that open them",
          'data-sec="models"' in out["section"] and "openModelFile" in out["section"], out["section"][-600:])
    check("the click opens the viewer at once, on a progress state",
          out["pendingOpen"] and 'class="mv-busy"' in out["pendingStage"] and "riser.scad" in out["pendingStage"]
          and "riser.scad" in out["pendingTitle"], out["pendingStage"])
    post = out["post"] or {}
    check("through an authenticated JSON POST to /api/models, the path and task only",
          post.get("body") == {"path": "/a/1700-riser.scad", "task": "tsk_abc123"}
          and post.get("ctype") == "application/json", post)
    a = out["after"]
    check("then the model's own viewer, in the sandboxed frame",
          a["open"] and not a["pending"] and a["model"] and a["mock"] and a["mock"]["id"] == "riser-1"
          and a["mock"]["v"] == 1 and 'sandbox="allow-scripts"' in a["stage"]
          and "/mocks/raw/c/riser-1/1/index.html" in a["stage"], a)
    err = out["err"]
    check("a broken .scad shows OpenSCAD's error in the viewer",
          out["errOpen"] and 'class="mv-err"' in err and "OpenSCAD could not render broken.scad" in err
          and "Parser error in file broken.scad, line 2" in err, err)
    check("escaped: its words are never markup", "<script>x" not in err and "&lt;script&gt;" in err, err)
    check("with Try again and Download", "↻ Try again" in err and "/download?path=%2Fa%2F1700-broken.scad" in err, err)
    check("a second click replaces the first's view", out["closedFirst"])
    check("closing while it renders: its answer is not shown", out["staleIgnored"])
