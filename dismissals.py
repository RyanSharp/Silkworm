"""Alerts the owner put away with their ×, kept on the mini.

dismissed.json beside sessions.json: {alert id: {fp, at}}. Only the dashboard
writes it (as seen.json): the alert rows -- the code running behind main, a
stalled turn, a cost spike, Slack down -- are the page's own, drawn from what
/api/sessions returns, so the page is the one that knows what they are.

An alert stays away while it is the same alert: its id (what it is about --
"deploy", "stalled:<thread>") and its fingerprint (which occurrence: the
main commit it is behind, the turn that stalled, the turn that cost too much)
both match what was dismissed. A new occurrence has a new fingerprint and
shows again; one that cleared is simply not drawn, and its record is dropped
once it is a month old. Kept here rather than in the page's storage so the
phone and the laptop agree.

Stdlib plus jsonstore; the visualizer imports it.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path

import jsonstore

NAME = "dismissed.json"
#: A dismissal is forgotten this long after it was made: by then the alert it
#: put away has long had a new fingerprint, or gone.
MAX_AGE_S = 30 * 86400
#: Bounds on what the page may send: no id or fingerprint is longer, and the
#: file never holds more than this many (the oldest go first).
ID_MAX = 200
MAX_ENTRIES = 500


class Dismissals:
    def __init__(self, path: Path, clock=time.time):
        self._path = Path(path)
        self._clock = clock
        self._lock = threading.Lock()
        self._data: dict | None = None
        self.error = ""

    def _loaded(self) -> dict:
        if self._data is None:
            try:
                raw = jsonstore.load(self._path, default={})
            except Exception as e:
                # Unreadable: nothing is put away (every alert shows), and
                # nothing is written over the evidence.
                self.error = f"{self._path.name} is unreadable: {e}"
                return {}
            self._data = {k: v for k, v in (raw if isinstance(raw, dict) else {}).items()
                          if isinstance(v, dict)}
            self.error = ""
        return self._data

    def active(self) -> dict:
        """{id: fp} for every dismissal still in force."""
        now = self._clock()
        with self._lock:
            return {k: str(v.get("fp") or "") for k, v in self._loaded().items()
                    if now - float(v.get("at") or 0) <= MAX_AGE_S}

    def dismiss(self, alert_id: str, fp: str) -> bool:
        alert_id, fp = str(alert_id or ""), str(fp or "")
        if not alert_id or len(alert_id) > ID_MAX or len(fp) > ID_MAX:
            return False
        now = self._clock()
        with self._lock:
            data = self._loaded()
            if self.error:
                return False
            data[alert_id] = {"fp": fp, "at": now}
            for k in [k for k, v in data.items() if now - float(v.get("at") or 0) > MAX_AGE_S]:
                del data[k]
            if len(data) > MAX_ENTRIES:
                for k in sorted(data, key=lambda k: float(data[k].get("at") or 0))[:len(data) - MAX_ENTRIES]:
                    del data[k]
            jsonstore.save(self._path, data)
            return True

    def undo(self, alert_id: str) -> bool:
        with self._lock:
            data = self._loaded()
            if self.error or alert_id not in data:
                return False
            del data[alert_id]
            jsonstore.save(self._path, data)
            return True
