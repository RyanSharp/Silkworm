"""A .scad or .stl clicked in the dashboard, opened in the Playground's viewer.

The dashboard's file chips (a chat attachment, an artifact a turn sent, the
task page's models) used to download a .scad or .stl. Now the click asks the
bot -- an authenticated POST, /api/models, behind the dashboard's token,
cross-site and owner checks -- to open it as a model:

  * if this file (its path, and the sha256 of its bytes now) was already
    published, that model and version (mocks.find_source): a repeat click
    renders nothing;
  * else it is rendered and published as `silkworm model publish` would --
    models.build, then MockStore.publish kind "model" -- titled with the name
    it was sent with, in its thread's (or the named task's) project, with its
    include/use files found beside it as they were sent (models.stage);
  * and if OpenSCAD fails, its own words go back for the viewer to show.

Only a file a thread's record names is ever opened (the caller looks it up),
so a click can render nothing the dashboard would not let you download.
One click at a time per file: a second waits, then finds the first's model.
"""

import shutil
import threading
from pathlib import Path

import mocks
import models

#: What a click opens in the viewer instead of downloading.
SUFFIXES = (".scad", ".stl")

#: Seconds after the clicked file a helper may have been stored and still be
#: its own: one turn's outbox is archived a file at a time, in name order.
SAME_BATCH_S = 120

#: One per file ever clicked (a few hundred bytes each); never pruned, as a
#: pruned lock another click had just fetched would let two renders race.
_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock_for(path: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(path, threading.Lock())


def owner_of(sessions: dict, path: str) -> tuple[str, dict] | tuple[None, None]:
    """(thread key, file record) of the thread whose record names `path`."""
    for key, entry in (sessions or {}).items():
        for rec in (entry or {}).get("files") or []:
            if isinstance(rec, dict) and rec.get("path") == path:
                return key, rec
    return None, None


def companions(entry: dict, path: str, at: float | None = None) -> list[tuple[Path, str]]:
    """The thread's other files OpenSCAD might read, as (path, sent name),
    oldest first (models.stage lets the newest of a name win) -- only those
    stored by the time the clicked file was (`at`, with SAME_BATCH_S for its
    own batch): an older file renders with the helpers it was sent beside,
    not ones sent days later."""
    recs = [r for r in (entry or {}).get("files") or []
            if isinstance(r, dict) and r.get("path") and r.get("path") != path
            and not r.get("pruned") and Path(str(r.get("name") or "")).suffix.lower() in models.COMPANIONS
            and (at is None or (r.get("ts") or 0) <= at + SAME_BATCH_S)]
    recs.sort(key=lambda r: r.get("ts") or 0)
    return [(Path(r["path"]), str(r.get("name") or Path(r["path"]).name)) for r in recs]


def open_file(path: str, sessions: dict, store: "mocks.MockStore", *, project: str = "",
              thread: str = "", task: str = "", openscad: str | None = None,
              fn: int = models.DETAIL_FN) -> dict:
    """Open the thread file at `path` as a model: the published one if these
    bytes were, else rendered and published now. Returns {ok, id, version,
    reused, title, project, link} or {ok: False, error, output?, part?}.
    `sessions` is the bot's thread records (whose `files` say what may be
    opened); `thread` is where the model's comments go ("" for none)."""
    path = str(path or "")
    key, rec = owner_of(sessions, path)
    if rec is None:
        return {"ok": False, "error": "not a file of any thread"}
    p = Path(path)
    sent = Path(str(rec.get("name") or p.name)).name
    if p.suffix.lower() not in SUFFIXES and Path(sent).suffix.lower() not in SUFFIXES:
        return {"ok": False, "error": f"{sent} is not a .scad or .stl file"}
    if rec.get("pruned") or p.is_symlink() or not p.is_file():
        return {"ok": False, "error": f"{sent} is no longer on disk"}
    with _lock_for(path):
        try:
            sha = models.sha256_file(p)
        except OSError as e:
            return {"ok": False, "error": f"could not read {sent} ({e.strerror or e})"}
        found = mocks.find_source(store.load(), path, sha)
        if found:
            mid, v = found
            title = (store.get(mid) or {}).get("title") or ""
            return {"ok": True, "id": mid, "version": v, "reused": True, "title": title,
                    "project": (store.get(mid) or {}).get("project") or "",
                    "link": f"/?view=playground&mock={mid}&v={v}"}
        work = models.tempdir()
        try:
            src = models.stage(p, sent, companions((sessions or {}).get(key) or {}, path, rec.get("ts")), work / "src")
            out = work / "out"
            out.mkdir()
            try:
                parts = models.build([src], out, openscad, fn=fn)
            except models.RenderFailed as e:
                said = e.output or ""
                # Its scratch folder is not where you know the file from.
                # Longest first: /private/var/... holds /var/... inside it.
                for d in sorted({str(src.parent), str(src.parent.resolve())}, key=len, reverse=True):
                    said = said.replace(d + "/", "")
                return {"ok": False, "error": f"OpenSCAD could not render {sent} ({e.why})",
                        "output": said.strip()[-20000:], "part": e.part}
            except models.Refused as e:
                return {"ok": False, "error": f"{sent}: {e}"}
            title = Path(sent).stem or src.stem
            got = store.publish(out, title, project=project, task=task, thread=thread,
                                by="dashboard", kind="model", order=[x["name"] for x in parts],
                                source={"path": path, "sha256": sha})
        except mocks.Refused as e:
            return {"ok": False, "error": f"not published: {e}"}
        except OSError as e:
            return {"ok": False, "error": f"could not render {sent} ({e.strerror or e})"}
        finally:
            shutil.rmtree(work, ignore_errors=True)
        r = got["mock"]
        return {"ok": True, "id": r["id"], "version": got["version"], "reused": False,
                "new": got["new"], "title": r["title"], "project": r.get("project") or "",
                "link": f"/?view=playground&mock={r['id']}&v={got['version']}"}
