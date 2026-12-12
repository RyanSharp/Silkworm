"""The Trader view's Companies tab: trader's company profiles, read-only.

Trader owns the facts, the dashboard owns the pixels. trader's
trader/companies/profile.py writes one profile per name to
data/companies/<TICKER>.json and a listing, data/companies/index.json
(schema: trader docs/companies_schema.md). This module only reads those files
-- it imports no trader code, runs nothing, and writes nothing -- and hands
them on in two shapes:

  index()            the listing: name, ticker, universe / watchlist,
                     summary and insider status, gaps
  company(ticker)    one profile, whole

A ticker is never made into a path as given: it must look like one
([A-Z.]{1,10}, with a letter) and be a company the index lists, and the file
read is the one the index's own ticker names, inside data/companies/.

Each read is cached on the file's (mtime, size), so a poll that finds nothing
changed costs one stat. A read that fails says why and carries the last good
document, so the page always has something to show beside the reason.

Stdlib only: the dashboard's interpreter is not trader's venv.
"""
from __future__ import annotations

import json
import re
import threading
from pathlib import Path

#: Where trader's profiles are, relative to its checkout.
DIR = "data/companies"
INDEX = DIR + "/index.json"
#: The schema this page reads (schema_version in the index and every profile).
SCHEMA = 1
#: A file larger than this is refused rather than read.
MAX_INDEX_BYTES = 4 * 1024 * 1024
MAX_COMPANY_BYTES = 4 * 1024 * 1024
#: Profiles kept in memory at once (the live universe is 50, plus a watchlist).
MAX_CACHED = 256

TICKER = re.compile(r"[A-Z.]{1,10}")
NO_TRADER = "no 'trader' project with a folder in projects.json"

_lock = threading.Lock()
# path -> {key, doc, error, good, good_at}
_cache: dict = {}


def valid_ticker(t) -> bool:
    """A ticker as trader writes them: capitals and dots (BRK.B), with a letter."""
    return isinstance(t, str) and TICKER.fullmatch(t) is not None and any(c.isalpha() for c in t)


def _stat_key(p: Path):
    st = p.stat()
    return (str(p), st.st_mtime_ns, st.st_size)


def _read(p: Path, rel: str, cap: int, check) -> tuple:
    """(document, "") or (None, why not). check(doc) returns why it is not
    readable, or ""."""
    try:
        if p.is_symlink() or not p.is_file():
            return None, f"{rel} is not there -- trader writes it with trader/companies/profile.py"
        if p.stat().st_size > cap:
            return None, f"{rel} is larger than {cap >> 20} MB"
        raw = p.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        return None, f"could not read {rel}: {e.strerror or e}"
    try:
        doc = json.loads(raw)
    except ValueError as e:
        return None, f"{rel} is not valid JSON ({e.msg}, line {e.lineno})"
    if not isinstance(doc, dict):
        return None, f"{rel} is not a JSON object"
    v = doc.get("schema_version")
    if v != SCHEMA:
        return None, f"{rel} is schema_version {v!r}; this page reads {SCHEMA}"
    why = check(doc)
    return (None, why) if why else (doc, "")


def _check_index(doc: dict) -> str:
    if not isinstance(doc.get("companies"), list):
        return f"{INDEX} has no companies list"
    # Entries the page could not key on are left out, and counted.
    ok = [c for c in doc["companies"] if isinstance(c, dict) and valid_ticker(c.get("ticker"))]
    doc["unreadable_companies"] = len(doc["companies"]) - len(ok)
    doc["companies"] = ok
    return ""


def _load(p: Path, rel: str, cap: int, check, now: float) -> dict:
    """The cache slot for p, brought up to the file on disk (one stat when
    nothing changed). Call with _lock held."""
    try:
        key = _stat_key(p)
    except OSError:
        key = (str(p), None, None)
    slot = _cache.get(str(p))
    if slot is not None and key == slot["key"] and (slot["doc"] is not None or slot["error"]):
        return slot
    if slot is None:
        if len(_cache) >= MAX_CACHED:
            # The oldest profile goes, never an index (its last good copy
            # is what every company page falls back on).
            old = next((k for k in _cache if not k.endswith("/index.json")), None)
            if old is not None:
                _cache.pop(old)
        slot = _cache[str(p)] = {"key": None, "doc": None, "error": None, "good": None, "good_at": None}
    doc, why = _read(p, rel, cap, check)
    slot["key"] = key
    if doc is not None:
        slot.update(doc=doc, error=None, good=doc, good_at=now)
    else:
        slot.update(doc=None, error=why)
    return slot


def _index_slot(root: Path, now: float) -> dict:
    return _load(root / INDEX, INDEX, MAX_INDEX_BYTES, _check_index, now)


def index(cwd: str, clock) -> dict:
    """/api/trader/companies: the listing."""
    if not cwd:
        return {"ok": False, "error": NO_TRADER, "last_good": None, "last_good_at": None}
    with _lock:
        s = _index_slot(Path(cwd), clock())
        if s["doc"] is not None:
            # No time of asking in it: an unchanged index is the same answer
            # (and the same ETag), so a re-read is a 304.
            return {"ok": True, "index": s["doc"]}
        return {"ok": False, "error": s["error"], "last_good": s["good"],
                "last_good_at": s["good_at"] if s["good"] is not None else None}


def company(cwd: str, ticker, clock) -> dict:
    """/api/trader/companies?ticker=<T>: one profile, whole."""
    if not cwd:
        return {"ok": False, "error": NO_TRADER}
    if not valid_ticker(ticker):
        return {"ok": False, "error": "not a ticker: capitals and dots only, at most 10"}
    root = Path(cwd)
    with _lock:
        now = clock()
        s = _index_slot(root, now)
        idx = s["doc"] if s["doc"] is not None else s["good"]
        if idx is None:
            return {"ok": False, "error": s["error"] or "no index"}
        listed = next((c for c in idx["companies"] if c.get("ticker") == ticker), None)
        if listed is None:
            return {"ok": False, "error": f"{ticker} is not in {INDEX}"}
        # The path comes from the index's own entry, never the raw input.
        name = listed["ticker"]
        rel = f"{DIR}/{name}.json"
        folder = (root / DIR).resolve()
        p = root / DIR / f"{name}.json"
        try:
            if p.resolve().parent != folder:
                return {"ok": False, "error": f"{rel} is not inside {DIR}"}
        except (OSError, RuntimeError):
            return {"ok": False, "error": f"could not resolve {rel}"}

        def check(doc):
            return "" if doc.get("ticker") == name else f"{rel} is the profile of {doc.get('ticker')!r}, not {name}"
        c = _load(p, rel, MAX_COMPANY_BYTES, check, now)
        if c["doc"] is not None:
            return {"ok": True, "company": c["doc"], "listed": listed}
        if c["good"] is not None:
            return {"ok": True, "company": c["good"], "listed": listed, "stale": True,
                    "error": c["error"], "last_good_at": c["good_at"]}
        # A build that failed with no good profile: the index says why.
        why = c["error"]
        if listed.get("error"):
            why = f"{why}; the index says: {listed['error']}"
        return {"ok": False, "error": why, "listed": listed}


def reset() -> None:
    """Forget everything cached (tests)."""
    with _lock:
        _cache.clear()
