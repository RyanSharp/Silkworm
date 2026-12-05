"""3D models in the Playground: `silkworm model publish` (models.py), the
store's kind "model" (mocks.py), and the viewer the dashboard runs in the
mock's sandboxed frame (visualizer MODEL_ASSETS, feedModel)."""

from harness import *  # noqa: F401,F403

import struct as _struct


def _cube_stl(size: float = 10.0, at=(0.0, 0.0, 0.0)) -> bytes:
    """A binary STL cube: 12 triangles."""
    x0, y0, z0 = at
    x1, y1, z1 = x0 + size, y0 + size, z0 + size
    v = [(x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0),
         (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1)]
    faces = [(0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4),
             (1, 2, 6), (1, 6, 5), (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7)]
    out = bytearray(b"cube".ljust(80, b" ")) + _struct.pack("<I", len(faces))
    for f in faces:
        out += _struct.pack("<3f", 0, 0, 0)
        for i in f:
            out += _struct.pack("<3f", *v[i])
        out += b"\0\0"
    return bytes(out)


ASCII_TRI = (b"solid t\n facet normal 0 0 1\n  outer loop\n   vertex 0 0 0\n   vertex 1 0 0\n"
             b"   vertex 0 1 0\n  endloop\n endfacet\nendsolid t\n")


def _fake_openscad(work: Path) -> Path:
    """A stand-in for OpenSCAD: a shell script. A .scad saying BROKEN fails
    the way OpenSCAD does (its error on stderr, exit 1); EMPTY draws no
    geometry; anything else is a cube. Every call's arguments are logged."""
    cube = work / "cube.stl"
    cube.write_bytes(_cube_stl())
    empty = work / "empty.stl"
    empty.write_bytes(b"empty".ljust(80, b" ") + _struct.pack("<I", 0))
    sh = work / "openscad"
    sh.write_text(f"""#!/bin/sh
echo "$@" >> "{work}/calls.log"
out=""
while [ $# -gt 1 ]; do
  if [ "$1" = "-o" ]; then out="$2"; fi
  shift
done
src="$1"
if grep -q BROKEN "$src"; then
  echo "ERROR: Parser error: syntax error in file $src, line 2" >&2
  echo "Execution aborted" >&2
  exit 1
fi
if grep -q EMPTY "$src"; then
  echo "WARNING: No top-level geometry to render" >&2
  cp "{empty}" "$out"
  exit 0
fi
echo "Rendering Polygon Mesh using Manifold..." >&2
cp "{cube}" "$out"
""")
    sh.chmod(0o755)
    return sh


