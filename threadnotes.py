"""What the bot said in a thread outside a turn, kept where the dashboard reads it.

A turn's reply is in its transcript, which the dashboard already draws. The
rest of what the bot posts -- a !command's answer, the daily digest, a health
or base-red announcement, a task's landing note, a deploy's report, a release's
progress -- used to exist only as a Slack message. Every one of them goes
through the bot's Slack client (localslack.Client), which writes it here as
well, so the thread reads whole in the dashboard whether Slack is on or off.

One append-only JSON-lines file per thread, under <home>/notes/. Append-only
because more than one process writes it -- the bot, and `silkworm deploy` or
the watchdog (alerts.owner) when the bot cannot take a message -- and a line
appended with O_APPEND is never torn by another writer the way a rewritten
JSON file can be. An edit (chat.update) and a removal (chat.delete) are
lines of their own, folded when read.

Stdlib only: alerts.py and the visualizer import it.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from pathlib import Path

#: The directory under the install's home the notes live in (gitignored:
#: the owner's state, like sessions.json).
DIR = "notes"
#: How many notes a read returns, the newest; and the most text one keeps.
READ_LIMIT = 200
TEXT_MAX = 8000
#: A thread key: a Slack channel id and a message ts.
KEY_RE = re.compile(r"[A-Z0-9]+:[0-9.]+")


def path_for(root, key: str) -> Path | None:
    """The thread's notes file, or None for anything that is not a key (so no
    caller can name a file outside the directory)."""
    if not KEY_RE.fullmatch(str(key or "")):
        return None
    return Path(root) / DIR / (key.replace(":", "__") + ".jsonl")


def _append(root, key: str, rec: dict) -> bool:
    p = path_for(root, key)
    if p is None:
        return False
    p.parent.mkdir(parents=True, exist_ok=True)
    line = (json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
    fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)
    return True


def add(root, key: str, text: str, *, note_id: str = "", at: float | None = None,
        by: str = "silkworm") -> str:
    """Record a post in `key`. Its id (the Slack ts when there is one), or ""
    when nothing was written (no text, not a key)."""
    text = str(text or "").strip()
    if not text:
        return ""
    note_id = str(note_id or f"n{uuid.uuid4().hex[:12]}")
    ok = _append(root, key, {"op": "add", "id": note_id, "text": text[:TEXT_MAX],
                             "at": float(at if at is not None else time.time()), "by": by})
    return note_id if ok else ""


def edit(root, key: str, note_id: str, text: str, at: float | None = None) -> bool:
    if not note_id:
        return False
    return _append(root, key, {"op": "edit", "id": str(note_id), "text": str(text or "")[:TEXT_MAX],
                               "at": float(at if at is not None else time.time())})


def remove(root, key: str, note_id: str) -> bool:
    if not note_id:
        return False
    return _append(root, key, {"op": "remove", "id": str(note_id), "at": time.time()})


def read(root, key: str, limit: int = READ_LIMIT) -> list[dict]:
    """The thread's notes, oldest first: [{id, text, at, by, edited?}]. An
    unreadable line is skipped, never the whole thread; a missing file is []."""
    p = path_for(root, key)
    if p is None:
        return []
    try:
        raw = p.read_text(errors="replace")
    except OSError:
        return []
    notes: dict = {}
    for line in raw.splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict) or not rec.get("id"):
            continue
        op, nid = rec.get("op"), str(rec["id"])
        if op == "add":
            notes[nid] = {"id": nid, "text": str(rec.get("text") or ""),
                          "at": rec.get("at") or 0, "by": rec.get("by") or "silkworm"}
        elif op == "edit" and nid in notes:
            notes[nid]["text"] = str(rec.get("text") or "")
            notes[nid]["edited"] = rec.get("at") or 0
        elif op == "remove":
            notes.pop(nid, None)
    out = [n for n in notes.values() if n["text"].strip()]
    out.sort(key=lambda n: n["at"] if isinstance(n["at"], (int, float)) else 0)
    return out[-limit:] if limit else out


def last_at(root, key: str) -> float:
    """When the thread's newest note was written; 0 when it has none."""
    got = read(root, key, limit=1)
    return float(got[-1]["at"]) if got else 0.0


# --- how a note reads in the dashboard ------------------------------------------
# What the bot posts is written for Slack (mrkdwn): *bold*, <url|label> links,
# :emoji: names. The dashboard renders Markdown, so a note is turned into that
# when it is read for the page; the file keeps what was posted.

EMOJI = {
    "hourglass_flowing_sand": "⏳", "hourglass": "⌛", "warning": "⚠️", "rocket": "🚀",
    "red_circle": "🔴", "large_green_circle": "🟢", "white_check_mark": "✅",
    "no_entry": "⛔", "no_entry_sign": "🚫", "octagonal_sign": "🛑", "pause_button": "⏸️",
    "leftwards_arrow_with_hook": "↩️", "deciduous_tree": "🌳", "test_tube": "🧪",
    "card_index_dividers": "🗂️", "crescent_moon": "🌙", "clipboard": "📋", "thread": "🧵",
    "globe_with_meridians": "🌐", "paperclip": "📎", "stopwatch": "⏱️", "brain": "🧠",
    "wastebasket": "🗑️", "outbox_tray": "📤", "inbox_tray": "📥", "herb": "🌿",
    "gear": "⚙️", "grey_question": "❔", "vertical_traffic_light": "🚦",
    "desktop_computer": "🖥️", "x": "❌", "bangbang": "‼️", "information_source": "ℹ️",
    "tada": "🎉", "construction": "🚧", "mag": "🔍", "bell": "🔔", "memo": "📝",
    "calendar": "📆", "sunrise": "🌅", "package": "📦", "lock": "🔒", "key": "🔑",
}
_LINK = re.compile(r"<(https?://[^|>\s]+)\|([^>]+)>")
_BARE = re.compile(r"<(https?://[^>\s]+)>")
_BOLD = re.compile(r"(?<![*\w])\*([^*\n]+?)\*(?![*\w])")
_EMOJI = re.compile(r":([a-z0-9_+-]+):")


def as_markdown(text: str) -> str:
    """A Slack-formatted note as the dashboard's Markdown."""
    s = _LINK.sub(lambda m: f"[{m.group(2)}]({m.group(1)})", str(text or ""))
    s = _BARE.sub(lambda m: m.group(1), s)
    s = _BOLD.sub(lambda m: f"**{m.group(1)}**", s)
    return _EMOJI.sub(lambda m: EMOJI.get(m.group(1), m.group(0)), s)


def for_page(root, key: str, limit: int = READ_LIMIT) -> list[dict]:
    """read(), each note's text as Markdown: what the dashboard is sent."""
    return [dict(n, text=as_markdown(n["text"])) for n in read(root, key, limit)]
