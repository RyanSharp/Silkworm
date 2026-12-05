"""A file the dashboard can't show opens an in-page sheet on an iPhone/iPad
instead of being navigated to (visualizer: onFileLinkClick, openFileSheet).

In the home-screen app a plain navigation to a download replaces the app's
only page with iOS's file view, which has no way back but closing the app.
Every file link the page draws -- chat and drawer chips, a task page's, the
viewer's Download, a model chip's ⬇, the Playground's .3mf -- is caught by
one capture-phase click guard and opens the sheet; on a computer the same
links download as they always did."""

from harness import *  # noqa: F401,F403

import re
import subprocess as _sp


PRELUDE = r"""
const _els = {};
function _cls() { const s = new Set(); return {add(...a){a.forEach(x=>s.add(x))}, remove(...a){a.forEach(x=>s.delete(x))},
  toggle(x, on){ if (on === undefined ? !s.has(x) : on) s.add(x); else s.delete(x); return s.has(x); }, contains(x){return s.has(x)}}; }
function _el(id) {
  if (_els[id]) return _els[id];
  const e = {id, _inner: "", value: "", style: {}, dataset: {}, textContent: "", _attrs: {},
    classList: _cls(), appendChild(){}, addEventListener(){}, focus(){}, blur(){},
    setAttribute(k, v){ e._attrs[k] = String(v); }, getAttribute(k){ return e._attrs[k] ?? null; },
    removeAttribute(k){ delete e._attrs[k]; },
    clientWidth: 375, clientHeight: 600, querySelector: () => null, querySelectorAll: () => []};
  Object.defineProperty(e, "innerHTML", {get(){ return e._inner; }, set(v){ e._inner = v; }});
  return (_els[id] = e);
}
const _docListeners = [];
globalThis.addEventListener = () => {};
globalThis.document = {getElementById: _el, documentElement: {dataset: {theme: "light"}},
  addEventListener(type, fn, capture){ _docListeners.push({type, fn, capture}); },
  createElement: () => _el("_new"), querySelectorAll: () => [], querySelector: () => null, body: _el("body"),
  activeElement: null};
globalThis.window = globalThis;
globalThis.location = {origin: "http://dash", href: "http://dash/?thread=D1", search: "", pathname: "/"};
let _standalone = false;
globalThis.matchMedia = q => ({matches: /standalone/.test(q) ? _standalone : false, addEventListener(){}, addListener(){}});
const _nav = {userAgent: "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)", platform: "MacIntel", maxTouchPoints: 0};
Object.defineProperty(globalThis, "navigator", {value: _nav, configurable: true, writable: true});
const _fetched = [];
globalThis.fetch = async (url, opts) => {
  url = String(url);
  _fetched.push(url);
  if (url.includes("/download?")) return {ok: true, status: 200, blob: async () => new Blob(["PK\u0003\u0004data"])};
  return {ok: true, status: 200, json: async () => ({sessions: [], tasks: []}), text: async () => "",
          headers: {get: () => null}};
};
globalThis.setInterval = () => 0;
globalThis.setTimeout = (f, ms) => 0;
globalThis.localStorage = {getItem: () => null, setItem(){}};
process.on("unhandledRejection", e => { console.error(e); });
"""

