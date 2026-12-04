"""A 3D model as a Bambu Studio project: threemf.py, `silkworm model 3mf`,
and the Playground's "Open in Bambu Studio" (visualizer _serve_3mf)."""

from harness import *  # noqa: F401,F403

import io as _io
import struct as _struct
import xml.etree.ElementTree as _ET
import zipfile as _zipfile


def _box_stl(w: float, d: float, h: float, at=(0.0, 0.0, 0.0)) -> bytes:
    """A binary STL box w x d x h at `at`: 12 triangles, 8 corners."""
    x0, y0, z0 = at
    x1, y1, z1 = x0 + w, y0 + d, z0 + h
    v = [(x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0),
         (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1)]
    faces = [(0, 2, 1), (0, 3, 2), (4, 5, 6), (4, 6, 7), (0, 1, 5), (0, 5, 4),
             (1, 2, 6), (1, 6, 5), (2, 3, 7), (2, 7, 6), (3, 0, 4), (3, 4, 7)]
    out = bytearray(b"box".ljust(80, b" ")) + _struct.pack("<I", len(faces))
    for f in faces:
        out += _struct.pack("<3f", 0, 0, 0)
        for i in f:
            out += _struct.pack("<3f", *v[i])
        out += b"\0\0"
    return bytes(out)


#: The Bailey chair's five parts, at their real sizes (mm) and where OpenSCAD
#: modelled them: two near-plate-sized shells, a door wider than a 256 bed, a
#: tray modelled below z=0, a small foot pad.
BAILEY = [("bailey_chair_bottom", (245, 237, 225), (-8, -8, 0)),
          ("bailey_chair_top", (252.8, 251.7, 199), (-11.9, -11.9, 0)),
          ("bailey_front_door", (302.3, 179.9, 27.6), (-7.3, -173.4, 0)),
          ("bailey_tray", (203, 188, 153), (0, -18.4, -30)),
          ("bailey_foot_pad", (91, 80, 28.5), (0, 0, 0))]


def _bailey():
    return [(n, _box_stl(*size, at=at)) for n, size, at in BAILEY]


def _items(data: bytes):
    """Each build item's object name and its placed footprint/z range."""
    z = _zipfile.ZipFile(_io.BytesIO(data))
    ns = {"m": "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"}
    model = _ET.fromstring(z.read("3D/3dmodel.model"))
    objs = {}
    for o in model.findall("m:resources/m:object", ns):
        vs = [tuple(float(v.get(k)) for k in "xyz") for v in o.findall("m:mesh/m:vertices/m:vertex", ns)]
        objs[o.get("id")] = (o.get("name"), vs)
    out = []
    for it in model.findall("m:build/m:item", ns):
        name, vs = objs[it.get("objectid")]
        t = [float(x) for x in it.get("transform").split()]
        xs = [v[0] + t[9] for v in vs]
        ys = [v[1] + t[10] for v in vs]
        zs = [v[2] + t[11] for v in vs]
        out.append((name, (min(xs), min(ys), max(xs), max(ys)), (min(zs), max(zs)), t[:9]))
    return out


