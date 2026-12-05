"""A 3D model's parts as one .3mf project for Bambu Studio to open.

`silkworm model 3mf` and the Playground's "Open in Bambu Studio" both come
here. The .3mf is a zip (the 3MF core spec):

    [Content_Types].xml
    _rels/.rels                       -> 3D/3dmodel.model
    3D/3dmodel.model                  one <object> mesh per part, one <item> each

and nothing of Bambu's own (Metadata/*.config). Bambu Studio 2.9 opens a 3MF
another program wrote as geometry only -- "The 3mf is not from Bambu Lab,
load geometry data and color data only" -- and ignores any plate list in it
(Plater.cpp: plate data is applied only with a project's config), so a
plate list here would be a promise it doesn't keep.

Each part is set down on the bed (its lowest point at z=0) and laid out in
plate-sized groups: as many as fit go on plate 1, the rest beside it where
Bambu Studio's plates 2, 3, ... would be, a part bigger than the bed alone in
its group (and said so). Nothing overlaps. When there is more than one
group, the owner presses Arrange (A) in Studio, which makes the plates it
needs (ArrangeJob.cpp) and spreads the parts over them.

What it never holds is a print setting: no printer, process or filament
profile, no sliced G-code. Studio opens it with the printer and filament the
owner already has selected, and slices when the owner presses Slice. The
bed size used for the layout is the owner's printer's when its Studio
profiles can be read on this machine (bambu_printer()), else the 256 x 256 mm
plate every X1, P1 and A1 printer has.

Nothing here talks to a printer, Bambu's cloud, or the network at all.

Stdlib only: bin/silkworm imports it.
"""

import io
import json
import math
import os
import re
import struct
import zipfile
from pathlib import Path
from xml.sax.saxutils import quoteattr

#: The plate every X1, P1 and A1 printer has (mm): the layout's default.
DEFAULT_BED = (256.0, 256.0)
#: Room left around and between parts on a plate (mm).
MARGIN = 6.0
#: Bambu Studio's plate grid (PartPlate.hpp: LOGICAL_PART_PLATE_GAP): plates
#: sit a fifth of a plate apart, in rows of ceil(sqrt(count)).
PLATE_GAP = 1.0 / 5.0

CONTENT_TYPES = ('<?xml version="1.0" encoding="UTF-8"?>\n'
                 '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                 '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                 '<Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>'
                 '<Default Extension="config" ContentType="text/xml"/>'
                 '</Types>\n')
RELS = ('<?xml version="1.0" encoding="UTF-8"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Target="/3D/3dmodel.model" Id="rel0" '
        'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>'
        '</Relationships>\n')
CORE_NS = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"

#: A model the size the Playground holds (mocks.MAX_BYTES of binary STL) is
#: well under this once in a .3mf; more is refused rather than built.
MAX_TRIANGLES = 2_000_000


class Refused(ValueError):
    """Why the parts can't be made into a .3mf, in words for the caller."""


# --- reading the parts -------------------------------------------------------

def stl_mesh(data: bytes) -> tuple[list[tuple[float, float, float]], list[tuple[int, int, int]]]:
    """A binary STL as (vertices, triangles), each corner shared once -- a
    3MF mesh is indexed, an STL repeats every corner of every facet. Drops
    triangles with a repeated corner (zero area), which 3MF forbids."""
    if len(data) < 84:
        raise Refused("is not a binary STL (too short)")
    (n,) = struct.unpack_from("<I", data, 80)
    if 84 + 50 * n != len(data):
        raise Refused("is not a binary STL (its length disagrees with its triangle count)")
    if n > MAX_TRIANGLES:
        raise Refused(f"has {n:,} triangles; a .3mf here is at most {MAX_TRIANGLES:,}")
    index: dict[tuple[float, float, float], int] = {}
    verts: list[tuple[float, float, float]] = []
    tris: list[tuple[int, int, int]] = []
    for i in range(n):
        c = struct.unpack_from("<9f", data, 84 + 50 * i + 12)
        ids = []
        for k in (0, 3, 6):
            v = (c[k], c[k + 1], c[k + 2])
            if not all(math.isfinite(x) for x in v):
                raise Refused("has a corner that is not a number")
            j = index.get(v)
            if j is None:
                j = index[v] = len(verts)
                verts.append(v)
            ids.append(j)
        if len(set(ids)) == 3:
            tris.append((ids[0], ids[1], ids[2]))
    if not tris:
        raise Refused("has no triangles with any area")
    return verts, tris


