"""3D models for the Playground: `silkworm model publish` and what it checks.

A model is a mock (mocks.py) of kind "model": one version is a set of named
parts, each one binary or ASCII STL file, which the dashboard shows in a
three.js viewer inside the same sandboxed frame a mock runs in. Nothing here
publishes; this is

  * the CLI's half -- gather the files named (a .scad, an .stl, or a folder of
    them), render each .scad to binary STL with OpenSCAD at a reduced detail
    ($fn), and stop with OpenSCAD's own words if it fails or draws nothing;
  * and the rules both halves hold a part to -- its name, its size, and that
    it is an STL with triangles in it -- which the bot checks again on the
    copy it makes (mocks.MockStore.publish), whatever the CLI said.

Stdlib only: bin/silkworm imports it.
"""

import os
import re
import shutil
import struct
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

#: The OpenSCAD the CLI runs, unless SILKWORM_OPENSCAD names another. Not on
#: PATH (a Mac app); STL export needs no display or OpenGL.
OPENSCAD_DEFAULT = "/Applications/OpenSCAD-2021.01.app/Contents/MacOS/OpenSCAD"
OPENSCAD_CANDIDATES = (OPENSCAD_DEFAULT, "/Applications/OpenSCAD.app/Contents/MacOS/OpenSCAD")

#: Reduced detail: circles of 24 sides are plenty to judge a part by, and keep
#: a mesh small. A file that sets $fn on a call itself keeps that.
DETAIL_FN = 24
#: Seconds one .scad may take to render.
RENDER_TIMEOUT = 600

#: A model's limits. The whole of a version is also held to mocks.MAX_BYTES.
MAX_PARTS = 24
MAX_PART_BYTES = 20 * 1024 * 1024

#: A part's name is its file's stem: in a file name, a URL and a label.
PART_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

SOURCES = (".scad", ".stl")


class Refused(ValueError):
    """Why the files named are not a model, in words for the caller."""


class RenderFailed(Exception):
    """OpenSCAD could not make a part: `.part`, and what it said (`.output`)."""

    def __init__(self, part: str, output: str, why: str = ""):
        super().__init__(f"{part}: {why or 'OpenSCAD failed'}")
        self.part, self.output, self.why = part, output, why


def openscad_path(env=None) -> str | None:
    """The OpenSCAD to run: SILKWORM_OPENSCAD if set (and there), else the
    install named above, else `openscad` on PATH."""
    env = os.environ if env is None else env
    want = (env.get("SILKWORM_OPENSCAD") or "").strip()
    if want:
        return want if os.access(want, os.X_OK) else None
    for p in OPENSCAD_CANDIDATES:
        if os.access(p, os.X_OK):
            return p
    return shutil.which("openscad")


def part_name(path: Path) -> str:
    return Path(path).stem


def stl_triangles(data: bytes) -> int:
    """How many triangles the STL `data` holds -- binary or ASCII. Raises
    Refused if it is neither, or is cut short."""
    if len(data) >= 84:
        (n,) = struct.unpack_from("<I", data, 80)
        if 84 + 50 * n == len(data):
            return n
    head = data[:512].lstrip().lower()
    if head.startswith(b"solid"):
        n = len(re.findall(rb"(?i)\bfacet\s+normal\b", data))
        if n and len(re.findall(rb"(?i)\bendfacet\b", data)) == n:
            return n
        if n == 0 and b"endsolid" in data[-512:].lower():
            return 0
        raise Refused("is an ASCII STL that is cut short or malformed")
    raise Refused("is not an STL file (neither binary nor ASCII STL)")


def ascii_to_binary(data: bytes) -> bytes:
    """An ASCII STL as binary STL: a fifth of the size, and what the viewer
    reads fastest. Raises Refused on a malformed file."""
    nums = re.compile(rb"[-+0-9.eE]+")
    tris = []
    for facet in re.split(rb"(?i)\bfacet\b", data)[1:]:
        normal = re.split(rb"(?i)outer", facet, 1)[0]
        verts = re.findall(rb"(?i)vertex\s+(\S+)\s+(\S+)\s+(\S+)", facet)
        if len(verts) != 3:
            raise Refused("is an ASCII STL with a facet that is not a triangle")
        try:
            nv = [float(x) for x in nums.findall(re.split(rb"(?i)normal", normal, 1)[-1])[:3]]
            nv = (nv + [0.0, 0.0, 0.0])[:3]
            tris.append(nv + [float(c) for v in verts for c in v])
        except ValueError:
            raise Refused("is an ASCII STL with a number that is not one")
    out = bytearray(b"silkworm binary STL".ljust(80, b" "))
    out += struct.pack("<I", len(tris))
    try:
        for t in tris:
            out += struct.pack("<12fH", *t, 0)
    except (OverflowError, struct.error):
        raise Refused("is an ASCII STL with a coordinate too large for an STL")
    return bytes(out)