def test_threemf_builds_a_valid_project_with_every_part():
    import threemf
    print("\nthreemf.py: the Bailey chair's parts as one .3mf, every part in it, on the bed")
    data, rep = threemf.build(_bailey(), "Bailey chair")
    got = threemf.read(data)
    check("it is a 3MF package: content types, the root relationship, the model -- and nothing of Bambu's",
          got["files"] == ["3D/3dmodel.model", "[Content_Types].xml", "_rels/.rels"], got["files"])
    z = _zipfile.ZipFile(_io.BytesIO(data))
    check("the zip is whole (every member's CRC checks)", z.testzip() is None)
    ct = _ET.fromstring(z.read("[Content_Types].xml"))
    check("the model's content type is the 3D manufacturing one",
          any(d.get("Extension") == "model"
              and d.get("ContentType") == "application/vnd.ms-package.3dmanufacturing-3dmodel+xml" for d in ct))
    names = [o["name"] for o in got["objects"].values()]
    check("every part is an object, under its own name, in order",
          names == [n for n, _, _ in BAILEY], names)
    check("each with all its triangles, every corner shared once (a box: 12 triangles, 8 corners)",
          all(o["triangles"] == 12 and o["vertices"] == 8 for o in got["objects"].values()), got["objects"])
    check("and one build item each", sorted(i["objectid"] for i in got["items"]) == sorted(got["objects"]))
    model = z.read("3D/3dmodel.model").decode()
    check("in millimetres, saying who made it -- never claiming to be Bambu Studio",
          'unit="millimeter"' in model and '<metadata name="Application">Silkworm</metadata>' in model
          and "BambuStudio" not in model and '<metadata name="Title">Bailey chair</metadata>' in model)
    placed = _items(data)
    check("every part sits on the bed: its lowest point at z=0 (the tray was modelled below)",
          all(abs(zr[0]) < 1e-3 for _, _, zr, _ in placed), [(n, zr) for n, _, zr, _ in placed])
    check("unrotated, unscaled", all(t == [1, 0, 0, 0, 1, 0, 0, 0, 1] for *_, t in placed))
    boxes = [b for _, b, _, _ in placed]
    overlap = [(placed[i][0], placed[j][0]) for i in range(len(boxes)) for j in range(i + 1, len(boxes))
               if boxes[i][0] < boxes[j][2] and boxes[j][0] < boxes[i][2]
               and boxes[i][1] < boxes[j][3] and boxes[j][1] < boxes[i][3]]
    check("no two parts overlap", not overlap, overlap)
    sizes = {p["name"]: p["size"] for p in rep["parts"]}
    check("the report gives each part's size", sizes["bailey_front_door"] == (302.3, 179.9, 27.6)
          and sizes["bailey_tray"] == (203.0, 188.0, 153.0), sizes)
    over = [p["name"] for p in rep["parts"] if p["oversize"]]
    check("and says which is bigger than a 256 mm bed (the door) -- only that one", over == ["bailey_front_door"],
          over)
    check("five plates' worth on a 256 bed, every part on one", rep["plates"] == 5
          and sorted(p["plate"] for p in rep["parts"]) == [1, 2, 3, 4, 5], rep["parts"])
    on1 = [b for (n, b, _, _), p in zip(placed, rep["parts"]) if p["plate"] == 1]
    check("plate 1's part is inside plate 1", all(b[0] >= 0 and b[1] >= 0 and b[2] <= 256 and b[3] <= 256
                                                  for b in on1), on1)
    check("the same parts make the same bytes", threemf.build(_bailey(), "Bailey chair")[0] == data)
    big, rep2 = threemf.build(_bailey(), "Bailey chair", bed=(350, 320))
    check("a bigger printer's bed (H2D, 350 x 320): nothing is oversize",
          not any(p["oversize"] for p in rep2["parts"]) and threemf.read(big)["objects"], rep2["parts"])