def test_models_gather_render_and_check_stls():
    import models
    print("\nmodels.py: parts gathered, .scad rendered, every STL checked")
    work = Path(tempfile.mkdtemp())
    fake = _fake_openscad(work)
    cad = work / "cad"
    cad.mkdir()
    (cad / "chair_top.scad").write_text("include <params.scad>\ncube(1);")
    (cad / "tray.scad").write_text("cube(2);")
    (cad / "pad.stl").write_bytes(_cube_stl(3))
    (cad / "notes.md").write_text("x")
    (cad / ".hidden.scad").write_text("x")
    got = models.gather([cad])
    check("a folder's top-level .scad and .stl files are its parts, nothing else",
          [p.name for p in got] == ["chair_top.scad", "pad.stl", "tray.scad"], got)
    got = models.gather([cad / "tray.scad", cad / "pad.stl"])
    check("files named are parts in the order named", [p.name for p in got] == ["tray.scad", "pad.stl"])
    for bad, why in (([cad / "notes.md"], "not a .scad"), ([work / "nope.scad"], "does not exist"),
                     ([cad / "tray.scad", cad / "tray.scad"], "two parts named")):
        try:
            models.gather(bad)
            check(f"{bad[0].name}: refused ({why})", False)
        except models.Refused as e:
            check(f"{bad[0].name}: refused ({why})", why in str(e), str(e))
    odd = work / "odd name!.stl"
    odd.write_bytes(_cube_stl())
    try:
        models.gather([odd])
        check("a part name that is not a plain name is refused", False)
    except models.Refused as e:
        check("a part name that is not a plain name is refused", "rename" in str(e), str(e))

    check("a binary STL's triangles are counted", models.stl_triangles(_cube_stl()) == 12)
    check("an ASCII STL's too", models.stl_triangles(ASCII_TRI) == 1)
    for bad in (b"", b"hello world" * 20, _cube_stl()[:-10], b"solid x\n facet normal 0 0 1\n"):
        try:
            models.stl_triangles(bad)
            check(f"{bad[:16]!r}…: refused as not an STL", False)
        except models.Refused:
            check(f"{bad[:16]!r}…: refused as not an STL", True)
    b = models.ascii_to_binary(ASCII_TRI)
    check("ASCII converts to binary with the same triangle", models.stl_triangles(b) == 1
          and _struct.unpack_from("<3f", b, 84 + 12 + 12) == (1.0, 0.0, 0.0), b[84:])

    out = Path(tempfile.mkdtemp(dir=work))
    parts = models.build([cad], out, str(fake), fn=16)
    check("build renders each .scad and copies each .stl, one STL per part",
          [p["name"] for p in parts] == ["chair_top", "pad", "tray"]
          and sorted(x.name for x in out.iterdir()) == ["chair_top.stl", "pad.stl", "tray.stl"]
          and (out / "pad.stl").read_bytes() == _cube_stl(3)
          and all(p["triangles"] == 12 for p in parts), parts)
    calls = (work / "calls.log").read_text()
    check("OpenSCAD is asked for binary STL at the reduced detail",
          "--export-format binstl" in calls and "-D $fn=16" in calls and str(cad / "tray.scad") in calls,
          calls)
    (cad / "tray.scad").write_text("cube(\nBROKEN")
    try:
        models.build([cad], Path(tempfile.mkdtemp(dir=work)), str(fake))
        check("a .scad OpenSCAD fails on stops the build, with what OpenSCAD said", False)
    except models.RenderFailed as e:
        check("a .scad OpenSCAD fails on stops the build, with what OpenSCAD said",
              e.part == "tray" and "Parser error" in e.output and "exited 1" in e.why, (e.part, e.output, e.why))
    (cad / "tray.scad").write_text("EMPTY")
    try:
        models.build([cad / "tray.scad"], Path(tempfile.mkdtemp(dir=work)), str(fake))
        check("a .scad that draws nothing is a failure, never an empty part", False)
    except models.RenderFailed as e:
        check("a .scad that draws nothing is a failure, never an empty part",
              "drew nothing" in e.why and "No top-level geometry" in e.output, e.why)
    try:
        models.build([cad / "chair_top.scad"], Path(tempfile.mkdtemp(dir=work)), None)
        check("no OpenSCAD: refused, saying how to name one", False)
    except models.Refused as e:
        check("no OpenSCAD: refused, saying how to name one", "SILKWORM_OPENSCAD" in str(e), str(e))
    check("only .stl parts need no OpenSCAD",
          [p["name"] for p in models.build([cad / "pad.stl"], Path(tempfile.mkdtemp(dir=work)), None)] == ["pad"])
    check("SILKWORM_OPENSCAD names the binary", models.openscad_path({"SILKWORM_OPENSCAD": str(fake)}) == str(fake)
          and models.openscad_path({"SILKWORM_OPENSCAD": str(work / "none")}) is None)
    check("the default is the OpenSCAD 2021.01 app", models.OPENSCAD_DEFAULT
          == "/Applications/OpenSCAD-2021.01.app/Contents/MacOS/OpenSCAD")