def gather(paths) -> list[Path]:
    """The part files `paths` name, in order: each a .scad or .stl file, or a
    folder whose top-level .scad and .stl files are each a part. Raises
    Refused for anything else, or two parts with one name."""
    out: list[Path] = []
    for raw in paths:
        p = Path(raw).expanduser()
        if not p.exists():
            raise Refused(f"{raw} does not exist")
        if p.is_dir():
            found = sorted(x for x in p.iterdir()
                           if x.suffix.lower() in SOURCES and x.is_file() and not x.name.startswith("."))
            if not found:
                raise Refused(f"{raw} has no .scad or .stl files at its top")
            out.extend(found)
        elif p.suffix.lower() in SOURCES:
            out.append(p)
        else:
            raise Refused(f"{p.name} is not a .scad or .stl file")
    seen: dict[str, Path] = {}
    for p in out:
        name = part_name(p)
        if not PART_RE.match(name):
            raise Refused(f"{p.name}: a part's name is letters, digits, '.', '-' and '_' "
                          "(at most 64); rename the file")
        if name.lower() in seen:
            raise Refused(f"two parts named {name!r}: {seen[name.lower()]} and {p}")
        seen[name.lower()] = p
    if len(out) > MAX_PARTS:
        raise Refused(f"{len(out)} parts; a model is at most {MAX_PARTS}. Name the printable "
                      "parts rather than a whole folder")
    return out


def render(scad: Path, out: Path, openscad: str, fn: int = DETAIL_FN,
           timeout: int = RENDER_TIMEOUT) -> int:
    """`scad` rendered to binary STL at `out`, with every top-level $fn set to
    `fn`. Returns its triangle count; raises RenderFailed with OpenSCAD's
    output when it fails, times out, or draws nothing."""
    name = part_name(scad)
    cmd = [openscad, "-o", str(out), "--export-format", "binstl", "-D", f"$fn={int(fn)}",
           str(scad.resolve())]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, errors="replace",
                           timeout=timeout, cwd=str(scad.resolve().parent), stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired as e:
        said = e.stderr or ""
        if isinstance(said, bytes):
            said = said.decode("utf-8", "replace")
        raise RenderFailed(name, said, f"OpenSCAD took over {timeout}s")
    except OSError as e:
        raise RenderFailed(name, "", f"OpenSCAD could not be run ({e})")
    said = ((r.stderr or "") + (r.stdout or "")).strip()
    if r.returncode != 0:
        raise RenderFailed(name, said, f"OpenSCAD exited {r.returncode}")
    try:
        data = out.read_bytes()
    except OSError:
        raise RenderFailed(name, said, "OpenSCAD wrote no STL")
    try:
        n = stl_triangles(data)
    except Refused as e:
        raise RenderFailed(name, said, f"OpenSCAD's output {e}")
    if n == 0:
        raise RenderFailed(name, said, "OpenSCAD drew nothing (no top-level geometry)")
    if len(data) == 84 + 50 * n:              # binary already
        return n
    out.write_bytes(ascii_to_binary(data))      # an OpenSCAD that ignored binstl
    return n


