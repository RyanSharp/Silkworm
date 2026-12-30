"""The Trader view's Research tab: trader's research catalog and study docs, read-only.

Trader owns the facts, the dashboard owns the pixels. trader's
scripts/research_catalog.py writes one document for the dashboard,
data/research/catalog.json (schema: trader docs/research_catalog_schema.md),
and its study write-ups live in docs/. This module only reads those files --
it imports no trader code, runs nothing, and writes nothing -- and hands them
on in three shapes:

  library()       every entry, its curves left out (the list, the scatter and
                  the filters need only text and metrics: ~150 KB, not 1.5 MB)
  entry(id)       one entry whole, curves included (a strategy page, compare)
  report(name)    one study doc's markdown, by name from the fixed listing
  asset(name, p)  a picture a listed doc embeds (png/jpeg/gif only)

Each read is cached on the file's (mtime, size), so a poll that finds nothing
changed costs one stat. A read that fails says why and carries the last good
catalog, so the page always has something to show beside the reason.

Stdlib only: the dashboard's interpreter is not trader's venv.
"""
from __future__ import annotations

import json
import re
import threading
from pathlib import Path

#: Where trader's catalog is, relative to its checkout.
CATALOG = "data/research/catalog.json"
#: The schema this page reads (catalog.json's schema_version).
SCHEMA = 1
#: The study docs the Reports list shows: every trader docs/*.md whose name
#: carries a YYYY-MM-DD date (each study and its pre-registration is written
#: that way), so a new study appears without a code change. Undated docs --
#: schemas, design notes, CLAUDE.md -- are not reports.
#: A study doc larger than this is refused rather than sent whole.
MAX_REPORT_BYTES = 2 * 1024 * 1024
MAX_CATALOG_BYTES = 64 * 1024 * 1024
MAX_ASSET_BYTES = 8 * 1024 * 1024
#: Pictures a report may embed, and what they are served as. No SVG: an SVG
#: is a document that can carry script, and the dashboard never serves one inline.
ASSET_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif"}
#: The arrays a curve carries; library() leaves them out.
CURVE_ARRAYS = ("dates", "growth", "drawdown", "rolling_sharpe_1y")

_DATE = re.compile(r"(\d{4}-\d{2}-\d{2})")
_REPORT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\d{4}-\d{2}-\d{2}[A-Za-z0-9_.-]*\.md")
_IMG = re.compile(r"!\[[^\]]*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")

_lock = threading.Lock()
_cache = {"key": None, "doc": None, "error": None, "good": None, "good_at": None,
          "good_key": None, "library": None}


def _stat_key(p: Path):
    st = p.stat()
    return (str(p), st.st_mtime_ns, st.st_size)


def _read_catalog(root: Path) -> tuple:
    """(document, "") or (None, why not), for <root>/data/research/catalog.json."""
    p = root / CATALOG
    try:
        if not p.is_file():
            return None, (f"{CATALOG} is not in {root} -- trader builds it with "
                          "scripts/research_catalog.py")
        if p.stat().st_size > MAX_CATALOG_BYTES:
            return None, f"{CATALOG} is larger than {MAX_CATALOG_BYTES >> 20} MB"
        raw = p.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        return None, f"could not read {CATALOG}: {e.strerror or e}"
    try:
        doc = json.loads(raw)
    except ValueError as e:
        return None, f"{CATALOG} is not valid JSON ({e.msg}, line {e.lineno})"
    if not isinstance(doc, dict):
        return None, f"{CATALOG} is not a JSON object"
    v = doc.get("schema_version")
    if v != SCHEMA:
        return None, f"{CATALOG} is schema_version {v!r}; this page reads {SCHEMA}"
    if not isinstance(doc.get("entries"), list):
        return None, f"{CATALOG} has no entries list"
    # Entries the page could not key on are left out, and counted.
    ok = [e for e in doc["entries"] if isinstance(e, dict) and isinstance(e.get("id"), str) and e["id"]]
    doc["unreadable_entries"] = len(doc["entries"]) - len(ok)
    doc["entries"] = ok
    return doc, ""


def _slim_curve(c):
    if not isinstance(c, dict):
        return None
    out = {k: v for k, v in c.items() if k not in CURVE_ARRAYS}
    dates = c.get("dates")
    out["points"] = len(dates) if isinstance(dates, list) else 0
    return out


def _slim(entry: dict) -> dict:
    """An entry without its curve arrays (what the list and scatter draw)."""
    e = dict(entry)
    s = entry.get("series")
    if isinstance(s, dict):
        t = {k: v for k, v in s.items() if k not in ("strategy", "comparator", "live")}
        t["strategy"] = _slim_curve(s.get("strategy"))
        t["comparator"] = _slim_curve(s.get("comparator"))
        live = s.get("live")
        if isinstance(live, dict):
            t["live"] = {"strategy": _slim_curve(live.get("strategy")),
                         "comparator": _slim_curve(live.get("comparator")),
                         "note": live.get("note"), "computed": live.get("computed")}
        e["series"] = t
    return e