def bounds(verts) -> tuple[tuple[float, float, float], tuple[float, float, float]]:
    xs, ys, zs = zip(*verts)
    return (min(xs), min(ys), min(zs)), (max(xs), max(ys), max(zs))


# --- laying parts out on plates ---------------------------------------------

def layout(sizes: list[tuple[float, float]], bed=DEFAULT_BED, margin: float = MARGIN):
    """Where each part (its footprint, w x d mm) goes: [(plate, x, y)], the
    position of its footprint's lower-left corner on that plate (1-based).
    Shelf packing, biggest first, a new plate when one is full; a part bigger
    than the bed less its margins goes alone on its own plate, centred (one
    bigger than the bed itself hangs over -- oversize() says so). Deterministic: the same parts always land the same."""
    bw, bd = bed
    order = sorted(range(len(sizes)), key=lambda i: (-sizes[i][1], -sizes[i][0], i))
    place: dict[int, tuple[int, float, float]] = {}
    plate, x, y, row_d = 0, 0.0, 0.0, 0.0
    started = False

    def new_plate():
        nonlocal plate, x, y, row_d, started
        plate += 1
        x, y, row_d, started = margin, margin, 0.0, False

    new_plate()
    for i in order:
        w, d = sizes[i]
        if w + 2 * margin > bw or d + 2 * margin > bd:            # a plate to itself
            if started:
                new_plate()
            place[i] = (plate, (bw - w) / 2, (bd - d) / 2)
            started = True
            new_plate()
            continue
        if x + w + margin > bw:                                  # next row
            x, y, row_d = margin, y + row_d + margin, 0.0
        if y + d + margin > bd:                                  # next plate
            new_plate()
        place[i] = (plate, x, y)
        started = True
        x += w + margin
        row_d = max(row_d, d)
    return [place[i] for i in range(len(sizes))]


def oversize(size: tuple[float, float], bed=DEFAULT_BED) -> bool:
    """Whether a footprint (w, d) is bigger than the bed, either way round:
    it can't be printed on this printer as it is."""
    w, d = size
    bw, bd = bed
    return not ((w <= bw and d <= bd) or (d <= bw and w <= bd))


def plate_origin(plate: int, count: int, bed=DEFAULT_BED, pitch=None) -> tuple[float, float]:
    """Where plate `plate` (1-based) of `count` sits: rows of ceil(sqrt(count))
    plates, the second row below the first, `pitch` (x, y) apart -- by
    default Bambu Studio's own spacing, a fifth of a plate between plates
    (PartPlateList::compute_origin)."""
    cols = max(1, math.ceil(math.sqrt(count)))
    i = plate - 1
    col, row = i % cols, i // cols
    px, py = pitch or (bed[0] * (1 + PLATE_GAP), bed[1] * (1 + PLATE_GAP))
    return col * px, -row * py


def plate_pitch(sizes, bed=DEFAULT_BED, margin: float = MARGIN) -> tuple[float, float]:
    """How far apart plates must be so nothing overlaps: Studio's spacing,
    widened when a part bigger than the bed hangs over its plate's edges
    (by up to half its overhang on each side, so two such side by side
    need the whole of it between them)."""
    bw, bd = bed
    ox = max([max(0.0, w + 2 * margin - bw) for w, _ in sizes] or [0.0])
    oy = max([max(0.0, d + 2 * margin - bd) for _, d in sizes] or [0.0])
    return (bw + max(bw * PLATE_GAP, ox + margin), bd + max(bd * PLATE_GAP, oy + margin))


# --- the owner's printer, when Studio's profiles are on this machine ---------

def studio_dirs(home: Path | None = None) -> list[Path]:
    """Where Bambu Studio keeps its settings on a Mac, newest name first."""
    home = Path(home or Path.home())
    sup = home / "Library" / "Application Support"
    return [sup / "BambuStudio", sup / "BambuStudioBeta"]


def _num_pairs(v) -> list[tuple[float, float]]:
    """printable_area as Studio writes it: ["0x0","256x0","256x256","0x256"]."""
    out = []
    for s in v if isinstance(v, list) else str(v or "").split(","):
        m = re.fullmatch(r"\s*(-?[0-9.]+)\s*x\s*(-?[0-9.]+)\s*", str(s))
        if m:
            out.append((float(m.group(1)), float(m.group(2))))
    return out


