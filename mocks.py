"""The Playground's store: working mocks agents publish for you to try.

A mock is a self-contained page -- one .html file, or a folder with an
index.html and its assets -- that a task or a thread ran

    silkworm mock publish <file-or-dir> --title "<t>" [--project P]

to share. The bot copies it here (the CLI only names the path: a turn runs in
a worktree, the store is the bot's install), as

    mocks/index.json                        every mock, and its versions
    mocks/<id>/v<n>/<the files>             one published copy each

and the dashboard's Playground lists them and runs them. Publishing a title
the project already has adds a version rather than a second mock, so a mock
iterated on is one card with a version picker.

The files are untrusted code. Nothing here runs or parses them; the
dashboard serves them only from /mocks/raw/, inside a sandboxed iframe, under
a CSP that forbids every connection (visualizer.MOCK_CSP). What this module
guarantees is what reaches disk: regular files only (no symlink, which would
let a "mock" serve ~/.ssh from the dashboard), relative paths that stay inside
the version's directory, and at most MAX_FILES files and MAX_BYTES bytes.

Only the bot writes (publish, comment) -- under one lock, the store held in
the file. The dashboard reads with repair=False and never writes.
"""

import hashlib
import os
import re
import shutil
import stat
import tempfile
import threading
import time
from pathlib import Path

import jsonstore
import models

#: A published copy's limits. A mock is a page and its pictures, not a build
#: tree: a folder this big was pointed at the wrong place.
MAX_BYTES = 25 * 1024 * 1024
MAX_FILES = 400
#: Versions kept per mock: the oldest go (record and files) past this.
MAX_VERSIONS = 30
MAX_TITLE = 120
MAX_COMMENT = 4000
#: Comments kept per mock.
MAX_COMMENTS = 200

#: What a folder's walk skips rather than refuses: a checkout's and a Mac's
#: own clutter, never part of a page.
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", ".DS_Store"}

#: Ids are [a-z0-9-]: they are in URLs and are directory names.
ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,80}$")


class Refused(ValueError):
    """Why a publish or a comment was not taken, in words for the caller."""


def slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return s[:40].strip("-") or "mock"


def mock_id(title: str, project: str) -> str:
    """The same title in the same project is the same mock (a new version);
    in another project it is another mock. Case and spacing don't matter."""
    norm = " ".join((title or "").lower().split())
    digest = hashlib.sha1(f"{project or ''}\n{norm}".encode()).hexdigest()[:8]
    return f"{slugify(title)}-{digest}"


def safe_rel(rel: str) -> str | None:
    """`rel` as a stored file's path, or None if it could leave its version's
    directory (absolute, '..', backslashes, empty parts, NUL)."""
    if not rel or "\x00" in rel or "\\" in rel or rel.startswith("/"):
        return None
    parts = rel.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return None
    return rel


def _open_nofollow(src: Path, rel: str, single: bool) -> int:
    """`rel` under `src`, opened for reading without following a symlink at
    any level -- `src` itself included. collect() looked first, but a folder
    swapped for a symlink between that look and this copy would otherwise be
    followed, and the bot (which makes the copy) reads far more than a turn
    should be able to publish. Also refuses anything not a regular file with
    one link. Raises Refused."""
    flags = os.O_RDONLY | os.O_NOFOLLOW
    try:
        if single:
            fd = os.open(src, flags)
        else:
            dfd = os.open(src, flags | os.O_DIRECTORY)
            try:
                for part in rel.split("/")[:-1]:
                    nxt = os.open(part, flags | os.O_DIRECTORY, dir_fd=dfd)
                    os.close(dfd)
                    dfd = nxt
                fd = os.open(rel.split("/")[-1], flags, dir_fd=dfd)
            finally:
                os.close(dfd)
    except OSError as e:
        raise Refused(f"{rel} could not be read as a plain file ({e.strerror or e}); "
                      "was it changed while publishing?")
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
        os.close(fd)
        raise Refused(f"{rel} is not a plain file of the mock's own")
    return fd