def test_threemf_layout_and_mesh_rules():
    import threemf
    print("\nthreemf.py: plates are filled before a new one starts; bad meshes are refused")
    where = threemf.layout([(50, 50)] * 9)
    check("nine 50 mm parts share one 256 mm plate", {p for p, _, _ in where} == {1}, where)
    spots = [(x, y) for _, x, y in where]
    check("each at its own spot, inside the margins", len(set(spots)) == 9
          and all(threemf.MARGIN <= x and x + 50 <= 256 - threemf.MARGIN + 1e-9
                  and threemf.MARGIN <= y and y + 50 <= 256 - threemf.MARGIN + 1e-9 for x, y in spots), spots)
    where = threemf.layout([(200, 200), (30, 30), (200, 200)])
    check("two big parts go on two plates, the small one fills in after",
          sorted(p for p, _, _ in where) == [1, 2, 2] or sorted(p for p, _, _ in where) == [1, 1, 2]
          or sorted(p for p, _, _ in where) == [1, 2, 3], where)
    check("a part bigger than the bed is alone on its plate, centred",
          threemf.layout([(300, 100), (10, 10)]) == [(1, -22.0, 78.0), (2, threemf.MARGIN, threemf.MARGIN)],
          threemf.layout([(300, 100), (10, 10)]))
    check("plates sit on Bambu Studio's grid: a fifth of a plate apart, rows of ceil(sqrt(n))",
          threemf.plate_origin(1, 5) == (0, 0) and threemf.plate_origin(2, 5) == (256 * 1.2, 0)
          and threemf.plate_origin(4, 5) == (0, -256 * 1.2), [threemf.plate_origin(i, 5) for i in (1, 2, 4)])
    import itertools
    for sizes in ([(400, 100), (100, 100), (100, 100)], [(100, 400), (100, 100)] * 3,
                  [(400, 400), (500, 50), (30, 30), (260, 260)]):
        where = threemf.layout(sizes)
        n = max(p for p, _, _ in where)
        pitch = threemf.plate_pitch(sizes)
        boxes = []
        for (w, d), (p, x, y) in zip(sizes, where):
            ox, oy = threemf.plate_origin(p, n, pitch=pitch)
            boxes.append((ox + x, oy + y, ox + x + w, oy + y + d))
        hit = [(a, b) for a, b in itertools.combinations(range(len(boxes)), 2)
               if boxes[a][0] < boxes[b][2] and boxes[b][0] < boxes[a][2]
               and boxes[a][1] < boxes[b][3] and boxes[b][1] < boxes[a][3]]
        check(f"parts bigger than the bed don't reach into the next plate's parts: {sizes[:3]}", not hit,
              (where, boxes))
    check("with no part over the bed, plates sit at Studio's own spacing",
          threemf.plate_pitch([(100, 100)]) == (256 * 1.2, 256 * 1.2))
    check("oversize is either way round", not threemf.oversize((250, 100)) and not threemf.oversize((100, 250))
          and threemf.oversize((257, 10)) and not threemf.oversize((300, 200), (350, 320)))

    verts, tris = threemf.stl_mesh(_box_stl(1, 1, 1))
    check("a mesh is indexed: 8 corners, 12 triangles", len(verts) == 8 and len(tris) == 12)
    flat = bytearray(b"x".ljust(80, b" ")) + _struct.pack("<I", 2)
    for tri in (((0, 0, 0), (1, 0, 0), (0, 1, 0)), ((0, 0, 0), (0, 0, 0), (1, 1, 1))):
        flat += _struct.pack("<3f", 0, 0, 1) + b"".join(_struct.pack("<3f", *v) for v in tri) + b"\0\0"
    v2, t2 = threemf.stl_mesh(bytes(flat))
    check("a triangle with a repeated corner (3MF forbids them) is dropped", len(t2) == 1, (v2, t2))
    nan = bytearray(_box_stl(1, 1, 1))
    _struct.pack_into("<f", nan, 84 + 12, float("nan"))
    for bad, why in ((b"", "too short"), (_box_stl(1, 1, 1)[:-5], "length disagrees"),
                     (bytes(nan), "not a number")):
        try:
            threemf.build([("p", bad)])
            check(f"refused: {why}", False)
        except threemf.Refused as e:
            check(f"refused: {why}, naming the part", why in str(e) and str(e).startswith("p "), str(e))
    try:
        threemf.build([])
        check("no parts is refused", False)
    except threemf.Refused:
        check("no parts is refused", True)
    for raw, why in ((b"not a zip", "is not a zip"),):
        try:
            threemf.read(raw)
            check(f"read refuses what {why}", False)
        except threemf.Refused as e:
            check(f"read refuses what {why}", why in str(e))
    buf = _io.BytesIO()
    with _zipfile.ZipFile(buf, "w") as zz:
        zz.writestr("[Content_Types].xml", threemf.CONTENT_TYPES)
        zz.writestr("_rels/.rels", threemf.RELS)
        zz.writestr("3D/3dmodel.model", f'<model unit="millimeter" xmlns="{threemf.CORE_NS}"><resources>'
                    '<object id="1" type="model"><mesh><vertices><vertex x="0" y="0" z="0"/></vertices>'
                    '<triangles><triangle v1="0" v2="1" v3="2"/></triangles></mesh></object></resources>'
                    '<build><item objectid="1"/></build></model>')
    try:
        threemf.read(buf.getvalue())
        check("read refuses a triangle naming a corner that isn't there", False)
    except threemf.Refused as e:
        check("read refuses a triangle naming a corner that isn't there", "bad corner" in str(e))
    data, _ = threemf.build([("p", _box_stl(1, 1, 1))], "Chair\x02 <v7> & \"door\"\x1f")
    check("a title with control characters and markup still makes well-formed XML",
          threemf.read(data)["objects"]
          and _ET.fromstring(_zipfile.ZipFile(_io.BytesIO(data)).read("3D/3dmodel.model")).find(
              "{%s}metadata" % threemf.CORE_NS).text == 'Chair <v7> & "door"')
    bad = _io.BytesIO()
    with _zipfile.ZipFile(bad, "w") as zz:
        zz.writestr("[Content_Types].xml", threemf.CONTENT_TYPES)
        zz.writestr("_rels/.rels", threemf.RELS)
        zz.writestr("3D/3dmodel.model", "<model>\x02</model>")
    try:
        threemf.read(bad.getvalue())
        check("read refuses XML that is not well-formed (a Refused, not a crash)", False)
    except threemf.Refused as e:
        check("read refuses XML that is not well-formed (a Refused, not a crash)", "well-formed" in str(e))
    check("a file name from a title: safe characters, .3mf",
          threemf.file_name("Bailey chair v7 (front/door)") == "Bailey-chair-v7-front-door.3mf"
          and threemf.file_name("../..") == "model.3mf")


