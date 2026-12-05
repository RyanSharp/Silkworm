"""Later: the Needs-you cards the owner put away, kept on the mini.

snooze.json beside tasks.json: {item id: {for, until, fp, at}} (inbox.make_snooze).
Kept by the bot, which builds Needs you, so a card put away on the phone is
away on the laptop too, and the badge -- built from the same list -- agrees.

A snooze for a day or a week ends at `until`; one until something changes
ends when the item's fingerprint moves off `fp` (inbox.snoozed). Either kind
is dropped from the file once its card is back (`prune`), or a month after
its item was first seen gone from Needs you altogether.
"""

import threading
import time
from pathlib import Path

import jsonstore


class Snoozes:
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
                # Unreadable: nothing is put away (every card shows), and
                # nothing is written over the evidence.
                self.error = f"{self._path.name} is unreadable: {e}"
                return {}
            self._data = raw if isinstance(raw, dict) else {}
            self.error = ""
        return self._data

    def all(self) -> dict:
        with self._lock:
            return {k: dict(v) for k, v in self._loaded().items() if isinstance(v, dict)}

    def put(self, item_id: str, record: dict) -> None:
        with self._lock:
            data = self._loaded()
            if self.error:
                raise OSError(self.error)
            data[item_id] = dict(record)
            jsonstore.save(self._path, data)

    def drop(self, item_id: str) -> bool:
        with self._lock:
            data = self._loaded()
            if item_id not in data or self.error:
                return False
            del data[item_id]
            jsonstore.save(self._path, data)
            return True

    def prune(self, awake: set, away: set, built_at: float, max_age_s: float = 30 * 86400) -> int:
        """Forget snoozes that ended: their item is back on Needs you
        (`awake`, in a list built at `built_at`), or it has been missing from
        Needs you altogether for longer than `max_age_s` -- counted from when
        it was first seen missing (`missing_at`), not from the snooze, and not
        at once, since an item can drop out of one build (a branch survey that
        failed) and come back in the next. A snooze written after the list
        was built is never taken for an ended one: that list predates it.
        Returns how many went."""
        now = self._clock()
        with self._lock:
            data = self._loaded()
            if self.error:
                return 0
            gone, changed = [], False
            for k, v in data.items():
                v = v if isinstance(v, dict) else {}
                if k in awake and float(v.get("at") or 0) < built_at:
                    gone.append(k)
                elif k not in awake and k not in away:
                    if not v.get("missing_at"):
                        v["missing_at"], changed = now, True
                    elif now - float(v["missing_at"]) > max_age_s:
                        gone.append(k)
                elif v.get("missing_at"):
                    v.pop("missing_at", None)
                    changed = True
            for k in gone:
                del data[k]
            if gone or changed:
                jsonstore.save(self._path, data)
            return len(gone)