def _load(root: Path, now: float) -> None:
    """Bring the cache up to the file on disk (one stat when nothing changed).
    Call with _lock held."""
    p = root / CATALOG
    try:
        key = _stat_key(p)
    except OSError:
        key = (str(p), None, None)
    if key == _cache["key"] and (_cache["doc"] is not None or _cache["error"]):
        return
    doc, why = _read_catalog(root)
    _cache["key"] = key
    if doc is not None:
        meta = {k: v for k, v in doc.items() if k != "entries"}
        lib = {**meta, "entries": [_slim(e) for e in doc["entries"]]}
        _cache.update(doc=doc, error=None, good=doc, good_at=now, good_key=key, library=lib)
    else:
        _cache.update(doc=None, error=why)


def reports(root: Path) -> list:
    """The study docs, newest first: [{name, title, date, kind, bytes}]."""
    d = root / "docs"
    out = []
    try:
        names = sorted(x.name for x in d.iterdir())
    except OSError:
        return []
    for n in names:
        if not _REPORT.fullmatch(n):
            continue
        p = d / n
        try:
            if not p.is_file() or p.is_symlink():
                continue
            size = p.stat().st_size
            with p.open(encoding="utf-8", errors="replace") as f:
                head = f.read(4096)
        except OSError:
            continue
        title = next((ln.lstrip("#").strip() for ln in head.splitlines() if ln.startswith("# ")), n[:-3])
        m = _DATE.search(n)
        kind = "pre-registration" if "prereg" in n else "study"
        out.append({"name": n, "title": title, "date": m.group(1) if m else None,
                    "kind": kind, "bytes": size})
    # Newest first; on one date the results before their pre-registration.
    out.sort(key=lambda r: (r["date"] or "", r["kind"] == "study", r["name"]), reverse=True)
    return out


def library(cwd: str, clock) -> dict:
    """/api/trader/research: the catalog without curves, and the reports list."""
    if not cwd:
        return {"ok": False, "error": "no 'trader' project with a folder in projects.json",
                "reports": [], "last_good": None, "last_good_at": None}
    root = Path(cwd)
    now = clock()
    with _lock:
        _load(root, now)
        rep = reports(root)
        if _cache["doc"] is not None:
            # No time of asking in it: an unchanged catalog is the same answer
            # (and the same ETag), so a re-read is a 304.
            return {"ok": True, "catalog": _cache["library"], "reports": rep}
        good = _cache["library"] if _cache["good"] is not None else None
        return {"ok": False, "error": _cache["error"], "reports": rep,
                "last_good": good, "last_good_at": _cache["good_at"] if good else None}


def entry(cwd: str, eid: str, clock) -> dict:
    """/api/trader/research?entry=<id>: one entry with its curves."""
    if not cwd:
        return {"ok": False, "error": "no 'trader' project with a folder in projects.json"}
    with _lock:
        _load(Path(cwd), clock())
        doc = _cache["doc"] if _cache["doc"] is not None else _cache["good"]
        if doc is None:
            return {"ok": False, "error": _cache["error"] or "no catalog"}
        e = next((x for x in doc["entries"] if x.get("id") == eid), None)
        if e is None:
            return {"ok": False, "error": f"no entry {eid!r} in {CATALOG}"}
        return {"ok": True, "entry": e, "stale": _cache["doc"] is None,
                "generated_at": doc.get("generated_at")}


def _listed(root: Path, name: str):
    """The path of a listed report, or None (names only ever come from the listing)."""
    if not isinstance(name, str) or "/" in name or "\\" in name or name.startswith("."):
        return None
    if not any(r["name"] == name for r in reports(root)):
        return None
    return root / "docs" / name


def report(cwd: str, name: str) -> dict:
    """/api/trader/report?name=<doc>: a listed study doc's markdown."""
    if not cwd:
        return {"ok": False, "error": "no 'trader' project with a folder in projects.json"}
    root = Path(cwd)
    p = _listed(root, name)
    if p is None:
        return {"ok": False, "error": f"{name!r} is not one of the study docs"}
    try:
        if p.stat().st_size > MAX_REPORT_BYTES:
            return {"ok": False, "error": f"{name} is larger than {MAX_REPORT_BYTES >> 20} MB"}
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        return {"ok": False, "error": f"could not read docs/{name}: {e.strerror or e}"}
    meta = next(r for r in reports(root) if r["name"] == name)
    return {"ok": True, **meta, "text": text, "images": sorted(set(_IMG.findall(text)))}


def asset(cwd: str, name: str, rel: str):
    """(bytes, content type) of a picture the listed report `name` embeds,
    or None. Only a path written in that report's own markdown, inside docs/,
    of a picture type -- never anything else in the checkout."""
    if not cwd or not isinstance(rel, str):
        return None
    root = Path(cwd)
    p = _listed(root, name)
    if p is None:
        return None
    try:
        if p.stat().st_size > MAX_REPORT_BYTES:
            return None
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if rel not in set(_IMG.findall(text)):
        return None
    ctype = ASSET_TYPES.get(Path(rel).suffix.lower())
    if not ctype or rel.startswith("/") or "\\" in rel:
        return None
    docs = (root / "docs").resolve()
    try:
        f = (root / "docs" / rel).resolve()
        f.relative_to(docs)
        if not f.is_file() or f.stat().st_size > MAX_ASSET_BYTES:
            return None
        return f.read_bytes(), ctype
    except (OSError, ValueError):
        return None


def reset() -> None:
    """Forget everything cached (tests)."""
    with _lock:
        _cache.update(key=None, doc=None, error=None, good=None, good_at=None,
                      good_key=None, library=None)