def test_threemf_reads_the_owners_studio_printer_and_nothing_else():
    import threemf
    print("\nthreemf.bambu_printer: the printer Studio has selected, from its own files only")
    home = Path(tempfile.mkdtemp())
    check("no Bambu Studio here: None", threemf.bambu_printer(home) is None)
    sd = home / "Library" / "Application Support" / "BambuStudio"
    (sd / "user" / "default" / "machine").mkdir(parents=True)
    (sd / "system" / "BBL" / "machine").mkdir(parents=True)
    (sd / "BambuStudio.conf").write_text(json.dumps({"presets": {
        "machine": "My H2D", "filament": "Bambu PLA Basic @BBL H2D", "process": "0.20mm Standard @BBL H2D"}})
        + "\n# MD5 checksum 0123456789ABCDEF\n")
    (sd / "user" / "default" / "machine" / "My H2D.json").write_text(json.dumps(
        {"name": "My H2D", "inherits": "Bambu Lab H2D 0.4 nozzle"}))
    (sd / "system" / "BBL" / "machine" / "Bambu Lab H2D 0.4 nozzle.json").write_text(json.dumps(
        {"name": "Bambu Lab H2D 0.4 nozzle", "printable_area": ["0x0", "350x0", "350x320", "0x320"]}))
    got = threemf.bambu_printer(home)
    check("the selected printer and filament, and its bed through `inherits`",
          got and got["printer"] == "My H2D" and got["filament"] == "Bambu PLA Basic @BBL H2D"
          and got["bed"] == (350.0, 320.0), got)
    (sd / "system" / "BBL" / "machine" / "Bambu Lab H2D 0.4 nozzle.json").write_text(json.dumps(
        {"name": "Bambu Lab H2D 0.4 nozzle", "inherits": "My H2D"}))
    check("a loop of `inherits` ends, with no bed rather than a wrong one",
          threemf.bambu_printer(home)["bed"] is None)
    (sd / "BambuStudio.conf").write_text("{not json")
    check("an unreadable .conf: None", threemf.bambu_printer(home) is None)
    src = (BASE / "threemf.py").read_text()
    code = _re.sub(r'"""[\s\S]*?"""|#.*', "", src)
    check("threemf.py never opens a socket, an HTTP request or a subprocess -- nothing reaches a printer",
          not any(x in code for x in ("socket", "urllib", "http.client", "subprocess", "mqtt", "ftplib",
                                      "requests")), "")


def _viz():
    sys.argv = ["x"]
    import visualizer as V
    return V