DRIVE = r"""
// Anchors as the browser would build them from the page's own markup.
function _unesc(v) { return v.replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&lt;/g, "<")
  .replace(/&gt;/g, ">").replace(/&amp;/g, "&"); }
function anchorsIn(html, where) {
  const out = [];
  for (const m of String(html).matchAll(/<a\s([^>]*)>/g)) {
    const attrs = {};
    for (const a of m[1].matchAll(/([\w-]+)(?:="([^"]*)")?/g)) attrs[a[1]] = a[2] === undefined ? "" : _unesc(a[2]);
    const dataset = {};
    for (const k of Object.keys(attrs)) if (k.startsWith("data-")) dataset[k.slice(5)] = attrs[k];
    const el = {tagName: "A", attrs, dataset, getAttribute: k => (k in attrs ? attrs[k] : null),
      closest: sel => sel === "a" ? el : (where && where.includes(sel) ? {} : null)};
    out.push(el);
  }
  return out;
}
function click(el) {
  const e = {target: el, prevented: false, stopped: false,
    preventDefault(){ this.prevented = true; }, stopPropagation(){ this.stopped = true; }};
  for (const l of _docListeners) if (l.type === "click" && l.capture) l.fn(e);
  return e;
}
const tick = async () => { for (let i = 0; i < 8; i++) await new Promise(r => setImmediate(r)); };
const sheet = () => ({open: fileSheetOpen(), html: _el("fsbox").innerHTML});
function phone(standaloneApp) {
  _nav.userAgent = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15";
  _nav.platform = "iPhone"; _nav.maxTouchPoints = 5; _standalone = !!standaloneApp;
}
function computer() {
  _nav.userAgent = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)"; _nav.platform = "MacIntel";
  _nav.maxTouchPoints = 0; _standalone = false;
}
(async () => {
  const out = {};
  const zip = {name: "build logs.zip", path: "/art/D1/1700-build logs.zip", exists: true, size: 2400000, ts: 1700000000, direction: "out"};
  const json = {name: "plan.json", path: "/art/D1/1701-plan.json", exists: true, size: 812, ts: 1700000100, direction: "in"};
  const odd = {name: "capture.xyz", path: "/art/D1/1702-capture.xyz", exists: true, size: 40, ts: 1700000200, direction: "out"};
  const bare = {name: "README", path: "/art/D1/1703-README", exists: true, size: 9, ts: 1700000300, direction: "out"};
  const scad = {name: "riser.scad", path: "/art/D1/1704-riser.scad", exists: true, size: 120, ts: 1700000400, direction: "out"};
  const png = {name: "shot.png", path: "/art/D1/1705-shot.png", exists: true, size: 99, ts: 1700000500, direction: "out"};
  active = {key: "D1", title: "Build the release", kind: "thread"};
  tview.key = "D1"; tview.files = [zip, json, odd, bare, scad, png];
  out.guard = _docListeners.filter(l => l.type === "click" && l.capture && l.fn === onFileLinkClick).length;

  // Every place a file link is drawn: chips (chat, drawer, task page), a
  // model chip's ⬇, the viewer's Download, the Playground's .3mf, a model's
  // error Download.
  const chips = [zip, json, odd, bare].map(f => attachHtml(f)).join("");
  out.chipHtml = attachHtml(zip);
  const places = {
    chat: attachRow([zip, json, odd, bare]),
    drawer: drawerHtml([zip, json, odd, bare, scad, png]),
    taskchip: attachHtml(zip, "task"),
    model: attachHtml(scad),
    viewer: '<a id="mviewdl" class="vbtn" href="/download?path=%2Fart%2FD1%2F1705-shot.png" download="shot.png">',
    studio: studioButtons({studio: "/models/3mf/abc/riser-1-v1.3mf", v: 1}),
  };
  out.places = {};
  for (const [k, h] of Object.entries(places))
    out.places[k] = anchorsIn(h).map(a => ({href: a.getAttribute("href"), target: fileLinkTarget(a)}));

  // A computer: links are left alone, as before.
  computer();
  const zc = anchorsIn(chips)[0];
  let e = click(zc);
  out.desktop = {prevented: e.prevented, open: fileSheetOpen()};

  // The home-screen app on an iPhone.
  phone(true);
  out.home = {};
  for (const [k, f] of [["zip", zip], ["json", json], ["odd", odd], ["bare", bare]]) {
    const a = anchorsIn(attachHtml(f))[0];
    _fetched.length = 0;
    e = click(a);
    const first = sheet();
    await tick();
    out.home[k] = {prevented: e.prevented, stopped: e.stopped, firstOpen: first.open, first: first.html,
                   after: sheet().html, fetched: _fetched.slice(), file: fileSheet && fileSheet.file
                     ? {name: fileSheet.file.name, type: fileSheet.file.type, size: fileSheet.file.size} : null};
    closeFileSheet();
  }
  out.closed = sheet();
  // An image or video tile isn't a link; an inline /download (the viewer's
  // own image) isn't a file to save; an ordinary link isn't one either.
  e = click(anchorsIn('<a href="/download?inline=1&amp;path=%2Fart%2FD1%2F1705-shot.png">')[0]);
  out.inline = {prevented: e.prevented, open: fileSheetOpen()};
  e = click(anchorsIn('<a class="ghost" href="https://slack.com/archives/x" target="_blank">')[0]);
  out.plain = {prevented: e.prevented, open: fileSheetOpen()};
  // The model chip's ⬇ and the viewer's Download are caught.
  e = click(anchorsIn(places.model).find(a => /download/.test(a.getAttribute("href"))));
  out.modelDl = {prevented: e.prevented, html: sheet().html};
  closeFileSheet();
  e = click(anchorsIn(places.viewer)[0]);
  out.viewerDl = {prevented: e.prevented, html: sheet().html};
  closeFileSheet();
  e = click(anchorsIn(places.studio)[0]);
  out.studio = {prevented: e.prevented, html: sheet().html};
  closeFileSheet();
  // From the Playground's viewer, it says so.
  e = click(anchorsIn(places.studio, ["#mockview"])[0]);
  out.studioPg = sheet().html;
  closeFileSheet();

  // Share: the fetched file itself, to iOS's share sheet; the sheet stays.
  const shared = [];
  _nav.canShare = d => !!(d && d.files);
  _nav.share = async d => { shared.push(d); };
  click(anchorsIn(attachHtml(zip))[0]);
  out.preparing = sheet().html;
  await tick();
  out.ready = sheet().html;
  await shareFileSheet();
  out.shared = shared.map(d => ({files: (d.files || []).map(f => ({name: f.name, type: f.type})), url: d.url || "", title: d.title}));
  out.afterShare = sheet();
  _nav.share = async d => { const x = new Error("cancelled"); x.name = "AbortError"; throw x; };
  await shareFileSheet();
  out.afterCancel = sheet();
  _nav.share = async d => { throw new Error("nope"); };
  await shareFileSheet();
  out.afterFail = sheet().html;
  // One it couldn't fetch is shared as its link.
  closeFileSheet();
  const realFetch = globalThis.fetch;
  globalThis.fetch = async () => ({ok: false, status: 404});
  shared.length = 0;
  _nav.share = async d => { shared.push(d); };
  click(anchorsIn(attachHtml(json))[0]);
  await tick();
  await shareFileSheet();
  out.linkShare = shared.map(d => ({files: !!d.files, url: d.url || ""}));
  globalThis.fetch = realFetch;
  // Escape closes it, and only it: the next listener (the viewer's, a task
  // page's) never sees the key.
  let reached = 0;
  const after = {type: "keydown", fn: () => { reached++; }, capture: false};
  _docListeners.push(after);
  const keyE = {key: "Escape", target: {}, stopped: false, stopImmediatePropagation(){ this.stopped = true; }, preventDefault(){}};
  for (const l of _docListeners) { if (l.type === "keydown") l.fn(keyE); if (keyE.stopped) break; }
  _docListeners.splice(_docListeners.indexOf(after), 1);
  out.escape = {open: fileSheetOpen(), reached};
  closeFileSheet();

  // Safari on an iPhone (not the home-screen app): a Download as well.
  phone(false);
  click(anchorsIn(attachHtml(zip))[0]);
  out.safari = sheet().html;
  // The sheet's own links (Open in Safari, Download) are its actions: not caught again.
  const own = anchorsIn(sheet().html, ["#filesheet"]);
  out.own = own.map(a => { const x = click(a); return {href: a.getAttribute("href"), prevented: x.prevented}; });
  out.ownOpen = fileSheetOpen();
  closeFileSheet();

  // A task page's chip: the sheet says which task.
  taskPageId = "tsk_abc123";
  taskFiles = [zip];
  tview.files = [];
  click(anchorsIn(attachHtml(zip, "task"))[0]);
  out.task = sheet().html;
  closeFileSheet();
  // The viewer's Download, on a task page's image: the task's too.
  viewCtx = "task";
  click(anchorsIn('<a id="mviewdl" href="/download?path=%2Fart%2FD1%2F1700-build%20logs.zip" download="x">', ["#mview"])[0]);
  out.taskViewer = sheet().html;
  closeFileSheet();
  console.log(JSON.stringify(out));
})();
"""