def test_store_keeps_models_as_a_kind_of_mock():
    import mocks
    import models
    print("\nmocks.py: a model is a mock of kind 'model' -- named STL parts, versioned")
    work = Path(tempfile.mkdtemp())
    st = mocks.MockStore(work / "store", clock=lambda: 1000.0)
    parts = work / "parts"
    parts.mkdir()
    for n, size in (("bailey_tray", 5), ("bailey_chair_bottom", 20), ("bailey_foot_pad", 2)):
        (parts / f"{n}.stl").write_bytes(_cube_stl(size))
    pub = st.publish(parts, "Bailey chair v7", project="benji", kind="model",
                     order=["bailey_chair_bottom", "bailey_tray"])
    rec, mid = pub["mock"], pub["mock"]["id"]
    ver = rec["versions"][0]
    check("published as a model, its parts in the order named, the rest after",
          rec["kind"] == "model" and ver["kind"] == "model"
          and [p["name"] for p in ver["parts"]] == ["bailey_chair_bottom", "bailey_tray", "bailey_foot_pad"],
          ver)
    check("each part's file, size and triangles recorded",
          all(p["file"] == p["name"] + ".stl" and p["triangles"] == 12 and p["bytes"] == 684
              for p in ver["parts"]), ver["parts"])
    check("the files are stored under the version",
          sorted(x.name for x in (work / "store" / mid / "v1").iterdir())
          == ["bailey_chair_bottom.stl", "bailey_foot_pad.stl", "bailey_tray.stl"])
    check("version() answers its record", st.version(mid, 1)["parts"] == ver["parts"]
          and st.version(mid, 9) is None and st.version("nope", 1) is None)
    again = st.publish(parts / "bailey_tray.stl", "bailey chair V7", project="benji", kind="model")
    check("the same title again is the next version (one .stl is a one-part model)",
          again["version"] == 2 and not again["new"]
          and [p["name"] for p in again["mock"]["versions"][1]["parts"]] == ["bailey_tray"])
    page = work / "page"
    page.mkdir()
    (page / "index.html").write_text("<h1>x</h1>")
    try:
        st.publish(page, "Bailey chair v7", project="benji")
        check("a page under a model's title is refused", False)
    except mocks.Refused as e:
        check("a page under a model's title is refused", "3D model" in str(e), str(e))
    st.publish(page, "A page")
    try:
        st.publish(parts, "A page", kind="model")
        check("and a model under a page's title", False)
    except mocks.Refused as e:
        check("and a model under a page's title", "page mock" in str(e), str(e))

    def refused(name, src, want, **kw):
        before = json.dumps(st.load(), sort_keys=True)
        try:
            st.publish(src, "Bad " + name, kind="model", **kw)
            check(f"{name}: refused", False)
        except mocks.Refused as e:
            check(f"{name}: refused, and nothing stored", want in str(e)
                  and json.dumps(st.load(), sort_keys=True) == before
                  and not [p for p in (work / "store").rglob(".v*")], str(e))

    bad = work / "bad"
    bad.mkdir()
    (bad / "a.stl").write_bytes(b"not an stl at all" * 10)
    refused("a file that is not an STL", bad, "not an STL")
    (bad / "a.stl").write_bytes(b"empty".ljust(80, b" ") + _struct.pack("<I", 0))
    refused("an STL with no triangles", bad, "no triangles")
    (bad / "a.stl").write_bytes(b"solid x\nfacet normal 0 0 1\nendfacet\nendsolid x\n")
    refused("an ASCII STL whose facets have no vertices (the viewer could draw nothing)", bad, "not a triangle")
    (bad / "a.stl").write_bytes(ASCII_TRI.replace(b"vertex 1 0 0", b"vertex 1e39 0 0"))
    refused("an ASCII coordinate too large for an STL, refused rather than a crash", bad, "too large")
    (bad / "a.stl").write_bytes(ASCII_TRI.replace(b"normal 0 0 1", b"normal 1.0.0 0 1"))
    refused("a malformed ASCII number, refused rather than a crash", bad, "not one")
    (bad / "a.stl").unlink()
    refused("a folder with no parts", bad, "no .stl")
    odd = work / "ascii"
    odd.mkdir()
    (odd / "loose.stl").write_bytes(ASCII_TRI.upper().replace(b"FACET NORMAL", b"facet\t normal"))
    got = st.publish(odd, "Loose ASCII", kind="model")["mock"]["versions"][0]["parts"][0]
    stored = (work / "store" / st.load()[next(k for k in st.load() if k.startswith("loose"))]["id"]
              / "v1" / "loose.stl").read_bytes()
    check("a valid ASCII STL, however spaced or cased, is taken -- and stored as binary",
          got["triangles"] == 1 and len(stored) == 84 + 50 and got["bytes"] == 134, got)
    (bad / "a.stl").symlink_to(parts / "bailey_tray.stl")
    refused("a symlinked part", bad, "not a plain file")
    (bad / "a.stl").unlink()
    (bad / "a.stl").write_bytes(_cube_stl())
    os.link(bad / "a.stl", work / "hard.stl")
    refused("a hard-linked part", bad, "hard link")
    (work / "hard.stl").unlink()
    saved = models.MAX_PART_BYTES
    models.MAX_PART_BYTES = 100
    try:
        refused("a part over the size cap", bad, "lower --fn")
    finally:
        models.MAX_PART_BYTES = saved
    try:
        st.publish(bad, "Kind", kind="exe")
        check("a kind that is not one is refused", False)
    except mocks.Refused as e:
        check("a kind that is not one is refused", "not a kind" in str(e))