def test_dashboard_serves_a_models_3mf_for_bambu_studio():
    import threading
    import urllib.error
    import urllib.request
    import mocks
    import threemf
    print("\nthe dashboard serves a model version's .3mf at a keyed URL Studio can fetch")
    V = _viz()
    work = Path(tempfile.mkdtemp())
    st = mocks.MockStore(work / "store")
    parts = work / "parts"
    parts.mkdir()
    for n, b in _bailey():
        (parts / f"{n}.stl").write_bytes(b)
    mid = st.publish(parts, "Bailey chair", project="benji", kind="model",
                     order=[n for n, _, _ in BAILEY])["mock"]["id"]
    page = work / "page"
    page.mkdir()
    (page / "index.html").write_text("<h1>page</h1>")
    pid = st.publish(page, "A page")["mock"]["id"]
    saved = (V.MOCKS, V.tailscale_login, dict(V._THREEMF_CACHE))
    V.MOCKS = st
    V._THREEMF_CACHE.clear()
    srv = V.make_server("127.0.0.1", 0)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def req(path, headers=None, method="GET"):
        r = urllib.request.Request(base + path, headers=dict(headers or {}), method=method)
        try:
            with urllib.request.urlopen(r, timeout=20) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    try:
        doc = json.loads(req("/api/mocks")[2])
        ver = next(x for x in doc["mocks"] if x["id"] == mid)["versions"][0]
        url = ver.get("studio", "")
        check("/api/mocks gives a model version its .3mf's URL, named for the title",
              url.startswith("/models/3mf/") and url.endswith(f"/{mid}/1/Bailey-chair.3mf"), url)
        check("a page mock has none", "studio" not in next(x for x in doc["mocks"] if x["id"] == pid)["versions"][0])
        # Studio asks with no cookie and no browser headers at all.
        c, h, body = req(url, {"User-Agent": "BambuStudio/02.09.02.62"})
        check("Studio's plain GET gets the .3mf, as a download",
              c == 200 and h.get("Content-Type") == "model/3mf"
              and h.get("Content-Disposition") == 'attachment; filename="Bailey-chair.3mf"'
              and h.get("X-Content-Type-Options") == "nosniff", f"{c} {h}")
        got = threemf.read(body)
        check("and it holds every part of the chair",
              [o["name"] for o in got["objects"].values()] == [n for n, _, _ in BAILEY], got["objects"])
        c, h, _ = req(url, method="HEAD")
        check("HEAD answers its size without the body", c == 200 and int(h.get("Content-Length", 0)) == len(body))
        cap = url.split("/")[3]
        for bad, why in ((url.replace(cap, "0" * 32), "a wrong key"),
                         (url.replace(f"/{mid}/1/", f"/{mid}/2/"), "another version, the same key"),
                         (url[:-4] + ".stl", "not a .3mf"),
                         (V.studio_url(pid, 1, "A page"), "a page mock")):
            check(f"{why}: 404", req(bad)[0] == 404, bad)
        c, _, b = req(url, {"Origin": "null", "Sec-Fetch-Site": "cross-site", "Sec-Fetch-Dest": "empty"})
        check("a sandboxed mock's fetch of it is refused", c == 403 and b"sandboxed" in b, f"{c} {b[:80]!r}")
        V.tailscale_login = lambda: "owner@example.com"
        proxied = {"X-Forwarded-For": "100.64.0.9", "Tailscale-User-Login": "someone@else.com"}
        c, _, b = req(url, proxied)
        check("through tailscale serve, anyone but the owner is refused", c == 403 and b"not the Tailscale" in b,
              f"{c} {b[:80]!r}")
        c, _, b = req(url, dict(proxied, **{"Tailscale-User-Login": "owner@example.com"}))
        check("and the owner (Studio on their own laptop) gets it", c == 200 and b == body, c)
    finally:
        srv.shutdown()
        V.MOCKS, V.tailscale_login = saved[0], saved[1]
        V._THREEMF_CACHE.clear()
        V._THREEMF_CACHE.update(saved[2])


def test_page_offers_open_in_bambu_studio_for_models_only():
    import subprocess as _sp
    print("\nthe model view's 'Open in Bambu Studio': Studio's own URL scheme, and the .3mf to download")
    V = _viz()
    node = shutil.which("node")
    if not node:
        check("node is installed (the page's own code is run here)", False)
        return
    js = _re.search(r"<script>(.*?)</script>", V.PAGE, _re.S).group(1)
    fns = _re.search(r"\nconst esc = .*?\n", js).group(0) + "".join(
        _re.search(r"\nfunction " + n + r"\(.*?\n}\n", js, _re.S).group(0) for n in ("studioLink", "studioHere", "studioButtons"))
    drive = r"""
globalThis.location = {origin: "https://ryans-mac-mini-2.tail84ebd7.ts.net"};
const ver = {studio: "/models/3mf/abc/bailey-chair-1/1/Bailey-chair.3mf"};
const out = {link: studioLink(ver)};
const as = ua => { Object.defineProperty(globalThis, "navigator", {value: ua, configurable: true}); return studioButtons(ver); };
out.html = as({userAgent: "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Safari/605", maxTouchPoints: 0});
out.ipad = as({userAgent: "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) Safari/605", maxTouchPoints: 5});
out.phone = as({userAgent: "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X)", maxTouchPoints: 5});
console.log(JSON.stringify(out));
"""
    f = Path(tempfile.mkdtemp()) / "studio.js"
    f.write_text(fns + drive)
    r = _sp.run([node, str(f)], capture_output=True, text=True, timeout=60)
    if r.returncode != 0 or not r.stdout.strip():
        check("the page's Studio code runs", False, (r.stderr or r.stdout)[-800:])
        return
    out = json.loads(r.stdout.strip().splitlines()[-1])
    check("the link is bambustudioopen:// and the .3mf's whole https URL, encoded (what Studio decodes)",
          out["link"] == "bambustudioopen://https%3A%2F%2Fryans-mac-mini-2.tail84ebd7.ts.net%2Fmodels%2F3mf"
          "%2Fabc%2Fbailey-chair-1%2F1%2FBailey-chair.3mf", out["link"])
    check("an Open button and a download of the same .3mf",
          'id="mvstudio-open"' in out["html"] and "Open in Bambu Studio" in out["html"]
          and 'href="/models/3mf/abc/bailey-chair-1/1/Bailey-chair.3mf" download' in out["html"], out["html"])
    check("on an iPhone or iPad (no Studio there): only the download",
          all("mvstudio-open" not in out[k] and "bambustudioopen" not in out[k]
              and 'href="/models/3mf/abc/bailey-chair-1/1/Bailey-chair.3mf" download' in out[k]
              for k in ("ipad", "phone")), (out["ipad"], out["phone"]))
    check("the model view fills the buttons only for a model with a .3mf",
          'setHTML(document.getElementById("mvstudio"), model && ver.studio ? studioButtons(ver) : "")' in js)
    check("the bar has its place, hidden for a page mock",
          'id="mvstudio"' in V.PAGE and "#mockview:not(.model) .mv-studio { display: none; }" in V.PAGE)
    code = _re.sub(r"//.*", "", fns)
    check("nothing here talks to a printer: no fetch, socket or printer address",
          not any(x in code for x in ("fetch(", "WebSocket", "mqtt", "8883", "ftp")))


