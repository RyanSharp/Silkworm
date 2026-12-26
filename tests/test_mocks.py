"""The Playground: mocks agents publish (mocks.py), and how the dashboard runs
them without letting them reach it (visualizer MOCK_CSP, from_mock)."""

from harness import *  # noqa: F401,F403


def _mock_dir(root: Path, marker: str = "one") -> Path:
    """A multi-file mock: a page, its stylesheet, its script, a picture."""
    d = root / f"mock-{marker}"
    (d / "css").mkdir(parents=True)
    (d / "js").mkdir()
    (d / "index.html").write_text(
        f'<!doctype html><link rel="stylesheet" href="css/app.css">'
        f'<h1 id="h">{marker}</h1><img src="pic.png"><script src="js/app.js"></script>')
    (d / "css" / "app.css").write_text("h1 { color: rebeccapurple; }")
    (d / "js" / "app.js").write_text("document.getElementById('h').textContent += ' ran';")
    (d / "pic.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
    (d / ".DS_Store").write_bytes(b"junk")
    (d / ".env").write_text("SECRET=1")
    (d / ".git").mkdir()
    (d / ".git" / "config").write_text("[core]")
    (d / "my photo.png").write_bytes(b"\x89PNG\r\n\x1a\nspace")
    return d


def test_mock_store_publishes_versions_and_refuses_what_is_not_a_mock():
    import mocks
    print("\nmocks.py: a publish copies a mock in; the same title again is a new version")
    work = Path(tempfile.mkdtemp())
    clock = [1000.0]
    st = mocks.MockStore(work / "store", clock=lambda: clock[0])
    src = _mock_dir(work)
    out = st.publish(src, "Onboarding flow", project="alpha", task="tsk_a", thread="D1:1.1")
    rec = out["mock"]
    vdir = st.root / rec["id"] / "v1"
    check("a folder publishes as v1 of a new mock", out["new"] and out["version"] == 1, out)
    check("every file is copied; dotfiles (.env, .git, .DS_Store) are not",
          sorted(p.relative_to(vdir).as_posix() for p in vdir.rglob("*") if p.is_file())
          == ["css/app.css", "index.html", "js/app.js", "my photo.png", "pic.png"])
    check("it records who made it and where",
          rec["versions"][0]["task"] == "tsk_a" and rec["thread"] == "D1:1.1"
          and rec["project"] == "alpha" and rec["versions"][0]["files"] == 5, rec)

    clock[0] = 2000.0
    (src / "index.html").write_text("<h1>second</h1>")
    out2 = st.publish(src, "  onboarding   FLOW ", project="alpha", task="tsk_b")
    check("the same title (any case or spacing) is v2 of the same mock",
          out2["mock"]["id"] == rec["id"] and out2["version"] == 2 and not out2["new"])
    check("v1's files are as they were", "<h1 id=\"h\">one" in (vdir / "index.html").read_text())
    check("v2 has the new page", (st.root / rec["id"] / "v2" / "index.html").read_text() == "<h1>second</h1>")
    other = st.publish(src, "Onboarding flow", project="beta")
    check("the same title in another project is another mock",
          other["new"] and other["mock"]["id"] != rec["id"])

    page = work / "single.html"
    page.write_text("<p>one file</p>")
    clock[0] = 3000.0
    one = st.publish(page, "Pricing card")
    check("a single .html file publishes as its index.html",
          st.file_path(one["mock"]["id"], 1, "index.html").read_text() == "<p>one file</p>")
    order = [m["title"] for m in mocks.listing(st.load())]
    check("the list is newest first", order[0] == "Pricing card", order)
    check("and narrows to a project", [m["project"] for m in mocks.listing(st.load(), "alpha")] == ["alpha"])
    check("'' is the mocks filed under no project",
          [m["title"] for m in mocks.listing(st.load(), "")] == ["Pricing card"])

    def refused(fn):
        try:
            fn()
        except mocks.Refused as e:
            return str(e)
        return ""

    evil = work / "evil"
    evil.mkdir()
    (evil / "index.html").write_text("<p>hi</p>")
    (evil / "keys").symlink_to(Path.home() / ".ssh")
    check("a symlink inside is refused (it would serve whatever it points at)",
          "symlink" in refused(lambda: st.publish(evil, "Evil")))
    evil2 = work / "evil2"
    evil2.mkdir()
    (evil2 / "index.html").write_text("x")
    (evil2 / "id_rsa").symlink_to("/etc/hosts")
    check("a symlinked file too", "symlink" in refused(lambda: st.publish(evil2, "Evil2")))
    link = work / "link.html"
    link.symlink_to(page)
    check("and a symlink as the mock itself", "symlink" in refused(lambda: st.publish(link, "L")))
    secret = work / "secret.txt"
    secret.write_text("TOPSECRET")
    hl = work / "hardlinked"
    hl.mkdir()
    (hl / "index.html").write_text("x")
    os.link(secret, hl / "leak.txt")
    check("a hard link is refused (it would publish the file it shares)",
          "hard link" in refused(lambda: st.publish(hl, "Hard")))
    # The race the review found: a folder swapped for a symlink between
    # collect()'s look and the copy.
    racy = work / "racy"
    (racy / "sub").mkdir(parents=True)
    (racy / "index.html").write_text("x")
    (racy / "sub" / "a.txt").write_text("fine")
    (work / "outside").mkdir()
    (work / "outside" / "a.txt").write_text("TOPSECRET")
    real_collect = mocks.collect

    def swapping(src):
        got = real_collect(src)
        (racy / "sub").rename(work / "sub-moved")
        (racy / "sub").symlink_to(work / "outside")
        return got
    mocks.collect = swapping
    try:
        why = refused(lambda: st.publish(racy, "Racy"))
    finally:
        mocks.collect = real_collect
    check("a folder swapped for a symlink mid-publish is refused, not followed",
          "plain file" in why and not any("TOPSECRET" in p.read_text(errors="ignore")
                                          for p in st.root.rglob("*.txt")), why)
    noindex = work / "noindex"
    noindex.mkdir()
    (noindex / "page.html").write_text("x")
    check("a folder needs an index.html", "index.html" in refused(lambda: st.publish(noindex, "N")))
    txt = work / "notes.md"
    txt.write_text("x")
    check("a lone file must be .html", ".html" in refused(lambda: st.publish(txt, "T")))
    check("a title is needed", "title" in refused(lambda: st.publish(page, "   ")))
    saved = (mocks.MAX_BYTES, mocks.MAX_FILES)
    try:
        mocks.MAX_BYTES = 50
        check("over the size cap is refused", "MB" in refused(lambda: st.publish(src, "Big")))
        mocks.MAX_BYTES, mocks.MAX_FILES = saved[0], 2
        check("so is over the file cap", "files" in refused(lambda: st.publish(src, "Many")))
    finally:
        mocks.MAX_BYTES, mocks.MAX_FILES = saved
    check("nothing refused reached the store",
          sorted(m["title"].lower() for m in st.load().values())
          == ["onboarding flow", "onboarding flow", "pricing card"],
          sorted(m["title"] for m in st.load().values()))
    check("and no half-copied version was left behind",
          not [p for p in st.root.rglob(".v*") if p.is_dir()])

    mid = rec["id"]
    check("file_path never leaves the version's directory",
          all(st.file_path(mid, 1, r) is None
              for r in ("../v2/index.html", "/etc/hosts", "css/../../v2/index.html", "a\\b", "")
              if r) and st.file_path(mid, 1, "css/app.css") is not None)
    check("nor reads a version that was never published", st.file_path(mid, 9, "index.html") is None)
    check("nor an id that is not one", st.file_path("../store", 1, "index.json") is None)

    c = st.comment(mid, "The second step needs a back button", v=1)
    check("a comment is kept, against the version it was about",
          st.get(mid)["comments"][-1]["text"] == "The second step needs a back button"
          and c["comment"]["v"] == 1 and c["mock"]["thread"] == "D1:1.1")
    st.comment(mid, "Better")
    check("with no version, the latest", st.get(mid)["comments"][-1]["v"] == 2)
    check("an empty comment is refused", "empty" in refused(lambda: st.comment(mid, "  ")))
    check("so is one on a version that is not there", "version" in refused(lambda: st.comment(mid, "x", v=7)))
    check("or on no mock", "no mock" in refused(lambda: st.comment("nope-1", "x")))

    (st.root / mid / "v3").mkdir()           # a folder the index does not name
    nxt = st.publish(src, "Onboarding flow", project="alpha")["version"]
    check("a stray version folder is skipped past, never written into",
          nxt == 4 and not any((st.root / mid / "v3").iterdir()), nxt)
    saved_v = mocks.MAX_VERSIONS
    try:
        mocks.MAX_VERSIONS = 3
        for i in range(2):
            st.publish(src, "Onboarding flow", project="alpha")
        vs = [v["v"] for v in st.get(mid)["versions"]]
        check("past the version cap the oldest go, record and files",
              vs == [4, 5, 6] and not (st.root / mid / "v1").exists()
              and (st.root / mid / "v6").is_dir(), vs)
    finally:
        mocks.MAX_VERSIONS = saved_v


def _viz_with_mocks(work: Path):
    import importlib
    import mocks
    sys.argv = ["x"]
    import visualizer as V
    st = mocks.MockStore(work / "store")
    return V, st


def test_mocks_are_served_sandboxed_and_cannot_reach_the_dashboard():
    import threading
    import urllib.error
    import urllib.request
    print("\na mock is served only under its CSP, and none of its requests reach the dashboard")
    work = Path(tempfile.mkdtemp())
    V, st = _viz_with_mocks(work)
    pub = st.publish(_mock_dir(work), "Settings screen", project="alpha", thread="D1:1.1")
    mid = pub["mock"]["id"]
    saved = (V.MOCKS, V.bot_call)
    asked = []
    V.MOCKS = st
    V.bot_call = lambda path, payload, timeout=1.0: asked.append((path, dict(payload))) or {"ok": True}
    srv = V.make_server("127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def req(path, headers=None, method="GET", body=None):
        h = dict(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            h.setdefault("Content-Type", "application/json")
        r = urllib.request.Request(base + path, headers=h, method=method, data=data)
        try:
            with urllib.request.urlopen(r, timeout=10) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    try:
        code, _, raw = req("/api/mocks")
        doc = json.loads(raw)
        m = doc["mocks"][0]
        url = m["versions"][0]["url"]
        check("/api/mocks lists it, with each version's URL under /mocks/raw/",
              code == 200 and m["id"] == mid and url.startswith("/mocks/raw/")
              and url.endswith(f"/{mid}/1/index.html"), url)
        check("and the sandbox the page must use", doc["sandbox"] == "allow-scripts")

        code, hdr, raw = req(url)
        csp = hdr.get("Content-Security-Policy", "")
        check("the page is served", code == 200 and b'<h1 id="h">one' in raw
              and hdr.get("Content-Type", "").startswith("text/html"), str(code))
        check("under a CSP that sandboxes it even when opened on its own",
              "sandbox allow-scripts" in csp and "allow-same-origin" not in csp, csp)
        check("that forbids every connection: no fetch, XHR, socket or beacon to /api",
              "connect-src 'none'" in csp and "default-src 'none'" in csp, csp)
        prefix_ = url.rsplit("/", 1)[0] + "/"
        check("it may load only from its own version's directory, by full URL",
              f"script-src http://127.0.0.1:{srv.server_address[1]}{prefix_} https://" in csp
              and "'self' 'unsafe" not in csp and "img-src 'self'" not in csp, csp)
        check("and posting a form, or rebasing its URLs",
              "form-action 'none'" in csp and "base-uri 'none'" in csp, csp)
        check("never sniffed, never sending a referrer",
              hdr.get("X-Content-Type-Options") == "nosniff"
              and hdr.get("Referrer-Policy") == "no-referrer")
        prefix = url.rsplit("/", 1)[0]
        for rel, ctype in (("css/app.css", "text/css"), ("js/app.js", "text/javascript"),
                           ("pic.png", "image/png")):
            c, h, _ = req(f"{prefix}/{rel}", {"Origin": "null", "Sec-Fetch-Site": "cross-site",
                                              "Sec-Fetch-Dest": "script"})
            check(f"its own asset {rel} loads from the sandboxed frame, CSP and all",
                  c == 200 and h.get("Content-Type", "").startswith(ctype)
                  and "connect-src 'none'" in h.get("Content-Security-Policy", ""), f"{c} {h}")
        c, _, raw = req(f"{prefix}/my%20photo.png")
        check("a file whose name needs URL-encoding loads", c == 200 and raw.endswith(b"space"), c)
        c, _, _ = req(url.replace(f"/{mid}/1/", f"/{mid}/%C2%B2/"))
        check("a version that is not digits is a 404, not a crash", c == 404, c)
        c, _, _ = req(url, method="HEAD")
        check("HEAD answers too", c == 200)

        cap = url.split("/")[3]
        check("a wrong key in the path is not a mock",
              req(url.replace(cap, "0" * len(cap)))[0] == 404)
        other = st.publish(work / "mock-one", "Other one")["mock"]["id"]
        check("nor is one mock's key on another mock",
              req(url.replace(mid, other))[0] == 404)
        check("nor a path out of the version",
              req(f"{prefix}/..%2F..%2Findex.json")[0] == 404
              and req(f"{prefix}/../../index.json")[0] in (400, 404))
        check("nor a dotfile left out of the copy",
              req(f"{prefix}/.DS_Store")[0] == 404 and req(f"{prefix}/.env")[0] == 404)
        # /api/send: a mock comment never carries your grant.
        V_owner = V.Handler._owner
        V.Handler._owner = lambda self: ("you@example.com", "")
        try:
            asked.clear()
            req("/api/send", method="POST", body={"key": "D1:1.1", "text": "hi", "mock_comment": True})
            req("/api/send", method="POST", body={"key": "D1:1.1", "text": "hi"})
        finally:
            V.Handler._owner = V_owner
        sends = [a[1] for a in asked if a[0] == "/web-message"]
        check("a mock comment goes to the thread without your grant; a message you type keeps it",
              len(sends) == 2 and "dashboard_owner" not in sends[0] and "mock_comment" not in sends[0]
              and sends[1].get("dashboard_owner") == "you@example.com", sends)
        asked.clear()

        # What a mock's own requests look like: an opaque origin, cross-site.
        mock_like = {"Origin": "null", "Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "cors",
                     "Sec-Fetch-Dest": "empty"}
        for path in ("/api/sessions", "/api/mocks", "/api/tasks", "/download?path=/etc/hosts", "/"):
            c, _, body = req(path, mock_like)
            check(f"a mock's fetch of {path} is refused before any route",
                  c == 403 and b"sandboxed" in body, f"{c} {body[:80]!r}")
        c, _, _ = req("/api/build", {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Dest": "image"})
        check("so is an <img> pointed at /api (no Origin, still cross-site)", c == 403)
        c, _, _ = req("/api/send", mock_like, method="POST", body={"key": "D1:1.1", "text": "!stop"})
        check("and a POST, even on loopback where no token is asked",
              c == 403 and not [a for a in asked if a[0] == "/web-message"], asked)
        c, _, _ = req("/", {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate",
                            "Sec-Fetch-Dest": "document"})
        check("a link to the dashboard from elsewhere still opens it", c == 200)
        c, _, _ = req("/api/sessions", {"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Dest": "empty"})
        check("the dashboard's own reads are untouched", c == 200)

        c, _, raw = req("/api/mocks", method="POST", body={"action": "publish", "path": "/etc"})
        check("the page cannot publish: only a comment is taken",
              json.loads(raw)["ok"] is False and not [a for a in asked if a[0] == "/mocks"], raw)
        c, _, raw = req("/api/mocks", method="POST",
                        body={"action": "comment", "id": mid, "v": 1, "text": "Looks good", "x": 1})
        check("a comment goes to the bot's /mocks, as a comment and only its fields",
              [a for a in asked if a[0] == "/mocks"]
              == [("/mocks", {"action": "comment", "id": mid, "v": 1, "text": "Looks good"})],
              asked)
        sw = V.SERVICE_WORKER_SRC
        check("the service worker never answers for a mock's frame",
              '.startsWith("/mocks/raw/")) return;' in sw)
        tree = ast.parse((BASE / "visualizer.py").read_text())
        handler = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "Handler")
        fns = {n.name: n for n in handler.body if isinstance(n, ast.FunctionDef)}
        first = ast.unparse(fns["_serve_mock"].body[1])
        check("/mocks/raw/, the one route ahead of _authed, asks serve's owner check first",
              "tailnet_refusal(self.headers)" in first, first)
        for name in ("do_GET", "do_HEAD", "do_POST"):
            stmts = [ast.unparse(x) for x in fns[name].body[:5]]
            check(f"{name} refuses a mock's request right after the gate",
                  any("self._refused_mock(url)" in x for x in stmts), str(stmts))
    finally:
        srv.shutdown()
        V.MOCKS, V.bot_call = saved


def test_from_mock_classifies_requests():
    sys.argv = ["x"]
    import visualizer as V
    print("\nfrom_mock: what counts as a mock's request")
    cases = [
        ({"Origin": "null"}, "/api/sessions", True),
        ({"Origin": "NULL"}, "/api/sessions", True),
        ({"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Dest": "empty"}, "/api/tasks", True),
        ({"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Dest": "iframe"}, "/api/sessions", True),
        ({"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Dest": "document"}, "/", False),
        ({"Sec-Fetch-Site": "same-origin", "Sec-Fetch-Dest": "empty"}, "/api/sessions", False),
        ({}, "/api/sessions", False),                     # curl, the bot, the CLI
        ({"Origin": "null", "Sec-Fetch-Site": "cross-site"}, "/mocks/raw/x/y/1/a.css", False),
    ]
    for h, path, want in cases:
        check(f"{h} on {path}: {'refused' if want else 'let through'}",
              bool(V.from_mock(h, path)) == want)


def test_mock_csp_names_only_a_host_it_can_vouch_for():
    sys.argv = ["x"]
    import visualizer as V
    print("\nmock_csp: the mock's own directory, and never a header written into the policy")
    ok = V.mock_csp("ryans-mac-mini-2.tail84ebd7.ts.net", "/mocks/raw/c/x-1/2/")
    check("a tailnet name is its directory under http and https",
          "script-src http://ryans-mac-mini-2.tail84ebd7.ts.net/mocks/raw/c/x-1/2/ "
          "https://ryans-mac-mini-2.tail84ebd7.ts.net/mocks/raw/c/x-1/2/ 'unsafe-inline'" in ok, ok)
    check("an IPv6 loopback with a port too", "http://[::1]:8790/p/" in V.mock_csp("[::1]:8790", "/p/"))
    for bad in ("evil.com; script-src *", "a b", "x'y", "", "host/path"):
        pol = V.mock_csp(bad, "/p/")
        check(f"a Host of {bad!r} adds no source", "script-src 'none' 'unsafe-inline'" in pol
              and pol.count(";") == V.MOCK_CSP.count(";"), pol)
    check("every policy keeps the sandbox and blocks every connection",
          all(x in ok for x in ("sandbox allow-scripts", "connect-src 'none'", "default-src 'none'"))
          and "allow-same-origin" not in ok)


def test_playground_page_runs_mocks_only_in_the_sandbox():
    import re
    import subprocess as _sp
    sys.argv = ["x"]
    import visualizer as V
    print("\nthe Playground: one frame, sandboxed to scripts; versions, widths and comments")
    node = shutil.which("node")
    if not node:
        check("node is installed (the page's own code is run here)", False)
        return
    page = V.PAGE
    sandboxes = re.findall(r'sandbox="([^"]*)"', page)
    check("no sandbox the page draws allows the same origin (the Playground's frame and the Docs reader's, one sandbox)",
          sandboxes == ["${MOCK_SANDBOX}", "${MOCK_SANDBOX}"] and "allow-same-origin" not in V.MOCK_SANDBOX, sandboxes)
    check("the page's sandbox is the server's", f'const MOCK_SANDBOX = "{V.MOCK_SANDBOX}";' in page
          and V.MOCK_SANDBOX == "allow-scripts")
    check("exactly two iframes are ever drawn: playFrame's, and the Docs reader's (an HTML report)",
          page.count("<iframe") == 2 and "function playFrame" in page
          and page.index("<iframe", page.index("function dcReader")) < page.index("function dcBar"))
    check("a mock's bytes never enter the page: it is only ever an iframe's src",
          "srcdoc" not in page)
    js = re.search(r"<script>(.*?)</script>", page, re.S).group(1)
    prelude = r"""
const _els = {};
function _cls() { const s = new Set(); return {add(...a){a.forEach(x=>s.add(x))}, remove(...a){a.forEach(x=>s.delete(x))},
  toggle(x, on){ if (on === undefined ? !s.has(x) : on) s.add(x); else s.delete(x); return s.has(x); }, contains(x){return s.has(x)}}; }
function _el(id) {
  if (_els[id]) return _els[id];
  const e = {id, _html: undefined, _inner: "", value: "", style: {}, dataset: {}, textContent: "",
    classList: _cls(), appendChild(){}, addEventListener(){}, setAttribute(){}, focus(){},
    clientWidth: 375, clientHeight: 600, querySelector: () => null, querySelectorAll: () => []};
  Object.defineProperty(e, "innerHTML", {get(){ return e._inner; }, set(v){
    e._inner = v;
    const m = /<iframe id="mvframe"[^>]*src="([^"]*)"/.exec(v);
    if (m) { const f = _el("mvframe"); f.src = m[1].replace(/&amp;/g, "&"); f.html = v; f.dataset = {}; }
  }});
  return (_els[id] = e);
}
globalThis.document = {getElementById: _el, addEventListener(){},
  createElement: () => _el("_new"), querySelectorAll: () => [], querySelector: () => null, body: _el("body")};
globalThis.window = globalThis;
globalThis.location = {origin: "http://dash", href: "http://dash/", search: "", pathname: "/"};
globalThis.matchMedia = q => ({matches: false, addEventListener(){}, addListener(){}});
const _posted = [];
let _commentThread = "D1:1.1";
let _answer = {ok: true, sandbox: "allow-scripts", projects: ["", "alpha", "beta"], mocks: []};
globalThis.fetch = async (url, opts) => {
  if (opts && opts.method === "POST") {
    _posted.push([url, JSON.parse(opts.body)]);
    if (url === "/api/mocks") return {json: async () => ({ok: true, thread: _commentThread}), headers: {get: () => null}};
    return {json: async () => ({ok: true, ref: "r1"}), headers: {get: () => null}};
  }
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
  _answer.mocks = [
    {id: "new-1", title: "Newest", project: "alpha", updated: 300, thread: "D1:1.1", task: "tsk_n",
     comments: [], versions: [{v: 1, url: "/mocks/raw/c1/new-1/1/index.html", created: 100, task: "tsk_o"},
                              {v: 2, url: "/mocks/raw/c2/new-1/2/index.html", created: 300, task: "tsk_n", thread: "D1:1.1"}]},
    {id: "old-1", title: "Older <b>x</b>", project: "", updated: 100, thread: "", task: "",
     comments: [{v: 1, at: 90, text: "earlier note"}], versions: [{v: 1, url: "/mocks/raw/c3/old-1/1/index.html", created: 100}]},
  ];
  togglePlay();
  await refreshPlay();
  const list = _el("pllist").innerHTML;
  out.order = [...list.matchAll(/data-mock="([^"]+)"/g)].map(m => m[1]);
  out.escaped = !list.includes("<b>x</b>");
  setPlayProject("alpha");
  out.alpha = [..._el("pllist").innerHTML.matchAll(/data-mock="([^"]+)"/g)].map(m => m[1]);
  setPlayProject("");
  out.none = [..._el("pllist").innerHTML.matchAll(/data-mock="([^"]+)"/g)].map(m => m[1]);
  setPlayProject("*");
  await openMock("new-1");
  const f = _el("mvframe");
  out.open = _el("mockview").classList.contains("open");
  out.latest = f.src;
  out.frame = f.html;
  out.widthPhone = f.style.width;
  setMockWidth("desktop");
  out.widthDesk = _el("mvframe").style.width;
  out.scaled = _el("mvframe").style.transform;
  setMockVersion("1");
  out.v1 = _el("mvframe").src;
  out.from = _el("mvfrom").innerHTML;
  out.query = deskQuery().toString();
  _el("mvtext").value = "Make the button bigger";
  await sendMockComment();
  out.posted = _posted.slice();
  out.status = _el("mvstatus").textContent;
  // The bot names no thread (it is now the operator's): nothing is sent,
  // though the mock's record still names one.
  _commentThread = "";
  const before = _posted.length;
  _el("mvtext").value = "Second note";
  await sendMockComment();
  out.blanked = _posted.slice(before);
  out.blankStatus = _el("mvstatus").textContent;
  closeMock();
  out.closed = !_el("mockview").classList.contains("open") && _el("mvstage").innerHTML === "";
  console.log(JSON.stringify(out));
})();
"""
    f = Path(tempfile.mkdtemp()) / "play.js"
    f.write_text(prelude + js + drive)
    r = _sp.run([node, str(f)], capture_output=True, text=True, timeout=60)
    if r.returncode != 0 or not r.stdout.strip():
        check("the Playground's code runs", False, (r.stderr or r.stdout)[-600:])
        return
    out = json.loads(r.stdout.strip().splitlines()[-1])
    check("listed newest first", out["order"] == ["new-1", "old-1"], out["order"])
    check("titles are escaped, never markup", out["escaped"])
    check("filtered by project", out["alpha"] == ["new-1"] and out["none"] == ["old-1"],
          (out["alpha"], out["none"]))
    check("a mock opens full-screen on its latest version",
          out["open"] and out["latest"] == "/mocks/raw/c2/new-1/2/index.html", out["latest"])
    check("in a frame sandboxed to allow-scripts and nothing more",
          'sandbox="allow-scripts"' in out["frame"] and "same-origin" not in out["frame"]
          and 'referrerpolicy="no-referrer"' in out["frame"], out["frame"])
    check("phone and desktop widths", out["widthPhone"] == "375px" and out["widthDesk"] == "1280px",
          (out["widthPhone"], out["widthDesk"]))
    check("1280 on a 375 stage is scaled to fit, not cut off", out["scaled"].startswith("scale(0.2"),
          out["scaled"])
    check("the version picker loads that version", out["v1"] == "/mocks/raw/c1/new-1/1/index.html", out["v1"])
    check("it links to the task and thread that made the version",
          "tsk_o" in out["from"] and "thread=D1%3A1.1" in out["from"], out["from"])
    check("the address names it, for a reload or a link",
          "view=playground" in out["query"] and "mock=new-1" in out["query"] and "v=1" in out["query"],
          out["query"])
    posted = [p for p in out["posted"] if p[0] in ("/api/mocks", "/api/send")]
    check("a comment is saved on the mock", posted and posted[0] == ["/api/mocks", {
        "action": "comment", "id": "new-1", "v": 1, "text": "Make the button bigger"}], posted)
    check("and sent into its thread, through the dashboard's own send",
          len(posted) == 2 and posted[1][0] == "/api/send" and posted[1][1]["key"] == "D1:1.1"
          and "Make the button bigger" in posted[1][1]["text"] and "new-1 v1" in posted[1][1]["text"]
          and posted[1][1]["client_id"], posted)
    check("as a mock comment, which /api/send sends without your grant, and without the "
          "agent-chosen title", posted[1][1].get("mock_comment") is True
          and "Newest" not in posted[1][1]["text"], posted)
    check("and says so", "sent" in out["status"], out["status"])
    check("when the bot names no thread, the mock's own record is not used in its place",
          [p[0] for p in out["blanked"]] == ["/api/mocks"] and "Saved" in out["blankStatus"],
          (out["blanked"], out["blankStatus"]))
    check("closing stops the mock: its frame goes", out["closed"])


def test_mock_publish_cli_and_route():
    import socket as _socket
    import mocks
    from localserver import LocalServer
    print("\n`silkworm mock publish` goes through the bot's /mocks, stamped with its turn")
    work = Path(tempfile.mkdtemp())
    st = mocks.MockStore(work / "store")
    running = [{"id": "tsk_cli", "thread": "D1:1.1"}, {"id": "tsk_2", "thread": "D1:1.1"},
               {"id": "tsk_op", "thread": "D9:9.9"}]
    ns = lift("handle_mocks", "mock_thread", "open_model_file", MOCKS=st, mocks=mocks,
              task_store=types.SimpleNamespace(by_state=lambda *s: list(running)),
              OPERATOR=types.SimpleNamespace(thread=lambda: "D9:9.9"),
              store=types.SimpleNamespace(
        get=lambda key: {"project": "alpha"} if key == "D1:1.1" else None),
        project_store=types.SimpleNamespace(slug_for=lambda n: n.lower(),
                                            get=lambda slug: {"slug": slug} if slug in ("alpha", "beta") else None),
        log=logging.getLogger("test"))
    with _socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = LocalServer(port)
    server.route("/mocks", ns["handle_mocks"])
    server.start()
    src = _mock_dir(work)

    def cli(*argv, thread="D1:1.1", task="tsk_cli"):
        env = {k: v for k, v in os.environ.items()
               if k not in ("SILKWORM_ROLE", "SILKWORM_THREAD", "SILKWORM_TASK_ID", "SILKWORM_TASK_ROLE")}
        env.update(SILKWORM_BOT_PORT=str(port), SILKWORM_ROLE="implementor")
        if thread:
            env["SILKWORM_THREAD"] = thread
        if task:
            env["SILKWORM_TASK_ID"] = task
        return subprocess.run([sys.executable, str(BASE / "bin" / "silkworm"), "mock", *argv],
                              capture_output=True, text=True, env=env, timeout=60, cwd=str(work))

    r = cli("publish", "mock-one", "--title", "Checkout flow")
    rec = next(iter(st.load().values()), {})
    check("a relative folder publishes, and says where to open it",
          r.returncode == 0 and "v1 (new)" in r.stdout and "view=playground&mock=" in r.stdout,
          r.stdout + r.stderr)
    check("stamped with the turn's task and thread, and the thread's project",
          rec.get("task") == "tsk_cli" and rec.get("thread") == "D1:1.1" and rec.get("project") == "alpha"
          and rec["versions"][0]["by"] == "implementor", rec)
    r = cli("publish", str(src), "--title", "Checkout flow", "--project", "beta", task="tsk_2")
    check("--project files it under that project", r.returncode == 0 and "under beta" in r.stdout,
          r.stdout)
    r = cli("publish", str(src), "--title", "checkout FLOW")
    check("again under the same title, a new version", r.returncode == 0 and "v2 (a new version)" in r.stdout,
          r.stdout)
    r = cli("publish", str(src), "--title", "X", "--project", "nope")
    check("an unknown project is refused", r.returncode == 1 and "no project" in r.stdout, r.stdout)
    r = cli("publish", str(work / "missing"), "--title", "X")
    check("a path that is not there is refused here", r.returncode == 1 and "does not exist" in r.stdout)
    r = cli("publish", str(src))
    check("no title is a usage error", r.returncode == 2 and "usage" in r.stdout, r.stdout)
    r = cli("list")
    check("an unknown subcommand is a usage error", r.returncode == 2)
    noidx = work / "noidx"
    noidx.mkdir()
    (noidx / "a.html").write_text("x")
    r = cli("publish", str(noidx), "--title", "No index")
    check("the store's refusal comes back in its words", r.returncode == 1 and "index.html" in r.stdout,
          r.stdout)
    out = ns["handle_mocks"]({"action": "publish", "path": str(src), "title": "Raw", "key": "not a key"})
    check("a key that is not a thread's is dropped, not stored",
          out["ok"] and st.get(out["id"])["thread"] == "", out)
    mt = ns["mock_thread"]
    check("the thread is the running caller task's, whatever the request names",
          mt("D5:5.5", "tsk_cli") == "D1:1.1")
    check("a named thread with no turn running on it is dropped", mt("D5:5.5", "") == "")
    check("one with a turn running is kept", mt("D1:1.1", "") == "D1:1.1")
    check("the operator's thread never, even its own turn's",
          mt("D9:9.9", "") == "" and mt("D1:1.1", "tsk_op") == "")
    r = cli("publish", str(src), "--title", "Aimed", thread="D9:9.9", task="")
    aimed = next(m for m in st.load().values() if m["title"] == "Aimed")
    check("so a turn that names the operator's thread publishes into none", aimed["thread"] == "", aimed)
    out = ns["handle_mocks"]({"action": "comment", "id": rec["id"], "text": "Nice"})
    check("the route records a comment and names the thread it goes to",
          out["ok"] and out["thread"] == "D1:1.1" and st.get(rec["id"])["comments"][-1]["text"] == "Nice")
    check("anything else is refused", not ns["handle_mocks"]({"action": "delete"})["ok"])


def test_roles_tell_agents_how_to_publish_a_mock():
    import roles as R
    print("\nthe implementor's and the assistant's prompts say how to publish a mock")
    for role in ("implementor", "assistant"):
        p = R.system_prompt(role, bin="/opt/sw/bin/silkworm")
        check(f"{role}: names the command with the real binary",
              "/opt/sw/bin/silkworm mock publish <file-or-dir>" in p and "--title" in p and "{bin}" not in p)
        check(f"{role}: says mocks must be self-contained", "self-contained" in p and "Playground" in p)
    src = (BASE / "bot.py").read_text()
    check("and a Slack turn, which reads no role prompt, is told too",
          'roles.MOCK_NOTE.replace("{bin}", SILKWORM_BIN)' in src)