def collect(src: Path) -> tuple[list[tuple[Path, str]], str]:
    """The files `src` publishes, as (path on disk, stored relative path), and
    the entry page. Raises Refused for anything that is not a mock or is too
    big. Reads nothing but sizes."""
    src = Path(src).expanduser()
    if src.is_symlink():
        raise Refused(f"{src} is a symlink; publish the real file or folder")
    if src.is_file():
        if src.suffix.lower() not in (".html", ".htm"):
            raise Refused(f"{src.name} is not an .html file; a mock is one .html "
                          "file, or a folder with an index.html")
        size = src.stat().st_size
        if src.stat().st_nlink > 1:
            raise Refused(f"{src.name} is a hard link; publish a copy of the page")
        if size > MAX_BYTES:
            raise Refused(f"{src.name} is {size / 1e6:.1f} MB; a mock is at most "
                          f"{MAX_BYTES // (1024 * 1024)} MB")
        return [(src, "index.html")], "index.html"
    if not src.is_dir():
        raise Refused(f"{src} is neither a file nor a folder")
    if not (src / "index.html").is_file() or (src / "index.html").is_symlink():
        raise Refused(f"{src} has no index.html at its top; the mock opens on that")
    out, total = [], 0
    for root, dirs, files in os.walk(src, followlinks=False):
        rootp = Path(root)
        for d in list(dirs):
            # Dotted folders (.git, .env.d, ...) and build clutter are never a
            # page's, and a .secret beside the page is exactly what must not
            # be served.
            if d in SKIP_DIRS or d.startswith("."):
                dirs.remove(d)
            elif (rootp / d).is_symlink():
                raise Refused(f"{(rootp / d).relative_to(src)} is a symlink; a mock "
                              "holds its own files")
        for name in sorted(files):
            if name in SKIP_DIRS or name.startswith("."):
                continue
            p = rootp / name
            rel = p.relative_to(src).as_posix()
            if p.is_symlink():
                raise Refused(f"{rel} is a symlink; a mock holds its own files")
            if not p.is_file():
                continue
            if p.stat().st_nlink > 1:
                raise Refused(f"{rel} is a hard link; a mock holds its own files")
            if safe_rel(rel) is None:
                raise Refused(f"{rel!r} is not a path a mock can hold")
            total += p.stat().st_size
            out.append((p, rel))
            if len(out) > MAX_FILES:
                raise Refused(f"{src} has more than {MAX_FILES} files; is it the "
                              "mock's folder, or a whole project?")
            if total > MAX_BYTES:
                raise Refused(f"{src} is over {MAX_BYTES // (1024 * 1024)} MB; a "
                              "mock is a page and its assets")
    return out, "index.html"


#: What a mock can be: a page (one .html, or a folder with an index.html), or
#: a 3D model (models.py) -- STL parts the dashboard's viewer draws.
KINDS = ("page", "model")


def collect_model(src: Path, order=None) -> list[tuple[Path, str]]:
    """The parts a model publishes, as (path on disk, stored name <part>.stl):
    a folder's top-level .stl files (what `silkworm model publish` rendered
    into), or one .stl file. In `order` where it names them. Raises Refused.
    Reads nothing but sizes; publish checks each copy is an STL."""
    src = Path(src).expanduser()
    if src.is_symlink():
        raise Refused(f"{src} is a symlink; publish the real file or folder")
    if src.is_file():
        found = [src]
    elif src.is_dir():
        found = sorted(p for p in src.iterdir() if p.suffix.lower() == ".stl"
                       and not p.name.startswith("."))
    else:
        raise Refused(f"{src} is neither a file nor a folder")
    out, total, seen = [], 0, set()
    for p in found:
        if p.is_symlink() or not p.is_file():
            raise Refused(f"{p.name} is not a plain file; a model holds its own parts")
        if p.suffix.lower() != ".stl":
            raise Refused(f"{p.name} is not an .stl file")
        if p.stat().st_nlink > 1:
            raise Refused(f"{p.name} is a hard link; a model holds its own parts")
        name = models.part_name(p)
        if not models.PART_RE.match(name) or name.lower() in seen:
            raise Refused(f"{p.name} is not a part name a model can hold")
        seen.add(name.lower())
        total += p.stat().st_size
        if p.stat().st_size > models.MAX_PART_BYTES or total > MAX_BYTES:
            raise Refused(f"{p.name}: over the size a model may be (a part at most "
                          f"{models.MAX_PART_BYTES // (1024 * 1024)} MB, all of them "
                          f"{MAX_BYTES // (1024 * 1024)} MB); render at a lower --fn")
        out.append((p, p.name))      # its own name: publish opens it by that
    if not out:
        raise Refused(f"{src} has no .stl parts")
    if len(out) > models.MAX_PARTS:
        raise Refused(f"{len(out)} parts; a model is at most {models.MAX_PARTS}")
    rank = {n: i for i, n in enumerate(order or [])}
    out.sort(key=lambda x: (rank.get(models.part_name(x[0]), len(rank)), x[1]))
    return out