def _viz():
    sys.argv = ["x"]
    import visualizer as V
    return V


def test_model_viewer_is_served_in_the_mock_sandbox_and_cannot_reach_the_dashboard():
    import threading
    import urllib.error
    import urllib.request
    import mocks
    print("\na model's viewer runs under the mock CSP: it can load its own files and fetch nothing")
    V = _viz()
    work = Path(tempfile.mkdtemp())
    st = mocks.MockStore(work / "store")
    parts = work / "parts"
    parts.mkdir()
    (parts / "top.stl").write_bytes(_cube_stl(4))
    (parts / "bottom.stl").write_bytes(_cube_stl(8))
    mid = st.publish(parts, "Chair", project="benji", kind="model", thread="D1:1.1")["mock"]["id"]
    page = work / "page"
    page.mkdir()
    (page / "index.html").write_text("<h1>page</h1>")
    pid = st.publish(page, "A page")["mock"]["id"]
    saved = (V.MOCKS, V.bot_call)
    V.MOCKS = st
    V.bot_call = lambda path, payload, timeout=1.0: {"ok": True}
    srv = V.make_server("127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def req(path, headers=None, method="GET"):
        r = urllib.request.Request(base + path, headers=dict(headers or {}), method=method)
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    # What the frame's own requests look like: an opaque origin, cross-site.
    frame = {"Origin": "null", "Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "cors",
             "Sec-Fetch-Dest": "empty"}
    try:
        doc = json.loads(req("/api/mocks")[2])
        m = next(x for x in doc["mocks"] if x["id"] == mid)
        ver = m["versions"][0]
        check("/api/mocks says it is a model, and lists each part with its URL",
              m["kind"] == "model" and ver["kind"] == "model"
              and [p["name"] for p in ver["parts"]] == ["bottom", "top"]
              and all(p["url"].startswith(f"/mocks/raw/") and p["url"].endswith(f"/{mid}/1/{p['file']}")
                      for p in ver["parts"]), ver)
        check("a page mock is still a page", next(x for x in doc["mocks"] if x["id"] == pid)["kind"] == "page")
        prefix = ver["url"].rsplit("/", 1)[0]
        for rel, ctype, needle in (("index.html", "text/html", b'src="viewer.js"'),
                                   ("viewer.js", "text/javascript", b"silkworm-model-ready"),
                                   ("viewer.css", "text/css", b"#stage"),
                                   ("three.min.js", "text/javascript", b"REVISION"),
                                   ("STLLoader.js", "text/javascript", b"STLLoader"),
                                   ("OrbitControls.js", "text/javascript", b"OrbitControls")):
            c, h, body = req(f"{prefix}/{rel}", frame if rel != "index.html" else
                             {"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Dest": "iframe"})
            csp = h.get("Content-Security-Policy", "")
            check(f"the viewer's {rel} loads from the model's own directory, under the mock CSP",
                  c == 200 and h.get("Content-Type", "").startswith(ctype) and needle in body
                  and "sandbox allow-scripts" in csp and "allow-same-origin" not in csp
                  and "connect-src 'none'" in csp and "default-src 'none'" in csp
                  and f"script-src http://127.0.0.1:{srv.server_address[1]}{prefix}/ " in csp,
                  f"{c} {h.get('Content-Type')} {csp}")
        c, h, body = req(ver["parts"][0]["url"])
        check("a part's STL is served (to the page, which hands it in)",
              c == 200 and body == _cube_stl(8) and h.get("Content-Type") == "model/stl"
              and "connect-src 'none'" in h.get("Content-Security-Policy", ""), f"{c} {h}")
        check("nothing else of a model version is served",
              req(f"{prefix}/index.json")[0] == 404 and req(f"{prefix}/../../index.json")[0] in (400, 404)
              and req(f"{prefix}/top.STL.html")[0] == 404)
        purl = next(x for x in doc["mocks"] if x["id"] == pid)["versions"][0]["url"].rsplit("/", 1)[0]
        check("a page mock does not get the viewer's files", req(f"{purl}/three.min.js")[0] == 404
              and req(f"{purl}/viewer.js")[0] == 404)
        # The frame cannot reach the dashboard: its fetches (an opaque origin)
        # are refused before any route, as a mock's are.
        for path in ("/api/mocks", "/api/sessions", "/api/tasks", "/api/build", "/"):
            c, _, body = req(path, frame)
            check(f"the model frame's fetch of {path} is refused", c == 403 and b"sandboxed" in body,
                  f"{c} {body[:60]!r}")
        c, _, _ = req("/api/sessions", {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Dest": "image"})
        check("so is an <img> it points at /api", c == 403)
    finally:
        srv.shutdown()
        V.MOCKS, V.bot_call = saved

    viewer = (BASE / "assets" / "model" / "viewer.js").read_text()
    code = _re.sub(r"//.*", "", viewer)
    check("the viewer's own code never fetches, opens a socket or touches cookies or storage",
          not any(x in code for x in ("fetch(", "XMLHttpRequest", "WebSocket", "EventSource",
                                      "document.cookie", "localStorage", "sessionStorage",
                                      "importScripts", "sendBeacon", ".innerHTML", "eval(")), "")
    check("it reads messages only from its parent", "e.source !== window.parent" in viewer)
    html = (BASE / "assets" / "model" / "index.html").read_text()
    scripts = _re.findall(r'<script[^>]*src="([^"]+)"', html)
    check("its page loads only its own directory's scripts, by relative name",
          scripts == ["three.min.js", "STLLoader.js", "OrbitControls.js", "viewer.js"]
          and "http" not in "".join(scripts) and "<script>" not in html, scripts)
    check("every file the viewer page names is one MODEL_ASSETS serves",
          set(scripts) | {"viewer.css"} <= set(V.MODEL_ASSETS) and all(p.is_file() for p in V.MODEL_ASSETS.values()))
    lic = (BASE / "assets" / "three" / "LICENSE").read_text()
    check("three.js is vendored with its licence and version",
          "MIT License" in lic and "0.147.0" in (BASE / "assets" / "three" / "README.md").read_text()
          and 'const e="147"' in (BASE / "assets" / "three" / "three.min.js").read_text())


def test_page_hands_a_model_its_parts_and_nothing_else():
    import subprocess as _sp
    print("\nthe Playground opens a model in the same sandboxed frame and posts its parts in")
    V = _viz()
    node = shutil.which("node")
    if not node:
        check("node is installed (the page's own code is run here)", False)
        return
    js = _re.search(r"<script>(.*?)</script>", V.PAGE, _re.S).group(1)
    prelude = r"""
const _els = {};
function _cls() { const s = new Set(); return {add(...a){a.forEach(x=>s.add(x))}, remove(...a){a.forEach(x=>s.delete(x))},
  toggle(x, on){ if (on === undefined ? !s.has(x) : on) s.add(x); else s.delete(x); return s.has(x); }, contains(x){return s.has(x)}}; }
const _posts = [];
let _frameWin = null;
function _el(id) {
  if (_els[id]) return _els[id];
  const e = {id, _inner: "", value: "", style: {}, dataset: {}, textContent: "",
    classList: _cls(), appendChild(){}, addEventListener(){}, setAttribute(){}, focus(){},
    clientWidth: 375, clientHeight: 600, querySelector: () => null, querySelectorAll: () => []};
  Object.defineProperty(e, "innerHTML", {get(){ return e._inner; }, set(v){
    e._inner = v;
    const m = /<iframe id="mvframe"[^>]*src="([^"]*)"/.exec(v);
    if (m) {
      delete _els["mvframe"];
      const f = _el("mvframe"); f.src = m[1]; f.html = v;
      _frameWin = {postMessage(msg, origin, transfer) { _posts.push({msg, origin, n: (transfer || []).length}); }};
      f.contentWindow = _frameWin;
    }
  }});
  return (_els[id] = e);
}
const _listeners = {};
globalThis.addEventListener = (t, f) => { (_listeners[t] = _listeners[t] || []).push(f); };
globalThis.document = {getElementById: _el, addEventListener(){}, documentElement: {dataset: {theme: "light"}},
  createElement: () => _el("_new"), querySelectorAll: () => [], querySelector: () => null, body: _el("body")};
globalThis.window = globalThis;
globalThis.location = {origin: "http://dash", href: "http://dash/", search: "", pathname: "/"};
globalThis.matchMedia = q => ({matches: false, addEventListener(){}, addListener(){}});
const _fetched = [];
let _answer = {ok: true, sandbox: "allow-scripts", projects: ["benji"], mocks: []};
globalThis.fetch = async (url, opts) => {
  _fetched.push(String(url));
  if (opts && opts.method === "POST") return {json: async () => ({ok: true, thread: "D1:1.1"}), headers: {get: () => null}};
  if (String(url).startsWith("/mocks/raw/")) return {ok: true, status: 200, arrayBuffer: async () => new ArrayBuffer(684)};
  if (String(url).startsWith("/api/mocks")) return {status: 200, json: async () => _answer, headers: {get: () => null}};
  return {status: 200, json: async () => ({sessions: [], tasks: []}), text: async () => "", headers: {get: () => null}};
};
globalThis.setInterval = () => 0;
globalThis.setTimeout = (f, ms) => 0;
globalThis.localStorage = {getItem: () => null, setItem(){}};
process.on("unhandledRejection", () => {});
"""
    drive = r"""
(async () => {
  const out = {};
  const parts = [{name: "bailey_chair_bottom", file: "bailey_chair_bottom.stl", triangles: 5848,
                  url: "/mocks/raw/c1/chair-1/1/bailey_chair_bottom.stl"},
                 {name: "bailey_tray", file: "bailey_tray.stl", triangles: 226,
                  url: "/mocks/raw/c1/chair-1/1/bailey_tray.stl"}];
  _answer.mocks = [{id: "chair-1", title: "Bailey chair v7", project: "benji", kind: "model", updated: 300,
    thread: "D1:1.1", task: "tsk_m", comments: [],
    versions: [{v: 1, kind: "model", url: "/mocks/raw/c1/chair-1/1/index.html", created: 300, parts}]}];
  togglePlay();
  await refreshPlay();
  out.card = _el("pllist").innerHTML;
  await openMock("chair-1");
  const f = _el("mvframe");
  out.frame = f.html;
  out.model = _el("mockview").classList.contains("model");
  out.width = f.style.width;
  out.transform = f.style.transform;
  const fire = (source, data) => (_listeners.message || []).forEach(h => h({source, data}));
  // Not the frame: ignored.
  fire({postMessage(){}}, {type: "silkworm-model-ready"});
  await new Promise(r => setImmediate(r));
  out.ignoredOther = _posts.length === 0 && !_fetched.some(u => u.endsWith(".stl"));
  fire(f.contentWindow, {type: "something-else"});
  await new Promise(r => setImmediate(r));
  out.ignoredType = _posts.length === 0;
  fire(f.contentWindow, {type: "silkworm-model-ready"});
  fire(f.contentWindow, {type: "silkworm-model-ready"});
  for (let i = 0; i < 5; i++) await new Promise(r => setImmediate(r));
  out.fetched = _fetched.filter(u => u.endsWith(".stl"));
  out.posts = _posts.map(p => ({type: p.msg.type, theme: p.msg.theme, origin: p.origin, n: p.n,
    parts: (p.msg.parts || []).map(x => [x.name, x.triangles, x.data instanceof ArrayBuffer])}));
  applyTheme("dark", false);
  out.themePost = _posts.slice(-1)[0].msg;
  _el("mvtext").value = "Make the tray deeper";
  await sendMockComment();
  out.query = deskQuery().toString();
  closeMock();
  out.closed = !_el("mockview").classList.contains("model") && modelFeed === null;
  console.log(JSON.stringify(out));
})();
"""
    f = Path(tempfile.mkdtemp()) / "play.js"
    f.write_text(prelude + js + drive)
    r = _sp.run([node, str(f)], capture_output=True, text=True, timeout=60)
    if r.returncode != 0 or not r.stdout.strip():
        check("the Playground's code runs", False, (r.stderr or r.stdout)[-800:])
        return
    out = json.loads(r.stdout.strip().splitlines()[-1])
    check("the card says it is a 3D model and how many parts", "3D model · 2 parts" in out["card"], out["card"])
    check("it opens in the same frame, sandboxed to allow-scripts and nothing more",
          'sandbox="allow-scripts"' in out["frame"] and "same-origin" not in out["frame"]
          and 'referrerpolicy="no-referrer"' in out["frame"] and 'title="3D model"' in out["frame"]
          and "/mocks/raw/c1/chair-1/1/index.html" in out["frame"], out["frame"])
    check("filling the stage, with no phone/desktop widths", out["model"] and out["width"] == "100%"
          and out["transform"] == "none", (out["model"], out["width"], out["transform"]))
    check("a message from anything but its frame is ignored", out["ignoredOther"] and out["ignoredType"])
    check("when the frame asks, the page fetches each part from /mocks/raw/ -- once",
          out["fetched"] == ["/mocks/raw/c1/chair-1/1/bailey_chair_bottom.stl",
                             "/mocks/raw/c1/chair-1/1/bailey_tray.stl"], out["fetched"])
    p = out["posts"][0] if out["posts"] else {}
    check("and posts them in as ArrayBuffers, transferred, with the dashboard's theme",
          len(out["posts"]) == 1 and p["type"] == "silkworm-model" and p["theme"] == "light"
          and p["n"] == 2 and p["parts"] == [["bailey_chair_bottom", 5848, True], ["bailey_tray", 226, True]],
          out["posts"])
    check("a theme change is passed on", out["themePost"] == {"type": "silkworm-theme", "theme": "dark"},
          out["themePost"])
    check("the address names it", "mock=chair-1" in out["query"] and "v=1" in out["query"], out["query"])
    check("closing it ends the feed", out["closed"])


def test_model_publish_cli():
    import socket as _socket
    import mocks
    from localserver import LocalServer
    print("\n`silkworm model publish` renders, then publishes through the bot's /mocks")
    work = Path(tempfile.mkdtemp())
    fake = _fake_openscad(work)
    st = mocks.MockStore(work / "store")
    running = [{"id": "tsk_cli", "thread": "D1:1.1"}]
    ns = lift("handle_mocks", "mock_thread", "open_model_file", MOCKS=st, mocks=mocks,
              task_store=types.SimpleNamespace(by_state=lambda *s: list(running)),
              OPERATOR=types.SimpleNamespace(thread=lambda: "D9:9.9"),
              store=types.SimpleNamespace(get=lambda key: {"project": "benji"} if key == "D1:1.1" else None),
              project_store=types.SimpleNamespace(slug_for=lambda n: n.lower(),
                                                  get=lambda slug: {"slug": slug} if slug == "benji" else None),
              log=logging.getLogger("test"))
    with _socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = LocalServer(port)
    server.route("/mocks", ns["handle_mocks"])
    server.start()
    cad = work / "v7"
    cad.mkdir()
    for n in ("bailey_chair_bottom", "bailey_chair_top", "bailey_front_door", "bailey_tray", "bailey_foot_pad"):
        (cad / f"{n}.scad").write_text(f"// {n}\ncube(1);")
    (cad / "extra.stl").write_bytes(_cube_stl(2))

    def cli(*argv, openscad=str(fake)):
        env = {k: v for k, v in os.environ.items()
               if k not in ("SILKWORM_ROLE", "SILKWORM_THREAD", "SILKWORM_TASK_ID", "SILKWORM_TASK_ROLE",
                            "SILKWORM_OPENSCAD")}
        env.update(SILKWORM_BOT_PORT=str(port), SILKWORM_ROLE="implementor",
                   SILKWORM_THREAD="D1:1.1", SILKWORM_TASK_ID="tsk_cli", SILKWORM_OPENSCAD=openscad)
        return subprocess.run([sys.executable, str(BASE / "bin" / "silkworm"), "model", *argv],
                              capture_output=True, text=True, env=env, timeout=120, cwd=str(work))

    temps_before = set(Path(tempfile.gettempdir()).glob("silkworm-model-*"))
    named = [str(cad / f"{n}.scad") for n in ("bailey_chair_bottom", "bailey_chair_top", "bailey_front_door",
                                              "bailey_tray", "bailey_foot_pad")]
    r = cli("publish", *named, "--title", "Bailey chair v7")
    rec = next(iter(st.load().values()), {})
    ver = (rec.get("versions") or [{}])[-1]
    check("five .scad parts publish as one model, and it says where to open it",
          r.returncode == 0 and "v1 (new)" in r.stdout and "5 parts" in r.stdout
          and "view=playground&mock=" in r.stdout, r.stdout + r.stderr)
    check("a model, its parts in the order named, stamped with the turn and its project",
          rec.get("kind") == "model" and [p["name"] for p in ver.get("parts", [])]
          == ["bailey_chair_bottom", "bailey_chair_top", "bailey_front_door", "bailey_tray", "bailey_foot_pad"]
          and rec.get("task") == "tsk_cli" and rec.get("thread") == "D1:1.1" and rec.get("project") == "benji",
          rec)
    r = cli("publish", str(cad), "--title", "bailey chair V7", "--fn", "12")
    check("a folder: its .scad and .stl files; the same title is a new version",
          r.returncode == 0 and "v2 (a new version)" in r.stdout and "6 parts" in r.stdout
          and "-D $fn=12" in (work / "calls.log").read_text(), r.stdout + r.stderr)
    before = json.dumps(st.load(), sort_keys=True)
    (cad / "bailey_tray.scad").write_text("module tray( {\nBROKEN")
    r = cli("publish", str(cad), "--title", "Bailey chair v7")
    check("a broken .scad: exit 1, OpenSCAD's own error shown, nothing published",
          r.returncode == 1 and "OpenSCAD could not render bailey_tray" in r.stdout
          and "ERROR: Parser error" in r.stdout and "Execution aborted" in r.stdout
          and json.dumps(st.load(), sort_keys=True) == before, r.stdout + r.stderr)
    (cad / "bailey_tray.scad").write_text("EMPTY")
    r = cli("publish", str(cad / "bailey_tray.scad"), "--title", "Empty")
    check("a .scad that draws nothing is never published as an empty model",
          r.returncode == 1 and "drew nothing" in r.stdout
          and json.dumps(st.load(), sort_keys=True) == before, r.stdout)
    r = cli("publish", str(cad / "bailey_chair_top.scad"), "--title", "X", openscad=str(work / "missing"))
    check("no OpenSCAD: exit 1, saying how to name one", r.returncode == 1 and "SILKWORM_OPENSCAD" in r.stdout,
          r.stdout)
    r = cli("publish", str(cad / "extra.stl"), "--title", "Just an STL", openscad=str(work / "missing"))
    check("an .stl publishes without OpenSCAD", r.returncode == 0 and "1 part (extra)" in r.stdout, r.stdout)
    r = cli("publish", str(cad / "bailey_chair_top.scad"))
    check("no title is a usage error", r.returncode == 2 and "usage" in r.stdout, r.stdout)
    r = cli("publish", str(cad / "bailey_chair_top.scad"), "--title", "X", "--fn", "big")
    check("a --fn that is not a number is a usage error", r.returncode == 2 and "--fn" in r.stdout)
    r = cli("show")
    check("an unknown subcommand is a usage error", r.returncode == 2)
    leftovers = set(Path(tempfile.gettempdir()).glob("silkworm-model-*")) - temps_before
    check("the rendered parts' temp folder is removed", not leftovers, leftovers)


def test_roles_tell_agents_how_to_publish_a_model():
    import roles as R
    print("\nthe implementor's and assistant's prompts say how to publish a model")
    for role in ("implementor", "assistant"):
        p = R.system_prompt(role, bin="/opt/sw/bin/silkworm")
        check(f"{role}: names `model publish` with the real binary",
              "/opt/sw/bin/silkworm model publish <part.scad | part.stl" in p and "{bin}" not in p, p[-600:])