def bambu_printer(home: Path | None = None) -> dict | None:
    """The printer and filament Bambu Studio has selected on this machine,
    read from its own files -- {"printer", "filament", "bed": (w, d) or None,
    "conf"} -- or None if Studio has never run here. Reads files only; never
    the printer, the network or Bambu's cloud. A bed is only given when the
    selected printer's profile (user or system) names its printable_area."""
    for d in studio_dirs(home):
        conf = d / "BambuStudio.conf"
        try:
            raw = conf.read_text(errors="replace")
        except OSError:
            continue
        # The .conf is JSON, sometimes followed by a "# MD5 checksum" line.
        try:
            data = json.loads(raw.split("\n# MD5")[0])
        except ValueError:
            continue
        presets = data.get("presets") if isinstance(data, dict) else None
        if not isinstance(presets, dict):
            continue
        printer = str(presets.get("machine") or presets.get("printer") or "")
        fil = presets.get("filament") or ""
        if not fil:
            fil = next((str(v) for k, v in sorted(presets.items()) if k.startswith("filament")), "")
        out = {"printer": printer, "filament": str(fil), "bed": None, "conf": str(conf)}
        if printer:
            out["bed"] = _bed_of(d, printer)
        return out
    return None


def _bed_of(studio: Path, printer: str):
    """The bed (w, d) of the printer profile named `printer`: a user preset
    (user/<id>/machine/<name>.json), or a system one (system/BBL/machine/),
    following `inherits` to the profile that names printable_area."""
    seen = set()
    name = printer
    for _ in range(8):
        if not name or name in seen:
            return None
        seen.add(name)
        found = None
        for p in list((studio / "user").glob(f"*/machine/{name}.json")) + \
                list((studio / "system").glob(f"*/machine/{name}.json")):
            try:
                found = json.loads(p.read_text(errors="replace"))
                break
            except (OSError, ValueError):
                continue
        if not isinstance(found, dict):
            return None
        pts = _num_pairs(found.get("printable_area"))
        if len(pts) >= 3:
            xs, ys = zip(*pts)
            w, d = max(xs) - min(xs), max(ys) - min(ys)
            if 50 <= w <= 2000 and 50 <= d <= 2000:
                return (w, d)
        name = str(found.get("inherits") or "")
    return None


# --- writing the .3mf --------------------------------------------------------

def _fmt(x: float) -> str:
    s = f"{x:.4f}".rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def build(parts: list[tuple[str, bytes]], title: str = "", bed=None) -> tuple[bytes, dict]:
    """`parts` -- [(name, binary STL)] -- as one .3mf, and a report:
    {"plates", "parts": [{name, plate, size: (w, d, h), oversize}], "bed",
    "triangles"}. Raises Refused (with the part's name) for a part that
    is not a binary STL with area."""
    if not parts:
        raise Refused("no parts")
    bed = tuple(bed or DEFAULT_BED)
    meshes = []
    total = 0
    for name, data in parts:
        try:
            verts, tris = stl_mesh(data)
        except Refused as e:
            raise Refused(f"{name} {e}")
        total += len(tris)
        if total > MAX_TRIANGLES:
            raise Refused(f"over {MAX_TRIANGLES:,} triangles in all")
        lo, hi = bounds(verts)
        meshes.append((name, verts, tris, lo, hi))
    sizes = [(hi[0] - lo[0], hi[1] - lo[1]) for _, _, _, lo, hi in meshes]
    where = layout(sizes, bed)
    plates = max(p for p, _, _ in where)
    pitch = plate_pitch(sizes, bed)

    out = io.StringIO()
    w = out.write
    w('<?xml version="1.0" encoding="UTF-8"?>\n')
    w(f'<model unit="millimeter" xml:lang="en-US" xmlns="{CORE_NS}">\n')
    w(f' <metadata name="Title">{_esc(title or "Silkworm model")}</metadata>\n')
    w(' <metadata name="Application">Silkworm</metadata>\n')
    w(' <resources>\n')
    report_parts = []
    for i, (name, verts, tris, lo, hi) in enumerate(meshes):
        safe_name = quoteattr(_XML_BAD.sub("", name))
        w(f'  <object id="{i + 1}" type="model" name={safe_name}>\n   <mesh>\n    <vertices>\n')
        # Each part's own corner at its origin: the build item puts it on its plate.
        ox, oy, oz = lo
        w("".join(f'     <vertex x="{_fmt(x - ox)}" y="{_fmt(y - oy)}" z="{_fmt(z - oz)}"/>\n'
                  for x, y, z in verts))
        w('    </vertices>\n    <triangles>\n')
        w("".join(f'     <triangle v1="{a}" v2="{b}" v3="{c}"/>\n' for a, b, c in tris))
        w('    </triangles>\n   </mesh>\n  </object>\n')
    w(' </resources>\n <build>\n')
    for i, (name, verts, tris, lo, hi) in enumerate(meshes):
        plate, x, y = where[i]
        px, py = plate_origin(plate, plates, bed, pitch)
        w(f'  <item objectid="{i + 1}" transform="1 0 0 0 1 0 0 0 1 '
          f'{_fmt(px + x)} {_fmt(py + y)} 0" printable="1"/>\n')
        sw, sd = sizes[i]
        report_parts.append({"name": name, "plate": plate,
                             "size": (round(sw, 1), round(sd, 1), round(hi[2] - lo[2], 1)),
                             "oversize": oversize(sizes[i], bed),
                             "triangles": len(tris)})
    w(' </build>\n</model>\n')

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        # Fixed dates: the same parts make the same bytes.
        def put(name, text):
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, text.encode("utf-8"))
        put("[Content_Types].xml", CONTENT_TYPES)
        put("_rels/.rels", RELS)
        put("3D/3dmodel.model", out.getvalue())
    return buf.getvalue(), {"plates": plates, "parts": report_parts, "bed": bed,
                            "triangles": total}