class MockStore:
    """mocks/index.json and the copies beside it. One per process that
    writes (the bot); readers use load()."""

    def __init__(self, root: Path, clock=time.time):
        self.root = Path(root)
        self.index = self.root / "index.json"
        self.clock = clock
        self.lock = threading.Lock()

    # --- reading -----------------------------------------------------------
    def load(self, repair: bool = True) -> dict:
        data = jsonstore.load(self.index, default={}, repair=repair)
        return data if isinstance(data, dict) else {}

    def get(self, mid: str) -> dict | None:
        return self.load(repair=False).get(mid)

    def version_dir(self, mid: str, v: int) -> Path | None:
        """Where version `v` of mock `mid` is on disk, if it is a real one."""
        if not ID_RE.match(mid or ""):
            return None
        try:
            v = int(v)
        except (TypeError, ValueError):
            return None
        rec = self.get(mid)
        if not rec or not any(x.get("v") == v for x in rec.get("versions") or []):
            return None
        d = self.root / mid / f"v{v}"
        return d if d.is_dir() else None

    def version(self, mid: str, v) -> dict | None:
        """Version `v`'s record (its kind, parts, ...), if it is a real one."""
        if self.version_dir(mid, v) is None:
            return None
        rec = self.get(mid) or {}
        return next((x for x in rec.get("versions") or [] if x.get("v") == int(v)), None)

    def file_path(self, mid: str, v, rel: str) -> Path | None:
        """The stored file `rel` of a version, or None -- never anything
        outside that version's directory, whatever `rel` says."""
        d = self.version_dir(mid, v)
        rel = safe_rel(rel or "index.html")
        if d is None or rel is None:
            return None
        p = d / rel
        try:
            if p.is_symlink() or not p.is_file():
                return None
            if d.resolve() not in p.resolve().parents:
                return None
        except OSError:
            return None
        return p

    # --- writing (the bot) ----------------------------------------------------
    def publish(self, src, title: str, project: str = "", task: str = "",
                thread: str = "", by: str = "", kind: str = "page", order=None,
                source: dict | None = None) -> dict:
        """Copy `src` in as a new mock or the next version of the mock with
        this title. Returns {"mock": record, "version": n, "new": bool}.
        kind "model": `src` is STL parts (collect_model), each checked once
        copied to be an STL with triangles in it. `source` ({path, sha256}):
        the one file the version was made from, when the dashboard published
        it on a click (find_source finds it again)."""
        title = " ".join((title or "").split())
        if not title:
            raise Refused("a mock needs --title")
        if len(title) > MAX_TITLE:
            raise Refused(f"the title is over {MAX_TITLE} characters")
        project = (project or "").strip()
        if kind not in KINDS:
            raise Refused(f"not a kind of mock: {kind!r}")
        if kind == "model":
            files, entry = collect_model(Path(src), order), "index.html"
        else:
            files, entry = collect(Path(src))
        mid = mock_id(title, project)
        with self.lock:
            data = self.load()
            rec = data.get(mid)
            had = (rec or {}).get("kind") or "page"
            if rec and had != kind:
                raise Refused(f"{rec['title']!r} is a {'3D model' if had == 'model' else 'page mock'}"
                              f" already; publish this under another title")
            now = self.clock()
            v = max([x.get("v", 0) for x in (rec or {}).get("versions") or []] or [0]) + 1
            # A version folder the index no longer names (a save that failed,
            # an index set back) is never written into or over: skip past it.
            while (self.root / mid / f"v{v}").exists():
                v += 1
            # Copied beside its place, then renamed in: a reader never sees a
            # version half there, and a refused copy leaves nothing behind.
            (self.root / mid).mkdir(parents=True, exist_ok=True)
            tmp = Path(tempfile.mkdtemp(prefix=f".v{v}-", dir=self.root / mid))
            try:
                size = 0
                root = Path(src).expanduser()
                single = len(files) == 1 and files[0][0] == root
                for p, rel in files:
                    dest = tmp / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    fd = _open_nofollow(root, rel, single)
                    with os.fdopen(fd, "rb") as fh, open(dest, "xb") as out:
                        shutil.copyfileobj(fh, out)
                    size += dest.stat().st_size
                if size > MAX_BYTES:       # grew while it was being copied
                    raise Refused(f"over {MAX_BYTES // (1024 * 1024)} MB once copied")
                parts = []
                for p, rel in files if kind == "model" else []:
                    # The copy, not the source: what is checked is what is served.
                    try:
                        stl = (tmp / rel).read_bytes()
                        n = models.stl_triangles(stl)
                        if n and len(stl) != 84 + 50 * n:
                            # ASCII: stored as binary, which also checks every
                            # facet is a triangle the viewer can draw.
                            stl = models.ascii_to_binary(stl)
                            (tmp / rel).write_bytes(stl)
                            n = models.stl_triangles(stl)
                    except models.Refused as e:
                        raise Refused(f"{rel} {e}")
                    if len(stl) > models.MAX_PART_BYTES:
                        raise Refused(f"{rel} is over {models.MAX_PART_BYTES // (1024 * 1024)} MB once copied")
                    if n == 0:
                        raise Refused(f"{rel} has no triangles; nothing to show")
                    parts.append({"name": models.part_name(Path(rel)), "file": rel, "triangles": n,
                                  "bytes": (tmp / rel).stat().st_size})
                os.replace(tmp, self.root / mid / f"v{v}")
            except BaseException:
                shutil.rmtree(tmp, ignore_errors=True)
                raise
            version = {"v": v, "created": now, "task": task or "", "thread": thread or "",
                       "by": by or "", "entry": entry, "files": len(files), "bytes": size,
                       "kind": kind}
            if source:
                version["source"] = {"path": str(source.get("path") or ""),
                                     "sha256": str(source.get("sha256") or "")}
            if kind == "model":
                version["parts"] = parts
                version["bytes"] = sum(x["bytes"] for x in parts)    # ASCII stored as binary
            new = rec is None
            if new:
                rec = {"id": mid, "title": title, "project": project, "created": now,
                       "versions": [], "comments": [], "kind": kind}
            rec["title"] = title          # the latest spelling
            rec["versions"] = (rec.get("versions") or []) + [version]
            # Where "made by" links and comments go: the newest version's
            # turn -- kept from an older one when this was published outside any.
            rec["updated"] = now
            rec.setdefault("task", "")
            rec.setdefault("thread", "")
            if task:
                rec["task"] = task
            if thread:
                rec["thread"] = thread
            dropped = rec["versions"][:-MAX_VERSIONS]
            rec["versions"] = rec["versions"][-MAX_VERSIONS:]
            data[mid] = rec
            jsonstore.save(self.index, data)
            for old in dropped:
                shutil.rmtree(self.root / mid / f"v{old.get('v')}", ignore_errors=True)
        return {"mock": rec, "version": v, "new": new}

    def comment(self, mid: str, text: str, v=None, by: str = "") -> dict:
        """Record your note on a mock (version `v`, else its latest). The
        dashboard posts the same note into the mock's thread itself."""
        text = (text or "").strip()
        if not text:
            raise Refused("an empty comment")
        if len(text) > MAX_COMMENT:
            raise Refused(f"a comment is at most {MAX_COMMENT} characters")
        with self.lock:
            data = self.load()
            rec = data.get(mid)
            if not rec:
                raise Refused(f"no mock {mid}")
            vs = [x.get("v") for x in rec.get("versions") or []]
            try:
                v = int(v) if v not in (None, "") else (vs[-1] if vs else 0)
            except (TypeError, ValueError):
                raise Refused("not a version number")
            if v not in vs:
                raise Refused(f"{rec['title']} has no version {v}")
            note = {"at": self.clock(), "v": v, "text": text, "by": by or ""}
            rec["comments"] = ((rec.get("comments") or []) + [note])[-MAX_COMMENTS:]
            data[mid] = rec
            jsonstore.save(self.index, data)
        return {"mock": rec, "comment": note}


def find_source(data: dict, path: str, sha256: str) -> tuple[str, int] | None:
    """The model version made from the file at `path` with these bytes
    (`sha256`) -- (mock id, version) -- newest first, or None. A file edited
    since is a new version; the same bytes at another path are not this."""
    best = None
    for rec in (data or {}).values():
        if not isinstance(rec, dict) or (rec.get("kind") or "page") != "model":
            continue
        for v in rec.get("versions") or []:
            src = v.get("source") if isinstance(v, dict) else None
            if (isinstance(src, dict) and path and sha256 and src.get("path") == path
                    and src.get("sha256") == sha256):
                if best is None or (v.get("created") or 0) >= best[2]:
                    best = (rec.get("id"), v.get("v"), v.get("created") or 0)
    return (best[0], best[1]) if best else None


def listing(data: dict, project: str | None = None) -> list[dict]:
    """The Playground's list: newest (last published) first, narrowed to
    `project` when one is given ("" for mocks filed under none)."""
    out = [r for r in data.values() if isinstance(r, dict) and r.get("versions")]
    if project is not None:
        out = [r for r in out if (r.get("project") or "") == project]
    return sorted(out, key=lambda r: -(r.get("updated") or r.get("created") or 0))
