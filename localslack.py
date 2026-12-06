"""The bot's Slack client, with Slack optional.

bot.py talks to Slack through one object, `app.client`, in fifty-odd places:
threads are started with chat.postMessage, a turn's progress is a message it
edits, a digest is a top-level post. This class is that object, and it does
two things the plain slack_sdk WebClient does not:

  * Every post, edit and removal is also written to the thread's notes
    (threadnotes.py), which the dashboard draws -- so what the bot says
    outside a turn reads in the dashboard whether or not Slack is on. Posts
    the dashboard already shows from elsewhere (a turn's progress and its
    reply, which are in the transcript) are made under `quiet()` and kept out.

  * With Slack off (SLACK_ENABLED=0, `live=False`) nothing leaves the machine.
    Every method answers locally, shaped as Slack would: a post gets a fresh,
    increasing ts, so a new "thread" is still `channel:ts` and every existing
    key, record and route keeps working unchanged; a history read is empty,
    which is what turns Slack-history recovery off. Tokens and data stay
    where they are: switching Slack back on is the switch and a restart.

The switch itself (`enabled`) is read once, at startup, from the environment.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from collections import OrderedDict

from slack_sdk import WebClient
from slack_sdk.web import SlackResponse

import threadnotes

log = logging.getLogger("silkworm.localslack")

#: Values of SLACK_ENABLED that switch Slack off. Anything else (or unset) is on.
OFF_VALUES = ("0", "false", "no", "off")
#: Who the bot is when Slack is off: what auth.test answers.
LOCAL_USER = "U0LOCAL"
#: How many post ts -> thread mappings are remembered for edits and removals.
MAX_REMEMBERED = 2000

_quiet = threading.local()


def enabled(raw) -> bool:
    """SLACK_ENABLED's value read as the switch: on unless it says off."""
    return str(raw if raw is not None else "").strip().lower() not in OFF_VALUES


@contextlib.contextmanager
def quiet():
    """Posts made inside this (on this thread) are not written to the notes:
    for what the dashboard already shows from the transcript."""
    depth = getattr(_quiet, "depth", 0)
    _quiet.depth = depth + 1
    try:
        yield
    finally:
        _quiet.depth = depth


def is_quiet() -> bool:
    return getattr(_quiet, "depth", 0) > 0


def _args(kw: dict) -> dict:
    out = {}
    for part in ("params", "data", "json"):
        if isinstance(kw.get(part), dict):
            out.update(kw[part])
    return out