#: What XML 1.0 can't hold at all, even escaped: C0 controls but tab, LF, CR.
_XML_BAD = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")


def _esc(s: str) -> str:
    return quoteattr(_XML_BAD.sub("", s))[1:-1]


def file_name(title: str) -> str:
    """A .3mf's file name from a model's title: safe on any disk and in a
    Content-Disposition header."""
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", title or "").strip("-.")
    return (s[:80] or "model") + ".3mf"


def read(data: bytes) -> dict:
    """What a .3mf holds, read back as a slicer would: {"objects": {id:
    {"name", "vertices", "triangles"}}, "items": [{objectid, transform}],
    "files": [every name in the zip]}.
    Raises Refused if it isn't a well-formed 3MF package. The suite's and
    the CLI's check of what was written."""
    import xml.etree.ElementTree as ET
    try:
        z = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise Refused("is not a zip")
    names = set(z.namelist())
    for need in ("[Content_Types].xml", "_rels/.rels", "3D/3dmodel.model"):
        if need not in names:
            raise Refused(f"has no {need}")
    try:
        rels = ET.fromstring(z.read("_rels/.rels"))
        model = ET.fromstring(z.read("3D/3dmodel.model"))
    except ET.ParseError as e:
        raise Refused(f"has XML that is not well-formed ({e})")
    targets = [r.get("Target") for r in rels]
    if "/3D/3dmodel.model" not in targets:
        raise Refused("_rels/.rels does not point at /3D/3dmodel.model")
    ns = {"m": CORE_NS}
    if model.get("unit") != "millimeter":
        raise Refused("its unit is not millimeter")
    objects = {}
    for o in model.findall("m:resources/m:object", ns):
        vs = o.findall("m:mesh/m:vertices/m:vertex", ns)
        ts = o.findall("m:mesh/m:triangles/m:triangle", ns)
        for t in ts:
            ids = [int(t.get(k)) for k in ("v1", "v2", "v3")]
            if len(set(ids)) != 3 or not all(0 <= i < len(vs) for i in ids):
                raise Refused(f"object {o.get('id')} has a triangle with a bad corner")
        objects[o.get("id")] = {"name": o.get("name"), "vertices": len(vs), "triangles": len(ts)}
    items = [{"objectid": it.get("objectid"), "transform": it.get("transform")}
             for it in model.findall("m:build/m:item", ns)]
    for it in items:
        if it["objectid"] not in objects:
            raise Refused(f"a build item names object {it['objectid']}, which is not there")
    return {"objects": objects, "items": items, "files": sorted(names)}


def from_version(vdir: Path, parts: list[dict], title: str, bed=None) -> tuple[bytes, dict]:
    """A stored model version (mocks.py: <vdir>/<part>.stl, `parts` its
    record's list) as a .3mf. Reads only files the record names, inside
    `vdir`."""
    vdir = Path(vdir)
    got = []
    for p in parts:
        rel = str(p.get("file") or "")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\.stl", rel, re.I):
            raise Refused(f"{rel!r} is not a part file")
        f = vdir / rel
        if f.is_symlink() or not f.is_file():
            raise Refused(f"{rel} is missing")
        got.append((str(p.get("name") or Path(rel).stem), f.read_bytes()))
    return build(got, title, bed)