def _run(js: str):
    node = shutil.which("node")
    if not node:
        check("node is installed (the page's own code is run here)", False)
        return None
    f = Path(tempfile.mkdtemp()) / "sheet.js"
    f.write_text(PRELUDE + js + DRIVE)
    r = _sp.run([node, str(f)], capture_output=True, text=True, timeout=60)
    if r.returncode != 0 or not r.stdout.strip():
        check("the page's code runs", False, (r.stderr or r.stdout)[-1500:])
        return None
    return json.loads(r.stdout.strip().splitlines()[-1])


def test_file_links_open_the_sheet_on_a_phone_and_download_on_a_computer():
    print("\nfile links: a sheet on an iPhone/iPad (never a navigation), a download on a computer")
    sys.argv = ["x"]
    import visualizer as V
    js = re.search(r"<script>(.*?)</script>", V.PAGE, re.S).group(1)
    out = _run(js)
    if out is None:
        return
    check("the file guard listens on the document, capture phase (before any link is followed)", out["guard"] == 1, out["guard"])
    check("a chip is still a download link (a computer, a long-press keep working)",
          out["chipHtml"].startswith('<a class="fchip" href="/download?path=%2Fart%2FD1%2F1700-build%20logs.zip"')
          and 'download="build logs.zip"' in out["chipHtml"] and 'data-ctx="thread"' in out["chipHtml"],
          out["chipHtml"])
    pl = out["places"]
    for k in ("chat", "drawer", "taskchip", "model", "viewer", "studio"):
        dl = [a for a in pl[k] if a["href"] and ("/download" in a["href"] or ".3mf" in a["href"])]
        check(f"every file link drawn in {k} is one the guard routes to the sheet",
              dl and all(a["target"] for a in dl), pl[k])
    check("...a chip's to its own path and name",
          pl["chat"][0]["target"]["path"] == "/art/D1/1700-build logs.zip"
          and pl["chat"][0]["target"]["name"] == "build logs.zip", pl["chat"][0])
    check("...the Playground's .3mf by its URL and name",
          any(a["target"] and a["target"]["name"] == "riser-1-v1.3mf" and a["target"]["url"].endswith("/models/3mf/abc/riser-1-v1.3mf")
              for a in pl["studio"]), pl["studio"])
    check("a computer: the click is not touched, no sheet", out["desktop"] == {"prevented": False, "open": False},
          out["desktop"])
    h = out["home"]
    for k in ("zip", "json", "odd", "bare"):
        check(f"home-screen app: tapping the {k} file stays in the page and opens the sheet at once",
              h[k]["prevented"] and h[k]["stopped"] and h[k]["firstOpen"], h[k])
    z = h["zip"]["after"]
    check("the sheet names it, its type, its size and where it came from",
          "build logs.zip" in z and "ZIP archive (.zip)" in z and "2.3 MB" in z.replace("2.29", "2.3")
          and "Claude sent it" in z and "Build the release" in z, z)
    check("a .json says JSON and that you sent it", "JSON (.json)" in h["json"]["after"]
          and "You sent it" in h["json"]["after"], h["json"]["after"])
    check("an unknown type says so", "XYZ file" in h["odd"]["after"] and "File of unknown type" in h["bare"]["after"],
          (h["odd"]["after"], h["bare"]["after"]))
    check("Open in Safari: the file's full URL in a new tab, which the app shows in a view it can close",
          'id="fssafari" href="http://dash/download?path=%2Fart%2FD1%2F1700-build%20logs.zip" target="_blank" rel="noopener"' in z, z)
    check("no Download in the home-screen app (it would leave the page)", 'id="fsdl"' not in z, z)
    check("and a Close", 'onclick="closeFileSheet()">Close</button>' in z, z)
    check("closing closes it", out["closed"] == {"open": False, "html": ""}, out["closed"])
    check("an inline /download (the viewer's own image) is not caught", out["inline"] == {"prevented": False, "open": False})
    check("nor an ordinary link", out["plain"] == {"prevented": False, "open": False})
    check("a model chip's ⬇ opens the sheet", out["modelDl"]["prevented"] and "riser.scad" in out["modelDl"]["html"],
          out["modelDl"])
    check("so does the viewer's Download", out["viewerDl"]["prevented"] and "shot.png" in out["viewerDl"]["html"],
          out["viewerDl"])
    check("and the Playground's .3mf", out["studio"]["prevented"] and "riser-1-v1.3mf" in out["studio"]["html"]
          and "3MF project" in out["studio"]["html"], out["studio"])
    check("from the Playground's viewer the sheet says so", "the Playground" in out["studioPg"], out["studioPg"])
    check("with share: Preparing… while the file is fetched", 'disabled>Preparing…' in out["preparing"], out["preparing"])
    check("then Share / Save…", 'id="fsshare" type="button" onclick="shareFileSheet()">Share / Save…' in out["ready"],
          out["ready"])
    check("Share hands iOS the file itself, typed, under its own name",
          out["shared"] == [{"files": [{"name": "build logs.zip", "type": "application/zip"}], "url": "", "title": "build logs.zip"}],
          out["shared"])
    check("the sheet is still there when iOS's closes", out["afterShare"]["open"] and "Share / Save" in out["afterShare"]["html"])
    check("cancelling iOS's share sheet says nothing", out["afterCancel"]["open"]
          and 'id="fserr"></div>' in out["afterCancel"]["html"], out["afterCancel"]["html"][-200:])
    check("a failed share says so", "Couldn't share: nope" in out["afterFail"], out["afterFail"][-200:])
    check("one it couldn't fetch goes as its link",
          out["linkShare"] == [{"files": False, "url": "http://dash/download?path=%2Fart%2FD1%2F1701-plan.json"}],
          out["linkShare"])
    check("Escape closes it, and nothing under it", out["escape"] == {"open": False, "reached": 0}, out["escape"])
    check("Safari on an iPhone: the sheet, with a Download too",
          'id="fsdl" href="http://dash/download?path=%2Fart%2FD1%2F1700-build%20logs.zip" download="build logs.zip"' in out["safari"],
          out["safari"])
    check("the sheet's own Open in Safari and Download are followed, not caught again",
          len(out["own"]) == 2 and not any(a["prevented"] for a in out["own"]) and out["ownOpen"], out["own"])
    check("a task page's file says which task", "on task tsk_abc123" in out["task"], out["task"])
    check("so does the viewer's Download over a task page's media", "on task tsk_abc123" in out["taskViewer"],
          out["taskViewer"])


def test_file_sheet_markup_and_deep_link():
    print("\nthe sheet's markup sits above the viewer; ?thread=&file= opens it")
    sys.argv = ["x"]
    import visualizer as V
    check("the sheet is in the page, a dialog closed by its backdrop",
          '<div id="filesheet" role="dialog" aria-modal="true"' in V.PAGE
          and "if(event.target.id==='filesheet')closeFileSheet()" in V.PAGE)
    z = int(re.search(r"#filesheet \{[^}]*z-index: (\d+)", V.PAGE).group(1))
    mv = int(re.search(r"#mview \{[^}]*z-index: (\d+)", V.PAGE).group(1))
    mock = int(re.search(r"#mockview \{[^}]*z-index: (\d+)", V.PAGE).group(1))
    check("above the media viewer and the Playground's viewer (opened from either)", z > mv and z > mock, (z, mv, mock))
    check("a deep link opens one of the thread's own files in it",
          'q.get("file")' in V.PAGE and 'openFileSheet({path: want, ctx: "thread"})' in V.PAGE)
    check("the back gesture closes it", "if (fileSheetOpen()) closeFileSheet();" in V.PAGE)