def build(paths, outdir: Path, openscad: str | None = None, fn: int = DETAIL_FN,
          workers: int = 4) -> list[dict]:
    """Every part `paths` names, as an STL in `outdir` (<name>.stl): .scad
    rendered, .stl copied as it is. Returns [{name, triangles, bytes, from}]
    in order. Raises Refused (not a model, too big, no OpenSCAD) or
    RenderFailed (the first part OpenSCAD failed on)."""
    files = gather(paths)
    outdir = Path(outdir)
    scads = [p for p in files if p.suffix.lower() == ".scad"]
    if scads and not openscad:
        raise Refused(f"OpenSCAD is not installed at {OPENSCAD_DEFAULT} (nor on PATH); install "
                      "it, set SILKWORM_OPENSCAD to its binary, or publish .stl files")
    results: dict[Path, int] = {}
    for p in files:
        if p.suffix.lower() == ".stl":
            if p.stat().st_size > MAX_PART_BYTES:
                raise Refused(f"{p.name} is {p.stat().st_size / 1e6:.1f} MB; a part is at most "
                              f"{MAX_PART_BYTES // (1024 * 1024)} MB")
            data = p.read_bytes()
            try:
                n = stl_triangles(data)
                if len(data) != 84 + 50 * n:
                    data = ascii_to_binary(data)   # checks each facet, as the bot will
            except Refused as e:
                raise Refused(f"{p.name} {e}")
            if n == 0:
                raise Refused(f"{p.name} has no triangles")
            (outdir / f"{part_name(p)}.stl").write_bytes(data)
            results[p] = n
    if scads:
        with ThreadPoolExecutor(max_workers=max(1, min(workers, len(scads)))) as ex:
            futs = {p: ex.submit(render, p, outdir / f"{part_name(p)}.stl", openscad, fn)
                    for p in scads}
            errors = []
            for p in scads:
                try:
                    results[p] = futs[p].result()
                except RenderFailed as e:
                    errors.append(e)
            if errors:
                raise errors[0]
    out, total = [], 0
    for p in files:
        size = (outdir / f"{part_name(p)}.stl").stat().st_size
        if size > MAX_PART_BYTES:
            raise Refused(f"{p.name} renders to {size / 1e6:.1f} MB; a part is at most "
                          f"{MAX_PART_BYTES // (1024 * 1024)} MB -- try a lower --fn")
        total += size
        out.append({"name": part_name(p), "triangles": results[p], "bytes": size, "from": str(p)})
    return out


def tempdir() -> Path:
    return Path(tempfile.mkdtemp(prefix="silkworm-model-"))


# --- a file the dashboard was clicked on -------------------------------------
# A .scad or .stl a thread holds (an attachment, an artifact) opens in the
# Playground's viewer: rendered and published on the click, through build()
# and the bot's publish as `silkworm model publish` does. The file on disk is
# not where it was written: the bot stores each under `<epoch>-<name>` (chat
# attachments, outbox artifacts), so `include <params.scad>` beside it finds
# nothing. stage() puts it back among its own: the thread's other files under
# the names they were sent with, in one scratch folder, then renders there.

#: What OpenSCAD reads from beside a file: include/use, import(), surface().
COMPANIONS = (".scad", ".stl", ".dxf", ".svg", ".off", ".obj", ".3mf", ".amf",
              ".csv", ".json", ".dat", ".png")
#: A companion bigger than this is not copied in (it is not one).
MAX_COMPANION_BYTES = 25 * 1024 * 1024


def safe_part(stem: str) -> str:
    """`stem` as a part's name (PART_RE): what is not a letter, digit, '.',
    '-' or '_' becomes '-'. "part" when nothing is left."""
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", stem or "").strip("-._")[:64]
    return s if PART_RE.match(s) else "part"


def sha256_file(path: Path) -> str:
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def stage(target: Path, name: str, companions, dest: Path) -> Path:
    """`target` (a file sent as `name`) copied into `dest` among
    `companions` -- [(path on disk, the name it was sent with)], oldest first,
    so the newest of a name wins -- each under its sent name. Returns the copy
    of `target` to render: under its part's name (safe_part), which is also
    the model's one part; its sent name is there too, for a companion that
    includes it. Only plain files of COMPANIONS' kinds; nothing is followed
    out of `dest`."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)

    def put(src: Path, as_name: str) -> None:
        as_name = Path(as_name or "").name
        if not as_name or as_name.startswith(".") or Path(as_name).suffix.lower() not in COMPANIONS:
            return
        try:
            src = Path(src)
            if src.is_symlink() or not src.is_file() or src.stat().st_size > MAX_COMPANION_BYTES:
                return
            shutil.copyfile(src, dest / as_name)
        except OSError:
            pass

    for src, sent in companions or ():
        if Path(src) != Path(target):
            put(src, sent)
    sent = Path(name or Path(target).name).name
    suffix = Path(sent).suffix.lower() or Path(target).suffix.lower()
    put(target, sent)
    out = dest / f"{safe_part(Path(sent).stem)}{suffix}"
    if out.name != sent and out.exists():
        # A helper of that name is the thread's own: kept, and the part named apart.
        out = dest / f"{safe_part(Path(sent).stem)[:58]}-part{suffix}"
    shutil.copyfile(target, out)
    return out