class Client(WebClient):
    """A WebClient that notes what it posts, and answers locally when not `live`.

    `notes_root` is where threadnotes writes (the install's home). A thread
    a top-level post starts is the caller's to put on record (bot.post_home).
    """

    def __init__(self, *, notes_root, live: bool = True,
                 token: str | None = None, base_url: str | None = None, **kw):
        self.live = bool(live)
        self.notes_root = notes_root
        # What was asked of the local stand-in, newest last: a test reads it
        # to see that the bot really went through here and never to Slack.
        self.local_calls: list[str] = []
        self._threads: OrderedDict = OrderedDict()
        self._noted: OrderedDict = OrderedDict()      # ts written as notes
        self._ts_lock = threading.Lock()
        self._last_ts = 0.0
        if self.live:
            super().__init__(token=token, **({"base_url": base_url} if base_url else {}), **kw)
        else:
            # Never used for a request: every call is answered in _local.
            super().__init__(token=token or "xoxb-local-not-a-token",
                             base_url="http://127.0.0.1:9/api/", **kw)

    # --- every Web API method comes through here ---

    def api_call(self, api_method: str, **kw) -> SlackResponse:
        args = _args(kw)
        if self.live:
            resp = super().api_call(api_method, **kw)
        else:
            resp = self._respond(api_method, self._local(api_method, args))
        try:
            self._note(api_method, args, resp)
        except Exception:                       # noqa: BLE001 - never costs the post
            log.exception("could not note %s", api_method)
        return resp

    def files_upload_v2(self, **kw):
        """Uploads go to Slack only when it is on; the file itself is already
        the thread's (bot.upload_outbox archives and records it)."""
        if self.live:
            return super().files_upload_v2(**kw)
        self.local_calls.append("files.upload")
        return self._respond("files.completeUploadExternal",
                             {"ok": True, "files": [{"id": "F0LOCAL", "title": kw.get("title", "")}]})

    # --- Slack off: answered here, shaped as Slack would ---

    def next_ts(self) -> str:
        with self._ts_lock:
            now = max(time.time(), self._last_ts + 0.000001)
            self._last_ts = now
            return f"{now:.6f}"

    def _respond(self, method: str, data: dict) -> SlackResponse:
        return SlackResponse(client=self, http_verb="POST", api_url=f"local://{method}",
                             req_args={}, data=data, headers={}, status_code=200)

    def _local(self, method: str, args: dict) -> dict:
        self.local_calls.append(method)
        del self.local_calls[:-500]
        channel = str(args.get("channel") or "")
        if method == "auth.test":
            return {"ok": True, "user_id": LOCAL_USER, "user": "silkworm", "bot_id": "B0LOCAL",
                    "team_id": "T0LOCAL", "team": "local", "url": ""}
        if method == "chat.postMessage":
            ts = self.next_ts()
            return {"ok": True, "channel": channel, "ts": ts,
                    "message": {"text": args.get("text") or "", "ts": ts}}
        if method in ("chat.update", "chat.delete"):
            return {"ok": True, "channel": channel, "ts": str(args.get("ts") or "")}
        if method in ("conversations.replies", "conversations.history"):
            return {"ok": True, "messages": [], "has_more": False,
                    "response_metadata": {"next_cursor": ""}}
        if method == "conversations.info":
            return {"ok": True, "channel": {"id": channel, "name": "", "is_private": True}}
        if method == "conversations.list":
            return {"ok": True, "channels": [], "response_metadata": {"next_cursor": ""}}
        if method == "conversations.members":
            return {"ok": True, "members": [], "response_metadata": {"next_cursor": ""}}
        if method == "users.info":
            user = str(args.get("user") or "")
            return {"ok": True, "user": {"id": user, "name": user, "real_name": ""}}
        return {"ok": True}

    # --- the dashboard's copy ---

    def _remember(self, ts: str, key: str) -> None:
        self._threads[ts] = key
        while len(self._threads) > MAX_REMEMBERED:
            self._threads.popitem(last=False)

    def _mark(self, ts: str) -> None:
        self._noted[ts] = True
        while len(self._noted) > MAX_REMEMBERED:
            self._noted.popitem(last=False)

    def _note(self, method: str, args: dict, resp) -> None:
        if method not in ("chat.postMessage", "chat.update", "chat.delete"):
            return
        ok = resp.get("ok") if hasattr(resp, "get") else False
        if not ok:
            return
        channel = str(resp.get("channel") or args.get("channel") or "")
        if method == "chat.postMessage":
            ts = str(resp.get("ts") or "")
            thread_ts = str(args.get("thread_ts") or "")
            key = f"{channel}:{thread_ts or ts}"
            if not ts or not threadnotes.KEY_RE.fullmatch(key):
                return
            self._remember(ts, key)
            if is_quiet():
                return
            if threadnotes.add(self.notes_root, key, str(args.get("text") or ""), note_id=ts):
                self._mark(ts)
            return
        ts = str(args.get("ts") or "")
        key = self._threads.get(ts)
        if not key or is_quiet():
            return
        if method == "chat.update":
            if ts in self._noted:
                threadnotes.edit(self.notes_root, key, ts, str(args.get("text") or ""))
            elif threadnotes.add(self.notes_root, key, str(args.get("text") or ""), note_id=ts):
                # A quiet post (a placeholder) now saying something of its own.
                self._mark(ts)
        else:
            threadnotes.remove(self.notes_root, key, ts)