def test_model_3mf_cli():
    import mocks
    import threemf
    print("\n`silkworm model 3mf` writes a published model's .3mf")
    work = Path(tempfile.mkdtemp())
    st = mocks.MockStore(work / "home" / "mocks")
    parts = work / "parts"
    parts.mkdir()
    for n, b in _bailey():
        (parts / f"{n}.stl").write_bytes(b)
    mid = st.publish(parts, "Bailey chair", project="benji", kind="model",
                     order=[n for n, _, _ in BAILEY])["mock"]["id"]
    (parts / "bailey_tray.stl").unlink()
    st.publish(parts, "Bailey chair", project="benji", kind="model")
    fake_home = work / "user"
    fake_home.mkdir()

    def cli(*argv):
        env = {k: v for k, v in os.environ.items() if k not in ("SILKWORM_HOME",)}
        env.update(SILKWORM_HOME=str(work / "home"), HOME=str(fake_home))
        return subprocess.run([sys.executable, str(BASE / "bin" / "silkworm"), "model", "3mf", *argv],
                              capture_output=True, text=True, env=env, timeout=120, cwd=str(work))

    r = cli("bailey CHAIR", "--version", "1")
    out = work / "Bailey-chair.3mf"
    check("by title (any case): v1's .3mf, written here, named for the title",
          r.returncode == 0 and out.is_file() and "5 parts" in r.stdout, r.stdout + r.stderr)
    got = threemf.read(out.read_bytes())
    check("with every part", [o["name"] for o in got["objects"].values()] == [n for n, _, _ in BAILEY])
    check("it says what is too big for the bed, that Studio applies your settings, and how to open it",
          "bailey_front_door" in r.stdout and "bigger than the bed" in r.stdout
          and "Studio applies the ones you have selected" in r.stdout and "Arrange" in r.stdout
          and "open -a BambuStudio" in r.stdout, r.stdout)
    r = cli(mid, "--out", str(work / "sub" / "chair"))
    got = threemf.read((work / "sub" / "chair.3mf").read_bytes())
    check("by id, the latest version (4 parts), to the file named", r.returncode == 0
          and len(got["objects"]) == 4, r.stdout + r.stderr)
    for argv, code, why in ((("nope",), 1, "no 3D model"), (("bailey",), 1, "did you mean"),
                            ((mid, "--version", "9"), 1, "no version 9"),
                            ((mid, "--version", "x"), 2, "whole number"), ((), 2, "usage")):
        r = cli(*argv)
        check(f"{' '.join(argv) or '(nothing)'}: exit {code}, {why}", r.returncode == code and why in r.stdout,
              r.stdout + r.stderr)
    left = [p.name for p in work.rglob(".*.tmp")]
    check("no temp file is left behind", not left, left)
