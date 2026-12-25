#!/usr/bin/env python3
"""Silkworm session visualizer — local web dashboard for thread sessions.

    python3 visualizer.py            # http://127.0.0.1:8790
    SILKWORM_VIZ_PORT=9000 python3 visualizer.py

Reads sessions.json and the Claude Code transcripts in ~/.claude/projects/.
Talks to the running bot (localhost) for live thread status and to relay
messages/commands into threads. Stdlib only; binds 127.0.0.1 only.
"""

import bisect
import gzip
import http.client
import hashlib
import json
import os
import stat
import re
import socket
import socketserver
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs, unquote

import email.header
import hmac
import secrets
import shutil

import dashowner
import delivery
import envfile
import feedback
import jsonstore
import mocks
import models
import operator_role
import procs
import redaction
import revision
import slacklinks
import threadnotes
import dismissals
import threemf
import trader_companies
import trader_research
import trader_settings
import unread

#: Where this code is (assets), and where the install is (state, .env). The
#: same place unless launchd runs this from the pinned release checkout and
#: passes SILKWORM_HOME -- see live.py.
CODE_DIR = Path(__file__).resolve().parent
BASE_DIR = Path(os.environ.get("SILKWORM_HOME") or CODE_DIR).expanduser().resolve()
#: The commit this process booted from, for `silkworm deploy`: a deploy that
#: restarts only the dashboard confirms it by this (/api/build), as it
#: confirms the bot by its /status.
VIZ_REVISION = revision.of(CODE_DIR)


#: Read once: it is a kilobyte and never changes while the server runs.
try:
    FAVICON = (CODE_DIR / "assets" / "favicon.svg").read_bytes()
except OSError:
    FAVICON = b""

# --- installable web app ---------------------------------------------------
# The dashboard as a home-screen app: a manifest, its icons, and a service
# worker. All of it is served through do_GET like every other route, so the
# tailnet identity gate and the token apply to it too.

#: The page's background, used as the app's theme and splash colour.
THEME = "#2C0E2E"
#: Served path -> (file in assets/icons, size). Drawn from logo.svg by
#: assets/make_icons.py; 180 is the flattened apple-touch-icon. iOS asks for
#: /apple-touch-icon*.png at the root on its own, so those answer too.
ICONS = {
    "/icons/icon-180.png": ("icon-180.png", 180),
    "/icons/icon-192.png": ("icon-192.png", 192),
    "/icons/icon-512.png": ("icon-512.png", 512),
    "/apple-touch-icon.png": ("icon-180.png", 180),
    "/apple-touch-icon-precomposed.png": ("icon-180.png", 180),
}
ICON_BYTES = {}
for _path, (_name, _size) in ICONS.items():
    try:
        ICON_BYTES[_path] = (CODE_DIR / "assets" / "icons" / _name).read_bytes()
    except OSError:
        pass

MANIFEST = json.dumps({
    "name": "Silkworm",
    "short_name": "Silkworm",
    "id": "/",
    "start_url": "/",
    "scope": "/",
    "display": "standalone",
    "background_color": THEME,
    "theme_color": THEME,
    "icons": [{"src": p, "sizes": f"{s}x{s}", "type": "image/png", "purpose": "any"}
              for p, (_, s) in ICONS.items() if p.startswith("/icons/")],
}, indent=1).encode()

#: The service worker, at /sw.js so its scope is the whole dashboard. Pages are
#: network-first, always: task state a minute stale is worse than an honest
#: error, so the dashboard itself is never kept. Its one cache holds the
#: offline page -- what a page load gets when the dashboard cannot be reached
#: at all, usually Tailscale being off -- and is named for the build (BUILD,
#: below the page), so a deploy changes this file's bytes, the phone installs
#: the new worker on its next look, and activating it deletes every other
#: cache. It only answers navigations; every other request (/api/*, actions,
#: icons) goes straight to the network as if there were no worker. Below the
#: fetch handler: web push (push.py) -- show the notification, and a tap opens
#: or focuses the app on its thread or task.
SERVICE_WORKER_SRC = r"""// Silkworm dashboard service worker. Served by visualizer.py.
const VERSION = "__BUILD__";
const CACHE = "silkworm-" + VERSION;
// Not a real route: the key the offline page is kept under.
const OFFLINE_KEY = "/__silkworm_offline__";

const OFFLINE = `<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="__THEME__"><title>Silkworm — offline</title>
<style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
background:__THEME__;color:#F2E8F1;font:16px/1.5 -apple-system,"Segoe UI",sans-serif;
padding:max(24px,env(safe-area-inset-top)) max(24px,env(safe-area-inset-right))
max(24px,env(safe-area-inset-bottom)) max(24px,env(safe-area-inset-left));box-sizing:border-box}
main{max-width:420px;text-align:center}h1{font-size:20px;margin:0 0 8px}
p{color:#B49BB6;margin:0 0 18px}button{background:#ECB22E;color:#3D1140;border:0;
border-radius:10px;padding:12px 22px;font:inherit;font-weight:600}</style></head>
<body><main><h1>Can't reach Silkworm — is Tailscale connected?</h1>
<p>The dashboard runs on your Mac and is only reachable over your tailnet.
Turn Tailscale on, then try again.</p>
<button onclick="location.reload()">Try again</button></main></body></html>`;

function offlinePage() {
  return new Response(OFFLINE, {status: 503, headers: {
    "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store"}});
}

self.addEventListener("install", event => {
  // A new build's worker takes over at once: there is no old page to keep
  // serving, the page reloads onto the new code itself.
  event.waitUntil((async () => {
    try { await (await caches.open(CACHE)).put(OFFLINE_KEY, offlinePage()); }
    catch (e) { /* no cache: offline falls back to the page built below */ }
    await self.skipWaiting();
  })());
});

self.addEventListener("activate", event => {
  // Every cache but this build's is an older worker's: gone.
  event.waitUntil((async () => {
    for (const key of await caches.keys()) if (key !== CACHE) await caches.delete(key);
    await self.clients.claim();
  })());
});

self.addEventListener("fetch", event => {
  const req = event.request;
  // Only page loads. /api/* and every action go to the network untouched,
  // and fail the way they would without a worker.
  if (req.mode !== "navigate") return;
  // A mock's frame (/mocks/raw/): the browser's, untouched -- its headers are
  // what sandbox it, and nothing of it is ever this worker's to answer.
  if (String(req.url || "").replace(/^[a-z]+:\/\/[^/]+/i, "").startsWith("/mocks/raw/")) return;
  // Network first; the cache is only ever the offline page.
  event.respondWith(fetch(req).catch(async () => {
    try {
      const kept = await caches.match(OFFLINE_KEY, {cacheName: CACHE});
      if (kept) return kept;
    } catch (e) { /* below */ }
    return offlinePage();
  }));
});

// --- push ---
// A notification from the bot (push.py): {title, body, url, tag}, where url
// is a path on this dashboard -- "/?thread=<key>" or "/?task=<id>".
function safeUrl(u) {
  // A path on this dashboard and nothing else: no other origin, no scheme.
  return typeof u === "string" && u.startsWith("/") && !u.startsWith("//")
    && !u.startsWith("/\\") ? u : "/";
}

self.addEventListener("push", event => {
  let d = {};
  try { d = event.data ? event.data.json() : {}; }
  catch (e) { d = {body: event.data ? event.data.text() : ""}; }
  // iOS ends a subscription that receives a push and shows nothing, so
  // every push shows something.
  event.waitUntil(self.registration.showNotification(d.title || "Silkworm", {
    body: d.body || "", tag: d.tag || undefined, icon: "/icons/icon-192.png",
    data: {url: safeUrl(d.url)}}));
});

self.addEventListener("notificationclick", event => {
  event.notification.close();
  const url = safeUrl(event.notification.data && event.notification.data.url);
  event.waitUntil((async () => {
    // The app already open: bring it forward and have the page open the
    // thread or task itself (it keeps its state; a reload would not).
    const wins = await self.clients.matchAll({type: "window", includeUncontrolled: true});
    for (const c of wins) {
      if (typeof c.focus !== "function") continue;
      c.postMessage({type: "open", url});
      try { await c.focus(); } catch (e) { /* focused or not, it was told */ }
      return;
    }
    await self.clients.openWindow(url);
  })());
});
""".replace("__THEME__", THEME)

SESSIONS_FILE = BASE_DIR / "sessions.json"
PROJECTS_DIR = Path.home() / ".claude" / "projects"
PORT = int(os.environ.get("SILKWORM_VIZ_PORT", "8790"))
# Loopback by default. The dashboard is not read-only -- it relays prompts into
# threads, and the bot trusts any localhost caller as the machine owner -- so
# binding it anywhere else requires a token (enforced at startup, below).
BIND = os.environ.get("VIZ_BIND", "127.0.0.1").strip()
TOKEN = os.environ.get("VIZ_TOKEN", "").strip()
LOOPBACK = BIND in ("127.0.0.1", "::1", "localhost")
#: Where VIZ_TAILSCALE_LOGIN is read from when the environment lacks it: the
#: launchd plist passes only PATH, so the installed service sees .env or
#: nothing. Read per request, so setting it needs no restart.
ENV_FILE = BASE_DIR / ".env"

#: What `tailscale serve` puts on every request it proxies (ipn/ipnlocal/
#: serve.go: addProxyForwardedHeaders always sets X-Forwarded-Host;
#: addTailscaleIdentityHeaders deletes then sets the Tailscale-* ones). A
#: direct loopback caller -- the CLI, an SSH tunnel -- sends none of them.
PROXY_HEADERS = ("X-Forwarded-For", "X-Forwarded-Host", "X-Forwarded-Proto",
                 "Forwarded", "Tailscale-User-Login", "Tailscale-User-Name",
                 "Tailscale-Funnel-Request", "Tailscale-Headers-Info")


def tailscale_login() -> str:
    """The one Tailscale login allowed through `tailscale serve`, or ""."""
    return (os.environ.get("VIZ_TAILSCALE_LOGIN", "").strip()
            or (envfile.value(ENV_FILE, "VIZ_TAILSCALE_LOGIN") or "").strip())


def proxied(headers) -> bool:
    """The request came through a proxy (tailscale serve), not straight from
    a loopback client. A Host on a tailnet name counts too, in case a serve
    version ever stops forwarding the X-Forwarded-* headers."""
    if any(headers.get(h) is not None for h in PROXY_HEADERS):
        return True
    host = (headers.get("Host") or "").split(":")[0].rstrip(".").lower()
    return host.endswith(".ts.net")


def _decode_login(raw: str) -> str:
    """Serve encodes a non-ASCII login as an RFC 2047 word; decode it."""
    try:
        return str(email.header.make_header(email.header.decode_header(raw))).strip()
    except Exception:
        return raw.strip()


def tailnet_refusal(headers) -> str:
    """Why a proxied request may not come in, or "" if it may (or is not proxied).

    Serve strips any Tailscale-User-* header a client sent and sets its own
    from WhoIs, so the login is the tailnet's word for who is asking. It
    leaves them off for tagged devices and for Funnel, so no header is no
    one in particular -- refused. Without VIZ_TAILSCALE_LOGIN nothing
    proxied gets in: turning serve on first exposes nothing."""
    if not proxied(headers):
        return ""
    allowed = tailscale_login()
    if not allowed:
        return ("Refused: this request came through a proxy (tailscale serve), and "
                "VIZ_TAILSCALE_LOGIN is not set, so the dashboard admits no one that "
                "way. Set VIZ_TAILSCALE_LOGIN in .env to your Tailscale login; "
                "`silkworm tailscale status` shows it.")
    if headers.get("Tailscale-Funnel-Request") is not None:
        return "Refused: the dashboard is never served over Tailscale Funnel."
    raw = headers.get("Tailscale-User-Login")
    if not raw or not raw.strip():
        return ("Refused: this request came through a proxy with no Tailscale "
                "identity (a tagged device, or not tailscale serve). Only "
                "VIZ_TAILSCALE_LOGIN may use the dashboard remotely.")
    login = _decode_login(raw)
    if login.lower() != allowed.lower():
        return (f"Refused: {login} is not the Tailscale login this dashboard "
                "belongs to (VIZ_TAILSCALE_LOGIN).")
    return ""



def cross_site_refusal(headers) -> str:
    """Why a proxied POST may not come in as a forgery, or "".

    Serve stamps the owner's login on every request from the owner's device,
    whichever web page sent it -- so a hostile page open in their phone's
    browser could POST to /api/tasks as them. A cross-site POST with no
    preflight can only be a "simple" one (text/plain, a form), and browsers
    say where it came from; the dashboard's own page always sends JSON from
    its own origin. Only proxied requests are held to this: direct loopback
    callers behave as they always have."""
    ctype = (headers.get("Content-Type") or "").split(";")[0].strip().lower()
    if ctype != "application/json":
        return "Refused: a remote POST must be application/json."
    site = (headers.get("Sec-Fetch-Site") or "").strip().lower()
    if site and site not in ("same-origin", "none"):
        return f"Refused: a {site} request; only the dashboard's own page may post."
    origin = (headers.get("Origin") or "").strip()
    if origin:
        host = (headers.get("X-Forwarded-Host") or headers.get("Host") or "").strip()
        if urlparse(origin).netloc.lower() != host.lower():
            return f"Refused: a POST from {origin}, not this dashboard."
    return ""

#: The machine as dashowner.verify reads it (tests stand in for it).
OWNER_PROBE = dashowner.Probe()


def log_owner_refusal(why: str) -> None:
    """A proxied message the dashboard would not vouch for, said once on
    stderr (the service's log), so a grant that did not open can be traced."""
    print(f"dashboard: not vouching for this message as the owner's: {why}",
          file=sys.stderr, flush=True)


# Silent past twice the bot's idle limit -- which should have stopped it at
# once -- a turn is not slow, it is stuck. Silence, not age: a run writing to
# its transcript is working however long it has been at it.
STALL_AFTER_S = max(int(os.environ.get("CLAUDE_IDLE_TIMEOUT", "1800") or 0) * 2, 3600)


def _bot_port() -> str:
    return envfile.value(BASE_DIR / ".env", "APPROVAL_PORT") or "8787"


BOT_PORT = _bot_port()


# --- bot bridge ---------------------------------------------------------------

#: Why the last bot_call on this thread came back empty: "offline" (the bot
#: could not be reached, so it never saw the request) or "unknown" (it was
#: reached and gave no usable answer -- a timeout, a dropped connection, an
#: empty reply -- so it may have acted on it). bot_failure() reads it.
_CALL = threading.local()


def bot_call(path: str, payload: dict, timeout: float = 1.0) -> dict:
    _CALL.failure = ""
    req = urllib.request.Request(
        f"http://127.0.0.1:{BOT_PORT}{path}", data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            answer = json.loads(resp.read())
    except urllib.error.HTTPError:
        _CALL.failure = "unknown"
        return {}
    except urllib.error.URLError:
        # urlopen wraps what goes wrong while connecting -- refused, no route,
        # a connect that timed out: the request never reached the bot.
        _CALL.failure = "offline"
        return {}
    except Exception:
        # Connected, then no answer: a timeout, a reset, a dropped connection.
        _CALL.failure = "unknown"
        return {}
    if not answer:
        _CALL.failure = "unknown"      # the bot's handler raised (LocalServer answers {})
    return answer


def bot_get(path: str, timeout: float = 10) -> tuple:
    """GET a bot route (a LocalServer `get`): (status, body), (0, b"") if the
    bot can't be reached."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{BOT_PORT}{path}", timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, b""
    except Exception:
        return 0, b""


def bot_failure() -> str:
    """"unknown" or "offline" for this thread's last empty bot_call;
    "offline" if it said nothing (a stand-in bot_call)."""
    return getattr(_CALL, "failure", "") or "offline"


#: What /api/send says when the bot took a message and did not answer in time.
#: Not "offline": the thread may well have been made, and the page reconciles
#: by sending it again under the same client_id, which the bot answers from
#: the first send (bot.handle_web_message) rather than repeating it.
SEND_UNKNOWN = {"ok": False, "unknown": True,
                "error": "no answer from the bot in time — it may still have gone through"}


#: How long /api/send waits on the bot (which waits WEB_COMMAND_WAIT_S on a
#: command, and WEB_REPEAT_WAIT_S on a repeat still under way).
SEND_WAIT_S = 20


# --- Talk mode: a spoken question, relayed to the bot's /voice -------------

#: A clip the bot's speech service made, as the bot names it (voice.audio_url),
#: and as this page serves it (/api/talk/audio/<id>.wav).
TALK_AUDIO_RE = re.compile(r"/api/talk/audio/([0-9a-f]{8,32})\.wav")
#: How long /api/talk waits on the bot between lines. The bot says "wait"
#: every couple of seconds while a turn runs (voice.HEARTBEAT_S), so a
#: silence this long is a bot gone, not a long turn.
TALK_IDLE_S = 30


def bot_stream(path: str, payload: dict, timeout: float = TALK_IDLE_S):
    """POST `payload` to a streamed bot route (a LocalServer `stream` route)
    and yield its NDJSON lines, raw bytes, as they come. Raises OSError if the
    bot can't be reached. Closing the generator closes the connection, which
    the bot takes as hanging up (voice.VoiceTurn.emit stops the turn)."""
    conn = http.client.HTTPConnection("127.0.0.1", int(BOT_PORT), timeout=timeout)
    try:
        body = json.dumps(payload).encode()
        conn.request("POST", path, body=body, headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        if resp.status != 200:
            raise OSError(f"the bot answered {resp.status}")
        while True:
            line = resp.readline()
            if not line:
                return
            if line.strip():
                yield line if line.endswith(b"\n") else line + b"\n"
    finally:
        conn.close()


#: Where /api/talk-report keeps the phone's Talk reports, and how big that
#: file may grow before it refuses more.
TALK_REPORTS = BASE_DIR / "logs" / "talk-reports.jsonl"
TALK_REPORTS_MAX = 5 * 1024 * 1024


def talk_line(obj: dict) -> bytes:
    return (json.dumps(obj) + "\n").encode()


def talk_payload(payload: dict) -> dict:
    """What /api/talk passes to the bot: the audio, the thread, and what the
    page says was sounding as you spoke (`spoken`: strings, for the bot to
    know its own voice heard back -- it can only make a transcript be
    dropped; passed only if sent); nothing
    else the page sent (dashboard_owner is this server's to add)."""
    body = {"audio": str(payload.get("audio") or ""), "key": str(payload.get("key") or "")}
    spoken = payload.get("spoken")
    if isinstance(spoken, list):        # absent stays absent: the bot then uses its own memory
        body["spoken"] = [str(x)[:600] for x in spoken[-60:] if isinstance(x, str)]
    return body


def send_answer(answer: dict) -> dict:
    """/api/send's reply for what bot_call returned."""
    if answer:
        return answer
    if bot_failure() == "unknown":
        return dict(SEND_UNKNOWN)
    return {"ok": False, "error": "bot is offline"}


# --- data loading ---------------------------------------------------------------

def raw_sessions() -> dict[str, dict]:
    # repair=False: the bot owns this file and is the one writing it. Falling
    # back to the backup in memory is fine for drawing a page; setting the
    # primary aside and rewriting it from a second process is not.
    raw = jsonstore.load(SESSIONS_FILE, default={}, repair=False) or {}
    return {k: ({"session_id": v} if isinstance(v, str) else v) for k, v in raw.items()}


def last_write(session_id: str) -> float | None:
    """When this session last wrote anything, or None: its transcript, or a
    subagent's -- each writes its own file beside it (<session>/subagents/),
    and a turn waiting on one leaves its own transcript quiet meanwhile."""
    path = find_transcript(session_id)
    if not path:
        return None
    times = []
    for p in (path, *(path.with_suffix("") / "subagents").glob("*.jsonl")):
        try:
            times.append(p.stat().st_mtime)
        except OSError:
            pass
    return max(times, default=None)


def turn_health(entry: dict, live: set, written=last_write) -> dict | None:
    """How long this thread's in-flight turn has been going, whether the
    child is actually there, and how long it has been silent.

    A turn whose child has died, or that has written nothing to its
    transcript for far longer than any tool call takes, is stalled -- it will
    never finish on its own. Surfacing that is the difference between
    noticing in a minute and noticing in a day. A long run still writing is
    not: age alone says nothing.
    """
    pending = entry.get("pending")
    if not pending:
        return None
    started = pending.get("started") or ""
    try:
        began = datetime.strptime(started, "%Y-%m-%dT%H:%M:%S.%fZ").replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - began).total_seconds()
    except (TypeError, ValueError):
        return None
    sid = pending.get("session_id") or entry.get("session_id") or ""
    alive = sid in live
    # Silent since the later of its start and its last transcript write; a
    # run that has not written yet is as silent as it is old.
    wrote = (written(sid) if sid else None) or 0
    silent = min(age, time.time() - wrote) if wrote else age
    return {
        "age_s": int(age),
        "silent_s": int(max(0, silent)),
        "child_alive": alive,
        # No child means it can never finish; silent past the bound, it never will.
        "stalled": (not alive) or silent > STALL_AFTER_S,
        "prompt": pending.get("prompt", ""),
        # Which turn: what a dismissed "stalled" alert is pinned to.
        "started": started,
    }


def cost_anomaly(entry: dict) -> dict | None:
    """Flag a last turn that cost far more than this thread's own norm.

    Compared against the thread's median rather than a fixed number, since a
    cheap chat thread and a heavy refactor thread have very different baselines.
    A cache regression shows up exactly like this.
    """
    costs = [c for c in (entry.get("costs") or []) if c is not None]
    if len(costs) < 5:
        return None                      # not enough history to have a norm
    last, prev = costs[-1], sorted(costs[:-1])
    median = prev[len(prev) // 2]
    if median <= 0 or last < 0.25:        # ignore noise on trivially cheap turns
        return None
    ratio = last / median
    if ratio < 5:
        return None
    # `n`, the turn it is about: what a dismissed cost alert is pinned to.
    # The list keeps the last 50 turns' costs (store.py), so its length stops
    # moving; the thread's turn count does not.
    return {"last": round(last, 4), "median": round(median, 4), "ratio": round(ratio, 1),
            "n": entry.get("turns") or len(costs)}


#: The owner's read state: seen.json beside sessions.json (unread.py).
_seen_lock = threading.Lock()
_seen: dict = {}
REPLIES = unread.ReplyIndex()


def seen_store() -> unread.Seen | None:
    """The watermarks for the sessions.json being read, or None where there
    is none (nothing to have read, and no seen.json made beside nothing)."""
    if not SESSIONS_FILE.exists():
        return None
    path = SESSIONS_FILE.with_name(unread.SEEN_NAME)
    with _seen_lock:
        if path not in _seen:
            _seen[path] = unread.Seen(path)
        return _seen[path]


#: The alerts the owner dismissed: dismissed.json beside sessions.json (dismissals.py).
_dismissed_lock = threading.Lock()
_dismissed: dict = {}


def dismissed_store() -> dismissals.Dismissals | None:
    if not SESSIONS_FILE.exists():
        return None
    path = SESSIONS_FILE.with_name(dismissals.NAME)
    with _dismissed_lock:
        if path not in _dismissed:
            _dismissed[path] = dismissals.Dismissals(path)
        return _dismissed[path]


def dismissed_now() -> dict:
    """{alert id: fingerprint} dismissed; {} when that cannot be read (every
    alert then shows: unknown is not "put away")."""
    d = dismissed_store()
    if d is None:
        return {}
    try:
        return d.active()
    except Exception as e:
        print(f"dashboard: dismissed alerts unreadable: {e!r}", file=sys.stderr, flush=True)
        return {}


def dismiss_alert(payload: dict) -> dict:
    """POST /api/dismiss: {action: "dismiss", id, fp} puts an alert away on
    every device until its fingerprint changes; {action: "undo", id} brings
    it back."""
    d = dismissed_store()
    if d is None:
        return {"ok": False, "error": "nowhere to keep it"}
    aid, fp = payload.get("id"), payload.get("fp", "")
    if not isinstance(aid, str) or not aid or not isinstance(fp, str):
        return {"ok": False, "error": "needs the alert's id and fingerprint"}
    if payload.get("action") == "undo":
        d.undo(aid)
        return {"ok": True, "dismissed": dismissed_now()}
    if payload.get("action", "dismiss") != "dismiss":
        return {"ok": False, "error": "dismiss or undo"}
    if not d.dismiss(aid, fp):
        return {"ok": False, "error": d.error or "could not save"}
    return {"ok": True, "dismissed": dismissed_now()}


def unread_counts(entries: dict) -> dict:
    """{thread key: unread replies} for every thread; {} when the read state
    cannot be read (unknown is not zero, so the page shows nothing)."""
    seen = seen_store()
    if seen is None:
        return {}
    try:
        since = seen.since()
        if seen.error:
            return {}
        # Once, on the first read after this shipped: threads idle two days
        # are read, so hundreds of never-opened task runs stop counting.
        if seen.baseline_idle(entries):
            since = seen.since()
        out = {}
        for key, entry in entries.items():
            mark = unread.watermark(seen.get(key), entry.get("owner_said"))
            out[key] = unread.unread(find_transcript(live_session(entry)), mark, REPLIES, since)
        return out
    except Exception as e:
        print(f"dashboard: unread counts failed: {e!r}", file=sys.stderr, flush=True)
        return {}


def mark_seen(payload: dict) -> dict:
    """POST /api/seen: the owner has read `key` down to `ts` (the newest
    message the page has drawn, by the transcript's own clock)."""
    if payload.get("action") == "all":
        # Mark all read, on every device (seen.json, here). The page sends
        # the `keys` it counted -- the conversations, by the app badge's rule
        # -- and only those are marked; task runs keep their dots. A page
        # from before `keys` sends none: everything, as it always did.
        seen = seen_store()
        if seen is None:
            return {"ok": False, "error": "no threads"}
        at = unread.parse_ts(payload.get("ts"))
        if at is None:
            return {"ok": False, "error": "needs the time the list was read"}
        keys = payload.get("keys")
        if keys is not None:
            known = raw_sessions()
            if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
                return {"ok": False, "error": "keys must be the threads to mark"}
            # One gone since the page's last poll needs no marking: the rest still are.
            keys = [k for k in keys if k in known]
            held = seen.mark_many(keys, at)
            if held is None:
                return {"ok": False, "error": seen.error or "could not save"}
            return {"ok": True, "keys": len(keys)}
        held = seen.mark_all(at)
        if held is None:
            return {"ok": False, "error": seen.error or "could not save"}
        return {"ok": True, "since": held}
    key = payload.get("key")
    at = unread.parse_ts(payload.get("ts"))
    if not isinstance(key, str) or not key or at is None:
        return {"ok": False, "error": "needs a thread key and the time of its newest message"}
    seen = seen_store()
    if seen is None or key not in raw_sessions():
        return {"ok": False, "error": "no such thread"}
    held = seen.mark(key, at)
    if held is None:
        return {"ok": False, "error": seen.error or "could not save"}
    return {"ok": True, "key": key, "seen": held}


def operator_home() -> str:
    """The operator's home thread: whichever thread last ran !operator, as
    the bot recorded it in operator.json. Read-only (repair=False): the bot
    owns that file. "" when there is none, or it cannot be read."""
    try:
        return operator_role.State(BASE_DIR / "operator.json", readonly=True).thread()
    except Exception:
        return ""


def archived_projects() -> set:
    """The archived projects' slugs, from projects.json (read-only, so the
    thread list keeps working with the bot down). Empty if it cannot be read."""
    try:
        data = jsonstore.load(BASE_DIR / "projects.json", default={}, repair=False) or {}
        recs = data if isinstance(data, dict) else {}
        return {slug for slug, r in recs.items()
                if isinstance(r, dict) and r.get("archived")}
    except Exception:
        return set()


def load_sessions() -> dict:
    status = bot_call("/status", {}, timeout=0.6)
    threads = status.get("threads", {})
    # Slack switched off (bot.SLACK_ENABLED): no "Open in Slack" to offer.
    slack_on = (status.get("slack") or {}).get("enabled") is not False
    entries = raw_sessions()
    # Only a pending turn reads `live`; with none in flight, no ps at all.
    live = procs.alive_sessions(
        [(e.get("pending") or {}).get("session_id") or e.get("session_id")
         for e in entries.values() if e.get("pending")])
    counts = unread_counts(entries)
    # The long threads you were in last: parsed now, so opening one is quick.
    warm_transcripts(entries)
    shelved = archived_projects()
    due = check_ins()
    out = []
    for key, entry in entries.items():
        channel, _, thread_ts = key.partition(":")
        sid = entry.get("session_id", "")
        cwd = entry.get("cwd", "")
        st = threads.get(key, {})
        out.append({
            "key": key,
            "hidden": bool(entry.get("hidden")),
            "title": entry.get("title") or "",
            "kind": entry.get("kind") or "thread",
            # So the projects board can list threads filed under none.
            "project": entry.get("project") or "",
            # Filed under an archived project: put away with the hidden ones.
            "shelved": (entry.get("project") or "") in shelved,
            "summary": entry.get("summary") or "",
            # The row's preview: the newest reply's first line, stored when
            # its turn ended (store.add_cost) -- never a transcript read here.
            "last_reply": entry.get("last_reply") or "",
            # A scheduled wake-up waiting on this thread: when it fires.
            "check_in": due.get(key),
            "session_id": sid,
            "model": entry.get("model"),
            "cwd": cwd,
            "turns": entry.get("turns", 0),
            "cost": entry.get("cost", 0.0),
            "updated": entry.get("updated", 0),
            "files": len(entry.get("files", [])),
            "turn": turn_health(entry, live),
            # A summary written before later turns no longer describes the
            # thread. Entries predating summary_turns are unknown, not stale --
            # assuming 0 would flag every existing thread at once.
            "summary_stale": bool(entry.get("summary") and "summary_turns" in entry
                                  and entry.get("turns", 0) > entry["summary_turns"]),
            "cost_flag": cost_anomaly(entry),
            "events": (entry.get("events") or [])[-8:],
            "running": st.get("running", False),
            "checked_out": st.get("checked_out", False),
            "terminal_live": st.get("terminal_live", False),
            # None with Slack switched off (SLACK_ENABLED=0): no Slack thread to open.
            "slack_link": slacklinks.thread_link(channel, thread_ts) if slack_on else "",
            "resume_cmd": f"cd {cwd or '~'} && claude --resume {sid}",
            "has_transcript": find_transcript(sid) is not None,
            # Replies not the owner's since they last read it here or wrote
            # in it (unread.py); None when that is not known.
            "unread": counts.get(key),
        })
    out.sort(key=lambda s: -s["updated"])
    # bot_online only says the local server answered; it stayed true through a
    # seventeen-hour Slack outage. The link is a separate fact.
    # Pinned at the top of the list, whatever the filter. Only a home that is
    # a thread here: one recorded for a thread since forgotten pins nothing.
    home = operator_home()
    return {"bot_online": bool(status.get("online")), "sessions": out,
            "operator_home": home if home in entries else "",
            # The alerts put away with their ×, {id: fingerprint}: the page
            # leaves out each one still showing that same fingerprint.
            "dismissed": dismissed_now(),
            "slack": status.get("slack") or {},
            # A usage limit under way (bot.limit_status): its alert row.
            "limit": (status.get("runner_hold") or {}).get("limit"),
            # A bot answering here is not a bot running the code on disk: it
            # merges onto its own main and nothing restarts it. A bot that
            # answers but reports nothing is old enough to predate the field,
            # which is itself the answer; one that does not answer at all is
            # offline, and the status dot already says so.
            "revision": (status.get("revision") or
                         ({"state": "unknown",
                           "message": "this bot is too old to report its revision"}
                          if status.get("online") else {}))}


#: session id -> transcript path, rebuilt only when a project directory
#: changes. find_transcript used to glob all ~400 of them per call, and
#: /api/sessions calls it once per thread: 0.95s of the 1s that request took.
_index_lock = threading.Lock()
_index: dict = {"root": None, "key": None, "checked": 0.0, "map": {}}

#: How long a checked index is trusted without looking at the directories
#: again. Long enough that one request's four hundred lookups share one look;
#: short enough that a new session is found on the next poll.
INDEX_RECHECK_S = 1.0


def _scan_dirs(root: Path) -> list:
    try:
        return sorted((e for e in os.scandir(root) if e.is_dir()), key=lambda e: e.name)
    except OSError:
        return []


def transcript_index() -> dict:
    """{session id: transcript path}. A file appearing in, or leaving, a
    project directory changes that directory's mtime, and a new project
    directory changes the root's; anything else needs no rescan."""
    root = PROJECTS_DIR
    now = time.monotonic()
    with _index_lock:
        if _index["root"] == root and now - _index["checked"] < INDEX_RECHECK_S:
            return _index["map"]
        dirs = _scan_dirs(root)
        try:
            key = (root.stat().st_mtime_ns,) + tuple(
                (e.name, e.stat().st_mtime_ns) for e in dirs)
        except OSError:
            key = None
        if _index["root"] != root or key is None or key != _index["key"]:
            found: dict = {}
            for e in dirs:                    # first match wins, as the glob did
                try:
                    for f in os.scandir(e.path):
                        if f.name.endswith(".jsonl"):
                            found.setdefault(f.name[:-6], Path(f.path))
                except OSError:
                    # Not remembered as current: a directory that could not
                    # be read is read again next time, not hidden until it
                    # happens to change.
                    key = None
                    continue
            _index.update(root=root, key=key, map=found)
        _index["checked"] = now
        return _index["map"]


def find_transcript(session_id: str) -> Path | None:
    if not session_id or not PROJECTS_DIR.exists():
        return None
    p = transcript_index().get(session_id)
    # Deleted since the index was built: not there, rather than a stale path.
    return p if p is not None and p.exists() else None


def _block_list(content) -> list[dict]:
    blocks = []
    if isinstance(content, str):
        if content.strip():
            blocks.append({"type": "text", "text": content})
        return blocks
    for b in content or []:
        btype = b.get("type")
        if btype == "text" and b.get("text", "").strip():
            blocks.append({"type": "text", "text": b["text"]})
        elif btype == "thinking" and b.get("thinking", "").strip():
            blocks.append({"type": "thinking", "text": b["thinking"]})
        elif btype == "tool_use":
            args = b.get("input") or {}
            blocks.append({"type": "tool", "name": b.get("name", "tool"),
                           "id": b.get("id", ""), "arg": tool_arg(b.get("name", ""), args),
                           "input": json.dumps(args, indent=2)[:2000]})
        elif btype == "tool_result":
            inner = b.get("content")
            if isinstance(inner, list):
                inner = "\n".join(x.get("text", "") for x in inner if isinstance(x, dict))
            blocks.append({"type": "tool_result", "for": b.get("tool_use_id", ""),
                           "error": bool(b.get("is_error")), "text": str(inner or "")[:2000]})
    return blocks


def _as_shown(role: str, blocks: list) -> list:
    """An assistant message's blocks as the page shows them: the operator's
    sweep suggestion lines ("FEEDBACK F2: reply -- why") are Silkworm's to
    turn into the "New feedback" note, which the thread already shows, so
    they are left out here as the Slack post leaves them out. A block that
    was nothing else is dropped."""
    if role != "assistant":
        return blocks
    out = []
    for b in blocks:
        if b["type"] == "text" and feedback.SUGGESTION.search(b["text"]):
            rest, _ = feedback.split_suggestions(b["text"])
            if not rest:
                continue
            b = {**b, "text": rest}
        out.append(b)
    return out


#: The input field that best says what a call was about, by tool; any other
#: tool shows its first short string field.
TOOL_ARG_KEYS = {"Read": "file_path", "Edit": "file_path", "Write": "file_path",
                 "MultiEdit": "file_path", "NotebookEdit": "notebook_path",
                 "Bash": "command", "Grep": "pattern", "Glob": "pattern",
                 "WebFetch": "url", "WebSearch": "query", "Agent": "description",
                 "Task": "description", "Skill": "skill", "ToolSearch": "query"}


def tool_arg(name: str, args) -> str:
    """A tool call's argument in a few words, for the chat's chain of calls:
    a file's path by its last two parts, a command's first line."""
    if not isinstance(args, dict):
        return ""
    key = TOOL_ARG_KEYS.get(name)
    if not (isinstance(args.get(key), str) and args[key].strip()):
        key = next((k for k, v in args.items() if isinstance(v, str) and v.strip()), None)
    if key is None:
        return ""
    v = args[key].strip()
    if key == "command":                  # what ran, not where: "cd ~/x && make" is "make"
        v = re.sub(r"^(cd[ \t]+(\"[^\"]*\"|'[^']*'|\S+)[ \t]*(&&|;|\n)\s*)+", "", v) or v
    if key.endswith("_path") and "/" in v:
        v = "/".join(v.rstrip("/").split("/")[-2:])
    v = v.splitlines()[0]
    return v if len(v) <= 80 else v[:79] + "…"


def _as_message(d: dict) -> dict | None:
    """A transcript entry the chat shows, or None. A message the owner sent
    into a running turn is written as an attachment (delivery.midturn_text),
    not a user entry: it comes out as the user's, marked `midturn` so the
    page can say it went into the turn that was running."""
    kind = d.get("type")
    if kind in ("user", "assistant"):
        return d
    if kind == "attachment":
        said = delivery.midturn_text(d)
        if said and said.strip():
            return {"type": "user", "uuid": d.get("uuid", ""), "midturn": True,
                    "timestamp": d.get("timestamp")
                    or (d.get("attachment") or {}).get("timestamp", ""),
                    "message": {"role": "user", "content": said}}
    return None


def _complete_lines(path: Path, start: int) -> tuple[list, int, bool]:
    """The whole lines written after byte `start`, and the offset just past the
    last of them. A line still being written is left for the next read. A file
    now shorter than `start` was replaced: read from the top, and say so."""
    reset = False
    with open(path, "rb") as f:
        size = os.fstat(f.fileno()).st_size
        if start > size:
            start, reset = 0, True
        f.seek(start)
        chunk = f.read(size - start)
    end = chunk.rfind(b"\n") + 1
    return chunk[:end].splitlines(), start + end, reset


def _entries_of(lines):
    for raw in lines:
        try:
            d = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        if isinstance(d, dict):
            m = _as_message(d)
            if m is not None:
                yield m


# --- what the harness says as the user ---
# Some of a transcript's "user" messages are not the owner: Claude Code's
# word that a background job ended (a <task-notification> block), and the
# bot's own prompts -- a scheduled wake-up's goal (silkworm defer, and the
# operator's sweep, filed the same way), or the note that resumes a turn a
# restart cut off. The chat draws those as one quiet line, not the owner's
# bubble, and they are no turn of the owner's. Decided here, once:
# harness_event says what such a message is; load_transcript sends it as a
# "system" message with that event in place of its text.

#: How tasks.RESUME_PROMPT starts (a test pins the two together; tasks is not
#: imported here, for what it pulls in).
RESUME_LEAD = "Your previous turn on this task was interrupted"
_NOTE_TAG = re.compile(r"\A\s*<task-notification>([\s\S]*?)</task-notification>\s*\Z")
_NOTE_FIELD = r"<{0}>([\s\S]*?)</{0}>"
#: A notification's status, as the line says it: ok, or a stop of some kind.
_NOTE_DONE = {"completed": ("ok", "Background job finished")}
_NOTE_STOPPED = {"failed": "Background job failed", "error": "Background job failed",
                 "killed": "Background job stopped", "stopped": "Background job stopped",
                 "cancelled": "Background job stopped", "timeout": "Background job timed out"}
_QUOTED = re.compile(r'"([^"]+)"')


def _note_field(body: str, name: str) -> str:
    m = re.search(_NOTE_FIELD.format(name), body)
    return m.group(1).strip() if m else ""


def harness_event(text: str, wakes=()) -> dict | None:
    """What a user message's text is, when the harness wrote it rather than
    the owner: {"kind": "notify"|"wake"|"resume", "status": "ok"|"bad"|
    "info"|"wake"|"resume", "label", "summary"}. None when it is the owner's.

    `wakes`: the goals of scheduled wake-ups (tasks of source "defer"). The
    bot sends a wake-up's goal as the prompt, verbatim, with nothing to mark
    it, so it is known by being one of them."""
    if not isinstance(text, str) or not text.strip():
        return None
    m = _NOTE_TAG.match(text)
    if m:
        body = m.group(1)
        status = _note_field(body, "status").lower()
        summary = _note_field(body, "summary") or _note_field(body, "event")
        quoted = _QUOTED.search(summary)
        if status in _NOTE_DONE:
            st, label = _NOTE_DONE[status]
        elif status in _NOTE_STOPPED:
            st, label = "bad", _NOTE_STOPPED[status]
        elif status:
            st, label = "info", "Background job " + status
        else:
            # A Monitor's event, say: no status, a summary "Monitor event: ...".
            st = "info"
            head = summary.split(":", 1)[0] if quoted and ":" in summary[:quoted.start()] else ""
            label = head.strip() or "Background job"
        what = quoted.group(1) if quoted else summary
        return {"kind": "notify", "status": st, "label": label,
                "summary": " ".join(what.split())[:300]}
    if text.startswith(RESUME_LEAD):
        # A nudge (delivery.nudge) says what cut its turn off -- a usage limit,
        # typically; only tasks.RESUME_PROMPT is a restart.
        cause = delivery.nudge_cause(text)
        label = ("Resumed after " + cause if cause
                 else "Resumed after a restart" if "Silkworm restart" in text[:200]
                 else "Resumed after an interruption")
        return {"kind": "resume", "status": "resume", "label": label, "summary": ""}
    if text in wakes:
        first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
        return {"kind": "wake", "status": "wake", "label": "Scheduled check-in",
                "summary": first[:300]}
    return None


_wakes_lock = threading.Lock()
_wakes: dict = {"sig": None, "goals": {}, "due": {}}


def _read_wakes() -> dict | None:
    """The wake-up cache, read again from tasks.json only when the file
    changed; None when there is no tasks.json to read."""
    try:
        st = TASKS_FILE.stat()
        sig = (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        return None
    with _wakes_lock:
        if _wakes["sig"] != sig:
            try:
                raw = jsonstore.load(TASKS_FILE, default={}, repair=False) or {}
            except Exception:
                raw = {}
            recs = raw.values() if isinstance(raw, dict) else raw if isinstance(raw, list) else ()
            by: dict = {}
            due: dict = {}
            for r in recs:
                if not (isinstance(r, dict) and r.get("source") == "defer"):
                    continue
                thread = str(r.get("thread") or "")
                if isinstance(r.get("goal"), str) and r["goal"].strip():
                    by.setdefault(thread, set()).add(r["goal"])
                # Still waiting to fire (tasks.TaskStore.wake_pending's rule):
                # the list's "check-in" marker, at the soonest one.
                at = r.get("retry_at")
                if thread and r.get("state") == "blocked" and isinstance(at, (int, float)) and at > 0:
                    due[thread] = min(due.get(thread, at), float(at))
            _wakes.update(sig=sig, goals={k: frozenset(v) for k, v in by.items()}, due=due)
        return _wakes


def check_ins() -> dict:
    """{thread key: unix time of its next scheduled wake-up} for every
    thread with one waiting; {} when tasks.json cannot be read."""
    w = _read_wakes()
    return dict(w["due"]) if w else {}


def wake_goals(thread: str | None = None) -> frozenset:
    """The goals of `thread`'s scheduled wake-ups (every thread's, with none
    named), from tasks.json -- read again only when the file changes (a
    compacted task keeps its goal). Per thread, so the owner writing what
    some other thread's wake-up once said is still the owner."""
    w = _read_wakes()
    if w is None:
        return frozenset()
    with _wakes_lock:
        goals = w["goals"]
    if thread is not None:
        return goals.get(thread, frozenset())
    return frozenset().union(*goals.values()) if goals else frozenset()


def _as_events(d: dict, blocks: list, wakes) -> tuple:
    """A user message's text blocks that the harness wrote, as one event
    (with its raw text), and the blocks left over. (None, blocks) for the
    owner's own words."""
    if d.get("type") != "user":
        return None, blocks
    texts = [b for b in blocks if b["type"] == "text"]
    if not texts:
        return None, blocks
    raw = "\n\n".join(b.get("text", "") for b in texts)
    ev = harness_event(raw, wakes)
    if ev is None:
        return None, blocks
    ev["raw"] = raw
    return ev, [b for b in blocks if b["type"] != "text"]


def _messages_of(entries, wakes) -> list:
    """Transcript entries ((line start, entry) pairs) as the chat's messages,
    each as (line start, message): what Claude Code adds as the user and what
    the harness says as the user are not the owner's bubbles."""
    out = []
    for src, d in entries:
        msg = d.get("message") or {}
        blocks = _block_list(msg.get("content"))
        # What Claude Code adds as the user -- reminders, a skill's body -- is
        # not the owner speaking: no bubble, and no new turn.
        if d.get("isMeta"):
            blocks = [b for b in blocks if b["type"] != "text"]
        # Nor is what the harness says as the user: a line of its own.
        ev, blocks = _as_events(d, blocks, wakes)
        blocks = _as_shown(d["type"], blocks)
        if ev is not None:
            out.append((src, {"role": "system", "ts": d.get("timestamp", ""),
                              "blocks": [], "event": ev}))
        if not blocks:
            continue
        item = {"role": d["type"], "ts": d.get("timestamp", ""), "blocks": blocks}
        if d.get("midturn"):
            item["midturn"] = True      # sent into the turn that was running
        usage = msg.get("usage")
        if d["type"] == "assistant" and isinstance(usage, dict):
            item["usage"] = {
                "in": usage.get("input_tokens", 0),
                "out": usage.get("output_tokens", 0),
                "cache_read": usage.get("cache_read_input_tokens", 0),
                "cache_create": usage.get("cache_creation_input_tokens", 0),
            }
            item["model"] = msg.get("model")
        out.append((src, item))
    return out


#: A line that can be a message the chat shows: the entry types _as_message
#: takes. Most of a long transcript is neither (API request records, queue
#: operations, cost state...), and is skipped without json.loads.
_MAYBE_MESSAGE = re.compile(rb'"type":\s*"(?:user|assistant|attachment)"')


#: How much of a transcript is read at a time: a 200MB transcript read whole
#: (and its lines sliced out of it) held 450MB at its peak.
SCAN_BLOCK = 8 << 20


def _scan(path: Path, start: int, wakes=frozenset()) -> tuple[list, int, bool]:
    """The chat's messages ((line start byte, message), _messages_of) in the whole lines after
    byte `start`, the offset just past the last whole line, and whether the
    file was replaced (now shorter than `start`: read from the top). Read a
    block at a time; a line still being written is left for the next read."""
    reset = False
    out = []
    with open(path, "rb") as f:
        size = os.fstat(f.fileno()).st_size
        if start > size:
            start, reset = 0, True
        f.seek(start)
        at, left, carry = start, size - start, b""      # `at`: where `carry` starts
        while left > 0:
            block = f.read(min(SCAN_BLOCK, left))
            if not block:
                break
            left -= len(block)
            chunk = carry + block if carry else block
            end = chunk.rfind(b"\n") + 1
            pos = 0
            while pos < end:
                nl = chunk.index(b"\n", pos)
                if _MAYBE_MESSAGE.search(chunk, pos, nl):
                    try:
                        d = json.loads(chunk[pos:nl])
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        d = None
                    if isinstance(d, dict):
                        m = _as_message(d)
                        if m is not None:
                            # Made a message at once: the entry itself can
                            # carry megabytes of screenshots.
                            out += _messages_of(((at + pos, m),), wakes)
                pos = nl + 1
            carry = chunk[end:]
            at += end
    return out, at, reset


#: Parsed transcripts, by (path, the wake-up goals they were read with): the
#: chat's messages and where each line starts. A long thread's transcript is
#: hundreds of megabytes (the Mondays thread: 204MB, 26,540 lines, 0.4-1.7s
#: to parse); after the first read only what was appended since is read.
#: The few most recently read are kept.
TRANSCRIPT_CACHE_MAX = 4
_tcache_lock = threading.Lock()
_tcache: dict = {}


def _cached_messages(path: Path, wakes) -> tuple[list, list, int, bool]:
    """(messages, their line starts, the offset read to, whether the file was
    replaced since last read), every message the transcript holds now --
    parsed once, then only from what was appended."""
    key = (str(path), wakes)
    with _tcache_lock:
        rec = _tcache.pop(key, None)
        if rec is None:
            rec = {"lock": threading.Lock(), "ino": None, "offset": 0, "msgs": [], "srcs": []}
        _tcache[key] = rec                       # the most recently read last
        while len(_tcache) > TRANSCRIPT_CACHE_MAX:
            _tcache.pop(next(iter(_tcache)))
    with rec["lock"]:
        # Looked at under the lock: read before it, a size another read has
        # since read past would look like a file grown shorter -- replaced.
        st = path.stat()
        replaced = rec["ino"] is not None and (
            rec["ino"] != st.st_ino or st.st_size < rec["offset"]
            # Changed, but not by an append: rewritten in place, as long or longer.
            or (st.st_mtime_ns != rec.get("mtime") and _tail_sig(path, rec["offset"]) != rec.get("sig")))
        if replaced or rec["ino"] is None:
            rec.update(ino=st.st_ino, offset=0, msgs=[], srcs=[])
        rec["mtime"] = st.st_mtime_ns
        if st.st_size > rec["offset"]:
            got, offset, reset = _scan(path, rec["offset"], wakes)
            if reset:
                rec.update(msgs=[], srcs=[])
                replaced = True
            for src, m in got:
                rec["srcs"].append(src)
                rec["msgs"].append(m)
            rec["offset"] = offset
            rec["sig"] = _tail_sig(path, offset)
        return list(rec["msgs"]), list(rec["srcs"]), rec["offset"], replaced


def _tail_sig(path: Path, offset: int) -> bytes:
    """The last bytes before `offset`: an append leaves them as they were."""
    try:
        with open(path, "rb") as f:
            f.seek(max(0, offset - 256))
            return f.read(min(offset, 256))
    except OSError:
        return b""


#: A transcript this big is parsed ahead (warm_transcripts) when its thread is
#: among the most recently active: its first open after a restart would
#: otherwise wait on the parse (the Mondays thread: half a second and more).
WARM_MIN_BYTES = 20 << 20
#: How many of the most recently active threads are looked at for one.
WARM_LOOK = 12
#: Looked at no more often than this: the thread list is polled every few seconds.
WARM_EVERY_S = 30.0
_warming = threading.Lock()
_warm_at = [0.0]


def warm_transcripts(entries: dict) -> bool:
    """Parse ahead, on a thread of its own, the long transcripts of the threads
    most recently active (sessions.json's `entries`) that are not parsed yet:
    one at a time, never more than the cache keeps. False when one is already
    under way, looked at too lately, or there is nothing to do. The paths come
    from the transcript index as it is, one dict: a poll's per-row lookups
    stay the unread count's and has_transcript's."""
    now = time.monotonic()
    if now - _warm_at[0] < WARM_EVERY_S:
        return False
    _warm_at[0] = now
    index = transcript_index() if PROJECTS_DIR.exists() else {}
    recent = sorted(((e.get("updated") or 0, k, live_session(e)) for k, e in entries.items()
                     if isinstance(e, dict) and not e.get("hidden") and live_session(e)), reverse=True)
    todo, big = [], 0
    for _, key, sid in recent[:WARM_LOOK]:
        # The first few long ones only, parsed or not: counting only those
        # not parsed yet, more of them than the cache keeps would push each
        # other out, and be parsed again, every poll.
        if big >= TRANSCRIPT_CACHE_MAX - 1:
            break
        path = index.get(sid)
        try:
            size = path.stat().st_size if path is not None else 0
        except OSError:
            continue
        if size < WARM_MIN_BYTES:
            continue
        big += 1
        wakes = wake_goals(key)
        rec = _tcache.get((str(path), wakes))
        if rec is None or rec.get("offset", 0) < size:
            todo.append((path, wakes))
    if not todo or not _warming.acquire(blocking=False):
        return False

    def run():
        try:
            for path, wakes in todo:
                try:
                    _cached_messages(path, wakes)
                except OSError:
                    pass
        finally:
            _warming.release()
    threading.Thread(target=run, name="warm-transcripts", daemon=True).start()
    return True


def turn_start(m: dict) -> bool:
    """Whether a message begins a turn as the page groups them (chatItems): a
    harness line, or the owner's words (text, not a tool's result)."""
    if m.get("event"):
        return True
    blocks = m.get("blocks") or ()
    return (m.get("role") == "user" and any(b["type"] == "text" for b in blocks)
            and not any(b["type"] == "tool_result" for b in blocks))


def _window_start(msgs: list, want: int, size: int) -> int:
    """Where a window of `size` messages that should start at `want` does
    start: back at the turn it falls in, so no turn's chain of calls is cut in
    two (a turn longer than four windows is cut, at `want`)."""
    want = max(0, want)
    floor = max(0, want - 4 * max(1, size))
    for i in range(want, floor - 1, -1):
        if i == 0 or turn_start(msgs[i]):
            return i
    return want


#: Messages a thread opens on (the newest, back to a turn's start), and that
#: each "load earlier" brings: the Mondays thread's 9,390 messages were 33,000
#: elements and 2.5s to first paint on the phone, all drawn up front.
TRANSCRIPT_PAGE = 300


def load_transcript(session_id: str, cursor: int | None = None,
                    thread: str | None = None, tail: int | None = None,
                    before: int | None = None, limit: int | None = None) -> dict:
    """The transcript's messages. With `cursor` (a byte offset a previous
    answer returned), only those written since: the page polls the open
    thread every four seconds and used to take the whole file each time.

    Paged, for a long thread: `tail` -- the newest `tail` messages, from a
    turn's start; `before` -- the `limit` messages before message number
    `before` (the start of what the page holds), from a turn's start. Each
    says `start` (its first message's number in the whole transcript) and
    `total`; a cursor read that finds the file replaced is answered as a
    `tail` read, when one was asked for. Messages are numbered from the
    transcript's top, and only ever appended, so a number stays put."""
    path = find_transcript(session_id)
    if not path:
        return {"error": "no transcript found for this session"}
    wakes = wake_goals(thread)
    try:
        msgs, srcs, offset, replaced = _cached_messages(path, wakes)
    except OSError:
        return {"error": "no transcript found for this session"}
    total = len(msgs)
    out = {"session_id": session_id, "path": str(path), "total": total}
    if before is not None:
        end = max(0, min(total, before))
        size = max(1, limit or TRANSCRIPT_PAGE)
        start = _window_start(msgs, end - size, size)
        out.update(messages=msgs[start:end], start=start)
        return out
    reset = False
    if cursor is None:
        start = 0
    else:
        reset = cursor > offset or replaced and cursor > 0
        start = 0 if reset else bisect.bisect_left(srcs, max(0, cursor))
    if tail and (cursor is None or cursor == 0 or reset):
        start = max(start, _window_start(msgs, total - tail, tail))
    out.update(messages=msgs[start:], start=start)
    if cursor is not None:
        out.update(cursor=offset, reset=reset)
    return out


def live_session(entry: dict) -> str:
    """The session a thread is on now. A turn starting a new session (a new
    thread, or after !reset) only writes session_id when it finishes; its
    pending marker has the id from the moment Claude reports it, which is
    what lets its first turn be followed live."""
    return ((entry.get("pending") or {}).get("session_id")
            or entry.get("session_id") or "")


def load_thread(key: str, held: str, cursor: int, tail: int | None = None) -> dict:
    """The open thread, by its key: the transcript of the session it is on now
    from `cursor`, and what it is doing (the bot's /thread-state).

    `held` is the session the page has drawn so far. When the thread has moved
    on to another -- reset, a new thread's first session appearing, a move
    into a project -- the read starts again from the top and says `reset`,
    so the page never appends one session's messages to another's. With
    `tail`, a read from the top (the first, or after a reset) is the newest
    `tail` messages only (load_transcript). A thread
    with no session yet, or whose new session has written nothing yet, is an
    empty transcript rather than an error: it is the moment just after
    sending, and the page shows the message as on its way.
    """
    entry = raw_sessions().get(key) or {}
    sid = live_session(entry)
    moved = sid != (held or "")
    if not sid:
        data = {"session_id": "", "messages": [], "cursor": 0, "reset": moved}
    else:
        data = load_transcript(sid, 0 if moved else max(0, cursor), thread=key, tail=tail)
        if data.get("error") and entry.get("pending"):
            data = {"session_id": sid, "messages": [], "cursor": 0}
        # Started over: another session, or this one's file replaced.
        data.update(session_id=sid, reset=moved or bool(data.get("reset")))
    data["key"] = key
    data["live"] = bot_call("/thread-state", {"key": key}, timeout=1.0) or {"offline": True}
    # What the bot said here outside a turn -- a command's answer, the digest,
    # a task's landing, a deploy's report (threadnotes.py): the thread reads
    # whole without Slack.
    data["notes"] = threadnotes.for_page(BASE_DIR, key)
    return data


#: Per transcript, its token usage so far, read incrementally: a transcript
#: only grows, so each poll reads what was appended since the last one rather
#: than every transcript in full (2.4s every thirty seconds).
_usage_lock = threading.Lock()
_usage: dict = {}


def _usage_of(path: Path) -> dict:
    """{offset, ino, cache, fresh, models: {model: out}, daily: {day: {...}}}."""
    key = str(path)
    st = path.stat()
    with _usage_lock:
        rec = _usage.get(key)
        if rec is None or rec["ino"] != st.st_ino or st.st_size < rec["offset"]:
            rec = {"offset": 0, "ino": st.st_ino, "cache": 0, "fresh": 0,
                   "models": {}, "daily": {}}
        if st.st_size > rec["offset"]:
            lines, rec["offset"], reset = _complete_lines(path, rec["offset"])
            if reset:                         # replaced underneath us: start over
                rec.update(cache=0, fresh=0, models={}, daily={})
            _add_usage(rec, _entries_of(lines))
        _usage[key] = rec
        # A copy, taken under the lock: a second request reading the same
        # transcript may be adding to the record while this one sums it.
        return {"cache": rec["cache"], "fresh": rec["fresh"], "models": dict(rec["models"]),
                "daily": {d: dict(v) for d, v in rec["daily"].items()}}


def _add_usage(rec: dict, entries) -> None:
    for d in entries:
        msg = d.get("message") or {}
        usage = msg.get("usage")
        if d.get("type") != "assistant" or not isinstance(usage, dict):
            continue
        ts = d.get("timestamp", "")
        cache = usage.get("cache_read_input_tokens", 0) or 0
        fresh = (usage.get("input_tokens", 0) or 0) + (usage.get("cache_creation_input_tokens", 0) or 0)
        out = usage.get("output_tokens", 0) or 0
        rec["cache"] += cache
        rec["fresh"] += fresh
        model = msg.get("model") or "unknown"
        if not model.startswith("<"):
            rec["models"][model] = rec["models"].get(model, 0) + out
        if ts:
            try:
                t = time.mktime(time.strptime(ts[:19], "%Y-%m-%dT%H:%M:%S")) - time.timezone
                day = time.strftime("%Y-%m-%d", time.localtime(t))
            except ValueError:
                continue
            bucket = rec["daily"].setdefault(day, {"cache_read": 0, "fresh_in": 0, "out": 0})
            bucket["cache_read"] += cache
            bucket["fresh_in"] += fresh
            bucket["out"] += out


def load_stats(days: int = 14) -> dict:
    sessions = raw_sessions()
    today = time.time()
    day_keys = [time.strftime("%Y-%m-%d", time.localtime(today - i * 86400))
                for i in range(days - 1, -1, -1)]
    daily = {d: {"cache_read": 0, "fresh_in": 0, "out": 0} for d in day_keys}
    models: dict[str, int] = {}
    tot_cache = tot_in = 0
    for entry in sessions.values():
        path = find_transcript(entry.get("session_id", ""))
        if not path:
            continue
        try:
            rec = _usage_of(path)
        except OSError:
            continue
        tot_cache += rec["cache"]
        tot_in += rec["fresh"]
        for model, n in rec["models"].items():
            models[model] = models.get(model, 0) + n
        for day, row in daily.items():
            got = rec["daily"].get(day)
            if got:
                for k in row:
                    row[k] += got[k]
    denom = tot_cache + tot_in
    return {
        "total_cost": round(sum(e.get("cost", 0.0) for e in sessions.values()), 2),
        "threads": len(sessions),
        "cache_rate": round(100 * tot_cache / denom, 1) if denom else None,
        "days": [{"date": d, **daily[d]} for d in day_keys],
        "models": sorted(models.items(), key=lambda kv: -kv[1]),
    }


#: load_stats' answer, reused for this long. The page polls it every thirty
#: seconds and it changes only as fast as tokens are spent; the transcripts
#: are read incrementally underneath anyway (_usage_of).
STATS_TTL_S = 20
_stats_cache: dict = {"at": 0.0, "data": None}


def cached_stats() -> dict:
    now = time.monotonic()
    if _stats_cache["data"] is None or now - _stats_cache["at"] >= STATS_TTL_S:
        _stats_cache.update(data=load_stats(), at=now)
    return _stats_cache["data"]


# --- search ---------------------------------------------------------------------
# One field finds threads (by title, summary and the words of their messages)
# and tasks (by id, title, goal and result). Answered from an index held in
# memory and brought up to date on each search: sessions.json and tasks.json
# are read again only when they change, and a transcript only from where it
# was last read -- a full read of every transcript is over a second, and a
# search is a keystroke away. Everything indexed is scrubbed of anything
# shaped like a credential first (redaction.scrub, the redaction the
# health checks use), so no search can match a secret, let alone show one.

TASKS_FILE = BASE_DIR / "tasks.json"
#: Results in one answer, threads and tasks together.
SEARCH_LIMIT = 50
#: Of those, how many each group (tasks, threads) is sure of when it has them.
SEARCH_GROUP_FLOOR = 10
#: Characters of context either side of a match in a snippet.
SNIPPET_CONTEXT = 60
#: A field's weight in a hit's score: a match in a title says more than one
#: somewhere in a long transcript.
SEARCH_WEIGHT = {"id": 1000, "title": 100, "summary": 40, "goal": 40,
                 "result": 20, "message": 10}
_TASK_ID = re.compile(r"tsk_[0-9a-z]*")
#: A message whose content is a plain string rather than blocks.
_STRING_CONTENT = re.compile(rb'"content":\s*"')


def _redact(text) -> str:
    """`text` scrubbed of credentials -- or, when the scrubber cannot be had,
    nothing at all: an unscrubbed snippet is the one thing never to show."""
    try:
        return redaction.scrub(text)
    except Exception:
        return ""


def _search_text(v) -> str:
    return _redact(v if isinstance(v, str) else "") if v else ""


class SearchIndex:
    """Threads and tasks, as the search reads them. Each field is held as
    (text, text.lower()); a thread's messages as (role, ts, text, lower)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.sessions_sig = None
        self.tasks_sig = None
        self.threads: dict = {}     # key -> {"title", "summary", "kind", "hidden", "updated", "sid"}
        self.tasks: list = []       # [{"id", "title", "goal", "result", "state", "project", "updated"}]
        self.transcripts: dict = {}  # session id -> {"path", "offset", "msgs": [...]}
        # raw text -> its field, from the last read of the stores: tasks.json
        # is rewritten every few seconds while the bot works, and scrubbing
        # all of it again each time is most of a reload.
        self._memo: dict = {}
        self._next_memo: dict = {}

    @staticmethod
    def _sig(path: Path):
        try:
            st = path.stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size, st.st_ino)

    def _field(self, v) -> tuple:
        if not isinstance(v, str) or not v:
            return ("", "")
        got = self._memo.get(v) or self._next_memo.get(v)
        if got is None:
            t = _search_text(v)
            got = (t, t.lower())
        self._next_memo[v] = got
        return got

    def _load_sessions(self):
        sig = self._sig(SESSIONS_FILE)
        threads = {}
        for key, e in raw_sessions().items():
            if not isinstance(e, dict):
                continue
            threads[key] = {"title": self._field(e.get("title")),
                            "summary": self._field(e.get("summary")),
                            "kind": e.get("kind") or "thread",
                            "hidden": bool(e.get("hidden")),
                            "project": e.get("project") or "",
                            "updated": float(e.get("updated") or 0),
                            "sid": e.get("session_id") or ""}
        self.threads, self.sessions_sig = threads, sig

    def _load_tasks(self):
        sig = self._sig(TASKS_FILE)
        raw = jsonstore.load(TASKS_FILE, default={}, repair=False) or {}
        rows = raw.values() if isinstance(raw, dict) else raw
        tasks = []
        for t in rows:
            if not isinstance(t, dict) or not t.get("id"):
                continue
            res = t.get("result")
            tasks.append({"id": str(t["id"]),
                          "title": self._field(t.get("title")),
                          "goal": self._field(t.get("goal")),
                          "result": self._field(res.get("text") if isinstance(res, dict) else None),
                          "state": t.get("state") or "", "role": t.get("role") or "",
                          "project": t.get("project") or "",
                          "updated": float(t.get("updated") or t.get("created") or 0)})
        self.tasks, self.tasks_sig = tasks, sig

    def _read_transcript(self, sid: str, wakes=frozenset()):
        """Index what `sid`'s transcript says, from where it was last read.
        `wakes`: its thread's wake-up goals, so a message the harness sent as
        the user (harness_event) is indexed as that, not as the owner's."""
        path = find_transcript(sid)
        rec = self.transcripts.get(sid)
        if path is None:
            self.transcripts.pop(sid, None)
            return
        if rec is None or rec["path"] != path:
            rec = self.transcripts[sid] = {"path": path, "offset": 0, "msgs": []}
        try:
            if path.stat().st_size == rec["offset"]:
                return
            lines, rec["offset"], reset = _complete_lines(path, rec["offset"])
        except OSError:
            return
        if reset:
            rec["msgs"] = []
        for raw in lines:
            # Most of a transcript is tool calls and their output: no text
            # block, no string content, no json.loads.
            if (b'"text"' not in raw and not _STRING_CONTENT.search(raw)
                    and b'"queued_command"' not in raw):
                continue
            try:
                for d in _entries_of((raw,)):
                    msg = d.get("message")
                    if d.get("isMeta") or not isinstance(msg, dict):
                        continue
                    texts = [b for b in _as_shown(d["type"], _block_list(msg.get("content")))
                             if b["type"] == "text"]
                    role = d["type"]
                    if role == "user" and texts:
                        # As load_transcript draws it: a notification, a
                        # wake-up or a resume note is a line, not the owner.
                        ev = harness_event("\n\n".join(b.get("text", "") for b in texts), wakes)
                        if ev is not None:
                            role = ev["kind"]
                    for b in texts:
                        t = _redact(b["text"])
                        if t:
                            rec["msgs"].append((role, d.get("timestamp", ""), t, t.lower()))
                    # (a line of some other shape is skipped, not the rest of the read)
            except Exception:
                continue

    def refresh(self):
        changed = (self._sig(SESSIONS_FILE) != self.sessions_sig
                   or self._sig(TASKS_FILE) != self.tasks_sig)
        if changed:
            # Both stores are re-read through one memo, or a sessions read
            # would forget every task's fields the tasks read left in it.
            self.sessions_sig = self.tasks_sig = None
            self._next_memo = {}
            self._load_sessions()
            self._load_tasks()
            self._memo, self._next_memo = self._next_memo, {}
        live = {t["sid"]: key for key, t in self.threads.items() if t["sid"]}
        for sid in list(self.transcripts):
            if sid not in live:
                del self.transcripts[sid]
        w = _read_wakes()                      # one read for every thread
        goals = (w or {}).get("goals") or {}
        for sid, key in live.items():
            self._read_transcript(sid, goals.get(key, frozenset()))

    def search(self, query: str, limit: int = SEARCH_LIMIT) -> dict:
        if not _terms(query):
            return rank(query, {}, [], {}, limit)
        with self.lock:
            self.refresh()
            return rank(query, self.threads, self.tasks, self.transcripts, limit)


def _terms(query: str) -> list:
    return [w for w in query.lower().split() if w]


def _match(field: tuple, terms: list) -> tuple | None:
    """(score bonus, position of the first term) when every term is in the
    field, else None. The whole query as one phrase scores higher."""
    low = field[1]
    pos = []
    for w in terms:
        i = low.find(w)
        if i < 0:
            return None
        pos.append(i)
    phrase = " ".join(terms)
    i = low.find(phrase)
    return (2 if i >= 0 else 1, i if i >= 0 else min(pos))


def snippet(text: str, at: int, terms: list, context: int = SNIPPET_CONTEXT) -> dict:
    """The words around `at`, on one line, and where each term falls in them
    as [start, end) pairs -- so the page marks matches without ever putting
    the text into HTML unescaped. Short fields come back whole."""
    if text and len(text) != len(text.lower()) and terms:
        # `at` was found in the lowered text, which is not the same length.
        m = re.search(re.escape(terms[0]), text, re.IGNORECASE)
        at = m.start() if m else 0
    start = 0 if len(text) <= 2 * context + 40 else max(0, at - context)
    end = min(len(text), max(at, start) + 2 * context + max((len(w) for w in terms), default=0))
    cut = text[start:end].replace("\n", " ").replace("\r", " ")
    pre, post = ("…" if start > 0 else ""), ("…" if end < len(text) else "")
    s = pre + cut + post
    marks = []
    for w in terms:
        # Found in the text itself, case-insensitively: lowercasing can change
        # a string's length ('İ' is two characters lowered), which would
        # shift every mark after it.
        marks += [[m.start(), m.end()] for m in re.finditer(re.escape(w), s, re.IGNORECASE)]
    marks.sort()
    merged = []
    for a, b in marks:                       # overlapping terms: one mark
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    # As the page counts: JavaScript strings are UTF-16, so an emoji before a
    # match is two of its characters and one of Python's.
    u16 = lambda i: len(s[:i].encode("utf-16-le")) // 2
    merged = [[u16(a), u16(b)] for a, b in merged]
    return {"text": s, "marks": merged}


def rank(query: str, threads: dict, tasks: list, transcripts: dict,
         limit: int = SEARCH_LIMIT) -> dict:
    """The best `limit` hits for `query`, as groups (tasks, threads), the
    group with the best hit first. One hit per thread or task: its best
    field. Within a score, the most recently updated first."""
    q = query.strip()
    terms = _terms(q)
    empty = {"query": q, "groups": [], "total": 0, "truncated": False}
    if not terms:
        return empty
    hits = []
    idq = q.lower()
    by_id = len(terms) == 1 and len(idq) > len("tsk_") and _TASK_ID.fullmatch(idq)
    for t in tasks:
        best = None
        if by_id and t["id"].startswith(idq):
            exact = t["id"] == idq
            best = (SEARCH_WEIGHT["id"] * (2 if exact else 1), "id",
                    {"text": t["id"], "marks": [[0, len(idq)]]})
        else:
            for name in ("title", "goal", "result"):
                m = _match(t[name], terms)
                if m:
                    score = SEARCH_WEIGHT[name] * m[0]
                    if best is None or score > best[0]:
                        best = (score, name, snippet(t[name][0], m[1], terms))
        if best:
            hits.append({"type": "task", "score": best[0], "updated": t["updated"],
                         "id": t["id"], "title": t["title"][0][:200],
                         "state": t["state"], "role": t["role"], "project": t["project"],
                         "field": best[1], "snippet": best[2]})
    for key, th in threads.items():
        best = None
        for name in ("title", "summary"):
            m = _match(th[name], terms)
            if m:
                score = SEARCH_WEIGHT[name] * m[0]
                if best is None or score > best[0]:
                    best = (score, name, snippet(th[name][0], m[1], terms), "", "")
        count = 0
        for role, ts, text, low in (transcripts.get(th["sid"]) or {}).get("msgs", ()):
            m = _match((text, low), terms)
            if not m:
                continue
            count += 1
            score = SEARCH_WEIGHT["message"] * m[0]
            if best is None or score > best[0]:
                best = (score, "message", snippet(text, m[1], terms), role, ts)
        if best:
            hits.append({"type": "thread", "score": best[0], "updated": th["updated"],
                         "key": key, "title": th["title"][0][:200], "kind": th["kind"],
                         "hidden": th["hidden"], "project": th["project"],
                         "session_id": th["sid"], "field": best[1],
                         "snippet": best[2], "role": best[3], "ts": best[4],
                         "messages": count})
    hits.sort(key=lambda h: (-h["score"], -h["updated"]))
    # Each group keeps its best few whatever the other scores: forty tasks
    # titled with the word would otherwise leave no room for the one thread
    # where it was discussed.
    floor = min(SEARCH_GROUP_FLOOR, limit // 2)
    kept, seen = [], set()
    for kind in ("task", "thread"):
        for h in [h for h in hits if h["type"] == kind][:floor]:
            kept.append(h)
            seen.add(id(h))
    kept += [h for h in hits if id(h) not in seen][:max(0, limit - len(kept))]
    kept.sort(key=lambda h: (-h["score"], -h["updated"]))
    groups = []
    for kind, name in (("task", "tasks"), ("thread", "threads")):
        items = [h for h in kept if h["type"] == kind]
        if items:
            groups.append({"kind": name, "items": items,
                           "count": sum(1 for h in hits if h["type"] == kind)})
    groups.sort(key=lambda g: (-g["items"][0]["score"], g["kind"]))
    return {"query": q, "groups": groups, "total": len(hits),
            "truncated": len(hits) > limit}


SEARCH_INDEX = SearchIndex()


def search(query: str, limit: int = SEARCH_LIMIT) -> dict:
    return SEARCH_INDEX.search(query, limit)


def warm_search() -> None:
    """Build the index before the first search wants it (a full read)."""
    try:
        with SEARCH_INDEX.lock:
            SEARCH_INDEX.refresh()
    except Exception:
        pass


def artifacts(key: str) -> list[dict]:
    entry = raw_sessions().get(key) or {}
    out = []
    for rec in entry.get("files", []):
        p = Path(rec.get("path", ""))
        out.append({**rec, "exists": p.is_file(),
                    "size": p.stat().st_size if p.is_file() else 0,
                    "image": p.suffix.lower() in INLINE_IMAGES,
                    "video": p.suffix.lower() in INLINE_VIDEOS,
                    **({"duration": d} if (d := video_duration(p)) else {})})
    return out


#: Durations already read, by path, mtime and size: a thread's files are
#: polled, and a recording does not change.
_DURATIONS: dict = {}


def video_duration(p: Path) -> float | None:
    """A .mp4/.m4v/.mov's length in seconds, from its movie header (moov's
    mvhd atom -- at the start or, as a screen recording has it, after the
    media); None for anything else, or a file it cannot read. Never more
    than a few small reads, whatever the file's size."""
    if p.suffix.lower() not in (".mp4", ".m4v", ".mov"):
        return None
    try:
        st = p.stat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    key = (str(p), st.st_mtime_ns, st.st_size)
    if key in _DURATIONS:
        return _DURATIONS[key]
    out = None
    try:
        with p.open("rb") as fh:
            out = _mvhd_seconds(fh, 0, st.st_size, depth=0)
    except (OSError, ValueError):
        out = None
    if len(_DURATIONS) > 2000:
        _DURATIONS.clear()
    _DURATIONS[key] = out
    return out


def _mvhd_seconds(fh, start: int, end: int, depth: int) -> float | None:
    """The movie header's duration among the atoms from `start` to `end`,
    looking inside moov (one level down) only."""
    pos, seen = start, 0
    while pos + 8 <= end and seen < 4096:
        seen += 1
        fh.seek(pos)
        head = fh.read(8)
        if len(head) < 8:
            return None
        size, kind = int.from_bytes(head[:4], "big"), head[4:8]
        body = pos + 8
        if size == 1:
            big = fh.read(8)
            if len(big) < 8:
                return None
            size, body = int.from_bytes(big, "big"), pos + 16
        elif size == 0:
            size = end - pos
        if size < body - pos or pos + size > end:
            return None
        if kind == b"moov" and depth == 0:
            return _mvhd_seconds(fh, body, pos + size, depth + 1)
        if kind == b"mvhd" and depth == 1:
            fh.seek(body)
            v = fh.read(32)
            if len(v) < 20:
                return None
            if v[0] == 1:
                if len(v) < 32:
                    return None
                scale, dur = int.from_bytes(v[20:24], "big"), int.from_bytes(v[24:32], "big")
            else:
                scale, dur = int.from_bytes(v[12:16], "big"), int.from_bytes(v[16:20], "big")
            if not scale or dur in (0, 0xFFFFFFFF, 0xFFFFFFFFFFFFFFFF):
                return None
            return round(dur / scale, 2)
        pos += size
    return None


def allowed_download(path_str: str) -> Path | None:
    """Only serve files the bot recorded as thread artifacts."""
    for entry in raw_sessions().values():
        for rec in entry.get("files", []):
            if rec.get("path") == path_str:
                p = Path(path_str)
                return p if p.is_file() else None
    return None


# --- the Playground's mocks -------------------------------------------------
# Untrusted code (mocks.py says who publishes them), so served nothing like
# the dashboard: only under /mocks/raw/, only into an iframe whose sandbox is
# allow-scripts alone -- never allow-same-origin, which would hand the mock
# this page's origin, its cookies and its /api -- and every response, the
# page and each asset, under MOCK_CSP. Its `sandbox` directive makes even a
# mock opened on its own (a tab, not the frame) an opaque origin; its
# connect-src 'none' stops fetch, XHR, WebSockets and EventSource outright;
# form-action and the absent allow-top-navigation keep it from posting or
# leaving. And should a request still go out (an <img> pointed at /api/...),
# from_mock() below refuses it before any route runs.

MOCKS = mocks.MockStore(BASE_DIR / "mocks")

#: Where a mock may load from: its own version's directory and nothing else
#: on this server, named in full -- inside a sandboxed (opaque-origin)
#: document WebKit matches 'self' to nothing, and elsewhere 'self' would be
#: the whole dashboard. `{src}` is that directory, under http and https (serve
#: answers https; the server itself sees http).
MOCK_CSP_TEMPLATE = "; ".join([
    "sandbox allow-scripts",
    "default-src 'none'",
    "script-src {src} 'unsafe-inline' 'unsafe-eval' blob:",
    "style-src {src} 'unsafe-inline'",
    "img-src {src} data: blob:",
    "font-src {src} data:",
    "media-src {src} data: blob:",
    "connect-src 'none'",
    "form-action 'none'",
    "frame-src 'none'",
    "worker-src 'none'",
    "manifest-src 'none'",
    "base-uri 'none'",
    "frame-ancestors 'self'",
])
#: A Host header fit to be written into a policy: no spaces, quotes or ';'.
HOST_RE = re.compile(r"^[A-Za-z0-9.-]+(:[0-9]{1,5})?$|^\[[0-9A-Fa-f:.]+\](:[0-9]{1,5})?$")


def mock_csp(host: str, prefix: str) -> str:
    """The policy for a file under `prefix` (/mocks/raw/<cap>/<id>/<v>/),
    asked for at `host`. A host it cannot vouch for gets no source at all:
    the mock's own assets then fail to load, which is the safe way to fail."""
    host = (host or "").strip()
    src = f"http://{host}{prefix} https://{host}{prefix}" if HOST_RE.match(host) else "'none'"
    return MOCK_CSP_TEMPLATE.format(src=src)


#: The policy with no host: what the suite and a reader see as the shape.
MOCK_CSP = mock_csp("", "/")
#: On every /mocks/raw/ response, beside the CSP.
MOCK_HEADERS = {
    "Content-Security-Policy": MOCK_CSP,      # replaced per request by mock_csp()
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), usb=(), payment=()",
    "Cross-Origin-Opener-Policy": "same-origin",
    # A version never changes once published.
    "Cache-Control": "private, max-age=3600",
}
#: The iframe's sandbox: scripts, and nothing else. The page draws exactly
#: this (playFrame), and the suite holds it to it.
MOCK_SANDBOX = "allow-scripts"

MOCK_TYPES = {
    ".html": "text/html; charset=utf-8", ".htm": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8", ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8", ".json": "application/json",
    ".svg": "image/svg+xml", ".png": "image/png", ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg", ".gif": "image/gif", ".webp": "image/webp",
    ".ico": "image/x-icon", ".woff": "font/woff", ".woff2": "font/woff2",
    ".ttf": "font/ttf", ".otf": "font/otf", ".mp4": "video/mp4", ".webm": "video/webm",
    ".mp3": "audio/mpeg", ".wav": "audio/wav", ".txt": "text/plain; charset=utf-8",
    ".stl": "model/stl",
}

#: A model's viewer (a mock of kind "model", models.py): these names under a
#: model version's /mocks/raw/ directory are the viewer's own files, from this
#: checkout -- the same sandbox, CSP and cap as a page mock's files, so the
#: viewer loads three.js from its own directory and nothing else. Its parts
#: (<name>.stl) come from the store; the page fetches them and posts them into
#: the frame, which can fetch nothing.
MODEL_ASSETS = {
    "index.html": CODE_DIR / "assets" / "model" / "index.html",
    "viewer.js": CODE_DIR / "assets" / "model" / "viewer.js",
    "viewer.css": CODE_DIR / "assets" / "model" / "viewer.css",
    "three.min.js": CODE_DIR / "assets" / "three" / "three.min.js",
    "STLLoader.js": CODE_DIR / "assets" / "three" / "STLLoader.js",
    "OrbitControls.js": CODE_DIR / "assets" / "three" / "OrbitControls.js",
}


def mock_file(mid: str, v: int, rel: str) -> Path | None:
    """The file /mocks/raw/<cap>/<mid>/<v>/<rel> serves: the viewer's own
    for a model version, else the stored file (MockStore.file_path)."""
    ver = MOCKS.version(mid, v)
    if ver is None:
        return None
    if ver.get("kind") == "model":
        if rel in MODEL_ASSETS:
            return MODEL_ASSETS[rel]
        if rel.lower().endswith(".stl"):
            return MOCKS.file_path(mid, v, rel)
        return None
    return MOCKS.file_path(mid, v, rel)


#: What a mock's path carries in place of a login: the frame's own requests
#: come from an opaque origin, so a SameSite cookie never goes with them.
#: Good for one version's files and nothing else.
MOCK_KEY = (hashlib.sha256(b"silkworm-mocks\0" + TOKEN.encode()).digest() if TOKEN
            else secrets.token_bytes(32))


def mock_cap(mid: str, v) -> str:
    return hmac.new(MOCK_KEY, f"{mid}/{v}".encode(), hashlib.sha256).hexdigest()[:32]


def mock_url(mid: str, v, rel: str = "index.html") -> str:
    return f"/mocks/raw/{mock_cap(mid, v)}/{mid}/{v}/{rel}"


def parse_mock_path(path: str):
    """/mocks/raw/<cap>/<id>/<v>/<rel> as (id, v, rel) when its cap is good."""
    parts = path.split("/", 6)
    if len(parts) < 6 or parts[:3] != ["", "mocks", "raw"]:
        return None
    cap, mid, v = parts[3], parts[4], parts[5]
    rel = parts[6] if len(parts) > 6 else ""
    if not mocks.ID_RE.match(mid) or not re.fullmatch(r"[0-9]{1,6}", v):
        return None
    if not hmac.compare_digest(cap, mock_cap(mid, int(v))):
        return None
    # "my photo.png" is asked for as my%20photo.png. Decoded before
    # file_path's checks, which are what keep it inside the version.
    return mid, int(v), unquote(rel) or "index.html"


# --- a model as a Bambu Studio project (threemf.py) -------------------------
# "Open in Bambu Studio" hands Studio a link to the model's .3mf:
# bambustudioopen://<that URL, encoded>. Studio fetches it itself, with no
# cookie of this dashboard's, so like a mock's files the path carries its own
# key -- good for one version's .3mf and nothing else -- and serve's
# owner check (tailnet_refusal) still applies first. Studio sends it from the
# owner's device, so through serve it is the owner's request.

#: (mid, v, title, bed) -> (bytes, report, title), the newest few: a .3mf is made on demand
#: from the stored parts, and Studio and a download may each ask once.
_THREEMF_CACHE: dict = {}
THREEMF_CACHE_MAX = 4
_THREEMF_LOCK = threading.Lock()


def studio_cap(mid: str, v) -> str:
    return hmac.new(MOCK_KEY, f"3mf\0{mid}/{v}".encode(), hashlib.sha256).hexdigest()[:32]


def studio_url(mid: str, v, title: str = "") -> str:
    """Where a model version's .3mf is served. Ends in <title>.3mf: Studio
    names the downloaded file after the URL's last part, and refuses
    anything not .3mf."""
    return f"/models/3mf/{studio_cap(mid, v)}/{mid}/{v}/{threemf.file_name(title or mid)}"


def parse_studio_path(path: str):
    """/models/3mf/<cap>/<id>/<v>/<name>.3mf as (id, v) when its cap is good."""
    parts = path.split("/")
    if len(parts) != 7 or parts[:3] != ["", "models", "3mf"] or not parts[6].lower().endswith(".3mf"):
        return None
    cap, mid, v = parts[3], parts[4], parts[5]
    if not mocks.ID_RE.match(mid) or not re.fullmatch(r"[0-9]{1,6}", v):
        return None
    if not hmac.compare_digest(cap, studio_cap(mid, int(v))):
        return None
    return mid, int(v)


def model_3mf(mid: str, v: int):
    """(bytes, report, title) of a model version's .3mf, or None if it isn't
    a stored model version. Laid out for the bed of the printer Bambu Studio
    has selected on this machine, if it has run here (threemf.bambu_printer)."""
    ver = MOCKS.version(mid, v)
    if not ver or ver.get("kind") != "model":
        return None
    rec = MOCKS.get(mid) or {}
    title = rec.get("title") or mid
    bed = (threemf.bambu_printer() or {}).get("bed")
    key = (mid, v, title, bed)       # another printer selected, a respelt title: made again
    with _THREEMF_LOCK:
        hit = _THREEMF_CACHE.get(key)
    if hit:
        return hit
    data, rep = threemf.from_version(MOCKS.version_dir(mid, v), ver.get("parts") or [], title, bed=bed)
    out = (data, rep, title)
    with _THREEMF_LOCK:
        _THREEMF_CACHE[key] = out
        while len(_THREEMF_CACHE) > THREEMF_CACHE_MAX:
            _THREEMF_CACHE.pop(next(iter(_THREEMF_CACHE)))
    return out


def from_mock(headers, path: str) -> str:
    """Why a request looks like a mock's, on a route that is not a mock's
    file -- or "". A sandboxed frame is an opaque origin: its requests say
    `Origin: null`, and arrive cross-site. The dashboard's own never do, and
    a person's link from elsewhere is a cross-site *document* (a tab or the
    page), which this lets through."""
    if path.startswith("/mocks/raw/"):
        return ""
    if (headers.get("Origin") or "").strip().lower() == "null":
        return "Refused: a request from a sandboxed page (a mock)."
    site = (headers.get("Sec-Fetch-Site") or "").strip().lower()
    dest = (headers.get("Sec-Fetch-Dest") or "").strip().lower()
    if site == "cross-site" and dest not in ("", "document"):
        return f"Refused: a cross-site {dest} request (a mock's, or another page's)."
    return ""


def mocks_listing(project: str | None = None) -> dict:
    """/api/mocks: every mock, newest first, with the URL of each version."""
    try:
        data = MOCKS.load(repair=False)
    except jsonstore.CorruptStore as e:
        return {"ok": False, "error": f"the mocks store cannot be read: {e}", "mocks": []}
    out = []
    for rec in mocks.listing(data, project):
        vs = []
        for v in rec.get("versions") or []:
            v = dict(v, url=mock_url(rec["id"], v.get("v"), v.get("entry") or "index.html"),
                     kind=v.get("kind") or "page")
            if v["kind"] == "model":
                # Each part's STL: what the page fetches and hands the frame.
                v["parts"] = [dict(p, url=mock_url(rec["id"], v["v"], p.get("file") or ""))
                              for p in v.get("parts") or [] if isinstance(p, dict)]
                # Its parts as one .3mf: "Open in Bambu Studio" (threemf.py).
                v["studio"] = studio_url(rec["id"], v["v"], rec.get("title") or "")
            vs.append(v)
        out.append({k: rec.get(k) for k in ("id", "title", "project", "created", "updated",
                                            "task", "thread")}
                   | {"kind": rec.get("kind") or "page"}
                   | {"versions": vs, "comments": rec.get("comments") or []})
    projects = sorted({r.get("project") or "" for r in data.values() if isinstance(r, dict)})
    return {"ok": True, "mocks": out, "projects": projects, "sandbox": MOCK_SANDBOX}


#: Files a click opens in the Playground's 3D viewer (POST /api/models)
#: rather than downloading.
MODEL_FILES = (".scad", ".stl")

#: Images the page draws itself -- a thumbnail on the message, the viewer.
#: Only these are ever served inline: anything else (an .html, an .svg, which
#: could run script as this page) is only ever a download.
INLINE_IMAGES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                 ".gif": "image/gif", ".webp": "image/webp", ".heic": "image/heic"}

#: Videos the page plays itself, in a <video> player. Served inline with
#: their own type, never sniffed, and in byte ranges (206) -- iPhone Safari
#: will not play a video whose server cannot answer a Range request.
INLINE_VIDEOS = {".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime",
                 ".webm": "video/webm"}

#: The most one ranged answer sends; a player asks again for the rest.
RANGE_CHUNK = 8 * 1024 * 1024


def byte_range(header: str, size: int):
    """The one byte range `header` (a Range request header) asks of a file
    of `size` bytes, as (first, last) inclusive and capped at RANGE_CHUNK;
    None to send the whole file (no header, not bytes, malformed, or several
    ranges -- all allowed to be ignored); "unsatisfiable" for a 416."""
    header = (header or "").strip()
    if not header:
        return None
    unit, _, spec = header.partition("=")
    if unit.strip().lower() != "bytes" or "," in spec:
        return None
    # ASCII digits only (str.isdigit takes "²", which int() refuses), and few
    # enough of them: a number past any file's size is malformed here, ignored.
    m = re.fullmatch(r"\s*([0-9]{0,18})\s*-\s*([0-9]{0,18})\s*", spec)
    if not m:
        return None
    first, last = m.groups()
    if not first:                       # bytes=-N: the last N bytes
        if not last:
            return None
        n = int(last)
        if n == 0 or size == 0:
            return "unsatisfiable"
        start, end = max(0, size - n), size - 1
    else:
        start = int(first)
        if last and int(last) < start:
            return None                 # invalid: ignored, the whole file
        if start >= size:
            return "unsatisfiable"
        end = min(int(last), size - 1) if last else size - 1
    return start, min(end, start + RANGE_CHUNK - 1)

#: Thumbnails, made once per file (and again if it changes) with macOS's sips.
THUMB_DIR = Path(os.environ.get("TMPDIR", "/tmp")) / "silkworm-thumbs"
THUMB_PX = 320
THUMB_MIN_BYTES = 96 * 1024


#: What makes a video's still (Quick Look); a test points it elsewhere.
QLMANAGE = "/usr/bin/qlmanage"


#: Stills made at once: a drawer of a dozen videos asks for a dozen together.
POSTER_SLOTS = threading.BoundedSemaphore(2)


def video_poster(p: Path) -> bytes | None:
    """A still of video `p` for its player's poster, made once per file (and
    again if it changes) with macOS's Quick Look; None when it cannot -- and
    that remembered too (a .none beside it), so it is not tried on every load."""
    try:
        st = p.stat()
    except OSError:
        return None
    tag = hashlib.sha1(f"{p}|{st.st_mtime_ns}|{st.st_size}".encode()).hexdigest()[:20]
    out, none = THUMB_DIR / f"{tag}.png", THUMB_DIR / f"{tag}.none"
    if not out.is_file() and not none.exists():
        with POSTER_SLOTS:
            if not out.is_file() and not none.exists():     # made meanwhile, by another request
                tmp = THUMB_DIR / f"{tag}.{os.getpid()}.{threading.get_ident()}"
                try:
                    tmp.mkdir(parents=True, exist_ok=True)
                    subprocess.run([QLMANAGE, "-t", "-s", str(THUMB_PX), "-o", str(tmp), str(p)],
                                   capture_output=True, timeout=30)
                    made = tmp / (p.name + ".png")
                    if made.is_file() and made.stat().st_size:
                        os.replace(made, out)
                    else:
                        none.touch()
                except (OSError, subprocess.SubprocessError):
                    pass
                finally:
                    shutil.rmtree(tmp, ignore_errors=True)
    try:
        return out.read_bytes() if out.is_file() else None
    except OSError:
        return None


def thumbnail(p: Path) -> tuple[bytes, str]:
    """A small JPEG of image `p` -- a screenshot is megabytes, and a thread's
    drawer shows dozens. When sips cannot make one, the image itself."""
    st = p.stat()
    if st.st_size < THUMB_MIN_BYTES:          # small already: no smaller (or upscaled) copy
        return p.read_bytes(), INLINE_IMAGES.get(p.suffix.lower(), "application/octet-stream")
    tag = hashlib.sha1(f"{p}|{st.st_mtime_ns}|{st.st_size}".encode()).hexdigest()[:20]
    out = THUMB_DIR / f"{tag}.jpg"
    if not out.is_file():
        tmp = out.with_suffix(f".{os.getpid()}.{threading.get_ident()}.jpg")
        try:
            THUMB_DIR.mkdir(parents=True, exist_ok=True)
            r = subprocess.run(["/usr/bin/sips", "-Z", str(THUMB_PX), "-s", "format", "jpeg",
                                "-s", "formatOptions", "70", str(p), "--out", str(tmp)],
                               capture_output=True, timeout=20)
            if r.returncode == 0 and tmp.is_file():
                os.replace(tmp, out)
            else:
                tmp.unlink(missing_ok=True)
        except (OSError, subprocess.SubprocessError):
            pass
        finally:
            tmp.unlink(missing_ok=True)
    if out.is_file():
        return out.read_bytes(), "image/jpeg"
    return p.read_bytes(), INLINE_IMAGES.get(p.suffix.lower(), "application/octet-stream")


# --- trader -------------------------------------------------------------------
# The Trader view's one read. Trader owns the facts, the dashboard owns the
# pixels: trader's scripts/trader_status.py prints one JSON document
# ({"v": 1, "generated_at", "verdict", "sections", ...}) and this only runs it
# and hands the result on -- it never parses a trader file itself, and there
# is no route here that asks trader to do anything.

#: The project whose scope cwd holds the trader checkout.
TRADER_SLUG = "trader"
TRADER_SCRIPT = "scripts/trader_status.py"
#: How long one run may take before it is called failed.
TRADER_TIMEOUT_S = 20
#: How long an answer (good or failed) is served before the script runs again.
#: A little under the page's 60s poll, so each poll gets a fresh run rather than
#: one cached a second ago and the data on screen is never two minutes old.
TRADER_TTL_S = 55

_trader_lock = threading.Lock()
_trader_cache = {"at": None, "answer": None, "good": None, "good_at": None}


def trader_cwd() -> str:
    """The trader project's folder, from projects.json (read-only: this is
    the bot's file, so nothing here repairs or rewrites it)."""
    try:
        data = jsonstore.load(BASE_DIR / "projects.json", default={}, repair=False) or {}
        scope = data[TRADER_SLUG]["scope"]
        cwd = scope.get("cwd") if isinstance(scope, dict) else ""
        return cwd if isinstance(cwd, str) else ""
    except Exception:                     # missing, unreadable or oddly shaped
        return ""


def run_trader_status(cwd: str, timeout: float = TRADER_TIMEOUT_S) -> tuple:
    """Run trader's status script once: (document, "") or (None, why not)."""
    if not cwd:
        return None, f"no {TRADER_SLUG!r} project with a folder in projects.json"
    root = Path(cwd)
    if not (root / TRADER_SCRIPT).is_file():
        return None, f"{TRADER_SCRIPT} is not in {cwd} yet"
    py = root / ".venv" / "bin" / "python3"
    if not py.exists():
        return None, f"no .venv/bin/python3 in {cwd}"
    try:
        # Its own process group: on a timeout the whole group is killed, so a
        # child it started (plutil, netstat) cannot keep the pipe -- and this
        # request -- open past the limit.
        # No flag: JSON is all it prints (trader 8d47517 refuses --json).
        p = subprocess.Popen([str(py), TRADER_SCRIPT], cwd=str(root),
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, errors="replace",
                             start_new_session=True)
    except OSError as e:
        return None, f"could not run {TRADER_SCRIPT}: {e}"
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, 9)
        except OSError:
            p.kill()
        try:
            p.communicate(timeout=5)
        except Exception:
            pass
        return None, f"{TRADER_SCRIPT} timed out after {timeout:g}s"
    if p.returncode != 0:
        tail = (err or "").strip().splitlines()
        return None, (f"{TRADER_SCRIPT} exited {p.returncode}"
                      + (f": {tail[-1][:200]}" if tail else ""))
    try:
        doc = json.loads(out)
    except ValueError:
        return None, f"{TRADER_SCRIPT} did not print JSON"
    if not isinstance(doc, dict) or doc.get("v") != 1 or not isinstance(doc.get("sections"), dict):
        return None, f"{TRADER_SCRIPT} printed a document this page cannot read (v={doc.get('v') if isinstance(doc, dict) else None!r})"
    return doc, ""


def trader_status(run=None, clock=time.time) -> dict:
    """/api/trader's answer, run at most once per TRADER_TTL_S. A failure is
    cached the same as a success (a broken script is not re-run on every
    poll) and carries the last good document and when it was fetched, so the
    page always has something to show beside why."""
    with _trader_lock:                    # concurrent polls wait for one run
        now = clock()
        at = _trader_cache["at"]
        if at is not None and 0 <= now - at < TRADER_TTL_S:
            return _trader_cache["answer"]
        doc, why = (run or run_trader_status)(trader_cwd())
        if doc is not None:
            _trader_cache.update(good=doc, good_at=now)
            answer = {"ok": True, "doc": doc, "fetched_at": now}
        else:
            answer = {"ok": False, "error": why, "fetched_at": now,
                      "last_good": _trader_cache["good"], "last_good_at": _trader_cache["good_at"]}
        _trader_cache.update(at=now, answer=answer)
        return answer


# --- HTTP -----------------------------------------------------------------------

#: /api/tasks actions that only read. Only these answer 304: an action that
#: does something must always do it, whatever the page last saw.
READ_TASK_ACTIONS = frozenset({"list", "attention", "counts", "board", "overview",
                               "task", "unmerged", "holding", "roles", "watching",
                               "inbox", "project", "page", "spend"})

#: The largest POST taken: a message's attached files travel in it as base64
#: (webthread.MAX_FILE_BYTES each, about 4/3 larger encoded).
MAX_POST_BYTES = 60 * 1024 * 1024

#: Below this a body goes as it is; gzip would only add its header.
GZIP_MIN = 1024


def etag_for(data) -> str:
    """A strong validator for a JSON answer: the hash of how it serialises."""
    raw = json.dumps(data, sort_keys=True, separators=(",", ":")).encode()
    return '"' + hashlib.sha1(raw).hexdigest()[:24] + '"'


def sessions_tag(data: dict) -> str:
    """/api/sessions' validator, leaving out each running turn's age and
    silence. They move every second, so with them in no poll during a turn
    would ever match; the page adds the time since its last full answer instead. Crossing into
    `stalled` changes the answer on its own."""
    steady = dict(data, sessions=[
        dict(x, turn=dict(x["turn"], age_s=None, silent_s=None)) if x.get("turn") else x
        for x in data.get("sessions") or []])
    return etag_for(steady)


def make_server(bind: str, port: int, handler=None) -> ThreadingHTTPServer:
    """A server on VIZ_BIND. ThreadingHTTPServer is IPv4-only, so an IPv6
    address (``::1``, ``::``, a LAN v6 address) would fail at startup with
    gaierror; any bind containing ':' gets an AF_INET6 server instead. For
    the ``::`` wildcard, IPV6_V6ONLY is cleared so it also answers IPv4 --
    ``silkworm`` probes a wildcard bind on 127.0.0.1, and on Linux the
    default would leave that refused.

    HTTPServer.server_bind also reverse-resolves the bind address with
    getfqdn, only to fill server_name (read by CGI, which this is not); on
    a machine whose resolver stalls that took 35s, so it is skipped."""
    v6 = ":" in bind

    class Server(ThreadingHTTPServer):
        address_family = socket.AF_INET6 if v6 else socket.AF_INET

        def server_bind(self):
            if bind == "::":
                self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            socketserver.TCPServer.server_bind(self)
            self.server_name, self.server_port = bind, self.server_address[1]

    return Server((bind, port), handler or Handler)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None) -> None:
        # The page is usually read through an SSH tunnel: JSON shrinks four or
        # five times, which is most of what a poll costs there.
        if (len(body) >= GZIP_MIN and ctype.startswith(("application/json", "text/"))
                and "gzip" in self.headers.get("Accept-Encoding", "")):
            body = gzip.compress(body, 5)
            extra = {**(extra or {}), "Content-Encoding": "gzip", "Vary": "Accept-Encoding"}
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        # On everything, so any read the page makes can notice a deploy.
        self.send_header("X-Silkworm-Build", BUILD)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_video(self, p: Path, ctype: str) -> None:
        """Video `p`, inline as `ctype`: the whole of it, or the byte range
        asked for (206), or 416 for a range past its end. Streamed from disk,
        never read whole -- a screen recording is hundreds of megabytes."""
        try:
            st = p.stat()
        except OSError:                 # pruned since it was looked up
            self._send(404, b"not an artifact", "text/plain")
            return
        size = st.st_size
        tag = '"' + hashlib.sha1(f"{p}|{st.st_mtime_ns}|{size}".encode()).hexdigest()[:20] + '"'
        common = {"Accept-Ranges": "bytes", "Content-Disposition": "inline",
                  "X-Content-Type-Options": "nosniff", "ETag": tag,
                  "Cache-Control": "private, max-age=86400"}
        want = self.headers.get("Range", "")
        held = self.headers.get("If-Range", "").strip()
        if held and held != tag:
            want = ""                   # changed since the player's first part: all of it
        rng = byte_range(want, size)
        if rng == "unsatisfiable":
            self._send(416, b"", ctype, {**common, "Content-Range": f"bytes */{size}"})
            return
        start, end = rng if rng else (0, size - 1)
        self.send_response(206 if rng else 200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(max(0, end - start + 1)))
        self.send_header("X-Silkworm-Build", BUILD)
        if rng:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        for k, v in common.items():
            self.send_header(k, v)
        self.end_headers()
        if self.command == "HEAD":
            return
        self._stream(p, start, end - start + 1)

    def _stream(self, p: Path, start: int, length: int) -> None:
        """`length` bytes of `p` from `start`, a chunk at a time, after the
        headers. A reader that goes (a player seeking elsewhere aborts its
        last request) or a file gone meanwhile ends it quietly: the headers
        are out, so all that is left to do is stop."""
        try:
            with p.open("rb") as fh:
                fh.seek(start)
                while length > 0:
                    chunk = fh.read(min(256 * 1024, length))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    length -= len(chunk)
        except OSError:
            self.close_connection = True

    def _send_download(self, p: Path) -> None:
        """`p` as a download, never sniffed, streamed (a recording would
        otherwise be read whole into memory for every click on Download)."""
        try:
            size = p.stat().st_size
        except OSError:
            self._send(404, b"not an artifact", "text/plain")
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(size))
        self.send_header("X-Silkworm-Build", BUILD)
        self.send_header("Content-Disposition", f'attachment; filename="{p.name}"')
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self._stream(p, 0, size)

    def _json(self, data, tag: str | None = None) -> None:
        """Send `data`; with `tag`, as a conditional answer -- 304 and no body
        when the page already holds this exact answer (If-None-Match)."""
        if tag is None:
            self._send(200, json.dumps(data).encode(), "application/json")
            return
        held = {t.strip() for t in self.headers.get("If-None-Match", "").split(",")}
        if tag in held:
            self.send_response(304)
            self.send_header("ETag", tag)
            self.send_header("Cache-Control", "no-cache")
            self.send_header("X-Silkworm-Build", BUILD)
            self.end_headers()
            return
        self._send(200, json.dumps(data).encode(), "application/json",
                   {"ETag": tag, "Cache-Control": "no-cache"})

    def _cached(self, data) -> None:
        self._json(data, etag_for(data))

    def _authed(self, url) -> bool:
        """Proxied (tailscale serve) requests must be VIZ_TAILSCALE_LOGIN;
        then loopback needs no token, and anything else must present one.

        Accepts ?token= once and hands back a cookie, so a bookmarked URL
        works without the secret sitting in the address bar afterwards.
        """
        refusal = tailnet_refusal(self.headers)
        if refusal:
            self._send(403, (refusal + "\n").encode(), "text/plain; charset=utf-8")
            return False
        if LOOPBACK:
            return True
        supplied = (self.headers.get("X-Silkworm-Token", "")
                    or parse_qs(url.query).get("token", [""])[0]
                    or self._cookie_token())
        if secrets.compare_digest(supplied, TOKEN):
            return True
        self._send(401, b"unauthorized", "text/plain")
        return False

    def _talk_report(self, payload: dict) -> dict:
        import voice
        if proxied(self.headers):
            owner, why = self._owner()
            if not owner:
                log_owner_refusal(why)
                return {"ok": False, "error": "only the owner's phone can save a report"}
        report = voice.clean_talk_report(payload.get("report") if isinstance(payload, dict) else None)
        if not report:
            return {"ok": False, "error": "not a Talk report"}
        path = TALK_REPORTS
        try:
            if path.exists() and path.stat().st_size > TALK_REPORTS_MAX:
                return {"ok": False, "error": "the report log is full; clear logs/talk-reports.jsonl"}
            path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps({"saved": datetime.now().astimezone().isoformat(timespec="seconds"),
                               "report": report})
            with open(path, "a") as f:
                f.write(line + "\n")
        except OSError as e:
            return {"ok": False, "error": f"couldn't save it: {e}"}
        return {"ok": True}

    def _relay_talk(self, body: dict) -> None:
        """Stream the bot's /voice answer to the page line by line. The page
        hanging up (barge-in, the call ended) closes the bot's connection
        too, which stops the turn. Every answer ends with a "done" line, ours
        if the bot never said one."""
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("X-Silkworm-Build", BUILD)
        self.end_headers()
        self.close_connection = True
        done = False
        lines = bot_stream("/voice", body)
        try:
            for line in lines:
                if b'"stage": "done"' in line or b'"stage":"done"' in line:
                    done = True
                self.wfile.write(line)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            return                     # the page hung up: closing `lines` hangs up on the bot
        except OSError as e:
            if not done:
                err = "bot is offline" if isinstance(e, ConnectionRefusedError) else f"lost the bot: {e}"
                try:
                    self.wfile.write(talk_line({"stage": "done", "error": err, "timings": {}}))
                except OSError:
                    pass
            return
        finally:
            lines.close()
        if not done:
            try:
                self.wfile.write(talk_line({"stage": "done", "error": "the bot stopped answering",
                                            "timings": {}}))
            except OSError:
                pass

    def _owner(self) -> tuple:
        """(owner, "") when this request is verifiably the owner's -- through
        serve, as VIZ_TAILSCALE_LOGIN, past the cross-site checks, from
        another tailnet device, on a connection tailscaled opened -- else
        (None, why not). See dashowner.verify."""
        try:
            raw = self.headers.get("Tailscale-User-Login") or ""
            server = self.connection.getsockname()[:2]
            return dashowner.verify(
                self.headers, tuple(self.client_address[:2]), tuple(server),
                allowed=tailscale_login(), forged=cross_site_refusal(self.headers),
                proxied=proxied(self.headers),
                login=_decode_login(raw) if raw.strip() else "", probe=OWNER_PROBE)
        except Exception as e:
            # Not knowing is not yours: the message still goes, with no grant.
            return None, f"could not check: {e!r}"

    def _cookie_token(self) -> str:
        raw = self.headers.get("Cookie", "")
        for part in raw.split(";"):
            name, _, value = part.strip().partition("=")
            if name == "silkworm_token":
                return value
        return ""

    def _refused_mock(self, url) -> bool:
        """True (and refused) if this request is a mock's reaching past its
        own files -- see from_mock. Before any route, and before the gate."""
        why = from_mock(self.headers, url.path)
        if why:
            self._send(403, (why + "\n").encode(), "text/plain; charset=utf-8")
            return True
        return False

    def _serve_3mf(self, url) -> None:
        """A model version's .3mf (threemf.py), for Bambu Studio to open: its
        path's cap stands in for the token, as a mock file's does -- Studio
        fetches it with no cookie -- and serve's owner check applies first.
        Always a download (attachment), never anything a browser runs."""
        plain = {"X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
                 "Cache-Control": "private, max-age=3600"}
        refusal = tailnet_refusal(self.headers) or from_mock(self.headers, url.path)
        if refusal:
            self._send(403, (refusal + "\n").encode(), "text/plain; charset=utf-8", plain)
            return
        got = parse_studio_path(url.path)
        try:
            made = model_3mf(*got) if got else None
        except threemf.Refused as e:
            self._send(422, f"no .3mf: {e}\n".encode(), "text/plain; charset=utf-8", plain)
            return
        except OSError:
            made = None
        if made is None:
            self._send(404, b"no such model", "text/plain; charset=utf-8", plain)
            return
        data, _rep, title = made
        name = threemf.file_name(title)
        self.send_response(200)
        self.send_header("Content-Type", "model/3mf")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Disposition", f'attachment; filename="{name}"')
        self.send_header("X-Silkworm-Build", BUILD)
        for k, val in plain.items():
            self.send_header(k, val)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _serve_mock(self, url) -> None:
        """A file of a published mock, under MOCK_HEADERS -- the only way any
        of a mock's bytes leave this server. Its path's cap stands in for the
        token (see MOCK_KEY); serve's owner check still applies first."""
        refusal = tailnet_refusal(self.headers)
        if refusal:
            self._send(403, (refusal + "\n").encode(), "text/plain; charset=utf-8", MOCK_HEADERS)
            return
        got = parse_mock_path(url.path)
        p = mock_file(*got) if got else None
        if p is None:
            self._send(404, b"no such mock file", "text/plain; charset=utf-8", MOCK_HEADERS)
            return
        try:
            size = p.stat().st_size
        except OSError:
            self._send(404, b"no such mock file", "text/plain; charset=utf-8", MOCK_HEADERS)
            return
        self.send_response(200)
        self.send_header("Content-Type", MOCK_TYPES.get(p.suffix.lower(), "application/octet-stream"))
        self.send_header("Content-Length", str(size))
        self.send_header("X-Silkworm-Build", BUILD)
        mid, v, _ = got
        prefix = f"/mocks/raw/{mock_cap(mid, v)}/{mid}/{v}/"
        host = self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or ""
        for k, val in dict(MOCK_HEADERS, **{"Content-Security-Policy": mock_csp(host, prefix)}).items():
            self.send_header(k, val)
        self.end_headers()
        if self.command != "HEAD":
            self._stream(p, 0, size)

    def do_GET(self):
        url = urlparse(self.path)
        if url.path.startswith(("/mocks/raw/", "/models/3mf/")):   # keyed paths, their own gates
            (self._serve_3mf if url.path.startswith("/models/3mf/") else self._serve_mock)(url)
            return
        if not self._authed(url):
            return
        if self._refused_mock(url):
            return
        qs = parse_qs(url.query)
        if url.path == "/":
            cookie = {}
            if not LOOPBACK and qs.get("token", [""])[0] == TOKEN:
                cookie["Set-Cookie"] = (f"silkworm_token={TOKEN}; Path=/; "
                                        "HttpOnly; SameSite=Strict; Max-Age=31536000")
            # Revalidated on every load (no-cache), against an ETag that is
            # the build: a deploy is a 200 with the new page, anything else a
            # 304. Not with ?token=, whose answer must carry its cookie.
            tag = f'"{BUILD}"'
            held = {t.strip() for t in self.headers.get("If-None-Match", "").split(",")}
            if tag in held and not cookie:
                self.send_response(304)
                self.send_header("ETag", tag)
                self.send_header("Cache-Control", "no-cache")
                self.send_header("X-Silkworm-Build", BUILD)
                self.end_headers()
                return
            cookie.update({"ETag": tag, "Cache-Control": "no-cache"})
            self._send(200, PAGE_BYTES, "text/html; charset=utf-8", cookie)
        elif url.path in ("/favicon.svg", "/favicon.ico"):
            # Both paths: the link tag asks for the svg, but browsers request
            # /favicon.ico on their own and a 404 for it is noise in the log.
            if FAVICON:
                self._send(200, FAVICON, "image/svg+xml",
                           {"Cache-Control": "public, max-age=86400"})
            else:
                self._send(404, b"no icon", "text/plain")
        elif url.path in ICONS:
            if url.path in ICON_BYTES:
                self._send(200, ICON_BYTES[url.path], "image/png",
                           {"Cache-Control": "public, max-age=86400"})
            else:
                self._send(404, b"no icon", "text/plain")
        elif url.path == "/manifest.webmanifest":
            self._send(200, MANIFEST, "application/manifest+json",
                       {"Cache-Control": "no-cache"})
        elif url.path == "/sw.js":
            # no-cache: an updated worker must reach the phone on its next load.
            self._send(200, SERVICE_WORKER, "text/javascript; charset=utf-8",
                       {"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})
        elif url.path == "/api/build":
            # What the page asks when it comes back to the screen: is the code
            # I am running still the code being served?
            self._send(200, json.dumps({"build": BUILD,
                                        "revision": VIZ_REVISION.get("sha") or "",
                                        "dirty": bool(VIZ_REVISION.get("dirty"))}).encode(),
                       "application/json", {"Cache-Control": "no-store"})
        elif url.path == "/api/sessions":
            data = load_sessions()
            self._json(data, sessions_tag(data))
        elif url.path == "/api/session":
            num = lambda name: (int(qs[name][0]) if qs.get(name, [""])[0].isdigit() else None)
            cursor, tail = num("from"), num("tail")
            key = qs.get("key", [""])[0]
            if num("before") is not None:
                # Earlier history, for a thread the page is scrolled to the top of.
                self._cached(load_transcript(qs.get("id", [""])[0], thread=key or None,
                                             before=num("before"),
                                             limit=min(num("limit") or TRANSCRIPT_PAGE, 2000)))
            elif key:
                self._cached(load_thread(key, qs.get("id", [""])[0], cursor or 0,
                                         tail=min(tail, 5000) if tail else None))
            else:
                self._cached(load_transcript(qs.get("id", [""])[0], cursor,
                                             tail=min(tail, 5000) if tail else None))
        elif url.path == "/api/stats":
            self._cached(cached_stats())
        elif url.path == "/api/trader":
            # Read-only, and GET only: there is deliberately no POST /api/trader.
            self._cached(trader_status())
        elif url.path == "/api/trader/research":
            # The Research tab: trader's research catalog, read only (GET only).
            if "entry" in qs:
                self._cached(trader_research.entry(trader_cwd(), qs["entry"][0], time.time))
            else:
                self._cached(trader_research.library(trader_cwd(), time.time))
        elif url.path == "/api/trader/companies":
            # The Companies tab: trader's company profiles, read only (GET only).
            if "ticker" in qs:
                self._cached(trader_companies.company(trader_cwd(), qs["ticker"][0], time.time))
            else:
                self._cached(trader_companies.index(trader_cwd(), time.time))
        elif url.path == "/api/trader/settings":
            # The Settings card: set / not set, when, a masked contact -- never
            # a value (trader_settings.status). Saving is POST only, below.
            # The masked contact goes to the owner alone; anyone else on the
            # token -- an agent's curl on loopback -- learns set / not set.
            self._json(trader_settings.status(trader_cwd(), hint=bool(self._owner()[0])))
        elif url.path == "/api/trader/report":
            self._cached(trader_research.report(trader_cwd(), qs.get("name", [""])[0]))
        elif url.path == "/api/trader/asset":
            got = trader_research.asset(trader_cwd(), qs.get("name", [""])[0], qs.get("path", [""])[0])
            if not got:
                self._send(404, b"not a picture a study doc shows", "text/plain")
                return
            self._send(200, got[0], got[1], {"Cache-Control": "private, max-age=300",
                                             "X-Content-Type-Options": "nosniff"})
        elif url.path == "/api/search":
            self._json(search(qs.get("q", [""])[0]))
        elif url.path == "/api/mocks":
            # Read here, not through the bot: the Playground opens with it down.
            self._cached(mocks_listing(qs["project"][0] if "project" in qs else None))
        elif url.path == "/api/artifacts":
            self._cached(artifacts(qs.get("key", [""])[0]))
        elif url.path == "/download":
            p = allowed_download(qs.get("path", [""])[0])
            if not p:
                self._send(404, b"not an artifact", "text/plain")
                return
            image = INLINE_IMAGES.get(p.suffix.lower())
            video = INLINE_VIDEOS.get(p.suffix.lower())
            if qs.get("inline") and video:
                self._send_video(p, video)
                return
            if qs.get("inline") and image:
                self._send(200, p.read_bytes(), image, {
                    "Content-Disposition": "inline", "X-Content-Type-Options": "nosniff",
                    "Cache-Control": "private, max-age=86400"})
                return
            self._send_download(p)
        elif TALK_AUDIO_RE.fullmatch(url.path):
            # A clip of what Silkworm says (or an acknowledgement), from the
            # bot, which asks its speech service (bot.handle_voice_audio).
            aid = TALK_AUDIO_RE.fullmatch(url.path).group(1)
            status, body = bot_get(f"/voice/audio/{aid}.wav")
            if status == 200:
                self._send(200, body, "audio/wav", {"Cache-Control": "private, max-age=3600",
                                                    "X-Content-Type-Options": "nosniff"})
            else:
                self._send(404, b"no such clip", "text/plain")
        elif url.path == "/thumb":
            p = allowed_download(qs.get("path", [""])[0])
            if p and p.suffix.lower() in INLINE_VIDEOS:
                still = video_poster(p)
                if still is None:
                    self._send(404, b"no still for this video", "text/plain")
                else:
                    self._send(200, still, "image/png", {
                        "Content-Disposition": "inline", "X-Content-Type-Options": "nosniff",
                        "Cache-Control": "private, max-age=86400"})
                return
            if not p or p.suffix.lower() not in INLINE_IMAGES:
                self._send(404, b"not an image artifact", "text/plain")
                return
            body, ctype = thumbnail(p)
            self._send(200, body, ctype, {"Content-Disposition": "inline",
                                          "X-Content-Type-Options": "nosniff",
                                          "Cache-Control": "private, max-age=86400"})
        else:
            self._send(404, b"not found", "text/plain")

    def do_HEAD(self):
        # Only a video's inline answer: a player may ask its size and type
        # first. Behind the same gate as GET; anything else is not offered.
        url = urlparse(self.path)
        if url.path.startswith(("/mocks/raw/", "/models/3mf/")):   # keyed paths, their own gates
            (self._serve_3mf if url.path.startswith("/models/3mf/") else self._serve_mock)(url)
            return
        if not self._authed(url):
            return
        if self._refused_mock(url):
            return
        qs = parse_qs(url.query)
        p = allowed_download(qs.get("path", [""])[0]) if url.path == "/download" else None
        video = p and INLINE_VIDEOS.get(p.suffix.lower())
        if video and qs.get("inline"):
            self._send_video(p, video)
            return
        self.send_response(405)
        self.send_header("Allow", "GET")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _open_model(self, payload: dict) -> dict:
        """/api/models: a .scad or .stl a thread holds, clicked in the page,
        opened in the Playground's viewer -- rendered and published by the
        bot when these bytes weren't yet (bot.open_model_file). Behind the
        token, tailnet and cross-site checks of every POST; through serve,
        also only for the owner, as a plan's Run is. Only a file the page
        could download (allowed_download), never anything a mock names."""
        if proxied(self.headers):
            owner, why = self._owner()
            if not owner:
                log_owner_refusal(why)
                return {"ok": False, "error": "only the dashboard's owner opens a file as a model"}
        raw = str((payload or {}).get("path") or "")
        p = allowed_download(raw)
        if p is None:
            return {"ok": False, "error": "not a file of any thread (or no longer on disk)"}
        if p.suffix.lower() not in MODEL_FILES:
            return {"ok": False, "error": f"{p.name} is not a .scad or .stl file"}
        task = str((payload or {}).get("task") or "")
        answer = bot_call("/mocks", {"action": "open_file", "path": raw,
                                     "task": task if re.fullmatch(r"tsk_[0-9a-f]{6,32}", task) else ""},
                          timeout=models.RENDER_TIMEOUT + 60)
        if not answer:
            return {"ok": False, "error": "bot is offline" if bot_failure() == "offline"
                    else "the bot did not answer (still rendering, or it restarted); try again"}
        return answer

    def _trader_settings(self, payload: dict) -> dict:
        """/api/trader/settings: save one of the Settings card's values into
        trader's .env, or queue the refresh that uses them. Only the owner:
        unlike any other route, a plain loopback caller is refused too --
        that is the CLI, an SSH tunnel or an agent in a Silkworm turn, and
        none of them may write a credential. dashowner.verify asks for the
        Tailscale login, the cross-site checks and a connection tailscaled
        opened, which no process on the mini can forge. The value is passed
        straight to trader_settings and never logged, echoed or forwarded."""
        owner, why = self._owner()
        if not owner:
            log_owner_refusal(why)
            return {"ok": False, "error": "only the owner, on the dashboard through Tailscale, "
                                          "can change these settings"}
        action = (payload or {}).get("action")
        cwd = trader_cwd()
        if not cwd:
            return {"ok": False, "error": "no trader project in projects.json"}
        if action == "save":
            return trader_settings.save(cwd, str(payload.get("field") or ""), payload.get("value"))
        if action == "refresh":
            answer = bot_call("/tasks", trader_settings.refresh_task(), timeout=15)
            if not answer:
                return {"ok": False, "error": "bot is offline"}
            if not answer.get("ok", True) or answer.get("error"):
                return {"ok": False, "error": str(answer.get("error") or "the bot refused it")[:300]}
            task = answer.get("task") if isinstance(answer.get("task"), dict) else {}
            return {"ok": True, "task": str(task.get("id") or ""),
                    "held": str(answer.get("held") or "")[:300]}
        return {"ok": False, "error": "unknown action"}

    def do_POST(self):
        url = urlparse(self.path)
        if not self._authed(url):
            return
        if self._refused_mock(url):
            return
        forged = cross_site_refusal(self.headers) if proxied(self.headers) else ""
        if forged:
            self._send(403, (forged + "\n").encode(), "text/plain; charset=utf-8")
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            length = 0
        if length > MAX_POST_BYTES:
            # Said before reading it: a photo too big is refused, not buffered.
            self._send(413, json.dumps({"ok": False, "error": (
                f"too big: at most {MAX_POST_BYTES // (1024 * 1024)} MB in one message")}).encode(),
                "application/json")
            return
        try:
            payload = json.loads(self.rfile.read(length)) if length else {}
        except Exception:
            payload = {}
        if url.path == "/api/send":
            # Only this route vouches for who sent it: the bot opens your
            # grant for a message to the operator only on what is said here,
            # never on what the page sent (dashowner.verify).
            payload.pop("dashboard_owner", None)
            # A comment on a mock carries words an agent chose (the mock's
            # name, the thread it named): it goes as a plain message, never
            # with your grant.
            mock_comment = bool(payload.pop("mock_comment", None))
            owner, why = (None, "a mock comment") if mock_comment else self._owner()
            if owner:
                payload["dashboard_owner"] = owner
            elif proxied(self.headers) and not mock_comment:
                log_owner_refusal(why)
            # A !command is waited on for its replies (bot.WEB_COMMAND_WAIT_S),
            # and attached files travel inside the request.
            answer = bot_call("/web-message", payload, timeout=SEND_WAIT_S)
            self._json(send_answer(answer))
        elif url.path == "/api/talk":
            # Talk mode: one spoken question (16 kHz WAV, base64), streamed
            # back as the bot's NDJSON (bot.handle_voice). Vouched for exactly
            # as /api/send: the bot opens your grant only on what is said here.
            body = talk_payload(payload)
            owner, why = self._owner()
            if owner:
                body["dashboard_owner"] = owner
            elif proxied(self.headers):
                log_owner_refusal(why)
            self._relay_talk(body)
        elif url.path == "/api/talk-report":
            # Talk's debug overlay: what the phone measured, kept on the mini
            # for tuning (voice.summarize_talk_reports, `silkworm voice
            # report`). Only the owner's phone writes here.
            self._json(self._talk_report(payload))
        elif url.path == "/api/talk-cancel":
            # Barge-in or hang-up: stop that voice turn (bot.handle_voice_cancel).
            answer = bot_call("/voice-cancel", {"id": str(payload.get("id") or "")[:64]},
                              timeout=5)
            self._json(answer or {"ok": False, "error": "bot is offline"})
        elif url.path == "/api/plan":
            # The operator's plan card, and its Run / Not now buttons: an
            # answer to the plan only on the owner this route vouches for,
            # exactly as /api/send does for a typed "yes" (bot.handle_plan).
            payload.pop("dashboard_owner", None)
            if payload.get("action", "show") != "show":
                owner, why = self._owner()
                if owner:
                    payload["dashboard_owner"] = owner
                elif proxied(self.headers):
                    log_owner_refusal(why)
            answer = bot_call("/plan", payload, timeout=15)
            self._json(answer or {"ok": False, "error": "bot is offline"})
        elif url.path == "/api/seen":
            # A write: behind the same token, tailnet and cross-site checks
            # as every other POST, all above.
            self._json(mark_seen(payload))
        elif url.path == "/api/dismiss":
            # The same: a write of the owner's own state, behind every check above.
            self._json(dismiss_alert(payload))
        elif url.path == "/api/push":
            # A test sends to every subscription before answering.
            answer = bot_call("/push", payload,
                              timeout=60 if payload.get("action") == "test" else 10)
            self._json(answer or {"ok": False, "error": "bot is offline"})
        elif url.path == "/api/learnings":
            answer = bot_call("/learnings", payload, timeout=3)
            self._json(answer or {"ok": False, "error": "bot is offline"})
        elif url.path == "/api/projects":
            # Making a project with a GitHub repository waits on a push.
            answer = bot_call("/projects", payload,
                              timeout=200 if payload.get("action") == "new" else 10)
            self._json(answer or {"ok": False, "error": "bot is offline"})
        elif url.path == "/api/tasks":
            answer = bot_call("/tasks", payload, timeout=15)
            if answer and payload.get("action", "list") in READ_TASK_ACTIONS:
                self._cached(answer)
            else:
                self._json(answer or {"ok": False, "error": "bot is offline"})
        elif url.path == "/api/titles":
            answer = bot_call("/titles", payload, timeout=180)
            self._json(answer or {"ok": False, "error": "bot is offline"})
        elif url.path == "/api/hide":
            answer = bot_call("/hide", payload, timeout=10)
            self._json(answer or {"ok": False, "error": "bot is offline"})
        elif url.path == "/api/releases":
            # A preview runs the target's dry run (a migration diff); a plan
            # fetches origin. Neither ships anything.
            answer = bot_call("/releases", payload,
                              timeout=900 if payload.get("action") == "preview" else 90)
            self._json(answer or {"ok": False, "error": "bot is offline"})
        elif url.path == "/api/release":
            answer = bot_call("/release", payload, timeout=30)
            self._json(answer or {"ok": False, "error": "bot is offline"})
        elif url.path == "/api/mocks":
            # Only a comment: publishing is a turn's (`silkworm mock publish`),
            # never something the page -- or anything posing as it -- can do.
            if payload.get("action") != "comment":
                self._json({"ok": False, "error": "the Playground only takes comments"})
                return
            answer = bot_call("/mocks", {"action": "comment", "id": payload.get("id"),
                                         "v": payload.get("v"), "text": payload.get("text")},
                              timeout=10)
            self._json(answer or {"ok": False, "error": "bot is offline"})
        elif url.path == "/api/models":
            self._json(self._open_model(payload))
        elif url.path == "/api/trader/settings":
            self._json(self._trader_settings(payload))
        elif url.path == "/api/summaries":
            # Generating a summary runs a model, so allow a generous timeout.
            answer = bot_call("/summaries", payload, timeout=180)
            self._json(answer or {"ok": False, "error": "bot is offline"})
        else:
            self._send(404, b"not found", "text/plain")


# --- page -------------------------------------------------------------------------

PAGE = r"""<!doctype html>
<html>
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>Silkworm — Sessions</title>
<link rel="icon" type="image/svg+xml" href="/favicon.svg">
<link rel="manifest" href="/manifest.webmanifest" crossorigin="use-credentials">
<link rel="apple-touch-icon" href="/icons/icon-180.png">
<meta name="theme-color" content="#2C0E2E">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="Silkworm">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<script id="themeinit">(function () {
  var t = "dark";
  try { t = localStorage.getItem("sw-theme") || "dark"; } catch (e) { /* private mode */ }
  document.documentElement.dataset.theme = t;
  // The home-screen app's status bar is white text over the page (black-
  // translucent); over a light page it must be the dark-on-light bar. iOS
  // reads this at launch, so a switch shows on the next launch.
  var light = t === "light" || (t === "auto" && window.matchMedia && matchMedia("(prefers-color-scheme: light)").matches);
  if (light) document.querySelector('meta[name="apple-mobile-web-app-status-bar-style"]').setAttribute("content", "default");
})();</script>
<style>
  /* --- the design system ------------------------------------------------
     Every measure, colour and motion below is one of these. A value written
     out anywhere else is a bug: it will not follow the theme, the phone's
     sizes or reduced motion.
     Spacing runs on 4px (with the half steps a dense list needs); type is
     one scale of eight sizes; radii are five; elevation is three shadows.
     Colour is surfaces and ink, ONE accent (the silk gold), and four
     semantic hues -- ok, warn, bad, info -- each with a soft fill and a
     line for its border. Dark is the default (the brand); light is chosen
     from ⋯ › Theme (data-theme on <html>), or follows the system on Auto. */
  :root {
    color-scheme: dark;
    /* spacing */
    --sp-05: 2px; --sp-1: 4px; --sp-15: 6px; --sp-2: 8px; --sp-25: 10px; --sp-3: 12px;
    --sp-35: 14px; --sp-4: 16px; --sp-5: 20px; --sp-6: 24px; --sp-8: 32px;
    /* type */
    --fs-2xs: 10.5px; --fs-xs: 11.5px; --fs-sm: 12.5px; --fs-md: 13.5px; --fs-base: 15px;
    --fs-lg: 17px; --fs-xl: 20px; --fs-2xl: 24px; --fs-glyph: 30px;
    --fw-regular: 400; --fw-medium: 500; --fw-semi: 600; --fw-bold: 650;
    --sans: -apple-system, "Segoe UI", sans-serif;
    --mono: ui-monospace, "SF Mono", Menlo, monospace;
    /* radii */
    --r-xs: 4px; --r-sm: 6px; --r-md: 10px; --r-lg: 14px; --r-xl: 18px; --r-pill: 999px;
    /* elevation */
    --el-1: 0 1px 2px #0000004d;
    --el-2: 0 4px 14px #00000073;
    --el-3: 0 16px 48px #0000008c;
    /* surfaces and ink */
    --bg: #2C0E2E; --panel: #3A1440; --sunken: #1E0620; --scrim: #14041699;
    --line: #57265B; --line2: #4A1F50; --line-soft: #57265B80;
    --ink: #F2E8F1; --muted: #B49BB6; --quiet: #B49BB6B3; --fg: var(--ink);
    --fill-1: #FFFFFF0D; --fill-2: #FFFFFF14; --fill-3: #FFFFFF26;
    --silk: #F6EEDF; --silk-2: #E3D5BE; --on-silk: #33203B;
    /* the one accent */
    --accent: #ECB22E; --accent-deep: #C08A1C; --on-accent: #3D1140;
    --accent-soft: #C08A1C26; --accent-line: #C08A1C99;
    --gold: var(--accent);
    /* semantic */
    --ok: #2EB67D;   --ok-soft: #2EB67D1F;   --ok-line: #2EB67D80;
    --warn: #E3A23B; --warn-soft: #E3A23B1F; --warn-line: #E3A23B80;
    --bad: #DC5A87;  --bad-soft: #DC5A871F;  --bad-line: #DC5A8799;   /* 4.5:1 on --bg */
    --info: #2D9FD0; --info-soft: #2D9FD01F; --info-line: #2D9FD077;
    --on-bad: #FFFFFF; --on-sem: #1A0A1C;          /* ink on a solid semantic fill */
    /* the media viewer is black in either theme, its words and buttons white */
    --viewer: #000000; --viewer-fade: #000000CC; --viewer-btn: #0000008C; --viewer-ink: #FFFFFF;
    --c-cache: var(--accent-deep); --c-fresh: var(--info); --c-out: var(--bad);
    --chart-1: #6FB4E8; --chart-2: #C9A8CC; --chart-ax: #B9A3BC;
    /* categorical series, in this fixed order (the spend view's projects);
       validated as a set on --bg for lightness, chroma and colour-blind
       separation. Anything past the fifth is folded into --series-0. */
    --series-1: #3987E5; --series-2: #D95926; --series-3: #199E70; --series-4: #C98500;
    --series-5: #D55181; --series-0: #8F7A92;
    --logo-bg: transparent;                        /* the cream worm needs the dark behind it */
    /* motion: 120-240ms on one standard curve; transform and opacity only */
    --dur-1: 120ms; --dur-2: 180ms; --dur-3: 240ms;
    --ease-std: cubic-bezier(.2, .7, .2, 1);       /* most things */
    --ease-out: cubic-bezier(.16, 1, .3, 1);       /* arriving: sheets, toasts */
    --ease-in: cubic-bezier(.4, 0, 1, 1);          /* leaving */
    --tap: 32px;                                   /* the laptop's; the phone's is 44 */
    /* The chat's one set of measures and motion, phone and laptop alike
       (the phone block below only re-sizes a few). */
    --chat-max: 780px;               /* the conversation's column */
    --chat-gap: 12px;                /* between one item and the next */
    --chat-fs: 14.5px; --chat-lh: 1.5;
    --bubble-r: 16px; --bubble-tail: 6px; --bubble-pad: 9px 14px;
    --meta-fs: 11px;                 /* times, figures, tool lines */
    --ease: var(--ease-std);
    --t-fast: var(--dur-1); --t: var(--dur-3); --t-fold: 240ms; --rise: 8px;   /* --t-fold is --dur-3 */
  }
  /* Light: the same tokens, re-mixed. Chosen (data-theme="light"), or Auto
     with the system set to light. The two blocks are one list, kept equal. */
  :root[data-theme="light"] {
    color-scheme: light;
    --el-1: 0 1px 2px #2C0E2E1f; --el-2: 0 4px 14px #2C0E2E26; --el-3: 0 16px 48px #2C0E2E33;
    --bg: #F8F3F7; --panel: #FFFFFF; --sunken: #F0E7EF; --scrim: #2C0E2E66;
    --line: #E1D2E2; --line2: #ECE1EC; --line-soft: #E1D2E2B3;
    --ink: #2A1230; --muted: #6E5772; --quiet: #6E5772B3;
    --fill-1: #2C0E2E0A; --fill-2: #2C0E2E12; --fill-3: #2C0E2E1F;
    --silk: #3A1440; --silk-2: #4A1F50; --on-silk: #F6EEDF;
    --accent: #946500; --accent-deep: #C08A1C; --on-accent: #FFFFFF;
    --accent-soft: #C08A1C1F; --accent-line: #C08A1C80;
    --ok: #127A50;   --ok-soft: #127A5017;   --ok-line: #127A5066;
    --warn: #955E00; --warn-soft: #955E0017; --warn-line: #955E0066;
    --bad: #C2345F;  --bad-soft: #C2345F14;  --bad-line: #C2345F80;
    --info: #166A96; --info-soft: #166A9617; --info-line: #166A9666;
    --chart-1: #2F7FC0; --chart-2: #9A6FA0; --chart-ax: #6E5772; --logo-bg: #2C0E2E;
    --series-1: #2A78D6; --series-2: #EB6834; --series-3: #1BAF7A; --series-4: #EDA100;
    --series-5: #E87BA4; --series-0: #A898AB;
  }
  @media (prefers-color-scheme: light) {
    :root[data-theme="auto"] {
      color-scheme: light;
      --el-1: 0 1px 2px #2C0E2E1f; --el-2: 0 4px 14px #2C0E2E26; --el-3: 0 16px 48px #2C0E2E33;
      --bg: #F8F3F7; --panel: #FFFFFF; --sunken: #F0E7EF; --scrim: #2C0E2E66;
      --line: #E1D2E2; --line2: #ECE1EC; --line-soft: #E1D2E2B3;
      --ink: #2A1230; --muted: #6E5772; --quiet: #6E5772B3;
      --fill-1: #2C0E2E0A; --fill-2: #2C0E2E12; --fill-3: #2C0E2E1F;
      --silk: #3A1440; --silk-2: #4A1F50; --on-silk: #F6EEDF;
      --accent: #946500; --accent-deep: #C08A1C; --on-accent: #FFFFFF;
      --accent-soft: #C08A1C1F; --accent-line: #C08A1C80;
      --ok: #127A50;   --ok-soft: #127A5017;   --ok-line: #127A5066;
      --warn: #955E00; --warn-soft: #955E0017; --warn-line: #955E0066;
      --bad: #C2345F;  --bad-soft: #C2345F14;  --bad-line: #C2345F80;
      --info: #166A96; --info-soft: #166A9617; --info-line: #166A9666;
      --chart-1: #2F7FC0; --chart-2: #9A6FA0; --chart-ax: #6E5772; --logo-bg: #2C0E2E;
      --series-1: #2A78D6; --series-2: #EB6834; --series-3: #1BAF7A; --series-4: #EDA100;
      --series-5: #E87BA4; --series-0: #A898AB;
    }
  }
  * { box-sizing: border-box; }
  /* The app shell is fixed: the document itself never scrolls or bounces --
     only the list, the thread and the panels do, each inside itself. On an
     iPhone a fling past an inner scroller's end, or over one too short to
     scroll, otherwise moves (rubber-bands) the whole page and shows blank
     space above or below the app. */
  html, body { height: 100%; overflow: hidden; overscroll-behavior: none; }
  body { margin: 0; background: var(--bg); color: var(--ink);
         font: var(--fs-base)/1.5 var(--sans); height: 100vh;
         display: flex; flex-direction: column; }
  header { display: flex; align-items: center; gap: var(--sp-3); padding: var(--sp-25) var(--sp-5);
           border-bottom: 1px solid var(--line); flex: none; }
  header > svg { width: 40px; height: 26px; flex: none; background: var(--logo-bg); border-radius: var(--r-sm); }
  header h1 { font-size: var(--fs-lg); margin: 0; font-weight: var(--fw-semi); white-space: nowrap; }
  #botdot { width: 9px; height: 9px; border-radius: 50%; background: var(--muted); flex: none; }
  #botdot.on { background: var(--ok); }
  header .hbtn { white-space: nowrap; }
  #search { flex: 0 1 300px; min-width: 120px; }
  #search { margin-left: auto; background: var(--panel); color: var(--ink);
            border: 1px solid var(--line); border-radius: var(--r-md); padding: var(--sp-15) var(--sp-3);
            width: 300px; font-size: var(--fs-md); }
  #search:focus { outline: none; border-color: var(--gold); }

  .layout { display: flex; flex: 1; min-height: 0; }
  nav { width: 350px; flex: none; overflow-y: auto; border-right: 1px solid var(--line);
        padding: 0 0 var(--sp-25); display: flex; flex-direction: column; }
  /* A thread is one row (cardHtml): the unread dot, its title and when, the
     newest reply's first line, then project and what it is doing. Six and
     more fit a phone's screen; the summary and the figures are the thread's. */
  .card { display: grid; grid-template-columns: var(--sp-3) minmax(0, 1fr) auto; gap: var(--sp-05) var(--sp-2);
          align-items: baseline; padding: var(--sp-25) var(--sp-3) var(--sp-25) var(--sp-2);
          border-bottom: 1px solid var(--line-soft); cursor: pointer;
          border-left: var(--sp-05) solid transparent; }
  .card:hover { background: var(--fill-1); }
  .card.active { background: var(--fill-2); border-left-color: var(--gold); }
  .card .u { width: var(--sp-2); height: var(--sp-2); border-radius: var(--r-pill); align-self: center; }
  .card.isunread .u { background: var(--info); }
  .card .ti { font-size: var(--fs-base); font-weight: var(--fw-medium); color: var(--ink); line-height: 1.3;
              white-space: nowrap; overflow: hidden; text-overflow: ellipsis; min-width: 0; }
  .card.isunread .ti { font-weight: var(--fw-bold); }
  .card .ti.untitled { color: var(--muted); font-style: italic; }
  .card .tm { font-size: var(--fs-xs); color: var(--muted); font-family: var(--mono); white-space: nowrap; }
  .card .pv { grid-column: 2; font-size: var(--fs-sm); color: var(--muted); line-height: 1.4;
              white-space: nowrap; overflow: hidden; text-overflow: ellipsis; min-width: 0; }
  .card .pv.none { color: var(--quiet); font-style: italic; }
  .card .mt { grid-column: 2 / 4; display: flex; align-items: center; gap: var(--sp-25); min-width: 0;
              font-size: var(--fs-xs); color: var(--quiet); white-space: nowrap; overflow: hidden; }
  .card .mt > * { flex: none; }
  .card .mt .run { color: var(--ok); }
  .card .mt .stall { color: var(--bad); font-weight: var(--fw-bold); }
  .card .mt .pin { color: var(--gold); }
  .card .mt .term, .card .mt .cost { color: var(--gold); }
  .card .mt .new { color: var(--info); }
  .card .mt .cproj { color: var(--muted); flex: 0 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; }
  .card .hidebtn { justify-self: end; align-self: center; float: none; width: var(--sp-6); height: var(--sp-5);
                   margin-right: calc(-1 * var(--sp-15)); border-radius: var(--r-pill); color: var(--quiet); }
  .card .hidebtn:hover { background: var(--fill-2); color: var(--fg); }
  .ctx { background: var(--panel2, var(--fill-1)); border-left: 2px solid var(--gold);
         border-radius: 0 var(--r-sm) var(--r-sm) 0; padding: var(--sp-2) var(--sp-3); margin: 0 0 var(--sp-25);
         font-size: var(--fs-sm); line-height: 1.5; color: var(--ink); }
  .ctx .lbl { font-family: var(--mono); font-size: var(--fs-2xs); color: var(--muted);
              text-transform: uppercase; letter-spacing: .06em; margin-right: var(--sp-15); }
  .badge { font-size: var(--fs-2xs); border-radius: var(--r-sm); padding: 1px var(--sp-2); font-family: var(--mono);
           flex: none; }
  .badge.run { background: var(--ok-soft); color: var(--ok); border: 1px solid var(--ok-line); }
  .badge.term { background: var(--accent-soft); color: var(--gold); border: 1px solid var(--accent-line); }
  .badge.stall { background: var(--bad-soft); color: var(--bad); border: 1px solid var(--bad-line);
                 font-weight: var(--fw-bold); }
  .turnbar { display: flex; align-items: center; gap: var(--sp-25); flex-wrap: wrap;
             font-size: var(--fs-sm); padding: var(--sp-2) var(--sp-3); margin: 0 0 var(--sp-25);
             border-radius: var(--r-sm); background: var(--ok-soft);
             border-left: 2px solid var(--ok); }
  .turnbar.bad { background: var(--bad-soft); border-left-color: var(--bad); }
  .badge.kind { background: var(--fill-2); color: var(--muted); border: 1px solid var(--line); }
  /* As wide as the list, so the filter chips wrap rather than widen it. */
  .listcol { display: flex; flex-direction: column; min-width: 0; flex: none; width: 350px; }
  #kindfilter { display: flex; gap: var(--sp-1); padding: var(--sp-15) var(--sp-2) var(--sp-05); flex-wrap: wrap; }
  #kindfilter button { font-size: var(--fs-xs); font-family: var(--mono); cursor: pointer;
    background: transparent; color: var(--muted); border: 1px solid var(--line);
    border-radius: var(--r-sm); padding: var(--sp-05) var(--sp-2); }
  #kindfilter button:hover { color: var(--fg); }
  #kindfilter button.on { background: var(--fill-3); color: var(--fg); border-color: var(--muted); }
  /* More: the filters past Conversations and Unread, as a menu over the list */
  #kindfilter { position: relative; z-index: 6; align-items: center; }
  #kindfilter .kmore { margin-left: auto; position: relative; }
  #kindfilter .kmore summary { list-style: none; cursor: pointer; font-size: var(--fs-xs); font-family: var(--mono);
    color: var(--muted); border: 1px solid var(--line); border-radius: var(--r-sm); padding: var(--sp-05) var(--sp-2);
    white-space: nowrap; }
  #kindfilter .kmore summary::-webkit-details-marker { display: none; }
  #kindfilter .kmore summary.on, #kindfilter .kmore[open] summary { color: var(--fg); border-color: var(--muted); }
  #kindfilter .kmenu { position: absolute; right: 0; top: calc(100% + var(--sp-1)); display: flex; flex-direction: column;
    align-items: stretch; gap: var(--sp-1); min-width: 180px; padding: var(--sp-15); background: var(--panel);
    border: 1px solid var(--line); border-radius: var(--r-md); box-shadow: var(--el-2); }
  #kindfilter .kmenu button { text-align: left; white-space: nowrap; }
  #nightly { display: flex; gap: var(--sp-15); flex-wrap: wrap; align-items: center;
    padding: var(--sp-1) 0 var(--sp-25); }
  #nightly .nlabel { font-size: var(--fs-xs); color: var(--muted); font-family: var(--mono); }
  #nightly button { font-size: var(--fs-xs); font-family: var(--mono); cursor: pointer;
    background: transparent; color: var(--muted); border: 1px solid var(--line);
    border-radius: var(--r-sm); padding: var(--sp-05) var(--sp-2); }
  #nightly button:hover { color: var(--fg); }
  #nightly button.on { background: var(--accent-soft); color: var(--gold);
    border-color: var(--accent-line); }
  #unmerged { display: flex; gap: var(--sp-15); flex-wrap: wrap; align-items: center;
    padding: 0 0 var(--sp-25); }
  #unmerged .nlabel { font-size: var(--fs-xs); color: var(--c-fresh); font-family: var(--mono); }
  #unmerged .b { font-size: var(--fs-xs); font-family: var(--mono); cursor: default;
    background: var(--info-soft); color: var(--ink); border: 1px solid var(--info-line);
    border-radius: var(--r-sm); padding: var(--sp-05) var(--sp-2); }
  #unmerged button.b { cursor: pointer; }
  #unmerged button.b:hover { border-color: var(--c-fresh); }
  #unmerged .b b { color: var(--c-fresh); }
  #holding { display: flex; gap: var(--sp-15); flex-wrap: wrap; align-items: center;
    padding: 0 0 var(--sp-25); }
  #holding .nlabel { font-size: var(--fs-xs); color: var(--gold); font-family: var(--mono); }
  #holding .b { font-size: var(--fs-xs); font-family: var(--mono); cursor: default;
    background: var(--accent-soft); color: var(--ink); border: 1px solid var(--accent-line);
    border-radius: var(--r-sm); padding: var(--sp-05) var(--sp-2); }
  #holding button.b { cursor: pointer; }
  #holding button.b:hover { border-color: var(--gold); }
  #holding .b b { color: var(--gold); }
  .task .held { color: var(--gold); }
  .hidebtn { float: right; background: transparent; border: 0; cursor: pointer;
    color: var(--muted); font-size: var(--fs-md); line-height: 1; padding: 0 var(--sp-05); }
  .hidebtn:hover { color: var(--fg); }
  .badge.cost { background: var(--accent-soft); color: var(--gold); border: 1px solid var(--accent-line); }
  .pill { font-size: var(--fs-2xs); font-family: var(--mono); color: var(--gold);
          border: 1px solid var(--accent-line); border-radius: var(--r-sm); padding: 1px var(--sp-15);
          white-space: nowrap; }
  /* The alerts: one line with their count, opened into a row each with the
     thing you would do next (alertLine in the script). On a phone the rows
     sit at the top of Needs you instead (#inboxalerts). */
  #alertbar { padding: 0 var(--sp-5) var(--sp-25); }
  #alertbar:empty { display: none; }
  .abar { display: flex; align-items: center; gap: var(--sp-25); width: 100%; margin: 0;
          padding: var(--sp-15) var(--sp-3); border-radius: var(--r-md); cursor: pointer; text-align: left;
          background: var(--bad-soft); border: 1px solid var(--bad-line); color: var(--ink);
          font-family: var(--sans); font-size: var(--fs-sm); line-height: 1.32; }
  .abar.warn { background: var(--warn-soft); border-color: var(--warn-line); }
  .abar .an { flex: none; min-width: var(--sp-5); padding: 0 var(--sp-15); border-radius: var(--r-pill);
              background: var(--bad); color: var(--on-bad); font-size: var(--fs-xs); font-weight: var(--fw-bold);
              text-align: center; }
  .abar.warn .an { background: var(--warn); color: var(--on-sem); }
  .abar .as { flex: 1; min-width: 0; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .abar .achev { flex: none; color: var(--muted); transition: transform var(--dur-2) var(--ease-std); }
  .abar[aria-expanded="true"] .achev { transform: rotate(90deg); }
  .alist { margin-top: var(--sp-1); border: 1px solid var(--line); border-radius: var(--r-md);
           background: var(--panel); overflow: hidden; animation: fade-in var(--dur-2) var(--ease-std);
           /* the page can't scroll to rows past the window: they scroll in here */
           max-height: 50dvh; overflow-y: auto; overscroll-behavior: contain; }
  .alist[hidden] { display: none; }
  .arow { display: grid; grid-template-columns: var(--sp-5) minmax(0, 1fr) auto; gap: var(--sp-05) var(--sp-25);
          align-items: center; padding: var(--sp-2) var(--sp-3); border-bottom: 1px solid var(--line-soft);
          font-size: var(--fs-md); }
  .arow:last-child { border-bottom: 0; }
  .arow .ai { grid-row: 1 / 3; text-align: center; font-weight: var(--fw-bold); }
  .arow .ai.bad { color: var(--bad); }
  .arow .ai.warn { color: var(--warn); }
  .arow .ai.acc { color: var(--accent); }
  .arow b { font-weight: var(--fw-semi); min-width: 0; overflow-wrap: anywhere; }
  .arow small { grid-column: 2; min-width: 0; color: var(--muted); font-size: var(--fs-xs); overflow-wrap: anywhere; }
  .arow .aacts { grid-row: 1 / 3; grid-column: 3; display: flex; align-items: center; gap: var(--sp-1); }
  .arow .ax { padding: 0 var(--sp-2); color: var(--muted); font-size: var(--fs-md); line-height: 1; }
  .events { margin: 0 0 var(--sp-25); }
  .evsum { font-family: var(--mono); font-size: var(--fs-xs); color: var(--muted); cursor: pointer; }
  .ev { display: flex; gap: var(--sp-2); align-items: baseline; font-size: var(--fs-xs);
        padding: var(--sp-1) 0 var(--sp-1) var(--sp-3); }
  .ev .k { font-family: var(--mono); font-size: var(--fs-2xs); border-radius: var(--r-xs);
           padding: 1px var(--sp-15); flex: none; }
  .ev .k-recovered { background: var(--ok-soft); color: var(--ok); }
  .ev .k-reaped, .ev .k-released, .ev .k-timeout, .ev .k-lost, .ev .k-error {
           background: var(--bad-soft); color: var(--bad); }
  .ev .k-interrupted { background: var(--accent-soft); color: var(--gold); }
  .ev .t { color: var(--muted); font-size: var(--fs-2xs); flex: none; }
  .ev .d { color: var(--ink); opacity: .8; }
  .turnbar .what { color: var(--muted); font-family: var(--mono); font-size: var(--fs-xs);
                   overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
                   max-width: 40%; }

  /* No bottom padding: the composer, stuck to main's bottom, brings its own,
     and a padded scroller would hold it up with the thread showing under it. */
  main { flex: 1; overflow-y: auto; padding: var(--sp-5) var(--sp-6) 0; min-width: 0;
         display: flex; flex-direction: column;
         /* The page keeps the reader's place itself (keepEnd, holdAnchor):
            Safari has no scroll anchoring, and Chrome's would correct the
            same shift a second time. */
         overflow-anchor: none; }
  #content { flex: 1; }

  /* dashboard */
  #dash { border: 1px solid var(--line); border-radius: var(--r-lg); background: var(--panel);
          padding: var(--sp-35) var(--sp-4); margin-bottom: var(--sp-4); }
  .tiles { display: flex; gap: var(--sp-6); flex-wrap: wrap; margin-bottom: var(--sp-3); }
  .tile .n { font-size: var(--fs-2xl); font-weight: var(--fw-bold); font-variant-numeric: tabular-nums; }
  .tile .l { font-size: var(--fs-xs); text-transform: uppercase; letter-spacing: .8px;
             color: var(--muted); }
  .legend { display: flex; gap: var(--sp-4); font-size: var(--fs-sm); color: var(--muted);
            margin-bottom: var(--sp-15); align-items: center; }
  .legend .sw { display: inline-block; width: 10px; height: 10px; border-radius: var(--r-xs);
                margin-right: var(--sp-15); vertical-align: -1px; }
  .legend button { margin-left: auto; background: none; border: 1px solid var(--line);
                   color: var(--muted); border-radius: var(--r-sm); padding: var(--sp-05) var(--sp-25);
                   font-size: var(--fs-xs); cursor: pointer; }
  .chart { display: flex; align-items: flex-end; gap: var(--sp-15); height: 120px;
           border-bottom: 1px solid var(--line2); position: relative; }
  .col { flex: 1; display: flex; flex-direction: column-reverse; gap: var(--sp-05);
         height: 100%; justify-content: flex-start; min-width: 8px; }
  .bar { border-radius: var(--r-xs) var(--r-xs) 0 0; min-height: 0; }
  .col:hover { filter: brightness(1.25); }
  .xlabels { display: flex; gap: var(--sp-15); font-size: var(--fs-2xs); color: var(--muted);
             font-family: var(--mono); margin-top: var(--sp-1); }
  .xlabels span { flex: 1; text-align: center; min-width: 8px; }
  #tip { position: fixed; background: var(--sunken); border: 1px solid var(--line);
         border-radius: var(--r-md); padding: var(--sp-2) var(--sp-25); font-size: var(--fs-sm); pointer-events: none;
         display: none; z-index: 10; font-family: var(--mono); }
  .dashtable { width: 100%; border-collapse: collapse; font-size: var(--fs-sm);
               font-family: var(--mono); margin-top: var(--sp-2); }
  .dashtable td, .dashtable th { padding: var(--sp-1) var(--sp-25) var(--sp-1) 0; text-align: right;
               border-bottom: 1px solid var(--line2); font-variant-numeric: tabular-nums; }
  .dashtable th { color: var(--muted); font-weight: var(--fw-medium); }
  .dashtable td:first-child, .dashtable th:first-child { text-align: left; }
  .modelsplit { font-size: var(--fs-sm); color: var(--muted); margin-top: var(--sp-25);
                font-family: var(--mono); }

  /* transcript */
  .toolbar { display: flex; gap: var(--sp-2); align-items: center; margin-bottom: var(--sp-35);
             flex-wrap: wrap; }
  .toolbar code { font-family: var(--mono); font-size: var(--fs-sm); background: var(--panel);
                  border: 1px solid var(--line); border-radius: var(--r-md); padding: var(--sp-15) var(--sp-25);
                  overflow-x: auto; white-space: nowrap; max-width: 100%; }
  button.act { background: var(--gold); color: var(--on-accent); border: 0; border-radius: var(--r-md);
               padding: var(--sp-15) var(--sp-3); font-weight: var(--fw-semi); cursor: pointer; font-size: var(--fs-md); }
  button.ghost { background: transparent; color: var(--muted);
                 border: 1px solid var(--line); border-radius: var(--r-md); padding: var(--sp-15) var(--sp-3);
                 font-size: var(--fs-md); cursor: pointer; }
  button.ghost:hover { color: var(--ink); border-color: var(--gold); }
  a { color: var(--gold); }

  .msg { max-width: 800px; margin: 0 0 var(--sp-35); }
  .msg .who { font-size: var(--fs-xs); text-transform: uppercase; letter-spacing: .8px;
              color: var(--muted); margin-bottom: var(--sp-1); }
  /* Long code and prose stay inside their bubble: a code block scrolls
     sideways within itself, never the page; a long word or URL wraps. */
  .bubble { border-radius: var(--r-lg); padding: var(--sp-25) var(--sp-35); min-width: 0; max-width: 100%;
            overflow-wrap: anywhere; }
  .bubble p { margin: 0 0 var(--sp-2); } .bubble p:last-child { margin: 0; }
  .bubble pre { background: var(--sunken); border-radius: var(--r-md); padding: var(--sp-25); margin: var(--sp-15) 0;
                max-width: 100%; overflow-x: auto; overflow-wrap: normal;
                -webkit-overflow-scrolling: touch;
                font-size: var(--fs-sm); line-height: 1.45; font-family: var(--mono); }
  .user .bubble pre { background: var(--silk-2); color: var(--on-silk); }
  .bubble code { font-family: var(--mono); font-size: .92em; background: var(--fill-2);
                 border-radius: var(--r-xs); padding: 1px var(--sp-15); }
  .bubble pre code { background: none; padding: 0; }
  .bubble ul { margin: var(--sp-1) 0; padding-left: var(--sp-6); }
  .bubble h4 { margin: var(--sp-25) 0 var(--sp-1); font-size: 1.02em; }
  .user .bubble { background: var(--silk); color: var(--on-silk); }
  .assistant .bubble { background: var(--panel); border: 1px solid var(--line); }
  .usage { font-family: var(--mono); font-size: var(--fs-xs); color: var(--muted); margin-top: var(--sp-1); }
  details { margin: var(--sp-15) 0; }
  summary { cursor: pointer; font-family: var(--mono); font-size: var(--fs-sm); color: var(--gold); }
  summary.result { color: var(--ok); }
  summary.think { color: var(--muted); }
  details pre { background: var(--sunken); border-radius: var(--r-md); padding: var(--sp-25);
                overflow-x: auto; font-size: var(--fs-sm); margin: var(--sp-15) 0 0;
                font-family: var(--mono); white-space: pre-wrap; }
  .empty { color: var(--muted); margin-top: 60px; text-align: center; }

  .artifacts { border-top: 1px solid var(--line); margin-top: var(--sp-5); padding-top: var(--sp-25);
               font-size: var(--fs-md); }
  .artifacts .f { display: flex; gap: var(--sp-25); font-family: var(--mono); font-size: var(--fs-sm);
                  padding: var(--sp-1) 0; color: var(--muted); }

  /* --- the chat (both widths) -----------------------------------------
     Bubbles on one column; each run of tool calls is a quiet line that
     unfolds; times and figures small and dim. */
  #tmsgs, #tlive { max-width: var(--chat-max); }
  .citem { margin: 0 0 var(--chat-gap); }
  .cmsg { display: flex; flex-direction: column; align-items: flex-start; max-width: 88%;
          min-width: 0; }
  .cmsg.user { margin-left: auto; align-items: flex-end; max-width: 82%; }
  .cmsg .bubble { font-size: var(--chat-fs); line-height: var(--chat-lh);
                  border-radius: var(--bubble-r); padding: var(--bubble-pad); }
  .cmsg.user .bubble { border-bottom-right-radius: var(--bubble-tail); }
  .cmsg.assistant .bubble { border-bottom-left-radius: var(--bubble-tail); }
  .cmsg.note .bubble { background: transparent; border: 1px dashed var(--line); }
  .cmeta { font-size: var(--meta-fs); color: var(--quiet); margin: var(--sp-1) var(--sp-25) 0;
           font-variant-numeric: tabular-nums; }
  .cmeta details { margin: 0; }
  .cmeta summary { font-family: inherit; font-size: var(--meta-fs); color: var(--quiet);
                   list-style: none; }
  .cmeta summary::-webkit-details-marker { display: none; }
  .cmeta .usage { font-size: var(--fs-2xs); }
  /* what the harness said as the user: one centred line, opening onto its raw text */
  .cev { margin: 0 auto; max-width: 92%; width: fit-content; min-width: 0; }
  .cev > summary { display: flex; align-items: center; gap: var(--sp-2); list-style: none; cursor: pointer;
                   min-height: 28px; padding: var(--sp-05) var(--sp-25); border-radius: var(--r-pill);
                   border: 1px solid var(--line); background: var(--fill-1); color: var(--muted);
                   font-family: var(--sans); font-size: var(--fs-sm); transition: background-color var(--t-fast); }
  .cev > summary::-webkit-details-marker { display: none; }
  .cev > summary:hover { background: var(--fill-2); }
  .cev .evmark { flex: none; width: 16px; height: 16px; border-radius: 50%; display: inline-grid;
                 place-items: center; font-size: var(--fs-2xs); font-weight: var(--fw-semi);
                 background: var(--fill-2); color: var(--quiet); }
  .cev.ok .evmark { background: var(--ok-soft); color: var(--ok); }
  .cev.bad .evmark { background: var(--bad-soft); color: var(--bad); }
  .cev.wake .evmark { background: var(--ok-soft); color: var(--ok); }
  .cev .evtext { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .cev .evtime { flex: none; font-family: var(--mono); font-size: var(--meta-fs); color: var(--quiet);
                 font-variant-numeric: tabular-nums; }
  .cev[open] > summary { color: var(--ink); }
  .cev .evraw { margin: var(--sp-1) 0 0; max-height: 300px; overflow: auto; font-size: var(--fs-xs);
                white-space: pre-wrap; overflow-wrap: anywhere; }
  /* a run of tool calls: one line, unfolding with its height animated */
  .ctools { display: grid; grid-template-rows: auto 0fr;
            transition: grid-template-rows var(--t-fold) var(--ease); }
  .ctools.open { grid-template-rows: auto 1fr; }
  .ctools .cbody { min-height: 0; overflow: hidden; }
  .ctl { justify-self: start; background: none; border: 0; border-radius: var(--r-md);
         color: var(--quiet); font: inherit; font-size: var(--fs-sm); min-height: 28px;
         padding: var(--sp-05) var(--sp-2); margin-left: var(--sp-05); max-width: 100%; overflow: hidden;
         text-overflow: ellipsis; white-space: nowrap; cursor: pointer;
         transition: color var(--t-fast), background-color var(--t-fast); }
  .ctl:hover { color: var(--ink); background: var(--fill-1); }
  .ctl .caret { display: inline-block; margin-left: var(--sp-05);
                transition: transform var(--t) var(--ease); }
  .ctools.open .ctl { color: var(--gold); }
  .ctools.open .ctl .caret { transform: rotate(90deg); }
  .cdetail { border-left: 2px solid var(--line); padding: var(--sp-15) 0 var(--sp-05) var(--sp-3); margin: var(--sp-1) 0 0 var(--sp-25);
             opacity: 0; transform: translateY(-4px);
             transition: opacity var(--t) var(--ease), transform var(--t) var(--ease); }
  .ctools.open .cdetail { opacity: 1; transform: none; }
  .ctl .gear { margin-right: var(--sp-15); opacity: .8; }
  .ctl .ctlabel { font-variant-numeric: tabular-nums; }
  .ctools.live .ctl { color: var(--muted); }
  /* a spinner: a quarter ring turning (transform only) */
  @keyframes spin { to { transform: rotate(360deg); } }
  .spin { display: inline-block; width: 11px; height: 11px; margin-right: var(--sp-15);
          vertical-align: -1px; border-radius: 50%; border: 1.5px solid var(--line);
          border-top-color: var(--gold); animation: spin .9s linear infinite; }
  .sr { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%);
        white-space: nowrap; }
  /* the turn's chain of calls, each opening onto its input and output */
  .chain { list-style: none; margin: 0; padding: 0; counter-reset: call; }
  .chain .step { margin: 0 0 var(--sp-05); min-width: 0; }
  .chain .crow { display: grid; grid-template-columns: auto minmax(0, 1fr) auto auto;
                 align-items: center; gap: var(--sp-2); width: 100%; min-height: 28px;
                 background: none; border: 0; border-radius: var(--r-sm); padding: var(--sp-05) var(--sp-15);
                 color: var(--ink); font: inherit; font-size: var(--fs-sm); text-align: left;
                 cursor: pointer; transition: background-color var(--t-fast); }
  .chain .crow:hover { background: var(--fill-1); }
  .chain .open > .crow { background: var(--fill-1); }
  .chain .cname { font-weight: var(--fw-semi); white-space: nowrap; }
  .chain .think .cname { font-weight: var(--fw-regular); color: var(--quiet); }
  .chain .carg { font-family: var(--mono); font-size: var(--fs-xs); color: var(--muted);
                 overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .chain .cstate { font-size: var(--fs-sm); min-width: 14px; text-align: center; }
  .chain .ok .cstate { color: var(--ok); }
  .chain .err .cstate { color: var(--bad); }
  .chain .lost .cstate { color: var(--quiet); }
  .chain .cstate .spin { margin: 0; }
  .chain .cdur { font-size: var(--meta-fs); color: var(--quiet); min-width: 34px;
                 text-align: right; font-variant-numeric: tabular-nums; }
  .chain .cio { margin: var(--sp-05) 0 var(--sp-2) var(--sp-15); padding-left: var(--sp-25); border-left: 1px solid var(--line2); }
  .chain .clbl { font-size: var(--fs-2xs); letter-spacing: .5px; text-transform: uppercase;
                 color: var(--quiet); margin: var(--sp-15) 0 var(--sp-05); }
  .chain .cio pre { max-height: 300px; overflow: auto; margin: 0; font-size: var(--fs-xs); }
  .cfig { margin: var(--sp-15) 0 0 var(--sp-15); }
  /* new items rise in; the working bubble breathes */
  @keyframes rise { from { opacity: 0; transform: translateY(var(--rise)); }
                    to { opacity: 1; transform: none; } }
  .citem.enter { animation: rise var(--t) var(--ease) both; }
  .typing { flex-direction: row; align-items: center; gap: var(--sp-2); margin: 0 0 var(--chat-gap); }
  .typing .bubble { display: inline-flex; align-items: center; gap: var(--sp-2); padding: var(--sp-25) var(--sp-35);
                    background: var(--panel); border: 1px solid var(--line);
                    border-bottom-left-radius: var(--bubble-tail); }
  .tdots { display: inline-flex; gap: var(--sp-1); }
  .tdots i { width: 6px; height: 6px; border-radius: 50%; background: var(--gold);
             animation: breathe 1.2s ease-in-out infinite; }
  .tdots i:nth-child(2) { animation-delay: .16s; }
  .tdots i:nth-child(3) { animation-delay: .32s; }
  @keyframes breathe { 0%, 80%, 100% { opacity: .3; transform: translateY(0); }
                       40% { opacity: 1; transform: translateY(-3px); } }
  .typing .tword { font-size: var(--fs-sm); color: var(--quiet); }
  .typing .tstop { font-size: var(--fs-sm); padding: var(--sp-1) var(--sp-25); }
  /* what was sent from here and is on its way: drawn as the bubble it will be */
  #tlive .msg.user { margin: 0 0 var(--chat-gap) auto; max-width: 82%; display: flex;
                     flex-direction: column; align-items: flex-end; }
  #tlive .msg .who { font-size: var(--fs-2xs); letter-spacing: .5px; color: var(--quiet); margin: 0 var(--sp-25) var(--sp-1); }
  #tlive .msg .bubble { font-size: var(--chat-fs); line-height: var(--chat-lh);
                        border-radius: var(--bubble-r); padding: var(--bubble-pad); }
  #tlive .msg.user .bubble { border-bottom-right-radius: var(--bubble-tail); }
  #tlive .msg.bot { max-width: 88%; }
  /* files: on the message they came with -- an image a fixed square that
     opens the viewer (so its loading moves nothing), any other file a chip */
  .atts { display: flex; flex-wrap: wrap; gap: var(--sp-15); margin: var(--sp-15) 0 var(--sp-05); }
  .cmsg.user .atts { justify-content: flex-end; }
  .athumb { width: 84px; height: 84px; flex: none; padding: 0; border: 1px solid var(--line);
            border-radius: var(--r-lg); overflow: hidden; background: var(--panel); cursor: zoom-in;
            transition: transform var(--t-fast) var(--ease), border-color var(--t-fast); }
  .athumb:hover { border-color: var(--gold); }
  .athumb:active { transform: scale(.96); }
  .athumb img { display: block; width: 100%; height: 100%; object-fit: cover; opacity: 0;
                transition: opacity var(--t) var(--ease); }
  .athumb img.ld { opacity: 1; }
  .fchips { display: flex; flex-wrap: wrap; gap: var(--sp-15); margin: var(--sp-15) 0 var(--sp-05); }
  .fchip { display: inline-flex; align-items: center; gap: var(--sp-15); max-width: 240px; min-width: 0;
           background: var(--panel); border: 1px solid var(--line); border-radius: var(--r-pill);
           padding: var(--sp-1) var(--sp-25); font-size: var(--fs-sm); color: var(--ink); text-decoration: none;
           transition: border-color var(--t-fast); }
  a.fchip:hover { border-color: var(--gold); }
  .fchip .fname { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; min-width: 0; }
  .fchip .ficon { flex: none; }
  .fchip .fdir, .fchip .fsize { flex: none; color: var(--quiet); font-size: var(--fs-2xs);
                                font-family: var(--mono); }
  .fchip.gone { opacity: .5; }
  /* a video: its still, a play badge, its length -- the viewer plays it */
  .athumb.vtile { position: relative; cursor: pointer; background: var(--sunken); }
  .vtile .vplay { position: absolute; left: 50%; top: 50%; transform: translate(-50%, -50%);
                  width: 34px; height: 34px; border-radius: 50%; display: flex; align-items: center;
                  justify-content: center; padding-left: 3px; background: var(--viewer-btn); color: var(--viewer-ink);
                  box-shadow: 0 0 0 1.5px var(--viewer-ink);
                  font-size: var(--fs-md); line-height: 1; pointer-events: none; }
  .vtile .vdur { position: absolute; right: var(--sp-05); bottom: var(--sp-05); padding: 1px var(--sp-1);
                 border-radius: var(--r-sm); background: var(--viewer-btn); color: var(--viewer-ink);
                 font: var(--fw-semi) var(--fs-2xs)/1.3 var(--mono); pointer-events: none; }
  .fchip .ftype { flex: none; color: var(--muted); font-size: var(--fs-2xs); font-family: var(--mono);
                  border: 1px solid var(--line); border-radius: var(--r-sm); padding: 0 var(--sp-05); }
  /* the thread's files, newest first: a drawer from the right (a sheet from
     the bottom on a phone), sliding by transform */
  #attdrawer { position: fixed; inset: 0; z-index: 46; background: transparent; visibility: hidden;
               transition: background-color var(--t) var(--ease), visibility 0s linear var(--t); }
  #attdrawer.open { background: var(--scrim); visibility: visible; transition-delay: 0s; }
  #attdrawer .box { position: absolute; top: 0; right: 0; bottom: 0; width: min(440px, 100%);
                    background: var(--bg); border-left: 1px solid var(--line);
                    display: flex; flex-direction: column; transform: translateX(100%);
                    transition: transform var(--t) var(--ease); }
  #attdrawer.open .box { transform: none; }
  #attdrawer .dhead { display: flex; align-items: center; gap: var(--sp-2); padding: var(--sp-3) var(--sp-35);
                      border-bottom: 1px solid var(--line); }
  #attdrawer .dhead h2 { flex: 1; margin: 0; font-size: var(--fs-lg); }
  #drawerbody { overflow-y: auto; overscroll-behavior: contain; padding: var(--sp-1) var(--sp-35)
                calc(var(--sp-4) + env(safe-area-inset-bottom)); }
  #drawerbody h3 { font-size: var(--fs-sm); letter-spacing: .5px; text-transform: uppercase;
                   color: var(--quiet); margin: var(--sp-35) 0 var(--sp-2); font-weight: var(--fw-semi); }
  .dn { color: var(--quiet); font-weight: var(--fw-regular); }
  .dgrid { display: grid; grid-template-columns: repeat(auto-fill, minmax(92px, 1fr)); gap: var(--sp-15); }
  .dgrid .athumb { width: auto; height: auto; aspect-ratio: 1; }
  .dlist { list-style: none; margin: 0; padding: 0; }
  .dlist li { display: flex; align-items: center; justify-content: space-between; gap: var(--sp-2);
              padding: var(--sp-1) 0; border-bottom: 1px solid var(--line2); min-width: 0; }
  .dlist .fchip { max-width: 70%; }
  .dlist .dwhen { font-size: var(--meta-fs); color: var(--quiet); white-space: nowrap; }
  /* a file the page cannot show: its sheet (name, type, size, where it came
     from; Share/Save, Open in Safari, Download) -- never a navigation, which
     in the home-screen app would leave no way back. Above the viewer. */
  #filesheet { position: fixed; inset: 0; z-index: 65; background: var(--scrim); display: none;
               align-items: center; justify-content: center; padding: var(--sp-5); }
  #filesheet.open { display: flex; }
  #filesheet .fsbox { background: var(--bg); border: 1px solid var(--gold); border-radius: var(--r-lg);
                      width: min(460px, 100%); max-height: 84vh; overflow-y: auto; padding: var(--sp-5); }
  #filesheet .fshead { display: flex; gap: var(--sp-3); align-items: flex-start; }
  #filesheet .fsicon { font-size: var(--fs-2xl); line-height: 1; }
  #filesheet h3 { margin: 0; font-size: var(--fs-lg); overflow-wrap: anywhere; flex: 1; }
  #filesheet .fsmeta { display: grid; grid-template-columns: auto 1fr; gap: var(--sp-1) var(--sp-3);
                       margin: var(--sp-35) 0 0; font-size: var(--fs-md); }
  #filesheet .fsmeta dt { color: var(--muted); }
  #filesheet .fsmeta dd { margin: 0; overflow-wrap: anywhere; }
  #filesheet .fsnote { color: var(--muted); font-size: var(--fs-sm); margin-top: var(--sp-3); }
  #filesheet .acts { display: flex; flex-wrap: wrap; gap: var(--sp-2); margin-top: var(--sp-35); }
  #filesheet .err { color: var(--bad); font-size: var(--fs-sm); margin-top: var(--sp-2); }
  #filesheet .acts a.ghost { border: 1px solid var(--line); border-radius: var(--r-md); padding: var(--sp-15) var(--sp-3);
                             font-size: var(--fs-md); text-decoration: none; display: inline-flex;
                             align-items: center; justify-content: center; }
  #filesheet .acts button[disabled] { opacity: .6; }
  /* Talk mode: a call with the thread -- what was heard and said, and one
     big button. Full screen on a phone; a column down the middle on a laptop. */
  #talkview { position: fixed; inset: 0; z-index: 66; background: var(--bg); display: none;
              justify-content: center; overscroll-behavior: contain; }
  #talkview.open { display: flex; }
  #talkview .tkbox { display: flex; flex-direction: column; width: min(calc(var(--sp-8) * 16), 100%);
                     height: 100dvh; box-sizing: border-box;
                     padding: env(safe-area-inset-top) var(--sp-4) env(safe-area-inset-bottom); }
  #talkview .tkhead { display: flex; align-items: center; gap: var(--sp-2); padding: var(--sp-3) 0; }
  #talkview .tkhead button { min-width: var(--tap, 36px); min-height: var(--tap, 36px); border-radius: var(--r-pill);
                             border: 0; background: var(--fill-1); color: var(--gold);
                             font-size: var(--fs-xl); line-height: 1; }
  #talkview .tktitle { display: flex; flex-direction: column; min-width: 0; flex: 1; }
  #talkview .tktitle b { font-size: var(--fs-lg); }
  #talkview .tktitle span { color: var(--muted); font-size: var(--fs-sm); overflow: hidden;
                            text-overflow: ellipsis; white-space: nowrap; }
  #tklog { flex: 1; overflow-y: auto; display: flex; flex-direction: column; gap: var(--sp-2);
           padding: var(--sp-2) 0; overscroll-behavior: contain; }
  /* flex: none and a fit-content width: in a scrolling column WebKit otherwise
     sizes a bubble that may break anywhere to one letter's width */
  #tklog .tk { flex: none; width: fit-content; max-width: 85%; box-sizing: border-box;
               padding: var(--bubble-pad, var(--sp-2) var(--sp-3)); border-radius: var(--r-lg);
               font-size: var(--fs-base); overflow-wrap: break-word; }
  #tklog .tk.tku { align-self: flex-end; background: var(--silk); color: var(--on-silk); }
  #tklog .tk.tks { align-self: flex-start; background: var(--panel); border: 1px solid var(--line); }
  #tklog .tk.tkn { align-self: flex-start; color: var(--muted); font-style: italic; font-size: var(--fs-sm);
                  padding: 0 var(--sp-3); }
  #tklog .tk.tkn.bad { color: var(--bad); font-style: normal; }
  #tklog .tkempty { color: var(--muted); text-align: center; margin: auto 0; font-size: var(--fs-md); }
  #talkview .tkstate { text-align: center; color: var(--muted); font-size: var(--fs-md); min-height: 1.4em;
                       margin-top: var(--sp-2); }
  #talkview .tkstate.bad { color: var(--bad); }
  #talkview .tkorb { display: block; margin: var(--sp-3) auto var(--sp-2); width: calc(var(--sp-8) * 3.5);
                     height: calc(var(--sp-8) * 3.5); border-radius: 50%; border: 1px solid var(--line);
                     background: var(--panel); color: var(--ink); font-size: var(--fs-lg);
                     font-weight: var(--fw-semi); }
  #talkview .tkorb.incall { background: var(--accent); color: var(--on-accent); border-color: var(--accent-deep); }
  #talkview .tkorb.listening { box-shadow: 0 0 0 var(--sp-15) var(--accent-soft); }
  #talkview .tkorb.speaking { box-shadow: 0 0 0 var(--sp-15) var(--accent-line); }
  /* Stop: as wide as the column, right above the call button, while there
     is a reply to stop (half-duplex: tapping is how you interrupt). */
  #talkview .tkstop { display: block; width: 100%; min-height: calc(var(--tap, 36px) * 1.6); margin-top: var(--sp-2);
                      border-radius: var(--r-pill); border: 0; background: var(--bad); color: var(--on-accent);
                      font-size: var(--fs-lg); font-weight: var(--fw-semi); }
  #talkview .tkstop[hidden] { display: none; }
  /* Mute, and Hold to talk: the bottom of the column, where the thumb is,
     while in a call. Muted is red and says so; held, the bar lights up. In
     a call the round button (End) gets smaller, out of the thumb's way. */
  #talkview .tkbig { display: block; width: 100%; margin-top: var(--sp-2); border-radius: var(--r-lg);
                     border: 1px solid var(--line); background: var(--fill-1); color: var(--ink);
                     min-height: calc(var(--tap, 36px) * 1.75); font-size: var(--fs-xl); font-weight: var(--fw-semi);
                     user-select: none; -webkit-user-select: none; -webkit-touch-callout: none;
                     touch-action: manipulation; }
  #talkview .tkbig[hidden] { display: none; }
  #talkview .tkmute.on { background: var(--bad); border-color: var(--bad); color: var(--on-bad); }
  #talkview .tkhold { min-height: calc(var(--tap, 36px) * 3); touch-action: none; }
  #talkview .tkhold.on { background: var(--accent); border-color: var(--accent-deep); color: var(--on-accent);
                         box-shadow: 0 0 0 var(--sp-15) var(--accent-soft); }
  #talkview .tkbig small { display: block; font-size: var(--fs-sm); font-weight: normal; opacity: .85; }
  #talkview .tkorb.small { width: calc(var(--sp-8) * 2.25); height: calc(var(--sp-8) * 2.25); font-size: var(--fs-md); }
  #talkview .tkbig, #talkview .tkset { flex: none; }
  /* Talk's settings (⚙): how it listens, and muting after each message. */
  #talkview .tkhead .tksetbtn.on { color: var(--accent); }
  #talkview .tkset { border: 1px solid var(--line); border-radius: var(--r-lg); background: var(--panel);
                     padding: var(--sp-2) var(--sp-3); margin-bottom: var(--sp-2); font-size: var(--fs-sm); }
  #talkview .tkset[hidden] { display: none; }
  #talkview .tkset h4 { margin: 0 0 var(--sp-1); font-size: var(--fs-sm); color: var(--muted); font-weight: var(--fw-semi); }
  #talkview .tkseg { display: flex; gap: var(--sp-2); }
  #talkview .tkseg button { flex: 1; min-height: var(--tap, 36px); border-radius: var(--r-pill);
                            border: 1px solid var(--line); background: var(--fill-1); color: var(--ink);
                            font-size: var(--fs-sm); }
  #talkview .tkseg button[aria-checked="true"] { background: var(--accent); border-color: var(--accent-deep);
                                                 color: var(--on-accent); }
  #talkview .tkset label { display: flex; align-items: center; justify-content: space-between; gap: var(--sp-2);
                           margin-top: var(--sp-2); min-height: var(--tap, 36px); }
  #talkview .tkset label input { width: auto; min-width: var(--sp-5); min-height: var(--sp-5); }
  #talkview .tkset label:has(input:disabled) { opacity: .5; }
  #talkview .tkset p { margin: var(--sp-1) 0 0; color: var(--quiet); font-size: var(--fs-xs); }
  /* iOS's switch, clicked for its tick of haptic feedback (talkHaptic): out
     of sight, and out of the way of taps. */
  #talkview .tkhaptic { position: absolute; width: 1px; height: 1px; overflow: hidden; opacity: 0;
                        pointer-events: none; }
  /* The controls keep their size; the log, and the debug overlay, give way. */
  #talkview .tkstate, #talkview .tkstop, #talkview .tkorb, #talkview .tktimes, #talkview .tknote { flex: none; }
  #tkdebug label.tkchk { grid-template-columns: 1fr auto; align-items: center; }
  #tkdebug label.tkchk input { grid-column: auto; width: auto; min-height: var(--tap, 36px); }
  #talkview .tknote { text-align: center; color: var(--quiet); font-size: var(--fs-xs); margin-bottom: var(--sp-2); }
  #talkview .tktimes { text-align: center; color: var(--quiet); font: var(--fs-2xs) var(--mono); min-height: 1.2em;
                        margin-bottom: var(--sp-2); }
  /* Talk's debug overlay (talkDebug): a meter of the mic's level against the
     thresholds, sliders for them, and each stage's timing -- for tuning on
     the phone. Over the log, so the button stays where the thumb is. */
  #talkview .tkhead .tkdbg { font: var(--fs-xs) var(--mono); padding: 0 var(--sp-25); color: var(--muted); }
  #talkview .tkhead .tkdbg.on { color: var(--accent); }
  #tkdebug { flex: 0 1 auto; min-height: 0; max-height: 40dvh; overflow-y: auto; overscroll-behavior: contain; margin-bottom: var(--sp-2);
             border: 1px solid var(--line); border-radius: var(--r-lg); background: var(--panel);
             padding: var(--sp-2) var(--sp-3); font: var(--fs-2xs) var(--mono); color: var(--ink); }
  #tkdebug[hidden] { display: none; }
  #tkdebug .tkmeter { position: relative; height: var(--sp-3); border-radius: var(--r-pill);
                      background: var(--fill-1); overflow: hidden; margin: var(--sp-1) 0; }
  #tkdebug .tkmeter i { position: absolute; inset: 0 auto 0 0; width: 0; background: var(--accent-line); }
  #tkdebug .tkmeter i.hot { background: var(--accent); }
  #tkdebug .tkmeter b { position: absolute; top: 0; bottom: 0; width: 2px; background: var(--ink); }
  #tkdebug .tkmeter b.off { background: var(--muted); }
  #tkdebug .tkmeter b.boost { background: var(--bad); }
  #tkdebug label { display: grid; grid-template-columns: 1fr auto; gap: 0 var(--sp-2); margin-top: var(--sp-1); }
  #tkdebug label input { grid-column: 1 / -1; width: 100%; min-height: var(--tap, 36px); }
  #tkdebug .tkdrow { display: flex; flex-wrap: wrap; gap: var(--sp-2); margin: var(--sp-2) 0; }
  #tkdebug .tkdrow button, #tkdebug select { min-height: var(--tap, 36px); border-radius: var(--r-pill);
                      border: 1px solid var(--line); background: var(--fill-1); color: var(--ink);
                      font: var(--fs-xs) var(--sans, inherit); padding: 0 var(--sp-3); }
  #tkdebug table { border-collapse: collapse; width: 100%; }
  #tkdebug td { padding: 0 var(--sp-1); vertical-align: top; overflow-wrap: anywhere; }
  #tkdebug td:last-child { text-align: right; }
  #tkdebug summary { margin-top: var(--sp-2); color: var(--muted); min-height: var(--tap, 36px);
                     display: flex; align-items: center; }
  #tkdebug h4 { margin: var(--sp-2) 0 0; font-size: var(--fs-2xs); color: var(--muted); font-weight: var(--fw-semi); }
  /* the viewer: one image or video at the screen's size */
  #mview { position: fixed; inset: 0; z-index: 60; background: var(--viewer); display: flex;
           flex-direction: column; opacity: 0; visibility: hidden; overscroll-behavior: contain;
           transition: opacity var(--t) var(--ease), visibility 0s linear var(--t); }
  #mview.open { opacity: 1; visibility: visible; transition-delay: 0s; }
  #mviewstage { flex: 1; min-height: 0; display: flex; align-items: center; justify-content: center;
                padding: calc(56px + env(safe-area-inset-top)) 0 calc(var(--sp-3) + env(safe-area-inset-bottom));
                transition: transform var(--t-fast) var(--ease); }
  #mviewstage img { max-width: 100%; max-height: 100%; object-fit: contain; touch-action: none;
                    user-select: none; -webkit-user-select: none; -webkit-touch-callout: none;
                    transform-origin: center; transition: transform var(--t-fast) var(--ease); cursor: zoom-in; }
  #mview.zoomed #mviewstage img { cursor: grab; }
  #mviewstage video { width: 100%; height: 100%; object-fit: contain; background: var(--viewer);
                      touch-action: manipulation; }
  #mview .vbar { position: absolute; top: 0; left: 0; right: 0; z-index: 1; display: flex; gap: var(--sp-1);
                 align-items: center; padding: max(var(--sp-25), env(safe-area-inset-top)) var(--sp-3) var(--sp-25);
                 background: linear-gradient(var(--viewer-fade), transparent); }
  #mview .vbar { color: var(--viewer-ink); }
  #mviewname { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis;
               white-space: nowrap; font-size: var(--fs-md); }
  #mview .vbtn { color: var(--viewer-ink); background: transparent; border: 0; min-height: 44px; min-width: 44px;
                 padding: 0 var(--sp-15); border-radius: var(--r-md); display: inline-flex; align-items: center;
                 justify-content: center; gap: var(--sp-1); text-decoration: none; font: inherit;
                 font-size: var(--fs-md); cursor: pointer; }
  #mview .vbtn:hover { background: var(--viewer-btn); }
  #mviewname .dn { color: var(--viewer-ink); opacity: .6; }
  #mview .vbtn svg { width: 22px; height: 22px; flex: none; }
  #mview .vnav { position: absolute; top: 50%; z-index: 1; transform: translateY(-50%); font-size: var(--fs-glyph);
                 background: var(--viewer-btn); border: 0; color: var(--viewer-ink); width: 44px; height: 64px;
                 border-radius: var(--r-md); cursor: pointer; }
  #mview .vprev { left: 8px; } #mview .vnext { right: 8px; }
  /* the way down, when new messages arrive while reading further up */
  #jumppill { position: absolute; bottom: calc(100% + 10px); left: 50%; z-index: 7;
              transform: translate(-50%, 8px) scale(.96); opacity: 0; pointer-events: none;
              background: var(--panel); color: var(--ink); border: 1px solid var(--gold);
              border-radius: var(--r-xl); min-height: 34px; padding: 0 var(--sp-35); font: inherit;
              font-size: var(--fs-md); box-shadow: var(--el-2); white-space: nowrap; cursor: pointer;
              visibility: hidden;      /* hidden is out of the tab order and the a11y tree */
              transition: opacity var(--t) var(--ease), transform var(--t) var(--ease),
                          visibility 0s linear var(--t); }
  #jumppill.show { opacity: 1; transform: translate(-50%, 0); pointer-events: auto;
                   visibility: visible; transition-delay: 0s; }

  /* composer: pinned to the bottom of the thread, clear of the home indicator */
  #composer { flex: none; display: none; flex-direction: column; gap: var(--sp-15); padding-top: var(--sp-25);
              border-top: 1px solid var(--line); margin-top: var(--sp-2);
              position: sticky; bottom: 0; z-index: 5; background: var(--bg);
              padding-bottom: max(var(--sp-25), env(safe-area-inset-bottom)); }
  #composer .crow button.act { transition: transform var(--t-fast) var(--ease),
                                           filter var(--t-fast) var(--ease); }
  #composer .crow button.act:active { transform: scale(.92); filter: brightness(.9); }
  #composer .crow { display: flex; gap: var(--sp-2); align-items: flex-end; }
  label.attach { display: inline-flex; align-items: center; justify-content: center;
                 cursor: pointer; font-size: var(--fs-lg); padding: var(--sp-15) var(--sp-25); min-width: 44px;
                 min-height: 44px; }
  label.attach input { display: none; }
  #chips, .tform .chips { display: flex; flex-wrap: wrap; gap: var(--sp-15); }
  /* Quick replies in the operator's thread: one row, scrolled sideways when
     it is wider than the screen, never wrapped onto a second. */
  #quick { display: flex; gap: var(--sp-15); overflow-x: auto; flex-wrap: nowrap;
           scrollbar-width: none; -webkit-overflow-scrolling: touch; }
  #quick[hidden] { display: none; }
  #quick::-webkit-scrollbar { display: none; }
  #quick button.qr { flex: none; white-space: nowrap; background: var(--panel); color: var(--ink);
                     border: 1px solid var(--line); border-radius: var(--r-xl); cursor: pointer;
                     font-size: var(--fs-sm); padding: var(--sp-1) var(--sp-25); min-height: 32px;
                     transition: transform var(--t-fast) var(--ease); }
  #quick button.qr:hover { border-color: var(--gold); }
  #quick button.qr:focus-visible { outline: 2px solid var(--gold); outline-offset: 1px; }
  #quick button.qr:active { transform: scale(.95); }
  .chip { display: inline-flex; gap: var(--sp-15); align-items: center; background: var(--panel);
          border: 1px solid var(--line); border-radius: var(--r-lg); padding: var(--sp-05) var(--sp-1) var(--sp-05) var(--sp-25);
          font-size: var(--fs-sm); font-family: var(--mono); max-width: 100%; }
  .chip .cname { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 200px; }
  .chip .fsize { color: var(--quiet); font-size: var(--fs-2xs); white-space: nowrap; }
  .chip .cpv { width: 24px; height: 24px; border-radius: var(--r-xs); object-fit: cover; flex: none;
               margin-left: -6px; }
  .chip button { background: none; border: 0; color: var(--muted); cursor: pointer;
                 font-size: var(--fs-base); padding: 0 var(--sp-15); }
  /* the live end of the open thread: what was just sent, and what it is doing */
  #tlive .msg.out .bubble { opacity: .82; }
  #tlive .msg.out .fchips { justify-content: flex-end; }
  #tlive .state { font-size: var(--fs-sm); color: var(--muted); margin-top: var(--sp-1); }
  #tearlier { display: flex; justify-content: center; padding: var(--sp-2) 0; }
  #tearlier:empty { display: none; }
  #tlive .state.bad { color: var(--bad); }
  #tlive .note .bubble { background: transparent; border: 1px dashed var(--line);
                         font-size: var(--fs-md); }
  .listtop { display: flex; gap: var(--sp-2); padding: var(--sp-25) var(--sp-25) 0; }
  .listtop button { flex: 1; }
  /* The home screen: Needs you, everything waiting on you (renderInbox).
     Above the stats in main on a laptop while no thread is open; on a phone,
     the first of the list column's two tabs. */
  #inboxphone { display: none; }
  #homecount { margin-left: var(--sp-15); font-family: var(--mono); font-size: var(--fs-xs); color: var(--gold); }
  body:not(.reading) #homebtn { border-color: var(--accent-line); color: var(--gold); }
  body.reading #inbox { display: none; }
  .inbox { margin-bottom: var(--sp-4); }
  .inbox .ihd { display: flex; align-items: baseline; gap: var(--sp-2); margin: 0 0 var(--sp-2); }
  .inbox .ihd h3 { margin: 0; font-size: var(--fs-lg); font-weight: var(--fw-semi); }
  .inbox .ihd .n { color: var(--muted); font-size: var(--fs-sm); }
  .inbox .igroup { margin-bottom: var(--sp-35); }
  .inbox .igroup > h4 { margin: 0 0 var(--sp-15); font-size: var(--fs-sm); font-weight: var(--fw-semi);
                        color: var(--gold); text-transform: uppercase; letter-spacing: .06em; }
  .inbox .igroup > h4 .n { color: var(--muted); margin-left: var(--sp-1); }
  .icard { background: var(--panel); border: 1px solid var(--line); border-radius: var(--r-md);
           padding: var(--sp-25) var(--sp-3); margin-bottom: var(--sp-2);
           min-width: 0; overflow-wrap: anywhere; }
  .icard.k-failed { border-left: 3px solid var(--bad); }
  .icard.k-approval, .icard.k-plan { border-left: 3px solid var(--gold); }
  .icard.k-question, .icard.k-findings, .icard.k-landing, .icard.k-stranded { border-left: 3px solid var(--info); }
  .icard .ihead { display: flex; align-items: center; gap: var(--sp-2); font-size: var(--fs-2xs);
                  font-family: var(--mono); color: var(--muted); }
  .icard .ikind { border-radius: var(--r-xs); padding: 1px var(--sp-15); background: var(--fill-2); }
  .icard .ikind.k-failed { background: var(--bad-soft); color: var(--bad); }
  .icard .ikind.k-approval, .icard .ikind.k-plan, .icard .ikind.k-proposal { background: var(--accent-soft); color: var(--gold); }
  .icard .ikind.k-question, .icard .ikind.k-findings, .icard .ikind.k-landing, .icard .ikind.k-stranded { background: var(--info-soft); color: var(--info); }
  .icard .iage { margin-left: auto; }
  /* One line, never wider than the card: a long kind, project or plan id is
     cut with an ellipsis (its full text is under Details / its page); the
     age and the × keep their room. */
  .icard .ihead { min-width: 0; }
  .icard .ihead > span { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .icard .ihead > .iage, .icard .ihead > button { flex: none; }
  .icard .ihead > .ikind { flex: 0 0 auto; max-width: 50%; }
  .icard .tt { font-weight: var(--fw-semi); margin-top: var(--sp-1); overflow-wrap: anywhere; }
  .icard .tt.open { cursor: pointer; }
  .icard .tt.open:hover { color: var(--gold); }
  .icard .iline { color: var(--muted); font-size: var(--fs-sm); margin-top: var(--sp-05); overflow-wrap: anywhere; }
  .icard .irec { margin-top: var(--sp-15); font-size: var(--fs-sm); color: var(--ink);
                 background: var(--accent-soft); border: 1px solid var(--accent-line);
                 border-radius: var(--r-sm); padding: var(--sp-1) var(--sp-2); overflow-wrap: anywhere; }
  .icard .irec b { color: var(--gold); }
  .icard .acts { margin-top: var(--sp-2); display: flex; gap: var(--sp-15); flex-wrap: wrap; }
  .icard .acts button { font-size: var(--fs-sm); }
  .icard .acts button.rec { box-shadow: 0 0 0 2px var(--accent-line); }
  /* Needs you in three sections (inbox.SECTIONS): Decide, Do, FYI. A card
     says what the item is, why it matters and what happens if ignored, in
     plain words (plain.py); its raw title is under Details. The operator's
     suggestion is the card's one primary button. */
  .inbox .itools { display: flex; gap: var(--sp-15); flex-wrap: wrap; margin: 0 0 var(--sp-25); }
  .inbox .itools button { font-size: var(--fs-sm); }
  .inbox .itools button[disabled] { opacity: .5; cursor: default; }
  .inbox .isecnav { display: flex; gap: var(--sp-15); margin: 0 0 var(--sp-3); flex-wrap: wrap; }
  .inbox .ichip { border-radius: var(--r-pill); font-size: var(--fs-sm); min-height: var(--tap); }
  .inbox .ichip b { color: var(--ink); margin-left: var(--sp-1); }
  .inbox .isec { margin-bottom: var(--sp-4); }
  .inbox .isec > h4 { margin: 0; font-size: var(--fs-sm); font-weight: var(--fw-semi);
                      color: var(--gold); text-transform: uppercase; letter-spacing: .06em; }
  .inbox .isec > h4 .n { color: var(--muted); margin-left: var(--sp-1); }
  .inbox .isays { font-size: var(--fs-xs); color: var(--muted); margin: 0 0 var(--sp-2); }
  .icard.s-decide { border-left: 3px solid var(--gold); }
  .icard.s-do { border-left: 3px solid var(--info); }
  .icard.s-fyi { border-left: 3px solid var(--line); }
  .icard.s-decide.k-failed { border-left-color: var(--bad); }
  .icard .iproj { font-family: var(--mono); }
  .icard .iwhat { font-weight: var(--fw-semi); margin-top: var(--sp-1); overflow-wrap: anywhere; }
  .icard .iwhat.pending { font-weight: var(--fw-medium); }
  .icard .ipl { font-size: var(--fs-sm); margin-top: var(--sp-05); overflow-wrap: anywhere; }
  .icard .ipl b { color: var(--muted); font-weight: var(--fw-medium); }
  .icard .isteps { margin: var(--sp-15) 0 0; padding-left: var(--sp-5); font-size: var(--fs-sm); }
  .icard .isteps li { margin-bottom: var(--sp-05); overflow-wrap: anywhere; }
  .icard .irow { margin-top: var(--sp-2); display: flex; align-items: center; gap: var(--sp-2); flex-wrap: wrap; }
  .icard .irow .irec { margin: 0; flex: 1 1 12em; background: none; border: 0; padding: 0; color: var(--muted); }
  .icard .ilater { margin-left: auto; position: relative; }
  .icard .ilater > summary { list-style: none; cursor: pointer; color: var(--muted); font-size: var(--fs-sm);
                             border: 1px solid var(--line); border-radius: var(--r-sm); padding: var(--sp-1) var(--sp-25);
                             min-height: var(--tap); display: flex; align-items: center; }
  .icard .ilater > summary::-webkit-details-marker { display: none; }
  .icard .ilater .ilpop { position: absolute; right: 0; bottom: calc(100% + var(--sp-1)); z-index: 5;
                          background: var(--panel); border: 1px solid var(--line); border-radius: var(--r-sm);
                          box-shadow: var(--el-2); display: flex; flex-direction: column; min-width: 13em; }
  .icard .ilater .ilpop button { border: 0; border-radius: 0; text-align: left; min-height: var(--tap); }
  .icard .iraw { margin-top: var(--sp-15); font-size: var(--fs-xs); color: var(--muted); }
  .icard .iraw > summary { cursor: pointer; color: var(--muted); font-family: var(--sans); font-size: var(--fs-xs); }
  .icard .iraw .tt { font-size: var(--fs-sm); color: var(--ink); }
  .icard .iraw .iid { font-family: var(--mono); margin-top: var(--sp-05); overflow-wrap: anywhere; }
  .inbox .isnzline { font-size: var(--fs-sm); color: var(--muted); margin: var(--sp-2) 0; }
  .inbox .isnzline .linkish { border: 0; padding: 0; min-height: 0; text-decoration: underline; color: var(--muted); }
  .inbox .isnz { display: flex; gap: var(--sp-2); align-items: center; font-size: var(--fs-sm); padding: var(--sp-1) 0;
                 border-top: 1px solid var(--line); }
  .inbox .isnz .isnzw { flex: 1; min-width: 0; overflow-wrap: anywhere; }
  .inbox .isnz .isnzu { color: var(--muted); font-size: var(--fs-xs); }
  #fbox .bulklist { padding-left: var(--sp-5); font-size: var(--fs-sm); }
  #fbox .bulklist li { margin-bottom: var(--sp-15); overflow-wrap: anywhere; }
  #fbox .bulklist .bproj { color: var(--muted); }
  #fbox .bulklist .bwhy { color: var(--muted); font-size: var(--fs-xs); }
  #fbox .bnote { font-size: var(--fs-sm); color: var(--muted); }
  .opcard .pents { list-style: none; margin: var(--sp-2) 0 0; padding: 0; }
  .opcard .pent { display: flex; gap: var(--sp-2); align-items: flex-start; padding: var(--sp-15) 0;
                 border-top: 1px solid var(--line); }
  .opcard .pent:first-child { border-top: 0; }
  .opcard .pent input { margin-top: 3px; width: 18px; height: 18px; flex: none; }
  .opcard .pbody { min-width: 0; flex: 1; }
  .opcard .pcmd { font-family: var(--mono); font-size: var(--fs-sm); overflow-wrap: anywhere; }
  .opcard .pcmd b { color: var(--gold); margin-right: var(--sp-1); }
  .opcard .pdesc { font-size: var(--fs-sm); margin-top: var(--sp-05); overflow-wrap: anywhere; }
  .opcard .pchg { font-size: var(--fs-sm); color: var(--muted); margin-top: var(--sp-05); overflow-wrap: anywhere; }
  .opcard .pres { font-size: var(--fs-sm); margin-top: var(--sp-1); font-weight: var(--fw-semi); }
  .opcard .pres.ok { color: var(--ok); }
  .opcard .pres.failed { color: var(--bad); }
  .opcard .pres.running, .opcard .pres.queued { color: var(--info); }
  .opcard .ptail { font-family: var(--mono); font-size: var(--fs-2xs); white-space: pre-wrap; overflow-wrap: anywhere;
                  background: var(--fill-2); border-radius: var(--r-xs); padding: var(--sp-1) var(--sp-15);
                  margin: var(--sp-1) 0 0; max-height: 9em; overflow: auto; }
  .opcard .pnote { font-size: var(--fs-sm); color: var(--muted); margin-top: var(--sp-2); overflow-wrap: anywhere; }
  .opcard button[disabled] { opacity: .45; cursor: default; }
  .opcard .px { min-width: var(--tap); min-height: var(--tap); padding: 0; flex: none;
                 font-size: var(--fs-lg); line-height: 1; border: 0; color: var(--muted); }
  .opcard.pline { display: flex; align-items: center; gap: var(--sp-2); padding-top: var(--sp-1);
                  padding-bottom: var(--sp-1); color: var(--muted); font-size: var(--fs-sm); }
  .opcard.pline .plt { flex: 1; min-width: 0; overflow-wrap: anywhere; }
  .opcard.pline .ikind, .opcard.pline .iage { font-family: var(--mono); font-size: var(--fs-2xs); flex: none; }
  #tplan { margin: var(--sp-3) 0; }
  #tplan:empty { display: none; }
  .inbox .iempty { color: var(--muted); font-size: var(--fs-md); padding: var(--sp-6) 0; text-align: center; }
  .inbox .iempty b { display: block; color: var(--ink); font-size: var(--fs-lg); font-weight: var(--fw-semi);
                     margin-bottom: var(--sp-1); }
  #dashm { display: none; margin: var(--sp-2) var(--sp-25) 0; }
  #dashm summary { font-family: inherit; font-size: var(--fs-md); color: var(--ink);
                   background: var(--panel); border: 1px solid var(--line);
                   border-radius: var(--r-md); padding: var(--sp-2) var(--sp-3); }
  #dashphone { border: 1px solid var(--line); border-radius: var(--r-lg); background: var(--panel);
               padding: var(--sp-3); margin-top: var(--sp-15); overflow-x: auto; }
  #composer textarea { flex: 1; background: var(--panel); color: var(--ink);
                       border: 1px solid var(--line); border-radius: var(--r-md);
                       padding: var(--sp-25) var(--sp-3); font: inherit; font-size: var(--fs-base); resize: none;
                       height: 44px; }
  #composer textarea:focus { outline: none; border-color: var(--gold); }

  #searchresults { position: fixed; top: 52px; right: 20px; width: 480px;
                   max-height: 60vh; overflow-y: auto; background: var(--sunken);
                   border: 1px solid var(--line); border-radius: var(--r-md); z-index: 20;
                   display: none; }
  #searchresults .hit { padding: var(--sp-25) var(--sp-3); border-bottom: 1px solid var(--line2);
                        cursor: pointer; font-size: var(--fs-sm); }
  #searchresults .hit:hover { background: var(--panel); }
  #searchresults .hit .k { font-family: var(--mono); font-size: var(--fs-xs); color: var(--gold); }
  #searchresults .hit .ht { font-weight: var(--fw-semi); white-space: nowrap; overflow: hidden;
                            text-overflow: ellipsis; }
  #searchresults .hit .sn { color: var(--muted); margin-top: var(--sp-05); overflow-wrap: anywhere; }
  #searchresults .hit.pick { background: var(--panel); }
  #searchresults .hit.sub { color: var(--muted); cursor: default; }
  #searchresults .hit.more { color: var(--gold); font-size: var(--fs-xs); }
  #searchresults mark { background: color-mix(in srgb, var(--gold) 35%, transparent); color: var(--ink);
                        border-radius: var(--r-xs); padding: 0 1px; }
  #searchresults .sg { position: sticky; top: 0; background: var(--sunken); z-index: 1;
                       padding: var(--sp-2) var(--sp-3) var(--sp-1); font-size: var(--fs-xs);
                       text-transform: uppercase; letter-spacing: .06em; color: var(--muted);
                       border-bottom: 1px solid var(--line2); }
  #searchresults .sg .sub { text-transform: none; letter-spacing: 0; }
  /* A deploy landed while this page was open (see "--- updates ---"). */
  #updbar { position: fixed; top: calc(10px + env(safe-area-inset-top)); left: 50%;
            transform: translateX(-50%); z-index: 60; display: none; align-items: center;
            background: var(--gold); color: var(--bg); border-radius: var(--r-pill);
            box-shadow: var(--el-3); white-space: nowrap; }
  #updbar button { background: transparent; color: inherit; border: 0; font: inherit; cursor: pointer;
                   min-height: var(--tap, 36px); }
  #updbar .updgo { padding: var(--sp-2) var(--sp-2) var(--sp-2) var(--sp-4); font-weight: var(--fw-semi); }
  #updbar .updx { padding: 0 var(--sp-3); min-width: var(--tap, 36px); font-size: var(--fs-md); }
  #updbar.on { display: flex; }
  #toast { position: fixed; bottom: 18px; left: 50%; transform: translateX(-50%);
           background: var(--sunken); border: 1px solid var(--gold); color: var(--ink);
           border-radius: var(--r-md); padding: var(--sp-2) var(--sp-4); font-size: var(--fs-md); display: none; z-index: 30; }

  #taskmodal { position: fixed; inset: 0; background: var(--scrim); z-index: 40;
               display: none; align-items: flex-start; justify-content: center; padding: 60px var(--sp-5); }
  #taskmodal .box { background: var(--bg); border: 1px solid var(--line); border-radius: var(--r-lg);
                    width: min(860px, 100%); max-height: 80vh; overflow: auto; padding: var(--sp-6) var(--sp-6); }
  #taskmodal h2 { margin: 0 0 var(--sp-1); font-size: var(--fs-lg); }
  #taskmodal .hint { color: var(--muted); font-size: var(--fs-md); margin-bottom: var(--sp-35); }
  .seg { display: inline-flex; border: 1px solid var(--line); border-radius: var(--r-md); overflow: hidden; }
  .seg button { background: none; border: 0; color: var(--muted); font: inherit; font-size: var(--fs-sm);
                padding: var(--sp-1) var(--sp-3); cursor: pointer; }
  .seg button.on { background: var(--accent-soft); color: var(--gold); }
  #taskbadge { margin-left: var(--sp-15); font-size: var(--fs-2xs); font-family: var(--mono);
               background: var(--bad); color: var(--on-bad); border-radius: var(--r-md); padding: 1px var(--sp-15); }
  #taskbadge:empty { display: none; }
  .task { display: flex; align-items: baseline; gap: var(--sp-25); padding: var(--sp-25) var(--sp-05);
          border-bottom: 1px solid var(--line); font-size: var(--fs-md); }
  .task .st { font-family: var(--mono); font-size: var(--fs-2xs); border-radius: var(--r-xs);
              padding: 1px var(--sp-2); flex: none; }
  .st-proposed { background: var(--accent-soft); color: var(--gold); }
  .st-awaiting_approval, .st-needs_input { background: var(--info-soft); color: var(--info); }
  .st-failed { background: var(--bad-soft); color: var(--bad); }
  .st-running { background: var(--ok-soft); color: var(--ok); }
  .st-queued, .st-done, .st-cancelled, .st-blocked { background: var(--fill-2); color: var(--muted); }
  .task .tt { flex: 1; }
  .task .sub { color: var(--muted); font-size: var(--fs-xs); font-family: var(--mono); }
  .task .proj { color: var(--gold); }
  /* The disclosure holding the goal. Shut by default -- fifty proposals each
     showing three thousand characters is only a different way of being
     unreadable -- but one click away, because Accept and Dismiss both cost
     real money and the title is a sentence fragment. */
  .task .more > summary { cursor: pointer; list-style-position: outside; }
  .task .more > summary::marker { color: var(--muted); }
  .task .goal { margin: var(--sp-2) 0 0; padding: var(--sp-2) var(--sp-25); max-height: 360px; overflow-y: auto;
                white-space: pre-wrap; word-break: break-word;
                font-family: var(--mono); font-size: var(--fs-xs); line-height: 1.5;
                color: var(--ink); background: var(--fill-2); border-radius: var(--r-sm); }
  /* Why it stopped wears the same treatment as a flagged review: both answer
     "what happened here" for a row that is asking you to decide something. */
  .task .rev, .task .why { margin-top: var(--sp-15); font-size: var(--fs-xs); line-height: 1.45; color: var(--ink);
               background: var(--bad-soft); border-left: 2px solid var(--bad);
               border-radius: 0 var(--r-xs) var(--r-xs) 0; padding: var(--sp-15) var(--sp-25); }
  /* A passed review is not a warning, so it does not wear the flagged colour --
     but it still shows, because it can carry what the reviewer found anyway. */
  .task .rev.ok { background: var(--ok-soft); border-left-color: var(--ok); }
  .task .rev ul { margin: var(--sp-1) 0 0; padding-left: var(--sp-4); }
  .task .rev .lbl { display: block; margin-top: var(--sp-15); color: var(--muted);
                    font-size: var(--fs-xs); }
  .task .rev .filed { font-family: var(--mono); color: var(--muted); font-size: var(--fs-xs); }
  .task .land { margin-top: var(--sp-15); font-size: var(--fs-xs); line-height: 1.45;
                font-family: var(--mono); color: var(--muted); }
  .task .land.bad { color: var(--bad); }
  .task .land.ok { color: var(--ok); }
  .task .land .d { color: var(--muted); font-family: var(--mono); font-size: var(--fs-2xs);
                   white-space: pre-wrap; margin-top: var(--sp-1); }
  /* Tasks: the list on the first screen. Projects are chips with what each
     has in the view (renderTaskChips); a branch never merged, or a checkout
     holding files, is one sideways line above the list; spend, the nightly
     review and + New project are the footer. */
  #tprojchips { display: flex; gap: var(--sp-15); overflow-x: auto; scrollbar-width: none;
                overscroll-behavior-x: contain; padding: var(--sp-1) 0 var(--sp-25); }
  #tprojchips::-webkit-scrollbar { display: none; }
  #tprojchips button { flex: none; white-space: nowrap; cursor: pointer; font-size: var(--fs-sm);
    background: transparent; color: var(--muted); border: 1px solid var(--line);
    border-radius: var(--r-pill); padding: var(--sp-05) var(--sp-25); }
  #tprojchips button:hover { color: var(--fg); }
  #tprojchips button.on { background: var(--fill-3); color: var(--fg); border-color: var(--muted); }
  #tprojchips button b { font-weight: var(--fw-semi); margin-left: var(--sp-05); }
  #taskmodal #unmerged, #taskmodal #holding { flex-wrap: nowrap; overflow-x: auto; scrollbar-width: none;
    overscroll-behavior-x: contain; margin: 0 0 var(--sp-25); padding: var(--sp-15) var(--sp-25);
    border-radius: var(--r-md); }
  #taskmodal #unmerged::-webkit-scrollbar, #taskmodal #holding::-webkit-scrollbar { display: none; }
  #taskmodal #unmerged:empty, #taskmodal #holding:empty { display: none; }
  #taskmodal #unmerged { background: var(--info-soft); border: 1px solid var(--info-line); }
  #taskmodal #holding { background: var(--accent-soft); border: 1px solid var(--accent-line); }
  #taskmodal #unmerged .nlabel, #taskmodal #holding .nlabel { flex: none; white-space: nowrap; }
  #taskmodal #unmerged .ub { flex: none; display: inline-flex; gap: var(--sp-1); align-items: center; }
  .tfoot { margin-top: var(--sp-4); padding-top: var(--sp-3); border-top: 1px solid var(--line-soft);
           display: flex; flex-direction: column; gap: var(--sp-2); }
  .tfoot #spend:empty, .tfoot #unregistered:empty { display: none; }
  .tfoot .lform { margin: 0; align-items: center; }
  /* the Playground: mocks agents published (mocks.py), each run sandboxed */
  #playmodal { position: fixed; inset: 0; background: var(--scrim); z-index: 40;
               display: none; align-items: flex-start; justify-content: center; padding: var(--sp-8) var(--sp-4); }
  #playmodal .box { background: var(--bg); border: 1px solid var(--line); border-radius: var(--r-lg);
                    width: min(1180px, 100%); max-height: 90vh; overflow: auto; padding: var(--sp-5) var(--sp-5); }
  #playmodal .asof { font: var(--fs-xs) var(--mono); color: var(--muted); font-weight: var(--fw-regular); }
  .pl-bar { display: flex; gap: var(--sp-3); align-items: center; flex-wrap: wrap; margin: 0 0 var(--sp-4); }
  .pl-bar select { background: var(--panel); color: var(--ink); border: 1px solid var(--line);
                   border-radius: var(--r-md); font: inherit; font-size: var(--fs-sm); padding: var(--sp-1) var(--sp-2);
                   min-height: var(--tap); }
  .pl-bar .hint { color: var(--muted); font-size: var(--fs-sm); flex: 1 1 260px; }
  .pl-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(min(300px, 100%), 1fr)); gap: var(--sp-3); }
  .pl-card { display: flex; flex-direction: column; gap: var(--sp-1); text-align: left; background: var(--panel);
             border: 1px solid var(--line); border-radius: var(--r-lg); padding: var(--sp-3) var(--sp-4);
             color: var(--ink); font: inherit; cursor: pointer; min-height: var(--tap); }
  .pl-card:hover { border-color: var(--accent-line); }
  .pl-card .t { font-weight: var(--fw-semi); font-size: var(--fs-base); overflow-wrap: anywhere; }
  .pl-card .m { color: var(--muted); font-size: var(--fs-xs); font-family: var(--mono); overflow-wrap: anywhere; }
  .pl-card .c { color: var(--muted); font-size: var(--fs-sm); }
  .pl-card .pl-kind { color: var(--gold); font-size: var(--fs-xs); }
  /* a .scad/.stl chip: pressing it opens the viewer; ⬇ downloads it */
  .fchip.mchip { padding: 0; gap: 0; }
  .mchip .mopen { display: inline-flex; align-items: center; gap: var(--sp-15); min-width: 0; flex: 1 1 auto;
                  background: none; border: 0; color: inherit; font: inherit; cursor: pointer;
                  padding: var(--sp-1) var(--sp-15) var(--sp-1) var(--sp-25); min-height: var(--tap); }
  .mchip .mdl { flex: none; display: inline-flex; align-items: center; justify-content: center;
                min-width: var(--tap); min-height: var(--tap); text-decoration: none; color: var(--muted);
                border-left: 1px solid var(--line); }
  .mchip:hover { border-color: var(--gold); }
  .mchip .mdl:hover { color: var(--fg); }
  /* a model opening: OpenSCAD's progress, or its words where it failed --
     no version or comments until there is a model */
  #mockview.opening #mvver, #mockview.opening #mvcbtn { display: none; }
  .mv-busy, .mv-err { margin: auto; max-width: min(760px, 100%); padding: var(--sp-5); display: flex;
                      flex-direction: column; gap: var(--sp-3); align-items: center; text-align: center; color: var(--muted); }
  .mv-busy .m, .mv-err .m { font-size: var(--fs-xs); color: var(--quiet); display: block; }
  .mv-err { align-items: stretch; text-align: left; color: var(--ink); }
  .mv-err h3 { margin: 0; color: var(--bad); }
  .mv-err p { margin: 0; }
  .mv-out { margin: 0; max-height: 50vh; overflow: auto; white-space: pre-wrap; overflow-wrap: anywhere;
            font: var(--fs-xs) var(--mono); background: var(--panel); border: 1px solid var(--line);
            border-radius: var(--r-md); padding: var(--sp-3); }
  .mv-err .acts { display: flex; gap: var(--sp-2); flex-wrap: wrap; }
  .mv-err .acts a { display: inline-flex; align-items: center; min-height: var(--tap); text-decoration: none;
                    padding: 0 var(--sp-3); border: 1px solid var(--line); border-radius: var(--r-md); color: var(--ink); }
  /* a 3D model: its viewer fills the stage; widths are a page's */
  #mockview.model #mvwidth { display: none; }
  #mockview:not(.model) .mv-studio { display: none; }
  .mv-studio { display: inline-flex; gap: var(--sp-2); align-items: center; }
  /* links (Studio's URL scheme, a download) drawn as the bar's buttons */
  .mv-studio a { display: inline-flex; align-items: center; min-height: var(--tap); text-decoration: none;
                 border-radius: var(--r-md); padding: 0 var(--sp-3); font-size: var(--fs-md); white-space: nowrap; }
  .mv-studio a.act { background: var(--gold); color: var(--on-accent); font-weight: var(--fw-semi); }
  .mv-studio a.ghost { color: var(--muted); border: 1px solid var(--line); }
  .mv-studio a.ghost:hover { color: var(--ink); border-color: var(--gold); }
  #mockview.model .mv-stage { padding: 0; overflow: hidden; align-items: stretch; }
  #mockview.model .mv-stage iframe { border: 0; border-radius: 0; box-shadow: none; background: transparent; }
  /* a mock open: the whole screen, its toolbar over the running frame */
  #mockview { position: fixed; inset: 0; z-index: 60; background: var(--sunken); display: none;
              flex-direction: column; }
  #mockview.open { display: flex; }
  .mv-bar { display: flex; align-items: center; gap: var(--sp-2); flex-wrap: wrap; background: var(--bg);
            border-bottom: 1px solid var(--line); padding: max(var(--sp-2), env(safe-area-inset-top)) max(var(--sp-3), env(safe-area-inset-right)) var(--sp-2) max(var(--sp-3), env(safe-area-inset-left)); }
  .mv-title { font-weight: var(--fw-semi); flex: 1 1 160px; min-width: 0; overflow: hidden; text-overflow: ellipsis;
              white-space: nowrap; }
  .mv-title .m { color: var(--muted); font: var(--fs-xs) var(--mono); font-weight: var(--fw-regular); }
  .mv-bar select { background: var(--panel); color: var(--ink); border: 1px solid var(--line); border-radius: var(--r-md);
                   font: inherit; font-size: var(--fs-sm); padding: var(--sp-1) var(--sp-2); min-height: var(--tap); }
  .mv-bar .seg button { min-height: var(--tap); }
  .mv-from { font-size: var(--fs-xs); color: var(--muted); }
  .mv-from a { color: var(--gold); cursor: pointer; }
  .mv-body { flex: 1; display: flex; min-height: 0; }
  .mv-stage { flex: 1; overflow: auto; display: flex; justify-content: center; align-items: flex-start; min-width: 0;
              padding: var(--sp-3); }
  .mv-stage iframe { border: 1px solid var(--line); background: white; border-radius: var(--r-md);
                     transform-origin: top left; flex: none; box-shadow: var(--el-2); }
  .mv-side { width: min(340px, 100%); border-left: 1px solid var(--line); background: var(--bg); display: none;
             flex-direction: column; padding: var(--sp-3); gap: var(--sp-2); overflow: auto; }
  #mockview.comments .mv-side { display: flex; }
  .mv-side h3 { margin: 0; font-size: var(--fs-base); }
  .mv-note { background: var(--panel); border: 1px solid var(--line-soft); border-radius: var(--r-md);
             padding: var(--sp-2) var(--sp-25); font-size: var(--fs-sm); white-space: pre-wrap; overflow-wrap: anywhere; }
  .mv-note .m { display: block; color: var(--muted); font: var(--fs-2xs) var(--mono); margin-bottom: var(--sp-05); }
  .mv-side textarea { background: var(--panel); color: var(--ink); border: 1px solid var(--line); border-radius: var(--r-md);
                      font: inherit; font-size: var(--fs-base); min-height: calc(var(--tap) * 2.5); padding: var(--sp-2); resize: vertical; }
  /* the Trader view: read-only, drawn from trader's own status document */
  #tradermodal { position: fixed; inset: 0; background: var(--scrim); z-index: 40;
                 display: none; align-items: flex-start; justify-content: center; padding: var(--sp-8) var(--sp-4); }
  #tradermodal .box { background: var(--bg); border: 1px solid var(--line); border-radius: var(--r-lg);
                      width: min(1180px, 100%); max-height: 90vh; overflow: auto; padding: var(--sp-5) var(--sp-5); }
  #tradermodal h2 { margin: 0 0 var(--sp-1); font-size: var(--fs-lg); display: flex; align-items: center;
                    gap: var(--sp-25); flex-wrap: wrap; }
  #tradermodal .asof { font: var(--fs-xs) var(--mono); color: var(--muted); font-weight: var(--fw-regular); }
  #tradermodal .ro { font: var(--fs-2xs) var(--mono); color: var(--gold); border: 1px dashed var(--accent-line);
                     border-radius: var(--r-sm); padding: 1px var(--sp-15); }
  .tr-verdict { border-radius: var(--r-md); padding: var(--sp-3) var(--sp-35); margin: var(--sp-25) 0 var(--sp-35); border: 1px solid var(--line);
                background: var(--panel); font-size: var(--fs-md); }
  .tr-verdict.ok { background: var(--ok-soft); border-color: var(--ok-line); }
  .tr-verdict.warn { background: var(--warn-soft); border-color: var(--warn-line); }
  .tr-verdict.bad { background: var(--bad-soft); border-color: var(--bad-line); }
  .tr-verdict h3 { margin: 0 0 var(--sp-1); font-size: var(--fs-lg); }
  .tr-verdict p { margin: var(--sp-05) 0; }
  .tr-stale { border: 1px dashed var(--bad-line); border-radius: var(--r-md); padding: var(--sp-25) var(--sp-35); margin: var(--sp-25) 0;
              background: var(--bad-soft); font-size: var(--fs-md); }
  .tr-stale .sub { color: var(--muted); font-size: var(--fs-sm); }
  .tr-old { opacity: .62; }
  .tr-grid { display: grid; gap: var(--sp-3); grid-template-columns: repeat(auto-fill, minmax(min(330px, 100%), 1fr)); }
  .tr-card { background: var(--panel); border: 1px solid var(--line); border-radius: var(--r-md); padding: var(--sp-3) var(--sp-35);
             font-size: var(--fs-md); min-width: 0; }
  .tr-card h4, .tr-h { font-size: var(--fs-sm); letter-spacing: .06em; text-transform: uppercase;
                       color: var(--muted); margin: 0 0 var(--sp-2); font-weight: var(--fw-semi); }
  .tr-h { margin: var(--sp-5) 0 var(--sp-2); }
  .tr-big { font-size: var(--fs-2xl); font-weight: var(--fw-bold); font-variant-numeric: tabular-nums; }
  .tr-card .sub, .tr-w .sub { color: var(--muted); font-size: var(--fs-sm); }
  .tr-card table { border-collapse: collapse; width: 100%; font-size: var(--fs-sm);
                   font-variant-numeric: tabular-nums; margin-top: var(--sp-2); }
  .tr-card td, .tr-card th { padding: var(--sp-1) var(--sp-15); border-bottom: 1px solid var(--line-soft); text-align: left;
                             vertical-align: top; }
  .tr-card th { color: var(--muted); font-weight: var(--fw-medium); font-size: var(--fs-xs); }
  .tr-card .r { text-align: right; }
  .tr-card .tr-nw { white-space: nowrap; }
  .tr-card .tr-sl { overflow-wrap: anywhere; }
  .tr-card p { margin: 0 0 var(--sp-15); }
  .tr-st { display: inline-flex; align-items: center; gap: var(--sp-1); font-size: var(--fs-sm); font-weight: var(--fw-semi);
           padding: 1px var(--sp-2); border-radius: var(--r-md); white-space: nowrap; max-width: 100%;
           overflow: hidden; text-overflow: ellipsis; }
  .tr-st.ok { color: var(--ok); background: var(--ok-soft); }
  .tr-st.warn { color: var(--warn); background: var(--warn-soft); }
  .tr-st.bad { color: var(--bad); background: var(--bad-soft); }
  .tr-st.unknown { color: var(--muted); background: var(--fill-2); }
  .tr-dd { margin-bottom: var(--sp-25); }
  .tr-dd .top { display: flex; justify-content: space-between; gap: var(--sp-2); flex-wrap: wrap; }
  .tr-dd .top b { overflow-wrap: anywhere; }
  .tr-dd .mono { font: var(--fs-sm) var(--mono); }
  .tr-meter { position: relative; height: 10px; background: var(--fill-2); border-radius: var(--r-xs); margin: var(--sp-15) 0 var(--sp-05); }
  .tr-meter i { position: absolute; left: 0; top: 0; bottom: 0; border-radius: var(--r-xs); background: var(--chart-1); }
  .tr-meter u { position: absolute; top: -4px; bottom: -4px; width: 2px; background: var(--warn); }
  .tr-meter b { position: absolute; top: -4px; bottom: -4px; width: 2px; background: var(--bad); }
  .tr-note { font-size: var(--fs-sm); color: var(--muted); border-left: 2px solid var(--gold); padding-left: var(--sp-2);
             margin: var(--sp-2) 0 0; }
  .tr-watch { display: grid; grid-template-columns: repeat(auto-fill, minmax(min(250px, 100%), 1fr)); gap: var(--sp-2); }
  .tr-w { background: var(--panel); border: 1px solid var(--line); border-radius: var(--r-md); padding: var(--sp-2) var(--sp-25);
          font-size: var(--fs-md); min-width: 0; }
  .tr-w .k { font-size: var(--fs-xs); color: var(--muted); }
  .tr-w .sub { display: block; margin-top: var(--sp-05); overflow-wrap: anywhere; }
  /* the Trader drill-down tabs */
  .tr-tabs { display: flex; gap: var(--sp-15); flex-wrap: wrap; margin: var(--sp-2) 0 var(--sp-1); }
  .tr-tab { background: transparent; color: var(--ink); border: 1px solid var(--line); border-radius: var(--r-lg);
            font: inherit; font-size: var(--fs-md); padding: var(--sp-1) var(--sp-3); cursor: pointer; }
  .tr-tab.on { background: var(--panel); border-color: var(--fill-3); font-weight: var(--fw-semi); }
  .tr-card.wide { grid-column: 1 / -1; }
  /* the Settings tab: values only the owner types (trader_settings.py) */
  .st-field { padding: var(--sp-3) 0; border-top: 1px solid var(--line-soft); }
  .st-field label { display: block; font-weight: var(--fw-semi); margin-bottom: var(--sp-1); }
  .st-state { font-size: var(--fs-sm); color: var(--muted); margin-bottom: var(--sp-2); overflow-wrap: anywhere; }
  .st-row { display: flex; gap: var(--sp-2); align-items: stretch; }
  .st-row input { flex: 1 1 auto; min-width: 0; background: var(--sunken); color: var(--ink); border: 1px solid var(--line);
    border-radius: var(--r-md); font: inherit; font-size: var(--fs-base); padding: var(--sp-15) var(--sp-25); min-height: var(--tap); }
  .st-row input:focus { outline: none; border-color: var(--accent-line); }
  .st-row button { flex: 0 0 auto; min-height: var(--tap); }
  .st-msg { margin-top: var(--sp-2); font-size: var(--fs-sm); }
  .st-msg.bad { color: var(--bad); }
  .st-msg button { margin-top: var(--sp-2); min-height: var(--tap); }
  .tr-card h4 .tr-st { text-transform: none; letter-spacing: 0; font-size: var(--fs-xs); margin-left: var(--sp-1); }
  .tr-card h4.tr-name { text-transform: none; letter-spacing: 0; font-size: var(--fs-base); color: var(--ink); margin-bottom: var(--sp-05); }
  .tr-card h4.tr-sh { margin: var(--sp-3) 0 var(--sp-1); }
  .tr-nums { display: flex; gap: var(--sp-5); flex-wrap: wrap; margin: var(--sp-2) 0 var(--sp-15); }
  .tr-nums .tr-big { font-size: var(--fs-xl); }
  .tr-x { overflow-x: auto; max-width: 100%; }
  .tr-card table.tr-kv th { color: var(--muted); font-weight: var(--fw-medium); width: 7.5em; font-size: var(--fs-sm); }
  .tr-card table.tr-kv th.mono { width: auto; white-space: nowrap; }
  .tr-card .mono, .tr-rej .mono { font-family: var(--mono); font-size: var(--fs-sm); overflow-wrap: anywhere; }
  .tr-card td.tr-wrap { overflow-wrap: anywhere; min-width: 12em; }
  .tr-card tr.tr-skip td { background: var(--bad-soft); color: var(--bad); }
  .tr-card td.tr-when { white-space: nowrap; }
  .tr-card tr.tr-nanrow td { background: var(--bad-soft); }
  .tr-chart { display: block; width: 100%; height: auto; margin: var(--sp-1) 0 var(--sp-05); }
  .tr-chart.empty { padding: var(--sp-15) 0; }
  .tr-chart .l { fill: none; stroke: var(--chart-1); stroke-width: 1.6; }
  .tr-chart .l2 { fill: none; stroke: var(--chart-2); stroke-width: 1.2; stroke-dasharray: 3 3; }
  .tr-chart .g { stroke: var(--fill-2); }
  .tr-chart .ax { fill: var(--chart-ax); font: 9px var(--mono); }
  .tr-chart .ref { stroke: var(--bad); stroke-width: 1.2; stroke-dasharray: 4 3; }
  .tr-chart .reft { fill: var(--bad); font: 9px var(--mono); }
  .tr-chart .nan { fill: var(--bad); opacity: .45; }
  .tr-chart .dot { fill: var(--chart-1); }
  .tr-chart .hit { fill: transparent; }
  .tr-chart .hit:hover { fill: var(--fill-2); }
  /* the Trader's Companies tab: trader's company profiles */
  .cp-row { grid-template-columns: minmax(0, 1fr) auto; }
  .cp-states { display: flex; flex-direction: column; gap: var(--sp-1); align-items: flex-end; }
  .cp-top h3 { margin: var(--sp-1) 0; font-size: var(--fs-xl); overflow-wrap: anywhere; }
  .cp-top .sub { overflow-wrap: anywhere; }
  .cp-tiles { display: grid; grid-template-columns: repeat(auto-fill, minmax(min(170px, 100%), 1fr)); gap: var(--sp-2); margin: var(--sp-3) 0; }
  .cp-tile { background: var(--panel); border: 1px solid var(--line); border-radius: var(--r-md); padding: var(--sp-2) var(--sp-25); min-width: 0; }
  .cp-tile .tr-big { font-size: var(--fs-xl); }
  .cp-tile .sub { font-size: var(--fs-sm); color: var(--muted); overflow-wrap: anywhere; }
  .cp-why { display: block; font-size: var(--fs-xs); font-weight: normal; }
  .cp-grid { margin-top: var(--sp-2); }
  .cp-sum { line-height: 1.55; }
  .cp-ref { background: none; border: 0; padding: 0 var(--sp-05); color: var(--info); font: inherit; font-size: var(--fs-xs); cursor: pointer; }
  .cp-para { font-size: var(--fs-sm); color: var(--muted); }
  .cp-hit td { background: var(--accent-soft); }
  .cp-neg { color: var(--bad); }
  .cp-hold { margin-top: var(--sp-2) !important; }
  .cp-unknown, .cp-gaps { margin: 0; padding-left: var(--sp-4); }
  .cp-unknown li, .cp-gaps li { margin: var(--sp-05) 0; overflow-wrap: anywhere; }
  .cp-foot { margin-top: var(--sp-3); }
  .tr-card table.cp-val { margin-top: var(--sp-2); }
  .tr-card table.cp-ev td.tr-sl { min-width: 14em; }
  .tr-card table.cp-ev td.cp-form { min-width: 6em; }
  .tr-card table.cp-ins td.tr-sl { min-width: 9em; }
  .tr-card table.cp-val th { width: auto; }
  /* the Trader's Research tab: trader's research catalog and study docs */
  .rs-nav { display: flex; gap: var(--sp-1); margin: var(--sp-2) 0 var(--sp-25); border-bottom: 1px solid var(--line); }
  .rs-pg { background: transparent; color: var(--muted); border: 0; border-bottom: 2px solid transparent; font: inherit;
           font-size: var(--fs-md); padding: var(--sp-15) var(--sp-25); cursor: pointer; margin-bottom: -1px; }
  .rs-pg.on { color: var(--ink); border-bottom-color: var(--accent); font-weight: var(--fw-semi); }
  .rs-n { font: var(--fs-2xs) var(--mono); background: var(--fill-2); border-radius: var(--r-pill); padding: 0 var(--sp-15); }
  .rs-meta { margin: 0 0 var(--sp-2); }
  .rs-meta .mono, .rs-body .mono { font-family: var(--mono); font-size: var(--fs-sm); overflow-wrap: anywhere; }
  .rs-body .linkish { background: none; border: 0; padding: 0; color: var(--info); font: inherit; cursor: pointer;
                      text-align: left; text-decoration: underline; text-underline-offset: 2px; }
  .rs-body .linkish.mono { font-family: var(--mono); font-size: var(--fs-sm); overflow-wrap: anywhere; }
  .rs-filters { display: flex; gap: var(--sp-2); flex-wrap: wrap; margin-bottom: var(--sp-2); }
  .rs-filters input, .rs-filters select, .rs-cmphead select {
    background: var(--panel); color: var(--ink); border: 1px solid var(--line); border-radius: var(--r-md);
    font: inherit; font-size: var(--fs-md); padding: var(--sp-15) var(--sp-25); min-height: var(--tap); }
  .rs-filters input { flex: 1 1 240px; min-width: 0; }
  .rs-count { margin: 0 0 var(--sp-15); }
  .rs-rows { display: flex; flex-direction: column; gap: var(--sp-15); }
  .rs-row { display: grid; grid-template-columns: minmax(0, 1fr) auto auto; gap: var(--sp-3); align-items: center;
            background: var(--panel); border: 1px solid var(--line); border-radius: var(--r-md); padding: var(--sp-2) var(--sp-3); }
  .rs-open { display: flex; flex-direction: column; gap: var(--sp-05); min-width: 0; background: none; border: 0; padding: 0;
             color: inherit; font: inherit; text-align: left; cursor: pointer; }
  .rs-name { font-weight: var(--fw-semi); font-size: var(--fs-base); overflow-wrap: anywhere; }
  .rs-open:hover .rs-name, .rs-rep:hover .rs-name { text-decoration: underline; }
  .rs-tags { display: flex; gap: var(--sp-15); flex-wrap: wrap; align-items: center; }
  .rs-fam { font-size: var(--fs-xs); color: var(--muted); border: 1px solid var(--line); border-radius: var(--r-pill); padding: 0 var(--sp-15); }
  .rs-why { overflow-wrap: anywhere; }
  .rs-figs { display: grid; grid-template-columns: repeat(4, minmax(4.6em, auto)); gap: var(--sp-25); text-align: right;
             font-variant-numeric: tabular-nums; }
  .rs-fig { display: flex; flex-direction: column; }
  .rs-fig .sub { font-size: var(--fs-2xs); }
  .rs-add { background: transparent; color: var(--ink); border: 1px solid var(--line); border-radius: var(--r-pill); font: inherit;
            font-size: var(--fs-sm); padding: var(--sp-05) var(--sp-25); cursor: pointer; white-space: nowrap; min-height: var(--tap); }
  .rs-add.on { background: var(--accent-soft); border-color: var(--accent-line); }
  .rs-add.none { border: 0; cursor: default; text-align: center; }
  .rs-back { margin: 0 0 var(--sp-1); }
  .rs-title h3 { margin: 0 0 var(--sp-1); font-size: var(--fs-xl); overflow-wrap: anywhere; }
  .rs-title > div { display: flex; flex-wrap: wrap; gap: var(--sp-15); align-items: center; }
  .rs-v { margin: var(--sp-25) 0; }
  .rs-heads { display: flex; flex-wrap: wrap; gap: var(--sp-5); margin: var(--sp-2) 0 var(--sp-25); }
  .rs-heads .tr-big { font-size: var(--fs-xl); }
  .rs-text p { margin: 0; }
  .rs-span { margin: 0 0 var(--sp-15); }
  .rs-charts { grid-template-columns: repeat(auto-fill, minmax(min(744px, 100%), 1fr)); }
  .rs-legend { display: flex; flex-wrap: wrap; gap: var(--sp-1) var(--sp-3); font-size: var(--fs-sm); color: var(--muted); margin: 0 0 var(--sp-1); }
  .rs-legend span { display: inline-flex; align-items: center; gap: var(--sp-1); }
  .sw { display: inline-block; width: 16px; height: 3px; border-radius: var(--r-xs); background: var(--series-0); flex: none; }
  .sw.dash { background: repeating-linear-gradient(90deg, var(--series-0) 0 5px, transparent 5px 8px); }
  .sw.s1 { background: var(--series-1); } .sw.s2 { background: var(--series-2); }
  .sw.s3 { background: var(--series-3); } .sw.s4 { background: var(--series-4); }
  .dotk { display: inline-block; width: 10px; height: 10px; border-radius: 50%; background: var(--series-0); flex: none; }
  .dotk.s1 { background: var(--series-1); } .dotk.s2 { background: var(--series-2); }
  .dotk.hollow { background: transparent; border: 2px solid var(--series-0); }
  .rs-chart { display: block; width: 100%; height: auto; margin: var(--sp-1) 0 var(--sp-05); overflow: visible; }
  .rs-chart .g { stroke: var(--fill-2); }
  .rs-chart .tick { stroke: var(--chart-ax); }
  .rs-chart .ax { fill: var(--chart-ax); font: var(--fs-2xs) var(--mono); }
  .rs-chart .ax.at { fill: var(--muted); }
  .rs-chart .base { stroke: var(--fill-3); stroke-width: 1; }
  .rs-chart .ref { stroke: var(--bad); stroke-width: 1.5; stroke-dasharray: 5 4; }
  .rs-chart .reft { fill: var(--bad); font: var(--fs-2xs) var(--mono); }
  .rs-chart .endl { fill: var(--ink); font: var(--fs-2xs) var(--mono); }
  .rs-chart .ln { fill: none; stroke: var(--series-0); stroke-width: 2; stroke-linejoin: round; stroke-linecap: round; }
  .rs-chart .ln.s1 { stroke: var(--series-1); } .rs-chart .ln.s2 { stroke: var(--series-2); }
  .rs-chart .ln.s3 { stroke: var(--series-3); } .rs-chart .ln.s4 { stroke: var(--series-4); }
  .rs-chart .ln.dash { stroke-dasharray: 5 3; stroke-width: 1.5; }
  .rs-chart .xh { stroke: var(--muted); stroke-width: 1; opacity: 0; pointer-events: none; }
  .rs-chart .band:hover .xh { opacity: .7; }
  .rs-chart .hit { fill: transparent; }
  .rs-chart .dot { fill: var(--series-0); stroke: var(--panel); stroke-width: 2; }
  .rs-chart .dot.s1 { fill: var(--series-1); } .rs-chart .dot.s2 { fill: var(--series-2); }
  .rs-chart .dot.hollow { fill: var(--panel); stroke-width: 2; stroke: var(--series-0); }
  .rs-chart .dot.hollow.s1 { stroke: var(--series-1); } .rs-chart .dot.hollow.s2 { stroke: var(--series-2); }
  .rs-map .pt { cursor: pointer; }
  .rs-map .pt:hover .dot { stroke: var(--ink); }
  .rs-mt th { width: auto; }
  .rs-mt td.sub, .rs-mt .rs-basis { font-size: var(--fs-xs); color: var(--muted); }
  .rs-mt tr[data-tip] { cursor: help; }
  .rs-mt tr.rs-sep th { color: var(--muted); padding-top: var(--sp-25); }
  .rs-cmphead { display: flex; flex-wrap: wrap; gap: var(--sp-15); align-items: center; margin: 0 0 var(--sp-25); }
  .rs-chip { display: inline-flex; align-items: center; gap: var(--sp-15); background: var(--panel); border: 1px solid var(--line);
             border-radius: var(--r-pill); padding: var(--sp-05) var(--sp-25); font-size: var(--fs-sm); }
  .rs-chip .linkish { text-decoration: none; color: var(--muted); padding: 0 var(--sp-05); }
  .rs-off { margin: var(--sp-1) 0; padding-left: var(--sp-5); font-size: var(--fs-sm); }
  .rs-reps { display: flex; flex-direction: column; gap: var(--sp-15); }
  .rs-rep { display: flex; flex-direction: column; gap: var(--sp-05); text-align: left; background: var(--panel); color: inherit;
            border: 1px solid var(--line); border-radius: var(--r-md); padding: var(--sp-25) var(--sp-3); font: inherit; cursor: pointer; }
  .rs-doc { max-width: 900px; font-size: var(--fs-base); line-height: 1.6; overflow-wrap: break-word; }
  .rs-doc h2, .rs-doc h3, .rs-doc h4, .rs-doc h5 { margin: var(--sp-5) 0 var(--sp-2); line-height: 1.3; }
  .rs-doc h2 { font-size: var(--fs-xl); } .rs-doc h3 { font-size: var(--fs-lg); } .rs-doc h4, .rs-doc h5 { font-size: var(--fs-base); }
  .rs-doc p, .rs-doc ul, .rs-doc ol { margin: 0 0 var(--sp-25); }
  .rs-doc code { font-family: var(--mono); font-size: .9em; background: var(--fill-2); border-radius: var(--r-xs); padding: 0 var(--sp-05); }
  .rs-doc pre { background: var(--sunken); border: 1px solid var(--line); border-radius: var(--r-md); padding: var(--sp-2); overflow-x: auto; }
  .rs-doc pre code { background: none; padding: 0; }
  .rs-doc blockquote { margin: 0 0 var(--sp-25); padding-left: var(--sp-25); border-left: 2px solid var(--gold); color: var(--muted); }
  .rs-doc hr { border: 0; border-top: 1px solid var(--line); margin: var(--sp-4) 0; }
  .rs-doc table { border-collapse: collapse; font-size: var(--fs-sm); font-variant-numeric: tabular-nums; margin: 0 0 var(--sp-25); }
  .rs-doc th, .rs-doc td { border: 1px solid var(--line-soft); padding: var(--sp-1) var(--sp-15); vertical-align: top; text-align: left; }
  .rs-doc th { background: var(--fill-1); }
  .rs-doc .tr-x { margin-bottom: var(--sp-25); }
  .rs-doc .rs-img { display: block; max-width: 100%; height: auto; border-radius: var(--r-md); border: 1px solid var(--line); }
  .rs-doc a { color: var(--info); }
  .tr-tbl summary { cursor: pointer; color: var(--muted); font-size: var(--fs-sm); margin: var(--sp-05) 0 var(--sp-1); }
  .tr-chips { display: flex; flex-wrap: wrap; gap: var(--sp-1); margin: var(--sp-1) 0 var(--sp-2); }
  .tr-chip { font: var(--fs-xs) var(--mono); border-radius: var(--r-xs); padding: 1px var(--sp-15); }
  .tr-chip.in { color: var(--ok); background: var(--ok-soft); }
  .tr-chip.out { color: var(--bad); background: var(--bad-soft); }
  .tr-rej > div { padding: var(--sp-1) 0; border-bottom: 1px solid var(--line-soft); }
  .tr-hgrid td, .tr-hgrid th { text-align: center; padding: var(--sp-1) var(--sp-05); }
  .tr-hgrid td:first-child, .tr-hgrid th:first-child { text-align: left; padding-right: var(--sp-2); }
  .tr-hgrid th.c { font: 9.5px var(--mono); writing-mode: vertical-rl; transform: rotate(180deg); }
  .tr-hc { display: inline-block; width: 16px; height: 16px; line-height: 16px; border-radius: var(--r-xs);
           font-size: var(--fs-2xs); font-weight: var(--fw-bold); }
  .tr-hc.ok { background: var(--ok); color: var(--on-sem); }
  .tr-hc.bad { background: var(--bad); color: var(--on-sem); }
  .tr-hc.none { background: var(--fill-2); color: var(--muted); }
  .tr-lead { margin: var(--sp-05) 0 var(--sp-25); }
  .tr-tip { position: fixed; display: none; z-index: 60; pointer-events: none; max-width: 230px;
            background: var(--sunken); color: var(--ink); font: var(--fs-xs) var(--mono); padding: var(--sp-1) var(--sp-2); border-radius: var(--r-sm);
            border: 1px solid var(--line); box-shadow: var(--el-2); }
  /* projects overview and per-project boards */
  #boardmodal { position: fixed; inset: 0; background: var(--scrim); z-index: 40;
                display: none; align-items: flex-start; justify-content: center; padding: var(--sp-8) var(--sp-4); }
  #boardmodal .box { background: var(--bg); border: 1px solid var(--line); border-radius: var(--r-lg);
                     width: min(1560px, 100%); max-height: 90vh; overflow: auto; padding: var(--sp-5) var(--sp-5); }
  #boardmodal h2 { margin: 0 0 var(--sp-1); font-size: var(--fs-lg); display: flex; align-items: center;
                   gap: var(--sp-25); flex-wrap: wrap; }
  #boardmodal .hint { color: var(--muted); font-size: var(--fs-md); margin-bottom: var(--sp-3); }
  .bfilters { display: flex; gap: var(--sp-2); flex-wrap: wrap; align-items: center; margin-bottom: var(--sp-3); }
  .bfilters select, .bfilters input { background: var(--panel); color: var(--ink);
    border: 1px solid var(--line); border-radius: var(--r-md); font: inherit; font-size: var(--fs-sm);
    padding: var(--sp-1) var(--sp-2); }
  .bfilters input { width: 240px; }
  .bfilters .bturns { display: inline-flex; align-items: center; gap: var(--sp-15); font-size: var(--fs-sm);
    color: var(--muted); cursor: pointer; white-space: nowrap; }
  .bfilters .bturns input { width: auto; flex: none; margin: 0; padding: 0; }
  .pcards { display: grid; grid-template-columns: repeat(auto-fill, minmax(min(320px, 100%), 1fr));
            gap: var(--sp-3); }
  .pcard { background: var(--panel); border: 1px solid var(--line); border-radius: var(--r-md);
           padding: var(--sp-3) var(--sp-35); font-size: var(--fs-sm); cursor: pointer; }
  .pcard:hover { border-color: var(--gold); }
  .pcard h3 { margin: 0 0 var(--sp-15); font-size: var(--fs-base); display: flex; gap: var(--sp-2); align-items: baseline; }
  .pcard h3 .slug { font-family: var(--mono); font-size: var(--fs-2xs); color: var(--muted); font-weight: var(--fw-regular); }
  .pcard .row { margin: var(--sp-1) 0; color: var(--ink); }
  .pcard .lbl { font-family: var(--mono); font-size: var(--fs-2xs); color: var(--muted);
                text-transform: uppercase; letter-spacing: .06em; margin-right: var(--sp-15); }
  .pcard .chips { display: flex; gap: var(--sp-1); flex-wrap: wrap; }
  .pcard .on { color: var(--ok); } .pcard .off { color: var(--muted); }
  .pcard .warn { color: var(--gold); }
  .bcols { display: grid; grid-template-columns: repeat(5, minmax(210px, 1fr)); gap: var(--sp-25);
           align-items: start; overflow-x: auto; }
  .bcol { background: var(--fill-1); border: 1px solid var(--line2); border-radius: var(--r-md);
          padding: var(--sp-2); min-height: 80px; }
  .bcol > h4 { margin: 0 0 var(--sp-2); font-size: var(--fs-sm); font-family: var(--mono); color: var(--muted);
               text-transform: uppercase; letter-spacing: .06em; }
  .bcard { background: var(--panel); border: 1px solid var(--line); border-radius: var(--r-md);
           padding: var(--sp-2) var(--sp-25); margin-bottom: var(--sp-2); font-size: var(--fs-sm); cursor: pointer; }
  .bcard:hover { border-color: var(--gold); }
  .bcard .tt { font-weight: var(--fw-semi); word-break: break-word; }
  .bcard .sub { color: var(--muted); font-size: var(--fs-2xs); font-family: var(--mono); margin-top: var(--sp-1); }
  .bcard .proj { color: var(--gold); }
  .bcard .rv { margin-top: var(--sp-1); font-size: var(--fs-xs); }
  .bcard .rv.ok { color: var(--ok); } .bcard .rv.bad { color: var(--bad); }
  .bcard .acts { margin-top: var(--sp-15); display: flex; gap: var(--sp-1); flex-wrap: wrap; cursor: default; }
  .bcard .acts button { font-size: var(--fs-xs); padding: var(--sp-05) var(--sp-2); }
  .bcard .land, #bdetail .land { margin-top: var(--sp-1); font-size: var(--fs-xs); font-family: var(--mono);
                                 color: var(--muted); }
  .bcard .land.ok, #bdetail .land.ok { color: var(--ok); }
  .bcard .land.bad, #bdetail .land.bad { color: var(--bad); }
  .bcard .land .d { display: none; }
  .bcard .why { margin-top: var(--sp-1); font-size: var(--fs-xs); color: var(--bad); }
  /* A step a run left for you: the colour of the state that holds it. */
  .todo { margin-top: var(--sp-15); font-size: var(--fs-xs); line-height: 1.45; color: var(--ink);
          background: var(--info-soft); border-left: 2px solid var(--info);
          border-radius: 0 var(--r-xs) var(--r-xs) 0; padding: var(--sp-15) var(--sp-25); word-break: break-word; }
  .todo code { font-family: var(--mono); }
  .bthreads { margin-top: var(--sp-35); }
  .bthreads .b { display: inline-block; font-size: var(--fs-sm); margin: 0 var(--sp-15) var(--sp-15) 0; }
  #bdetail { position: fixed; top: 0; right: 0; bottom: 0; width: min(680px, 96vw);
             background: var(--bg); border-left: 1px solid var(--gold); z-index: 45;
             overflow-y: auto; padding: var(--sp-5) var(--sp-5); display: none; font-size: var(--fs-md); }
  #bdetail h3 { margin: 0 0 var(--sp-15); font-size: var(--fs-lg); }
  #bdetail .sub { color: var(--muted); font-size: var(--fs-xs); font-family: var(--mono); }
  #bdetail .goal { margin: var(--sp-2) 0; padding: var(--sp-2) var(--sp-25); white-space: pre-wrap; word-break: break-word;
                   font-family: var(--mono); font-size: var(--fs-xs); background: var(--fill-2); border-radius: var(--r-sm);
                   max-height: 360px; overflow-y: auto; }
  #bdetail .rev { margin-top: var(--sp-15); font-size: var(--fs-sm); line-height: 1.45; background: var(--bad-soft);
                  border-left: 2px solid var(--bad); border-radius: 0 var(--r-xs) var(--r-xs) 0; padding: var(--sp-15) var(--sp-25); }
  #bdetail .rev.ok { background: var(--ok-soft); border-left-color: var(--ok); }
  #bdetail .rev ul { margin: var(--sp-1) 0 0; padding-left: var(--sp-4); }
  #bdetail .rev .lbl { display: block; margin-top: var(--sp-15); color: var(--muted); font-size: var(--fs-xs); }
  #bdetail .land .d { white-space: pre-wrap; font-size: var(--fs-2xs); margin-top: var(--sp-1); }
  .bhead { display: flex; gap: var(--sp-25); align-items: center; margin-bottom: var(--sp-25); }
  .plink { cursor: pointer; text-decoration: underline dotted; text-underline-offset: 2px; }
  .plink:hover { color: var(--gold); }
  #boardmodal .box.pagemode .bfilters, #boardmodal .box.pagemode > .hint { display: none; }
  .pghead h3 .slug { font-family: var(--mono); font-size: var(--fs-2xs); color: var(--muted); font-weight: var(--fw-regular); }
  .pghead h3 { min-width: 0; word-break: break-word; }
  .pgready { font-size: var(--fs-sm); margin-bottom: var(--sp-3); line-height: 1.6; }
  .pgready .on { color: var(--ok); } .pgready .off, .pgsec .off { color: var(--muted); }
  .pgready .warn { color: var(--gold); }
  .pgready .pgcmd { font-family: var(--mono); font-size: var(--fs-2xs); color: var(--muted); margin-left: var(--sp-15);
                    word-break: break-all; }
  .pgrid { display: grid; grid-template-columns: repeat(auto-fill, minmax(min(420px, 100%), 1fr));
           gap: var(--sp-3); align-items: start; }
  .pgsec { background: var(--fill-1); border: 1px solid var(--line2); border-radius: var(--r-md);
           padding: var(--sp-25) var(--sp-3); font-size: var(--fs-sm); min-width: 0; }
  .pgsec > h4 { margin: 0 0 var(--sp-2); font-size: var(--fs-sm); font-family: var(--mono); color: var(--muted);
                text-transform: uppercase; letter-spacing: .06em; }
  .pgsec[data-sec="needs"] { grid-column: 1 / -1; }
  .pgsec { scroll-margin-top: var(--sp-5); }
  .pgrow { background: var(--panel); border: 1px solid var(--line); border-radius: var(--r-md);
           padding: var(--sp-15) var(--sp-25); margin-bottom: var(--sp-15); word-break: break-word; }
  .pgrow.open { cursor: pointer; } .pgrow.open:hover { border-color: var(--gold); }
  .pgrow .tt { font-weight: var(--fw-semi); }
  .pgrow .sub { color: var(--muted); font-size: var(--fs-2xs); font-family: var(--mono); margin-top: var(--sp-05); }
  .pgrow .qpos { color: var(--gold); }
  .pgrow code { font-family: var(--mono); font-size: var(--fs-xs); }
  .pgrow .pgsum { margin-top: var(--sp-05); }
  .pgrow .pgact { margin-top: var(--sp-05); font-size: var(--fs-xs); color: var(--muted); }
  .pgrow .pgact.k-decision { color: var(--gold); }
  .pgrow.st-fail { border-left: 2px solid var(--bad); } .pgrow.st-warn { border-left: 2px solid var(--gold); }
  .pgrow a.ghost { font-size: var(--fs-2xs); padding: 0 var(--sp-1); }
  .pgev { margin-top: var(--sp-05); font-size: var(--fs-2xs); font-family: var(--mono); color: var(--muted); }
  .pgev summary { cursor: pointer; }
  .pgpend { margin-top: var(--sp-15); }
  .pgmore > summary { margin: var(--sp-1) 0; font-size: var(--fs-xs); }
  .igroup h4 .ipl { text-decoration: none; }
  /* the spend view (spendHtml): tiles, the stacked weeks, the month's top, roles */
  .spnote { font-size: var(--fs-xs); color: var(--muted); margin: calc(-1 * var(--sp-1)) 0 var(--sp-3); max-width: 760px; }
  .sptiles { display: grid; grid-template-columns: repeat(auto-fill, minmax(min(200px, 100%), 1fr)); gap: var(--sp-25);
             margin-bottom: var(--sp-3); }
  .sptile { background: var(--panel); border: 1px solid var(--line); border-radius: var(--r-md); padding: var(--sp-25) var(--sp-3); min-width: 0; }
  .sptile .k { font-size: var(--fs-xs); color: var(--muted); text-transform: uppercase; letter-spacing: .06em; }
  .sptile .sub { font-size: var(--fs-xs); color: var(--muted); }
  .sptrend { font-size: var(--fs-md); font-weight: var(--fw-semi); margin-top: var(--sp-1); }
  .sppage { display: grid; grid-template-columns: repeat(auto-fill, minmax(min(420px, 100%), 1fr)); gap: var(--sp-3); align-items: start; }
  .sppage .pgsec[data-sec="weeks"] { grid-column: 1 / -1; }
  .spchart { display: block; width: 100%; max-width: 900px; height: auto; margin: var(--sp-1) 0; }
  .spchart .g { stroke: var(--fill-2); } .spchart .base { stroke: var(--line); }
  .spchart .ax { fill: var(--chart-ax); font-family: var(--mono); font-size: var(--fs-2xs); }
  .spchart .now { fill: var(--ink); font-family: var(--mono); font-size: var(--fs-xs); font-weight: var(--fw-semi); }
  .spchart .hit { fill: transparent; } .spchart .hit:hover { fill: var(--fill-2); }
  .spchart .seg.s1 { fill: var(--series-1); } .spsw.s1 { background: var(--series-1); }
  .spchart .seg.s2 { fill: var(--series-2); } .spsw.s2 { background: var(--series-2); }
  .spchart .seg.s3 { fill: var(--series-3); } .spsw.s3 { background: var(--series-3); }
  .spchart .seg.s4 { fill: var(--series-4); } .spsw.s4 { background: var(--series-4); }
  .spchart .seg.s5 { fill: var(--series-5); } .spsw.s5 { background: var(--series-5); }
  .spchart .seg.s0 { fill: var(--series-0); } .spsw.s0 { background: var(--series-0); }
  .splegend { display: flex; flex-wrap: wrap; gap: var(--sp-1) var(--sp-35); font-size: var(--fs-xs); }
  .spli { display: inline-flex; align-items: center; gap: var(--sp-1); min-width: 0; }
  .spli b { font-variant-numeric: tabular-nums; font-weight: var(--fw-semi); }
  .spsw { display: inline-block; width: 10px; height: 10px; border-radius: var(--r-xs); flex: none; }
  .sptable table, .sproles { border-collapse: collapse; width: 100%; font-size: var(--fs-xs); font-variant-numeric: tabular-nums; }
  .sptable td, .sptable th, .sproles td, .sproles th { padding: var(--sp-05) var(--sp-15); border-bottom: 1px solid var(--line-soft); text-align: left; }
  .sptable th, .sproles th { color: var(--muted); font-weight: var(--fw-medium); }
  .sptable .r, .sproles .r { text-align: right; white-space: nowrap; }
  .sproles .spbar { width: 35%; }
  .sproles .spbar i { display: block; height: 6px; border-radius: var(--r-xs); background: var(--chart-1); }
  .sprank { display: inline-block; min-width: 1.4em; color: var(--muted); font-family: var(--mono); font-size: var(--fs-xs); }
  .pgrow .spusd { color: var(--ink); }
  .tile.open { cursor: pointer; } .tile.open:hover { border-color: var(--gold); }
  /* a task's own page (taskPageHtml): one readable column, sections stacked */
  .tpage { max-width: 860px; display: flex; flex-direction: column; gap: var(--sp-3); }
  .tpsub { margin: calc(-1 * var(--sp-15)) 0 var(--sp-3); }
  .tpstate { font-size: var(--fs-base); line-height: 1.5; }
  .tpstate .st { margin-right: var(--sp-15); }
  .tpneed { margin-top: var(--sp-25); padding: var(--sp-25) var(--sp-3); border-radius: var(--r-md);
            background: var(--fill-2); border-left: 3px solid var(--gold); font-size: var(--fs-base); }
  .tpneed code { font-family: inherit; font-size: inherit; background: none; padding: 0; word-break: break-word; }
  .tpneed div { margin-top: var(--sp-1); color: var(--muted); font-size: var(--fs-sm); }
  .tpacts { margin-top: var(--sp-25); }
  .tpst .iline { margin-top: var(--sp-15); color: var(--muted); }
  .tpmd { line-height: 1.55; overflow-wrap: anywhere; }
  .tpmd p { margin: 0 0 var(--sp-2); } .tpmd ul { margin: var(--sp-1) 0; padding-left: var(--sp-6); }
  .tpmd h4 { margin: var(--sp-3) 0 var(--sp-1); font-size: 1.02em; text-transform: none; letter-spacing: 0;
             font-family: inherit; color: var(--fg); }
  .tpmd code { font-family: var(--mono); font-size: .92em; background: var(--fill-2);
               border-radius: var(--r-xs); padding: 1px var(--sp-1); }
  .tpmd pre { background: var(--sunken); border-radius: var(--r-md); padding: var(--sp-25); overflow-x: auto;
              font-size: var(--fs-xs); line-height: 1.45; }
  .tpmd pre code { background: none; padding: 0; }
  .tpgoal pre.goal { white-space: pre-wrap; font-size: var(--fs-xs); }
  .tplbl { margin: var(--sp-2) 0 var(--sp-1); color: var(--muted); font-size: var(--fs-xs); font-family: var(--mono); }
  .tpcommits { margin: 0; padding-left: var(--sp-5); } .tpcommits li { margin: var(--sp-05) 0; word-break: break-word; }
  .tpcommits code, .tpfiles .p, .tpage .sub code { font-family: var(--mono); font-size: var(--fs-2xs); }
  .tpfiles { border-collapse: collapse; width: 100%; font-size: var(--fs-2xs); font-family: var(--mono); }
  .tpfiles td { padding: 2px var(--sp-1); border-top: 1px solid var(--line); }
  .tpfiles .p { word-break: break-all; width: 100%; }
  .tpadd { color: var(--ok); white-space: nowrap; } .tprem { color: var(--bad); white-space: nowrap; }
  .tpimgs { display: grid; grid-template-columns: repeat(auto-fill, minmax(140px, 1fr)); gap: var(--sp-25); }
  .tpimg { display: flex; flex-direction: column; gap: var(--sp-05); margin: 0; color: var(--muted);
           font-size: var(--fs-2xs); font-family: var(--mono); min-width: 0; }
  .tpimg .athumb { width: 100%; height: auto; aspect-ratio: 1; }
  .tpimg figcaption { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .tpage .rev, .tpage .land { margin-top: var(--sp-25); }
  .tpgoal { margin-top: var(--sp-25); }
  .tptotal { margin-bottom: var(--sp-15); }
  .tprow { display: flex; gap: var(--sp-25); align-items: baseline; padding: 2px 0; border-top: 1px solid var(--line); }
  .tprow > :first-child { flex: 1; min-width: 0; } .tprow b { font-family: var(--mono); font-weight: var(--fw-regular); }
  .tptime { list-style: none; margin: 0; padding: 0 0 0 var(--sp-3); border-left: 1px solid var(--line2); }
  .tptime li { position: relative; padding: var(--sp-05) 0 var(--sp-05) var(--sp-15); word-break: break-word; }
  .tptime li::before { content: ""; position: absolute; left: calc(-1 * var(--sp-3) - 4px); top: .7em; width: 7px; height: 7px;
                       border-radius: 50%; background: var(--muted); }
  .tptime li.k-landing::before, .tptime li.k-deploy::before, .tptime li.k-release::before { background: var(--ok); }
  .tptime li.k-failed::before { background: var(--bad); }
  .tptime li.k-needs_input::before, .tptime li.k-awaiting_approval::before, .tptime li.k-decided::before { background: var(--gold); }
  .tptime .tpwhen { display: inline-block; min-width: 4.5em; color: var(--muted); font-family: var(--mono);
                    font-size: var(--fs-2xs); }
  .tptime b { font-weight: var(--fw-semi); } .tptime .d { color: var(--muted); font-size: var(--fs-xs); }
  .tplinks { display: flex; flex-wrap: wrap; gap: var(--sp-15); margin-bottom: var(--sp-2); }
  .bhead h3 { margin: 0; font-size: var(--fs-base); }
  .bhead .warn, .tform .warn { color: var(--gold); font-size: var(--fs-sm); }
  .bcol > h4 button { float: right; font-size: var(--fs-xs); padding: 0 var(--sp-15); }
  .bcard .qpos { color: var(--gold); }
  .pcard h3 .gear { margin-left: auto; font-size: var(--fs-sm); padding: 0 var(--sp-15); }
  .parch { margin-top: var(--sp-3); color: var(--muted); font-size: var(--fs-md); }
  .parch summary { cursor: pointer; }
  .parch .arow { display: flex; gap: var(--sp-2); align-items: center; margin: var(--sp-1) 0 0 var(--sp-35); }
  #fmodal { position: fixed; inset: 0; background: var(--scrim); z-index: 50; display: none;
            align-items: flex-start; justify-content: center; padding: 60px var(--sp-5); }
  #fmodal .fbox { background: var(--bg); border: 1px solid var(--gold); border-radius: var(--r-lg);
                  width: 600px; max-width: 100%; max-height: 84vh; overflow-y: auto; padding: var(--sp-5) var(--sp-6); }
  #fmodal h3 { margin: 0 0 var(--sp-1); font-size: var(--fs-lg); }
  .tform .choice { display: flex; gap: var(--sp-2); align-items: flex-start; margin-top: var(--sp-15);
                   color: var(--ink); font-size: var(--fs-md); }
  .tform .choice input { margin-top: var(--sp-1); }
  .tform .fixed { margin-top: var(--sp-1); font-weight: var(--fw-semi); }
  .tform label { display: block; margin-top: var(--sp-25); font-size: var(--fs-sm); color: var(--muted); }
  .tform input[type=text], .tform select, .tform textarea {
        width: 100%; background: var(--panel); color: var(--ink); border: 1px solid var(--line);
        border-radius: var(--r-md); padding: var(--sp-2) var(--sp-25); font: inherit; font-size: var(--fs-md); }
  .tform textarea { min-height: 150px; font-family: var(--mono); font-size: var(--fs-sm); }
  .tform .line { display: flex; gap: var(--sp-2); align-items: center; margin-top: var(--sp-15); }
  .tform .line input[type=text] { flex: 1; }
  .tform .note { color: var(--muted); font-size: var(--fs-xs); margin-top: var(--sp-1); }
  .tform .nsgroup { border-top: 1px solid var(--line2); margin-top: var(--sp-25); padding-top: var(--sp-1); }
  .tform input[type=time] { background: var(--panel); color: var(--ink); border: 1px solid var(--line);
        border-radius: var(--r-md); padding: var(--sp-1) var(--sp-2); font: inherit; }
  .tform .err { color: var(--bad); font-size: var(--fs-sm); margin-top: var(--sp-2); white-space: pre-wrap; }
  .tform .acts { margin-top: var(--sp-35); display: flex; gap: var(--sp-2); }
  .tform .rtarget { border-top: 1px solid var(--line2); margin-top: var(--sp-25); padding-top: var(--sp-15); }
  .tform .reffects { margin: var(--sp-2) 0; padding-left: var(--sp-5); font-size: var(--fs-md); }
  .tform .on { color: var(--ok); }
  .spin { display: inline-block; animation: spin 1.2s linear infinite; }
  @keyframes spin { to { transform: rotate(360deg); } }
  #bdetail .sect { margin-top: var(--sp-35); font-family: var(--mono); font-size: var(--fs-2xs); color: var(--muted);
                   text-transform: uppercase; letter-spacing: .06em; }
  #learnmodal { position: fixed; inset: 0; background: var(--scrim); z-index: 40;
                display: none; align-items: flex-start; justify-content: center; padding: 60px var(--sp-5); }
  #learnmodal .box { background: var(--bg); border: 1px solid var(--line); border-radius: var(--r-lg);
                     width: 720px; max-width: 100%; max-height: 80vh; overflow-y: auto; padding: var(--sp-5) var(--sp-6); }
  #learnmodal h2 { margin: 0 0 var(--sp-1); font-size: var(--fs-lg); }
  #learnmodal .hint { color: var(--muted); font-size: var(--fs-md); margin-bottom: var(--sp-35); }
  .lform { display: flex; gap: var(--sp-2); flex-wrap: wrap; margin-bottom: var(--sp-4); align-items: center; }
  .lform select, .lform input { background: var(--panel); color: var(--ink);
        border: 1px solid var(--line); border-radius: var(--r-md); padding: var(--sp-2) var(--sp-25); font: inherit; font-size: var(--fs-base); }
  .lform input.text { flex: 1; min-width: 200px; }
  .lform input.scope { width: 230px; font-family: var(--mono); font-size: var(--fs-sm); }
  .lrow { display: flex; gap: var(--sp-25); align-items: flex-start; padding: var(--sp-2) 0;
          border-bottom: 1px solid var(--line2); font-size: var(--fs-base); }
  .lrow .t { font-family: var(--mono); font-size: var(--fs-xs); padding: var(--sp-05) var(--sp-2); border-radius: var(--r-sm); flex: none; }
  .lrow .t.do { background: var(--ok-soft); color: var(--ok); }
  .lrow .t.avoid { background: var(--bad-soft); color: var(--bad); }
  .lrow .t.note { background: var(--info-soft); color: var(--info); }
  .lrow .body { flex: 1; }
  .lrow .scope { font-family: var(--mono); font-size: var(--fs-xs); color: var(--muted); }
  .lrow.off { opacity: .45; }
  .lrow .del { cursor: pointer; color: var(--muted); border: 0; background: none; font-size: var(--fs-base); }
  .lrow .del:hover { color: var(--bad); }
  .lrow .tog { cursor: pointer; border: 0; background: none; font-size: var(--fs-base); flex: none; }
  .lrow .origin { font-family: var(--mono); font-size: var(--fs-2xs); padding: 1px var(--sp-15); border-radius: var(--r-xs);
                  flex: none; border: 1px solid var(--line); color: var(--muted); }
  .lrow .origin.harvest { color: var(--gold); border-color: var(--accent-line); }


  /* --- one layout at every width ------------------------------------------
     What the phone pass settled is the laptop's too: a card's title is the
     proportional face and wraps on spaces (never mid-word), its badges on a
     line under it; a row's title reads as a title, not as code. */
  .task { align-items: flex-start; gap: var(--sp-25); padding: var(--sp-3) var(--sp-05); border-bottom-color: var(--line-soft); }
  .task .st { margin-top: 3px; }
  .task .tt { min-width: 0; }
  .task .more > summary { font-family: var(--sans); font-size: var(--fs-base); color: var(--ink);
                          font-weight: var(--fw-semi); overflow-wrap: break-word; }
  .task > button, .task > a.ghost { flex: none; }
  /* a branch and its two buttons are one control */
  .ub { display: inline-flex; align-items: stretch; border: 1px solid var(--info-line); border-radius: var(--r-sm);
        overflow: hidden; }
  .ub .b { border: 0 !important; border-radius: 0 !important; }
  .ub button.ghost { border: 0; border-left: 1px solid var(--info-line); border-radius: 0; font-size: var(--fs-xs);
                     padding: 0 var(--sp-25); background: var(--info-soft); color: var(--ink); }
  .ub button.ghost:hover { background: var(--info-line); color: var(--ink); }
  #unmerged, #holding, #nightly { gap: var(--sp-15); }
  .bcard .tt { line-height: 1.35; }
  #bdetail { border-left: 1px solid var(--line); }
  /* a goal is prose: the reading face, a size up from the code around it */
  #bdetail .goal, .task .goal { font-family: var(--sans); font-size: var(--fs-md); line-height: 1.55;
                                padding: var(--sp-25) var(--sp-3); border-radius: var(--r-md); }
  .bcol { background: var(--fill-1); border-color: var(--line-soft); border-radius: var(--r-lg); padding: var(--sp-2); }
  .bcol > h4 { font-family: var(--sans); font-weight: var(--fw-semi); letter-spacing: .04em; padding: var(--sp-05) var(--sp-1) 0; }
  .bfilters select, .bfilters input { min-height: var(--tap); }
  .seg { padding: var(--sp-05); gap: var(--sp-05); background: var(--fill-1); border-color: var(--line-soft); }
  .seg button { border-radius: var(--r-sm); }
  .seg button.on { background: var(--panel); color: var(--ink); box-shadow: var(--el-1); }

  /* --- one sheet, five panels ------------------------------------------
     Tasks, Projects, Learnings, Trader and the forms are one kind of thing:
     a sheet over a dimmed backdrop, its title row stuck to the top while
     the rest scrolls under it, ✕ in that row. */
  #taskmodal .box, #boardmodal .box, #learnmodal .box, #tradermodal .box, #playmodal .box {
    --box-pt: var(--sp-4); --box-px: var(--sp-6);
    padding: 0 var(--box-px) var(--sp-6); box-shadow: var(--el-3); overscroll-behavior: contain; }
  #fmodal .fbox { box-shadow: var(--el-3); border-color: var(--line); overscroll-behavior: contain; }
  :is(#taskmodal, #boardmodal, #learnmodal, #tradermodal, #playmodal) .box > h2 { position: sticky; top: 0; z-index: 3; background: var(--bg);
              display: flex; align-items: center; gap: var(--sp-3); flex-wrap: wrap;
              margin: 0 calc(-1 * var(--box-px)) var(--sp-3);
              padding: var(--box-pt) calc(var(--box-px) + var(--tap) + var(--sp-2)) var(--sp-3) var(--box-px);
              border-bottom: 1px solid var(--line-soft); font-weight: var(--fw-semi); }
  /* ✕ rides the title row: in the flow but taking no room (a float beside
     a flex title would push the title's full-bleed edge in), stuck with it */
  :is(#taskmodal, #boardmodal, #learnmodal, #tradermodal, #playmodal) .box > .xclose { --xtop: calc(var(--box-pt) - var(--sp-05)); position: sticky; top: var(--xtop); z-index: 4;
                   float: none; display: flex; width: var(--tap);
                   margin: var(--xtop) 0 calc(-1 * (var(--tap) + var(--xtop))) auto; }
  input[type=checkbox], input[type=radio] { accent-color: var(--accent); }
  button.xclose { min-width: var(--tap); min-height: var(--tap); padding: 0; border-radius: var(--r-pill);
                  border-color: transparent; background: var(--fill-1); color: var(--muted);
                  display: inline-flex; align-items: center; justify-content: center; }
  button.xclose:hover { background: var(--fill-2); color: var(--ink); border-color: transparent; }
  #attdrawer .dhead button.ghost { min-width: var(--tap); min-height: var(--tap); padding: 0; border-radius: var(--r-pill);
                                   border-color: transparent; background: var(--fill-1); color: var(--muted); }
  /* the long explanations under a title: two lines, the rest a tap away */
  .box > .hint.clamp { cursor: pointer; display: -webkit-box; -webkit-line-clamp: 2;
                       -webkit-box-orient: vertical; overflow: hidden; }
  .box > .hint.clamp.open { display: block; }
  .btn-sm { font-size: var(--fs-sm) !important; }
  .u-m0 { margin: 0 !important; } .u-mt2 { margin-top: var(--sp-2); } .u-ml15 { margin-left: var(--sp-15); }
  .u-xs { font-size: var(--fs-xs); }
  header .hfirst { margin-left: var(--sp-4); }

  /* --- surfaces: one border, one shadow per height ------------------------ */
  .bcard, .pcard, .tr-card, .tr-w, #dash, .tr-verdict { box-shadow: var(--el-1); }
  .bcard:hover, .pcard:hover { box-shadow: var(--el-2); }
  #searchresults, header.menu .hmore, #tip, .tr-tip { box-shadow: var(--el-3); }
  .st { font-family: var(--mono); font-size: var(--fs-2xs); border-radius: var(--r-xs);
        padding: 1px var(--sp-15); white-space: nowrap; }
  :focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }

  /* --- motion -------------------------------------------------------------
     Transform and opacity only (the compositor's), 120-240ms, one curve;
     none at all under reduced motion (the block at the end). */
  @keyframes fade-in { from { opacity: 0; } }
  @keyframes fade-out { to { opacity: 0; } }
  @keyframes sheet-in { from { opacity: 0; transform: translateY(18px) scale(.985); } }
  @keyframes sheet-out { to { opacity: 0; transform: translateY(18px) scale(.985); } }
  @keyframes sheet-up { from { transform: translateY(100%); } }
  @keyframes sheet-down { to { transform: translateY(100%); } }
  @keyframes from-right { from { transform: translateX(100%); } }
  @keyframes to-right { to { transform: translateX(100%); } }
  @keyframes view-in { from { opacity: 0; transform: translateX(var(--view-dx, 24px)); } }
  @keyframes item-in { from { opacity: 0; transform: translateY(6px); } }
  @keyframes pop { 50% { transform: scale(1.03); } }
  @keyframes shimmer { from { transform: translateX(-100%); } to { transform: translateX(100%); } }
  @keyframes toast-in { from { opacity: 0; transform: translate(-50%, 14px) scale(.98); } }
  @keyframes toast-out { to { opacity: 0; transform: translate(-50%, 10px) scale(.98); } }
  /* a sheet opening: the backdrop fades, the sheet rises (a full-height
     sheet slides up on a phone); the panel over the board slides in */
  #taskmodal, #boardmodal, #learnmodal, #tradermodal, #playmodal, #fmodal, #moresheet.open {
    animation: fade-in var(--dur-2) var(--ease-std); }
  #taskmodal .box, #boardmodal .box, #learnmodal .box, #tradermodal .box, #playmodal .box, #fmodal .fbox {
    animation: sheet-in var(--dur-3) var(--ease-out); }
  #bdetail { animation: from-right var(--dur-3) var(--ease-out); box-shadow: var(--el-3); }
  /* ...and closing: a copy of it (closeSheet) leaves the way it came */
  .sheet-ghost { pointer-events: none !important; z-index: 56 !important;
                 animation: fade-out var(--dur-2) var(--ease-in) forwards !important; }
  .sheet-ghost > .box, .sheet-ghost > .fbox { animation: sheet-out var(--dur-2) var(--ease-in) forwards !important; }
  .sheet-ghost.ghost-detail { animation: to-right var(--dur-2) var(--ease-in) forwards !important; }
  /* the list fading in, new rows rising, a card that moved gliding (flip) */
  .enter { animation: item-in var(--dur-2) var(--ease-out) both; }
  #fxlayer { position: fixed; inset: 0; z-index: 57; pointer-events: none; }
  #fxlayer > * { position: fixed; margin: 0 !important; }
  /* a tab or a column changing: what it shows fades in */
  .swap { animation: fade-in var(--dur-2) var(--ease-std); }
  .bcols .bcol, #trbody, #tlist, #bover, #bboard { animation: fade-in var(--dur-2) var(--ease-std); }
  /* every button gives a little under a finger, and comes back */
  button, a.ghost, .card, .bcard, .pcard, label.attach { -webkit-tap-highlight-color: transparent; }
  button.act, button.ghost, a.ghost, #kindfilter button, .seg button, .bpick button, .tr-tab,
  #nightly button, #unmerged .b, #holding .b, .chip button, .legend button, .hidebtn, label.attach {
    transition: transform var(--dur-1) var(--ease-std), background-color var(--dur-1) var(--ease-std),
                border-color var(--dur-1) var(--ease-std), color var(--dur-1) var(--ease-std),
                opacity var(--dur-1) var(--ease-std); }
  button.act:active, button.ghost:active, a.ghost:active, #kindfilter button:active, .seg button:active,
  .bpick button:active, .tr-tab:active, #nightly button:active, #unmerged button.b:active,
  .chip button:active, .legend button:active, .hidebtn:active, label.attach:active { transform: scale(.95); }
  button.act:hover { filter: brightness(1.06); }
  .card, .bcard, .pcard { transition: transform var(--dur-1) var(--ease-std), border-color var(--dur-1) var(--ease-std),
                                      box-shadow var(--dur-2) var(--ease-std), opacity var(--dur-2) var(--ease-std); }
  .pcard:active { transform: scale(.985); }
  .card:active { background: var(--fill-2); }
  .bcard:active:not(.swiping) { transform: scale(.985); }
  /* an action on its way: the row dims and takes no second tap */
  .busy { opacity: .5; pointer-events: none; }
  .popped { animation: pop var(--dur-3) var(--ease-std); }
  /* skeletons: grey shapes where the content will be, a sheen passing over
     them (a transform), never a blank area */
  .skel { position: relative; overflow: hidden; background: var(--fill-2); border-radius: var(--r-sm); }
  .skel::after { content: ""; position: absolute; inset: 0; transform: translateX(-100%);
                 background: linear-gradient(90deg, transparent, var(--fill-2), transparent);
                 animation: shimmer 1.3s var(--ease-std) infinite; }
  .skel-card { height: 92px; margin-bottom: var(--sp-2); border-radius: var(--r-md); }
  .skel-row { height: 46px; margin: var(--sp-2) 0; }
  .skel-line { height: 12px; margin: var(--sp-2) 0; }
  .skel-line.w60 { width: 60%; } .skel-line.w80 { width: 80%; } .skel-line.w40 { width: 40%; }
  .skel-bubble { height: 58px; width: 64%; margin: 0 0 var(--chat-gap); border-radius: var(--bubble-r); }
  .skel-bubble.me { margin-left: auto; width: 46%; height: 40px; }
  .skel-grid { display: grid; gap: var(--sp-3); grid-template-columns: repeat(auto-fill, minmax(min(300px, 100%), 1fr)); }
  .skel-grid .skel { height: 140px; border-radius: var(--r-md); }
  .tr-skel-banner { height: 64px; margin: var(--sp-25) 0 var(--sp-35); border-radius: var(--r-md); }
  /* swipe a proposal: right accepts, left dismisses; what it will do shows
     underneath as the card moves (an undo toast follows, no confirm) */
  [data-swipe] { position: relative; touch-action: pan-y; }
  [data-swipe]::before, [data-swipe]::after {
    position: absolute; top: 0; bottom: 0; width: 100%; display: flex; align-items: center;
    padding: 0 var(--sp-4); font: var(--fw-semi) var(--fs-md) var(--sans); border-radius: inherit;
    opacity: 0; pointer-events: none; transition: opacity var(--dur-1) var(--ease-std); }
  [data-swipe]::before { content: "✓ Accept"; right: 100%; justify-content: flex-end;
                         background: var(--ok-soft); color: var(--ok); }
  [data-swipe]::after { content: "Dismiss ✕"; left: 100%; justify-content: flex-start;
                        background: var(--bad-soft); color: var(--bad); }
  [data-swipe].swiping { transition: none; z-index: 1; }
  [data-swipe].swiping.to-accept::before, [data-swipe].swiping.to-dismiss::after { opacity: 1; }
  [data-swipe].armed { box-shadow: var(--el-2); }
  .bcol, #tlist { overflow-x: clip; }
  /* pull to refresh (a phone's lists): a ring that follows the finger */
  #ptr { position: fixed; left: 50%; top: 0; z-index: 58; width: 34px; height: 34px; margin-left: -17px;
         border-radius: 50%; background: var(--panel); border: 1px solid var(--line); box-shadow: var(--el-2);
         display: flex; align-items: center; justify-content: center; pointer-events: none;
         opacity: 0; transform: translateY(-48px); }
  #ptr i { width: 16px; height: 16px; border-radius: 50%; border: 2px solid var(--line);
           border-top-color: var(--accent); }
  #ptr.armed i { border-color: var(--accent); }
  #ptr.spinning i { animation: spin .8s linear infinite; }
  #ptr.settle { transition: transform var(--dur-3) var(--ease-std), opacity var(--dur-3) var(--ease-std); }
  /* the toast: rises in, says what happened, and offers Undo when it can */
  #toast { box-shadow: var(--el-3); border-color: var(--line); border-radius: var(--r-pill);
           padding: var(--sp-25) var(--sp-5); max-width: min(92vw, 520px); text-align: center; }
  #toast.show { animation: toast-in var(--dur-3) var(--ease-out); }
  #toast.leaving { animation: toast-out var(--dur-2) var(--ease-in) forwards; }
  #toast.undoable { display: flex; align-items: center; gap: var(--sp-3); text-align: left;
                    padding: var(--sp-15) var(--sp-15) var(--sp-15) var(--sp-5); }
  #toast .undo { background: none; border: 0; color: var(--accent); font: inherit; font-weight: var(--fw-semi);
                 min-height: var(--tap); padding: 0 var(--sp-3); border-radius: var(--r-pill); cursor: pointer; }
  #toast .undo:hover { background: var(--fill-1); }
  #toast.bad { border-color: var(--bad-line); }
  /* smooth expand and collapse of every disclosure: its body fades and
     settles in (expand() in the script) */
  details > summary { transition: color var(--dur-1) var(--ease-std); }
  /* the theme switch in ⋯ */
  #themebtn .lbl { white-space: nowrap; }

  /* --- phone and home-screen app --------------------------------------
     The page's own width rules above are for a laptop. Below 1024px the list
     and the open thread take turns (body.reading, set by showReading), the
     boards stack their columns, and every panel is the whole screen with its
     own close button. env(safe-area-inset-*) is 0 in a browser tab and the
     notch / home indicator in the standalone app (viewport-fit=cover plus
     the black-translucent status bar put the page under both). */
  body { height: 100dvh; }
  /* What scrolls, scrolls to its own ends and stops there: a fling never
     carries on into the (fixed) page behind it. */
  nav, main, #bdetail, #filesheet .fsbox, .mv-stage, .mv-side,
    :is(#taskmodal, #boardmodal, #learnmodal, #tradermodal, #playmodal) .box { overscroll-behavior: contain; }
  #backbtn { display: none; }
  .xclose { float: right; margin-left: var(--sp-2); }
  header { padding-top: max(var(--sp-25), env(safe-area-inset-top));
           padding-left: max(var(--sp-5), env(safe-area-inset-left));
           padding-right: max(var(--sp-5), env(safe-area-inset-right)); }
  #toast { bottom: calc(18px + env(safe-area-inset-bottom)); }
  .task.flash { outline: 2px solid var(--gold); outline-offset: 2px; }
  #notifybtn.on { color: var(--gold); }
  /* Phone-only controls: the header's search and overflow buttons and the
     board's column picker. Hidden here, so the laptop page is unchanged. */
  .phoneonly, .bpick { display: none; }
  .hmore { display: contents; }
  /* The phone's: its tab bar, More sheet, alert rows in Needs you, the open
     thread's own header and the header's section name. */
  #tabbar, #moresheet, #inboxalerts, #chathead, #tabtitle { display: none; }

  /* --- desktop (min-width: 1024px) ---------------------------------------
     A laptop or a monitor gets an app's layout, built from the same tokens:
     - a sidebar on the left that never goes away (Needs you with its count,
       Threads, Projects, Trader, Tasks, Spend, Learnings; Search, Settings
       and the shortcut list at its foot), so the header is only search;
     - the thread list beside the open thread, the list's width dragged on
       its grip (and kept), the chat and every document at a reading width;
     - Tasks, Projects, Trader and Learnings are pages in the space beside
       the sidebar, not sheets over a dimmed page; a task opened from Tasks
       sits beside the list it came from, the split dragged as the list's;
     - forms are dialogs in the middle of the screen, a card's detail and
       the attachments a panel at the right;
     - every row shows where a click or a key will land (hover, focus ring,
       the j/k selection), and right-click offers a row's own buttons.
     Nothing here applies under 1024px: the phone and a narrow window keep
     exactly the page above and below. */
  #sidenav, .grip, #ctxmenu, .deskonly { display: none; }
  @media (min-width: 1024px) {
    :root { --side-w: 224px; --head-h: 56px; --list-w: 340px; --tlist-w: 440px;
            --read-max: 860px; --doc-max: 1120px; --wide-max: 1680px; --sn-h: 34px; }
    body { padding-left: var(--side-w); }
    #sidenav { display: flex; flex-direction: column; gap: var(--sp-05); position: fixed; left: 0; top: 0; bottom: 0;
               width: var(--side-w); z-index: 46; overflow-y: auto; overscroll-behavior: contain;
               background: var(--sunken); border-right: 1px solid var(--line);
               padding: 0 var(--sp-25) var(--sp-3); }
    .snbrand { display: flex; align-items: center; gap: var(--sp-25); height: var(--head-h); flex: none;
               padding: 0 var(--sp-15); }
    .snbrand svg { width: 34px; height: 22px; flex: none; background: var(--logo-bg); border-radius: var(--r-sm); }
    .snname { font-size: var(--fs-lg); font-weight: var(--fw-semi); white-space: nowrap; }
    #sndot { width: 8px; height: 8px; border-radius: var(--r-pill); background: var(--muted); flex: none; margin-left: auto; }
    #sndot.on { background: var(--ok); }
    .snnew { margin: var(--sp-1) 0 var(--sp-3); min-height: var(--sn-h); width: 100%; }
    .sngroup { display: flex; flex-direction: column; gap: var(--sp-05); }
    .snfill { flex: 1; min-height: var(--sp-4); }
    .snitem { display: flex; align-items: center; gap: var(--sp-25); width: 100%; min-height: var(--sn-h);
              padding: 0 var(--sp-25); border: 0; border-radius: var(--r-md); background: transparent;
              color: var(--muted); font: inherit; font-size: var(--fs-md); text-align: left; cursor: pointer;
              transition: background-color var(--dur-1) var(--ease-std), color var(--dur-1) var(--ease-std),
                          box-shadow var(--dur-1) var(--ease-std); }
    .snitem:hover { background: var(--fill-2); color: var(--ink); }
    .snitem:active { background: var(--fill-3); }
    .snitem.on { background: var(--accent-soft); color: var(--ink); box-shadow: inset 3px 0 0 var(--accent);
                 font-weight: var(--fw-semi); }
    .snitem .snl { flex: 1; min-width: 0; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .snitem .sncount { font-family: var(--mono); font-size: var(--fs-2xs); font-weight: var(--fw-semi);
                       min-width: var(--sp-5); text-align: center; padding: 1px var(--sp-15); border-radius: var(--r-pill);
                       background: var(--fill-2); color: var(--muted); }
    .snitem .sncount:empty { display: none; }
    #sn-inbox .sncount { background: var(--accent); color: var(--on-accent); }
    #sn-threads .sncount { background: var(--info-soft); color: var(--info); }
    .snitem kbd, .kbd { font-family: var(--mono); font-size: var(--fs-2xs); color: var(--quiet);
                        border: 1px solid var(--line); border-radius: var(--r-xs); padding: 0 var(--sp-1); }

    /* the header is search, and the alerts beside it */
    header { height: var(--head-h); padding: 0 var(--sp-6); gap: var(--sp-3); }
    header > svg, header h1, header .hbtn, header .hmore, header #botdot { display: none; }
    #search { order: -1; margin-left: 0; flex: 0 1 560px; width: auto; min-height: var(--sn-h);
              padding: var(--sp-15) var(--sp-35); }
    #search:hover { border-color: var(--muted); }
    #searchresults { top: calc(var(--head-h) - var(--sp-1)); left: calc(var(--side-w) + var(--sp-6)); right: auto;
                     width: min(640px, calc(100vw - var(--side-w) - var(--sp-8))); max-height: 70vh; z-index: 48; }
    #alertbar { padding-left: var(--sp-6); padding-right: var(--sp-6); }
    #toast { z-index: 55; }

    /* the thread list beside the open thread, the line between them a grip */
    .listcol { width: var(--list-w); }
    #list { width: auto; flex: 1; min-height: 0; border-right: 0; }
    .grip { display: block; flex: none; width: var(--sp-15); margin: 0 calc(-1 * var(--sp-05)); position: relative;
            cursor: col-resize; z-index: 6; touch-action: none; }
    .grip::after { content: ""; position: absolute; top: 0; bottom: 0; left: 50%; width: 1px; background: var(--line);
                   transition: background-color var(--dur-1) var(--ease-std), box-shadow var(--dur-1) var(--ease-std); }
    .grip:hover::after, .grip.dragging::after, .grip:focus-visible::after { background: var(--accent); box-shadow: 0 0 0 1px var(--accent-line); }
    .grip:focus-visible { outline: none; }
    body.resizing, body.resizing * { cursor: col-resize !important; user-select: none; }
    main > #content, main > #composer, main > #chathead { width: 100%; max-width: var(--read-max); margin-left: auto; margin-right: auto; }
    main { padding-left: var(--sp-8); padding-right: var(--sp-8); }
    .listtop { display: none; }      /* Needs you and + New thread live in the sidebar */

    /* the panels are pages beside the sidebar: no backdrop, no floating box */
    #taskmodal, #boardmodal, #learnmodal, #tradermodal, #playmodal { left: var(--side-w); top: var(--head-h); padding: 0;
      background: var(--bg); align-items: stretch; justify-content: stretch; z-index: 40; }
    #taskmodal .box, #boardmodal .box, #learnmodal .box, #tradermodal .box, #playmodal .box {
      --box-pt: var(--sp-4); --page-max: var(--doc-max);
      --box-px: max(var(--sp-8), calc((100vw - var(--side-w) - var(--page-max)) / 2));
      width: 100%; max-width: none; max-height: none; height: 100%; border: 0; border-radius: 0; box-shadow: none;
      animation: view-in var(--dur-2) var(--ease-out); --view-dx: 0px; }
    #boardmodal .box, #tradermodal .box, #playmodal .box { --page-max: var(--wide-max); }
    #boardmodal .box.pagemode { --page-max: var(--doc-max); }
    :is(#taskmodal, #boardmodal, #learnmodal, #tradermodal, #playmodal) .box > h2 { font-size: var(--fs-xl); }
    .bcols { grid-template-columns: repeat(5, minmax(0, 1fr)); overflow-x: visible; }
    .bfilters input { width: auto; flex: 0 1 320px; }
    .pcards { grid-template-columns: repeat(auto-fill, minmax(min(340px, 100%), 1fr)); gap: var(--sp-4); }
    .tr-grid { gap: var(--sp-4); }

    /* a task opened from Tasks: the list stays, docked beside its page */
    body.tsplit #taskmodal { right: auto; width: var(--tlist-w); border-right: 1px solid var(--line); }
    body.tsplit #taskmodal .box { --box-px: var(--sp-5); animation: none; }
    body.tsplit #taskmodal .box > :is(.hint, .tfoot, #unmerged, #holding) { display: none; }
    body.tsplit #taskmodal .task { flex-wrap: wrap; gap: var(--sp-15) var(--sp-2); padding-left: var(--sp-2); padding-right: var(--sp-2); }
    body.tsplit #taskmodal .task .tt { flex: 1 1 calc(100% - var(--sp-8) * 3); min-width: 0; overflow-wrap: break-word; }
    body.tsplit #taskmodal .task > :is(button, a.ghost) { font-size: var(--fs-xs); order: 1; }
    body.tsplit #taskmodal .task::after { content: ""; flex: 1 0 100%; order: 0; }
    body.tsplit #boardmodal { left: calc(var(--side-w) + var(--tlist-w)); }
    body.tsplit #boardmodal .box { --box-px: max(var(--sp-6), calc((100vw - var(--side-w) - var(--tlist-w) - var(--page-max)) / 2)); }
    body.tsplit #taskgrip { display: block; position: fixed; top: var(--head-h); bottom: 0; z-index: 41; margin: 0;
                            left: calc(var(--side-w) + var(--tlist-w) - var(--sp-1)); width: var(--sp-2); }
    body:not(.tsplit) #taskgrip { display: none; }
    .task.open-page { box-shadow: inset 3px 0 0 var(--accent); background: var(--accent-soft); }
    .deskonly { display: inline-flex; }

    /* dialogs in the middle, detail and attachments at the right */
    #fmodal { align-items: center; padding: var(--sp-8); }
    #fmodal .fbox { max-height: 86vh; border-radius: var(--r-xl); }
    #bdetail { top: var(--head-h); width: min(620px, 46vw); border-top-left-radius: var(--r-lg); }

    /* where a click or a key lands */
    .bcard:hover, .pcard:hover, .icard:hover { border-color: var(--accent-line); }
    .task:hover { background: var(--fill-1); }
    .ksel { outline: 2px solid var(--accent); outline-offset: 2px; }
    .task.ksel { outline-offset: -2px; border-radius: var(--r-md); }
    button:focus-visible, a:focus-visible, [tabindex]:focus-visible, summary:focus-visible, select:focus-visible,
    input:focus-visible, textarea:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
    .tr-tab:hover, .seg button:hover:not(.on) { color: var(--ink); background: var(--fill-2); }
    a.plink:hover, .plink:hover { color: var(--accent); }

    /* the right-click menu: a row's own buttons */
    #ctxmenu { position: fixed; z-index: 59; min-width: calc(var(--sp-8) * 6.5); padding: var(--sp-1); background: var(--panel);
               border: 1px solid var(--line); border-radius: var(--r-md); box-shadow: var(--el-3); flex-direction: column; }
    #ctxmenu.open { display: flex; animation: fade-in var(--dur-1) var(--ease-out); }
    #ctxmenu button { all: unset; box-sizing: border-box; display: flex; align-items: center; gap: var(--sp-2);
                      min-height: var(--tap); padding: 0 var(--sp-3); border-radius: var(--r-sm); cursor: pointer;
                      font-size: var(--fs-md); color: var(--ink); }
    #ctxmenu button:hover, #ctxmenu button:focus-visible { background: var(--accent-soft); outline: none; }
    #ctxmenu hr { border: 0; border-top: 1px solid var(--line2); margin: var(--sp-1) 0; }

    /* the shortcut list */
    .keys { display: grid; grid-template-columns: auto 1fr; gap: var(--sp-2) var(--sp-4); margin: var(--sp-3) 0; font-size: var(--fs-md); }
    .keys .kbd { font-size: var(--fs-sm); padding: var(--sp-05) var(--sp-15); justify-self: start; }
    .setrows { display: flex; flex-direction: column; gap: var(--sp-15); margin: var(--sp-3) 0; }
    .setrows button { justify-content: flex-start; display: flex; gap: var(--sp-25); text-align: left; min-height: var(--sn-h); }
    .setrows .note { color: var(--muted); font-size: var(--fs-sm); margin-left: auto; }
  }
  @media (min-width: 1440px) {
    :root { --side-w: 240px; --list-w: 380px; --tlist-w: 480px; --read-max: 900px; }
  }
  @media (min-width: 1800px) {
    :root { --list-w: 420px; --read-max: 960px; }
  }

  /* --- phone (max-width: 1023px) ----------------------------------------
     One breakpoint, one set of measures. On a phone:
     - the sections are one tab bar at the bottom (Needs you with its count,
       Threads, Projects, Tasks, More), clear of the home indicator; the
       header above is the section's name, Search (a row under it while
       open) and New thread; alerts are rows at the top of Needs you;
     - titles and prose are the proportional face and wrap on spaces; ids,
       keys and hashes stay monospace and ellipsize rather than break;
     - chip rows scroll sideways inside themselves instead of wrapping;
     - the board shows one column at a time, picked from a row of tabs;
     - panels and forms are full-screen sheets, their actions pinned to
       the bottom;
     - anything tapped is at least --tap tall, and every field is --field-fs
       so iOS does not zoom the page on focus. */
  @media (max-width: 1023px) {
    /* the file sheet rises from the bottom, clear of the home indicator */
    #filesheet { align-items: flex-end; padding: 0; }
    #filesheet .fsbox { width: 100%; border-radius: var(--r-xl) var(--r-xl) 0 0; border-bottom: 0;
                        padding-bottom: calc(var(--sp-5) + env(safe-area-inset-bottom)); }
    #filesheet .acts > * { flex: 1 1 40%; text-align: center; }
    /* the spend view: this week and the average side by side, the trend under */
    .sptiles { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: var(--sp-2); }
    .sptiles .sptile:last-child { grid-column: 1 / -1; }
    .sptile .tr-big { font-size: var(--fs-xl); }
    .spnote { font-size: var(--fs-2xs); }
    :root {
      --tap: 44px;                     /* Apple's minimum hit target */
      --field-fs: 16px;                /* below this, iOS zooms in on focus */
      --gutter: 12px;
      --safe-l: max(var(--gutter), env(safe-area-inset-left));
      --safe-r: max(var(--gutter), env(safe-area-inset-right));
      --safe-t: max(var(--gutter), env(safe-area-inset-top));
      --safe-b: env(safe-area-inset-bottom);
    }
    body { font-size: var(--fs-base); }
    html, body { overflow-x: hidden; }

    /* header: the section's name, then Search and New thread */
    header { position: relative; flex-wrap: nowrap; gap: var(--sp-2); padding: var(--sp-15) var(--safe-r) var(--sp-15) var(--safe-l);
             padding-top: max(var(--sp-15), env(safe-area-inset-top)); }
    header > svg { width: 30px; height: 20px; }
    header h1, header .lbl, header .wide { display: none; }
    #tabtitle { display: block; min-width: 0; font-size: var(--fs-lg); font-weight: var(--fw-semi);
                white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    #botdot { margin: 0 var(--sp-05); }
    /* the sections are the tab bar's: only the two icon buttons stay here */
    header > .hbtn:not(.phoneonly), .hmore { display: none; }
    header button.hbtn.phoneonly { display: inline-grid; place-items: center; width: var(--tap); height: var(--tap);
                                   min-height: 0; padding: 0; border: 0; border-radius: var(--r-pill);
                                   background: var(--fill-1); color: var(--ink); }
    header button.hbtn.hsearch { margin-left: auto; }
    header .hbtn .ico { width: var(--sp-5); height: var(--sp-5); }
    .ico { fill: none; stroke: currentColor; stroke-width: 1.8; stroke-linecap: round; stroke-linejoin: round; }
    #search { display: none; order: 9; flex: 1 1 100%; width: auto; margin: var(--sp-1) 0 var(--sp-05);
              min-height: var(--tap); }
    body.searching header { flex-wrap: wrap; }
    body.searching #search { display: block; }
    #searchresults { left: 8px; right: 8px; width: auto; }
    #searchresults .hit { overflow-wrap: anywhere; }
    /* alerts: never a bar above the page; rows at the top of Needs you --
       at most about two and a half of them tall, the rest scrolled to inside,
       so on a short phone (an SE) Needs you still has the screen */
    #alertbar { display: none; }
    body:not(.home-threads) #inboxalerts:not(:empty) { display: block; flex: none;
      padding: var(--sp-25) var(--safe-r) 0 var(--safe-l);
      max-height: 28dvh; overflow-y: auto; overscroll-behavior: contain; }
    /* while more rows are below, the bottom fades (a mask reads only alpha: any opaque token) */
    #inboxalerts.more { -webkit-mask-image: linear-gradient(to bottom, var(--ink) calc(100% - var(--sp-8)), transparent);
                        mask-image: linear-gradient(to bottom, var(--ink) calc(100% - var(--sp-8)), transparent); }
    #inboxalerts .arow { grid-template-columns: var(--sp-5) minmax(0, 1fr) auto; margin-bottom: var(--sp-2);
                         border: 1px solid var(--bad-line); border-radius: var(--r-md); background: var(--bad-soft); }
    #inboxalerts .arow.warn { border-color: var(--warn-line); background: var(--warn-soft); }
    #inboxalerts .arow:last-child { border-bottom: 1px solid var(--bad-line); }
    #inboxalerts .arow.warn:last-child { border-bottom-color: var(--warn-line); }
    #inboxalerts .arow button { min-height: 36px; padding: 0 var(--sp-3); font-size: var(--fs-md); }
    #inboxalerts .arow .ax { min-width: var(--tap); min-height: var(--tap); padding: 0; }
    .arow { grid-template-columns: var(--sp-5) minmax(0, 1fr) auto; }

    /* the tab bar: the sections, at the bottom, clear of the home indicator */
    :root { --tabbar-h: calc(54px + var(--safe-b)); }
    #tabbar { display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); flex: none; position: relative; z-index: 44;
              background: var(--sunken); border-top: 1px solid var(--line);
              padding: var(--sp-1) max(var(--sp-1), env(safe-area-inset-right)) var(--safe-b) max(var(--sp-1), env(safe-area-inset-left)); }
    /* a thread has the screen (and its composer), the keyboard the bottom */
    body.reading #tabbar, body.kb #tabbar { display: none; }
    #tabbar .tab { position: relative; display: flex; flex-direction: column; align-items: center; justify-content: center;
                   gap: var(--sp-05); min-height: 49px; padding: var(--sp-05) 0; border: 0; background: none;
                   color: var(--muted); font-family: var(--sans); font-size: var(--fs-2xs); font-weight: var(--fw-medium);
                   cursor: pointer; }
    #tabbar .tab .ico { width: var(--sp-6); height: var(--sp-6); stroke-width: 1.7; }
    #tabbar .tab.on { color: var(--accent); }
    #tabbar .tab .tbc { position: absolute; top: 0; left: calc(50% + var(--sp-15)); min-width: 18px; height: 18px;
                        padding: 0 var(--sp-15); border-radius: var(--r-pill); background: var(--bad); color: var(--on-bad);
                        font-size: var(--fs-2xs); font-weight: var(--fw-bold); line-height: 18px; text-align: center; }
    #tabbar .tab .tbc:empty { display: none; }
    /* panels stop at the tab bar, so it stays to switch from them */
    body:not(.reading):not(.kb) :is(#taskmodal, #boardmodal, #learnmodal, #tradermodal, #playmodal) { bottom: var(--tabbar-h); }
    #taskmodal .box, #boardmodal .box, #learnmodal .box, #tradermodal .box, #playmodal .box { padding-bottom: var(--sp-5); }
    body:not(.reading):not(.kb) #toast { bottom: calc(var(--tabbar-h) + var(--sp-3)); }
    /* More: the rest of the sections, a sheet over the page above the bar */
    #moresheet.open { display: flex; position: fixed; left: 0; right: 0; top: 0; bottom: var(--tabbar-h); z-index: 43;
                      align-items: flex-end; background: var(--scrim); }
    #moresheet .box { width: 100%; background: var(--sunken); border-top: 1px solid var(--line);
                      border-radius: var(--r-xl) var(--r-xl) 0 0; box-shadow: var(--el-3);
                      padding: var(--sp-2) var(--safe-r) var(--sp-25) var(--safe-l); animation: sheet-up var(--dur-3) var(--ease-out); }
    #moresheet .mrow { display: flex; align-items: center; gap: var(--sp-35); width: 100%; min-height: 52px;
                       padding: 0 var(--sp-2); border: 0; border-bottom: 1px solid var(--line-soft); background: none;
                       color: var(--ink); font-family: var(--sans); font-size: var(--fs-base); text-align: left; cursor: pointer; }
    #moresheet .mrow:last-child { border-bottom: 0; }
    #moresheet .mrow.on { color: var(--accent); }
    #moresheet .mrow .ico { width: 22px; height: 22px; flex: none; color: var(--muted); }
    #moresheet .mrow.on .ico { color: var(--accent); }
    #moresheet .mrow .mnote { margin-left: auto; color: var(--muted); font-size: var(--fs-sm); }

    /* the list and the open thread take turns */
    .layout { display: block; flex: 1; overflow: hidden; }
    .listcol { height: 100%; width: auto; }
    /* the list starts at the top: + New thread is the header's ✏️, the
       stats strip is Spend's (?view=stats still opens it here) */
    .listtop { display: none; }
    #dashm { margin: var(--sp-2) var(--safe-r) 0 var(--safe-l); }
    #dashm summary { min-height: var(--tap); display: flex; align-items: center;
                     white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    nav { width: auto; border-right: 0; flex: 1; min-height: 0;
          padding: var(--sp-2) var(--safe-r) var(--sp-25) var(--safe-l); }
    main { display: none; height: 100%; padding: var(--sp-2) var(--safe-r) 0 var(--safe-l); }
    body.reading .listcol { display: none; }
    body.reading main { display: flex; }
    #dash { display: none; }
    /* home: Needs you first; Threads is the list as it was */
    #inbox { display: none; }
    #homebtn, #inboxphone .ihd { display: none; }
    body:not(.home-threads) .listtop, body:not(.home-threads) #dashm,
      body:not(.home-threads) #kindfilter, body:not(.home-threads) #list { display: none; }
    body:not(.home-threads) #inboxphone { display: block; flex: 1; min-height: 0; overflow-y: auto;
      overscroll-behavior: contain; overflow-x: hidden; /* a last guard: what is in it wraps or cuts itself */
      padding: var(--sp-25) var(--safe-r) var(--sp-25) var(--safe-l); }
    .icard .acts button { flex: 1 1 auto; }
    body.stats-open #dashm { display: block; }
    #dashphone .tiles { gap: var(--sp-35) var(--sp-6); }
    #dashphone .tile .n { font-size: var(--fs-xl); }
    #dashphone .xlabels span { white-space: nowrap; overflow: visible; }

    /* chip rows: one line. The list's is Conversations, Unread and More,
       which fit; its menu drops over the list, so the row does not clip. */
    #kindfilter { flex-wrap: nowrap; overflow: visible; }
    .bpick::-webkit-scrollbar { display: none; }
    #kindfilter { padding: var(--sp-2) var(--safe-r) var(--sp-2) var(--safe-l); gap: var(--sp-15); }
    #kindfilter button, #nightly button, #unmerged .b, #holding .b, #tprojchips button, #kindfilter .kmore summary {
      flex: none; white-space: nowrap; font-family: var(--sans); font-size: var(--fs-md);
      min-height: var(--tap); padding: 0 var(--sp-3); border-radius: var(--r-md); }
    #kindfilter .kmore summary { display: flex; align-items: center; border-radius: var(--r-pill); }
    #kindfilter .kmenu button { min-height: var(--tap); border-radius: var(--r-sm); }
    /* the task panel's strips are actions, not filters: they wrap, under
       their label */
    #nightly .nlabel, #unmerged .nlabel, #holding .nlabel {
      flex: 1 1 100%; font-family: var(--sans); font-size: var(--fs-md); }
    #nightly, #unmerged, #holding { padding-bottom: var(--sp-2); }
    /* the nightly schedule is a dozen projects: one sideways row under its
       label, not six rows of buttons before the first task */
    #nightly { flex-wrap: nowrap; overflow-x: auto; scrollbar-width: none; overscroll-behavior-x: contain;
               margin: 0 calc(-1 * var(--safe-r)) 0 calc(-1 * var(--safe-l));
               padding-left: var(--safe-l); padding-right: var(--safe-r); }
    #nightly::-webkit-scrollbar { display: none; }
    #nightly .nlabel { position: sticky; left: 0; flex: none; }
    /* filters read as pills */
    #kindfilter button, #nightly button, .bpick button { border-radius: var(--r-pill); }

    /* thread rows: edge to edge, the row a tap target of its own; the
       mock's sizes, so six and more fit a phone's screen */
    .card { padding: var(--sp-2) var(--sp-4) var(--sp-2) var(--sp-25); }
    .card .pv { font-size: var(--fs-md); line-height: 1.35; }
    .card .hidebtn { width: var(--tap); height: var(--tap); font-size: var(--fs-lg);
                     margin: calc(-1 * var(--sp-25)) calc(-1 * var(--sp-25)) calc(-1 * var(--sp-25)) 0; }
    .badge { font-family: var(--sans); font-size: var(--fs-xs); padding: var(--sp-05) var(--sp-2); }

    /* the open thread */
    .toolbar { gap: var(--sp-15); }
    .toolbar code { flex: 1 1 100%; min-width: 0; white-space: nowrap; overflow: hidden;
                    text-overflow: ellipsis; word-break: normal; }
    .msg { max-width: 100%; }
    .bubble { overflow-wrap: break-word; word-break: normal; }
    .bubble pre, details pre { white-space: pre-wrap; overflow-wrap: anywhere; }
    .turnbar .what { max-width: 100%; }
    .ctx { overflow-wrap: break-word; }
    .ctx button.ghost { min-height: 36px; padding: 0 var(--sp-25); }
    .ev { flex-wrap: wrap; row-gap: 0; }
    .ev .d { flex: 1 1 100%; min-width: 0; overflow-wrap: anywhere; padding-left: var(--sp-05); }
    .artifacts .f { flex-wrap: wrap; overflow-wrap: anywhere; }
    #transcript { scroll-margin-bottom: 130px; }   /* clear of the composer */
    #composer { padding-bottom: max(var(--sp-25), var(--safe-b)); }
    body.kb #composer { padding-bottom: var(--sp-2); }      /* the keyboard covers the indicator */
    #composer textarea { min-height: var(--tap); }
    #composer .crow button.act { min-width: 64px; }
    #quick button.qr { min-height: 36px; }

    /* the open thread is a chat: it has the screen, under its own header */
    body { height: var(--vvh, 100dvh); }
    body.reading header { display: none; }
    body.reading main { padding-top: 0; }
    #backbtn, body.reading #backbtn { display: none; }
    body.reading #thead { display: none; }
    body.reading.threadinfo #thead { display: block; padding-top: var(--sp-25); }
    /* back | the title, on up to two lines | ⋯ ; under the title, what the
       thread is doing, its files, its project and Stop */
    body.reading #chathead { display: grid; grid-template-columns: auto minmax(0, 1fr) auto; align-items: center;
      gap: 0 var(--sp-1); position: sticky;
      top: 0; z-index: 6; background: var(--bg); border-bottom: 1px solid var(--line);
      margin: 0 calc(-1 * var(--safe-r)) 0 calc(-1 * var(--safe-l));
      padding: max(var(--sp-15), env(safe-area-inset-top)) var(--safe-r) var(--sp-15) max(var(--sp-05), env(safe-area-inset-left)); }
    #chathead button { background: none; border: 0; color: var(--ink); cursor: pointer;
                       min-width: var(--tap); min-height: var(--tap); padding: 0 var(--sp-2); flex: none; }
    #chathead .cback { font-size: var(--fs-glyph); line-height: 1; color: var(--gold); padding: 0 var(--sp-15) var(--sp-1); }
    #chathead .cback { grid-row: 1 / 3; align-self: start; }
    #chathead .ctitle { min-width: 0; padding-top: var(--sp-1); }
    #chathead .ctitle b { display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; overflow: hidden;
                          font-size: var(--fs-lg); font-weight: var(--fw-bold); line-height: 1.25;
                          overflow-wrap: break-word; }
    #chathead .ctitle b.untitled { color: var(--muted); font-style: italic; font-weight: var(--fw-medium); }
    #chathead .csub { grid-column: 2 / 4; display: flex; gap: var(--sp-25); align-items: center; min-width: 0;
                      font-size: var(--fs-sm); color: var(--muted); white-space: nowrap; overflow: hidden;
                      padding: var(--sp-05) 0 var(--sp-05); }
    #chathead .csub button { min-width: 0; min-height: 32px; padding: 0 var(--sp-1); flex: none; font-size: var(--fs-sm); }
    #chathead .cproj { border: 1px solid var(--line); border-radius: var(--r-sm); padding: 0 var(--sp-15);
                       color: var(--silk); overflow: hidden; text-overflow: ellipsis; flex: 0 1 auto;
                       min-width: 0; }
    #chathead .cst { flex: none; }
    #chathead .cst.run { color: var(--ok); }
    #chathead .cst.bad { color: var(--bad); }
    #chathead .csub .ctalk { border: 1px solid var(--line); border-radius: var(--r-pill); padding: 0 var(--sp-25); }
    #chathead .csub .ctalk.op { border-color: var(--accent-line); color: var(--accent); }
    #chathead .csub .cstop { margin-left: auto; border: 1px solid var(--line); border-radius: var(--r-pill);
                             padding: 0 var(--sp-25); }
    #chathead .cinfo { grid-column: 3; grid-row: 1; align-self: start; width: var(--tap); padding: 0;
                       border-radius: var(--r-pill); background: var(--fill-1); font-size: var(--fs-lg); line-height: 1; }
    body.reading #transcript { padding-top: var(--sp-25); }
    /* the chat: the shared measures, a size up for a thumb and a phone's eye */
    :root { --chat-fs: 15.5px; --chat-lh: 1.45; --bubble-r: 18px; --bubble-pad: 9px 13px;
            --chat-gap: var(--sp-25); --meta-fs: 11.5px; }
    .cmsg { max-width: 92%; }
    .cmsg.user, #tlive .msg.user { max-width: 85%; }
    .ctl { min-height: 36px; font-size: var(--fs-md); }
    .fchip { max-width: 70vw; padding: var(--sp-15) var(--sp-3); }
    .athumb { width: 72px; height: 72px; }
    .dgrid { grid-template-columns: repeat(3, minmax(0, 1fr)); }
    .tpimgs { grid-template-columns: repeat(3, minmax(0, 1fr)); }
    .chain .crow { min-height: 36px; font-size: var(--fs-md); }
    #attdrawer .box { top: auto; left: 0; width: 100%; height: 82dvh; border-left: 0;
                      border-top: 1px solid var(--line); border-radius: var(--r-xl) var(--r-xl) 0 0;
                      transform: translateY(100%); }
    #attdrawer.open .box { transform: none; }
    #mview .vnav { display: none; }
    #mview .vbar .vlabel { display: none; }
    #chathead .cattach { font-size: var(--fs-base); color: var(--muted); padding: 0 var(--sp-1); min-width: 40px; }
    #jumppill { min-height: 38px; font-size: var(--fs-md); }
    body.reading .typing .tstop { display: none; }   /* Stop is in the header */
    #composer .crow { align-items: flex-end; gap: var(--sp-15); }
    #composer textarea { height: auto; min-height: var(--tap); line-height: 22px;
                         padding: var(--sp-25) var(--sp-3); border-radius: var(--r-xl); resize: none;
                         overflow-y: hidden; font-family: var(--sans); }
    #composer .crow button.act { min-height: var(--tap); border-radius: var(--r-xl); }
    #composer label.attach { padding: 0; }

    /* panels: whole-screen sheets, scrolling inside, closed by their ✕ */
    #taskmodal, #boardmodal, #learnmodal, #tradermodal, #playmodal, #fmodal { padding: 0; }
    #taskmodal .box, #boardmodal .box, #learnmodal .box, #tradermodal .box, #playmodal .box, #fmodal .fbox {
      width: 100%; max-width: 100%; height: 100%; max-height: none; border-radius: 0;
      border: 0; -webkit-overflow-scrolling: touch; overscroll-behavior: contain; box-shadow: none;
      padding: var(--safe-t) var(--safe-r) calc(var(--sp-5) + var(--safe-b)) var(--safe-l);
      animation-name: sheet-up; }
    #taskmodal .box, #boardmodal .box, #learnmodal .box, #tradermodal .box, #playmodal .box {
      --box-pt: var(--safe-t); --box-px: var(--safe-l); padding-top: 0; }
    .sheet-ghost > .box, .sheet-ghost > .fbox { animation-name: sheet-down !important; }
    #taskmodal h2, #boardmodal h2, #learnmodal h2, #tradermodal h2, #playmodal h2 { font-size: var(--fs-xl); gap: var(--sp-2); }
    :is(#taskmodal, #boardmodal, #learnmodal, #tradermodal, #playmodal) .box > h2 { min-height: calc(var(--box-pt) + var(--tap) + var(--sp-25)); padding-right: calc(var(--box-px) + var(--tap)); }
    #tradermodal .box { --box-px: max(var(--sp-3), var(--safe-l)); padding-left: max(var(--sp-3), var(--safe-l)); padding-right: max(var(--sp-3), var(--safe-r)); }
    .xclose { position: sticky; top: 0; z-index: 2; }
    :is(#taskmodal, #boardmodal, #learnmodal, #tradermodal, #playmodal) .box > .xclose { --xtop: calc(var(--box-pt) - var(--sp-05)); }
    /* a mock on a phone: the frame takes the width, comments a sheet over it */
    .mv-stage { padding: 0; }
    .mv-stage iframe { border: 0; border-radius: 0; box-shadow: none; }
    .mv-from { flex-basis: 100%; }
    .mv-bar { gap: var(--sp-15); }
    #mvcbtn .lbl { display: none; }
    .mv-side { position: absolute; left: 0; right: 0; bottom: 0; width: auto; max-height: 60%; border-left: 0;
               border-top: 1px solid var(--line); box-shadow: var(--el-3);
               padding-bottom: calc(var(--sp-3) + env(safe-area-inset-bottom)); }
    #mockview .mv-body { position: relative; }
    /* the Trader's tabs: one row, scrolled sideways inside itself */
    .tr-tabs { flex-wrap: nowrap; overflow-x: auto; scrollbar-width: none; margin: var(--sp-1) 0 var(--sp-2);
               overscroll-behavior-x: contain; }
    .tr-tabs::-webkit-scrollbar { display: none; }
    .tr-tab { flex: none; min-height: var(--tap); padding: 0 var(--sp-35); font-size: var(--fs-base); }
    /* the Research tab on a phone: rows stack, figures under the name */
    .rs-nav { overflow-x: auto; scrollbar-width: none; }
    .rs-pg { flex: none; min-height: var(--tap); }
    .rs-row { grid-template-columns: minmax(0, 1fr) auto; }
    .rs-figs { grid-column: 1 / -1; grid-row: 2; text-align: left; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: var(--sp-15); }
    .rs-add { grid-column: 2; grid-row: 1; align-self: start; }
    .rs-heads { gap: var(--sp-3) var(--sp-4); }
    .rs-filters select { flex: 1 1 40%; min-width: 0; }
    .rs-mt .rs-basis { display: none; }        /* a row's tap shows its basis */
    /* the list and a thread take turns, each sliding in from its side */
    body.reading main { animation: view-in var(--dur-3) var(--ease-out); }
    body.back .listcol { --view-dx: -24px; animation: view-in var(--dur-3) var(--ease-out); }
    .box .hint { font-size: var(--fs-md); }
    #bdetail { width: 100vw; border-left: 0;
      padding: var(--safe-t) var(--safe-r) calc(var(--sp-5) + var(--safe-b)) var(--safe-l); }
    #bdetail h3 { overflow-wrap: break-word; padding-right: var(--sp-1); }
    #bdetail .sub, .task .sub, .bcard .sub { overflow-wrap: anywhere; }
    #bdetail .goal, .task .goal { font-family: var(--sans); font-size: var(--fs-md); }
    #bdetail .acts { display: flex; flex-wrap: wrap; gap: var(--sp-15); }

    /* the task panel */
    .task { flex-wrap: wrap; gap: var(--sp-15) var(--sp-2); }
    .task .tt { flex: 1 1 calc(100% - 90px); min-width: 0; overflow-wrap: break-word; }
    .task .more > summary { list-style-position: inside;
                            font-family: var(--sans); font-size: var(--fs-base); color: var(--ink);
                            font-weight: var(--fw-semi); overflow-wrap: break-word; }
    .task .sub { overflow-wrap: anywhere; }

    /* projects: overview cards and one board column at a time */
    .bfilters select, .bfilters input { flex: 1 1 140px; width: auto; min-width: 0;
                                        min-height: var(--tap); }
    .pcard { font-size: var(--fs-md); }
    .pcard h3 { flex-wrap: wrap; overflow-wrap: anywhere; }
    .pcard h3 .gear { min-width: var(--tap); min-height: var(--tap); }
    .bhead { flex-wrap: wrap; }
    .bpick { display: flex; gap: var(--sp-15); overflow-x: auto; scrollbar-width: none;
             margin: 0 0 var(--sp-25); padding-bottom: var(--sp-05); }
    .bpick button { flex: none; white-space: nowrap; min-height: var(--tap); padding: 0 var(--sp-3);
                    font-size: var(--fs-md); background: transparent; color: var(--muted);
                    border: 1px solid var(--line); border-radius: var(--r-md); }
    .bpick button.on { background: var(--accent-soft); color: var(--gold); border-color: var(--accent-line); }
    .bpick button b { color: var(--ink); margin-left: var(--sp-1); }
    .bcols { grid-template-columns: 1fr; display: block; overflow: visible; }
    .bcols .bcol { display: none; background: none; border: 0; padding: 0; }
    .bcols[data-show="backlog"] .bcol[data-col="backlog"],
    .bcols[data-show="running"] .bcol[data-col="running"],
    .bcols[data-show="review"] .bcol[data-col="review"],
    .bcols[data-show="needs"] .bcol[data-col="needs"],
    .bcols[data-show="done"] .bcol[data-col="done"] { display: block; }
    .bcol > h4 { display: none; }
    .bcard { font-size: var(--fs-base); padding: var(--sp-25) var(--sp-3); }
    .bcard .tt { overflow-wrap: break-word; word-break: normal; }
    .bthreads .b { min-height: var(--tap); }

    /* forms: labelled fields, the actions pinned to the bottom of the sheet */
    #fmodal .fbox { padding-bottom: 0; }
    .tform h3 { font-size: var(--fs-xl); overflow-wrap: break-word; }
    .tform label { font-size: var(--fs-md); }
    .tform .choice { font-size: var(--fs-base); }
    .tform .choice input { width: 20px; height: 20px; flex: none; margin-top: 1px; }
    .tform .line { flex-wrap: wrap; }
    .tform .line input[type=text] { flex: 1 1 180px; min-width: 0; }
    .tform input[type=text], .tform select, .tform textarea { min-height: var(--tap); }
    .tform textarea { font-family: var(--sans); }
    .tform .note code, .tform .sub { overflow-wrap: anywhere; }
    .tform .acts { position: sticky; bottom: 0; z-index: 2; background: var(--bg);
                   margin: var(--sp-35) calc(-1 * var(--safe-r)) 0 calc(-1 * var(--safe-l));
                   padding: var(--sp-25) var(--safe-r) max(var(--sp-3), var(--safe-b)) var(--safe-l);
                   border-top: 1px solid var(--line); flex-wrap: wrap; }
    .tform .acts button { flex: 1 1 0; }
    .tform .rtarget .note code { overflow-wrap: anywhere; }
    .tform pre.goal { white-space: pre-wrap; overflow-wrap: anywhere; }

    /* learnings */
    .lform input.text, .lform input.scope { flex: 1 1 100%; width: auto; min-width: 0; }
    .lform select { min-height: var(--tap); }
    .lrow { flex-wrap: wrap; align-items: center; gap: var(--sp-1) var(--sp-2); }
    .lrow .del { order: 1; margin-left: auto; }
    .lrow .body { order: 2; flex: 1 1 100%; min-width: 0; overflow-wrap: break-word;
                  padding-left: var(--sp-1); }
    .lrow .scope { overflow-wrap: anywhere; }
    .lrow .tog, .lrow .del { min-width: var(--tap); min-height: var(--tap); }

    /* fingers, not a pointer */
    button.act, button.ghost, a.ghost { min-height: var(--tap); padding: 0 var(--sp-35); font-size: var(--fs-base); }
    a.ghost { display: inline-flex; align-items: center; text-decoration: none; }
    .bcard .acts button, .seg button { min-height: var(--tap); padding: 0 var(--sp-3); font-size: var(--fs-base); }
    .seg { flex: none; }
    label.attach { min-width: var(--tap); min-height: var(--tap); }
    .chip button { min-width: 36px; min-height: 36px; }
    .bcol > h4 button { min-height: 0; padding: var(--sp-05) var(--sp-2); }
    input, select, textarea, #search, #composer textarea, .tform input[type=text],
      .tform select, .tform textarea, .lform select, .lform input,
      .bfilters select, .bfilters input { font-size: var(--field-fs); }
  }
  /* the narrowest phones (SE, mini): a little less room per button */
  @media (max-width: 380px) {
    header button.hbtn { min-width: 40px; padding: 0 var(--sp-15); }
  }
  /* a deep link lands on its state at once (instantly() in the script) */
  body.instant *, body.instant *::before, body.instant *::after { transition: none !important; }
  /* Reduced motion: nothing rises, breathes, slides or unfolds -- every
     state is reached at once. Last, so it outranks every rule above. */
  @media (prefers-reduced-motion: reduce) {
    :root { --t-fast: 0ms; --t: 0ms; --t-fold: 0ms; --rise: 0px;
            --dur-1: 0ms; --dur-2: 0ms; --dur-3: 0ms; }
    .sheet-ghost, #fxlayer > * { display: none !important; }
    *, *::before, *::after { animation: none !important; transition: none !important;
                             scroll-behavior: auto !important; }
    .tdots i { opacity: .7; }
  }
</style>
</head>
<body>
<aside id="sidenav" aria-label="Sections">
  <div class="snbrand"><svg viewBox="40 100 440 280" aria-hidden="true">
    <path d="M414,254 C 442,238 452,210 438,186 C 420,155 350,128 268,140 C 186,152 108,196 74,244 C 52,276 62,310 104,314"
          fill="none" stroke="#ECB22E" stroke-width="14" stroke-linecap="round" stroke-dasharray="24 18"/>
    <circle cx="118" cy="318" r="30" fill="#EFE2CC"/><circle cx="170" cy="296" r="38" fill="#F6EEDF"/>
    <circle cx="228" cy="282" r="45" fill="#EFE2CC"/><circle cx="290" cy="276" r="51" fill="#F6EEDF"/>
    <circle cx="360" cy="286" r="57" fill="#F6EEDF"/>
    <circle cx="346" cy="270" r="7.5" fill="#331233"/><circle cx="382" cy="272" r="7.5" fill="#331233"/>
    <path d="M352,296 q12,10 26,2" fill="none" stroke="#331233" stroke-width="5" stroke-linecap="round"/>
  </svg><span class="snname">Silkworm</span><span id="sndot" title="bot status"></span></div>
  <button class="snnew act" onclick="newThreadForm()" title="Start a new thread">+ New thread</button>
  <div class="sngroup" role="navigation" aria-label="Sections">
    <button class="snitem" id="sn-inbox" onclick="deskNav('inbox')" title="Needs you — what is waiting on you">📥<span class="snl">Needs you</span><span class="sncount" id="snc-inbox"></span></button>
    <button class="snitem" id="sn-threads" onclick="deskNav('threads')" title="Threads — the conversations">💬<span class="snl">Threads</span><span class="sncount" id="snc-threads"></span></button>
    <button class="snitem" id="sn-projects" onclick="deskNav('projects')" title="Projects — boards and backlogs">🗂<span class="snl">Projects</span></button>
    <button class="snitem" id="sn-trader" onclick="deskNav('trader')" title="Trader — read-only status">📈<span class="snl">Trader</span></button>
    <button class="snitem" id="sn-playground" onclick="deskNav('playground')" title="Playground — mocks agents shared, running live">🧪<span class="snl">Playground</span><span class="sncount" id="snc-playground"></span></button>
    <button class="snitem" id="sn-tasks" onclick="deskNav('tasks')" title="Tasks — the work Silkworm manages">📋<span class="snl">Tasks</span><span class="sncount" id="snc-tasks"></span></button>
    <button class="snitem" id="sn-spend" onclick="deskNav('spend')" title="Spend — per project per week">💰<span class="snl">Spend</span></button>
    <button class="snitem" id="sn-learnings" onclick="deskNav('learnings')" title="Learnings — what threads are told">🧠<span class="snl">Learnings</span></button>
  </div>
  <div class="snfill"></div>
  <div class="sngroup">
    <button class="snitem" id="sn-search" onclick="deskSearch()" title="Search threads and tasks (/ or ⌘K)">🔍<span class="snl">Search</span><kbd>⌘K</kbd></button>
    <button class="snitem" id="sn-settings" onclick="deskSettings()" title="Settings — theme, notifications, quiet hours">⚙️<span class="snl">Settings</span></button>
    <button class="snitem" id="sn-keys" onclick="deskKeys()" title="Keyboard shortcuts (?)">⌨️<span class="snl">Shortcuts</span><kbd>?</kbd></button>
  </div>
</aside>
<header>
  <svg viewBox="40 100 440 280">
    <path d="M414,254 C 442,238 452,210 438,186 C 420,155 350,128 268,140 C 186,152 108,196 74,244 C 52,276 62,310 104,314"
          fill="none" stroke="#ECB22E" stroke-width="14" stroke-linecap="round" stroke-dasharray="24 18"/>
    <circle cx="118" cy="318" r="30" fill="#EFE2CC"/><circle cx="170" cy="296" r="38" fill="#F6EEDF"/>
    <circle cx="228" cy="282" r="45" fill="#EFE2CC"/><circle cx="290" cy="276" r="51" fill="#F6EEDF"/>
    <circle cx="360" cy="286" r="57" fill="#F6EEDF"/>
    <circle cx="346" cy="270" r="7.5" fill="#331233"/><circle cx="382" cy="272" r="7.5" fill="#331233"/>
    <path d="M352,296 q12,10 26,2" fill="none" stroke="#331233" stroke-width="5" stroke-linecap="round"/>
  </svg>
  <h1>Silkworm<span class="wide"> sessions</span></h1>
  <span id="tabtitle">Needs you</span>
  <span id="botdot" title="bot status"></span>
  <button class="ghost hbtn hfirst" onclick="toggleTasks()">📋<span class="lbl"> Tasks</span><span id="taskbadge"></span></button>
  <button class="ghost hbtn" onclick="toggleBoard()" title="per-project boards and backlogs">🗂<span class="lbl"> Projects</span></button>
  <button class="ghost hbtn phoneonly hsearch" onclick="toggleSearch()" title="search threads and tasks" aria-label="search threads and tasks"><svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><circle cx="11" cy="11" r="6"/><path d="M20 20l-4.5-4.5"/></svg></button>
  <button class="ghost hbtn phoneonly" onclick="newThreadForm()" title="new thread" aria-label="new thread"><svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 20h4L19 9l-4-4L4 16z"/><path d="M13 7l4 4"/></svg></button>
  <div class="hmore">
  <button class="ghost hbtn" onclick="toggleLearn()" title="learnings">🧠<span class="lbl"> Learnings</span></button>
  <button class="ghost hbtn" onclick="toggleTrader()" title="trader: is it OK, and what is it doing (read-only)">📈<span class="lbl"> Trader</span></button>
  <button class="ghost hbtn" onclick="togglePlay()" title="playground: mocks agents shared, running live">🧪<span class="lbl"> Playground</span></button>
  <button class="ghost hbtn wide" onclick="nameAllThreads()" title="name every untitled thread">✎ Name untitled</button>
  <button class="ghost hbtn" id="notifybtn" onclick="enableNotifications()" title="Enable notifications">🔔<span class="lbl" id="notifylbl"> Notify</span></button>
  <button class="ghost hbtn" id="notifyset" onclick="notifySettings()" title="notification settings: kinds, projects, quiet hours">🔕<span class="lbl"> Quiet hours</span></button>
  <button class="ghost hbtn" id="themebtn" onclick="cycleTheme()" title="theme: dark, light, or the system's">◐<span class="lbl" id="themelbl"> Dark</span></button>
  </div>
  <input id="search" placeholder="Search threads and tasks…" autocomplete="off" aria-label="Search threads and tasks (⌘K)" title="Search threads and tasks (⌘K / Ctrl-K)">
</header>
<div id="alertbar"></div>
<div id="searchresults"></div>
<div class="layout">
  <div class="listcol">
    <div id="inboxalerts" aria-label="Alerts"></div>
    <div id="inboxphone" class="inbox"></div>
    <div class="listtop"><button class="ghost" id="homebtn" onclick="goHome()" title="what needs you">📥 Needs you<span id="homecount"></span></button><button class="act" onclick="newThreadForm()">+ New thread</button></div>
    <details id="dashm" ontoggle="if(!this.open)document.body.classList.remove('stats-open')"><summary id="dashsum">📊 Stats</summary><div id="dashphone"></div></details>
    <div id="kindfilter"></div>
    <nav id="list"><div id="listskel" class="skels" aria-hidden="true"><div class="skel skel-card"></div><div class="skel skel-card"></div><div class="skel skel-card"></div><div class="skel skel-card"></div><div class="skel skel-card"></div></div></nav>
  </div>
  <div id="listgrip" class="grip" role="separator" aria-orientation="vertical" aria-label="Resize the thread list" title="Drag to resize · double-click to reset" tabindex="0"></div>
  <main>
    <button id="backbtn" class="ghost" onclick="closeSession()">‹ Sessions</button>
    <div id="chathead"></div>
    <div id="content">
      <div id="inbox" class="inbox"></div>
      <div id="dash"></div>
      <div id="transcript"><div id="thead"><div class="empty">Pick a session on the left.</div></div><div id="tearlier"></div><div id="tmsgs"></div><div id="tlive"></div><div id="tplan"></div></div>
    </div>
    <div id="composer">
      <button id="jumppill" onclick="toEnd(true)">↓ New messages</button>
      <div id="quick" role="toolbar" aria-label="Quick replies to the operator" hidden></div>
      <div id="chips"></div>
      <div class="crow">
        <label class="ghost attach" title="attach files or photos">📎<input type="file" id="attach" multiple onchange="addFiles(this.files, 'reply'); this.value = ''"></label>
        <textarea id="reply" placeholder="Message this thread (also posts to Slack) — !project, !stop, !reset, !brief… work too"></textarea>
        <button class="act" id="sendbtn" onclick="sendReply()">Send</button>
      </div>
    </div>
  </main>
</div>
<div id="tabbar" role="tablist" aria-label="Sections">
  <button class="tab on" id="tb-inbox" role="tab" aria-selected="true" onclick="phoneTab('inbox')"><svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M3 13h5l2 3h4l2-3h5"/><path d="M5 5h14l2 8v6H3v-6z"/></svg><span class="tbl">Needs you</span><span class="tbc" id="tbc-inbox"></span></button>
  <button class="tab" id="tb-threads" role="tab" aria-selected="false" onclick="phoneTab('threads')"><svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 5h16v11H9l-5 4z"/></svg><span class="tbl">Threads</span></button>
  <button class="tab" id="tb-projects" role="tab" aria-selected="false" onclick="phoneTab('projects')"><svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M3 7h7l2 2h9v10H3z"/></svg><span class="tbl">Projects</span></button>
  <button class="tab" id="tb-tasks" role="tab" aria-selected="false" onclick="phoneTab('tasks')"><svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><rect x="5" y="4" width="14" height="17" rx="2"/><path d="M9 9h6M9 13h6M9 17h4"/></svg><span class="tbl">Tasks</span></button>
  <button class="tab" id="tb-more" role="tab" aria-selected="false" onclick="phoneTab('more')"><svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><circle cx="6" cy="12" r="1.3"/><circle cx="12" cy="12" r="1.3"/><circle cx="18" cy="12" r="1.3"/></svg><span class="tbl">More</span></button>
</div>
<div id="tip"></div>
<div id="taskgrip" class="grip" role="separator" aria-orientation="vertical" aria-label="Resize the task list" title="Drag to resize · double-click to reset" tabindex="0"></div>
<div id="ctxmenu" role="menu" aria-label="Actions"></div>
<div id="toast"></div>
<div id="updbar" role="status"><button class="updgo" type="button" onclick="applyUpdate()">Updated — tap to reload</button><button class="updx" type="button" onclick="dismissUpdate()" aria-label="Dismiss" title="Not now: reload later">×</button></div>
<div id="fxlayer" aria-hidden="true"></div>
<div id="ptr" aria-hidden="true"><i></i></div>
<div id="moresheet" role="dialog" aria-label="More" onclick="if(event.target.id==='moresheet')closeMoreSheet()">
  <div class="box">
    <button class="mrow" id="mr-trader" onclick="moreGo('trader')"><svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 19h16"/><path d="M5 15l4-4 3 3 7-7"/></svg><span>Trader</span><span class="mnote">read-only status</span></button>
    <button class="mrow" id="mr-playground" onclick="moreGo('playground')"><svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M9 3h6M10 3v6l-5 9a2 2 0 0 0 2 3h10a2 2 0 0 0 2-3l-5-9V3"/></svg><span>Playground</span><span class="mnote">mocks agents shared</span></button>
    <button class="mrow" id="mr-spend" onclick="moreGo('spend')"><svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="8"/><path d="M14.5 9.5c-.5-1-1.4-1.5-2.5-1.5-1.4 0-2.5.8-2.5 2s1 1.6 2.5 2 2.5.8 2.5 2-1.1 2-2.5 2c-1.1 0-2-.5-2.5-1.5M12 6.5v11"/></svg><span>Spend</span><span class="mnote">per project per week</span></button>
    <button class="mrow" id="mr-learnings" onclick="moreGo('learnings')"><svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M9 18h6M10 21h4"/><path d="M12 3a6 6 0 0 0-3.5 10.9c.6.5 1 1.2 1 2.1h5c0-.9.4-1.6 1-2.1A6 6 0 0 0 12 3z"/></svg><span>Learnings</span><span class="mnote">what threads are told</span></button>
    <button class="mrow" id="mr-settings" onclick="moreGo('settings')"><svg class="ico" viewBox="0 0 24 24" aria-hidden="true"><path d="M4 7h10M18 7h2M4 17h4M12 17h8"/><circle cx="16" cy="7" r="2"/><circle cx="10" cy="17" r="2"/></svg><span>Settings</span><span class="mnote">theme, notifications</span></button>
  </div>
</div>
<div id="attdrawer" aria-hidden="true" onclick="if(event.target.id==='attdrawer')closeDrawer()">
  <div class="box" role="dialog" aria-labelledby="drawertitle">
    <div class="dhead"><h2 id="drawertitle">📎 Attachments</h2>
      <button class="ghost" onclick="closeDrawer()" title="close" aria-label="close">✕</button></div>
    <div id="drawerbody"></div>
  </div>
</div>
<div id="mview" aria-hidden="true" role="dialog" aria-label="media viewer"
     onclick="if(event.target.id==='mview'||event.target.id==='mviewstage')closeViewer()">
  <div class="vbar"><span id="mviewname"></span>
    <button id="mviewshare" class="vbtn" type="button" onclick="shareMedia()" title="share" aria-label="share"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 15V3M7 8l5-5 5 5M5 12v8h14v-8"/></svg><span class="vlabel">Share</span></button>
    <a id="mviewdl" class="vbtn" href="#" download title="download" aria-label="download"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3v12M7 10l5 5 5-5M5 20h14"/></svg><span class="vlabel">Download</span></a>
    <button class="vbtn" type="button" onclick="closeViewer()" title="close (Esc)" aria-label="close"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18"/></svg></button></div>
  <button id="mviewprev" class="vnav vprev" onclick="stepMedia(-1)" aria-label="previous">‹</button>
  <div id="mviewstage"></div>
  <button id="mviewnext" class="vnav vnext" onclick="stepMedia(1)" aria-label="next">›</button>
</div>
<div id="filesheet" role="dialog" aria-modal="true" aria-label="file" aria-hidden="true"
     onclick="if(event.target.id==='filesheet')closeFileSheet()"><div class="fsbox" id="fsbox"></div></div>
<div id="talkview" role="dialog" aria-modal="true" aria-label="Talk" aria-hidden="true">
  <div class="tkbox">
    <div class="tkhead">
      <button onclick="closeTalk()" title="back to the thread" aria-label="close Talk">‹</button>
      <div class="tktitle"><b>Talk</b><span id="tkthread"></span></div>
      <button id="tkdbg" class="tkdbg" onclick="talkDebugToggle()" title="timings, mic level and thresholds"
              aria-label="debug overlay" aria-pressed="false">debug</button>
      <button id="tksetbtn" class="tksetbtn" onclick="talkSettingsToggle()" title="how Talk listens"
              aria-label="Talk settings" aria-expanded="false">⚙</button>
    </div>
    <div id="tkset" class="tkset" hidden>
      <h4>How it listens (kept on this phone)</h4>
      <div class="tkseg" role="radiogroup" aria-label="How it listens">
        <button id="tkmode-voice" role="radio" aria-checked="true" onclick="talkSetMode('voice')">Just talk</button>
        <button id="tkmode-hold" role="radio" aria-checked="false" onclick="talkSetMode('hold')">Hold to talk</button>
      </div>
      <p id="tkmodehint"></p>
      <label id="tkautorow"><span>Mute after each message is sent</span>
        <input type="checkbox" id="tkautomute" onchange="talkSetAutoMute(this.checked)"></label>
    </div>
    <div id="tkdebug" hidden></div>
    <div id="tklog" aria-live="polite" onclick="talkTapScreen(event)"></div>
    <div id="tkstate" class="tkstate"></div>
    <button id="tkstop" class="tkstop" onclick="talkInterrupt()" hidden aria-label="stop the reply">Stop</button>
    <button id="tkorb" class="tkorb" onclick="talkToggle()">Start</button>
    <button id="tkmute" class="tkbig tkmute" onclick="talkMuteToggle()" hidden aria-pressed="false">Mute</button>
    <button id="tkhold" class="tkbig tkhold" hidden aria-pressed="false" aria-label="Hold to talk"
            onpointerdown="talkHoldDown(event)" onpointerup="talkHoldUp(event)" onpointercancel="talkHoldUp(event)" onlostpointercapture="talkHoldUp(event)"
            onkeydown="talkHoldKey(event, true)" onkeyup="talkHoldKey(event, false)" oncontextmenu="return false">Hold to talk</button>
    <label id="tkhaptic" class="tkhaptic" aria-hidden="true"><input type="checkbox" switch tabindex="-1"></label>
    <div id="tktimes" class="tktimes"></div>
    <div class="tknote">Speech is turned to text on the mini. What you say and its full reply land in the thread.</div>
  </div>
</div>
<div id="taskmodal" onclick="if(event.target.id==='taskmodal')toggleTasks()">
  <div class="box">
    <button class="ghost xclose" onclick="toggleTasks()" title="close">✕</button>
    <h2>📋 Tasks
      <span class="seg"><button id="tabneed" class="on" onclick="setTaskView('attention')">Needs you</button><button id="taball" onclick="setTaskView('all')">All</button></span>
      <input type="hidden" id="tproj" value=""></h2>
    <div id="tprojchips" role="toolbar" aria-label="filter by project"></div>
    <div id="unmerged"></div>
    <div id="holding"></div>
    <div id="tlist"></div>
    <div class="tfoot">
      <div id="spend" class="hint"></div>
      <div id="nightly"></div>
      <div class="lform" id="taskadd">
        <button class="ghost" onclick="newProjectForm()">+ New project</button>
        <span class="hint u-m0">New tasks are filed from a project's board — 🗂 Projects.</span>
      </div>
      <div id="unregistered" class="hint"></div>
    </div>
  </div>
</div>
<div id="boardmodal" onclick="if(event.target.id==='boardmodal')toggleBoard()">
  <div class="box">
    <button class="ghost xclose" onclick="toggleBoard()" title="close">✕</button>
    <h2>🗂 Projects
      <span class="seg"><button id="bvover" class="on" onclick="setBoardProject(null)">Overview</button><button id="bvall" onclick="setBoardProject('')">All work</button><button id="bvunfiled" onclick="setBoardProject(UNFILED)">Unfiled</button></span></h2>
    <div class="hint">One card per project: what is open, running, landed and unmerged,
      whether it can take unsupervised work, what it spent this week and what is ready
      to release. Open one for its page, and its board from there. Every button here is the task panel's own
      action; "Needs you" stays in 📋 Tasks.</div>
    <div class="bfilters">
      <select id="bproj" onchange="setBoardProject(this.value === '*' ? null : this.value)" title="project"></select>
      <select id="brole" onchange="renderBoard()" title="role"><option value="">any role</option></select>
      <select id="bstate" onchange="renderBoard()" title="state"><option value="">any state</option></select>
      <input id="bq" placeholder="search title or goal…" autocomplete="off" oninput="boardSearch()">
      <label class="bturns" title="every message a thread takes is recorded as a task; off, they are left to their threads (one waiting on you is shown either way)"><input type="checkbox" id="bturns" onchange="setShowTurns(this.checked)"> Show conversation turns</label>
    </div>
    <div id="bover"></div>
    <div id="bboard"></div>
  </div>
</div>
<div id="bdetail"></div>
<div id="fmodal" onclick="if(event.target.id==='fmodal')closeModal()"><div class="fbox" id="fbox"></div></div>
<div id="playmodal" onclick="if(event.target.id==='playmodal')togglePlay()">
  <div class="box">
    <button class="ghost xclose" onclick="togglePlay()" title="close">✕</button>
    <h2>🧪 Playground <span class="asof" id="plcount"></span></h2>
    <div class="pl-bar"><select id="plproj" onchange="setPlayProject(this.value)" aria-label="project"><option value="*">All projects</option></select><span class="hint">Mocks and 3D models agents shared with <code>silkworm mock publish</code> / <code>silkworm model publish</code>. Each runs sandboxed: it cannot reach the dashboard, its cookies or the network.</span></div>
    <div id="pllist"><div class="hint">Reading the mocks…</div></div>
  </div>
</div>
<div id="mockview" role="dialog" aria-label="mock" aria-hidden="true">
  <div class="mv-bar">
    <button class="ghost xclose" onclick="closeMock()" title="close (Esc)">✕</button>
    <div class="mv-title" id="mvtitle"></div>
    <div class="seg" id="mvwidth" role="tablist" aria-label="width"><button id="mvw-phone" role="tab" onclick="setMockWidth('phone')">📱 375</button><button id="mvw-desktop" role="tab" onclick="setMockWidth('desktop')">🖥 1280</button></div>
    <select id="mvver" onchange="setMockVersion(this.value)" aria-label="version"></select>
    <button class="ghost" id="mvcbtn" onclick="toggleMockComments()" title="comment">💬<span class="lbl"> Comment</span><span id="mvccount"></span></button>
    <span class="mv-studio" id="mvstudio"></span>
    <span class="mv-from" id="mvfrom"></span>
  </div>
  <div class="mv-body">
    <div class="mv-stage" id="mvstage"></div>
    <aside class="mv-side" id="mvside">
      <h3>Comments</h3>
      <div id="mvnotes"></div>
      <textarea id="mvtext" placeholder="Your note — it goes to the thread that made this"></textarea>
      <button class="act" id="mvsend" onclick="sendMockComment()">Send to thread</button>
      <div class="hint" id="mvstatus" role="status"></div>
    </aside>
  </div>
</div>
<div id="tradermodal" onclick="if(event.target.id==='tradermodal')toggleTrader()">
  <div class="box">
    <button class="ghost xclose" onclick="toggleTrader()" title="close">✕</button>
    <h2>📈 Trader <span class="ro">read-only</span> <span class="asof" id="trasof"></span></h2>
    <div class="tr-tabs" role="tablist"><button id="trtab-summary" class="tr-tab on" role="tab" onclick="trTab('summary')">Summary</button><button id="trtab-sleeves" class="tr-tab" role="tab" onclick="trTab('sleeves')">Sleeves</button><button id="trtab-activity" class="tr-tab" role="tab" onclick="trTab('activity')">Activity</button><button id="trtab-plumbing" class="tr-tab" role="tab" onclick="trTab('plumbing')">Plumbing</button><button id="trtab-shadow" class="tr-tab" role="tab" onclick="trTab('shadow')">Shadow</button><button id="trtab-research" class="tr-tab" role="tab" onclick="trTab('research')">Research</button><button id="trtab-companies" class="tr-tab" role="tab" onclick="trTab('companies')">Companies</button><button id="trtab-settings" class="tr-tab" role="tab" onclick="trTab('settings')">Settings</button></div>
    <div id="trbody"><div class="hint">Reading trader's status…</div><div class="skels" aria-hidden="true"><div class="skel tr-skel-banner"></div><div class="skel-grid"><div class="skel"></div><div class="skel"></div><div class="skel"></div></div></div></div>
    <div id="trtip" class="tr-tip" role="tooltip"></div>
  </div>
</div>
<div id="learnmodal" onclick="if(event.target.id==='learnmodal')toggleLearn()">
  <div class="box">
    <button class="ghost xclose" onclick="toggleLearn()" title="close">✕</button>
    <h2>🧠 Learnings
      <button class="ghost btn-sm" onclick="harvestNow(this)">✨ Harvest now</button>
      <button class="ghost btn-sm" onclick="syncLearnings(this)">⇅ Sync</button></h2>
    <div class="hint">Auto-distilled from session activity by the harvester, plus any you add
      here. Toggle one off to stop injecting it without losing the record. Global learnings apply
      to every thread; a scope path limits one to threads working under it.</div>
    <div class="lform">
      <select id="ltype"><option value="do">always</option><option value="avoid">never</option><option value="note">context</option></select>
      <input class="text" id="ltext" placeholder="add one manually…">
      <input class="scope" id="lscope" placeholder="scope path (blank = global)">
      <button class="act" onclick="addLearning()">Add</button>
    </div>
    <div id="llist"></div>
  </div>
</div>
<script>
const esc = s => s.replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const fmtTok = n => n >= 1e6 ? (n/1e6).toFixed(1)+"M" : n >= 1e3 ? (n/1e3).toFixed(1)+"k" : String(n);
let active = null, showTable = false, statsCache = null;

function dur(s) {
  if (s < 60) return s + "s";
  if (s < 3600) return Math.floor(s/60) + "m";
  if (s < 86400) return Math.floor(s/3600) + "h" + (Math.floor(s%3600/60) || "") ;
  return Math.floor(s/86400) + "d" + (Math.floor(s%86400/3600) || "");
}
// How long a stalled turn has been silent -- what makes it stalled. Its age
// says nothing: a turn ten hours in and still writing is fine.
function silence(t) { return t.silent_s ?? t.age_s; }
function age(ts) {
  const d = (Date.now()/1000 - ts) / 86400;
  if (d < 1/24) return Math.max(1, Math.round(d*24*60)) + "m ago";
  if (d < 1) return Math.round(d*24) + "h ago";
  return Math.round(d) + "d ago";
}

// --- polling cheaply ---
// Each read remembers its last answer and the server's ETag for it, and asks
// again with If-None-Match: an unchanged answer is a 304 with no body, and the
// page draws from what it already holds. Through an SSH tunnel that is most of
// what polling cost. `key` names the read when the URL alone does not (POSTs).
const readCache = new Map();
async function readJSON(url, opts, key) {
  key = key || url;
  const prev = readCache.get(key);
  const headers = Object.assign({}, (opts || {}).headers);
  if (prev) headers["If-None-Match"] = prev.etag;
  const r = await fetch(url, Object.assign({}, opts || {}, {headers, cache: "no-store"}));
  noticeBuild(r.headers && r.headers.get ? r.headers.get("X-Silkworm-Build") : null);
  if (r.status === 304 && prev) return prev.data;
  const data = await r.json();
  const etag = r.headers && r.headers.get ? r.headers.get("ETag") : null;
  if (etag) readCache.set(key, {etag, data, at: Date.now()});
  else readCache.delete(key);
  return data;
}
// Write markup only when it differs from what this element was last given, so
// a poll that changed nothing leaves hover, focus, scroll, open <details> and
// selection exactly where they were. True when it wrote.
function setHTML(el, html) {
  if (el._html === html) return false;
  el.innerHTML = html;
  el._html = html;
  return true;
}
// A tab nobody is looking at polls nothing; coming back catches up at once.
function visible() { return !document.hidden; }

// --- motion and feel ---
// Everything that moves moves by transform and opacity, 120-240ms, and not at
// all under reduced motion or while a deep link lands (instantly()). A panel
// that closes is gone at once -- every check of whether it is open answers
// straight away -- and a copy of it, holding no ids and taking no taps,
// leaves the way it came.
const EASE_STD = "cubic-bezier(.2, .7, .2, 1)", EASE_OUT = "cubic-bezier(.16, 1, .3, 1)";
function moving() {
  const b = document.body;
  return !reducedMotion() && !(b && b.classList && b.classList.contains("instant"));
}
function canAnimate(el) { return !!(el && typeof el.animate === "function" && moving()); }
// Nothing waits on a clock that does not run. A view whose animation clock is
// held -- offscreen, throttled -- would leave whatever fades in at opacity 0
// for good; a moment after the animation should have ended, any still
// sitting at its first frame is finished.
function unstick(root, ms) {
  if (!root || typeof root.getAnimations !== "function") return;
  setTimeout(() => {
    try {
      for (const a of root.getAnimations({subtree: true})) {
        const t = a.effect && a.effect.getComputedTiming ? a.effect.getComputedTiming() : null;
        if (t && t.iterations !== Infinity && a.playState === "running" && !a.currentTime) a.finish();
      }
    } catch (e) { /* only an effect */ }
  }, ms || 700);
}
function fxLayer() { return document.getElementById("fxlayer"); }
// A copy of `el` as it is now, closing: `kind` names how it leaves. It keeps
// the ids its styles hang on; appended last, it is never the one
// getElementById finds, and it is gone within half a second.
function ghostOut(el, kind) {
  if (!canAnimate(el) || !el.cloneNode || !document.body) return;
  try {
    const g = el.cloneNode(true);
    g.setAttribute("aria-hidden", "true");
    g.setAttribute("inert", "");
    g.className = (g.className ? g.className + " " : "") + "sheet-ghost" + (kind ? " " + kind : "");
    document.body.appendChild(g);
    const from = el.querySelector(".box, .fbox"), to = g.querySelector(".box, .fbox");
    if (from && to) to.scrollTop = from.scrollTop;
    if (kind === "ghost-detail") g.scrollTop = el.scrollTop;
    const done = () => { if (g.parentNode) g.parentNode.removeChild(g); };
    g.addEventListener("animationend", e => { if (e.target === g || e.target === to) setTimeout(done, 20); });
    setTimeout(done, 450);
  } catch (e) { /* only an effect */ }
}
// Opens or closes a panel shown by its inline display (`how`: "flex"/"block").
function showSheet(el, open, how, kind) {
  if (!el) return;
  if (open) { el.style.display = how || "flex"; unstick(el); return; }
  if (el.style.display && el.style.display !== "none") ghostOut(el, kind);
  el.style.display = "none";
}
// Where each keyed child of `root` is drawn now: key -> {r: rect, el}.
function keyedRects(root, sel, attr) {
  const m = new Map();
  if (!root || !root.querySelectorAll) return m;
  root.querySelectorAll(sel).forEach(el => {
    if (el.classList && el.classList.contains("swiping")) return;    // it is leaving on its own
    const k = el.getAttribute(attr), r = el.getBoundingClientRect && el.getBoundingClientRect();
    if (k && r && r.width && r.height) m.set(k, {r, el});
  });
  return m;
}
// After a redraw: a child that moved glides from where it was, one that is
// new rises in, one that went fades from where it was. A redraw that kept
// fewer than half of them is a new list (a filter, another project): it only
// fades in, staggered, as a list does on first load.
function flip(root, sel, attr, before) {
  if (!canAnimate(root) || !root.querySelectorAll) return;
  const seen = new Set(), now = [];
  root.querySelectorAll(sel).forEach(el => {
    const k = el.getAttribute(attr), r = el.getBoundingClientRect();
    if (!r.width || !r.height) return;
    seen.add(k); now.push([k, el, r]);
  });
  const kept = now.filter(([k]) => before.has(k)).length;
  if (!before.size || kept * 2 < before.size) {
    now.slice(0, 14).forEach(([, el], i) => el.animate(
      [{opacity: 0, transform: "translateY(6px)"}, {opacity: 1, transform: "none"}],
      {duration: 180, delay: Math.min(i, 10) * 18, easing: EASE_OUT, fill: "backwards"}));
    return;
  }
  for (const [k, el, r] of now) {
    const was = before.get(k);
    if (!was) { el.animate([{opacity: 0, transform: "scale(.97)"}, {opacity: 1, transform: "none"}],
                           {duration: 200, easing: EASE_OUT}); continue; }
    const dx = was.r.left - r.left, dy = was.r.top - r.top;
    if (Math.abs(dx) >= 1 || Math.abs(dy) >= 1)
      el.animate([{transform: `translate(${dx}px, ${dy}px)`}, {transform: "none"}],
                 {duration: 240, easing: EASE_STD});
  }
  for (const [k, was] of before) if (!seen.has(k)) flyOut(was.el, was.r);
}
// A detached element faded out where it stood (a card that left the list).
function flyOut(el, r) {
  const layer = fxLayer();
  if (!layer || !el || !r || !moving()) return;
  try {
    el.style.left = r.left + "px"; el.style.top = r.top + "px"; el.style.width = r.width + "px";
    el.style.transform = "none";
    layer.appendChild(el);
    const a = el.animate([{opacity: 1, transform: "none"}, {opacity: 0, transform: "scale(.96)"}],
                         {duration: 180, easing: "cubic-bezier(.4, 0, 1, 1)", fill: "forwards"});
    a.onfinish = () => { if (el.parentNode) el.parentNode.removeChild(el); };
    setTimeout(() => { if (el.parentNode) el.parentNode.removeChild(el); }, 400);
  } catch (e) { /* only an effect */ }
}
// setHTML for a keyed list: measured, written, and its changes animated.
// Measured only when the markup differs, so a poll that changed nothing
// costs no layout.
function drawKeyed(el, html, sel, attr) {
  if (!el || el._html === html) return false;
  const before = canAnimate(el) && el._html !== undefined ? keyedRects(el, sel, attr) : null;
  setHTML(el, html);
  if (before) { flip(el, sel, attr, before); unstick(el); }
  return true;
}
// A tab or a view changing what one element shows: the new content fades in.
function swapIn(el) {
  if (!el || !el.classList || !moving()) return;
  el.classList.remove("swap");
  void el.offsetWidth;                  // restart the animation
  el.classList.add("swap");
  unstick(el);
}
// The haptic stand-in: a short pop, and a buzz where a phone allows one.
function feel(el) {
  if (el && el.classList && moving()) { el.classList.remove("popped"); void el.offsetWidth; el.classList.add("popped"); }
  try { if (navigator.vibrate) navigator.vibrate(8); } catch (e) { /* not everywhere */ }
}
// Smooth expand and collapse for every disclosure outside the chat (the
// chat folds its own): what opens fades and settles in; what closes fades
// out first.
function expandWire() {
  if (!document.addEventListener) return;
  document.addEventListener("click", e => {
    const sum = e.target && e.target.closest && e.target.closest("summary");
    const d = sum && sum.parentNode;
    if (!d || d.tagName !== "DETAILS" || sum !== d.querySelector("summary")) return;
    if (d.closest("#tmsgs, #tlive") || !moving()) return;
    const body = [...d.children].filter(c => c !== sum);
    if (!d.open) {
      requestAnimationFrame(() => body.forEach(c => c.animate && c.animate(
        [{opacity: 0, transform: "translateY(-4px)"}, {opacity: 1, transform: "none"}],
        {duration: 200, easing: EASE_OUT})));
      return;
    }
    e.preventDefault();
    if (d._closing) return;
    d._closing = true;
    const anims = body.map(c => c.animate && c.animate(
      [{opacity: 1, transform: "none"}, {opacity: 0, transform: "translateY(-4px)"}],
      {duration: 120, easing: "cubic-bezier(.4, 0, 1, 1)", fill: "forwards"})).filter(Boolean);
    setTimeout(() => { d.open = false; d._closing = false; anims.forEach(a => a.cancel()); }, 120);
  });
}
expandWire();

// --- skeletons ---
// Grey shapes where content is coming, a sheen passing over them: a list,
// a board, the chat and the trader view never sit blank while they load.
function skel(kind, n) {
  const one = {card: `<div class="skel skel-card"></div>`, row: `<div class="skel skel-row"></div>`,
               lines: `<div class="skel skel-line w80"></div><div class="skel skel-line w60"></div><div class="skel skel-line w40"></div>`,
               chat: `<div class="skel skel-bubble me"></div><div class="skel skel-bubble"></div>`,
               grid: `<div class="skel"></div>`}[kind] || "";
  const body = Array.from({length: n || 1}, () => one).join("");
  return `<div class="skels" aria-hidden="true">${kind === "grid" ? `<div class="skel-grid">${body}</div>` : body}</div>`;
}
// An element still empty gets one; whatever is drawn into it replaces it.
function skelIfEmpty(el, kind, n) {
  if (el && !el._html && !el.innerHTML) el.innerHTML = skel(kind, n);
}

// --- theme ---
// Dark (the brand, the default), light, or the system's: ⋯ › Theme. Kept on
// this device; set on <html> before anything is drawn (#themeinit).
const THEMES = ["dark", "light", "auto"], THEME_LABEL = {dark: "Dark", light: "Light", auto: "Auto"};
function theme() {
  const t = document.documentElement && document.documentElement.dataset
    ? document.documentElement.dataset.theme : "dark";
  return THEMES.includes(t) ? t : "dark";
}
// `keep` false: this page view only (a ?theme= link), the device's choice untouched.
function applyTheme(t, keep) {
  if (!THEMES.includes(t)) t = "dark";
  if (document.documentElement && document.documentElement.dataset) document.documentElement.dataset.theme = t;
  if (keep !== false) try { localStorage.setItem("sw-theme", t); } catch (e) { /* private mode */ }
  const lbl = document.getElementById("themelbl");
  if (lbl) lbl.textContent = " " + THEME_LABEL[t];
  const light = t === "light" || (t === "auto" && typeof matchMedia === "function"
                                  && matchMedia("(prefers-color-scheme: light)").matches);
  const meta = document.querySelector && document.querySelector('meta[name="theme-color"]');
  if (meta) meta.setAttribute("content", light ? "#F8F3F7" : "#2C0E2E");
  const bar = document.querySelector && document.querySelector('meta[name="apple-mobile-web-app-status-bar-style"]');
  if (bar) bar.setAttribute("content", light ? "default" : "black-translucent");
  if (typeof postModelTheme === "function") postModelTheme();
  return t;
}
function cycleTheme() {
  const t = applyTheme(THEMES[(THEMES.indexOf(theme()) + 1) % THEMES.length]);
  toast(`Theme: ${THEME_LABEL[t]}${t === "auto" ? " (follows the system)" : ""}`);
}
applyTheme(theme(), false);
// The page's own first frames (the list and a thread sliding in, the panel a
// link opened) are held to the same rule.
unstick(document.body, 1500);

// --- deferred actions, and undo ---
// A swipe on a proposal does not ask "are you sure?": the card goes at once,
// a toast says what happened and offers Undo, and only after that (or when
// the app is put away) is the action sent. Undone, nothing was sent. A
// refusal puts the card back and says why. Until it is sent the card stays
// gone from every redraw (pendingGone), polls included.
// Swipes made while an Undo is still showing join it: one window for all of
// them, restarted by each swipe, and one "Undo N" that brings them all back.
// So no swipe is ever sent while the toast that could undo it is gone --
// another toast over it included: its window waits and the Undo comes back.
const pendingGone = new Map();         // task id -> {action, label, batch, sent}
const UNDO_MS = 5000;
let undoBatch = null;                  // {items, timer}: the swipes the toast's Undo covers
function notGone(t) { return !pendingGone.has(t.id); }
function redrawWork() {
  const panel = document.getElementById("taskmodal");
  if (panel && panel.style.display === "flex") renderTasks();
  if (boardIsOpen()) renderBoard();
  if (inboxData) drawInbox(inboxData);
}
// `extra`: more of the request, as a findings Dismiss's round.
function deferTask(id, action, label, extra) {
  if (pendingGone.has(id)) return;
  if (!undoBatch || undoBatch.items.every(q => q.sent)) undoBatch = {items: []};
  const b = undoBatch, p = {id, action, label, batch: b, extra: extra || null};
  pendingGone.set(id, p);
  b.items.push(p);
  b.label = label;
  b.show = () => showUndo(b);
  showUndo(b);
}
// Still waiting on its Undo: something in it neither sent nor undone.
function undoWaiting(b) { return !!(b && b.items && b.items.some(q => !q.sent && pendingGone.get(q.id) === q)); }
// The batch's Undo toast, with a whole window from now. Also how it comes
// back after another toast covered it (see toast(): its window waits).
function showUndo(b) {
  clearTimeout(b.timer);
  b.timer = setTimeout(() => { for (const q of b.items) sendDeferred(q.id); }, UNDO_MS);
  const n = b.items.length;
  toast(n > 1 ? `${b.label} (and ${n - 1} more)` : b.label, UNDO_MS, {batch: b, undoLabel: n > 1 ? `Undo ${n}` : "Undo", undo: () => {
    // Too late once it has gone to the server (the app was put away, or the
    // window ran out): said, never shown as undone.
    const back = b.items.filter(q => !q.sent && pendingGone.get(q.id) === q);
    if (!back.length) {
      setTimeout(() => toast("Already sent — that one can't be undone here", 3500, {bad: true}), 0);
      return;
    }
    clearTimeout(b.timer);
    for (const q of back) pendingGone.delete(q.id);
    if (undoBatch === b) undoBatch = null;
    redrawWork();
  }});
  toast.owner = b;
}
async function sendDeferred(id) {
  const p = pendingGone.get(id);
  if (!p || p.sent) return;
  p.sent = true;
  // its Undo is over once nothing it covers is still waiting
  if (toast.owner === p.batch && p.batch.items.every(q => q.sent)) hideToast(document.getElementById("toast"));
  let r;
  try { r = await taskCall(Object.assign({}, p.extra || {}, {action: p.action, id})); }
  catch (e) { r = {ok: false, error: "could not reach the dashboard"}; }
  pendingGone.delete(id);
  if (!r || !r.ok) toast(`Not ${pastTense(p.action)}: ${
    (r && r.error) || "refused"} — it is back`, 5000, {bad: true});
  redrawWork();
  refreshTaskBadge();
  loadInbox();
}
// What a task action did, as a toast says it.
const PAST = {accept: "accepted", dismiss: "dismissed", retry: "retried", approve: "approved",
              cancel: "cancelled", rework: "sent back", land: "landing", drop: "dropped", refile: "refiled",
              resolve: "marked done", close: "closed", dig: "sent to dig deeper", release: "released"};
function pastTense(action) { return PAST[action] || `${action}ed`; }
// Put away (another app, the screen locked) before Undo ran out: send now,
// while the page can still talk.
function sendAllDeferred() { for (const id of [...pendingGone.keys()]) sendDeferred(id); }
if (document.addEventListener)
  document.addEventListener("visibilitychange", () => { if (document.hidden) sendAllDeferred(); });
if (typeof window !== "undefined" && window.addEventListener)
  window.addEventListener("pagehide", sendAllDeferred);

// --- swipe ---
// Touch only (a mouse has the buttons): right accepts, left dismisses, past
// a third of the card's width; less springs back. A swipe is a swipe and
// never also the tap that opens the card.
let swipe = null, swallowClick = 0;
function swipeEnd(e, cancelled) {
  const s = swipe;
  swipe = null;
  if (!s || !s.on) return;
  const el = s.el, w = el.offsetWidth || 300;
  swallowClick = Date.now();
  setTimeout(() => { swallowClick = 0; }, 0);   // that click comes in this same turn, or never
  el.classList.remove("armed");
  const go = !cancelled && Math.abs(s.dx) > Math.max(72, w * 0.33);
  if (!go) {
    const back = canAnimate(el) ? el.animate([{transform: `translateX(${s.dx}px)`}, {transform: "none"}],
                                         {duration: 200, easing: EASE_OUT}) : null;
    el.style.transform = "";
    const clear = () => el.classList.remove("swiping", "to-accept", "to-dismiss");
    if (back) back.onfinish = clear; else clear();
    return;
  }
  const action = s.dx > 0 ? "accept" : "dismiss";
  const id = el.dataset.id || el.dataset.task;
  const title = (el.querySelector(".tt") || {}).textContent || id;
  feel(el);
  const out = canAnimate(el) ? el.animate([{transform: `translateX(${s.dx}px)`, opacity: 1},
                                        {transform: `translateX(${s.dx > 0 ? 110 : -110}%)`, opacity: 0}],
                                       {duration: 180, easing: "cubic-bezier(.4, 0, 1, 1)", fill: "forwards"}) : null;
  const gone = () => {
    // Out of the page first, so the redraw has nothing to fade a second time;
    // the rows below then close the gap by gliding up (a flip of the redraw).
    el.remove();
    deferTask(id, action, `${action === "accept" ? "Accepted" : "Dismissed"}: ${title.trim().slice(0, 60)}`);
    redrawWork();
  };
  if (out) out.onfinish = gone; else gone();
}
function swipeWire() {
  if (!document.addEventListener) return;
  document.addEventListener("pointerdown", e => {
    if (e.pointerType === "mouse" || swipe) return;
    const el = e.target && e.target.closest && e.target.closest("[data-swipe]");
    if (!el || e.target.closest("button, a, summary, input, select, textarea, label")) return;
    swipe = {el, id: e.pointerId, x0: e.clientX, y0: e.clientY, dx: 0, on: false};
  }, {passive: true});
  document.addEventListener("pointermove", e => {
    const s = swipe;
    if (!s || e.pointerId !== s.id) return;
    const dx = e.clientX - s.x0, dy = e.clientY - s.y0;
    if (!s.on) {
      if (Math.abs(dy) > 12 && Math.abs(dy) > Math.abs(dx)) { swipe = null; return; }   // a scroll
      if (Math.abs(dx) < 12 || Math.abs(dx) < Math.abs(dy) * 1.4) return;
      s.on = true;
      s.el.classList.add("swiping");
      try { s.el.setPointerCapture(e.pointerId); } catch (err) { /* fine */ }
    }
    s.dx = dx;
    const w = s.el.offsetWidth || 300;
    s.el.style.transform = `translateX(${dx}px)`;
    s.el.classList.toggle("to-accept", dx > 0);
    s.el.classList.toggle("to-dismiss", dx < 0);
    const armed = Math.abs(dx) > Math.max(72, w * 0.33);
    if (armed !== s.el.classList.contains("armed")) { s.el.classList.toggle("armed", armed); if (armed) feel(); }
  }, {passive: true});
  document.addEventListener("pointerup", e => { if (swipe && e.pointerId === swipe.id) swipeEnd(e, false); });
  document.addEventListener("pointercancel", e => { if (swipe && e.pointerId === swipe.id) swipeEnd(e, true); });
  document.addEventListener("click", e => {
    if (swallowClick && Date.now() - swallowClick < 400) { e.stopPropagation(); e.preventDefault(); swallowClick = 0; }
  }, true);
}
swipeWire();

// --- pull to refresh ---
// On a phone, a list pulled down past its top fetches again: a ring follows
// the finger, turns once it would refresh, and spins while it does.
function pullWire(sel, refresh) {
  if (!document.addEventListener) return;
  let s = null;
  const ring = () => document.getElementById("ptr");
  // `shown` is how far the pull has come (0-1): it alone decides how much
  // of the ring shows; where the list sits on the screen does not.
  const place = (r, y, settle, shown) => {
    r.classList.toggle("settle", !!settle);
    r.style.transform = `translateY(${y}px) rotate(${y * 4}deg)`;
    r.style.opacity = String(Math.min(1, Math.max(0, shown)));
  };
  // Back to its resting place (the stylesheet's: above the screen, unseen).
  const rest = r => {
    place(r, -48, true, 0);
    setTimeout(() => { if (!s) { r.style.transform = ""; r.style.opacity = ""; r.classList.remove("settle"); } }, 300);
  };
  document.addEventListener("touchstart", e => {
    const el = e.target && e.target.closest && e.target.closest(sel);
    if (!el || !phone() || el.scrollTop > 0 || e.touches.length !== 1) return;
    // A scroller inside it (a long goal) scrolled down is that scroller's
    // drag, not a pull.
    for (let a = e.target; a && a !== el; a = a.parentNode) if (a.scrollTop > 0) return;
    s = {el, y0: e.touches[0].clientY, dy: 0};
  }, {passive: true});
  document.addEventListener("touchmove", e => {
    if (!s) return;
    s.dy = Math.max(0, e.touches[0].clientY - s.y0);
    if (s.el.scrollTop > 0) { s = null; return; }
    const r = ring(), top = (s.el.getBoundingClientRect ? s.el.getBoundingClientRect().top : 0);
    if (!r) return;
    const y = top - 40 + Math.min(110, s.dy * 0.5);
    place(r, y, false, (s.dy * 0.5 - 8) / 56);
    r.classList.toggle("armed", s.dy * 0.5 > 64);
  }, {passive: true});
  document.addEventListener("touchend", async () => {
    const t = s; s = null;
    if (!t) return;
    const r = ring(), top = (t.el.getBoundingClientRect ? t.el.getBoundingClientRect().top : 0);
    if (!r) return;
    if (t.dy * 0.5 > 64) {
      feel();
      r.classList.add("spinning");
      place(r, top + 14, true, 1);
      try { await refresh(); } catch (e) { /* the next poll tries again */ }
      r.classList.remove("spinning", "armed");
    }
    r.classList.remove("armed");
    rest(r);
  }, {passive: true});
}
pullWire("#list", () => Promise.all([loadList(), loadStats()]));
pullWire("#taskmodal .box", () => renderTasks());
pullWire("#boardmodal .box", () => renderBoard());
pullWire("#learnmodal .box", () => renderLearnings());
pullWire("#tradermodal .box", () => traderTab === "research" ? refreshResearch(true) : traderTab === "companies" ? refreshCompanies(true) : refreshTrader());
// The long explanation under a panel's title: two lines until tapped.
for (const id of ["taskmodal", "boardmodal", "learnmodal"]) {
  const h = document.querySelector && document.querySelector(`#${id} .box > .hint`);
  if (h && h.classList) { h.classList.add("clamp"); h.title = "tap for the rest";
                          h.addEventListener("click", () => h.classList.toggle("open")); }
}

// --- minimal markdown -> html (escaped first) ---
function md(src) {
  let s = esc(src);
  const fences = [];
  s = s.replace(/```(\w*)\n?([\s\S]*?)```/g, (_, lang, code) => {
    fences.push(code); return "\x00F" + (fences.length-1) + "\x00";
  });
  s = s.replace(/`([^`\n]+)`/g, "<code>$1</code>");
  s = s.replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>");
  s = s.replace(/\[([^\]]+)\]\((https?:\/\/[^)]+)\)/g, '<a href="$2" target="_blank">$1</a>');
  const lines = s.split("\n"); const out = []; let inList = false;
  for (const line of lines) {
    const h = line.match(/^#{1,6}\s+(.*)/);
    const li = line.match(/^\s*[-*]\s+(.*)/);
    if (li) { if (!inList) { out.push("<ul>"); inList = true; } out.push("<li>"+li[1]+"</li>"); continue; }
    if (inList) { out.push("</ul>"); inList = false; }
    if (h) out.push("<h4>"+h[1]+"</h4>");
    else if (line.trim() === "") out.push("</p><p>");
    else out.push(line + "<br>");
  }
  if (inList) out.push("</ul>");
  let html = "<p>" + out.join("") + "</p>";
  html = html.replace(/\x00F(\d+)\x00/g, (_, i) => "<pre><code>" + fences[+i] + "</code></pre>");
  return html.replace(/<p><\/p>/g, "").replace(/(<br>)+<\/p>/g, "</p>");
}

// What just happened, for a moment. With `opts.undo` it carries an Undo
// button (labelled `opts.undoLabel`, and stays the length of the undo
// window); `opts.bad` marks a
// refusal. It rises in and fades away rather than blinking.
function toast(msg, ms, opts) {
  const t = document.getElementById("toast");
  opts = opts || {};
  // Covering a swipe's Undo (a thread hidden, a refusal, anything): its
  // window waits, and the Undo comes back once this one goes -- so no swipe
  // is sent while the toast that could undo it is out of sight.
  let d = toast.displaced;
  const prev = toast.owner;
  if (prev && prev !== opts.batch && undoWaiting(prev)) { clearTimeout(prev.timer); d = prev; }
  toast.displaced = d && d !== opts.batch && undoWaiting(d) ? d : null;
  toast.owner = null;                  // whoever set the last one: showUndo claims it after
  clearTimeout(toast.timer); clearTimeout(toast.gone);
  if (opts.undo) {
    t.innerHTML = `<span class="tmsg"></span><button class="undo" type="button">Undo</button>`;
    t.querySelector(".tmsg").textContent = msg;
    if (opts.undoLabel) t.querySelector(".undo").textContent = opts.undoLabel;
    t.querySelector(".undo").onclick = () => {
      const u = opts.undo; opts.undo = null;
      if (u) u();
      hideToast(t);
    };
  } else t.textContent = msg;
  t.className = (opts.undo ? "undoable" : "") + (opts.bad ? " bad" : "");
  t.setAttribute && t.setAttribute("role", "status");
  t.style.display = opts.undo ? "flex" : "block";
  if (moving() && t.classList) { void t.offsetWidth; t.classList.add("show"); unstick(t); }
  toast.timer = setTimeout(() => hideToast(t), ms || 2500);
  // Tapped: gone now rather than when its time is up. Not one with an Undo:
  // a stray tap would take the Undo's window away.
  t.onclick = opts.undo ? null : () => hideToast(t);
}
function hideToast(t) {
  clearTimeout(toast.timer);
  const d = toast.displaced;
  toast.displaced = null;
  if (undoWaiting(d)) { d.show(); return; }
  if (!moving() || !t.classList) { t.style.display = "none"; return; }
  t.classList.remove("show"); t.classList.add("leaving");
  toast.gone = setTimeout(() => { t.style.display = "none"; t.classList.remove("leaving"); }, 180);
}

// --- dashboard ---
async function loadStats() {
  statsCache = await readJSON("/api/stats");
  renderDash();
}
function renderDash() {
  const s = statsCache; if (!s) return;
  const tiles = `
    <div class="tiles">
      <div class="tile open" role="link" title="spend per project per week" onclick="openSpend()"><div class="n">$${s.total_cost.toFixed(2)}</div><div class="l" title="what the API would charge at list price; this bot runs on a subscription token">total spend (API list price) →</div></div>
      <div class="tile"><div class="n">${fmtTok(s.days.reduce((a,d)=>a+d.cache_read+d.fresh_in+d.out,0))}</div><div class="l">tokens · 14d</div></div>
      <div class="tile"><div class="n">${s.cache_rate == null ? "—" : s.cache_rate + "%"}</div><div class="l">cache hit rate</div></div>
      <div class="tile"><div class="n">${s.threads}</div><div class="l">threads</div></div>
    </div>`;
  const legend = `
    <div class="legend">
      <span><span class="sw" style="background:var(--c-cache)"></span>cache read</span>
      <span><span class="sw" style="background:var(--c-fresh)"></span>fresh input</span>
      <span><span class="sw" style="background:var(--c-out)"></span>output</span>
      <button onclick="showTable=!showTable;renderDash()">${showTable ? "chart" : "table"}</button>
    </div>`;
  let body;
  if (showTable) {
    body = `<table class="dashtable"><tr><th>date</th><th>cache read</th><th>fresh in</th><th>output</th></tr>` +
      s.days.map(d => `<tr><td>${d.date.slice(5)}</td><td>${fmtTok(d.cache_read)}</td><td>${fmtTok(d.fresh_in)}</td><td>${fmtTok(d.out)}</td></tr>`).join("") + "</table>";
  } else {
    const max = Math.max(1, ...s.days.map(d => d.cache_read + d.fresh_in + d.out));
    body = `<div class="chart">` + s.days.map(d => {
      const segs = [["cache_read","var(--c-cache)"],["fresh_in","var(--c-fresh)"],["out","var(--c-out)"]]
        .map(([k, c]) => `<div class="bar" style="background:${c};height:${100*d[k]/max}%"></div>`).join("");
      return `<div class="col" data-tip="${d.date} — cache ${fmtTok(d.cache_read)} · fresh ${fmtTok(d.fresh_in)} · out ${fmtTok(d.out)}">${segs}</div>`;
    }).join("") + `</div><div class="xlabels">` +
      s.days.map((d, i) => `<span>${i % 2 ? "" : d.date.slice(5)}</span>`).join("") + "</div>";
  }
  const models = s.models.length
    ? `<div class="modelsplit">output by model: ` +
      s.models.map(([m, t]) => `${esc(m)} ${fmtTok(t)}`).join(" · ") + "</div>" : "";
  const html = tiles + legend + body + models;
  // Twice: above the open thread, and at the top of the phone's session list,
  // where it can be reached -- on a phone the thread column is a screen of its
  // own and the panel scrolled away above it (#dashm).
  const wrote = setHTML(document.getElementById("dash"), html);
  // Above the open thread on a laptop: a reader following the end stays there.
  if (wrote && active && pinned) toEnd();
  const sum = document.getElementById("dashsum");
  if (sum) sum.textContent = `📊 $${s.total_cost.toFixed(2)} · ${s.threads} threads · cache ${
    s.cache_rate == null ? "—" : s.cache_rate + "%"}`;
  const phoneDash = document.getElementById("dashphone");
  if (!(phoneDash && setHTML(phoneDash, html)) && !wrote) return;
  document.querySelectorAll(".chart .col").forEach(col => {
    col.onmousemove = e => {
      const tip = document.getElementById("tip");
      tip.textContent = col.dataset.tip; tip.style.display = "block";
      tip.style.left = Math.min(e.clientX + 12, innerWidth - 320) + "px";
      tip.style.top = (e.clientY - 40) + "px";
    };
    col.onmouseleave = () => document.getElementById("tip").style.display = "none";
  });
}

// --- session list ---
// Threads are two quite different things wearing one list: conversations you
// return to, and the one-off threads a task narrates into. Ten of the latter
// buries the former. Only kinds actually present get a button, so this stays a
// way to narrow what is there rather than a menu of empty categories.
let threadKind = "all";

const KIND_LABEL = {thread: "Conversations", task: "Task runs"};

// Hidden threads are kept, just not listed. "I am done looking at this" is a
// different thing from "erase what it cost me", and the record holds the
// title, summary, cost history and file list.
let showHidden = false;

// The operator's home thread (whichever thread last ran !operator, from
// /api/sessions' operator_home): pinned at the top under every filter and
// sort, never put away by tidy, hide or a kind filter. "" -- no pin.
let operatorHome = "";
function isPinned(s) { return !!operatorHome && !!s && s.key === operatorHome; }
// Put away: hidden, and not the pinned thread, which is shown regardless.
// A thread filed under an archived project is put away with the hidden ones:
// off the list and the unread counts, back under "hidden" (load_sessions).
function putAway(s) { return !!(s.hidden || s.shelved) && !isPinned(s); }

// --- unread ---
// A thread's `unread` is how many replies (not yours) arrived after you last
// read it here at its bottom, on any device, or last wrote in it (unread.py,
// on the mini; null when that is not known). "Unread" narrows the list to
// those; "unread first" puts them at the top (remembered on this device).
let unreadOnly = false;
let unreadFirst = (() => {
  try { return localStorage.getItem("sw-unread-first") === "1"; } catch (e) { return false; }
})();
const BASE_TITLE = (typeof document !== "undefined" && document.title) || "Silkworm — Sessions";
// Read here and told to the mini, which has not answered for it yet:
// {key -> {base}}, `base` the count the server gave when it was read. While
// the server still says exactly that, the row shows read; any other answer
// (it caught up, or a new reply came) is the server's again. Kept apart from
// the poll's answer, which the read cache hands back again on every 304.
const readHere = new Map();
function unreadOf(s) {
  if (!s) return 0;
  const o = readHere.get(s.key);
  if (o && o.base === s.unread) return 0;
  if (o) readHere.delete(s.key);
  return s.unread > 0 ? s.unread : 0;
}
// Something over the open thread: a panel, a form, the alerts, the image
// viewer, the attachments drawer. The thread under it is not being read.
function threadCovered() {
  for (const id of ["fmodal", "taskmodal", "boardmodal", "learnmodal", "tradermodal", "playmodal"]) {
    const el = document.getElementById(id);
    if (el && el.style.display === "flex") return true;
  }
  if (mockIsOpen()) return true;
  return moreSheetOpen() || viewerIsOpen() || drawerIsOpen();
}
function setUnreadOnly(on) { unreadOnly = !!on; loadList(); }
function setUnreadFirst(on) {
  unreadFirst = !!on;
  try { localStorage.setItem("sw-unread-first", unreadFirst ? "1" : "0"); } catch (e) { /* this view only */ }
  loadList();
}
// The unread threads first, newest first within each half; the server's
// order (newest first) otherwise.
// The operator's home goes first, whatever the order.
function sortShown(shown) {
  if (unreadFirst)
    shown = shown.map((s, i) => [s, i]).sort((a, b) =>
      (unreadOf(b[0]) > 0) - (unreadOf(a[0]) > 0) || a[1] - b[1]).map(x => x[0]);
  const pin = shown.filter(isPinned);
  return pin.length ? pin.concat(shown.filter(s => !isPinned(s))) : shown;
}
// What needs the owner, shown where the page is not: the home-screen app's
// icon (navigator.setAppBadge, iOS 16.4+ home-screen apps, most desktop
// browsers) and the tab's title. Not a message total: one per conversation
// (kind "thread", one the owner started) with a reply they have not read,
// plus the Needs-you count. Task runs and their reviewers live on Needs you
// when they want something; their chatter is not counted. Hidden threads are
// put away, so they are not counted either. Summing every reply in every
// thread came to 500-odd on 2026-11-28.
let badgeShown = null;
// The Needs-you count: the inbox's own (the tasks' needs-you states plus
// plans, health decisions and stranded branches). The bot sends it as `need`
// with the task counts polled with this list, so it is right while the inbox
// is off screen; the inbox's drawn count wins when it came from the bot more
// recently (it also leaves out what you just dismissed and can still undo).
// The bot's count still has what you dismissed here and can still undo (it
// is not sent until the Undo runs out), and a plan you cleared here (Not now,
// its ×) until the bot answers the clear, so those of the inbox's items are
// taken off it -- as the drawn count leaves them out, or the badge would go
// back and forth with each poll while the inbox is on screen. (Not every plan
// the inbox leaves out: one it no longer offers -- answered, expired,
// replaced -- the bot has stopped counting too.) A bot that sends no `need` (older, or it could not count),
// leaves the task states alone, or the inbox's count when drawn in the last
// two minutes, whichever is larger.
// Plans cleared here (planClear) that the bot counted when cleared: plan id
// -> when the bot's answer came (0 while it has not). Off its count until a
// poll answered after that, which no longer has them.
const planClearing = new Map();
let needInbox = null, needInboxAt = 0, needTasks = 0, needServer = null, needServerAt = 0;
function undoneHere() {
  if (!inboxData || (!pendingGone.size && !planClearing.size)) return 0;
  return inboxItems(inboxData).filter(inboxCounted).filter(it => {
    const q = pendingGone.get(it.id);
    if (q && !q.sent) return true;
    const at = it.kind === "plan" ? planClearing.get(it.id) : undefined;
    return at !== undefined && (at === 0 || needServerAt < at);
  }).length;
}
function needsYouCount() {
  const inboxFresh = needInbox !== null && Date.now() - needInboxAt < 120000;
  if (needServer !== null)
    return inboxFresh && needInboxAt >= needServerAt ? needInbox : Math.max(0, needServer - undoneHere());
  return Math.max(inboxFresh ? needInbox : 0, needTasks);
}
// The one rule for what counts as unread: a conversation (not a task run, not
// put away) with replies not yet read. (A task run still shows its dot, and
// "unread first" still lifts it: those describe the row, not the count.) The app badge, the title, the list's
// Unread filter and its count, the sidebar's Threads count and Mark all read
// all go by it, so no two of them disagree.
function unreadConversation(s) {
  return !putAway(s) && (s.kind || "thread") === "thread" && unreadOf(s) > 0;
}
function unreadConversations(sessions) {
  return (sessions || []).filter(unreadConversation).length;
}
function showUnreadTotal(sessions) {
  drawTabCount();
  const n = unreadConversations(sessions) + needsYouCount();
  const title = (n ? `(${n}) ` : "") + BASE_TITLE;
  if (document.title !== title) document.title = title;
  settleNotifications();
  if (n === badgeShown) return n;
  badgeShown = n;
  const nav = typeof navigator !== "undefined" ? navigator : null;
  try {
    if (n && nav && nav.setAppBadge) Promise.resolve(nav.setAppBadge(n)).catch(() => {});
    else if (!n && nav && nav.clearAppBadge) Promise.resolve(nav.clearAppBadge()).catch(() => {});
    else if (!n && nav && nav.setAppBadge) Promise.resolve(nav.setAppBadge(0)).catch(() => {});
  } catch (e) { /* no badge here: the title still says it */ }
  return n;
}
// The phone's notifications, cleared as what they were about is dealt with,
// so the notification centre never holds what the dashboard has already
// shown: a thread's (tag thread-<key>) once it is read here or anywhere
// (seen.json); a task's (task-<id>) once it is off Needs you; everything
// else -- a landing refused, a deploy, the digest, a health failure (on Needs
// you, with its own Later), the quiet-hours summary -- once this page has
// been on screen, where all of it is. Run on each poll while the page shows.
// Only as of what was read after the notification came (its timestamp): a
// list or inbox read before it cannot say it was dealt with. The rest wait
// for the page to have the owner's focus, not just to be on screen.
function notificationSettled(tag, at) {
  tag = String(tag || "");
  at = Number(at) || Date.now();
  if (tag.startsWith("thread-")) {
    if (!lastSessions || listAt < at) return false;
    const s = lastSessions.find(x => x.key === tag.slice(7));
    return !!s && !(unreadOf(s) > 0);
  }
  if (tag.startsWith("task-")) {
    if (!inboxData || needInboxAt < at) return false;
    const id = tag.slice(5);
    return !inboxItems(inboxData).some(it => it.id === id && notGone(it));
  }
  return typeof document.hasFocus !== "function" || document.hasFocus();
}
let settlingNotes = false;
async function settleNotifications() {
  if (settlingNotes || !visible()) return 0;
  const nav = typeof navigator !== "undefined" ? navigator : null;
  if (!nav || !nav.serviceWorker || !nav.serviceWorker.getRegistration) return 0;
  settlingNotes = true;
  let closed = 0;
  try {
    const reg = await nav.serviceWorker.getRegistration();
    if (!reg || !reg.getNotifications) return 0;
    for (const n of await reg.getNotifications())
      if (notificationSettled(n.tag, n.timestamp)) { n.close(); closed++; }
  } catch (e) { /* none to close here */ }
  finally { settlingNotes = false; }
  return closed;
}
// Read: the open thread, shown at its bottom, on a page someone is looking
// at. Says so to the mini with the newest message drawn (by the transcript's
// own clock, so a reply landing after the draw stays unread), once per new
// message, and clears the row here at once.
const seenPosted = new Map();
function markSeen() {
  if (!active || tview.key !== active.key || tview.error || !visible() || !pinned || threadCovered()) return;
  const msgs = tview.msgs || [];
  let ts = "";
  for (let i = msgs.length - 1; i >= 0 && !ts; i--) ts = msgs[i].ts || "";
  if (!ts) return;
  const key = active.key, at = Date.parse(ts);
  if (!(at > (seenPosted.get(key) || 0))) return;
  seenPosted.set(key, at);
  const s = lastSessions.find(x => x.key === key);
  const redraw = () => {
    renderKindFilter(lastSessions);
    renderList(lastSessions.filter(matchesKind));
    showUnreadTotal(lastSessions);
  };
  if (s && unreadOf(s)) { readHere.set(key, {base: s.unread}); redraw(); }
  // Refused or unreachable: the row is the server's again, and the next
  // read asks again.
  const failed = () => {
    seenPosted.delete(key);
    if (readHere.delete(key)) redraw();
  };
  fetch("/api/seen", {method: "POST", headers: {"Content-Type": "application/json"},
                      body: JSON.stringify({key, ts})})
    .then(r => r.json()).then(r => { if (!r || r.ok === false) failed(); })
    .catch(failed);
}

// Every thread read, at once here and told to the mini (seen.json), so the
// other device clears on its next poll. Refused: the counts come back.
let listAt = 0;                  // when loadList last had the server's answer
function markAllRead() {
  const marked = [];
  for (const s of lastSessions || []) if (unreadConversation(s)) { readHere.set(s.key, {base: s.unread}); marked.push(s.key); }
  if (!marked.length) return Promise.resolve();
  const redraw = () => {
    renderKindFilter(lastSessions);
    renderList(lastSessions.filter(matchesKind));
    showUnreadTotal(lastSessions);
  };
  redraw();
  const failed = msg => {
    marked.forEach(k => readHere.delete(k));
    redraw();
    toast(`Not marked read: ${msg || "refused"}`, 5000, {bad: true});
  };
  // As of when the list on screen was counted: a reply since, never shown, stays unread.
  return fetch("/api/seen", {method: "POST", headers: {"Content-Type": "application/json"},
                             body: JSON.stringify({action: "all", keys: marked, ts: listAt / 1000})})
    .then(r => r.json().catch(() => ({ok: false, error: `refused (${r.status})`})))
    .then(r => { if (!r || r.ok === false) failed(r && r.error); else loadList(); })
    .catch(() => failed("could not reach the dashboard"));
}

function matchesKind(s) {
  if (isPinned(s)) return true;
  if (!showHidden && (s.hidden || s.shelved)) return false;
  // Unread narrows to conversations with unread replies (hidden ones too, when
  // shown); it has no say over Task runs, where its buttons are not offered.
  if (unreadOnly && threadKind !== "task" && !((s.kind || "thread") === "thread" && unreadOf(s) > 0)
      && !(active && active.key === s.key)) return false;
  return threadKind === "all" || (s.kind || "thread") === threadKind;
}

async function hideThread(key, hidden, ev) {
  if (ev) ev.stopPropagation();          // the card itself opens the thread
  // At once, then told to the server: the card goes (or comes back) now, and
  // a refusal or a failure draws the list as the server has it again.
  const s = lastSessions.find(x => x.key === key);
  const was = s ? s.hidden : undefined;
  if (s) { s.hidden = hidden; renderKindFilter(lastSessions); renderList(lastSessions.filter(matchesKind)); }
  let ok = false;
  try {
    const r = await fetch("/api/hide", {method: "POST", headers: {"Content-Type": "application/json"},
                                        body: JSON.stringify({action: hidden ? "hide" : "unhide", key})});
    ok = !r.json || (await r.json()).ok !== false;
  } catch (e) { ok = false; }
  if (!ok && s) s.hidden = was;
  loadList();
  // Hiding is undone by showing it again: no question first, an Undo after.
  if (!ok) toast(`Could not ${hidden ? "hide" : "show"} that thread — nothing changed`, 4000, {bad: true});
  else if (hidden) toast(`Hidden: ${(s && s.title) || "thread"}`, 5000, {undo: () => hideThread(key, false)});
}

function toggleHidden() { showHidden = !showHidden; loadList(); }

async function hideOldTaskRuns() {
  // Task runs are one-offs and are what actually piles up; a quiet
  // conversation may still be one you come back to, so it is left alone.
  const r = await (await fetch("/api/hide", {
    method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({action: "bulk", days: 14, kinds: ["task"]})})).json();
  if (r.ok) loadList();
}

function setKind(k) {
  threadKind = k;
  kindChosen = true;
  loadList();
}
// The list opens on Conversations, on a phone and a laptop alike: those are
// the threads their owner writes in. Task runs outnumber them fifteen to one
// (407 to 27 in sessions.json on 2026-10-15; 695 to 41 on 2026-11-29) and
// are reached from 📋 Tasks, or More › Task runs, when one needs them. A
// choice made by hand sticks.
let kindChosen = false;
function defaultKind(sessions) {
  if (kindChosen) return;
  threadKind = sessions.some(s => !s.hidden && (s.kind || "thread") === "thread") ? "thread" : "all";
}

let kmoreOpen = false;            // the list's More menu, open across redraws
document.addEventListener("click", e => {
  if (!kmoreOpen || (e.target && e.target.closest && e.target.closest("#kindfilter .kmore"))) return;
  kmoreOpen = false;
  const d = document.querySelector("#kindfilter details.kmore");
  if (d) d.open = false;
});
function renderKindFilter(sessions) {
  const bar = document.getElementById("kindfilter");
  const counts = {};
  for (const s of sessions) {
    const k = s.kind || "thread";
    counts[k] = (counts[k] || 0) + 1;
  }
  const kinds = Object.keys(counts).sort();
  const btn = (k, label, n) =>
    `<button class="${threadKind === k ? "on" : ""}" onclick="setKind('${k}')">` +
    `${label} <b>${n}</b></button>`;
  // One line: Conversations and Unread, and the kind on show when it is
  // another; everything else -- All, Task runs, unread first, Mark all read,
  // hidden, tidy -- under More. One kind is not a choice, but the hidden
  // controls still belong here.
  const many = kinds.length >= 2;
  // The kind on show leads (Conversations unless another was picked), so
  // the line is never more than three chips -- a phone's width.
  const front = !many ? [] : [threadKind].filter(k => k === "all" || counts[k]);
  const kindBtn = k => k === "all" ? btn("all", "All", sessions.length) : btn(k, KIND_LABEL[k] || k, counts[k]);
  const lead = front.map(kindBtn).join("");
  const rest = !many ? [] : ["all"].concat(kinds).filter(k => !front.includes(k)).map(kindBtn);
  const nUnread = unreadConversations(sessions);
  // Only while there is something unread (or a toggle is on): with nothing
  // to narrow or reorder, they are noise.
  const unreadOn = threadKind !== "task" && (nUnread || unreadOnly || unreadFirst);
  const unreadBtn = unreadOn
    ? `<button class="${unreadOnly ? "on" : ""}" onclick="setUnreadOnly(${!unreadOnly})"
         title="only conversations with replies you have not read">Unread <b>${nUnread}</b></button>` : "";
  if (unreadOn) {
    rest.push(`<button class="${unreadFirst ? "on" : ""}" onclick="setUnreadFirst(${!unreadFirst})"
         title="threads with unread replies at the top">unread first</button>`);
    if (nUnread) rest.push(`<button onclick="markAllRead()"
         title="every conversation read, on the phone and the laptop alike (task runs are left as they are)">Mark all read</button>`);
  }
  const nHidden = sessions.filter(putAway).length;
  const oldRuns = sessions.filter(
    s => !s.hidden && !isPinned(s) && (s.kind || "thread") === "task"
         && (Date.now() / 1000 - s.updated) > 14 * 86400).length;
  if (nHidden) rest.push(`<button class="${showHidden ? "on" : ""}" onclick="toggleHidden()"
                  title="hidden threads, and threads of archived projects: kept, not deleted"
                >hidden <b>${nHidden}</b></button>`);
  if (oldRuns) rest.push(`<button onclick="hideOldTaskRuns()"
                  title="hide task runs untouched for 14 days"
                >tidy <b>${oldRuns}</b></button>`);
  // Open stays open across a poll's redraw (kmoreOpen, kept by its toggle);
  // any choice on the line or in it closes it first -- before its action
  // redraws the line -- and so does a tap anywhere else.
  const closing = b => b.replace(/onclick="/g, 'onclick="kmoreOpen=false;');
  const on = rest.some(b => /class="on"/.test(b));
  const more = rest.length
    ? `<details class="kmore"${kmoreOpen ? " open" : ""} ontoggle="kmoreOpen=this.open"><summary class="${on ? "on" : ""}"
         title="the other filters, and tidying">More ▾</summary><div class="kmenu">${rest.map(closing).join("")}</div></details>`
    : (kmoreOpen = false, "");
  setHTML(bar, closing(lead + unreadBtn) + more);
}

// The time a running turn has been going, and has been silent, are the things
// in this answer that move every second, so the server leaves them out of the
// ETag; the page adds the time since the answer it is drawing from arrived. A
// write ends the silence, but only a stalled turn's is shown, and a write
// un-stalls it -- which changes the ETag, so the page is not counting on.
function freshAges(data) {
  const c = readCache.get("/api/sessions");
  const gone = c ? (Date.now() - c.at) / 1000 : 0;
  for (const s of data.sessions || []) if (s.turn) {
    if (s.turn.age0 === undefined) s.turn.age0 = s.turn.age_s;
    s.turn.age_s = Math.round(s.turn.age0 + gone);
    if (s.turn.silent_s != null) {
      if (s.turn.silent0 === undefined) s.turn.silent0 = s.turn.silent_s;
      s.turn.silent_s = Math.round(s.turn.silent0 + gone);
    }
  }
}
async function loadList() {
  const data = await readJSON("/api/sessions");
  listAt = Date.now();
  freshAges(data);
  document.getElementById("botdot").className = data.bot_online ? "on" : "";
  document.getElementById("botdot").title = data.bot_online ? "bot online" : "bot offline";
  renderAlerts(data.sessions, data.slack, data.revision, data.dismissed, data.limit);
  refreshTaskBadge();
  lastSessions = data.sessions;
  operatorHome = data.operator_home || "";
  defaultKind(data.sessions);
  renderKindFilter(data.sessions);
  renderList(data.sessions.filter(matchesKind));
  showUnreadTotal(data.sessions);
  if (active) {
    const cur = data.sessions.find(x => x.key === active.key);
    if (cur) active = cur;
    drawChatHead();
  }
  drawQuick();                   // the operator's home may have moved
}
// When, as a list says it: "now", 12m, 3h, 2d, then the date.
function shortAge(ts) {
  if (!(ts > 0)) return "";
  const s = Date.now() / 1000 - ts;
  if (s < 60) return "now";
  if (s < 3600) return Math.round(s / 60) + "m";
  if (s < 86400) return Math.round(s / 3600) + "h";
  if (s < 7 * 86400) return Math.round(s / 86400) + "d";
  return new Date(ts * 1000).toLocaleDateString(undefined, {month: "short", day: "numeric"});
}
// The row's second line: the newest reply's first line, stored when its turn
// ended (store.reply_line, sent as last_reply) -- never read from a
// transcript here. A thread with no turn ended since that was kept falls
// back to its summary, and one with neither says so.
function rowPreview(s) {
  if (s.last_reply) return `<span class="pv">${esc(s.last_reply)}</span>`;
  if (s.summary) return `<span class="pv">${esc(s.summary)}</span>`;
  return `<span class="pv none">no reply yet</span>`;
}
// One line per thread: the unread dot, its title and when; the last reply;
// then what it is doing -- pinned, running (or stalled), a check-in waiting,
// checked out -- its project, how many unread, and its ×.
function cardHtml(s) {
  const t = s.turn;
  const n = unreadOf(s);
  const marks = [];
  // Pinned: the operator's thread, which no hide puts away -- so no ×.
  if (isPinned(s)) marks.push(`<span class="pin" title="the operator's home thread, pinned to the top"
      aria-label="pinned: operator">📌 pinned</span>`);
  if (t && t.stalled) marks.push(`<span class="stall" title="${t.child_alive
      ? "silent far past the idle limit" : "no claude process — it cannot finish"}"
    >stalled · silent ${dur(silence(t))}</span>`);
  else if (t) marks.push(`<span class="run">● running ${dur(t.age_s)}</span>`);
  else if (s.running) marks.push(`<span class="run">● running</span>`);
  if (s.check_in) {
    const at = new Date(s.check_in * 1000), today = new Date().toDateString() === at.toDateString();
    marks.push(`<span class="wake" title="a scheduled check-in is waiting on this thread: ${esc(at.toLocaleString())}"
      >⏱ check-in ${esc((today ? "" : at.toLocaleDateString([], {weekday: "short"}) + " ")
                        + at.toLocaleTimeString([], {hour: "numeric", minute: "2-digit"}))}</span>`);
  }
  if (s.checked_out) marks.push(`<span class="term">${s.terminal_live ? "in terminal" : "checked out"}</span>`);
  if (s.project) marks.push(projLink(s.project, s.project, "cproj"));
  if (s.kind === "task") marks.push(`<span class="kind">task run</span>`);
  if (n) marks.push(`<span class="new" title="${n} unread repl${n === 1 ? "y" : "ies"}">${n} new</span>`);
  if (s.cost_flag) marks.push(`<span class="cost" title="last turn $${s.cost_flag.last} vs median $${
      s.cost_flag.median}">${s.cost_flag.ratio}× cost</span>`);
  // The × sits at the end of the preview's line, under the time; the third
  // line is there only when it has something to say.
  const hide = isPinned(s) ? "<span></span>" : `<button class="hidebtn" title="${s.hidden ? "show again" : "hide"}"
      aria-label="${s.hidden ? "show again" : "hide"}"
      onclick="hideThread('${s.key}', ${s.hidden ? "false" : "true"}, event)">${s.hidden ? "↺" : "×"}</button>`;
  return `<span class="u"${n ? ` aria-label="${n} unread"` : ""}></span>` +
    (s.title ? `<span class="ti">${esc(s.title)}</span>` : `<span class="ti untitled">untitled</span>`) +
    `<span class="tm" title="${esc(new Date((s.updated || 0) * 1000).toLocaleString())}">${shortAge(s.updated)}</span>` +
    rowPreview(s) + hide + (marks.length ? `<span class="mt">${marks.join("")}</span>` : "");
}
// One element per thread, kept across polls: a card is rewritten only when its
// own markup changed, and the list is reordered only when the order did. The
// whole nav used to be rebuilt every five seconds, dropping hover and focus.
const cardEls = new Map();
function openSession(key) {
  active = lastSessions.find(x => x.key === key) || active;
  loadList(); loadTranscript(true); drawPlan();
}
function renderList(shown) {
  shown = sortShown(shown);
  const nav = document.getElementById("list");
  const sk = document.getElementById("listskel");
  if (sk && sk.parentNode) sk.parentNode.removeChild(sk);
  const first = !cardEls.size, anim = canAnimate(nav);
  const want = new Set(shown.map(s => s.key));
  const leaving = [...cardEls].filter(([k]) => !want.has(k));
  for (const [k, div] of leaving) {
    // A card or two going (hidden, tidied) fades where it stood; a filter
    // emptying the list just goes.
    const r = anim && leaving.length <= 4 && div.getBoundingClientRect ? div.getBoundingClientRect() : null;
    div.remove(); cardEls.delete(k);
    if (r && r.height) flyOut(div, r);
  }
  const born = new Set();
  const divs = shown.map(s => {
    let div = cardEls.get(s.key);
    if (!div) {
      div = document.createElement("div");
      div.onclick = () => openSession(s.key);
      if (div.dataset) div.dataset.key = s.key;
      cardEls.set(s.key, div);
      born.add(div);
    }
    const cls = "card" + (isPinned(s) ? " pinned" : "") + (active && active.key === s.key ? " active" : "") + (unreadOf(s) ? " isunread" : "");
    if (div.className !== cls) div.className = cls;
    setHTML(div, cardHtml(s));
    return div;
  });
  const now = [...(nav.children || [])];
  if (now.length !== divs.length || divs.some((d, i) => now[i] !== d)) {
    // A card that moved up the list (a thread just written in) glides there.
    const was = anim && !first ? new Map(now.filter(d => !born.has(d)).map(d => [d, d.getBoundingClientRect()])) : null;
    for (const d of divs) nav.appendChild(d);
    if (anim) divs.forEach((d, i) => {
      if (born.has(d)) {
        if (first ? i < 14 : born.size <= 4)
          d.animate([{opacity: 0, transform: "translateY(6px)"}, {opacity: 1, transform: "none"}],
                    {duration: 180, delay: first ? i * 18 : 0, easing: EASE_OUT, fill: "backwards"});
        return;
      }
      const a = was && was.get(d);
      if (!a) return;
      const b = d.getBoundingClientRect(), dy = a.top - b.top;
      if (Math.abs(dy) >= 1 && Math.abs(dy) < 2000)
        d.animate([{transform: `translateY(${dy}px)`}, {transform: "none"}], {duration: 240, easing: EASE_STD});
    });
    if (anim) unstick(nav, first ? 1200 : 700);
  }
}

// --- transcript ---
// The open thread is read from where the last read stopped (a byte cursor the
// server hands back), and new messages are appended: the whole transcript used
// to be fetched and redrawn every four seconds, closing every open <details>.
let tview = {key: null, sid: "", cursor: 0, busy: false, live: null};
// What the chat says of a message a running turn took mid-turn (the bot's
// inject_into_turn; load_transcript marks it `midturn`).
const MIDTURN_LABEL = "sent into the running turn";
function messageHtml(m) {
  let inner = "";
  for (const b of m.blocks) {
    if (b.type === "text") inner += `<div class="bubble">${md(b.text)}</div>`;
    else if (b.type === "thinking")
      inner += `<details><summary class="think">thinking</summary><pre>${esc(b.text)}</pre></details>`;
    else if (b.type === "tool")
      inner += `<details><summary>⚙ ${esc(b.name)}</summary><pre>${esc(b.input)}</pre></details>`;
    else if (b.type === "tool_result")
      inner += `<details><summary class="result">↳ result</summary><pre>${esc(b.text)}</pre></details>`;
  }
  const when = m.ts ? new Date(m.ts).toLocaleTimeString() : "";
  const mid = m.midturn ? ` · ${MIDTURN_LABEL}` : "";
  return `<div class="msg ${m.role}"><div class="who">${m.role} · ${when}${mid}</div>${inner}${usageLine(m)}</div>`;
}
function usageLine(m) {
  if (!m.usage) return "";
  const u = m.usage, denom = u.cache_read + u.in + u.cache_create;
  const rate = denom ? Math.round(100 * u.cache_read / denom) : null;
  return `<div class="usage">in ${fmtTok(u.in + u.cache_create)} · cache ${fmtTok(u.cache_read)}` +
    (rate == null ? "" : ` (${rate}%)`) + ` · out ${fmtTok(u.out)}` +
    (m.model ? ` · ${esc(m.model)}` : "") + `</div>`;
}

// --- the chat ---
// The open thread reads as a chat, on a phone and a laptop alike: what the
// owner said and what Claude answered, as bubbles; every tool call of a turn
// (and the thinking between them) folded into ONE quiet line that counts the
// calls by tool -- "Read ×4 · Bash ×3 · Grep ×2" -- with a spinner while the
// turn runs and its total time once done. The line unfolds onto the turn's
// chain of calls, in order: each its tool, what it was about, how it ended
// and how long it took, and each opens again onto its input and output.
// Files sent with a message sit on it as thumbnails or chips; all of a
// thread's files are behind "Attachments (N)" in its header.
//
// chatItems turns messages into
//   {kind: "bubble", id, role, text, raw, ts, usage, model}
//   {kind: "tools", id, steps, calls, counts, tools, names, usage, start, end}
// where a step is {kind: "call", name, arg, input, output, error, done,
// start, end} or {kind: "thinking", text}. A turn starts at a message the
// owner wrote (text, not a tool's result). An id is where the item starts
// ("<message>.<block>"), the message numbered from the transcript's top
// (`base`: the number of the first one held, a long thread being read from
// its newest turns back); messages are only ever appended, and earlier ones
// put before them a whole turn at a time, so an item keeps its id as the
// thread grows either way, and a turn's line keeps its id (and whether it
// is open) as calls stream into it.
const ATTACH_NOTE = /\s*\[The user attached \d+ file\(s\), saved locally:\n[\s\S]*\]\s*$/;
function chatItems(messages, base) {
  base = base || 0;
  const items = [];
  let group = null;
  const byId = new Map();      // tool ids are unique in a thread: a result finds its call
  messages.forEach((m, k) => {
    const i = base + k;
    const blocks = m.blocks || [];
    const at = m.ts ? Date.parse(m.ts) : NaN;
    // What the harness said as the user (load_transcript's harness_event):
    // one quiet line, never the owner's bubble, and no turn of theirs -- the
    // calls that follow it are a line of their own, after it, so the thread
    // still reads in order.
    if (m.event) {
      items.push({kind: "event", id: `${i}.e`, role: "system", ts: m.ts, event: m.event});
      group = null;
      if (!blocks.length) return;
    }
    // The owner speaking starts a new turn, and so a new tools line -- not
    // a message that also carries a result (an interruption's note).
    if (m.role === "user" && blocks.some(b => b.type === "text")
        && !blocks.some(b => b.type === "tool_result")) group = null;
    let bubble = null, said = null;
    blocks.forEach((b, j) => {
      if (b.type === "text") {
        const text = m.role === "user" ? b.text.replace(ATTACH_NOTE, "") : b.text;
        if (!bubble) {
          bubble = said = {kind: "bubble", id: `${i}.${j}`, role: m.role, text, raw: b.text, ts: m.ts,
                           midturn: !!m.midturn};
          items.push(bubble);
        } else { bubble.text += "\n\n" + text; bubble.raw += "\n\n" + b.text; }
        return;
      }
      bubble = null;
      if (b.type === "tool_result") {
        // Its call: by id, else the oldest still waiting (older transcripts).
        const c = (b.for && byId.get(b.for)) || (group && group.calls.find(x => !x.done));
        if (c) {
          Object.assign(c, {done: true, output: b.text || "", error: !!b.error, end: at});
          if (c.group && !(c.group.end >= at)) c.group.end = at;
        }
        return;
      }
      if (!group) {
        group = {kind: "tools", id: `${i}.${j}`, steps: [], calls: [], counts: {}, tools: 0,
                 names: [], usage: [], start: NaN, end: NaN, t0: at};
        items.push(group);
      }
      if (b.type === "thinking") { group.steps.push({kind: "thinking", text: b.text}); return; }
      if (b.type !== "tool") return;
      const c = {kind: "call", name: b.name || "tool", arg: b.arg || "", input: b.input || "",
                 output: "", error: false, done: false, start: at, end: NaN, group};
      group.steps.push(c); group.calls.push(c);
      if (b.id) byId.set(b.id, c);
      group.tools++;
      if (!(c.name in group.counts)) { group.counts[c.name] = 0; group.names.push(c.name); }
      group.counts[c.name]++;
      if (!(group.start <= at)) group.start = at;
    });
    // A message's figures go with its words when it has any, else its turn's line.
    if (m.usage) {
      if (said) { said.usage = m.usage; said.model = m.model; }
      else if (group) group.usage.push({usage: m.usage, model: m.model});
    }
  });
  return items;
}
// A length of time in milliseconds, as short as it can say it.
function fmtMs(ms) {
  if (!(ms >= 0)) return "";
  if (ms < 1000) return ms < 50 ? "<0.1s" : (ms / 1000).toFixed(1) + "s";
  const s = ms / 1000;
  if (s < 10) return s.toFixed(1) + "s";
  if (s < 60) return Math.round(s) + "s";
  const m = Math.floor(s / 60), r = Math.round(s % 60);
  if (m < 60) return m + "m" + (r ? " " + r + "s" : "");
  return Math.floor(m / 60) + "h" + (m % 60 ? " " + (m % 60) + "m" : "");
}
// The line's words: each tool and how many times it ran, most first (ties
// in the order they first ran), then the turn's time once it is over.
function toolsLabel(g, live) {
  if (!g.tools) return "💭 thinking";
  const names = g.names.slice().sort((a, b) => g.counts[b] - g.counts[a]);
  let s = names.map(n => `${n} ×${g.counts[n]}`).join(" · ");
  const took = g.end - g.start;
  if (!live && took > 0) s += " · " + fmtMs(took);
  return s;
}
function toolsLineHtml(g, live, open) {
  return (live ? `<span class="spin" aria-hidden="true"></span>` : `<span class="gear" aria-hidden="true">⚙</span>`) +
    `<span class="ctlabel">${esc(toolsLabel(g, live))}</span>` +
    (live ? `<span class="sr">running</span>` : "") +
    `<span class="caret" aria-hidden="true">›</span>`;
}
// The opened line: the chain of calls, in order. A call still waiting on its
// result spins while the turn runs; one whose turn ended without it says so.
// callOpen: the calls (as "<line id>/<index>") opened onto input and output.
const callOpen = new Set();
function chainHtml(g, live) {
  const rows = g.steps.map((st, i) => {
    const k = `${g.id}/${i}`, open = callOpen.has(k);
    if (st.kind === "thinking")
      return `<li class="step think${open ? " open" : ""}"><button type="button" class="crow" aria-expanded="${open}" data-k="${k}"
        onclick="toggleCall('${g.id}', ${i})"><span class="cname">💭 thinking</span><span class="carg">${
        esc(st.text.split("\n")[0].slice(0, 80))}</span></button>${
        open ? `<div class="cio"><pre>${esc(st.text)}</pre></div>` : ""}</li>`;
    const state = st.done ? (st.error ? "err" : "ok") : live ? "run" : "lost";
    const mark = {ok: "✓", err: "✗", run: `<span class="spin" aria-hidden="true"></span>`, lost: "–"}[state];
    const said = {ok: "done", err: "failed", run: "running", lost: "no result"}[state];
    const took = st.done ? fmtMs(st.end - st.start) : "";
    return `<li class="step call ${state}${open ? " open" : ""}"><button type="button" class="crow" aria-expanded="${open}" data-k="${k}"
      onclick="toggleCall('${g.id}', ${i})"><span class="cname">${esc(st.name)}</span><span class="carg">${
      esc(st.arg)}</span><span class="cstate" title="${said}">${mark}<span class="sr">${said}</span></span><span class="cdur">${
      took}</span></button>${open ? `<div class="cio"><div class="clbl">input</div><pre>${esc(st.input)}</pre>` +
      (st.done ? `<div class="clbl">${st.error ? "error" : "output"}</div><pre>${esc(st.output) || "<i>(empty)</i>"}</pre>` : "") +
      `</div>` : ""}</li>`;
  }).join("");
  const figures = g.usage.map(u => usageLine(u)).join("");
  return `<ol class="chain">${rows}</ol>${figures ? `<div class="cfig">${figures}</div>` : ""}`;
}
function chatTime(ts) {
  if (!ts) return "";
  const d = new Date(ts);
  if (isNaN(d)) return "";
  const t = d.toLocaleTimeString([], {hour: "numeric", minute: "2-digit"});
  return d.toDateString() === new Date().toDateString() ? t
    : d.toLocaleDateString([], {month: "short", day: "numeric"}) + ", " + t;
}
// Motion. Everything that moves is CSS transform and opacity (the one
// exception: a tools line unfolding, a CSS grid-row transition the brief
// asked for, with nothing measured from script). Under
// prefers-reduced-motion the CSS turns it all off, and the script skips the
// entrance class and the frame's wait before unfolding.
function reducedMotion() {
  return typeof matchMedia === "function" && matchMedia("(prefers-reduced-motion: reduce)").matches;
}
function nextFrame(fn) {
  if (reducedMotion() || typeof requestAnimationFrame !== "function") { fn(); return; }
  requestAnimationFrame(() => requestAnimationFrame(fn));
}
const FOLD_MS = 240;           // --t-fold in the CSS
function afterFold(fn) {
  if (reducedMotion()) { fn(); return; }
  setTimeout(fn, FOLD_MS);
}

// --- files on the messages they came with ---
const IMG_EXT = /\.(png|jpe?g|gif|webp|heic)$/i;
function isImage(f) { return f.image !== undefined ? !!f.image : IMG_EXT.test(f.name || ""); }
// A video plays in the page: mp4, mov/m4v, webm (INLINE_VIDEOS on the server).
const VID_EXT = /\.(mp4|m4v|mov|webm)$/i;
function isVideo(f) { return f.video !== undefined ? !!f.video : VID_EXT.test(f.name || ""); }
function fmtSize(n) {
  if (!(n > 0)) return "";
  if (n < 1024) return n + " B";
  if (n < 1048576) return Math.round(n / 1024) + " KB";
  return (n / 1048576).toFixed(n < 10485760 ? 1 : 0) + " MB";
}
function fileIcon(name) {
  const ext = (String(name).match(/\.([a-z0-9]+)$/i) || ["", ""])[1].toLowerCase();
  if (IMG_EXT.test(name)) return "🖼";
  if (["mp4", "mov", "m4v", "webm"].includes(ext)) return "🎞";
  if (["mp3", "m4a", "wav", "aac", "caf"].includes(ext)) return "🎵";
  if (["zip", "gz", "tgz", "tar", "dmg", "ipa"].includes(ext)) return "📦";
  if (["csv", "tsv", "xlsx", "numbers"].includes(ext)) return "📊";
  if (["pdf"].includes(ext)) return "📕";
  if (["scad", "stl"].includes(ext)) return "🧊";
  if (["md", "txt", "log", "json", "py", "js", "swift", "html", "diff", "patch"].includes(ext)) return "📝";
  return "📄";
}
// Which message each of the thread's files came with. One the owner sent is
// on the message whose attachment note names its path (else the one of
// theirs nearest in time); one Claude sent is on Claude's last words before
// it was uploaded (files go up once the turn is over). Within the half hour,
// so a file from a session since reset is not pinned to a stranger: those
// are only in the drawer.
function placeFiles(items, files) {
  const bubbles = items.filter(x => x.kind === "bubble");
  for (const b of bubbles) b.files = [];
  for (const f of files || []) {
    const t = (f.ts || 0) * 1000;
    let home = null;
    if (f.direction === "in") {
      home = bubbles.find(b => b.role === "user" && f.path && (b.raw || "").includes(f.path));
      if (!home) {
        let best = Infinity;
        for (const b of bubbles) {
          const d = Math.abs(Date.parse(b.ts) - t);
          if (b.role === "user" && d < best && d < 600000) { best = d; home = b; }
        }
      }
    } else {
      for (const b of bubbles) {
        const bt = Date.parse(b.ts);
        if (b.role !== "user" && bt <= t + 5000 && t - bt < 1800000) home = b;   // Claude's words
      }
    }
    if (home) home.files.push(f);
  }
}
// The bot's notes in this thread (what it posted outside a turn: a command's
// answer, a digest, a landing, a deploy's report), each placed among the
// messages by its time -- after everything said before it. A note is a
// bubble of its own ("note"), never a turn's, so no file or tools line joins it.
function placeNotes(items, notes) {
  for (const n of notes || []) {
    if (!n || !n.text) continue;
    const t = (n.at || 0) * 1000;
    const it = {kind: "bubble", id: `n.${n.id}`, role: n.by === "you" ? "user" : "note",
                text: n.text, raw: n.text,
                ts: new Date(t).toISOString(), files: []};
    let at = items.length;
    for (let i = 0; i < items.length; i++) {
      const it2 = items[i], t2 = Date.parse(it2.ts || "");
      if (t2 > t) { at = i; break; }
    }
    items.splice(at, 0, it);
  }
}
function fileLink(f, inline) {
  return (inline ? "/thumb" : "/download") + "?path=" + encodeURIComponent(f.path);
}
// The file's kind, as its chip says it: "PDF", "ZIP" -- its extension.
function fileType(name) {
  const m = String(name || "").match(/\.([a-z0-9]{1,6})$/i);
  return m ? m[1].toUpperCase() : "";
}
// A video's length as a player shows it: 0:07, 1:23, 1:02:03.
function fmtDur(s) {
  if (!(s > 0)) return "";
  s = Math.round(s);
  const h = Math.floor(s / 3600), m = Math.floor(s / 60) % 60, ss = String(s % 60).padStart(2, "0");
  return h ? `${h}:${String(m).padStart(2, "0")}:${ss}` : `${m}:${ss}`;
}
// An image or a video, on disk: what the viewer shows.
function isMedia(f) { return !!(f && f.exists && (isImage(f) || isVideo(f))); }
// A picture or a video is a tile -- a fixed square, so its loading moves
// nothing -- that opens the viewer: an image as its thumbnail, a video as its
// still with a play badge and its length. `ctx` says whose media the viewer
// steps through: the thread's ("thread"), or the task page's ("task").
function mediaTile(f, ctx) {
  const c = ctx === "task" ? "task" : "thread";
  const open = `data-path="${esc(f.path)}" data-ctx="${c}" onclick="openMedia(this.dataset.path, this.dataset.ctx, true)"`;
  const img = alt => `<img src="${fileLink(f, true)}" alt="${alt}" loading="lazy" decoding="async" width="96" height="96"
      onload="this.classList.add('ld')"`;
  if (isVideo(f)) {
    const d = fmtDur(f.duration);
    return `<button type="button" class="athumb vtile" ${open} title="${esc(f.name)}"
      aria-label="play ${esc(f.name)}${d ? " (" + d + ")" : ""}">${img("")} onerror="this.remove()"><span class="vplay" aria-hidden="true">▶</span>${
      d ? `<span class="vdur">${d}</span>` : ""}</button>`;
  }
  return `<button type="button" class="athumb" ${open} title="${esc(f.name)}" aria-label="view ${esc(f.name)}">${
    img(esc(f.name))}></button>`;
}
// A .scad or .stl: opened in the Playground's 3D viewer (openModelFile), not
// downloaded -- its chip keeps a ⬇ for that.
function isModelFile(f) { return !!f && /\.(scad|stl)$/i.test(String(f.name || f.path || "")); }
function modelChip(f, inner, ctx) {
  const task = ctx === "task" && taskPageId ? taskPageId : "";
  return `<span class="fchip mchip" title="${esc(f.name)}"><button type="button" class="mopen" data-path="${
    esc(f.path)}" data-task="${esc(task)}" onclick="openModelFile(this.dataset.path, this.dataset.task)" aria-label="open ${
    esc(f.name)} in the 3D viewer">${inner}</button><a class="mdl" href="${fileLink(f)}" download="${
    esc(f.name)}" title="Download ${esc(f.name)}" aria-label="download ${esc(f.name)}">⬇</a></span>`;
}
// Any other file a chip -- icon, name, its type, size -- that downloads it
// (never shown in the page: an .html or .svg could run script as it). One no
// longer on disk is muted and says why.
function attachHtml(f, ctx) {
  const gone = !f.exists;
  const why = gone ? (f.pruned ? "pruned " + new Date(f.pruned * 1000).toLocaleDateString() +
                                 "; the copy is in Slack" : "gone") : "";
  if (isMedia(f)) return mediaTile(f, ctx);
  const t = fileType(f.name);
  const inner = `<span class="ficon" aria-hidden="true">${fileIcon(f.name)}</span><span class="fname">${
    esc(f.name)}</span>${t ? `<span class="ftype">${esc(t)}</span>` : ""}<span class="fsize">${fmtSize(f.size)}</span>`;
  if (gone) return `<span class="fchip gone" title="${esc(f.name)} (${esc(why)})">${inner}</span>`;
  if (isModelFile(f)) return modelChip(f, inner, ctx);
  return `<a class="fchip" href="${fileLink(f)}" download="${esc(f.name)}" data-ctx="${
    ctx === "task" ? "task" : "thread"}" title="${esc(f.name)}">${inner}</a>`;
}
function attachRow(files) {
  if (!files || !files.length) return "";
  return `<div class="atts">${files.map(f => attachHtml(f)).join("")}</div>`;
}

// --- a file the page can't show: its sheet ---
// In the home-screen app a plain navigation to a download (an attachment, an
// unknown type) replaces the app's only page with iOS's file view, which has
// no way back but closing the app. So on an iPhone or iPad no link to a file
// is ever followed: every one -- a chat chip, the drawer's list, a task
// page's, the viewer's Download, a model's ⬇, the Playground's .3mf -- is
// caught here (onFileLinkClick, before anything else sees the click) and
// opens this sheet instead: what the file is, where it came from, and Share /
// Save (the file itself to iOS's share sheet: Save to Files, Open in…), Open
// in Safari (a new tab, which the home-screen app shows in a view it can
// close) and, where a download stays in the page (Safari's own tab, a
// computer), Download. On a computer the links download as they always have.
// (Images and videos open the viewer; a .scad/.stl, the 3D viewer.)
const FILE_MIME = {zip: "application/zip", gz: "application/gzip", tgz: "application/gzip",
  tar: "application/x-tar", json: "application/json", pdf: "application/pdf", txt: "text/plain",
  log: "text/plain", md: "text/markdown", csv: "text/csv", tsv: "text/tab-separated-values",
  html: "text/html", svg: "image/svg+xml", xml: "application/xml", "3mf": "model/3mf",
  stl: "model/stl", scad: "text/plain", py: "text/x-python", js: "text/javascript", diff: "text/x-diff",
  patch: "text/x-diff", png: "image/png", jpg: "image/jpeg", jpeg: "image/jpeg", gif: "image/gif",
  webp: "image/webp", heic: "image/heic", mp4: "video/mp4", mov: "video/quicktime", m4v: "video/mp4",
  webm: "video/webm", ipa: "application/octet-stream", dmg: "application/x-apple-diskimage",
  xlsx: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"};
const FILE_KIND = {zip: "ZIP archive", gz: "gzip archive", tgz: "gzip archive", tar: "tar archive",
  json: "JSON", pdf: "PDF document", txt: "Plain text", log: "Log", md: "Markdown", csv: "CSV table",
  tsv: "TSV table", html: "Web page (HTML)", svg: "SVG image", "3mf": "3MF project (Bambu Studio)",
  stl: "STL model", scad: "OpenSCAD model", dmg: "Disk image", ipa: "iOS app", py: "Python",
  js: "JavaScript", swift: "Swift", diff: "Diff", patch: "Patch", xlsx: "Excel workbook"};
function fileExt(name) {
  const m = String(name || "").match(/\.([a-z0-9]{1,6})$/i);
  return m ? m[1].toLowerCase() : "";
}
function fileMime(name) { return FILE_MIME[fileExt(name)] || "application/octet-stream"; }
// The file's kind in words: "ZIP archive", "JSON", "XYZ file", or no type at all.
function fileKind(name) {
  const e = fileExt(name);
  return FILE_KIND[e] || (e ? e.toUpperCase() + " file" : "File of unknown type");
}
// Where links to files open the sheet instead: an iPhone or iPad (the
// home-screen app, or Safari). A computer downloads as before.
function fileSheetMode() { return standalone() || iosDevice(); }
let fileSheet = null, fileSheetAsk = 0;
function fileSheetOpen() {
  const el = document.getElementById("filesheet");
  return !!(el && el.classList.contains("open"));
}
// The record a path belongs to -- the open thread's, the task page's -- for
// its size and where it came from; else what the link says.
function fileRecord(path) {
  if (!path) return null;
  const pools = [threadFiles(), taskFiles];
  for (const fs of pools) {
    const f = (fs || []).find(x => x && x.path === path);
    if (f) return f;
  }
  return null;
}
// What a clicked link would download, or null when it isn't a file: a
// /download (not ?inline, which the page shows itself), or any link marked
// download (a .3mf, say). Its path, its URL, the name to save it as.
function fileLinkTarget(a) {
  if (!a || !a.getAttribute) return null;
  const href = a.getAttribute("href") || "";
  if (!href || href === "#" || /^(javascript|mailto|tel|bambustudioopen):/i.test(href)) return null;
  let u;
  try { u = new URL(href, location.href); } catch (e) { return null; }
  const named = a.getAttribute("download");
  if (u.origin === location.origin && u.pathname === "/download" && !u.searchParams.get("inline")) {
    const path = u.searchParams.get("path") || "";
    return {path, url: u.href, name: named || String(path).split("/").pop().replace(/^\d+-(unsent-)?/, "")};
  }
  if (named !== null && named !== undefined)
    return {path: "", url: u.href, name: named || decodeURIComponent(u.pathname.split("/").pop() || "file")};
  return null;
}
// The page's click guard (capture: before any link is followed). Links in
// the sheet itself are its own actions and go as they are.
function onFileLinkClick(e) {
  if (!fileSheetMode() || !e || !e.target) return;
  const a = e.target.closest ? e.target.closest("a") : null;
  if (!a || (a.closest && a.closest("#filesheet"))) return;
  const t = fileLinkTarget(a);
  if (!t) return;
  if (e.preventDefault) e.preventDefault();
  if (e.stopPropagation) e.stopPropagation();
  const ctx = (a.dataset && a.dataset.ctx) || (a.closest && (a.closest("#mockview") || a.closest("#playmodal"))
    ? "playground" : a.closest && a.closest("#mview") ? viewCtx : a.closest && a.closest("#bover") ? "task" : "thread");
  openFileSheet(Object.assign(t, {ctx}));
}
if (typeof document !== "undefined" && document.addEventListener)
  document.addEventListener("click", onFileLinkClick, true);
// Where it came from, in words: who sent it, when, and where it is kept.
function fileFrom(f, ctx) {
  const bits = [];
  if (f && f.direction) bits.push(f.direction === "in" ? "You sent it" : "Claude sent it");
  if (f && f.ts) bits.push(chatTime(new Date(f.ts * 1000).toISOString()));
  if (ctx === "task" && taskPageId) bits.push("on task " + taskPageId);
  else if (ctx === "playground") bits.push("the Playground");
  else if (f && f.path && active && active.title) bits.push("in “" + active.title + "”");
  else if (f && f.path) bits.push("in this thread");
  return bits.join(" · ") || "this dashboard";
}
// `d`: {path?, url?, name?, ctx?, from?}. A thread's file by its path is
// filled from its record (size, who sent it, when).
function openFileSheet(d) {
  d = d || {};
  const rec = d.path ? fileRecord(d.path) : null;
  const name = (rec && rec.name) || d.name || String(d.path || d.url || "file").split("/").pop();
  const url = d.url || (d.path ? new URL(fileLink({path: d.path}), location.href).href : "");
  if (!url) return;
  const f = {name, url, path: d.path || "", size: rec ? rec.size : d.size,
             from: d.from || fileFrom(rec || {path: d.path}, d.ctx), file: null, preparing: false, err: ""};
  fileSheet = f;
  const ask = ++fileSheetAsk;
  // Off whatever was tapped: Enter or Space would open it again.
  if (document.activeElement && document.activeElement.blur) document.activeElement.blur();
  // The file is fetched now, so Share hands iOS the file itself in the tap
  // that asks (a share after a wait is refused: the tap has expired).
  const can = typeof navigator !== "undefined" && navigator.share && navigator.canShare
    && typeof File === "function" && !(f.size > 100 * 1048576);
  if (can) {
    f.preparing = true;
    // Let go when the sheet closes; one bigger than the cap (its size known
    // only from the answer) is shared as its link instead.
    f.abort = typeof AbortController === "function" ? new AbortController() : null;
    fetch(url, f.abort ? {signal: f.abort.signal} : undefined).then(r => {
      if (!r.ok) throw new Error("HTTP " + r.status);
      const n = Number(r.headers && r.headers.get ? r.headers.get("Content-Length") : NaN);
      if (n > 100 * 1048576) { if (f.abort) f.abort.abort(); throw new Error("too big to hand over"); }
      return r.blob();
    }).then(b => {
      if (ask !== fileSheetAsk) return;
      const file = new File([b], name, {type: fileMime(name)});
      f.file = navigator.canShare({files: [file]}) ? file : null;
      if (f.size === undefined || f.size === null) f.size = b.size;
    }).catch(() => { /* shared as a link instead */ }).then(() => {
      if (ask !== fileSheetAsk) return;
      f.preparing = false;
      drawFileSheet();
    });
  }
  drawFileSheet();
  const el = document.getElementById("filesheet");
  el.classList.add("open");
  if (el.setAttribute) el.setAttribute("aria-hidden", "false");
}
function drawFileSheet() {
  const f = fileSheet;
  if (!f) return;
  const share = typeof navigator !== "undefined" && navigator.share;
  const e = fileExt(f.name);
  const meta = [["Type", FILE_KIND[e] ? `${FILE_KIND[e]} (.${e})` : fileKind(f.name)],
    ["Size", f.size || f.size === 0 ? fmtSize(f.size) : "unknown"], ["From", f.from]];
  setHTML(document.getElementById("fsbox"), `<div class="fshead"><span class="fsicon" aria-hidden="true">${
    fileIcon(f.name)}</span><h3 id="fsname">${esc(f.name)}</h3><button class="ghost" type="button" onclick="closeFileSheet()" `
    + `aria-label="close">✕</button></div><dl class="fsmeta">${meta.map(([k, v]) => `<dt>${k}</dt><dd>${esc(v)}</dd>`).join("")}</dl>`
    + `<div class="fsnote">The dashboard can't show this file here.</div><div class="acts">`
    + (share ? `<button class="act" id="fsshare" type="button" onclick="shareFileSheet()"${f.preparing ? " disabled" : ""}>${
        f.preparing ? "Preparing…" : "Share / Save…"}</button>` : "")
    + `<a class="ghost" id="fssafari" href="${esc(f.url)}" target="_blank" rel="noopener">Open in Safari</a>`
    + (standalone() ? "" : `<a class="ghost" id="fsdl" href="${esc(f.url)}" download="${esc(f.name)}">⬇ Download</a>`)
    + `<button class="ghost" type="button" onclick="closeFileSheet()">Close</button></div>`
    + `<div class="err" id="fserr">${esc(f.err || "")}</div>`);
}
// iOS's share sheet with the file itself (Save to Files, Open in…, AirDrop);
// one it couldn't fetch, or too big to hand over, goes as its link. The sheet
// stays open under it, so its other actions are there when iOS's closes.
async function shareFileSheet() {
  const f = fileSheet;
  if (!f || typeof navigator === "undefined" || !navigator.share) return;
  f.err = "";
  try {
    await navigator.share(f.file ? {files: [f.file], title: f.name} : {title: f.name, url: f.url});
  } catch (e) {
    if (!(e && e.name === "AbortError")) f.err = "Couldn't share: " + ((e && e.message) || e);
  }
  if (fileSheet === f) drawFileSheet();
}
function closeFileSheet() {
  fileSheetAsk++;
  if (fileSheet && fileSheet.abort) { try { fileSheet.abort.abort(); } catch (e) { /* done already */ } }
  fileSheet = null;
  const el = document.getElementById("filesheet");
  if (!el) return;
  el.classList.remove("open");
  if (el.setAttribute) el.setAttribute("aria-hidden", "true");
  setHTML(document.getElementById("fsbox"), "");
}
// --- Talk mode ---
// A call with a thread: an energy detector in an AudioWorklet decides when
// you start and stop talking; what you said goes to /api/talk as 16 kHz WAV
// (the bot's /voice: transcribed on the mini, sent into the thread as a typed
// message would be); the reply streams back as NDJSON lines, each spoken clip
// played in order. The call is the page's only way to the microphone and only
// starts on a tap, which is what lets iOS open the mic and the speaker.
// Half-duplex by default: while a reply (or the ack) plays, and TALK_VAD.tailMs
// after, the microphone is not listened to -- what it hears then is mostly
// Silkworm itself, past echo cancellation -- and you interrupt by tapping Stop
// or the screen (talkInterrupt). Interrupting by voice (barge-in) is an
// opt-in setting (talkBargeWanted), used only when the phone granted echo
// cancellation, noise suppression and gain control, and only for sound well
// above what the reply itself leaks into the mic (makeVad's bleed). Whatever
// is sent, the bot drops a transcript of what it just said (voice.is_echo).
//: The mic's blocks (128 samples, under 3 ms) are gathered into frames of
//: this length in the worklet, so the counts below are in real time.
const TALK_FRAME_MS = 20;
const TALK_VAD = {
  on: 0.02,            // loud enough to be speech (RMS of a frame)
  off: 0.012,          // quiet enough to be a pause
  startFrames: 3,      // this many loud 20 ms frames in a row (60 ms) start an utterance
  preRollMs: 300,      // ...kept from just before, so the first syllable isn't cut
  endMs: 700,          // this much quiet ends it
  speakingBoost: 2.5,  // while Silkworm speaks, its own voice leaks past echo cancellation
  maxMs: 55000,        // an utterance is cut here (the bot takes at most 60 s)
  tailMs: 400,         // half-duplex: still deaf this long after the reply's last sound
  // After you pause (endMs), the floor is still yours this much longer: no
  // clip (the ack, a reply) starts and the mic stays live, so going on after
  // a breath is heard, not cut off by its own ack and the deaf time after it.
  // While you are talking nothing plays at all. (talkHolding)
  holdMs: 1000,
  // Opt-in voice barge-in only, while it speaks: what the mic hears of the
  // reply (its bleed) over the last bleedMs is measured, and only sound
  // bargeMargin times louder than its loud end (the 90th percentile) for
  // bargeFrames frames in a row is you -- never before bleedMinMs of it.
  bargeMargin: 3, bargeFrames: 5, bleedMs: 2000, bleedMinMs: 300,
  // A line played counts as what the mic may be hearing back (sent to the
  // bot as `spoken`, voice.is_echo) only if it was still sounding when you
  // began: its end plus the phone's output latency plus this much.
  echoSlackMs: 150,
};
// When the page goes to the background on a phone, iOS stops its microphone.
const TALK_HIDDEN_NOTE = "Call ended: the phone stops the microphone when the dashboard isn't on screen. Tap Start to call again.";
// The thresholds the owner can tune on the phone (the debug overlay's
// sliders), each kept within these bounds; anything else in storage is
// ignored. They live in this browser's storage only, so a home-screen app and
// Safari each keep their own.
const TALK_TUNE = {
  on: [0.002, 0.2], off: [0.001, 0.2], startFrames: [1, 10],
  preRollMs: [0, 1000], endMs: [300, 2000], speakingBoost: [1, 6],
  tailMs: [0, 1500], bargeMargin: [1.5, 10], holdMs: [0, 3000],
};
// How the call asks iOS to route sound (navigator.audioSession.type):
// play-and-record is the default; the others are there to compare speaker
// and earpiece on the phone ("none" leaves the page's session alone).
const TALK_ROUTES = ["play-and-record", "playback", "auto", "none"];
function talkTuned(raw) {
  let t = {};
  try { t = typeof raw === "string" ? JSON.parse(raw) : (raw || {}); } catch (e) { t = {}; }
  const out = {};
  if (!t || typeof t !== "object" || Array.isArray(t)) return out;
  for (const [k, [lo, hi]] of Object.entries(TALK_TUNE)) {
    const v = Number(t[k]);
    if (t[k] === null || t[k] === "" || !Number.isFinite(v)) continue;
    out[k] = Math.min(hi, Math.max(lo, k === "startFrames" ? Math.round(v) : v));
  }
  // A pause must be quieter than a start is loud.
  const on = out.on ?? TALK_VAD.on;
  if (out.off !== undefined && out.off > on) out.off = on;
  return out;
}
function talkStore(k, v) {
  try { if (v === undefined) return localStorage.getItem(k); localStorage.setItem(k, v); } catch (e) { /* private mode */ }
  return null;
}
function talkVadOpts() {
  const o = Object.assign({}, TALK_VAD, talkTuned(talkStore("talkVad")));
  // A start set below the default pause would end every utterance early.
  if (o.off > o.on) o.off = o.on;
  return o;
}
function talkRoute() { const r = talkStore("talkRoute"); return TALK_ROUTES.includes(r) ? r : TALK_ROUTES[0]; }
// Interrupting by voice: off unless turned on (the debug overlay), and even
// then only on a microphone the phone says cleans up its own speaker.
function talkBargeWanted() { return talkStore("talkBargeIn") === "1"; }
// "" when the mic's settings, as granted, allow voice barge-in; else why not.
function talkBargeBlocked(settings) {
  const s = settings || {};
  if (s.echoCancellation !== true) return "echo cancellation isn't on";
  if (s.noiseSuppression === false) return "noise suppression isn't on";
  if (s.autoGainControl === false) return "gain control isn't on";
  return "";
}
// How the call listens, chosen in Talk's settings (⚙) and kept on this phone:
// "voice" -- just talk, and a pause sends it (the detector below) -- or
// "hold" -- the mic is heard only while the big button is held, and letting
// go sends it. Anything else in storage reads as "voice".
const TALK_MODES = ["voice", "hold"];
function talkMode() { const m = talkStore("talkMode"); return TALK_MODES.includes(m) ? m : "voice"; }
function talkHoldMode() { return talkMode() === "hold"; }
// Mute after each message is sent (voice mode): you unmute when ready.
function talkAutoMuteWanted() { return talkStore("talkAutoMute") === "1"; }
// Hold to talk: a held utterance shorter than this is a stray tap, not sent;
// one held this long is sent and the rest goes on as its own (TALK_VAD.maxMs).
// After you let go, this much more is kept: the end of your last word.
const TALK_HOLD = {minMs: 250, tailMs: 150};
// The voice-activity detector: push() each frame of the mic (a Float32Array),
// and whether Silkworm is speaking; it answers "start" when you begin talking,
// "end" when you have stopped, else null. take() hands over the utterance's
// frames, pre-roll first.
function makeVad(frameMs, opts) {
  const o = Object.assign({}, TALK_VAD, opts || {});
  let preMax = Math.max(1, Math.ceil(o.preRollMs / frameMs));
  let talking = false, loud = 0, quietMs = 0, heardMs = 0, pre = [], chunks = [], capped = false, sinceCut = 0;
  let level = 0, startedSpeaking = false, need = o.on, hushLoud = 0;
  // Barge-in's measure of the reply's own sound in the mic: the levels of
  // the frames heard while it spoke that weren't loud enough to be you.
  let bleed = [];
  const bleedLevel = () => {
    if (!bleed.length) return 0;
    const s = bleed.slice().sort((a, b) => a - b);
    return s[Math.min(s.length - 1, Math.floor(s.length * 0.9))];
  };
  const startNeed = speaking => {
    if (!speaking) return o.on;
    if (bleed.length < Math.ceil(o.bleedMinMs / frameMs)) return Infinity;
    return Math.max(o.on * o.speakingBoost, bleedLevel() * o.bargeMargin);
  };
  const rmsOf = samples => {
    let e = 0;
    for (let i = 0; i < samples.length; i++) e += samples[i] * samples[i];
    return Math.sqrt(e / (samples.length || 1));
  };
  return {
    get talking() { return talking; },
    // The last frame's RMS, for the debug overlay's meter.
    get level() { return level; },
    // How loud a start must be now (the meter's mark); Infinity while too
    // little of the reply's bleed has been heard to tell you from it.
    get need() { return need; },
    get bleed() { return bleedLevel(); },
    // The utterance under way began while Silkworm was speaking (its own
    // voice getting past echo cancellation looks like this).
    get startedSpeaking() { return startedSpeaking; },
    // The thresholds as they are now; set() changes them mid-call (the
    // overlay's sliders), taking effect from the next frame.
    get opts() { return Object.assign({}, o); },
    set(more) { Object.assign(o, more || {}); preMax = Math.max(1, Math.ceil(o.preRollMs / frameMs)); },
    // The last utterance was cut at maxMs, not ended by a pause, and nothing
    // as long as a pause (endMs) has passed since: what starts now is the
    // same speaker going on, not someone talking over a reply. Speech after
    // a pause is a new utterance, as ever.
    get capped() { return capped; },
    // `speaking`: Silkworm is speaking and you may talk over it (barge-in
    // on). Half-duplex never pushes then: it hush()es. `gap`: speaking, but
    // nothing sounding (a clip on its way): the bar stays what its bleed
    // made it, and the silence isn't counted as bleed.
    push(samples, speaking, gap) {
      const rms = rmsOf(samples);
      level = rms;
      if (!talking) {
        if (capped) { sinceCut += frameMs; if (sinceCut >= o.endMs) capped = false; }
        pre.push(samples);
        if (pre.length > preMax) pre.shift();
        need = startNeed(speaking);
        if (!speaking) bleed = [];
        else if (!gap && !(rms > need)) {
          bleed.push(rms);
          if (bleed.length > Math.max(1, Math.ceil(o.bleedMs / frameMs))) bleed.shift();
        }
        loud = rms > need ? loud + 1 : 0;
        if (loud < (speaking ? Math.max(o.startFrames, o.bargeFrames) : o.startFrames)) return null;
        talking = true; quietMs = 0; heardMs = pre.length * frameMs; startedSpeaking = !!speaking;
        chunks = pre; pre = [];
        return "start";
      }
      chunks.push(samples);
      heardMs += frameMs;
      quietMs = rms < o.off ? quietMs + frameMs : 0;
      if (quietMs < o.endMs && heardMs < o.maxMs) return null;
      capped = quietMs < o.endMs; sinceCut = 0;
      talking = false; loud = 0; quietMs = 0;
      return "end";
    },
    take() { const c = chunks; chunks = []; return c; },
    reset() { talking = false; loud = 0; quietMs = 0; heardMs = 0; pre = []; chunks = []; capped = false; sinceCut = 0; bleed = []; hushLoud = 0; },
    // Half-duplex, while it speaks: the frame is measured (the meter, the
    // report's bleed) and thrown away, with anything heard so far. True if
    // that dropped an utterance under way, or the sound was loud for long
    // enough that it would have started one (once per loud run).
    hush(samples) {
      level = rmsOf(samples); need = Infinity;
      const was = talking, run = level > o.on ? hushLoud + 1 : 0;
      this.reset();
      hushLoud = run;
      return was || run === o.startFrames;
    },
  };
}
// Frames at `rate` to a 16 kHz mono 16-bit WAV (bytes): each output sample
// the average of the input samples it stands for.
function wav16k(chunks, rate) {
  const n = chunks.reduce((a, c) => a + c.length, 0), all = new Float32Array(n);
  let o = 0;
  for (const c of chunks) { all.set(c, o); o += c.length; }
  const ratio = rate / 16000, len = Math.floor(n / ratio), pcm = new Int16Array(len);
  for (let i = 0; i < len; i++) {
    const a = Math.floor(i * ratio), b = Math.max(a + 1, Math.floor((i + 1) * ratio));
    let sum = 0;
    for (let j = a; j < b && j < n; j++) sum += all[j];
    const v = Math.max(-1, Math.min(1, sum / (b - a)));
    pcm[i] = Math.round(v * 0x7fff);
  }
  const buf = new ArrayBuffer(44 + len * 2), d = new DataView(buf);
  const w = (p, str) => { for (let i = 0; i < str.length; i++) d.setUint8(p + i, str.charCodeAt(i)); };
  w(0, "RIFF"); d.setUint32(4, 36 + len * 2, true); w(8, "WAVEfmt "); d.setUint32(16, 16, true);
  d.setUint16(20, 1, true); d.setUint16(22, 1, true); d.setUint32(24, 16000, true); d.setUint32(28, 32000, true);
  d.setUint16(32, 2, true); d.setUint16(34, 16, true); w(36, "data"); d.setUint32(40, len * 2, true);
  new Int16Array(buf, 44).set(pcm);
  return new Uint8Array(buf);
}
function bytesToBase64(u8) {
  let s = "";
  for (let i = 0; i < u8.length; i += 0x8000) s += String.fromCharCode.apply(null, u8.subarray(i, i + 0x8000));
  return btoa(s);
}
// A streamed NDJSON body, one parsed object per line to onEvent as each
// arrives: a line split across reads is joined, a last line with no newline
// still counts, and a line that isn't a JSON object is skipped.
async function readNdjson(body, onEvent) {
  const reader = body.getReader(), dec = new TextDecoder();
  let rest = "";
  const one = line => {
    line = line.trim();
    if (!line) return;
    let ev;
    try { ev = JSON.parse(line); } catch (e) { return; }
    if (ev && typeof ev === "object" && !Array.isArray(ev)) onEvent(ev);
  };
  for (;;) {
    const {value, done} = await reader.read();
    if (done) break;
    rest += dec.decode(value, {stream: true});
    let i;
    while ((i = rest.indexOf("\n")) >= 0) { one(rest.slice(0, i)); rest = rest.slice(i + 1); }
  }
  one(rest + dec.decode());
}
// A clip as the bot names it (/voice/audio/<id>.wav), as this page serves it.
function talkAudioUrl(audio) {
  const m = /^\/voice\/audio\/([0-9a-f]{8,32})\.wav$/.exec(String(audio || ""));
  return m ? `/api/talk/audio/${m[1]}.wav` : "";
}
const talk = {open: false, key: "", inCall: false, ctx: null, stream: null, node: null, vad: null,
              controller: null, turnId: "", gen: 0, playing: [], playEnd: 0, chain: Promise.resolve(),
              pending: 0, session: null,
              // Utterances that go on from one cut at TALK_VAD.maxMs, waiting
              // for the turn before them to finish (talkSend); afterCap: the
              // utterance under way began as such a continuation.
              follow: [], afterCap: false,
              // Half-duplex: deaf until the ctx's clock passes heardUntil
              // plus TALK_VAD.tailMs (the end of the last sound played).
              // barge: voice barge-in on for this call (wanted, and the mic
              // allows it); bargeWhy: why not, if wanted. spokenLog: what was
              // played aloud, sent with each utterance (talkSpoken).
              // floorUntil: the ctx's clock until which you hold the floor
              // after a pause (TALK_VAD.holdMs); playStart: when what is
              // scheduled starts sounding (a clip may wait for the floor).
              // lastUtt: the last utterance sent (its frames, for going on);
              // carry: frames to send ahead of the one under way (talkHeardEnd);
              // floorWait: clips waiting for you to stop talking (talkFloorFree).
              floorUntil: -Infinity, playStart: 0, lastUtt: null, carry: null, floorWait: [],
              heardUntil: -Infinity, barge: false, bargeWhy: "", spokenLog: [], bleed: [], uttAt: 0,
              lines: [], state: "", bad: false, reply: null, mark: null, times: "",
              // The debug overlay (talkDebug): each turn as the phone saw it,
              // counts of what the detector did, and the phone's audio setup.
              debug: false, tuneOpen: false, recs: [], counts: talkNewCounts(),
              env: {}, micAsks: 0, meterAt: 0, rtt: [],
              // micOff: you muted the mic (talkSetMuted): its frames are
              // dropped unread -- no detector, nothing sent -- until you
              // unmute; replies still play. held: hold to talk, the button
              // down (talkHoldDown): what the mic hears is kept, and sent
              // when you let go; nothing is heard otherwise in that mode.
              micOff: false, held: null, setOpen: false, autoMuteAt: null};
function talkNewCounts() {
  return {utterances: 0, heardNothing: 0, bargeIns: 0, startsWhileSpeaking: 0,
          stops: 0, echoes: 0, heardWhileSpeaking: 0, wentOn: 0, mutes: 0, autoMutes: 0, holds: 0, holdsTooShort: 0};
}
function talkIsOpen() { return talk.open; }
function talkSay(cls, text) {
  const line = {cls, text: String(text || "")};
  talk.lines.push(line);
  if (talk.lines.length > 200) talk.lines.shift();
  drawTalk();
  return line;
}
function talkState(text, bad) { talk.state = text; talk.bad = !!bad; drawTalk(); }
function drawTalk() {
  const el = document.getElementById("talkview");
  if (!el || !talk.open) return;
  const s = (typeof sessions !== "undefined" && Array.isArray(sessions)) ? sessions.find(x => x.key === talk.key) : null;
  const title = talk.key && talk.key === operatorHome ? "Operator" : (s && s.title) || (active && active.key === talk.key && active.title) || "this thread";
  document.getElementById("tkthread").textContent = title + " · speech stays on the mini";
  const log = document.getElementById("tklog");
  setHTML(log, talk.lines.length ? talk.lines.map(l =>
      `<div class="tk ${l.cls}">${esc(l.text)}</div>`).join("")
    : `<div class="tkempty">${talkHoldMode()
        ? "Tap Start, then hold the big button while you talk; let go and it answers out loud. Tap Stop (or anywhere here) to interrupt."
        : "Tap Start, then just talk. Pause and it answers out loud; tap Stop (or anywhere here) to interrupt. Mute when you're talking to someone else."}</div>`);
  if (log.scrollHeight !== undefined) log.scrollTop = log.scrollHeight;
  const st = document.getElementById("tkstate");
  // "Listening" is set when the last clip is scheduled; until it has played
  // (half-duplex: not listening yet), it says it is speaking.
  // A speaking line is only true while it speaks: once it stops, the idle one.
  const idle = !talk.state || talk.state === "Listening" || talk.state === talkIdleText() || /^Speaking —/.test(talk.state);
  st.textContent = talk.inCall && talkSpeaking() && idle
    ? talkSpeakingText() : talk.inCall && idle ? talkIdleText() : talk.state || (talk.inCall ? talkIdleText() : "Tap Start to begin a call");
  st.classList.toggle("bad", talk.bad);
  const orb = document.getElementById("tkorb");
  const opening = !talk.inCall && !!talk.ctx;
  orb.textContent = talk.inCall ? "End" : opening ? "Cancel" : "Start";
  orb.setAttribute("aria-label", talk.inCall ? "End the call" : opening ? "Stop opening the call" : "Start a call");
  orb.classList.toggle("incall", talk.inCall);
  orb.classList.toggle("listening", !!(talk.vad && talk.vad.talking));
  orb.classList.toggle("speaking", talkSpeaking());
  orb.classList.toggle("small", talk.inCall);
  talkDrawStop();
  talkDrawBig();
  talkDrawSettings();
  document.getElementById("tktimes").textContent = talk.times;
}
// What the call is doing when nothing is: listening, muted, or waiting to be held.
function talkIdleText() {
  if (talkHoldMode()) return "Hold the button to talk";
  return talk.micOff ? "Muted — tap Unmute to talk" : "Listening";
}
// The big bar at the bottom, in a call: Mute (just talk) or Hold to talk.
function talkDrawBig() {
  const mute = document.getElementById("tkmute"), hold = document.getElementById("tkhold");
  if (!mute || !hold) return;
  const hm = talkHoldMode();
  mute.hidden = !talk.inCall || hm;
  hold.hidden = !talk.inCall || !hm;
  mute.classList.toggle("on", !!talk.micOff);
  mute.setAttribute("aria-pressed", String(!!talk.micOff));
  setHTML(mute, talk.micOff ? "🔇 Muted<small>Tap to unmute</small>" : "🎙 Mute<small>Nothing is heard while muted</small>");
  hold.classList.toggle("on", !!talk.held);
  hold.setAttribute("aria-pressed", String(!!talk.held));
  setHTML(hold, talk.held ? "🎙 Listening…<small>Let go to send</small>" : "Hold to talk<small>Only heard while held</small>");
}
function talkDrawSettings() {
  const box = document.getElementById("tkset"), btn = document.getElementById("tksetbtn");
  if (!box) return;
  box.hidden = !talk.setOpen;
  if (btn) { btn.classList.toggle("on", talk.setOpen); btn.setAttribute("aria-expanded", String(talk.setOpen)); }
  const m = talkMode();
  for (const k of TALK_MODES) {
    const b = document.getElementById("tkmode-" + k);
    if (b) b.setAttribute("aria-checked", String(k === m));
  }
  const auto = document.getElementById("tkautomute");
  if (auto) { auto.checked = talkAutoMuteWanted(); auto.disabled = m === "hold"; }
  const hint = document.getElementById("tkmodehint");
  if (hint) hint.textContent = m === "hold"
    ? "The mic is heard only while you hold the big button; letting go sends it. Muting after each message doesn't apply."
    : "It listens all the time and sends when you pause. Mute (the big button) stops it hearing anything until you tap again.";
}
// The Stop button: up while there is a turn to stop -- a reply playing or
// on its way, or the bot still working on what you said.
function talkSpeakingText() {
  if (talkHoldMode()) return "Speaking — tap Stop, or hold to talk";
  if (talk.micOff) return "Speaking — you're muted";
  return talk.barge ? "Speaking — talk over it or tap Stop" : "Speaking — tap Stop to interrupt";
}
function talkBusy() { return !!(talk.inCall && (talkSpeaking() || talk.controller || talk.turnId)); }
function talkDrawStop() {
  const b = document.getElementById("tkstop");
  if (!b) return;
  const busy = talkBusy();
  if (b.hidden !== !busy) b.hidden = !busy;
}
// Opens Talk on thread `key`: the open thread's, else the operator's home.
function openTalk(key) {
  key = key || (active && active.key) || operatorHome || "";
  if (!key) { toast("Open a thread to talk in (or start the operator with !operator)"); return; }
  if (talk.open && talk.key !== key && (talk.inCall || talk.ctx)) talkEnd("Call ended");
  if (talk.key !== key) { talk.lines = []; talk.times = ""; talk.state = ""; talk.bad = false; }
  talk.key = key; talk.open = true;
  if (document.activeElement && document.activeElement.blur) document.activeElement.blur();
  const el = document.getElementById("talkview");
  el.classList.add("open");
  el.setAttribute("aria-hidden", "false");
  talkDebugToggle(talkStore("talkDebug") === "1");
  drawTalk();
}
function closeTalk() {
  // A call still opening (the mic asked for, not yet given) ends too.
  if (talk.inCall || talk.ctx) talkEnd("Call ended");
  talk.open = false;
  const el = document.getElementById("talkview");
  if (el) { el.classList.remove("open"); el.setAttribute("aria-hidden", "true"); }
  // What was said is in the thread now: read it again.
  if (active && active.key === talk.key && typeof loadTranscript === "function") loadTranscript();
}
// Speaking: a clip playing, or one still on its way (the gap between two
// clips is still the reply, and talking into it is barging in).
function talkSpeaking() { return !!(talk.ctx && (talk.ctx.currentTime < talk.playEnd || talk.pending > 0)); }
// A clip actually sounding (not one on its way, nor one waiting for the floor).
function talkPlaying() { return !!(talk.ctx && talk.ctx.currentTime >= talk.playStart && talk.ctx.currentTime < talk.playEnd); }
// You hold the floor: talking, or within holdMs of pausing. Nothing plays
// then (talkQueue waits for it to pass; talkFrame stops a clip that would
// sound over you), so the mic hears only you: it is never muted then.
function talkHolding() {
  if (!talk.ctx || !talk.vad) return false;
  return talkTalking() || talk.ctx.currentTime < talk.floorUntil;
}
// You are talking now: the detector hears you, or the hold button is down.
function talkTalking() { return !!((talk.vad && talk.vad.talking) || talk.held); }
// Resolves once you aren't talking: a clip never starts over you (the turn
// of an utterance cut at maxMs goes on coming as you go on). talkFrame lets
// them go; a cancel or hang-up does too (their gen check drops them).
function talkFloorFree() {
  if (!talkTalking()) return Promise.resolve();
  return new Promise(r => talk.floorWait.push(r));
}
function talkFloorRelease() { const w = talk.floorWait; talk.floorWait = []; w.forEach(r => r()); }
// Half-duplex's deafness: speaking, or within tailMs of the last sound (the
// room's echo of it, and audio still in the phone's output buffer) -- but
// never while you hold the floor: your speech is not cut.
function talkMuted() {
  if (talkHolding()) return false;
  if (talkSpeaking()) return true;
  if (!talk.ctx) return false;
  const tail = (talk.vad ? talk.vad.opts.tailMs : TALK_VAD.tailMs) / 1000;
  return talk.ctx.currentTime < talk.heardUntil + tail;
}
function talkStopPlayback() {
  for (const s of talk.playing) { try { s.stop(); } catch (e) { /* ended already */ } }
  // What was playing stops now: the tail counts from here.
  if (talk.ctx && talk.playEnd > talk.ctx.currentTime) talk.heardUntil = talk.ctx.currentTime;
  // ...and what it was to say: a line that never sounded (one waiting out
  // your floor) isn't something the mic can have heard (talkSpoken).
  if (talk.ctx) {
    const now = talk.ctx.currentTime;
    talk.spokenLog = talk.spokenLog.filter(x => x.start < now).map(x => x.end > now ? Object.assign({}, x, {end: now}) : x);
  }
  talk.playing = []; talk.playEnd = 0; talk.playStart = 0;
}
// What the mic may have heard of the reply in an utterance begun at `from`
// (the AudioContext's clock): the lines still sounding then, allowing for
// the phone's output latency -- for the bot to know its own voice
// (/api/talk's `spoken`; voice.is_echo). A line that ended before you began
// isn't in it: you repeating its words ("wait for the tests") is you.
function talkSpoken(from) {
  if (!talk.ctx) return [];
  const lag = (Number(talk.ctx.outputLatency) || 0) + TALK_VAD.echoSlackMs / 1000;
  talk.spokenLog = talk.spokenLog.filter(x => talk.ctx.currentTime - x.end < 120).slice(-60);
  return talk.spokenLog.filter(x => x.end + lag >= from).map(x => x.text);
}
// One clip, after every clip before it. A clip of a turn since cancelled
// (talk.gen moved on) is dropped, fetched or not.
function talkQueue(audio, gen, kind, text) {
  const url = talkAudioUrl(audio);
  if (!url || !talk.ctx) return talk.chain;
  const ctx = talk.ctx;
  // The turn this clip belongs to: a held utterance (talkSend's `follows`)
  // can start its own turn while this one's last clips are still coming.
  const m = talk.mark;
  talk.pending++;
  const got = fetch(url).then(r => r.ok ? r.arrayBuffer() : Promise.reject(new Error("clip " + r.status)))
    .then(b => ctx.decodeAudioData(b));
  const done = () => { if (gen === talk.gen) talk.pending = Math.max(0, talk.pending - 1); };
  talk.chain = talk.chain.then(() => got).then(buf => { done(); return talkFloorFree().then(() => buf); }).then(buf => {
    if (gen !== talk.gen || !talk.inCall || ctx !== talk.ctx) return;
    const src = ctx.createBufferSource();
    src.buffer = buf; src.connect(ctx.destination);
    // Not over you: after the floor you hold since your pause (holdMs).
    const at = Math.max(ctx.currentTime + 0.02, talk.playEnd, talk.floorUntil);
    // Due within 50 ms counts as sounding now; later (waiting for the
    // floor) it isn't, so the mic is live until it does.
    if (talk.playEnd <= ctx.currentTime) talk.playStart = at - ctx.currentTime > 0.05 ? at : ctx.currentTime;
    src.start(at);
    talk.playEnd = at + buf.duration;
    talk.heardUntil = Math.max(talk.heardUntil, talk.playEnd);
    if (text) talk.spokenLog.push({text: String(text), start: at, end: at + buf.duration});
    talk.playing.push(src);
    src.onended = () => { talk.playing = talk.playing.filter(x => x !== src); drawTalk(); };
    if (m) {
      const heardAt = Math.round(performance.now() - m.t0 + (at - ctx.currentTime) * 1000);
      // The first clip of all (the ack, usually), and the reply's own first
      // sentence: the mini's timings say when each was ready, so each is
      // split into the mini's share and the hop's against its own.
      const first = m.first_audio === undefined, reply = kind === "sentence" && m.reply_audio === undefined;
      if (first) m.first_audio = heardAt;
      if (reply) m.reply_audio = heardAt;
      // "done" can come before a clip is fetched: its record gets it now.
      if (m.rec && (first || reply)) {
        m.rec.heardAfterMs = m.first_audio; m.rec.replyHeardMs = m.reply_audio; drawTalkDebug();
      }
    }
    drawTalk();
  }).catch(e => { done(); if (gen === talk.gen) talkSay("tkn bad", "Couldn't play a clip: " + e.message); });
  return talk.chain;
}
// Barge-in and hanging up: the bot is told first (it stops the turn within
// a second), then the stream is dropped and its clips with it.
// A turn whose id hasn't come yet (the bot names it in its first line) is
// not dropped: its stream is read on until the id comes, so the bot is told
// before it sends the words into the thread (talkSend).
function talkCancelId(id) {
  fetch("/api/talk-cancel", {method: "POST", keepalive: true,
    headers: {"Content-Type": "application/json"}, body: JSON.stringify({id})}).catch(() => {});
}
function talkCancel() {
  const id = talk.turnId;
  talk.turnId = "";
  talk.gen++;
  talk.pending = 0;
  talk.follow = [];
  // The cancelled turn's clips no longer hold up the next turn's.
  talk.chain = Promise.resolve();
  talkFloorRelease();
  talk.carry = null;
  if (id) talkCancelId(id);
  if (talk.controller && id) { try { talk.controller.abort(); } catch (e) { /* gone */ } }
  talk.controller = null;
  talk.reply = null;
}
// A turn's record, as the phone saw it: when each line arrived (ms after the
// utterance was sent), the bot's own timings, what was heard and said.
function talkFinish(mark, outcome, ev) {
  if (!mark || mark.outcome) return;
  mark.outcome = outcome;
  const rec = {n: talk.counts.utterances, at: new Date().toISOString(), outcome,
    utterMs: mark.utterMs, startedSpeaking: !!mark.startedSpeaking, endMs: mark.endMs,
    sendMs: mark.sendMs, arrived: Object.assign({}, mark.ev),
    heardAfterMs: mark.first_audio, replyHeardMs: mark.reply_audio, server: (ev && ev.timings) || {},
    heard: String(mark.heard || "").slice(0, 300), said: String(mark.said || "").slice(0, 300),
    error: (ev && ev.error) || ""};
  mark.rec = rec;
  talk.recs.push(rec);
  if (talk.recs.length > 50) talk.recs.shift();
  if (outcome === "heard nothing") talk.counts.heardNothing++;
  drawTalkDebug();
  return rec;
}
function talkEvent(ev, gen) {
  if (gen !== talk.gen) return;
  const st = ev.stage;
  const m = talk.mark;
  if (m && m.ev && st && m.ev[st] === undefined) m.ev[st] = Math.round(performance.now() - m.t0);
  if (m && st === "stt") m.heard = ev.text || "";
  if (m && st === "sentence") m.said = (m.said ? m.said + " " : "") + (ev.text || "");
  if (st === "start") talk.turnId = String(ev.id || "");
  // The bot sent what you said into the thread: going on won't resend it.
  else if (st === "sent") { if (m) m.delivered = true; }
  else if (st === "stt") talkSay("tku", ev.text || "(nothing heard)");
  else if (st === "echo") {
    // The bot heard its own voice back and dropped it: never your words.
    talk.counts.echoes++;
    talkSay("tkn", "(that was its own voice — ignored)");
  }
  else if (st === "ack") talkQueue(ev.audio, gen, "ack", ev.text);
  else if (st === "status") { talkSay("tkn", ev.text); talkQueue(ev.audio, gen, "status", ev.text); }
  else if (st === "sentence") {
    if (!talk.reply) talk.reply = talkSay("tks", "");
    talk.reply.text += (talk.reply.text ? " " : "") + (ev.text || "");
    talkQueue(ev.audio, gen, "sentence", ev.text);
    talkState(talkSpeakingText());
  } else if (st === "error") talkSay("tkn bad", ev.error || "something went wrong");
  else if (st === "done") {
    if (ev.error && ev.error !== "heard nothing" && ev.error !== "heard itself") talkSay("tkn bad", ev.error);
    else if (ev.error === "heard nothing") talkSay("tkn", "(didn't catch that)");
    const t = ev.timings || {};
    const bits = [["heard", t.stt_done], ["first words", t.first_sentence_audio], ["all", t.total]]
      .filter(([, v]) => typeof v === "number").map(([k, v]) => `${k} ${(v / 1000).toFixed(1)}s`);
    if (talk.mark && talk.mark.first_audio !== undefined) bits.unshift(`you heard it after ${(talk.mark.first_audio / 1000).toFixed(1)}s`);
    talk.times = bits.join(" · ");
    talk.turnId = "";
    talkFinish(talk.mark, ev.error === "heard nothing" ? "heard nothing" : ev.error === "heard itself" ? "echo"
      : ev.error ? "error" : "answered", ev);
  }
}
// One utterance, to the bot; its answer, as it comes. A new utterance
// replaces the turn under way -- except one that `follows` an utterance cut
// at TALK_VAD.maxMs: that is the same speaker going on, so the first half's
// turn is kept (and its reply heard), and this one is sent when that turn
// has finished (the bot runs a thread's turns one at a time regardless).
async function talkSend(wav, info, follows) {
  if (follows && talk.controller) { talk.follow.push([wav, info]); return; }
  if (follows) talk.reply = null;
  else talkCancel();
  const gen = talk.gen, controller = new AbortController();
  talk.controller = controller;
  talk.counts.utterances++;
  talk.mark = Object.assign({t0: performance.now(), ev: {}}, info || {});
  const mark = talk.mark;
  // A held utterance sent while the turn before it still speaks: leave
  // "Speaking" up until that reply has played.
  if (!follows || !talkSpeaking()) talkState("Thinking…");
  try {
    const r = await fetch("/api/talk", {method: "POST", signal: controller.signal,
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({key: talk.key, audio: bytesToBase64(wav),
                            spoken: talkSpoken(mark.uttAt ?? (talk.ctx ? talk.ctx.currentTime : 0))})});
    // Upload and the dashboard's answer: the hop over the tailnet, mostly.
    mark.sendMs = Math.round(performance.now() - mark.t0);
    if (!r.ok || !r.body) throw new Error(r.status === 403 || r.status === 401
      ? "the dashboard refused it (" + r.status + ")" : "the dashboard answered " + r.status);
    await readNdjson(r.body, ev => {
      if (gen === talk.gen) return talkEvent(ev, gen);
      // Cancelled before the bot said which turn this is: tell it now, then go.
      if (ev.stage === "start" && ev.id) { talkCancelId(String(ev.id)); controller.abort(); }
    });
  } catch (e) {
    if (e.name !== "AbortError" && gen === talk.gen) talkSay("tkn bad", "Couldn't send it: " + e.message);
    if (e.name !== "AbortError") talkFinish(mark, "error", {error: e.message});
  } finally {
    if (talk.controller === controller) talk.controller = null;
    if (gen === talk.gen && talk.inCall && talk.follow.length && !talk.controller) {
      const [nextWav, nextInfo] = talk.follow.shift();
      talkSend(nextWav, nextInfo, true);
    } else if (gen === talk.gen && talk.inCall) {
      // Back to listening once the last clip has played.
      talk.chain.then(() => { if (gen === talk.gen && talk.inCall && !talk.controller) talkState(talkIdleText()); });
    }
  }
}
// One frame of the microphone, from the worklet.
function talkFrame(samples) {
  if (!talk.inCall || !talk.vad) return;
  // Hold to talk: only what the mic hears while the button is down counts.
  if (talkHoldMode()) { talkHoldFrame(samples); return; }
  // Muted: the frame is dropped unread -- no detector, nothing kept or sent.
  if (talk.micOff) { talkFrameDrawn(); return; }
  if (talk.autoMuteAt !== null && !talk.vad.talking) { talkAutoMuteDue(); if (talk.micOff) { talkFrameDrawn(); return; } }
  // You are talking: nothing sounds over you. (Only a clip of a turn kept
  // across an utterance cut at maxMs can be due now; its words are still
  // shown, its sound stops.)
  if (talk.vad.talking && talk.playing.length) talkStopPlayback();
  const holding = talkHolding();
  const playing = talkPlaying();
  const speaking = talkSpeaking() && !holding;
  if (talkMuted() && !(talk.barge && speaking)) {
    // While it speaks, and just after, the mic isn't listened to; what it
    // hears is measured and dropped. (With barge-in on, the tail after its
    // last sound is deaf too.) Never while you hold the floor (talkHolding):
    // an utterance under way is never cut by a reply.
    if (talk.vad.hush(samples)) talk.counts.heardWhileSpeaking++;
    if (playing) talkNoteBleed(talk.vad.level);
    talkFrameDrawn();
    return;
  }
  const capped = talk.vad.capped;
  // Barge-in: between clips (one still on its way) the bar its bleed set
  // holds; before any has sounded it is out of reach (makeVad's bleedMinMs).
  const heard = talk.vad.push(samples, speaking && talk.barge, !playing);
  if (playing) talkNoteBleed(talk.vad.level);
  if (heard === "start") {
    talk.afterCap = capped;
    // Going on: no mute after the half before; its own end decides.
    talk.autoMuteAt = null;
    // When the sound began (the loud run that started it), for talkSpoken.
    const o = talk.vad.opts, run = (playing && talk.barge ? Math.max(o.startFrames, o.bargeFrames) : o.startFrames);
    talk.uttAt = talk.ctx.currentTime - run * TALK_FRAME_MS / 1000;
    if (talk.vad.startedSpeaking) talk.counts.startsWhileSpeaking++;
    if (holding && talk.ctx.currentTime < talk.floorUntil && !capped && (talk.controller || talk.turnId)
        && (talk.follow.length || (talk.lastUtt && talk.lastUtt.capped))) {
      // Going on after an utterance cut at maxMs (or a chain of them): one
      // more of it, sent after the rest (talkSend's follows), cancelling
      // nothing -- not a minute of audio sent again.
      talk.afterCap = true;
    } else if (holding && talk.ctx.currentTime < talk.floorUntil && !capped && (talk.controller || talk.turnId)) {
      // Going on after a breath: the turn for what came before the pause
      // gives way to this one, its ack unheard. Not a talk-over: it never
      // spoke. Words not yet in the thread (the bot hadn't sent them: a turn
      // cancelled before then sends nothing) go again, ahead of these.
      talk.counts.wentOn++;
      // (Not one the mini took for its own voice: that is never sent.)
      const prev = talk.mark && !talk.mark.delivered && !(talk.mark.ev && talk.mark.ev.echo !== undefined) && talk.lastUtt;
      talkFinish(talk.mark, "went on");
      talkStopPlayback();
      talk.heardUntil = -Infinity;
      talkCancel();
      talk.carry = prev || null;
    } else if (talkSpeaking() || ((talk.controller || talk.turnId) && !capped)) {
      talk.counts.bargeIns++;
      talkFinish(talk.mark, "talked over");
      talkStopPlayback();
      // You are talking now: no deaf tail after this stop, or it would cut you off.
      talk.heardUntil = -Infinity;
      talkCancel();
      talkSay("tkn", "(you talked over it — it stopped)");
    }
    talkState("Hearing you…");
  } else if (heard === "end") talkHeardEnd();
  talkFrameDrawn();
}
// The utterance just ended, to the bot -- after what it went on from, if
// that never reached the thread (talk.carry): one message, all of it.
function talkHeardEnd() {
  const startedSpeaking = talk.vad.startedSpeaking, rate = talk.ctx.sampleRate;
  let chunks = talk.vad.take();
  const carry = talk.carry;
  talk.carry = null;
  if (!chunks.length) return;
  // The floor stays yours a little longer (holdMs): going on is heard.
  talk.floorUntil = talk.ctx.currentTime + talk.vad.opts.holdMs / 1000;
  const ms = cs => Math.round(cs.reduce((a, c) => a + c.length, 0) / rate * 1000);
  let uttAt = talk.uttAt;
  if (carry && carry.rate === rate) {
    if (ms(carry.chunks) + ms(chunks) <= talk.vad.opts.maxMs) {
      // A breath of quiet between them, for the transcriber.
      const gap = new Float32Array(Math.round(rate * 0.25));
      chunks = carry.chunks.concat([gap], chunks);
      uttAt = Math.min(uttAt, carry.uttAt);
    } else {
      // Too long for one message (the bot takes at most 60 s): the earlier
      // goes first, this after it (as an utterance cut at maxMs would).
      talk.lastUtt = carry;
      talkSend(wav16k(carry.chunks, rate), {utterMs: ms(carry.chunks), startedSpeaking: false,
               endMs: talk.vad.opts.endMs, uttAt: carry.uttAt}, false);
      talk.afterCap = true;
    }
  }
  talk.lastUtt = {chunks, rate, uttAt, capped: talk.vad.capped};
  talkSend(wav16k(chunks, rate), {utterMs: ms(chunks), startedSpeaking, endMs: talk.vad.opts.endMs, uttAt}, talk.afterCap);
  // Mute after each message (an utterance cut at maxMs isn't one: you are
  // still talking). Its reply still plays; you unmute when ready.
  // It waits for the floor you hold after a pause (holdMs): going on after a
  // breath is still heard, as ever (talkFrame), and puts it off again.
  talk.autoMuteAt = talkAutoMuteWanted() && !talk.vad.capped ? talk.floorUntil : null;
}
// The mute after a message, due once the floor after it has passed with you quiet.
function talkAutoMuteDue() {
  if (talk.autoMuteAt === null || !talk.ctx || talk.ctx.currentTime < talk.autoMuteAt) return;
  talk.autoMuteAt = null;
  if (!talkAutoMuteWanted() || talk.micOff || talkHoldMode()) return;
  talk.counts.autoMutes++;
  talkSetMuted(true);
  talkSay("tkn", "(sent — muted; tap Unmute when you're ready)");
}
// Mute, or unmute: muted, the mic's frames are dropped unread (talkFrame)
// until you unmute, across replies; anything half heard is dropped too (you
// muted to talk to someone else). Replies still play. The floor you held
// after a pause is given up: you won't go on, so the reply needn't wait.
function talkSetMuted(on) {
  on = !!on;
  if (talk.micOff === on) return;
  talk.micOff = on;
  if (talk.vad) talk.vad.reset();
  if (on) { talk.floorUntil = -Infinity; talk.carry = null; talkFloorRelease(); }
  talk.autoMuteAt = null;
  if (talk.state === "Hearing you…") talk.state = talk.controller ? "Thinking…" : talkIdleText();
  else if (/^Speaking —/.test(talk.state || "")) talk.state = talkSpeakingText();
  else if (!talk.controller && !talk.turnId && (!talk.state || talk.state === "Listening"
      || talk.state === "Muted — tap Unmute to talk")) talk.state = talkIdleText();
  drawTalk();
}
function talkMuteToggle() {
  // (Hold to talk hears nothing unless held: there is nothing to mute.)
  if (!talk.inCall || talkHoldMode()) return;
  if (!talk.micOff) talk.counts.mutes++;
  talkSetMuted(!talk.micOff);
  talkHaptic();
}
// Hold to talk: the button down. A reply playing, or a turn under way, is
// stopped -- you holding it is you wanting to talk -- and what the mic hears
// from here is kept (talkHoldFrame) until you let go.
function talkHoldDown(e) {
  if (e && e.preventDefault) e.preventDefault();
  if (!talk.inCall || !talk.ctx || !talkHoldMode()) return;
  // Pressed again while the last one's tail was still being heard: that one
  // goes now, and this is a new one. (Still held: a second finger.)
  if (talk.held) { if (talk.held.tail < 0) return; talkHoldFinish(); }
  if (e && e.pointerId !== undefined && e.currentTarget && e.currentTarget.setPointerCapture) {
    try { e.currentTarget.setPointerCapture(e.pointerId); } catch (err) { /* not this pointer */ }
  }
  if (talkBusy()) {
    talk.counts.stops++;
    talkFinish(talk.mark, "talked over");
    talkStopPlayback();
    talkCancel();
  }
  // You talk now: no deaf tail after a reply, and nothing plays over you.
  talk.heardUntil = -Infinity;
  talk.held = {chunks: [], at: talk.ctx.currentTime, follows: false, tail: -1, timer: 0, heldFrames: 0,
               pointer: e && e.pointerId !== undefined ? e.pointerId : null};
  talk.counts.holds++;
  talkState("Hearing you — let go to send");
  talkHaptic();
}
// ...and up: TALK_HOLD.tailMs more of the mic is kept (the end of your last
// word), then it is sent. A timer finishes it if no more frames come.
function talkHoldUp(e) {
  if (e && e.preventDefault) e.preventDefault();
  const h = talk.held;
  if (!h || h.tail >= 0) return;
  // Another finger lifting isn't letting go of this one.
  if (e && e.pointerId !== undefined && h.pointer !== null && e.pointerId !== h.pointer) return;
  // How long it was held, the tail not counted (TALK_HOLD.minMs).
  h.heldFrames = h.chunks.length;
  h.tail = Math.ceil(TALK_HOLD.tailMs / TALK_FRAME_MS);
  h.timer = setTimeout(() => { if (talk.held === h) talkHoldFinish(); }, TALK_HOLD.tailMs + 250);
  talkHaptic();
  if (h.tail === 0) talkHoldFinish();
}
// Space or Enter on the focused button holds it, as a finger does.
function talkHoldKey(e, down) {
  if (!e || (e.key !== " " && e.key !== "Enter")) return;
  e.preventDefault();
  if (down && !e.repeat) talkHoldDown(); else if (!down) talkHoldUp();
}
function talkHoldFrame(samples) {
  const h = talk.held;
  if (h) {
    // Nothing sounds over you while you hold it.
    if (talk.playing.length) talkStopPlayback();
    h.chunks.push(samples);
    if (h.tail > 0 && --h.tail === 0) talkHoldFinish();
    else if (h.tail < 0 && talk.ctx) {
      // Held past the bot's limit: this much is sent, and the rest goes on
      // after it as its own (talkSend's follows), cancelling nothing.
      const rate = talk.ctx.sampleRate, n = h.chunks.reduce((a, c) => a + c.length, 0);
      const maxMs = talk.vad ? talk.vad.opts.maxMs : TALK_VAD.maxMs;
      if (n / rate * 1000 >= maxMs) {
        const chunks = h.chunks;
        h.chunks = [];
        talkSend(wav16k(chunks, rate), {utterMs: Math.round(n / rate * 1000), startedSpeaking: false, endMs: 0,
                                        uttAt: h.at, held: true}, h.follows);
        h.follows = true; h.at = talk.ctx.currentTime;
      }
    }
  }
  talkFrameDrawn();
}
// Let go (and its tail heard): what was held goes to the bot -- unless it was
// too short to be speech, a stray tap.
function talkHoldFinish() {
  const h = talk.held;
  if (!h) return;
  talk.held = null;
  if (h.timer) clearTimeout(h.timer);
  talkFloorRelease();
  if (!talk.inCall || !talk.ctx) return;
  const rate = talk.ctx.sampleRate, n = h.chunks.reduce((a, c) => a + c.length, 0);
  const heldMs = Math.round(n / rate * 1000);
  // A press, its tail not counted, shorter than minMs is a stray tap.
  const pressMs = (h.tail >= 0 ? h.heldFrames : h.chunks.length) * (n ? n / h.chunks.length / rate * 1000 : 0);
  if (!h.follows && pressMs < TALK_HOLD.minMs) {
    talk.counts.holdsTooShort++;
    talkSay("tkn", "(too short — hold the button while you talk)");
    talkState(talkIdleText());
    return;
  }
  if (!n) { talkState(talkIdleText()); return; }
  talk.lastUtt = null;
  talkState(talkSpeaking() ? talkSpeakingText() : "Thinking…");
  talkSend(wav16k(h.chunks, rate), {utterMs: heldMs, startedSpeaking: false, endMs: 0, uttAt: h.at, held: true}, h.follows);
}
// A tick of haptic feedback where the phone has one: vibrate() (Android), or
// on iOS (18 and later) the tick of a switch control, clicked out of sight.
function talkHaptic() {
  try { if (navigator.vibrate) { navigator.vibrate(10); return; } } catch (e) { /* not everywhere */ }
  const sw = document.getElementById("tkhaptic");
  try { if (sw && sw.click) sw.click(); } catch (e) { /* not everywhere */ }
}
function talkSettingsToggle(on) {
  talk.setOpen = on === undefined ? !talk.setOpen : !!on;
  drawTalk();
}
// The listening mode, kept on this phone; it takes effect at once, even mid-call.
function talkSetMode(m) {
  if (!TALK_MODES.includes(m) || m === talkMode() || talk.held) { drawTalk(); return; }
  talkStore("talkMode", m);
  if (talk.vad) talk.vad.reset();
  // Muting is a just-talk thing: hold to talk hears nothing unless held anyway.
  talk.micOff = false;
  talk.floorUntil = -Infinity; talk.carry = null;
  talkFloorRelease();
  talk.autoMuteAt = null;
  if (/^Speaking —/.test(talk.state || "")) talk.state = talkSpeakingText();
  else if (!talk.controller && !talk.turnId) talk.state = talk.inCall ? talkIdleText() : "";
  talkHaptic();
  drawTalk();
}
function talkSetAutoMute(on) {
  talkStore("talkAutoMute", on ? "1" : "0");
  drawTalk();
}
function talkFrameDrawn() {
  if (talk.floorWait.length && !talkTalking()) talkFloorRelease();
  // The overlay's meter, ten times a second at most.
  if (talk.debug && performance.now() - talk.meterAt > 100) { talk.meterAt = performance.now(); drawTalkMeter(); }
  const orb = document.getElementById("tkorb");
  if (orb && talk.vad) { orb.classList.toggle("listening", talk.vad.talking); orb.classList.toggle("speaking", talkSpeaking()); }
  talkDrawStop();
}
// The mic's level while it spoke: the report's measure of how much of the
// reply gets back into the mic (to set barge-in's margin by).
function talkNoteBleed(rms) {
  talk.bleed.push(rms);
  if (talk.bleed.length > 3000) talk.bleed.shift();
}
function talkBleedStats() {
  if (!talk.bleed.length) return null;
  const s = talk.bleed.slice().sort((a, b) => a - b);
  const at = q => Math.round(s[Math.min(s.length - 1, Math.floor(s.length * q))] * 10000) / 10000;
  return {frames: s.length, median: at(0.5), p90: at(0.9), max: at(1)};
}
// Stop, or a tap on the conversation: the reply stops, the turn is
// cancelled, and it listens again (after the short tail).
function talkInterrupt() {
  // (Holding to talk already stopped it; a second finger changes nothing.)
  if (!talkBusy() || talk.held) return false;
  talk.counts.stops++;
  talkFinish(talk.mark, "stopped");
  talkStopPlayback();
  talkCancel();
  if (talk.vad) talk.vad.reset();
  talkSay("tkn", talkHoldMode() ? "(stopped — hold to talk)" : talk.micOff ? "(stopped — you're muted)" : "(stopped — go ahead)");
  talkState(talkIdleText());
  return true;
}
// A tap on the conversation stops a reply that is playing; otherwise (and
// on a link, or text being selected) it is an ordinary tap.
function talkTapScreen(e) {
  const t = e && e.target;
  if (t && t.closest && t.closest("a, button, input, select")) return;
  if (talkSpeaking()) talkInterrupt();
}
const TALK_WORKLET = `class Tap extends AudioWorkletProcessor {
  constructor(o) { super(); this.n = (o.processorOptions && o.processorOptions.frame) || 960;
    this.buf = new Float32Array(this.n); this.at = 0; }
  process(inputs) {
    const ch = inputs[0] && inputs[0][0];
    if (!ch) return true;
    for (let i = 0; i < ch.length; i++) {
      this.buf[this.at++] = ch[i];
      if (this.at === this.n) { this.port.postMessage(this.buf.slice(0)); this.at = 0; }
    }
    return true;
  }
}
registerProcessor("silkworm-tap", Tap);`;
// The tap on Start: the user gesture iOS needs to open the speaker and the mic.
async function talkStart() {
  if (talk.inCall || talk.ctx) return;               // in a call, or one opening
  // Made in the tap itself, before any await: Safari unlocks audio only there.
  const Ctx = window.AudioContext || window.webkitAudioContext;
  if (!Ctx || !navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
    talkState("This browser can't record here (it needs the dashboard over https)", true);
    return;
  }
  const route = talkRoute();
  if (navigator.audioSession && route !== "none") {
    try { talk.session = navigator.audioSession.type; navigator.audioSession.type = route; }
    catch (e) { /* older Safari */ }
  }
  const ctx = new Ctx();
  if (ctx.resume) ctx.resume().catch(() => {});
  talk.ctx = ctx;
  talkState("Opening the microphone…");
  try {
    talk.micAsks++;
    const stream = await navigator.mediaDevices.getUserMedia({audio:
      {echoCancellation: true, noiseSuppression: true, autoGainControl: true, channelCount: 1}});
    talk.stream = stream;
    talkNoteEnv(ctx, stream, route);
    talk.bargeWhy = talkBargeWanted() ? talkBargeBlocked((talk.env || {}).mic) : "";
    talk.barge = talkBargeWanted() && !talk.bargeWhy;
    // A new call has a new clock, starting at 0: what an earlier call played
    // (its times on the old clock) would read as sounding now, and real
    // speech that shares its words be dropped as an echo (talkSpoken).
    talk.heardUntil = -Infinity; talk.floorUntil = -Infinity; talk.bleed = [];
    talk.spokenLog = []; talk.playStart = 0;
    // A new call starts listening: unmuted, nothing held.
    talk.micOff = false; talk.held = null; talk.autoMuteAt = null;
    await ctx.audioWorklet.addModule(URL.createObjectURL(new Blob([TALK_WORKLET], {type: "text/javascript"})));
    if (talk.ctx !== ctx) { stream.getTracks().forEach(t => t.stop()); return; }   // ended meanwhile
    const frame = Math.round(ctx.sampleRate * TALK_FRAME_MS / 1000);
    const node = new AudioWorkletNode(ctx, "silkworm-tap", {processorOptions: {frame}});
    ctx.createMediaStreamSource(stream).connect(node);
    talk.node = node;
    talk.vad = makeVad(frame / ctx.sampleRate * 1000, talkVadOpts());
    node.port.onmessage = ({data}) => talkFrame(data);
    talk.inCall = true;
    talkState(talkIdleText());
    if (talk.bargeWhy) talkSay("tkn", `(talking over it is off: ${talk.bargeWhy} on this phone — tap Stop to interrupt)`);
  } catch (e) {
    if (talk.ctx !== ctx) return;                    // ended while it opened: said already
    talkEnd("");
    talkState(e && e.name === "NotAllowedError"
      ? "Microphone blocked: allow it for this site in Settings, then tap Start"
      : "Microphone: " + ((e && e.message) || e), true);
  }
}
function talkEnd(why) {
  talk.inCall = false;
  if (talk.held && talk.held.timer) clearTimeout(talk.held.timer);
  talk.held = null; talk.micOff = false; talk.autoMuteAt = null;
  talk.floorUntil = -Infinity; talk.carry = null; talk.lastUtt = null;
  talk.barge = false;
  talkStopPlayback();
  talkCancel();
  if (talk.node) { try { talk.node.port.onmessage = null; talk.node.disconnect(); } catch (e) { /* gone */ } }
  if (talk.stream) talk.stream.getTracks().forEach(t => t.stop());
  if (talk.ctx && talk.ctx.close) talk.ctx.close().catch(() => {});
  talk.node = null; talk.stream = null; talk.ctx = null; talk.vad = null;
  talk.chain = Promise.resolve();
  if (talk.session !== null && navigator.audioSession) {
    try { navigator.audioSession.type = talk.session; } catch (e) { /* older Safari */ }
  }
  talk.session = null;
  talkState(why === undefined ? "Call ended" : why);
}
// What the phone gave the call: its audio session, the mic's settings as
// granted (echo cancellation can be asked for and not given), latencies the
// AudioContext reports, whether this is the home-screen app, and how many
// times this page load asked for the mic (iOS may prompt each time).
function talkNoteEnv(ctx, stream, route) {
  const track = stream && stream.getAudioTracks ? stream.getAudioTracks()[0] : null;
  let got = {};
  try { got = (track && track.getSettings && track.getSettings()) || {}; } catch (e) { got = {}; }
  const pick = {};
  for (const k of ["echoCancellation", "noiseSuppression", "autoGainControl", "sampleRate", "channelCount", "deviceId"])
    if (got[k] !== undefined) pick[k] = k === "deviceId" ? String(got[k]).slice(0, 12) : got[k];
  const standalone = !!(navigator.standalone ||
    (typeof matchMedia === "function" && matchMedia("(display-mode: standalone)").matches));
  talk.env = {route, session: navigator.audioSession ? String(navigator.audioSession.type) : "(none)",
    sampleRate: ctx.sampleRate, baseLatency: ctx.baseLatency, outputLatency: ctx.outputLatency,
    mic: pick, standalone, micAsks: talk.micAsks, ua: String(navigator.userAgent || "").slice(0, 200)};
  if (navigator.permissions && navigator.permissions.query) {
    navigator.permissions.query({name: "microphone"}).then(p => { talk.env.permission = p.state; drawTalkDebug(); })
      .catch(() => {});
  }
  talkPing();
  drawTalkDebug();
}
// The round trip to the dashboard (over Tailscale from the phone): three
// small requests, so first-audio latency can be split into network and mini.
async function talkPing() {
  const got = [];
  for (let i = 0; i < 3; i++) {
    const t = performance.now();
    try { await fetch("/api/build?talkping=" + i, {cache: "no-store"}); } catch (e) { return; }
    got.push(Math.round(performance.now() - t));
  }
  talk.rtt = got;
  drawTalkDebug();
}
// --- Talk's debug overlay: for tuning on the phone (docs/talk-phone-checklist.md) ---
const TALK_TUNE_LABEL = {
  on: ["Start loudness", 0.001], off: ["Pause quietness", 0.001], startFrames: ["Loud 20 ms frames to start", 1],
  preRollMs: ["Kept from before (ms)", 50], endMs: ["Quiet that ends it (ms)", 50],
  speakingBoost: ["× louder while it speaks", 0.1],
  tailMs: ["Deaf after it speaks (ms)", 50], bargeMargin: ["Talk-over: × its own bleed", 0.1],
  holdMs: ["Wait for more after you pause (ms)", 50],
};
// The meter's scale: RMS 0.001 at the left, 0.3 at the right, logarithmic,
// as loudness is heard.
function talkMeterPct(rms) {
  const lo = Math.log10(0.001), hi = Math.log10(0.3);
  const v = (Math.log10(Math.max(rms, 0.0001)) - lo) / (hi - lo);
  return Math.round(Math.max(0, Math.min(1, v)) * 1000) / 10;
}
function talkDebugToggle(on) {
  talk.debug = on === undefined ? !talk.debug : !!on;
  talkStore("talkDebug", talk.debug ? "1" : "0");
  const el = document.getElementById("tkdebug"), btn = document.getElementById("tkdbg");
  if (btn) { btn.classList.toggle("on", talk.debug); btn.setAttribute("aria-pressed", String(talk.debug)); }
  if (!el) return;
  el.hidden = !talk.debug;
  if (talk.debug) talkDebugBuild();
}
// Built once when it opens: the sliders aren't redrawn while a finger is on one.
function talkDebugBuild() {
  const el = document.getElementById("tkdebug");
  if (!el) return;
  const o = talkVadOpts();
  const sliders = Object.entries(TALK_TUNE).map(([k, [lo, hi]]) =>
    `<label>${esc(TALK_TUNE_LABEL[k][0])}<span id="tkv-${k}">${esc(String(o[k]))}</span>` +
    `<input type="range" id="tks-${k}" min="${lo}" max="${hi}" step="${TALK_TUNE_LABEL[k][1]}" value="${o[k]}" ` +
    `oninput="talkTune('${k}', this.value)"></label>`).join("");
  const route = talkRoute();
  setHTML(el, `<h4>Mic level</h4><div class="tkmeter" id="tkmeter"><i id="tkmeterbar"></i>` +
    `<b class="off" id="tkmoff"></b><b id="tkmon"></b><b class="boost" id="tkmboost"></b></div>` +
    `<div id="tkmeterval">—</div>` +
    `<div id="tkdbinfo"></div>` +
    `<details id="tktune"${talk.tuneOpen ? " open" : ""} ontoggle="talk.tuneOpen = this.open">` +
    `<summary>Thresholds and sound route (kept on this phone)</summary>` +
    `<label class="tkchk"><span>Interrupt by talking over it (needs echo cancellation; from the next Start)</span>` +
    `<input type="checkbox" id="tkbarge"${talkBargeWanted() ? " checked" : ""} onchange="talkSetBarge(this.checked)"></label>` +
    sliders +
    `<div class="tkdrow"><button onclick="talkTuneReset()">Reset thresholds</button>` +
    `<select id="tkroute" onchange="talkSetRoute(this.value)" aria-label="audio route">` +
    TALK_ROUTES.map(r => `<option value="${r}"${r === route ? " selected" : ""}>${r}</option>`).join("") +
    `</select></div></details>` +
    `<div class="tkdrow"><button onclick="talkReportSend()">Send report to the mini</button>` +
    `<button onclick="talkReportCopy()">Copy report</button></div>`);
  drawTalkMeter();
  drawTalkDebug();
}
function talkTune(k, v) {
  const t = talkTuned(talkStore("talkVad"));
  t[k] = Number(v);
  const clean = talkTuned(t);
  talkStore("talkVad", JSON.stringify(clean));
  if (talk.vad) talk.vad.set(talkVadOpts());
  const o = talkVadOpts();
  for (const key of Object.keys(TALK_TUNE)) {
    const lab = document.getElementById("tkv-" + key);
    if (lab) lab.textContent = String(o[key]);
  }
  drawTalkMeter();
}
function talkTuneReset() {
  talkStore("talkVad", "{}");
  if (talk.vad) talk.vad.set(talkVadOpts());
  if (talk.debug) talkDebugBuild();
}
function talkSetBarge(on) {
  talkStore("talkBargeIn", on ? "1" : "0");
  toast(talk.inCall ? "Talking over it: changes on the next Start" : on ? "Talking over it: on" : "Talking over it: off (tap Stop)");
}
function talkSetRoute(r) {
  if (!TALK_ROUTES.includes(r)) return;
  talkStore("talkRoute", r);
  toast(talk.inCall ? "Sound route changes on the next Start" : "Sound route: " + r);
}
function drawTalkMeter() {
  if (!talk.debug) return;
  const o = talk.vad ? talk.vad.opts : talkVadOpts(), level = talk.vad ? talk.vad.level : 0;
  const speaking = talkSpeaking(), muted = !talk.barge && talkMuted();
  const need = talk.vad && talk.inCall ? talk.vad.need : o.on;
  const bar = document.getElementById("tkmeterbar");
  if (bar) { bar.style.width = talkMeterPct(level) + "%"; bar.classList.toggle("hot", level > need); }
  const boost = talk.barge && Number.isFinite(need) && speaking ? need : o.on * o.speakingBoost;
  for (const [id, v] of [["tkmoff", o.off], ["tkmon", o.on], ["tkmboost", boost]]) {
    const m = document.getElementById(id);
    if (m) m.style.left = talkMeterPct(v) + "%";
  }
  const val = document.getElementById("tkmeterval");
  if (val) val.textContent = talk.inCall && talkHoldMode() ? (talk.held ? "hold to talk: hearing you (held)" : "hold to talk: not listening (not held)")
    : talk.inCall && talk.micOff ? "muted by you: not listening" : `level ${level.toFixed(4)} · ` +
    (muted ? (speaking ? "not listening: it's speaking" : "not listening: just after it spoke")
      : `start above ${Number.isFinite(need) ? need.toFixed(4) : "— (measuring its own sound)"}` + (speaking ? " (it's speaking)" : "")) +
    (talk.vad && talk.vad.talking ? " · hearing you" : "");
}
// ms, or a dash for a stage that never came.
function talkMs(v) { return typeof v === "number" ? Math.round(v) + " ms" : "—"; }
function drawTalkDebug() {
  if (!talk.debug) return;
  const el = document.getElementById("tkdbinfo");
  if (!el) return;
  const e = talk.env || {}, c = talk.counts, mic = e.mic || {};
  const rows = [
    ["home-screen app", e.standalone === undefined ? "—" : e.standalone ? "yes" : "no (Safari)"],
    ["mic asked this launch", String(talk.micAsks) + (e.permission ? " · permission " + e.permission : "")],
    ["echo cancellation given", mic.echoCancellation === undefined ? "—" : String(mic.echoCancellation)],
    ["noise suppression given", mic.noiseSuppression === undefined ? "—" : String(mic.noiseSuppression)],
    ["sound route asked / now", (e.route || talkRoute()) + " / " + (e.session || "—")],
    ["sample rate", e.sampleRate ? e.sampleRate + " Hz" : "—"],
    ["output latency", typeof e.outputLatency === "number" ? Math.round(e.outputLatency * 1000) + " ms" : "—"],
    ["round trip to the mini", talk.rtt.length ? talk.rtt.join(", ") + " ms" : "—"],
    ["utterances sent", String(c.utterances)],
    ["heard nothing (false starts)", String(c.heardNothing)],
    ["starts while it spoke", String(c.startsWhileSpeaking)],
    ["talked over it", String(c.bargeIns)],
    ["interrupt by", talk.barge ? "voice or Stop" : talk.bargeWhy ? "Stop (voice off: " + talk.bargeWhy + ")" : "Stop (voice off)"],
    ["stopped by tap", String(c.stops)],
    ["heard while it spoke (dropped)", String(c.heardWhileSpeaking)],
    ["went on after a pause (ack skipped)", String(c.wentOn || 0)],
    ["listening mode", talkMode() === "hold" ? "hold to talk" : "just talk" + (talkAutoMuteWanted() ? " (mute after each)" : "")],
    ["muted by you / after a message", `${c.mutes || 0} / ${c.autoMutes || 0}`],
    ["held to talk (too short)", `${c.holds || 0} (${c.holdsTooShort || 0})`],
    ["its own voice, dropped by the mini", String(c.echoes)],
    ["mic level while it spoke (median / p90 / max)", (b => b ? `${b.median} / ${b.p90} / ${b.max}` : "—")(talkBleedStats())],
  ];
  let last = "";
  const r = talk.recs[talk.recs.length - 1];
  if (r) {
    const a = r.arrived || {}, sv = r.server || {};
    const t = [
      ["you spoke for", talkMs(r.utterMs)], ["then quiet (end of speech)", talkMs(r.endMs)],
      ["upload + dashboard", talkMs(r.sendMs)], ["turn named", talkMs(a.start)],
      ["words heard back", talkMs(a.stt)], ["ack line", talkMs(a.ack)],
      ["first sentence line", talkMs(a.sentence)], ["you heard the ack", talkMs(r.heardAfterMs)],
      ["you heard the reply", talkMs(r.replyHeardMs)],
      ["done", talkMs(a.done)],
      ["mini: speech to text", talkMs(sv.stt_done)], ["mini: ack sent", talkMs(sv.ack_sent)],
      ["mini: first reply audio", talkMs(sv.first_sentence_audio)], ["mini: total", talkMs(sv.total)],
    ];
    last = `<h4>Last turn (${esc(r.outcome)}${r.startedSpeaking ? ", began while it spoke" : ""})` +
      ` — ms after it was sent, which is that quiet after you stopped</h4><table>` +
      t.map(([k, v]) => `<tr><td>${esc(k)}</td><td>${esc(v)}</td></tr>`).join("") + `</table>` +
      `<h4>Heard</h4><div>${esc(r.heard || "(nothing)")}</div>`;
  }
  setHTML(el, (last || `<h4>Last turn</h4><div>— (say something)</div>`) + `<h4>This phone</h4><table>` +
    rows.map(([k, v]) => `<tr><td>${esc(k)}</td><td>${esc(v)}</td></tr>`).join("") + `</table>`);
}
// Everything the overlay knows, for the owner to send back.
function talkReport() {
  return {v: 1, at: new Date().toISOString(), build: typeof PAGE_BUILD === "string" ? PAGE_BUILD : "",
    thread: talk.key, thresholds: talkVadOpts(), route: talkRoute(), env: talk.env, rtt: talk.rtt,
    bargeIn: {wanted: talkBargeWanted(), on: talk.barge, blocked: talk.bargeWhy},
    listening: {mode: talkMode(), autoMute: talkAutoMuteWanted()},
    bleed: talkBleedStats(), counts: Object.assign({}, talk.counts), turns: talk.recs.slice()};
}
async function talkReportSend() {
  try {
    const r = await fetch("/api/talk-report", {method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({report: talkReport()})});
    const j = r.ok ? await r.json() : {ok: false, error: "the dashboard answered " + r.status};
    if (j.ok) {
      // Sent: the next report holds only what comes after, so the mini's
      // sums don't count a turn twice.
      const n = talk.recs.length;
      talk.recs = []; talk.counts = talkNewCounts(); talk.bleed = [];
      drawTalkDebug();
      toast("Report saved on the mini (" + n + " turns); counting starts again");
    } else toast("Not saved: " + (j.error || "?"));
  } catch (e) { toast("Not saved: " + e.message); }
}
function talkReportCopy() {
  const text = JSON.stringify(talkReport(), null, 1);
  if (navigator.clipboard && navigator.clipboard.writeText)
    navigator.clipboard.writeText(text).then(() => toast("Report copied"), () => toast("Couldn't copy"));
  else toast("This browser can't copy here");
}
function talkToggle() {
  if (talk.inCall || talk.ctx) talkEnd("Call ended");
  else talkStart();
}
// iOS stops a home-screen app's microphone when it goes to the background:
// end the call, and say so, rather than seem to listen to nothing. A call
// still opening (the mic asked for, not yet granted) ends too, or it would
// go live in the background.
document.addEventListener("visibilitychange", () => {
  if (document.hidden && (talk.inCall || talk.ctx)) { talkEnd(TALK_HIDDEN_NOTE); talkSay("tkn", "Call ended when the dashboard left the screen."); }
});
// A line the harness wrote: its mark, what it was, the time; it opens onto
// the raw text it stands for.
const EVENT_MARK = {ok: "✓", bad: "!", info: "•", wake: "⏱", resume: "↻"};
function eventHtml(it) {
  const e = it.event || {};
  const st = EVENT_MARK[e.status] ? e.status : "info";
  const sum = e.summary ? ` · <span class="evwhat">${esc(e.kind === "notify" ? "“" + e.summary + "”" : e.summary)}</span>` : "";
  return `<details class="cev ${st}"><summary><span class="evmark" aria-hidden="true">${EVENT_MARK[st]}</span>` +
    `<span class="evtext"><span class="evlabel">${esc(e.label || "")}</span>${sum}</span>` +
    `<span class="evtime">${esc(chatTime(it.ts))}</span></summary><pre class="evraw">${esc(e.raw || "")}</pre></details>`;
}
function chatHtml(it) {
  if (it.kind === "event") return eventHtml(it);
  if (it.kind === "bubble") {
    const when = esc(chatTime(it.ts));
    const meta = it.usage
      ? `<details class="cstat"><summary>${when} · ⓘ</summary>${usageLine(it)}</details>`
      : `<span>${when}</span>`;
    // A message you sent while a turn was running, which that turn took.
    const mid = it.midturn ? `<span class="cmid">${MIDTURN_LABEL} · </span>` : "";
    return `<div class="cmsg ${it.role}${it.midturn ? " midturn" : ""}">${it.text.trim() ? `<div class="bubble">${md(it.text)}</div>` : ""}` +
           attachRow(it.files) + `<div class="cmeta">${mid}${meta}</div></div>`;
  }
  return `<button class="ctl">${toolsLineHtml(it, false)}</button>`;
}
// A turn's line is three elements made once -- the line, and the detail it
// unfolds onto -- so a call streaming in rewrites only the line's words (and
// the chain, if open): nothing else in the thread is touched, and the line
// keeps its focus.
function toolsEl() {
  const div = document.createElement("div");
  const btn = document.createElement("button"), body = document.createElement("div"),
        detail = document.createElement("div");
  btn.className = "ctl"; btn.type = "button";
  body.className = "cbody"; detail.className = "cdetail";
  body.appendChild(detail); div.appendChild(btn); div.appendChild(body);
  div._ctl = btn; div._detail = detail;
  return div;
}
function drawTools(div, it, live) {
  const open = chatOpen.has(it.id);
  div._ctl.onclick = () => toggleTools(it.id);
  setHTML(div._ctl, toolsLineHtml(it, live, open));
  if (div._ctl.setAttribute) div._ctl.setAttribute("aria-expanded", String(open));
  setHTML(div._detail, open ? chainHtml(it, live) : "");
  div.classList.toggle("open", chatShown.has(it.id));
  div.classList.toggle("live", !!live);
}
// chatOpen: tools lines whose detail is drawn. chatShown: those unfolded --
// the line's element wears .open. Opening draws the detail folded, then
// unfolds it a frame later so the height animates; closing folds it, then
// drops the detail once folded.
const chatOpen = new Set(), chatShown = new Set();
// One element per item, as the session list does: an item is rewritten only
// when its own markup changed, so an open detail stays open as the thread
// grows and a long thread is not redrawn every few seconds. The element is
// the item's for good, so the classes on it (open, enter) survive rewrites
// of what is inside -- nothing replays as a reply streams in. An item that
// arrives after the thread was first drawn rises in (.enter).
const chatEls = new Map();
// The turn's line is live while the thread's turn runs and nothing the
// owner said has come after it -- and only a line of that turn: the running
// turn's message (its ref, a Slack ts) was posted before any of its calls,
// so a line begun before it is the last turn's, its prompt not read yet.
function liveLine(items, live) {
  if (!live || !live.running) return null;
  const now = (live.turns || []).find(t => t.state === "running");
  const since = now && parseFloat(now.ref) > 0 ? parseFloat(now.ref) * 1000 - 2000 : -Infinity;
  for (let i = items.length - 1; i >= 0; i--) {
    if (items[i].kind === "tools") return items[i].t0 >= since || isNaN(items[i].t0) ? items[i].id : null;
    if (items[i].role === "user") return null;
    // A wake-up or a resume starts a turn of its own, as the owner's words
    // do; a job's notification does not (it lands inside a turn).
    if (items[i].kind === "event" && items[i].event && items[i].event.kind !== "notify") return null;
  }
  return null;
}
let chatItemsNow = [];
// `start`: the number of the first message held (a long thread is read from
// its newest turns back, CHAT_PAGE messages at a time). While earlier ones
// are still to load, a note or a file from before the first held message is
// left for when they are: placed now, it would sit on the wrong message.
function drawChat(msgs, messages, sessionId, files, notes, start, earlier) {
  start = start || 0;
  const items = chatItems(messages, start);
  chatItemsNow = items;
  const from = start > 0 && messages.length ? Date.parse(messages[0].ts || "") : NaN;
  const held = t => !(t * 1000 < from);
  placeFiles(items, from >= 0 ? (files || []).filter(f => held(f.ts || 0)) : files);
  placeNotes(items, from >= 0 ? (notes || []).filter(n => held(n.at || 0)) : notes);
  if (!items.length) {
    chatEls.clear();
    msgs.innerHTML = sessionId ? "" : `<div class="empty">No messages yet — say something below.</div>`;
    return;
  }
  const liveId = liveLine(items, typeof tview !== "undefined" && tview ? tview.live : null);
  const want = new Set(items.map(x => x.id));
  for (const [k, div] of chatEls) if (!want.has(k)) { div.remove(); chatEls.delete(k); }
  if (msgs.querySelector && msgs.querySelector(".empty")) msgs.innerHTML = "";
  // New messages rise in; earlier history put above (`earlier`) does not.
  const animate = chatEls.size > 0 && !earlier && !reducedMotion();
  const divs = items.map(it => {
    let div = chatEls.get(it.id);
    if (!div) {
      div = it.kind === "tools" ? toolsEl() : document.createElement("div");
      div.classList.add("citem");
      div.classList.add(it.kind === "tools" ? "ctools" : it.kind === "event" ? "cevent" : "cbubble");
      if (animate) {
        div.classList.add("enter");
        div.addEventListener("animationend", e => {
          if (e.target === div) div.classList.remove("enter");
        });
      }
      chatEls.set(it.id, div);
    }
    if (it.kind === "tools") drawTools(div, it, it.id === liveId);
    else setHTML(div, chatHtml(it));
    return div;
  });
  // Only what is new is appended, and earlier history put before what is
  // there: moving an element takes it out of the page and back, which drops
  // a selection or focus inside it.
  const now = [...(msgs.children || [])];
  let k = 0;
  while (k < now.length && k < divs.length && now[k] === divs[k]) k++;
  const p = now.length ? divs.indexOf(now[0]) : -1;
  if (k === now.length) for (const d of divs.slice(k)) msgs.appendChild(d);
  else if (p > 0 && now.every((d, i) => divs[p + i] === d) && msgs.insertBefore) {
    for (const d of divs.slice(0, p)) msgs.insertBefore(d, now[0]);
    for (const d of divs.slice(p + now.length)) msgs.appendChild(d);
  }
  else for (const d of divs) msgs.appendChild(d);   // reordered: rare (a reset)
  drawEarlier();
}
function redrawChat() {
  if (active && tview.key === active.key)
    drawChat(document.getElementById("tmsgs"), tview.msgs || [], tview.sid, tview.files, tview.notes, tview.start);
}
function toggleTools(id) {
  const div = () => chatEls.get(id);
  if (chatOpen.has(id)) {
    // Folded first; the detail itself is dropped once the fold has run.
    chatShown.delete(id);
    chatOpen.delete(id);
    if (div()) { div().classList.remove("open"); if (div()._ctl.setAttribute) div()._ctl.setAttribute("aria-expanded", "false"); }
    afterFold(() => { if (!chatOpen.has(id)) redrawChat(); });
    return;
  }
  // Opened, it is being read: the next poll must not scroll it away, nor
  // the line move as it unfolds.
  pinned = false;
  noteAnchor();
  chatOpen.add(id);
  redrawChat();                                     // drawn, still folded
  nextFrame(() => {
    if (!chatOpen.has(id)) return;
    chatShown.add(id);
    if (div()) div().classList.add("open");
  });
}
// A call in the chain opens onto its input and output, and closes again.
function toggleCall(id, i) {
  const k = `${id}/${i}`;
  if (callOpen.has(k)) callOpen.delete(k); else callOpen.add(k);
  pinned = false;
  noteAnchor();
  redrawChat();
  holdAnchor();
  const row = typeof document.querySelector === "function" &&
              document.querySelector(`.crow[data-k="${k}"]`);
  if (row && row.focus) row.focus();
}

// --- the thread's files: the drawer, and the viewer ---
// Newest first: its images as a grid, its other files as a list.
function drawerHtml(files) {
  const all = (files || []).slice().sort((a, b) => (b.ts || 0) - (a.ts || 0));
  if (!all.length) return `<div class="empty">No files in this thread.</div>`;
  const imgs = all.filter(f => isImage(f) && f.exists), vids = all.filter(f => isVideo(f) && f.exists);
  const rest = all.filter(f => !((isImage(f) || isVideo(f)) && f.exists));
  let h = "";
  if (imgs.length) h += `<h3>Images <span class="dn">${imgs.length}</span></h3><div class="dgrid">${
    imgs.map(f => mediaTile(f)).join("")}</div>`;
  if (vids.length) h += `<h3>Videos <span class="dn">${vids.length}</span></h3><div class="dgrid">${
    vids.map(f => mediaTile(f)).join("")}</div>`;
  if (rest.length) h += `<h3>Files <span class="dn">${rest.length}</span></h3><ul class="dlist">${
    rest.map(f => `<li>${attachHtml(f)}<span class="dwhen">${f.direction === "in" ? "you" : "Claude"}${
      f.ts ? " · " + esc(chatTime(new Date(f.ts * 1000).toISOString())) : ""}</span></li>`).join("")}</ul>`;
  return h;
}
function threadFiles() { return (active && tview.key === active.key && tview.files) || []; }
function drawerIsOpen() {
  const d = document.getElementById("attdrawer");
  return !!(d && d.classList.contains("open"));
}
function drawDrawer() {
  const files = threadFiles();
  setHTML(document.getElementById("drawertitle"), `📎 Attachments (${files.length})`);
  setHTML(document.getElementById("drawerbody"), drawerHtml(files));
}
function openDrawer() {
  drawDrawer();
  const d = document.getElementById("attdrawer");
  d.classList.add("open");
  if (d.setAttribute) d.setAttribute("aria-hidden", "false");
}
function closeDrawer() {
  const d = document.getElementById("attdrawer");
  if (!d) return;
  d.classList.remove("open");
  if (d.setAttribute) d.setAttribute("aria-hidden", "true");
}
// The viewer: one image or video at the screen's size, the rest of its
// thread's (or its task page's) media a swipe or an arrow key away. An image
// zooms (pinch, double-tap, double-click); a video plays in the browser's own
// player, its controls and scrubbing its own. It opens on a history entry of
// its own, so the back gesture closes it and stays in the thread; a swipe
// down, Esc or ✕ close it the same way.
let viewing = "", viewCtx = "thread", taskMedia = [], taskFiles = [], popSkip = 0, lastTouchAt = 0;
let zoom = {s: 1, x: 0, y: 0}, gest = null, lastTap = 0;
// What the viewer steps through, oldest first (the order the chat reads).
function mediaList(ctx) {
  const all = ctx === "task" ? taskMedia : threadFiles();
  return (all || []).filter(isMedia).slice().sort((a, b) => (a.ts || 0) - (b.ts || 0));
}
function viewedFile() {
  const list = mediaList(viewCtx);
  return list.find(f => f.path === viewing) ||
    (viewing ? {path: viewing, name: viewing.split("/").pop(), exists: true} : null);
}
function viewerVideo() {
  const st = document.getElementById("mviewstage");
  return st && st.querySelector ? st.querySelector("video") : null;
}
function viewerImage() {
  const st = document.getElementById("mviewstage");
  return st && st.querySelector ? st.querySelector("img") : null;
}
// A video stepped away from or closed stops, and lets go of its download.
function stopViewerVideo() {
  const v = viewerVideo();
  if (!v) return;
  try { if (v.pause) v.pause(); v.removeAttribute("src"); if (v.load) v.load(); } catch (e) { /* gone already */ }
}
function openMedia(path, ctx, play) {
  if (!path) return;
  const v = document.getElementById("mview");
  if (!v) return;
  const wasOpen = viewerIsOpen();
  // Off the tile it was opened from: Space or Enter would open it again.
  if (!wasOpen && document.activeElement && document.activeElement.blur) document.activeElement.blur();
  viewCtx = ctx === "task" ? "task" : "thread";
  const list = mediaList(viewCtx);
  const f = list.find(x => x.path === path) || {path, name: String(path).split("/").pop(), exists: true};
  stopViewerVideo();
  viewing = f.path;
  resetZoom();
  const st = document.getElementById("mviewstage");
  st.textContent = "";
  if (st.style) st.style.transform = "";
  const src = "/download?inline=1&path=" + encodeURIComponent(f.path);
  if (isVideo(f)) {
    const el = document.createElement("video");
    el.setAttribute("controls", "");
    el.setAttribute("playsinline", "");
    el.setAttribute("preload", "metadata");
    el.setAttribute("poster", fileLink(f, true));
    el.setAttribute("src", src + "#t=0.1");
    el.setAttribute("title", f.name);
    el.className = "mvid";
    st.appendChild(el);
    // A tap on its tile is a gesture: it may play straight away (and if the
    // browser says no, its own ▶ is there).
    if (play && el.play) { try { const p = el.play(); if (p && p.catch) p.catch(() => {}); } catch (e) { /* its own ▶ */ } }
  } else {
    const el = document.createElement("img");
    el.setAttribute("src", src);
    el.setAttribute("alt", f.name);
    el.setAttribute("draggable", "false");
    el.className = "mimg";
    st.appendChild(el);
  }
  const i = list.findIndex(x => x.path === f.path);
  setHTML(document.getElementById("mviewname"), esc(f.name) + (list.length > 1 && i >= 0
    ? ` <span class="dn">· ${i + 1} of ${list.length}</span>` : "") + (f.size ? ` <span class="dn">· ${fmtSize(f.size)}</span>` : ""));
  const dl = document.getElementById("mviewdl");
  dl.href = fileLink(f);
  if (dl.setAttribute) dl.setAttribute("download", f.name);
  const sh = document.getElementById("mviewshare");
  if (sh && sh.style) sh.style.display = typeof navigator !== "undefined" && navigator.share ? "" : "none";
  for (const id of ["mviewprev", "mviewnext"]) {
    const b = document.getElementById(id);
    if (b && b.style) b.style.display = list.length > 1 ? "" : "none";
  }
  v.classList.add("open");
  if (v.setAttribute) v.setAttribute("aria-hidden", "false");
  // Its own history entry, once: stepping to the next one replaces nothing.
  if (!wasOpen && window.history && history.pushState && !(history.state && history.state.media))
    history.pushState(Object.assign({}, history.state || {}, {media: true}), "");
}
function stepMedia(by) {
  const list = mediaList(viewCtx);
  const i = list.findIndex(f => f.path === viewing);
  if (i < 0 || list.length < 2) return;
  openMedia(list[(i + by + list.length) % list.length].path, viewCtx);
}
function viewerIsOpen() {
  const v = document.getElementById("mview");
  return !!(v && v.classList.contains("open"));
}
// `fromBack`: the back gesture closed it -- its entry is gone already.
// Otherwise its entry is taken back off history (and that back is not the
// thread's: the popstate it fires is skipped).
function closeViewer(fromBack) {
  const v = document.getElementById("mview");
  if (!v) return;
  const was = viewerIsOpen();
  stopViewerVideo();
  v.classList.remove("open");
  if (v.setAttribute) v.setAttribute("aria-hidden", "true");
  const st = document.getElementById("mviewstage");
  if (st) { st.textContent = ""; if (st.style) st.style.transform = ""; }
  viewing = "";
  resetZoom();
  if (was && !fromBack && window.history && history.state && history.state.media && history.back) {
    popSkip++;
    history.back();
  }
}
// The page's back gesture, as the viewer sees it: true when it was the
// viewer's to handle (closed, or the viewer's own close going back).
function viewerOnBack() {
  if (popSkip > 0) { popSkip--; return true; }
  if (viewerIsOpen()) { closeViewer(true); return true; }
  // Forward onto a closed viewer's entry, or back from it onto the thread's
  // own: neither is a way out of the thread.
  const st = window.history && history.state;
  return !!(st && (st.media || (st.reading && document.body && document.body.classList.contains("reading"))));
}
async function shareMedia() {
  const f = viewedFile();
  if (!f || typeof navigator === "undefined" || !navigator.share) return;
  const url = new URL(fileLink(f), location.href).href;
  try {
    // An image goes as itself where it can (a few MB at most); a video, as a link.
    if (isImage(f) && navigator.canShare && typeof File === "function" && (f.size || 0) <= 25 * 1048576) {
      const r = await fetch("/download?inline=1&path=" + encodeURIComponent(f.path));
      const blob = await r.blob();
      const file = new File([blob], f.name, {type: blob.type || "image/png"});
      if (navigator.canShare({files: [file]})) { await navigator.share({files: [file], title: f.name}); return; }
    }
    await navigator.share({title: f.name, url});
  } catch (e) {
    if (e && e.name === "AbortError") return;
    try { await navigator.share({title: f.name, url}); } catch (e2) { /* dismissed */ }
  }
}
// --- zoom: an image only ---
function applyZoom() {
  const img = viewerImage();
  if (!img || !img.style) return;
  img.style.transform = zoom.s > 1 ? `translate(${zoom.x}px, ${zoom.y}px) scale(${zoom.s})` : "";
  const v = document.getElementById("mview");
  if (v && v.classList) v.classList.toggle("zoomed", zoom.s > 1);
}
function resetZoom() { zoom = {s: 1, x: 0, y: 0}; applyZoom(); }
// Double-tap (or double-click) at a point: in to 2.5×, centred there; again, out.
function toggleZoom(cx, cy) {
  const img = viewerImage();
  if (!img) return;
  if (zoom.s > 1) return resetZoom();
  const r = img.getBoundingClientRect ? img.getBoundingClientRect() : {left: 0, top: 0, width: 0, height: 0};
  const s = 2.5, ox = r.left + r.width / 2, oy = r.top + r.height / 2;
  zoom = {s, x: (ox - cx) * (s - 1), y: (oy - cy) * (s - 1)};
  applyZoom();
}
function touchDist(t) { return Math.hypot(t[0].clientX - t[1].clientX, t[0].clientY - t[1].clientY); }
// A touch on the video's own control bar (its lowest strip) scrubs or
// plays: it is the player's, not a swipe.
function onVideoControls(e) {
  const v = viewerVideo();
  if (!v || !e.target || (e.target !== v && !(v.contains && v.contains(e.target)))) return false;
  const r = v.getBoundingClientRect(), y = e.touches[0].clientY;
  return y > r.top + r.height - 72;
}
function mviewTouchStart(e) {
  lastTouchAt = Date.now();
  if (!viewerIsOpen() || !e.touches) return;
  if (e.touches.length === 2 && viewerImage()) {
    gest = {pinch: true, d0: touchDist(e.touches) || 1, s0: zoom.s};
    return;
  }
  if (e.touches.length !== 1 || onVideoControls(e)) { gest = null; return; }
  const t = e.touches[0];
  gest = {x0: t.clientX, y0: t.clientY, dx: 0, dy: 0, zx: zoom.x, zy: zoom.y};
}
function mviewTouchMove(e) {
  if (!gest || !e.touches) return;
  if (gest.pinch) {
    if (e.touches.length === 2) { zoom.s = Math.min(5, Math.max(1, gest.s0 * touchDist(e.touches) / gest.d0)); applyZoom(); }
    return;
  }
  const t = e.touches[0];
  gest.dx = t.clientX - gest.x0; gest.dy = t.clientY - gest.y0;
  if (zoom.s > 1) { zoom.x = gest.zx + gest.dx; zoom.y = gest.zy + gest.dy; applyZoom(); return; }
  // Following the finger: across to step, down to close.
  const st = document.getElementById("mviewstage");
  if (st && st.style) st.style.transform = Math.abs(gest.dx) > Math.abs(gest.dy)
    ? `translateX(${gest.dx}px)` : gest.dy > 0 ? `translateY(${gest.dy}px)` : "";
}
function mviewTouchEnd() {
  const g = gest; gest = null;
  if (!g) return;
  if (g.pinch) { if (zoom.s < 1.05) resetZoom(); return; }
  const st = document.getElementById("mviewstage");
  if (st && st.style) st.style.transform = "";
  const ax = Math.abs(g.dx), ay = Math.abs(g.dy);
  // A tap: a second within a third of a second, on an image, zooms (in or out).
  if (ax < 10 && ay < 10) {
    const t = Date.now();
    if (viewerImage() && t - lastTap < 320) { lastTap = 0; toggleZoom(g.x0, g.y0); } else lastTap = t;
    return;
  }
  lastTap = 0;
  if (zoom.s > 1) return;               // zoomed, a drag was a pan
  if (ax > 60 && ax > ay * 1.2) return stepMedia(g.dx < 0 ? 1 : -1);
  if (g.dy > 90 && g.dy > ax * 1.2) return closeViewer();
}
(function wireViewer() {
  const v = document.getElementById("mview");
  if (!v || !v.addEventListener) return;
  v.addEventListener("touchstart", mviewTouchStart, {passive: true});
  v.addEventListener("touchmove", mviewTouchMove, {passive: true});
  v.addEventListener("touchend", mviewTouchEnd, {passive: true});
  v.addEventListener("touchcancel", () => { gest = null; resetZoom(); }, {passive: true});
  // A mouse's double-click only: a touch's double tap is handled above, and
  // the dblclick a browser fires after it would zoom straight back out.
  v.addEventListener("dblclick", e => {
    if (Date.now() - lastTouchAt < 1000) return;
    if (e.target && e.target.tagName === "IMG") toggleZoom(e.clientX, e.clientY);
  });
  // A trackpad's pinch (ctrl + wheel), zooming about the middle.
  v.addEventListener("wheel", e => {
    if (!e.ctrlKey || !viewerImage()) return;
    if (e.preventDefault) e.preventDefault();
    zoom.s = Math.min(5, Math.max(1, zoom.s * Math.exp(-e.deltaY / 100)));
    if (zoom.s < 1.02) resetZoom(); else applyZoom();
  }, {passive: false});
  // Dragging a zoomed image with the mouse moves it about.
  let drag = null;
  v.addEventListener("mousedown", e => {
    if (zoom.s > 1 && e.target && e.target.tagName === "IMG") {
      drag = {x: e.clientX - zoom.x, y: e.clientY - zoom.y};
      if (e.preventDefault) e.preventDefault();
    }
  });
  document.addEventListener("mousemove", e => { if (drag) { zoom.x = e.clientX - drag.x; zoom.y = e.clientY - drag.y; applyZoom(); } });
  document.addEventListener("mouseup", () => { drag = null; });
})();
document.addEventListener("keydown", e => {
  // Talk mode is over everything: Escape leaves it, and nothing under it acts.
  if (talkIsOpen() && !fileSheetOpen()) {
    if (e.key === "Escape") {
      closeTalk();
      if (e.preventDefault) e.preventDefault();
    }
    if (e.stopImmediatePropagation) e.stopImmediatePropagation();
    return;
  }
  // Only the sheet's: what is under it (a viewer, a task page) stays open.
  if (fileSheetOpen()) {
    if (e.key === "Escape") {
      closeFileSheet();
      if (e.preventDefault) e.preventDefault();
      if (e.stopImmediatePropagation) e.stopImmediatePropagation();
    }
    return;
  }
  if (viewerIsOpen()) {
    if (e.key === "Escape") closeViewer();
    // In the player, the arrows are its own (a few seconds back or on).
    else if (e.target && e.target.tagName === "VIDEO") return;
    else if (e.key === "ArrowRight") stepMedia(1);
    else if (e.key === "ArrowLeft") stepMedia(-1);
  } else if (e.key === "Escape" && drawerIsOpen()) closeDrawer();
});
// The chat follows the newest message while it is read at the bottom; read
// further up, it stays put and a pill offers the way down.
function scroller() {
  return typeof document.querySelector === "function" ? document.querySelector("main") : null;
}
function atEnd() {
  const m = scroller();
  return !m || m.scrollHeight - m.scrollTop - m.clientHeight < 80;
}
// `smooth`: the pill was tapped, so the way down is shown; following new
// text as it arrives is instant, so nothing lags behind the reply.
function toEnd(smooth) {
  const m = scroller();
  pinned = true;
  gliding = 0;
  if (m && smooth && !reducedMotion() && typeof m.scrollTo === "function") {
    gliding = Date.now();          // the glide's own scroll events are not the reader's
    m.scrollTo({top: m.scrollHeight, behavior: "smooth"});
  }
  else if (m) m.scrollTop = m.scrollHeight;
  showJump(false);
  markSeen();
}
function showJump(on) {
  const p = document.getElementById("jumppill");
  if (p && p.classList && p.classList.toggle) p.classList.toggle("show", !!on);
}
// Whether the reader is following the end: set by their own scrolling (and
// by toEnd), not measured at draw time -- the page can grow between draws
// (the stats above the thread, a redraw from the top), which would read a
// reader still at the end as one who had scrolled up.
let pinned = true, gliding = 0;
// Read further up, where the reader is: the message at the top of what they
// see, and how far below the top of the thread's box it sits. Whatever is
// drawn, opened, loaded or resized, that message is put back there -- the
// browser does not (Safari has no scroll anchoring at all).
let anchor = null;
function noteAnchor() {
  anchor = null;
  const m = scroller(), box = document.getElementById("tmsgs");
  if (!m || !box || typeof m.getBoundingClientRect !== "function") return;
  const kids = [...(box.children || [])].filter(k => typeof k.getBoundingClientRect === "function");
  const top = m.getBoundingClientRect().top;
  // What is shown starts under the phone's sticky header, not at the box's top.
  const head = document.getElementById("chathead");
  const hr = head && typeof head.getBoundingClientRect === "function" ? head.getBoundingClientRect() : null;
  const seen = hr && hr.bottom > top && hr.bottom - hr.top > 0 ? hr.bottom : top;
  // The first message whose bottom is below that (they are in order).
  let lo = 0, hi = kids.length;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (kids[mid].getBoundingClientRect().bottom > seen) hi = mid; else lo = mid + 1;
  }
  // None, or the first is still below: the reader is above the messages (the
  // stats, the thread's details), where nothing needs holding.
  if (lo >= kids.length || (lo === 0 && kids[0].getBoundingClientRect().top > seen)) return;
  anchor = {el: kids[lo], at: kids[lo].getBoundingClientRect().top - top};
}
function holdAnchor() {
  const m = scroller(), a = anchor;
  if (!a || !m || a.el.isConnected === false || typeof m.getBoundingClientRect !== "function") return;
  const moved = a.el.getBoundingClientRect().top - m.getBoundingClientRect().top - a.at;
  if (Math.abs(moved) >= 1) m.scrollTop += moved;
}
// The thread's box or what is in it changed size outside a draw -- the
// keyboard opening or closing, the composer growing a line, an image or a
// font arriving, a line unfolding: a reader following the end is kept at
// it, and one reading further up keeps their place. With no thread open
// there is no end to follow: main holds only the stats (a laptop's panel
// taller than the window loading or redrawing), left where it is read.
let boxHeight = -1;
function reflow() {
  const m = scroller();
  if (!m) return;
  boxHeight = m.clientHeight;
  if (pinned) { if (active && !gliding && m.scrollHeight - m.scrollTop - m.clientHeight > 1) m.scrollTop = m.scrollHeight; }
  else holdAnchor();
}
function onScroll() {
  const m = scroller();
  // The box itself changed height (the keyboard): the scroll is the
  // browser's, not the reader's -- which would read a reader at the end,
  // the keyboard now over the last messages, as one who scrolled up.
  if (m && boxHeight >= 0 && m.clientHeight !== boxHeight) { reflow(); return; }
  if (gliding && Date.now() - gliding < 1000 && !atEnd()) return;
  gliding = 0;
  pinned = atEnd();
  if (pinned) { anchor = null; showJump(false); markSeen(); }
  else noteAnchor();
  // Near the top of what is held, with earlier history still to come: fetch it.
  if (m && m.scrollTop < EARLIER_AT && active && tview.key === active.key && tview.start > 0
      && !(Date.now() - (tview.earlierFailed || 0) < EARLIER_RETRY_MS))
    loadEarlier();
}
// Draws with `fn`, then keeps the reader where they were: at the end if they
// were following it, else where they are (the same message at the same
// height), with the pill if something new arrived.
// A draw inside another's (a transcript read draws the live end too) is the
// outer one's to keep: noting the place again halfway would note where the
// first half of the draw had already moved the reader to.
let keeping = 0;
function keepEnd(fn, force) {
  if (keeping) { fn(); return; }
  const was = pinned || atEnd(), m = scroller(), before = m ? m.scrollHeight : 0;
  if (!was) noteAnchor();
  keeping++;
  try { fn(); } finally { keeping--; }
  const grew = !m || m.scrollHeight !== before;
  // Following: only when the draw changed something -- a draw that changed
  // nothing leaves a reader who opened something near the end where they are.
  if (force || (was && grew)) toEnd();
  else {
    if (!was) holdAnchor();
    if (m && m.scrollHeight > before) showJump(true);
  }
}
// The open thread's own header on a phone, stuck to the top: back to the
// list, its name -- the first line, and a second if it needs one -- and ⋯ for
// what a laptop shows above the transcript; under the name, what it is doing,
// its files, its project and (while a turn runs) Stop. The alerts are not a
// thread's: they are in Needs you.
function chatHead(s, live, nFiles) {
  const turns = (live && live.turns) || [];
  const queued = turns.filter(t => t.state === "queued").length;
  const t = s.turn;
  const running = !!(t || (live && live.running) || s.running);
  const state = t && t.stalled ? `<span class="cst bad">⚠ stalled · silent ${dur(silence(t))}</span>`
    : running ? `<span class="cst run">● running${t ? " " + dur(t.age_s) : ""}</span>`
    : s.updated ? `<span class="cst">${age(s.updated)}</span>` : "";
  return `<button class="cback" onclick="closeSession()" title="back to the list" aria-label="back to the list">‹</button>
    <div class="ctitle"><b class="${s.title ? "" : "untitled"}">${esc(s.title || "untitled")}</b></div>
    <button class="cinfo" onclick="document.body.classList.toggle('threadinfo')" title="thread details: resume, Slack, model, reset" aria-label="thread details">⋯</button>
    <div class="csub">${state}${queued ? `<span class="cst">· ${queued} queued</span>` : ""}${
      nFiles ? `<button class="cattach" onclick="openDrawer()" title="attachments" aria-label="Attachments (${nFiles})">📎 ${nFiles}</button>` : ""}${
      s.project ? projLink(s.project, s.project, "cproj") : ""}<button class="ctalk${
      s.key === operatorHome ? " op" : ""}" onclick="openTalk()" title="talk to it out loud" aria-label="Talk">🎙 Talk</button>${
      running ? `<button class="cstop" onclick="cmdSend('!stop')">■ Stop</button>` : ""}</div>`;
}
function drawChatHead() {
  const el = document.getElementById("chathead");
  if (!el || !active) return;
  setHTML(el, chatHead(active, tview.key === active.key ? tview.live : null, threadFiles().length));
}
function transcriptHead(s) {
  let h = `<div class="toolbar">
    <code id="cmd">${esc(s.resume_cmd)}</code>
    <button class="act" onclick="navigator.clipboard.writeText(document.getElementById('cmd').textContent);toast('Copied')">Copy resume cmd</button>
    ${s.slack_link ? `<button class="ghost" onclick="window.open('${esc(s.slack_link)}')">Open in Slack</button>` : ""}
    ${threadFiles().length ? `<button class="ghost tattach" onclick="openDrawer()">📎 Attachments (${threadFiles().length})</button>` : ""}
    <button class="ghost ttalk" onclick="openTalk()" title="a spoken call with this thread">🎙 Talk</button>
    ${s.running ? `<button class="ghost" onclick="cmdSend('!stop')">■ Stop</button>` : ""}
    ${s.checked_out ? `<button class="ghost" onclick="cmdSend('!takeover')">Take over</button>
                       <button class="ghost" onclick="cmdSend('!back')">Reclaim</button>` : ""}
    <button class="ghost" onclick="const m=prompt('Model alias (opus / sonnet / haiku / fable, or reset):'); if(m) cmdSend('!model '+m)">Model…</button>
    <button class="ghost" onclick="if(confirm('Reset this thread\\'s session?')) cmdSend('!reset')">Reset</button>
  </div>`;
  if (s.turn) {
    const t = s.turn;
    h += `<div class="turnbar${t.stalled ? " bad" : ""}">
      <b>${t.stalled ? `⚠ Turn stalled · silent ${dur(silence(t))} · ${dur(t.age_s)} in`
                   : `⏳ Turn running · ${dur(t.age_s)}`}</b>
      <span>${t.child_alive ? "claude process alive" : "no claude process — cannot finish"}</span>
      ${t.prompt ? `<span class="what">${esc(t.prompt)}</span>` : ""}
      <button class="ghost" onclick="releaseThread()">Release thread</button></div>`;
  }
  h += `<div class="ctx"><span class="lbl">context</span>${
    s.summary ? esc(s.summary) : `<i>No summary yet.</i>`
  }${s.summary_stale ? ` <span class="pill">stale — newer turns since</span>` : ""
  } <button class="ghost u-ml15" title="regenerate summary"
      onclick="resummarize()">↻</button>
     <button class="ghost" title="rename this thread" onclick="retitle()">✎ name</button></div>`;
  if (s.events && s.events.length) {
    h += `<details class="events"><summary class="evsum">${s.events.length} thread event${
      s.events.length === 1 ? "" : "s"}</summary>` +
      s.events.slice().reverse().map(e =>
        `<div class="ev"><span class="k k-${esc(e.kind)}">${esc(e.kind)}</span>
         <span class="t">${age(e.at)}</span>
         <span class="d">${esc(e.detail || "")}</span></div>`).join("") + `</details>`;
  }
  return h;
}
async function loadTranscript(scroll) {
  if (!active) return;
  const s = active;
  // A new thread or a click starts again from the top. Otherwise one read at
  // a time, each from where the last stopped. The read names the thread, not
  // a session: the server answers for whichever session the thread is on now
  // (a reset, or a new thread's first session, included) and says `reset`
  // when that is not the one drawn so far.
  if (scroll) { closeViewer(); showReading(); }
  if (scroll || tview.key !== s.key) {
    tview = {key: s.key, sid: "", cursor: 0, busy: false, error: false, msgs: [], files: [],
             start: 0, total: 0, earlierBusy: false};
    chatOpen.clear(); chatShown.clear(); chatEls.clear(); callOpen.clear();
    // Until the first read lands: the shape of a chat, not an empty screen
    // (that read starts the messages over, so this goes with it).
    const m0 = document.getElementById("tmsgs");
    if (m0) m0.innerHTML = skel("chat", 2);
    drawEarlier();
    closeDrawer(); closeViewer();
  }
  const want = tview, from = want.cursor;
  // One read at a time; a call made meanwhile (a rename, a resummarize) is
  // remembered and run once this one is drawn, so it still shows promptly.
  if (want.busy) { want.again = true; return; }
  want.busy = true;
  let data, files;
  try {
    [data, files] = await Promise.all([
      // From the top -- the first read, or the server starting over (a
      // reset) -- only the newest turns (CHAT_PAGE messages): the rest come
      // as the reader scrolls up to them (loadEarlier).
      (await fetch("/api/session?key=" + encodeURIComponent(s.key) + "&id=" +
                   encodeURIComponent(want.sid || "") + "&from=" + from +
                   "&tail=" + CHAT_PAGE)).json(),
      readJSON("/api/artifacts?key=" + encodeURIComponent(s.key)),
    ]);
  } finally { want.busy = false; }
  if (tview !== want || want.cursor !== from) return;   // superseded meanwhile
  const msgs = document.getElementById("tmsgs");
  // Files first: the header counts them, and the messages carry them.
  const filesChanged = JSON.stringify(files || []) !== JSON.stringify(want.files || []);
  want.files = files || [];
  // The bot's notes (threadnotes.py): drawn among the messages, by their time.
  const notesChanged = JSON.stringify(data.notes || []) !== JSON.stringify(want.notes || []);
  want.notes = data.notes || [];
  keepEnd(() => {
    setHTML(document.getElementById("thead"), transcriptHead(s));
    drawPlanThread();            // the operator's plan, under its own thread
    if (data.error) {
      msgs.innerHTML = `<div class="empty">${esc(data.error)}</div>`;
      chatEls.clear();
      // The messages above were just replaced, so the next read starts over.
      want.error = true;
      want.cursor = 0;
    } else {
      // The first read, another session (reset), or recovering from an error
      // starts the messages over; anything else is only what is new.
      if (from === 0 || data.reset || want.error) {
        msgs.innerHTML = ""; want.msgs = []; chatEls.clear(); chatOpen.clear(); chatShown.clear();
        callOpen.clear();
        want.start = data.start || 0;
        want.earlierBusy = false;
      }
      want.error = false;
      want.msgs = want.msgs.concat(data.messages);
      want.total = want.start + want.msgs.length;
      // Drawn again when what it shows moved: new messages, the files, or
      // the turn starting or ending (a line's spinner, its time).
      const running = !!(data.live && data.live.running);
      if (data.messages.length || !msgs.innerHTML || filesChanged || notesChanged
          || running !== !!want.wasRunning) {
        want.live = data.live || null;
        drawChat(msgs, want.msgs, data.session_id, want.files, want.notes, want.start);
      }
      want.wasRunning = running;
      want.cursor = data.cursor || 0;
      want.live = data.live || null;
      arrived(s.key, want.msgs, (want.live && want.live.turns) || [], data.session_id || "", want.start);
    }
    if (data.session_id !== undefined) want.sid = data.session_id || "";
    want.live = data.live || null;
    drawLive();
    if (drawerIsOpen()) drawDrawer();
    document.getElementById("composer").style.display = "flex";
    drawQuick();
  }, scroll);
  markSeen();
  if (want.again && tview === want) { want.again = false; loadTranscript(false); }
}

// --- earlier history ---
// A long thread opens on its newest turns only -- CHAT_PAGE messages, back to
// where a turn starts (load_transcript's `tail`): the Mondays thread's 9,390
// messages, drawn whole, were 33,000 elements and two and a half seconds to
// first paint on the phone. Scrolled to within EARLIER_AT of the top, or the
// button above the messages pressed, the CHAT_PAGE before them come
// (`before`), and are put above what is there with the reader's place kept.
const CHAT_PAGE = 300;          // TRANSCRIPT_PAGE on the server
const EARLIER_AT = 800;
const EARLIER_RETRY_MS = 5000;  // after a failed read, before scrolling tries again
function drawEarlier() {
  const el = document.getElementById("tearlier");
  if (!el) return;
  const t = typeof tview !== "undefined" ? tview : null;
  const more = !!(t && active && t.key === active.key && t.start > 0);
  setHTML(el, !more ? "" : `<button class="ghost" type="button" onclick="loadEarlier()"${
    t.earlierBusy ? " disabled" : ""}>${t.earlierBusy ? "Loading earlier messages…"
    : `↑ Load earlier messages (${t.start} more)`}</button>`);
}
async function loadEarlier() {
  const want = tview;
  if (!active || want.key !== active.key || !(want.start > 0) || want.earlierBusy) return;
  want.earlierBusy = true;
  drawEarlier();
  const sid = want.sid, before = want.start;
  let data = null;
  try {
    const r = await fetch("/api/session?key=" + encodeURIComponent(want.key) + "&id=" +
                          encodeURIComponent(sid) + "&before=" + before + "&limit=" + CHAT_PAGE);
    data = await r.json();
  } catch (e) { data = null; }
  want.earlierBusy = false;
  // Superseded meanwhile -- another thread, or a reset -- or not read: the
  // button stays, to try again; scrolling tries again only after a while.
  if (tview !== want || want.sid !== sid || want.start !== before) { drawEarlier(); return; }
  if (!data || data.error || !Array.isArray(data.messages) || !(data.start >= 0) || data.start >= before) {
    want.earlierFailed = Date.now();
    drawEarlier();
    return;
  }
  want.earlierFailed = 0;
  const got = data.messages.slice(0, before - data.start);
  const m = scroller(), box = document.getElementById("tmsgs");
  // The reader stays on what they were reading: the page grows above it.
  noteAnchor();
  const a = anchor, h0 = m ? m.scrollHeight : 0, top0 = m ? m.scrollTop : 0;
  want.msgs = got.concat(want.msgs);
  want.start = data.start;
  pinned = false;
  if (box) drawChat(box, want.msgs, want.sid, want.files, want.notes, want.start, true);
  if (a) holdAnchor();
  else if (m) m.scrollTop = top0 + (m.scrollHeight - h0);
}

// --- the live end of the open thread ---
// What was sent from this page and has not yet become transcript, per thread:
// {ref, text, files, kind ("prompt" | "command"), at, replies, finished, seen}.
// `ref` is the message's ts, which /api/send hands back and the bot records as
// the source_ref of the task the message's turn becomes; the thread's live
// state (/thread-state, carried on every transcript read) says what that
// task is doing -- sending, queued behind the turn that holds the thread,
// running, or how it ended. One mechanism: the transcript read above.
const outgoing = new Map();
function sentFor(key) {
  if (!outgoing.has(key)) outgoing.set(key, []);
  return outgoing.get(key);
}
// A message the transcript now holds is no longer drawn as on its way. The
// turn's prompt is the message, sometimes with Slack context before it or a
// note about attachments after, so it is found by what was typed.
//
// Looked for in the whole transcript drawn so far (`messages`, tview.msgs),
// not only in what the latest read added: the line can be read before
// /api/send answers -- a slow send, or one never confirmed -- and a message
// sent and then shown by its transcript must still give way to it, or it is
// drawn twice. Only lines written after it was sent can be it: past the
// transcript's length when it was sent (`it.base`, same session), and not
// more than two minutes (the phone's clock) older than it -- half a minute,
// when where the transcript stood is not known (sent before the thread's
// first read landed, or the thread has since moved to another session). Each
// line is one message's: `claimed` keeps which, so the same words sent twice
// take two. A message whose turn waits in the queue is not written yet.
//
// And it is the turn's prompt that must be the message, not merely hold its
// words: handle_prompt's prompt is [Slack context + "The user now says: "] +
// the text + [an attachment note]. A short reply ("next") is not found in a
// Slack line that happens to contain it.
const claimed = new Map();
function promptIs(said, it) {
  const k = said.lastIndexOf("The user now says: ");
  const body = k >= 0 ? said.slice(k + "The user now says: ".length) : said;
  const t = (it.text || "").trim() || "(see the attached files)";
  return body === t || body.startsWith(t + "\n");
}
function arrived(key, messages, turns, sid, start) {
  start = start || 0;
  const items = sentFor(key);
  // Only a message whose turn has not ended can be arriving now: the same
  // words sent again after a failed turn are the new one.
  const ended = new Set((turns || []).filter(t => !["queued", "running"].includes(t.state))
                                     .map(t => t.ref));
  const live = new Set((turns || []).filter(t => ["queued", "running"].includes(t.state))
                                    .map(t => t.ref));
  const queued = new Set((turns || []).filter(t => t.state === "queued").map(t => t.ref));
  const open = items.filter(i => i.kind === "prompt" && !i.seen &&
                                 !(i.ref && (ended.has(i.ref) || queued.has(i.ref))));
  if (!open.length || !messages || !messages.length) return;
  if (!claimed.has(key)) claimed.set(key, new Set());
  const took = claimed.get(key);
  const known = i => i.sid === (sid || "");
  const baseOf = i => (known(i) ? i.base || 0 : 0);
  // `j` numbers the transcript's messages from its top; the page holds those
  // from `start` on (a long thread is read from its newest turns back).
  const from = Math.min(...open.map(baseOf));
  for (let j = Math.max(start, from); j < start + messages.length; j++) {
    const m = messages[j - start];
    if (!m || m.role !== "user" || took.has(`${sid || ""}#${j}`)) continue;
    const said = m.blocks.filter(b => b.type === "text").map(b => b.text).join("\n");
    if (!said) continue;
    const at = m.ts ? Date.parse(m.ts) : NaN;
    const fits = open.filter(i => !i.seen && j >= baseOf(i) &&
      !(at < i.at - (known(i) ? 120000 : 30000)) && promptIs(said, i));
    // A message whose turn the bot says is under way first; then the oldest.
    const it = fits.find(i => i.ref && live.has(i.ref)) || fits[0];
    if (it) { it.seen = true; it.unconfirmed = false; took.add(`${sid || ""}#${j}`); }
  }
}
// Drop what is done with: a prompt whose turn finished, or which the
// transcript now shows while its turn runs (or whose turn the page cannot
// see: one never confirmed went, all the same). Seen, and its turn then held
// or failed, it stays -- drawn as its note alone (liveHtml), the words being
// the transcript's. Whatever was sent before it goes too -- a command's
// replies, a turn that failed -- so the thread reads in the order it
// happened; only what is still on its way stays.
function prune(items, turns) {
  const state = new Map(turns.map(t => [t.ref, t.state]));
  const over = it => it.kind === "prompt" && ((!!it.ref && state.get(it.ref) === "done") ||
    (it.seen && (state.get(it.ref) === "running" || !state.has(it.ref))));
  const waiting = it => !over(it) && (it.unconfirmed || (it.kind === "prompt" &&
    (!it.ref || ["queued", "running"].includes(state.get(it.ref)))));
  let cut = -1;
  items.forEach((it, i) => { if (over(it)) cut = i; });
  return items.filter((it, i) => i > cut || waiting(it));
}
const QUEUED_NOTE = "queued — runs when the turn in progress finishes";
// A message sent while a turn runs goes into it (bot.inject_into_turn); one
// that is still queued says which: being sent in, or why it could not be.
function queuedNote(t) {
  if (t && t.into === "taken") return "sent into the running turn — its reply answers it";
  if (t && t.into) return "sending into the running turn…";
  if (t && t.why) return "queued — not sent into the running turn: " + t.why;
  return QUEUED_NOTE;
}
function outBubble(it, note, bad, who) {
  const files = it.files && it.files.length
    ? `<div class="fchips">${it.files.map(n =>
        `<span class="fchip"><span class="fname">📎 ${esc(n)}</span></span>`).join("")}</div>` : "";
  return `<div class="msg user out"><div class="who">${esc(who || (it.kind === "command" ? "you · command" : "you · dashboard"))}</div>
    ${it.text ? `<div class="bubble">${md(it.text)}</div>` : ""}${files}
    ${note ? `<div class="state${bad ? " bad" : ""}">${esc(note)}</div>` : ""}</div>`;
}
// A turn the usage limit cut off: waiting for the reset (not a failure), then
// resuming by itself -- webthread.thread_state's `limit`.
function limitNote(t) {
  if (!t || !t.limit) return "";
  if (t.state === "blocked") return "⏸ " + t.limit.detail + " — it carries on by itself then";
  if (t.state === "queued" || t.state === "running") return "↻ resuming after the usage limit…";
  return "";
}
function promptNote(it, t) {
  if (!it.ref) return ["sending…", false];
  if (!t) return ["sent", false];
  if (limitNote(t)) return [limitNote(t), false];
  if (t.state === "queued") return [queuedNote(t), false];
  if (t.state === "running") return ["starting…", false];
  if (t.state === "failed") return ["⚠ failed" + (t.why ? ": " + t.why : ""), true];
  if (t.state === "cancelled") return ["stopped" + (t.why ? " — " + t.why : ""), true];
  if (t.state === "blocked") return ["held — " + (t.why || "it will be retried"), true];
  return [t.state || "", false];
}
function liveHtml(s, live, items) {
  live = live || {};
  const turns = live.turns || [];
  const byRef = new Map(turns.map(t => [t.ref, t]));
  let h = "";
  items.forEach((it, i) => {
    if (it.unconfirmed) {
      h += outBubble(it, "⚠ not confirmed — it may have gone through" + (it.why ? ` (${it.why})` : ""), true)
        + `<div class="state">Checking sends it again under the same id, so it cannot arrive twice.
           <button class="ghost" onclick="recheckSend(${i})">Check again</button></div>`;
      return;
    }
    // A command sent is the thread's note, with its answers after it
    // (threadnotes.py, drawn by placeNotes): only one on its way is drawn here.
    if (it.kind === "command") { if (!it.ref) h += outBubble(it, ""); return; }
    else if (it.seen) {
      // The transcript draws its words: only how its turn went, here.
      const [note, bad] = promptNote(it, byRef.get(it.ref));
      if (note) h += `<div class="state${bad ? " bad" : ""}">${esc(note)}</div>`;
    } else h += outBubble(it, ...promptNote(it, byRef.get(it.ref)));
  });
  // Messages waiting their turn that this page did not send: from Slack, or
  // from the dashboard open elsewhere. The thread runs one turn at a time.
  for (const t of turns)
    if (t.state === "queued" && !t.limit && !items.some(i => i.ref === t.ref))
      h += outBubble({kind: "prompt", text: t.title, files: []}, queuedNote(t), false,
                     t.source === "slack" ? "you · slack" : "you · queued");
  // Working: a reply-shaped bubble of three breathing dots where the reply
  // will be, which the reply's own bubble -- rising in -- takes the place
  // of. Its markup never changes while the turn runs (how long it has run
  // is in the header and the turn bar), so a poll alone does not redraw it;
  // it does not rise in itself, since #tlive is rewritten whole whenever
  // anything in it changes, and it would rise again each time.
  if (live.running)
    h += `<div class="cmsg typing" role="status"><div class="bubble"><span class="tdots" aria-hidden="true"><i></i><i></i><i></i></span><span class="tword">Working</span></div>
      <button class="ghost tstop" onclick="cmdSend('!stop')">■ Stop</button></div>`;
  // Parked on the usage limit, or coming back from it: said as a wait, not
  // as a failure -- once, for the newest such turn the page did not send.
  const waits = turns.filter(t => limitNote(t) && !items.some(i => i.ref === t.ref));
  const wait = waits[waits.length - 1];
  if (wait && !live.running)
    h += `<div class="state limitwait" role="status">${esc(limitNote(wait))}</div>`;
  const ended = turns.filter(t => t.state !== "queued" && t.state !== "running" && !t.limit);
  const last = ended[ended.length - 1];
  if (last && !live.running && !wait && ["failed", "cancelled", "blocked"].includes(last.state)
      && !items.some(i => i.ref === last.ref))
    h += `<div class="state bad">⚠ The last turn ${last.state === "failed" ? "failed"
      : last.state === "blocked" ? "is held — it will be retried" : "was stopped"}${
      last.why ? ": " + esc(last.why) : ""}</div>`;
  if (live.checked_out)
    h += `<div class="state bad">This thread is checked out to the terminal, so messages are held.
      <button class="ghost" onclick="cmdSend('!back')">Reclaim</button>
      <button class="ghost" onclick="cmdSend('!takeover')">Take over</button></div>`;
  if (live.offline)
    h += `<div class="state bad">The bot is offline: a message sent now waits until it is back.</div>`;
  return h;
}
function drawLive(force) {
  if (!active || tview.key !== active.key) return;
  const turns = (tview.live && tview.live.turns) || [];
  const items = prune(sentFor(active.key), turns);
  outgoing.set(active.key, items);
  keepEnd(() => setHTML(document.getElementById("tlive"), liveHtml(active, tview.live, items)), force);
  drawChatHead();
}
// Something is under way in the open thread: it is read every 1.5s rather
// than every 4s, so a reply streams in as the transcript is written. A
// message still on its way counts; one whose turn ended badly does not, nor
// one the bot never made a turn of (a checked-out thread) after a minute.
function threadBusy() {
  if (!active || tview.key !== active.key) return false;
  const live = tview.live || {};
  const state = new Map((live.turns || []).map(t => [t.ref, t.state]));
  return !!(live.running || (live.queued && live.queued.length) ||
            sentFor(active.key).some(i => i.kind === "prompt" && !i.unconfirmed && (!i.ref ||
              ["queued", "running"].includes(state.get(i.ref)) ||
              (!state.has(i.ref) && Date.now() - i.at < 60000))));
}

// --- composer / commands ---
// Files waiting to go with the next message: the composer's, and the new
// thread form's. Read into base64 only when sent; the request carries them
// (the dashboard's POSTs are JSON, which is also what the proxy gate wants).
const MAX_FILE_MB = 25;
const staged = {reply: [], nt: []};
function addFiles(list, where) {
  for (const f of Array.from(list || [])) {
    if (f.size > MAX_FILE_MB * 1024 * 1024) { toast(`${f.name} is over ${MAX_FILE_MB} MB`); continue; }
    staged[where].push(f);
  }
  renderChips(where);
}
function dropFile(where, i) { staged[where].splice(i, 1); renderChips(where); }
// Files staged for the next message, and only those: removable chips, an
// image with a small preview of itself (an object URL, let go once the file
// is no longer staged).
const previews = new Map();
function previewOf(f) {
  if (!(f.type || "").startsWith("image/") || typeof Blob === "undefined" || !(f instanceof Blob)
      || typeof URL === "undefined" || !URL.createObjectURL) return "";
  if (!previews.has(f)) previews.set(f, URL.createObjectURL(f));
  return previews.get(f);
}
function renderChips(where) {
  const box = document.getElementById(where === "nt" ? "ntchips" : "chips");
  const still = new Set([...staged.reply, ...staged.nt]);
  for (const [f, u] of previews) if (!still.has(f)) { URL.revokeObjectURL(u); previews.delete(f); }
  if (!box) return;
  setHTML(box, staged[where].map((f, i) => {
    const pv = previewOf(f);
    return `<span class="chip">${pv ? `<img class="cpv" src="${pv}" alt="" width="24" height="24">`
      : `<span class="ficon" aria-hidden="true">${fileIcon(f.name)}</span>`}<span class="cname">${
      esc(f.name)}</span><span class="fsize">${fmtSize(f.size)}</span><button type="button" title="remove"
      aria-label="remove ${esc(f.name)}" onclick="dropFile('${where}', ${i})">✕</button></span>`;
  }).join(""));
}
function readB64(file) {
  return new Promise((ok, fail) => {
    const r = new FileReader();
    r.onload = () => ok(String(r.result).split(",", 2)[1] || "");
    r.onerror = () => fail(r.error || new Error("could not read " + file.name));
    r.readAsDataURL(file);
  });
}
async function encodeFiles(files) {
  return Promise.all(files.map(async f =>
    ({name: f.name, type: f.type || "", data: await readB64(f)})));
}
async function postSend(payload) {
  try {
    const r = await fetch("/api/send", {method: "POST",
      headers: {"Content-Type": "application/json"}, body: JSON.stringify(payload)});
    return await r.json();
  } catch (e) {
    // The request may have arrived before the connection dropped.
    return {ok: false, unknown: true, error: "could not reach the dashboard"};
  }
}
// Every message carries an id of its own. When a send's outcome is unknown --
// the bot took it and did not answer in time, or a repeat found the first
// still under way -- it is sent again under the same id, and the bot answers
// a repeat from the first send: one thread, one turn, however many tries.
function newClientId() {
  try { if (crypto && crypto.randomUUID) return crypto.randomUUID(); } catch (e) { /* below */ }
  let id = "";
  while (id.length < 32) id += Math.random().toString(36).slice(2);
  return id.slice(0, 32);
}
const RECONCILE_TRIES = 4, RECONCILE_GAP_MS = 1500;
function unsure(r) { return !r.ok && !!(r.unknown || r.pending); }
async function sendOnce(payload) {
  let r = await postSend(payload);
  for (let i = 0; i < RECONCILE_TRIES && unsure(r); i++) {
    await new Promise(ok => setTimeout(ok, RECONCILE_GAP_MS));
    r = await postSend(payload);
  }
  return r;
}
// Shown at once as on its way, then followed by its ref (see `outgoing`).
// A command waits for its replies (the bot runs it through handle_command,
// as from Slack) and they are drawn under it.
async function sendText(text, files) {
  if (!active) return false;
  text = (text || "").trim(); files = files || [];
  if (!text && !files.length) return false;
  const key = active.key;
  // Where the transcript stood when it was sent: its own line comes after.
  const here = tview && tview.key === key;
  const it = {ref: "", text, files: files.map(f => f.name),
              kind: text.startsWith("!") ? "command" : "prompt", at: Date.now(),
              // Before the thread's first read has landed its sid is "": then
              // no session's lines are known to be older (see `arrived`).
              base: here ? (tview.start || 0) + (tview.msgs || []).length : 0, sid: here ? tview.sid || "" : ""};
  sentFor(key).push(it);
  drawLive(true);                // what was just sent is in view
  let r;
  try {
    it.picked = files;
    it.payload = {key, text, files: await encodeFiles(files), client_id: newClientId()};
    r = await sendOnce(it.payload);
  } catch (e) { r = {ok: false, error: String(e && e.message || e)}; }
  return settleSend(key, it, r);
}
// What a send came to. Sent: it follows its ref. Refused: it is dropped, and
// the caller puts the text back. Unknown even after reconciling: it stays,
// marked unconfirmed with its payload, and the text is NOT put back -- it may
// well have gone through, and sending it again by hand would be a second one.
// "Check again" (recheckSend) resends it under the same id instead.
function settleSend(key, it, r) {
  if (unsure(r)) {
    it.unconfirmed = true; it.why = r.error || "";
    drawLive();
    return "unknown";
  }
  it.unconfirmed = false;
  if (!r.ok) {
    outgoing.set(key, sentFor(key).filter(x => x !== it));
    toast("Not sent: " + (r.error || "unknown"));
  } else {
    it.ref = r.ref || "";
    it.replies = r.replies || [];
    it.finished = r.finished;
    it.payload = null; it.picked = null;
  }
  drawLive();
  loadTranscript(false);
  if (it.kind === "command") loadList();
  return !!r.ok;
}
async function recheckSend(i) {
  if (!active) return;
  const key = active.key, it = sentFor(key)[i];
  if (!it || !it.unconfirmed || !it.payload) return;
  it.why = "checking…"; drawLive();
  const r = await sendOnce(it.payload);
  if (settleSend(key, it, r) === false && it.kind === "prompt") {
    // Definitely not sent: now it is safe to give the words back, files too.
    const box = document.getElementById("reply");
    if (box && !box.value && !staged.reply.length) {
      box.value = it.text; staged.reply = it.picked || []; renderChips("reply");
    }
  }
}
function cmdSend(cmd) { sendText(cmd); }
// --- quick replies ---
// In the operator's home thread, the answers it most often waits for, one
// tap each. A chip sends exactly its words through sendText -- what Send does
// with typed words -- so a plan's "yes" and the owner's grant work as typed.
// (The plan's own Run / Not now are its card's buttons, under the thread.)
// Hidden while the phone's keyboard is up with a draft in the box: then the
// row is space better given to what is being written.
const QUICK_REPLIES = ["yes", "next", "not now", "accept all", "tell me more"];
function quickShown() {
  if (!active || !isPinned(active)) return false;
  const box = document.getElementById("reply");
  const draft = !!(box && (box.value || "").trim());
  const kb = !!(document.body && document.body.classList && document.body.classList.contains("kb"));
  return !(kb && draft);
}
let quickFor = "";
function drawQuick() {
  const row = document.getElementById("quick");
  if (!row) return;
  const on = quickShown();
  row.hidden = !on;
  const want = on ? active.key : "";
  if (want === quickFor) return;      // drawn already: keeps focus and sideways scroll
  quickFor = want;
  row.innerHTML = on ? QUICK_REPLIES.map((t, i) => `<button type="button" class="qr" data-qi="${i}"
    title="send “${esc(t)}” to the operator">${esc(t)}</button>`).join("") : "";
}
function quickSend(i) {
  const t = QUICK_REPLIES[i];
  if (t === undefined || !active || !isPinned(active)) return;
  sendText(t);
}
(function () {
  const row = document.getElementById("quick");
  if (!row || !row.addEventListener) return;
  row.addEventListener("click", e => {
    const b = e.target && e.target.closest && e.target.closest("button.qr");
    if (b) quickSend(+b.dataset.qi);
  });
  // Arrow keys move along the row, as in any toolbar; Tab goes past it.
  row.addEventListener("keydown", e => {
    if (e.key !== "ArrowRight" && e.key !== "ArrowLeft") return;
    const bs = [...row.querySelectorAll("button.qr")];
    const at = bs.indexOf(e.target);
    if (at < 0) return;
    const to = bs[(at + (e.key === "ArrowRight" ? 1 : bs.length - 1)) % bs.length];
    if (to) { e.preventDefault(); to.focus(); }
  });
})();
async function sendReply() {
  const box = document.getElementById("reply");
  const text = box.value, files = staged.reply.slice();
  if (!text.trim() && !files.length) return;
  box.value = ""; staged.reply = []; renderChips("reply"); growReply(); drawQuick();
  // Refused: put it back, so nothing typed or picked is lost. Not when the
  // outcome is unknown: it may have gone, and is shown as unconfirmed.
  if ((await sendText(text, files)) === false && !box.value) {
    box.value = text; staged.reply = files; renderChips("reply"); growReply();
  }
}
// On a phone the box grows with what is typed, one line to six, then
// scrolls inside itself; its placeholder is short enough to show whole.
const REPLY_MAX_LINES = 6;
function growReply() {
  const box = document.getElementById("reply");
  if (!box) return;
  if (!phone()) { box.style.height = ""; box.style.overflowY = ""; return; }
  const cs = typeof getComputedStyle === "function" ? getComputedStyle(box) : null;
  const px = k => cs ? parseFloat(cs[k]) || 0 : 0;
  const edges = px("paddingTop") + px("paddingBottom") + px("borderTopWidth") + px("borderBottomWidth");
  const most = (px("lineHeight") || 22) * REPLY_MAX_LINES + edges;
  box.style.height = "auto";                          // so it can shrink, too
  const want = box.scrollHeight + px("borderTopWidth") + px("borderBottomWidth");
  box.style.height = Math.min(want, most) + "px";
  box.style.overflowY = want > most ? "auto" : "hidden";
}
(function () {
  const box = document.getElementById("reply");
  if (!box) return;
  if (phone()) { box.placeholder = "Message (also in Slack)"; box.rows = 1; }
  if (box.addEventListener) box.addEventListener("input", () => { growReply(); drawQuick(); });
})();
// The phone's keyboard: the page is kept to what is visible above it, so the
// composer sits on the keyboard rather than under it. In the home-screen app
// the home indicator's inset is dropped while the keyboard covers it.
function fitViewport() {
  const vv = typeof window !== "undefined" && window.visualViewport;
  const root = typeof document !== "undefined" && document.documentElement;
  // Pinch-zoomed, the visible area is not the keyboard's doing: leave it be.
  if (!vv || !root || !root.style || !phone() || vv.scale > 1) return;
  root.style.setProperty("--vvh", Math.round(vv.height) + "px");
  if (document.body) document.body.classList.toggle("kb", window.innerHeight - vv.height > 120);
  drawQuick();
  if (vv.offsetTop && window.scrollTo) window.scrollTo(0, 0);
  // The thread's box is now shorter (or taller): the last message stays
  // just above the composer, not under it, when it was being read.
  const m = scroller();
  if (m && m.clientHeight !== boxHeight) reflow();
}
if (typeof window !== "undefined" && window.visualViewport && window.visualViewport.addEventListener) {
  window.visualViewport.addEventListener("resize", fitViewport);
  window.visualViewport.addEventListener("scroll", fitViewport);
  fitViewport();
}
(function () {
  const m = scroller();
  if (m && m.addEventListener) m.addEventListener("scroll", onScroll, {passive: true});
  // Any change of size in the thread's box or what it holds, whatever made it.
  if (m && typeof ResizeObserver === "function") {
    const ro = new ResizeObserver(() => reflow());
    ro.observe(m);
    for (const id of ["chathead", "content", "tmsgs", "tlive", "composer"]) {
      const el = document.getElementById(id);
      if (el) ro.observe(el);
    }
  }
})();
// iOS Safari gives a tap :active (the Send button's press) only when the
// page listens for touches.
if (document.addEventListener) document.addEventListener("touchstart", () => {}, {passive: true});
document.addEventListener("keydown", e => {
  // On a phone Return is a new line; the Send button sends.
  if (e.target.id === "reply" && e.key === "Enter" && !e.shiftKey && !phone()) {
    e.preventDefault(); sendReply();
  }
});

// --- a new thread ---
// Its first message is posted in Slack's home channel as the thread's parent,
// and the thread is then the same as one started there. A project is filed by
// the bot with `!project <slug>` before the first turn, so it is inherited
// exactly as from Slack.
let ntClientId = "";
async function newThreadForm() {
  try { await loadFormChoices(); } catch (e) { formProjects = formProjects || []; }
  staged.nt = []; renderChips("nt");
  // One id for whatever this form sends: a second tap after an unconfirmed
  // start asks after the first rather than starting another thread.
  ntClientId = newClientId();
  openModal(`<div class="tform"><h3>New thread</h3>
    <div class="sub">It starts in Slack too, under the bot's home channel — reply from either side.</div>
    <label>project <span class="note">(optional — the thread is filed under it, as <code>!project</code> does)</span></label>
    <select id="ntproj"><option value="">(no project)</option>${(formProjects || []).map(p =>
      `<option value="${esc(p.slug)}">${esc(p.title || p.slug)}</option>`).join("")}</select>
    <label>message</label>
    <textarea id="nttext" placeholder="What is it about?"></textarea>
    <div class="line"><label class="ghost attach" title="attach files or photos">📎<input type="file" multiple onchange="addFiles(this.files, 'nt'); this.value = ''"></label>
      <div class="chips" id="ntchips"></div></div>
    ${modalButtons("submitNewThread", "Start thread")}</div>`, {kind: "thread"});
}
async function submitNewThread() {
  const text = document.getElementById("nttext").value.trim();
  const project = document.getElementById("ntproj").value;
  const files = staged.nt.slice();
  if (!text && !files.length) { formError("a thread starts with a message"); return; }
  formError("");
  let r;
  try { r = await sendOnce({new: true, text, project, files: await encodeFiles(files),
                            client_id: ntClientId}); }
  catch (e) { r = {ok: false, error: String(e && e.message || e)}; }
  if (unsure(r)) {
    formError("Not confirmed — it may have started. Tap Start thread again to check: "
              + "it asks after the same message, so it cannot start a second thread.");
    return;
  }
  if (!r.ok) { formError(r.error || "refused"); return; }
  closeModal();
  staged.nt = []; renderChips("nt");
  sentFor(r.key).push({ref: r.ref, text, files: files.map(f => f.name), kind: "prompt",
                       at: Date.now(), replies: r.replies || []});
  // Until the list has it: enough of a session for the header to draw.
  active = {key: r.key, title: "", kind: "thread", project, session_id: "", summary: "",
            events: [], turns: 0, cost: 0, updated: Date.now() / 1000, files: 0,
            resume_cmd: "", slack_link: r.link || "", running: true};
  loadTranscript(true);
  loadList();
}

// --- search ---
// One field for threads and tasks (/api/search, SearchIndex): results come
// grouped, best group first, each with the words around its match and the
// match marked. ⌘K / Ctrl-K jumps to it from anywhere; ↑ ↓ and Return pick a
// result without the mouse; Escape closes them.
let searchTimer = null, searchSeq = 0, searchHits = [], searchPick = -1;
const SEARCH_FIELD = {id: "id", title: "title", summary: "summary", goal: "goal",
                      result: "result", message: "message"};
// The snippet's text with its marks as <mark>: every piece escaped, so only
// the marks themselves are markup.
function markSnippet(sn) {
  if (!sn || !sn.text) return "";
  const t = sn.text;
  let out = "", at = 0;
  for (const [a, b] of sn.marks || []) {
    if (a < at || b <= a || b > t.length) continue;
    out += esc(t.slice(at, a)) + "<mark>" + esc(t.slice(a, b)) + "</mark>";
    at = b;
  }
  return out + esc(t.slice(at));
}
// A title match is marked in the title itself, which is then all it shows.
function hitTitle(h, fallback) {
  if (h.field === "title" && h.snippet && h.snippet.text === h.title) return markSnippet(h.snippet);
  return esc(h.title || fallback);
}
// Whose a message hit was: the owner's, or a line the harness sent as the
// user (harness_event's kinds) -- never "you wrote" for those.
const SEARCH_ROLE = {user: "you wrote", notify: "background job", wake: "check-in",
                     resume: "resume note"};
function searchHitHTML(h, i) {
  const where = SEARCH_FIELD[h.field] || "";
  if (h.type === "task") {
    const meta = [h.id, h.state, h.project].filter(Boolean).map(esc).join(" · ");
    return `<div class="hit" data-i="${i}" data-task="${esc(h.id)}">
      <div class="ht">${hitTitle(h, h.id)}</div>
      <div class="k">${meta}${where && where !== "title" && where !== "id" ? ` · in ${where}` : ""}</div>
      ${where === "title" ? "" : `<div class="sn">${markSnippet(h.snippet)}</div>`}</div>`;
  }
  const meta = [h.kind === "task" ? "task run" : "", h.project,
                where === "message" ? (SEARCH_ROLE[h.role] || "reply") : where && where !== "title" ? "in " + where : "",
                h.messages > 1 ? `${h.messages} messages` : "", h.ts ? age(Date.parse(h.ts) / 1000) : ""]
    .filter(Boolean).map(esc).join(" · ");
  return `<div class="hit" data-i="${i}" data-key="${esc(h.key)}">
    <div class="ht">${hitTitle(h, h.key)}</div>
    <div class="k">${meta}</div>
    ${where === "title" ? "" : `<div class="sn">${markSnippet(h.snippet)}</div>`}</div>`;
}
// Each group shows its first few; the rest of it opens on a tap, so a word
// in forty task titles leaves the threads in view beneath them.
const SEARCH_SHOWN = 6;
let searchLast = null, searchOpenGroups = new Set();
// Stopped here: redrawn, the row tapped is no longer in the results, and the
// document's click-away would close them.
function moreSearch(e, kind) {
  if (e && e.stopPropagation) e.stopPropagation();
  searchOpenGroups.add(kind); renderSearch(searchLast);
}
function renderSearch(r) {
  const box = document.getElementById("searchresults");
  if (r !== searchLast) { searchLast = r; searchOpenGroups = new Set(); }
  const groups = (r && r.groups) || [];
  searchHits = [];
  const html = groups.map(g => {
    const shown = searchOpenGroups.has(g.kind) ? g.items : g.items.slice(0, SEARCH_SHOWN);
    const items = shown.map(h => { searchHits.push(h); return searchHitHTML(h, searchHits.length - 1); }).join("");
    const more = g.count > g.items.length ? ` <span class="sub">of ${g.count}</span>` : "";
    const rest = g.items.length - shown.length;
    const open = rest > 0 ? `<div class="hit more" onclick="moreSearch(event, '${g.kind}')">Show ${rest} more ${g.kind}</div>` : "";
    return `<div class="sg">${g.kind === "tasks" ? "Tasks" : "Threads"} <b>${g.items.length}</b>${more}</div>${items}${open}`;
  }).join("");
  box.innerHTML = html
    ? html + (r.truncated ? `<div class="hit sub">Showing the best ${groups.reduce((n, g) => n + g.items.length, 0)} of ${r.total}. Add a word to narrow it.</div>` : "")
    : `<div class="hit">No threads or tasks match.</div>`;
  searchPick = -1;
  // On a phone the header wraps (and sits below the notch in the app), so
  // the results go under wherever it ends rather than a fixed 52px.
  const head = phone() && document.querySelector && document.querySelector("header");
  box.style.top = head ? Math.ceil(head.getBoundingClientRect().bottom + 4) + "px" : "";
  box.style.display = "block";
  box.querySelectorAll(".hit[data-i]").forEach(el => el.onclick = () => openSearchHit(+el.dataset.i));
}
function closeSearch() {
  document.getElementById("searchresults").style.display = "none";
  document.getElementById("search").value = "";
  searchHits = []; searchPick = -1;
  if (document.body.classList.contains("searching")) document.body.classList.remove("searching");
}
async function openSearchHit(i) {
  const h = searchHits[i];
  if (!h) return;
  closeSearch();
  if (h.type === "task") return openLink(new URLSearchParams({card: h.id}));
  return openTarget("/?thread=" + encodeURIComponent(h.key));
}
async function runSearch(q) {
  const seq = ++searchSeq;
  let r;
  try {
    const resp = await fetch("/api/search?q=" + encodeURIComponent(q));
    r = resp.ok === false ? null : await resp.json();
  } catch (e) { r = null; }
  if (seq !== searchSeq) return;          // a later keystroke's answer wins
  if (!document.getElementById("search").value.trim()) return;
  if (!r || !Array.isArray(r.groups)) {
    const box = document.getElementById("searchresults");
    box.innerHTML = `<div class="hit sub">Search failed — the dashboard did not answer. Try again.</div>`;
    box.style.display = "block";
    return;
  }
  renderSearch(r);
}
document.getElementById("search").addEventListener("input", e => {
  clearTimeout(searchTimer);
  const q = e.target.value.trim();
  // What is on screen no longer answers what is typed: Return waits for the new answer.
  searchHits = []; searchPick = -1;
  if (!q) { searchSeq++; document.getElementById("searchresults").style.display = "none"; return; }
  searchTimer = setTimeout(() => runSearch(q), 200);
});
function pickSearch(i) {
  const rows = document.getElementById("searchresults").querySelectorAll(".hit[data-i]");
  if (!rows.length) return;
  searchPick = (i + rows.length) % rows.length;
  rows.forEach((el, n) => el.classList.toggle("pick", n === searchPick));
  const el = rows[searchPick];
  if (el && el.scrollIntoView) el.scrollIntoView({block: "nearest"});
}
document.getElementById("search").addEventListener("keydown", e => {
  if (e.key === "ArrowDown") { e.preventDefault(); pickSearch(searchPick + 1); }
  else if (e.key === "ArrowUp") { e.preventDefault(); pickSearch(searchPick - 1); }
  else if (e.key === "Enter") {
    e.preventDefault();
    if (searchHits.length) openSearchHit(searchPick >= 0 ? searchPick : 0);
  } else if (e.key === "Escape") { e.preventDefault(); closeSearch(); e.target.blur(); }
});
// ⌘K / Ctrl-K: to the search field from anywhere, the phone's row opened.
document.addEventListener("keydown", e => {
  if ((e.metaKey || e.ctrlKey) && !e.altKey && !e.shiftKey && (e.key === "k" || e.key === "K")) {
    e.preventDefault();
    const box = document.getElementById("search");
    if (phone()) document.body.classList.add("searching");
    box.focus();
    if (box.select) box.select();
  }
});
document.addEventListener("click", e => {
  if (!e.target.closest("#searchresults") && e.target.id !== "search") {
    document.getElementById("searchresults").style.display = "none";
    searchHits = []; searchPick = -1;     // Return opens nothing that is not shown
  }
});
// On a phone the header is the section's name and two icon buttons: Search,
// which opens a row under it, and New thread (the sections are the tab bar's).
// On a laptop both buttons are hidden and everything sits as before.
function toggleSearch() {
  const on = document.body.classList.toggle("searching");
  const box = document.getElementById("search");
  if (on) box.focus();
  else { box.value = ""; document.getElementById("searchresults").style.display = "none"; searchHits = []; }
}

// --- learnings ---
async function learnCall(payload) {
  return (await (await fetch("/api/learnings", {method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(payload)})).json());
}
// The alerts: one row each for something to do, with that thing on it --
// the code running behind main (Deploy…, which asks first), a stalled thread
// (Open), a turn that cost far more than its usual (Spend); Slack being down
// has nothing to press, it restarts itself. On every width they are one line
// with their count (alertLine) that opens into the rows; a phone shows the
// rows themselves at the top of Needs you -- never above a conversation.
let alertList = [], alertsOpen = false;
function alertParts(sessions, slack, revision, limit) {
  const stalled = sessions.filter(s => s.turn && s.turn.stalled);
  const pricey = sessions.filter(s => s.cost_flag);
  // Only trust a full sampling window; a bot that just started is not down.
  const down = slack && slack.ready && !slack.connected;
  // Landed is not running. Nothing restarts the bot when it merges onto its
  // own main, so the fix sits in the tree while the old process keeps serving.
  // "unknown" is not "fine" either — a bot too old to report the field gives
  // us nothing, which is the silence this is here to break.
  const stale = revision && revision.state && revision.state !== "current";
  const rows = [];
  if (stale) {
    const behind = revision.state === "stale", n = revision.behind || 0;
    // Pinned to what main is now: a dismissed one comes back when more lands.
    rows.push({kind: "deploy", id: "deploy", fp: `${revision.state}:${revision.head || ""}:${revision.started || ""}`,
      sev: behind ? "bad" : "warn", icon: "⚠",
      title: behind ? `Running code is ${n ? `${n} commit${n === 1 ? "" : "s"} ` : ""}behind main`
                    : "Running revision unknown",
      sub: (behind && revision.started && revision.head
        ? `running ${revision.started.slice(0, 8)} · main is ${revision.head.slice(0, 8)}`
        : revision.message || "running revision unknown") + " · deploys once nothing is running",
      act: {label: "Deploy…", cls: "act", run: "deploy", arg: ""}});
  }
  // The Claude usage limit is spent: nothing runs until it resets, and the
  // turns it cut off carry on by themselves then. Nothing to press.
  if (limit && limit.detail) rows.push({kind: "limit", id: "limit", fp: String(limit.until || ""),
    sev: "warn", icon: "⏸",
    title: limit.resuming ? "Usage limit reset · resuming" : "Usage limit reached",
    sub: (limit.resuming ? "the parked turns are picking up where they stopped"
          : limit.detail.charAt(0).toUpperCase() + limit.detail.slice(1))
         + (limit.parked ? ` · ${limit.parked} turn${limit.parked === 1 ? "" : "s"} waiting` : ""),
    act: null});
  if (down) rows.push({kind: "slack", id: "slack", fp: String(slack.down_since || "down"), sev: "bad", icon: "⚠",
    title: "Not connected to Slack" + (slack.down_for ? " · " + dur(slack.down_for) : ""),
    sub: "restarting itself", act: null});
  for (const s of stalled) rows.push({kind: "stalled", id: "stalled:" + s.key, fp: s.turn.started || "",
    sev: "warn", icon: "⏸",
    title: s.title || s.key, sub: `${(s.kind || "thread") === "task" ? "task run · " : ""}stalled · silent ${dur(silence(s.turn))}`,
    act: {label: "Open", cls: "ghost", run: "open", arg: s.key}});
  for (const s of pricey) rows.push({kind: "cost", id: "cost:" + s.key, fp: String(s.cost_flag.n || s.cost_flag.last),
    sev: "warn", icon: "$", acc: true,
    title: `${s.title || s.key} · ${s.cost_flag.ratio}× usual`, sub: `cost per turn ${s.cost_flag.ratio}× its usual`,
    act: {label: "Spend", cls: "ghost", run: "spend", arg: s.key}});
  // Put away with its × (on any device: dismissed.json, on the mini) and still
  // the same occurrence: left out. A new one -- more on main, another turn
  // stalled or costly -- has a new fingerprint and shows; one that cleared
  // is simply not here.
  const away = alertsAway();
  return rows.filter(r => !(r.id in away && away[r.id] === r.fp));
}
// The line's words: the first alert's own, then the rest counted by kind.
function alertSummary(rows) {
  const count = (k, one, many) => { const n = rows.filter(r => r.kind === k).length;
    return n ? `${n} ${n === 1 ? one : many}` : ""; };
  const parts = [];
  for (const r of rows) if (r.kind === "deploy" || r.kind === "slack" || r.kind === "limit") parts.push(r.title);
  parts.push(count("stalled", "thread stalled", "threads stalled"), count("cost", "cost spike", "cost spikes"));
  const said = parts.filter(Boolean);
  return said.length ? `<b>${esc(said[0])}</b>${said.slice(1).map(p => " · " + esc(p)).join("")}` : "";
}
function alertRowsHtml(rows) {
  return rows.map(a => `<div class="arow ${a.sev}" data-alert="${a.kind}" data-aid="${esc(a.id || "")}"><span class="ai ${a.acc ? "acc" : a.sev}" aria-hidden="true">${
    a.icon}</span><b>${esc(a.title)}</b><small>${esc(a.sub)}</small><span class="aacts">${a.act
    ? `<button class="${a.act.cls}" onclick="alertAct('${a.act.run}', '${esc(a.act.arg)}')">${esc(a.act.label)}</button>` : ""}${
    a.id ? `<button class="ghost ax" data-aid="${esc(a.id)}" data-fp="${esc(a.fp || "")}" onclick="dismissAlert(this)" title="Dismiss until it changes" aria-label="Dismiss">×</button>` : ""}</span></div>`).join("");
}
function alertLine(rows, open) {
  if (!rows.length) return "";
  const bad = rows.some(a => a.sev === "bad");
  return `<button class="abar ${bad ? "bad" : "warn"}" aria-expanded="${open ? "true" : "false"}" aria-controls="alist"
    onclick="toggleAlerts()" title="${rows.length} alert${rows.length === 1 ? "" : "s"}"><span class="an">${rows.length}</span><span class="as">${
    alertSummary(rows)}</span><span class="achev" aria-hidden="true">›</span></button><div class="alist" id="alist"${
    open ? "" : " hidden"}>${alertRowsHtml(rows)}</div>`;
}
// {alert id: fingerprint} put away, as /api/sessions last said (dismissals.py).
let dismissedAlerts = {};
// A × or Undo pressed here: id -> {fp (null for Undo), until}. It wins over
// the mini's map until its POST is answered and a poll after that has had
// time to carry it -- a poll already on its way when it was pressed would
// otherwise bring the row back (or take it away again) for a few seconds.
const alertPending = new Map();
const ALERT_PENDING_MS = 8000;
function alertsAway() {
  const out = {...dismissedAlerts}, now = Date.now();
  for (const [id, p] of alertPending) {
    if (p.until && now > p.until) { alertPending.delete(id); continue; }
    if (p.fp === null) delete out[id]; else out[id] = p.fp;
  }
  return out;
}
let alertInputs = null;
function renderAlerts(sessions, slack, revision, dismissed, limit) {
  if (dismissed && typeof dismissed === "object") dismissedAlerts = dismissed;
  alertInputs = [sessions, slack, revision, undefined, limit];
  const had = alertList.length;
  alertList = alertParts(sessions, slack, revision, limit);
  // All gone: the next ones arrive shut. (Asked open before the first read --
  // ?modal=alerts -- it stays open for them.)
  if (had && !alertList.length) alertsOpen = false;
  drawAlerts();
}
function drawAlerts() {
  const bar = document.getElementById("alertbar");
  if (bar) setHTML(bar, alertLine(alertList, alertsOpen));
  const rows = document.getElementById("inboxalerts");
  if (rows) {
    setHTML(rows, alertRowsHtml(alertList));
    // A phone caps these rows' height (a short one keeps Needs you) and fades
    // the bottom while more are scrolled below, so a cut between two whole
    // cards doesn't read as the end. Measured again when it is shown (the
    // tab was away) or scrolled.
    if (!rows._watched) {
      rows._watched = true;
      rows.addEventListener("scroll", () => alertsMore(rows), {passive: true});
      if (typeof ResizeObserver === "function") new ResizeObserver(() => alertsMore(rows)).observe(rows);
    }
    alertsMore(rows);
  }
}
// ×: away at once here, and on every device once the mini has it -- until
// the alert changes (its fingerprint) or clears. Undo brings it back.
async function dismissAlert(el) {
  const id = el.dataset.aid, fp = el.dataset.fp || "";
  const mine = {fp, until: 0};
  alertPending.set(id, mine);
  if (alertInputs) renderAlerts(...alertInputs);
  let r = null;
  try {
    r = await (await fetch("/api/dismiss", {method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({action: "dismiss", id, fp})})).json();
  } catch (e) { r = null; }
  if (r && r.ok && r.dismissed && typeof r.dismissed === "object") dismissedAlerts = r.dismissed;
  if (alertPending.get(id) === mine) mine.until = Date.now() + ALERT_PENDING_MS;
  if (!r || !r.ok) {
    if (alertPending.get(id) === mine) alertPending.delete(id);
    const back = {...dismissedAlerts}; delete back[id]; dismissedAlerts = back;
    if (alertInputs) renderAlerts(...alertInputs);
    toast("Not dismissed: " + ((r && r.error) || "the dashboard did not answer"), 4000, {bad: true});
    return false;
  }
  toast("Dismissed until it changes", UNDO_MS, {undo: () => undismissAlert(id)});
  return true;
}
async function undismissAlert(id) {
  const mine = {fp: null, until: 0};
  alertPending.set(id, mine);
  if (alertInputs) renderAlerts(...alertInputs);
  let r = null;
  try {
    r = await (await fetch("/api/dismiss", {method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({action: "undo", id, fp: ""})})).json();
  } catch (e) { r = null; }
  if (r && r.ok && r.dismissed && typeof r.dismissed === "object") dismissedAlerts = r.dismissed;
  if (alertPending.get(id) === mine) {
    if (r && r.ok) mine.until = Date.now() + ALERT_PENDING_MS;
    else alertPending.delete(id);
  }
  if (alertInputs) renderAlerts(...alertInputs);
  if (!r || !r.ok) toast("Not brought back: " + ((r && r.error) || "the dashboard did not answer"), 4000, {bad: true});
}
function alertsMore(el) {
  el.classList.toggle("more", el.scrollHeight - el.scrollTop - el.clientHeight > 4);
}
function toggleAlerts(on) {
  alertsOpen = on === undefined ? !alertsOpen : !!on;
  drawAlerts();
}
// ?modal=alerts: where the alerts are -- the line opened, or on a phone the
// top of Needs you.
function openAlerts() {
  if (phone()) { closeMoreSheet(); closePanels(); goHome(); }
  else toggleAlerts(true);
}
function alertAct(run, arg) {
  if (run === "deploy") return deployAsk();
  alertsOpen = false; drawAlerts();
  if (run === "open") { closeMoreSheet(); closePanels(); jumpTo(arg); }
  else if (run === "spend") { closeMoreSheet(); deskNav("spend"); }
}
// Deploy…: `silkworm deploy --after-turn`, asked for as !deploy in the
// operator's thread -- the route a !command typed there takes (/api/send) --
// so the checks, the wait and the outcome are reported in that thread.
async function deployAsk() {
  const key = operatorHome;
  if (!key) { toast("Deploy reports in the operator's thread: send !operator in Slack first"); return false; }
  if (!confirm("Deploy main now?\n\nThis runs silkworm deploy --after-turn: the full test suite first, "
               + "then it waits until nothing is running, restarts onto main and confirms it. "
               + "The outcome is posted in the operator's thread.")) return false;
  toast("Asking for a deploy…");
  const r = await sendOnce({key, text: "!deploy", files: [], client_id: newClientId()});
  const said = r && r.ok ? (r.replies || []).map(x => typeof x === "string" ? x : (x && x.text) || "").join(" ").trim() : "";
  toast(r && r.ok ? (said ? said.replace(/:[a-z0-9_+-]+:\s*/g, "").replace(/[*`]/g, "").slice(0, 160) : "Deploy asked for — the outcome is posted in the operator's thread")
                  : "Not sent: " + ((r && r.error) || "unknown"));
  alertsOpen = false; drawAlerts();
  return !!(r && r.ok);
}
function jumpTo(key) {
  const card = [...document.querySelectorAll("#list .card")].find(c => c.dataset && c.dataset.key === key);
  if (card) card.click();
  // Filtered out of the list (a task run while it shows conversations, as
  // it does by default on a phone and a laptop alike): open it anyway.
  else if (lastSessions.some(x => x.key === key)) openSession(key);
}
async function retitle() {
  if (!active) return;
  const typed = prompt("Thread name (leave blank to generate one from its summary):",
                       active.title || "");
  if (typed === null) return;
  toast(typed.trim() ? "Renaming…" : "Generating a name…");
  const r = await (await fetch("/api/titles", {method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({key: active.key, title: typed.trim()})})).json();
  toast(r.ok ? `Named “${r.title}”` : (r.error || "Could not name it"));
  await loadList(); loadTranscript(false);
}
async function nameAllThreads() {
  if (!confirm("Generate names for every untitled thread?")) return;
  toast("Naming untitled threads…");
  const r = await (await fetch("/api/titles", {method: "POST",
    headers: {"Content-Type": "application/json"}, body: "{}"})).json();
  toast(r.ok ? `Named ${r.titled}, skipped ${r.skipped}` : (r.error || "Failed"));
  await loadList();
}
async function releaseThread() {
  if (!active) return;
  if (!confirm("Kill this thread's stuck turn and release it?\n\n"
             + "Its session history is kept — you can just send the message again.")) return;
  toast("Releasing…");
  const r = await (await fetch("/api/release", {method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({key: active.key})})).json();
  if (r.ok) { toast(`Released (killed ${r.killed} process${r.killed === 1 ? "" : "es"})`); }
  else toast(r.error || "Could not release");
  await loadList(); loadTranscript(false);
}
async function resummarize() {
  if (!active) return;
  toast("Summarizing…");
  const r = await (await fetch("/api/summaries", {method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({key: active.key})})).json();
  if (r.ok) { toast("Summary updated"); await loadList(); loadTranscript(false); }
  else toast(r.error || "Could not summarize");
}
let taskView = "attention";

async function taskCall(payload) {
  return (await (await fetch("/api/tasks", {method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(payload)})).json());
}
// The same, for a read the page polls: answered 304 when nothing changed. Only
// ever for actions that read -- the server refuses a 304 to anything else.
async function taskRead(payload) {
  const body = JSON.stringify(payload);
  return readJSON("/api/tasks", {method: "POST",
    headers: {"Content-Type": "application/json"}, body}, "tasks " + body);
}
function toggleTasks() {
  const m = document.getElementById("taskmodal");
  const open = m.style.display !== "flex";
  showSheet(m, open);
  if (open) { skelIfEmpty(document.getElementById("tlist"), "row", 5);
              renderProjects().then(renderTasks); renderUnregistered(); }
}
function setTaskView(v) {
  if (taskView !== v) swapIn(document.getElementById("tlist"));
  taskView = v;
  document.getElementById("tabneed").className = v === "attention" ? "on" : "";
  document.getElementById("taball").className = v === "all" ? "on" : "";
  renderTaskChips();
  renderTasks();
}
// Kept so the schedule prompt can show what a project is currently set to
// rather than making you remember it.
let projectRows = [];

async function setIdeate(slug) {
  const cur = (projectRows.find(p => p.slug === slug) || {}).ideate_at || "";
  const at = prompt(
    `Nightly review for ${slug}\n\nTime of day (02:00, or 2am), or "off" to stop:`,
    cur || "02:00");
  if (at === null) return;                       // cancelled is not "off"
  const r = await (await fetch("/api/projects", {method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({action: "ideate", slug, at})})).json();
  if (!r.ok) { toast(r.error || "could not set that"); return; }
  const now = (r.project || {}).ideate_at;
  toast(now ? `${slug}: nightly review at ${now}` : `${slug}: nightly review off`);
  renderProjects();
}

function renderNightly(rows, limit) {
  const el = document.getElementById("nightly");
  if (!el) return;
  if (!rows.length) { el.innerHTML = ""; return; }
  const on = rows.filter(p => p.ideate_at).length;
  el.innerHTML =
    `<span class="nlabel">🌙 nightly review${on ? "" : " — none scheduled"}</span>` +
    rows.map(p => {
      // A project at its standing limit is skipped until some of what is
      // already proposed is triaged. Said here, because "it stopped running"
      // and "it ran and found nothing" look identical from outside.
      const paused = p.ideate_at && limit && (p.proposed || 0) >= limit;
      return `<button class="${p.ideate_at ? "on" : ""}" onclick="setIdeate('${esc(p.slug)}')"
         title="${paused
           ? `paused — ${p.proposed} proposals waiting, the limit is ${limit}; `
             + `accept or dismiss some and it runs again at ${p.ideate_at}`
           : p.ideate_at
           ? `reads the project at ${p.ideate_at} and files proposals for you to accept`
           : "off — click to schedule a nightly look"}"
       >${esc(p.title)}${p.ideate_at ? ` <b>${paused ? "paused" : p.ideate_at}</b>` : ""}</button>`;
    }).join("");
}

// Repositories in the workspace no project covers. Clicking one opens the
// new-project form to adopt it, rather than registering anything by itself.
async function renderUnregistered() {
  const el = document.getElementById("unregistered");
  if (!el) return;
  let r;
  try {
    r = await (await fetch("/api/projects", {method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({action: "unregistered"})})).json();
  } catch (e) { el.textContent = ""; return; }
  const rows = (r && r.ok && r.repos) || [];
  el.innerHTML = rows.length
    ? "📂 unregistered repos: " + rows.map(p =>
        `<a href="#" data-path="${esc(p)}" onclick="adoptRepo(this.dataset.path);return false"
          >${esc(p.split("/").pop())}</a>`).join(", ")
    : "";
}

function adoptRepo(path) {
  newProjectForm({name: path.split("/").pop(), path});
}

async function renderProjects() {
  const sel = document.getElementById("tproj");
  const keep = sel.value;
  const r = await (await fetch("/api/projects", {method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify({action: "list"})})).json();
  const rows = (r.projects || []).filter(p => !p.archived);
  projectRows = rows;
  renderNightly(rows, r.proposal_limit || 0);
  // A project archived since it was picked is not on offer: back to all.
  sel.value = rows.some(p => p.slug === keep) ? keep : "";
  renderTaskChips();
}
// The project filter, as chips: All projects, then each project with
// something in the view on show (what needs you, or all that is open),
// with how many -- and the one picked, whatever its count.
function renderTaskChips() {
  const el = document.getElementById("tprojchips");
  if (!el) return;
  const cur = document.getElementById("tproj").value || "";
  const n = p => (taskView === "attention" ? p.needs : p.open) || 0;
  const chip = (slug, label, k) => `<button class="${cur === slug ? "on" : ""}" data-slug="${esc(slug)}"
      onclick="setTaskProject(this.dataset.slug)">${esc(label)}${k ? ` <b>${k}</b>` : ""}</button>`;
  setHTML(el, chip("", "All projects", 0) + projectRows
    .filter(p => n(p) > 0 || p.slug === cur)
    .sort((a, b) => n(b) - n(a))
    .map(p => chip(p.slug, p.title || p.slug, n(p))).join(""));
}
function setTaskProject(slug) {
  const sel = document.getElementById("tproj");
  if ((sel.value || "") === (slug || "")) return;
  sel.value = slug || "";
  swapIn(document.getElementById("tlist"));
  renderTaskChips();
  renderTasks();
}
async function sendBack(id, needsAnswer) {
  // Ask before returning work, so the rerun knows why. Cancelling the prompt
  // abandons the whole action -- "never mind" is not the same as "no notes".
  const notes = prompt(needsAnswer
    ? "Your answer (it resumes with this):"
    : "Anything to add? The reviewer's findings are included automatically.\n"
      + "Leave blank to send back with just those.", "");
  if (notes === null) return;
  await taskAction(id, "rework", notes);
}
async function digDeeper(id, round) {
  // The question is the whole point of digging deeper: cancelling the prompt
  // abandons the action, and a blank answer is asked for again rather than
  // rerunning the research with nothing new to go on.
  let q = "";
  while (!q.trim()) {
    q = prompt("What should it dig into? The research resumes with your question "
               + "and parks again with new findings.", q);
    if (q === null) return;
  }
  await taskAction(id, "dig", q, round);
}
async function closeFindings(id, round) {
  if (!confirm("Close these findings?\n\nThe research is done; nothing further runs. "
             + "Any next steps it filed stay on the board for you to accept or dismiss.")) return;
  await taskAction(id, "close", "", round);
}
function hasFindings(t) {
  // Asked of the server (research.has_findings), so the page names no role.
  return !!t.findings;
}
function findings(t) {
  // A research task's next steps: the proposals it filed under itself, and
  // the ones the proposal cap or dedup refused -- said, never dropped.
  const r = t.research;
  if (!r) return "";
  const kids = (r.children || []).map(k =>
    `<li><code>${esc(k.id)}</code> <span class="st st-${esc(k.state)}">${esc(k.state)}</span> ${esc(k.title)}</li>`).join("");
  const held = (r.held || []).map(h =>
    `<li>${esc(h.goal)} — <i>${esc(h.why)}</i></li>`).join("");
  if (!kids && !held) return "";
  return `<div class="rev ok"><b>Next steps</b>${kids ? `<ul>${kids}</ul>` : ""}${
    held ? `<span class="lbl">not filed:</span><ul>${held}</ul>` : ""}</div>`;
}
async function stopTask(id) {
  // Cancelling a running task is not the same act as cancelling a queue entry,
  // so it does not share the button. The backend kills the child mid-turn; its
  // checkout is released the way any other turn's is, and release() keeps a
  // tree with uncommitted changes on disk rather than discarding it. Worth one
  // question anyway: `cancelled` is terminal, so the run cannot be resumed.
  if (!confirm("Stop this agent mid-run?\n\n"
             + "Its child process is killed and the task is cancelled; it cannot "
             + "be resumed. Uncommitted work in its checkout is kept on disk, "
             + "not discarded.")) return;
  await taskAction(id, "cancel");
}
async function taskAction(id, action, notes, round) {
  // `round` is which findings a button on research was drawn for; a dig parks
  // research in needs_input again, so the state alone cannot tell them apart.
  const p = notes ? {action, id, notes, by: "you"} : {action, id};
  if (round) p.round = round;
  // The row answers the tap at once -- dimmed, taking no second one -- and
  // is drawn again from what the server says once it has.
  const rows = document.querySelectorAll
    ? [...document.querySelectorAll(`.task[data-task="${id}"], .bcard[data-id="${id}"], .icard[data-id="${id}"]`)] : [];
  rows.forEach(el => el.classList && el.classList.add("busy"));
  let r;
  try { r = await taskCall(p); }
  finally { rows.forEach(el => el.classList && el.classList.remove("busy")); }
  // Cancelling something that was running says whether the work was actually
  // stopped, which is the only part of it you cannot see from the board.
  // Land only starts a landing; "Task landed" would claim a merge that has
  // not happened. Those two say what they did in their own words.
  // Release likewise only starts one; Done is not a verb to add -ed to.
  toast(r.ok ? ((action === "land" || action === "drop" || action === "refile" || action === "release") && r.note
                 ? r.note
               : action === "resolve" ? "Marked done"
               : action === "close" ? "Findings closed"
               : action === "dig" ? "Sent to dig deeper"
               : `Task ${pastTense(action)}${r.note ? ` — ${r.note}` : ""}`)
             : (r.error || "Not allowed"));
  renderTasks();
  refreshTaskBadge();
  if (boardIsOpen()) refreshBoard();
  loadInbox();
}
function review(t) {
  // Show why it is waiting, so approving is an informed click rather than a leap.
  // A passed review is shown too: its findings used to be written to a done
  // task and never read again, which is the whole reason followups exist.
  const rv = (t.result || {}).review;
  if (!rv) return "";
  const list = (xs, label) => (xs || []).length
    ? `${label ? `<span class="lbl">${label}</span>` : ""}`
      + `<ul>${xs.map(f => `<li>${esc(f)}</li>`).join("")}</ul>`
    : "";
  const filed = (rv.filed || []).length
    ? `<div class="filed">filed as ${(rv.filed || []).map(esc).join("  ")}</div>` : "";
  const unver = (rv.unverified || []).length
    ? `<span class="lbl">not checked by the review: ${
        esc((rv.unverified || []).join("; "))}</span>` : "";
  return `<div class="rev ${rv.ok ? "ok" : ""}">
    <b>${rv.ok ? "Review passed" : "Review flagged"}</b> ${esc(rv.summary || "")}
    ${list(rv.findings, "")}${list(rv.earlier, "flagged on the earlier pass, and sent back:")}${list(rv.followups, "found alongside it:")}${filed}${list(rv.held, "held at the proposal cap, not filed:")}${unver}
  </div>`;
}
function yoursToDo(t) {
  // The step a run left for you (needs_user). Without it on the card, a task
  // that stopped short because the release was yours read as finished.
  const n = t.needs_user;
  // Only while it can still be acted on: waiting on you, or on approval first.
  if (!n || !n.action || (t.state !== "needs_input" && t.state !== "awaiting_approval")) return "";
  return `<div class="todo">🙋 <b>yours to do:</b> <code>${esc(n.action)}</code>${
    n.why ? ` — ${esc(n.why)}` : ""}</div>`;
}
async function releaseStep(id, round) {
  // Runs only the !release the task recorded; the request names nothing else.
  if (!confirm("Run the release this task left for you?\n\n"
             + "It is the same as typing the !release shown on the card. The "
             + "result is posted to the task's thread, and the task is done "
             + "only if the release goes out.")) return;
  await taskAction(id, "release", "", round);
}
function lastEvent(t) {
  // Why a task stopped is already on the record -- transition() writes the
  // reason into events -- the row just never showed it. Prefer the event that
  // put it in the state it is in; fall back to whatever happened last.
  const ev = t.events || [];
  const e = ev.filter(x => x.kind === t.state).slice(-1)[0] || ev.slice(-1)[0];
  return (e && e.detail) || "";
}
function taskBody(t) {
  // A title is the goal's first line cut at sixty characters. For a nightly
  // proposal that is the opening clause of two thousand words of evidence --
  // file names, line numbers, what done looks like -- and the row asks you to
  // spend a session on it or throw it away, so opening the row shows it all.
  const goal = (t.goal || "").trim();
  // A short goal is its own title; there is nothing behind it to open.
  // Research's findings are what you are deciding on, so they are behind it too.
  const said = hasFindings(t) && (t.result || {}).text
    ? `<div class="sect">findings</div><pre class="goal">${esc(t.result.text)}</pre>` : "";
  return (goal && goal !== (t.title || "").trim()
    ? `<pre class="goal">${esc(goal)}</pre>` : "") + said;
}
function taskDetail(t) {
  const why = t.state === "failed" ? lastEvent(t) : "";
  const body = taskBody(t);
  if (!body && !why) return "";
  return (why ? `<div class="why">${esc(why)}</div>` : "") + body;
}
// A row carries whether anything is behind its title (`more`) and why a failure
// stopped (`why`) -- board.panel_row -- rather than the goal and reply, which
// were 6 MB polled every five seconds to fill disclosures nobody had opened. A
// whole record, from a bot older than `slim`, is asked the same questions.
function rowMore(t) { return t.more !== undefined ? !!t.more : !!taskBody(t); }
function rowWhy(t) {
  return t.why !== undefined ? t.why : (t.state === "failed" ? lastEvent(t) : "");
}
function moreToggled(el, id) { if (el.open) openMore(id); }
async function openMore(id) {
  const box = document.getElementById("more-" + id);
  if (!box || box.dataset.loaded) return;
  const r = await taskCall({action: "task", id, full: true});
  if (!r.ok) { box.innerHTML = `<div class="hint">${esc(r.error || "bot offline")}</div>`; return; }
  box.innerHTML = taskBody(r.task) || `<div class="hint">nothing more to show</div>`;
  box.dataset.loaded = "1";
}
function landing(t) {
  // A task whose commits never reached the base must not read as plainly done.
  // The record is only written for projects that land their own work -- the
  // branch is the deliverable everywhere else, and a warning on every task
  // would hide the one that means something -- so anything present here is
  // worth showing, including the refusals that never reached git.
  const l = (t.result || {}).landing;
  if (!l) return "";
  if (l.landed)
    return `<div class="land ok">landed ${esc((l.head || "").slice(0, 8))}</div>`;
  if (l.stage === "in-progress") return `<div class="land">landing…</div>`;
  // Its own stage (ci.py): the rebased commit is on origin as silkworm/<id>,
  // and the base moves only once GitHub's runs on it are green.
  if (l.stage === "ci-wait")
    return `<div class="land ci">waiting for CI…${l.detail
      ? ` <span class="d">${esc(String(l.detail).slice(-200))}</span>` : ""}</div>`;
  if (l.stage === "ci-timeout")
    return `<div class="land bad">not landed (CI timed out) — Land again to resume waiting${
      l.detail ? `<div class="d">${esc(String(l.detail).slice(-300))}</div>` : ""}</div>`;
  const d = l.detail ? `<div class="d">${esc(String(l.detail).slice(-300))}</div>` : "";
  // Never a candidate (unverified, no suite) versus git asked and refused.
  // Only the second leaves a branch for anyone to do something about.
  // A task that found its job already done: not a failure to land anything.
  if (l.stage === "nothing-to-land")
    return `<div class="land ok">nothing to land — ${esc(l.detail || "")}</div>`;
  if (!l.eligible)
    return `<div class="land">not landed — ${esc(l.detail || l.stage || "?")}</div>`;
  // Its branch moved to a task catching it up with the base; that one has it.
  if (l.reworked_by)
    return `<div class="land">not landed (${esc(l.stage || "?")}) — handed to ${
      esc(l.reworked_by)} to catch up with the base</div>`;
  return `<div class="land bad">not landed (${esc(l.stage || "?")}) — ${
    esc(l.branch || "the branch")} is waiting for you${d}</div>`;
}
// Mirrors slacklinks.thread_link: without thread_ts and cid, Slack opens the
// app (its Home tab) rather than the thread.
function threadLink(key) {
  const [ch, ts] = key.split(":");
  return `https://slack.com/archives/${ch}/p${ts.replace(".", "")}?thread_ts=${ts}&cid=${ch}`;
}
function held(t) {
  // Said on the row itself, because approving or dismissing is the moment the
  // files in that checkout stop being anybody's business.
  const h = heldById[t.id];
  if (!h) return "";
  return ` · <span class="held" title="${esc(h.path)}\n\n${
    esc((h.files || []).join("\n"))}">🧰 checkout holds ${h.changes} uncommitted</span>`;
}
// Mirrors costs.fmt: what the task cost, its reviews included. A missing
// cost is unknown, never zero, so a total with a part missing is a floor
// and says so with "+"; one with nothing known at all is "$?".
function costText(t) {
  const c = t.cost_total;
  if (!c) return "";
  const usd = c.usd || 0;
  if (!usd && !c.complete) return ` · <span title="cost not recorded">$?</span>`;
  const s = usd >= 100 ? `$${Math.round(usd).toLocaleString("en-US")}` : `$${usd.toFixed(2)}`;
  return ` · <span title="${c.complete ? "this task and its reviews"
    : "a lower bound: some runs recorded no cost"} (API list-price equivalent, not billed)">${s}${c.complete ? "" : "+"}</span>`;
}
// Which rows and cards take a swipe: one rule for the task list and the
// board. A proposal, but not a review: a review is the machinery's, made
// queued for a task that is waiting on it, and a stray thumb should not be
// able to throw one away.
function swipeAttr(t) {
  return t.state === "proposed" && t.role !== "reviewer" ? ' data-swipe="1"' : "";
}
function taskButtons(t) {
  const b = [];
  if (t.state === "proposed") {
    b.push(`<button class="ghost" onclick="taskAction('${t.id}','accept')">Accept</button>`);
    b.push(`<button class="ghost" onclick="taskAction('${t.id}','dismiss')">Dismiss</button>`);
  } else if (t.state === "awaiting_approval") {
    b.push(`<button class="act" onclick="taskAction('${t.id}','approve')">Approve</button>`);
    b.push(`<button class="ghost" onclick="sendBack('${t.id}',false)">Send back…</button>`);
    b.push(`<button class="ghost" onclick="taskAction('${t.id}','dismiss')">Dismiss</button>`);
  } else if (t.findings) {         // research waiting on you: hasFindings(t)
    // Research waiting on you with its findings. Close ends it; Dig deeper
    // sends it back with your question; Discuss opens its thread in Slack,
    // linked the one way slacklinks builds every thread link.
    const n = t.needs_user || {};
    if (n.release)
      b.push(`<button class="act" title="!release ${esc(n.release)}" onclick="releaseStep('${t.id}','${esc(t.round || "")}')">Release</button>`);
    b.push(`<button class="act" onclick="closeFindings('${t.id}','${esc(t.round || "")}')">Close</button>`);
    b.push(`<button class="ghost" onclick="digDeeper('${t.id}','${esc(t.round || "")}')">Dig deeper…</button>`);
    if (t.thread)
      b.push(`<a class="ghost" target="_blank" href="${esc(t.thread_link || threadLink(t.thread))}">Discuss ↗</a>`);
    b.push(`<button class="ghost" onclick="taskAction('${t.id}','dismiss','','${esc(t.round || "")}')">Dismiss</button>`);
  } else if (t.state === "needs_input") {
    // A step the run left for you: run it from here when it is a release, or
    // say you took it. Answer still sends it back with something to go on.
    const n = t.needs_user || {};
    if (n.release)
      b.push(`<button class="act" title="!release ${esc(n.release)}" onclick="releaseStep('${t.id}')">Release</button>`);
    if (n.action)
      b.push(`<button class="ghost" title="you took the step; close it" onclick="taskAction('${t.id}','resolve')">Done</button>`);
    b.push(`<button class="ghost" onclick="sendBack('${t.id}',true)">Answer…</button>`);
    b.push(`<button class="ghost" onclick="taskAction('${t.id}','dismiss')">Dismiss</button>`);
  } else if (t.state === "failed") {
    // Not on a review its task no longer waits on (tasks.no_retry); the route
    // refuses on the same rule. Said instead, so the row is not a dead end.
    if (t.no_retry) b.push(`<span class="hint" title="${esc(t.no_retry)}">no retry: ${esc(t.no_retry)}</span>`);
    else b.push(`<button class="ghost" onclick="taskAction('${t.id}','retry')">Retry</button>`);
    b.push(`<button class="ghost" onclick="taskAction('${t.id}','dismiss')">Dismiss</button>`);
  } else if (t.state === "running") {
    // A running row used to offer nothing but Thread, which left the one
    // surface that lists running tasks unable to stop one: the only way in was
    // to open the anchor thread and type !stop. Said as "Stop" rather than
    // "Cancel" because it ends a live agent mid-sentence rather than dropping a
    // queue entry, and the toast reports which of those actually happened.
    b.push(`<button class="ghost" onclick="stopTask('${t.id}')">Stop agent…</button>`);
  } else if (t.state === "queued" || t.state === "blocked") {
    b.push(`<button class="ghost" onclick="taskAction('${t.id}','cancel')">Cancel</button>`);
  }
  // close the panel on the way, or the thread opens behind it
  if (t.thread) b.push(`<button class="ghost" onclick="toggleTasks();jumpTo('${t.thread}')">Thread</button>`);
  return b.join("");
}
async function renderTasks() {
  const list = document.getElementById("tlist");
  const project = document.getElementById("tproj").value;
  renderUnmerged();
  // Awaited, not fired off: a row has to say whether its checkout is still
  // holding work before it offers a button that makes that work unreachable.
  await renderHolding();
  const r = await taskRead(withTurns({action: taskView === "attention" ? "attention" : "list",
                                      project: project || undefined, slim: true}));
  if (!r.ok) { setHTML(list, `<div class="hint">${esc(r.error || "bot offline")}</div>`); return; }
  updateTaskBadge(r.counts);
  const spend = document.getElementById("spend");
  if (spend) setHTML(spend, r.spend_line ? `💰 ${esc(r.spend_line)} <a class="plink" role="link" onclick="openSpend()">by week →</a>` : "");
  r.tasks = r.tasks.filter(notGone);
  if (!r.tasks.length) {
    setHTML(list, taskView === "attention"
      ? `<div class="hint">Nothing needs you. 🎉</div>`
      : `<div class="hint">No tasks yet — file one from a project's board.</div>`);
    return;
  }
  drawKeyed(list, r.tasks.map(t => {
    const why = rowWhy(t), more = rowMore(t);
    // What is behind the title is fetched when the row is opened (openMore).
    const title = why || more
      ? `<details class="more" ontoggle="moreToggled(this,'${esc(t.id)}')"><summary>${esc(t.title)}</summary>${
          why ? `<div class="why">${esc(why)}</div>` : ""}${
          more ? `<div class="lazy" id="more-${esc(t.id)}"><div class="hint">loading…</div>${skel("lines")}</div>` : ""}</details>`
      : esc(t.title);
    return `<div class="task" data-task="${esc(t.id)}"${swipeAttr(t)}>
      <span class="st st-${esc(t.state)}">${esc(t.state)}</span>
      <span class="tt">${title}
        <div class="sub">${t.project ? `${projLink(t.project)} · ` : ""}${
          esc(t.id)} · ${esc(t.source)}${t.lens ? ` · lens: ${esc(t.lens)}` : ""}${t.attempts > 1 ? ` · attempt ${t.attempts}` : ""} · ${
          age(t.created)}${costText(t)}${held(t)}</div>${yoursToDo(t)}${findings(t)}${review(t)}${landing(t)}</span>
      <button class="ghost deskonly" onclick="openTaskPage('${esc(t.id)}')" title="Open its page beside this list (Enter)">Open ›</button>${taskButtons(t)}</div>`;
  }).join(""), ".task[data-task]", "data-task");
}
// Work that finished and never reached the base. Nothing in the dashboard
// mentioned branches at all, so eight completed tasks left eight unmerged
// commits and the board showed eight plain "done". Its own request rather than
// part of the task list, because the badge polls that every five seconds and
// this one asks git.
async function renderUnmerged() {
  const el = document.getElementById("unmerged");
  if (!el) return;
  const project = document.getElementById("tproj").value;
  const r = await taskCall({action: "unmerged", project: project || undefined});
  const rows = (r && r.unmerged) || [];
  if (!rows.length) { el.innerHTML = ""; return; }
  el.innerHTML = `<span class="nlabel">🌿 ${esc(r.summary || "")}</span>` +
    rows.map(b => {
      // null means git was asked for the count and would not answer. Shown
      // as "?" rather than dropped or zeroed: a branch nobody can measure is
      // still a branch nobody merged, and this panel is the only place it
      // gets named.
      const n = (b.commits === null || b.commits === undefined) ? "?" : b.commits;
      // A branch that exists only on a remote is real unmerged work, but
      // `git switch` will not find it under the bare name, so the name says
      // where it is.
      const where = (b.local === false && b.remote) ? esc(b.remote) + "/" : "";
      const tip = `${esc(b.title)}\n${esc(b.head)} · ${esc(b.id)} · ${
        esc(b.state)} · off ${esc(b.base)}${b.why ? "\n" + esc(b.why) : ""}${
        n === "?" ? "\ngit could not count its commits" : ""}${
        where ? "\nno local branch — only on " + esc(b.remote) : ""}\n${esc(b.repo)}`;
      const label = `${where}${esc(b.branch.replace(/^silkworm\//, ""))} <b>${n}</b>`;
      const name = b.thread
        ? `<button class="b" title="${tip}" onclick="toggleTasks();jumpTo('${esc(b.thread)}')">${label}</button>`
        : `<span class="b" title="${tip}">${label}</span>`;
      // Land: the same landing Approve starts (rebase, suite, merge, suite),
      // restoring the local branch from a remote copy when that is all there
      // is. Drop: delete the branch, tagging what no other ref holds first;
      // a remote-only copy is tagged as discarded, which takes it off here.
      // A stranded branch (an unreviewed role's, a dismissed or superseded
      // task's) gets Refile instead of Land, which would refuse it.
      return `<span class="ub">${name}`
        + (b.stranded
          ? `<button class="ghost" title="a new task takes the branch over, is reviewed and lands it" `
            + `onclick="if(confirm('Refile ${esc(b.branch)} to land? A new task takes it over, and is reviewed before it lands.'))taskAction('${esc(b.id)}','refile')">Refile</button>`
          : `<button class="ghost" title="rebase onto the base, test, merge, test" `
            + `onclick="taskAction('${esc(b.id)}','land')">Land</button>`)
        + `<button class="ghost" title="delete the branch; its commits are kept under a tag" `
        + `onclick="if(confirm('Drop ${esc(b.branch)}? Its commits are kept under a discarded/ tag.'))taskAction('${esc(b.id)}','drop')">Drop</button></span>`;
    }).join("");
}
// Checkouts that still hold uncommitted files. worktrees.py refuses to delete
// one, which is right, and said so only in a log line every half hour -- 508 of
// them over six days, for two trader checkouts nobody could see from here. Its
// own request for the same reason as the branch survey: it walks every worktree
// and asks git about each.
let heldById = {};
async function renderHolding() {
  const el = document.getElementById("holding");
  heldById = {};
  if (!el) return;
  const project = document.getElementById("tproj").value;
  // Swallowed, because renderTasks awaits this before drawing anything: a
  // blip on the survey must cost the marker on a row, never the list of rows.
  // Driving it against a rejecting fetch is how that was found.
  let r = null;
  try { r = await taskCall({action: "holding", project: project || undefined}); }
  catch (e) { r = null; }
  if (!r || r.ok === false) {
    // "Could not ask" is not "nothing held" -- `silkworm status` already draws
    // that line and the panel did not. A bot running older code answers
    // {ok: false, unknown action}, which read as an all-clear and quietly took
    // the marker off every row while leaving the buttons that act on them.
    el.innerHTML = `<span class="nlabel">🧰 could not ask whether any checkout `
      + `is holding uncommitted work${r && r.error ? ` — ${esc(r.error)}` : ""}</span>`;
    return;
  }
  const rows = r.holding || [];
  rows.forEach(h => { if (h.id) heldById[h.id] = h; });
  if (!rows.length) { el.innerHTML = ""; return; }
  el.innerHTML = `<span class="nlabel">🧰 ${esc(r.summary || "")}</span>` +
    rows.map(h => {
      // The file list is the point: a checkout held by a virtualenv and one
      // held by a script somebody wrote look identical as a count.
      const who = h.title || (h.known ? h.id : "no task on the board owns this");
      const tip = `${esc(who)}\n${esc(h.state || "unknown state")}${
        h.terminal ? " · finished, so nothing will ask about it again" : ""}\n${
        esc(h.path)}\non ${esc(h.branch || "?")}\n\n${esc((h.files || []).join("\n"))}`;
      const label = `${esc(h.name)} <b>${h.changes}</b>`;
      return h.thread
        ? `<button class="b" title="${tip}" onclick="toggleTasks();jumpTo('${esc(h.thread)}')">${label}</button>`
        : `<span class="b" title="${tip}">${label}</span>`;
    }).join("");
}
// `inboxNeed`: the bot's Needs-you count, sent with `counts` (null from a bot
// older than it, or one that could not build it).
function updateTaskBadge(counts, inboxNeed) {
  const need = ["proposed", "awaiting_approval", "needs_input", "failed"]
    .reduce((n, k) => n + ((counts || {})[k] || 0), 0);
  document.getElementById("taskbadge").textContent = need ? String(need) : "";
  needTasks = need;
  // Not a number: none this time, so not the last one either -- a count the
  // bot can no longer make must not hold the badge where it was.
  needServer = typeof inboxNeed === "number" ? inboxNeed : null;
  needServerAt = Date.now();
  for (const [id, at] of planClearing) if (at && at <= needServerAt) planClearing.delete(id);
  if (lastSessions) showUnreadTotal(lastSessions);
}
async function refreshTaskBadge() {
  // Polled with the session list: the counts alone, not two hundred tasks.
  let r = await taskRead(withTurns({action: "counts"}));
  // A bot older than `counts` refuses it; the whole list still has them.
  if (!r.ok) r = await taskCall(withTurns({action: "list"}));
  if (r.ok) updateTaskBadge(r.counts, r.need);
}
function toggleLearn() {
  const m = document.getElementById("learnmodal");
  const open = m.style.display !== "flex";
  showSheet(m, open);
  if (open) { skelIfEmpty(document.getElementById("llist"), "row", 4); document.getElementById("lscope").value = active ? active.cwd : ""; renderLearnings(); }
}
async function renderLearnings() {
  const r = await learnCall({action: "list"});
  const list = document.getElementById("llist");
  const items = r.learnings || [];
  if (!items.length) { list.innerHTML = `<div class="hint">No learnings yet — run a few sessions, then Harvest.</div>`; return; }
  list.innerHTML = items.map(x => {
    const on = x.enabled !== false;
    const src = x.source && x.source.includes(":")
      ? `<a href="${threadLink(x.source)}" target="_blank">source</a>` : "";
    return `<div class="lrow ${on ? "" : "off"}">
      <button class="tog" title="${on ? "disable" : "enable"}" onclick="toggleLearning('${x.id}', ${!on})">${on ? "🟢" : "⚪️"}</button>
      <span class="t ${x.type}">${x.type}</span>
      <span class="origin ${x.origin === "harvest" ? "harvest" : ""}">${x.origin === "harvest" ? "auto" : "manual"}</span>
      <span class="body">${esc(x.text)}<div class="scope">${x.scope ? "📁 " + esc(x.scope) : "🌍 global"} · ${x.id} ${src}</div></span>
      <button class="del" title="delete" onclick="delLearning('${x.id}')">✕</button></div>`;
  }).join("");
}
async function toggleLearning(id, enabled) {
  await learnCall({action: "toggle", id, enabled}); renderLearnings();
}
async function harvestNow(btn) {
  btn.disabled = true; btn.textContent = "✨ Harvesting…";
  const r = await learnCall({action: "harvest"});
  btn.disabled = false; btn.textContent = "✨ Harvest now";
  toast(r.ok ? `Harvested ${r.added} from ${r.scanned} sessions` : "Failed: " + (r.error || "unknown"));
  renderLearnings();
}
async function syncLearnings(btn) {
  btn.disabled = true; btn.textContent = "⇅ Syncing…";
  const r = await learnCall({action: "sync"});
  btn.disabled = false; btn.textContent = "⇅ Sync";
  toast(r.ok ? (r.note || "Synced") : "Sync: " + (r.error || "unknown"));
  renderLearnings();
}
async function addLearning() {
  const text = document.getElementById("ltext").value.trim();
  if (!text) return;
  const r = await learnCall({action: "add", type: document.getElementById("ltype").value,
    text, scope: document.getElementById("lscope").value.trim()});
  if (r.ok) { document.getElementById("ltext").value = ""; renderLearnings(); toast("Learning added"); }
  else toast("Failed: " + (r.error || "unknown"));
}
async function delLearning(id) {
  const r = await learnCall({action: "delete", id});
  if (r.ok) renderLearnings();
}

// --- the Playground ---
// Mocks agents published (`silkworm mock publish`, mocks.py), newest first,
// each opening over the whole screen and running live. A mock is untrusted
// code: it runs only in playFrame's iframe, sandboxed to scripts alone --
// never allow-same-origin, which would give it this page's origin, cookies
// and /api -- from /mocks/raw/, whose every response carries the CSP that
// blocks all its connections (visualizer.MOCK_CSP). Nothing of a mock is
// ever put into this page itself.
const MOCK_SANDBOX = "allow-scripts";
const MOCK_WIDTHS = {phone: 375, desktop: 1280};
let playAnswer = null, playProject = null, mockOpen = null, playAsk = 0;
function playIsOpen() { return panelOpen("playmodal"); }
function mockIsOpen() {
  const v = document.getElementById("mockview");
  return !!(v && v.classList && v.classList.contains("open"));
}
function togglePlay() {
  const m = document.getElementById("playmodal");
  const open = !playIsOpen();
  showSheet(m, open);
  if (open) { skelIfEmpty(document.getElementById("pllist"), "row", 3); refreshPlay(); }
}
function setPlayProject(v) { playProject = v === "*" ? null : v; drawPlay(); return refreshPlay(); }
async function refreshPlay() {
  const ask = ++playAsk;
  let a;
  try { a = await readJSON("/api/mocks"); }
  catch (e) { a = {ok: false, error: "the dashboard did not answer (" + (e && e.message || e) + ")", mocks: []}; }
  if (ask !== playAsk) return a;
  playAnswer = a || {ok: false, error: "no answer", mocks: []};
  drawPlay();
  return playAnswer;
}
function playMocks() {
  const all = (playAnswer && playAnswer.mocks) || [];
  return playProject === null ? all : all.filter(m => (m.project || "") === playProject);
}
function mockThreadTitle(key) {
  const s = key && lastSessions.find(x => x.key === key);
  return s && s.title ? s.title : "";
}
// "page" (a mock) or "model" (STL parts, drawn by the viewer: models.py).
function mockKind(m, ver) {
  const v = ver || ((m && m.versions) || [])[((m && m.versions) || []).length - 1] || {};
  return (v.kind || (m && m.kind)) === "model" ? "model" : "page";
}
function playCard(m) {
  const last = (m.versions || [])[m.versions.length - 1] || {};
  const n = (m.versions || []).length, c = (m.comments || []).length;
  const from = m.task ? m.task : m.thread ? (mockThreadTitle(m.thread) || "a thread") : "";
  const parts = (last.parts || []).length;
  const kind = mockKind(m) === "model" ? `<span class="pl-kind">🧊 3D model · ${parts} part${parts === 1 ? "" : "s"}</span>` : "";
  return `<button class="pl-card" data-mock="${esc(m.id)}" onclick="openMock(this.dataset.mock)">`
    + `<span class="t">${esc(m.title || m.id)}</span>${kind}`
    + `<span class="m">${esc(m.project || "no project")} · v${n} · ${age(m.updated || last.created || 0)}</span>`
    + `<span class="c">${n > 1 ? n + " versions" : "1 version"}${c ? " · 💬 " + c : ""}${from ? " · from " + esc(from) : ""}</span>`
    + `</button>`;
}
function drawPlay() {
  const a = playAnswer || {};
  const sel = document.getElementById("plproj");
  if (sel) {
    const opts = [["*", "All projects"]].concat((a.projects || []).map(p => [p, p || "No project"]));
    const want = playProject === null ? "*" : playProject;
    setHTML(sel, opts.map(([v, l]) => `<option value="${esc(v)}"${v === want ? " selected" : ""}>${esc(l)}</option>`).join(""));
    sel.value = want;
  }
  const list = playMocks();
  const cnt = document.getElementById("plcount");
  if (cnt) cnt.textContent = a.ok ? list.length + (list.length === 1 ? " mock" : " mocks") : "";
  const side = document.getElementById("snc-playground");
  if (side) side.textContent = "";
  const el = document.getElementById("pllist");
  if (!el) return;
  if (!a.ok) { setHTML(el, `<div class="hint">Can't read the mocks: ${esc(a.error || "unknown")}</div>`); return; }
  if (!list.length) {
    setHTML(el, `<div class="hint">${playProject === null ? "No mocks yet." : "No mocks in this project."} `
      + `An agent shares one with <code>silkworm mock publish &lt;file-or-dir&gt; --title "…"</code>.</div>`);
    return;
  }
  setHTML(el, `<div class="pl-grid">${list.map(playCard).join("")}</div>`);
}
// The frame a mock runs in: nothing else ever holds one.
// A model's viewer is the same frame, filling the stage.
function playFrame(url, w, model) {
  return `<iframe id="mvframe" sandbox="${MOCK_SANDBOX}" referrerpolicy="no-referrer" `
    + `src="${esc(url)}" title="${model ? "3D model" : "mock"}" style="width:${model ? "100%" : w + "px"}"></iframe>`;
}
async function openMock(id, v, w, comments) {
  if (!playAnswer || !(playAnswer.mocks || []).some(m => m.id === id)) await refreshPlay();
  const m = ((playAnswer && playAnswer.mocks) || []).find(x => x.id === id);
  if (!m) { toast("No mock " + id + " (unpublished, or another dashboard's)"); return; }
  const vs = (m.versions || []).map(x => x.v);
  const want = parseInt(v, 10);
  mockOpen = {id, v: vs.includes(want) ? want : vs[vs.length - 1],
              w: MOCK_WIDTHS[w] ? w : (desk() ? "desktop" : "phone")};
  const view = document.getElementById("mockview");
  view.classList.add("open");
  if (view.setAttribute) view.setAttribute("aria-hidden", "false");
  view.classList.toggle("comments", !!comments);
  mvSay("");
  drawMock(true);
}
function mockRec() {
  return mockOpen && ((playAnswer && playAnswer.mocks) || []).find(x => x.id === mockOpen.id);
}
function drawMock(reload) {
  const m = mockRec();
  if (!m) return;
  const ver = (m.versions || []).find(x => x.v === mockOpen.v) || {};
  document.getElementById("mvtitle").innerHTML = `${esc(m.title)} <span class="m">${esc(m.project || "no project")} · v${mockOpen.v}</span>`;
  setHTML(document.getElementById("mvver"), (m.versions || []).slice().reverse().map(x =>
    `<option value="${x.v}"${x.v === mockOpen.v ? " selected" : ""}>v${x.v} · ${age(x.created || 0)}</option>`).join(""));
  document.getElementById("mvver").value = String(mockOpen.v);
  for (const k of Object.keys(MOCK_WIDTHS)) {
    const b = document.getElementById("mvw-" + k);
    if (b) { b.className = k === mockOpen.w ? "on" : ""; if (b.setAttribute) b.setAttribute("aria-selected", String(k === mockOpen.w)); }
  }
  const task = ver.task || m.task, thread = ver.thread || m.thread;
  const links = [];
  if (task) links.push(`<a data-href="/?task=${encodeURIComponent(task)}" onclick="openFromMock(this.dataset.href)">task ${esc(task)}</a>`);
  if (thread) links.push(`<a data-href="/?thread=${encodeURIComponent(thread)}" onclick="openFromMock(this.dataset.href)">${esc(mockThreadTitle(thread) || "its thread")}</a>`);
  setHTML(document.getElementById("mvfrom"), links.length ? "made in " + links.join(" · ") : "made outside a thread");
  const notes = (m.comments || []).slice().reverse();
  setHTML(document.getElementById("mvnotes"), notes.length ? notes.map(c =>
    `<div class="mv-note"><span class="m">v${c.v} · ${age(c.at || 0)}</span>${esc(c.text || "")}</div>`).join("")
    : `<div class="hint">No comments yet.</div>`);
  const cc = document.getElementById("mvccount");
  if (cc) cc.textContent = (m.comments || []).length ? " (" + m.comments.length + ")" : "";
  const stage = document.getElementById("mvstage"), w = MOCK_WIDTHS[mockOpen.w];
  const model = mockKind(m, ver) === "model";
  document.getElementById("mockview").classList.toggle("model", model);
  setHTML(document.getElementById("mvstudio"), model && ver.studio ? studioButtons(ver) : "");
  const f = document.getElementById("mvframe");
  if (reload || !f || f.dataset.src !== ver.url) {
    // A model's frame is fed its parts once it asks (feedModel): set up
    // before the frame exists, so its first ask is never missed.
    modelFeed = model ? {ver, sent: false} : null;
    stage.innerHTML = playFrame(ver.url || "about:blank", w, model);
    const nf = document.getElementById("mvframe");
    if (nf) nf.dataset.src = ver.url || "";
  }
  fitMock();
}
// "Open in Bambu Studio": the model's parts as one .3mf (threemf.py), which
// Studio fetches itself from the link it is handed --
// bambustudioopen://<the .3mf's whole URL, encoded> is the scheme Studio
// registers on a Mac, the one MakerWorld's button uses. Studio asks first
// ("not from a trusted site") since this isn't MakerWorld; it never prints
// anything, the owner presses Print. Where Studio isn't (a phone, or no
// Studio), the .3mf downloads instead, for Studio to open later.
function studioLink(ver) {
  const base = typeof location !== "undefined" && location.origin ? location.origin : "";
  return "bambustudioopen://" + encodeURIComponent(base + ver.studio);
}
// Studio registers bambustudioopen:// on a Mac only; an iPad says "Macintosh"
// too, but has a touch screen and no Studio.
function studioHere() {
  const n = typeof navigator !== "undefined" ? navigator : {};
  return /Macintosh/.test(n.userAgent || "") && !((n.maxTouchPoints || 0) > 1);
}
function studioButtons(ver) {
  if (!studioHere())
    return `<a class="ghost" id="mvstudio-dl" href="${esc(ver.studio)}" download title="the parts as one .3mf project, for Bambu Studio on your computer">⬇ .3mf for Bambu Studio</a>`;
  return `<a class="act" id="mvstudio-open" href="${esc(studioLink(ver))}" title="opens the .3mf in Bambu Studio on this computer; you press Print">🖨 Open in Bambu Studio</a>`
    + `<a class="ghost" id="mvstudio-dl" href="${esc(ver.studio)}" download title="the parts as one .3mf project">⬇ .3mf</a>`;
}
// A model's viewer can fetch nothing (MOCK_CSP: connect-src 'none'; an
// opaque origin, no cookies). It asks this page, and this page -- only for
// the frame it drew, once per frame -- fetches the version's STL parts from
// /mocks/raw/ and hands them in. Nothing it sends back is ever acted on
// beyond that ask.
var modelFeed = null;     // var: applyTheme (run at load) may look before this line
function themeLight() {
  const t = theme();
  return t === "light" || (t === "auto" && typeof matchMedia === "function"
                           && matchMedia("(prefers-color-scheme: light)").matches);
}
async function feedModel(f, ver) {
  const win = f.contentWindow;
  if (!win) return;
  try {
    const parts = await Promise.all((ver.parts || []).map(async p => {
      const res = await fetch(p.url, {credentials: "same-origin"});
      if (!res.ok) throw new Error(`${p.name}: ${res.status}`);
      return {name: p.name, triangles: p.triangles, data: await res.arrayBuffer()};
    }));
    if (document.getElementById("mvframe") !== f) return;      // replaced meanwhile
    win.postMessage({type: "silkworm-model", theme: themeLight() ? "light" : "dark", parts},
                    "*", parts.map(p => p.data));
  } catch (e) {
    win.postMessage({type: "silkworm-model-error",
                     error: "The model's parts could not be read (" + (e && e.message || e) + ")."}, "*");
  }
}
function postModelTheme() {
  const f = document.getElementById("mvframe");
  if (f && f.contentWindow && modelFeed)
    f.contentWindow.postMessage({type: "silkworm-theme", theme: themeLight() ? "light" : "dark"}, "*");
}
if (typeof window !== "undefined" && window.addEventListener)
  window.addEventListener("message", e => {
    const f = document.getElementById("mvframe");
    if (!f || !modelFeed || modelFeed.sent || e.source !== f.contentWindow) return;
    if (!e.data || e.data.type !== "silkworm-model-ready") return;
    modelFeed.sent = true;
    feedModel(f, modelFeed.ver);
  });
// The frame at its width; narrower than that, scaled down to fit the stage
// (a 1280 layout on a phone), never stretched.
function fitMock() {
  const f = document.getElementById("mvframe"), stage = document.getElementById("mvstage");
  if (!f || !stage || !mockOpen) return;
  if (modelFeed) {                       // a model: the whole stage, unscaled
    Object.assign(f.style, {width: "100%", height: "100%", transform: "none", marginRight: "0", marginBottom: "0"});
    return;
  }
  const w = MOCK_WIDTHS[mockOpen.w];
  const pad = phone() ? 0 : 24;
  const room = Math.max(1, (stage.clientWidth || w) - pad), tall = Math.max(200, (stage.clientHeight || 600) - pad);
  const k = Math.min(1, room / w);
  f.style.width = w + "px";
  f.style.height = Math.round(tall / k) + "px";
  f.style.transform = k < 1 ? `scale(${k})` : "none";
  // A scaled element keeps its layout box: what it would have taken unscaled.
  f.style.marginRight = k < 1 ? Math.round(w * k - w) + "px" : "0";
  f.style.marginBottom = k < 1 ? Math.round(tall - tall / k) + "px" : "0";
}
if (typeof window !== "undefined" && window.addEventListener)
  window.addEventListener("resize", () => { if (mockIsOpen()) fitMock(); });
function setMockWidth(w) { if (mockOpen && MOCK_WIDTHS[w]) { mockOpen.w = w; drawMock(false); } }
function setMockVersion(v) { if (mockOpen) { mockOpen.v = parseInt(v, 10); drawMock(true); } }
function toggleMockComments() {
  const view = document.getElementById("mockview");
  view.classList.toggle("comments");
  fitMock();
  if (view.classList.contains("comments")) { const t = document.getElementById("mvtext"); if (t && t.focus && !phone()) t.focus(); }
}
function closeMock() {
  const view = document.getElementById("mockview");
  if (!view) return;
  view.classList.remove("open", "comments");
  if (view.setAttribute) view.setAttribute("aria-hidden", "true");
  // The mock stops running: its frame goes with the view.
  const stage = document.getElementById("mvstage");
  if (stage) stage.innerHTML = "";
  mockOpen = null;
  modelFeed = null;
  modelAsk++;                             // a model still opening is not shown now
  view.classList.remove("model", "opening");
}
// A .scad or .stl chip pressed: the Playground's viewer opens at once on a
// progress state, and the dashboard (POST /api/models: its token, cross-site
// and owner checks; never anything the mock frame can reach) has the bot open
// the file as a model -- the one published from these bytes, else rendered
// with OpenSCAD and published now. Then the model's viewer; or OpenSCAD's
// own words where it failed. A later press, or closing, outdates this one.
let modelAsk = 0;
function modelStage(html) {
  const view = document.getElementById("mockview");
  view.classList.add("open", "model", "opening");
  view.classList.remove("comments");
  if (view.setAttribute) view.setAttribute("aria-hidden", "false");
  setHTML(document.getElementById("mvstudio"), "");
  setHTML(document.getElementById("mvfrom"), "");
  setHTML(document.getElementById("mvver"), "");
  setHTML(document.getElementById("mvstage"), html);
}
async function openModelFile(path, task) {
  if (!path) return;
  const ask = ++modelAsk;
  const name = String(path).split("/").pop().replace(/^\d+-(unsent-)?/, "");
  closeMock();
  modelAsk = ask;
  document.getElementById("mvtitle").innerHTML = `${esc(name)} <span class="m">3D model</span>`;
  modelStage(`<div class="mv-busy" role="status"><span class="tdots" aria-hidden="true"><i></i><i></i><i></i></span>`
    + `<span>Opening ${esc(name)}… <span class="m">a .scad renders with OpenSCAD first; that can take a while</span></span></div>`);
  let r;
  try {
    r = await (await fetch("/api/models", {method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({path, task: task || ""})})).json();
  } catch (e) {
    r = {ok: false, error: "the dashboard did not answer (" + (e && e.message || e) + ")"};
  }
  if (ask !== modelAsk) return r;          // closed, or another pressed meanwhile
  const view = document.getElementById("mockview");
  if (r && r.ok) {
    view.classList.remove("open", "opening");
    await openMock(r.id, r.version);
    return r;
  }
  r = r || {ok: false, error: "no answer"};
  const dl = `/download?path=${encodeURIComponent(path)}`;
  modelStage(`<div class="mv-err" role="alert"><h3>Couldn't open ${esc(name)}</h3><p>${esc(r.error || "unknown")}</p>`
    + (r.output ? `<div class="m">OpenSCAD said:</div><pre class="mv-out">${esc(r.output)}</pre>` : "")
    + `<div class="acts"><button class="ghost" data-path="${esc(path)}" data-task="${esc(task || "")}" `
    + `onclick="openModelFile(this.dataset.path, this.dataset.task)">↻ Try again</button>`
    + `<a class="ghost" href="${esc(dl)}" download="${esc(name)}">⬇ Download</a></div></div>`);
  return r;
}
function openFromMock(href) {
  closeMock();
  if (playIsOpen()) togglePlay();
  openTarget(href);
}
// Your note: kept on the mock, and posted into the thread that made it --
// through /api/send, the dashboard's own send, so it is a message there like
// any you type.
// Said in the comments panel: the toast sits under the open mock.
function mvSay(msg) { const el = document.getElementById("mvstatus"); if (el) el.textContent = msg; }
async function sendMockComment() {
  const m = mockRec(), box = document.getElementById("mvtext"), btn = document.getElementById("mvsend");
  const text = box ? box.value.trim() : "";
  if (!m || !text) return;
  btn.disabled = true; mvSay("Sending…");
  try {
    let r;
    try {
      const res = await fetch("/api/mocks", {method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({action: "comment", id: m.id, v: mockOpen.v, text})});
      r = await res.json();
    } catch (e) { r = {ok: false, error: "could not reach the dashboard"}; }
    if (!r.ok) { mvSay("Not saved: " + (r.error || "unknown")); return; }
    // Only the thread the bot names: it blanks one that is now the
    // operator's, so the mock's own record must not stand in for it.
    const thread = r.thread || "";
    if (thread) {
      // Your words and the mock's id -- never its title, which the agent
      // chose -- and sent without your grant (mock_comment; see /api/send).
      const sent = await sendOnce({key: thread, client_id: newClientId(), mock_comment: true,
        text: `💬 Comment on ${mockKind(m) === "model" ? "3D model" : "mock"} ${m.id} v${mockOpen.v} (Playground):\n\n${text}`});
      mvSay(sent.ok ? "Comment sent to its thread" : "Saved, but not sent to the thread: " + (sent.error || "unknown"));
    } else mvSay("Saved (no thread made this mock, so it went nowhere else)");
    box.value = "";
    await refreshPlay();
    drawMock(false);
  } finally { btn.disabled = false; }
}
if (typeof document !== "undefined" && document.addEventListener)
  document.addEventListener("keydown", e => {
    if (e.key === "Escape" && mockIsOpen() && !typingIn(e.target)) { e.preventDefault(); closeMock(); if (desk()) deskSync(); }
  });

// --- trader ---
// Read-only: trader's scripts/trader_status.py prints one status document, the
// server runs it (cached a minute) and this only draws it. Nothing here posts
// to trader, and nothing on the view acts on it -- except the Settings tab
// (stSave), which saves the owner's own values into trader's .env.
// The document: {v:1, generated_at, verdict, sections:{summary, sleeves, gate,
// universe, dispatches, fills, jobs, freshness, health, host, shadow, env},
// watch?}. Each section has status (ok/warn/bad/unknown), reason, source,
// as_of. The view reads these optional fields when present, and says
// "unknown" -- never a default number -- when one is missing:
//   verdict: "ok"|... or {status, headline, lines:[...], look_at:[...]}
//   sections.summary: book_total, doing:[...]
//   sections.sleeves: sleeves:[{name, label, alloc, leverage, net_liq, cash,
//     cash_pct, holds, doing, drawdown, peak}], halt, target, peak_note
//   watch: [{id, status, label, reason}] (or {id: {...}}), or per section
//     sections.<s>.watch: {id: {...}}, for the ten tiles in TRADER_WATCH.
const TRADER_STATES = {ok: ["✓", "OK"], warn: ["!", "look at"], bad: ["✕", "not OK"], unknown: ["?", "unknown"]};
// The resilience audit's ten "what to watch" items (tsk_6949469ad6 §4), each
// with the section that would carry it.
const TRADER_WATCH = [
  ["daemon", "Daemon running = what's on disk?", "host"],
  ["dispatch", "Last dispatch", "dispatches"],
  ["guards", "Sleeve guards", "sleeves"],
  ["equity", "Equity snapshot", "freshness"],
  ["bars", "Bar freshness", "freshness"],
  ["jobs", "Scheduled jobs", "jobs"],
  ["gateway", "IB Gateway", "host"],
  ["alerts", "Alert delivery", "health"],
  ["backups", "Backups", "host"],
  ["uptime", "Mini uptime", "host"],
];
const TRADER_POLL_MS = 60000;
let traderAsk = 0;
function trStatus(s) { return Object.prototype.hasOwnProperty.call(TRADER_STATES, s) ? s : "unknown"; }
// A status is always its icon and words, never colour alone.
function trBadge(status, label) {
  const s = trStatus(status), [icon, word] = TRADER_STATES[s];
  const text = String(label == null || label === "" ? word : label);
  return `<span class="tr-st ${s}" title="${esc(word)}"><span aria-hidden="true">${icon}</span> ${esc(text)}</span>`;
}
const trNum = v => typeof v === "number" && isFinite(v);
const trMoney = v => trNum(v) ? "$" + Math.round(v).toLocaleString("en-US") : "—";
const trPct = (v, d) => trNum(v) ? (v * 100).toFixed(d == null ? 1 : d) + "%" : "—";
const trStr = v => v == null ? "" : typeof v === "string" ? v : Array.isArray(v) ? v.join(", ") : String(v);
function trWhen(iso) {
  const t = Date.parse(iso || "");
  return isNaN(t) ? null : t / 1000;
}
// An ISO time as "Wed Nov 18 15:09" in this device's zone; anything else as given.
function trFmt(v) {
  const t = trWhen(typeof v === "string" ? v : "");
  if (t == null) return trStr(v);
  const d = new Date(t * 1000), p = n => String(n).padStart(2, "0");
  return ["Sun","Mon","Tue","Wed","Thu","Fri","Sat"][d.getDay()] + " "
    + ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"][d.getMonth()]
    + " " + d.getDate() + " " + p(d.getHours()) + ":" + p(d.getMinutes());
}
function trAgeWords(sec) {
  if (sec == null) return "unknown";
  return dur(Math.max(0, Math.round(sec))) + " old";
}
function trVerdict(doc) {
  const v = doc.verdict, o = v && typeof v === "object" ? v : {status: v};
  const s = trStatus(o.status);
  const head = o.headline || {ok: "Trading normally", warn: "Trading, with things to look at",
    bad: "Not OK", unknown: "Status unknown"}[s];
  const lines = (Array.isArray(o.lines) ? o.lines : o.lines ? [o.lines] : []).map(l => `<p>${esc(trStr(l))}</p>`);
  const look = Array.isArray(o.look_at) ? o.look_at : o.look_at ? [o.look_at] : [];
  if (look.length) lines.push(`<p><b>Look at:</b> ${look.map(x => esc(trStr(x))).join("; ")}</p>`);
  if (!lines.length) {
    const sm = (doc.sections || {}).summary;
    if (sm && sm.reason) lines.push(`<p>${esc(trStr(sm.reason))}</p>`);
  }
  // The headline at full size and wrapping, its icon and status word before it.
  const [icon, word] = TRADER_STATES[s];
  return `<div class="tr-verdict ${s}"><h3><span class="tr-st ${s}" title="${esc(word)}"><span aria-hidden="true">${icon}</span> ${esc(word)}</span> ${esc(trStr(head))}</h3>${lines.join("")}</div>`;
}
function trSleeves(doc) {
  const sl = (doc.sections || {}).sleeves || {};
  return Array.isArray(sl.sleeves) ? sl.sleeves.filter(x => x && typeof x === "object") : [];
}
function trBook(doc) {
  const sec = doc.sections || {}, sm = sec.summary || {}, rows = trSleeves(doc);
  let total = trNum(sm.book_total) ? sm.book_total : trNum((sec.sleeves || {}).book_total) ? sec.sleeves.book_total : null;
  if (total == null && rows.length && rows.every(r => trNum(r.net_liq)))
    total = rows.reduce((a, r) => a + r.net_liq, 0);
  const body = rows.map(r => {
    const alloc = (trNum(r.alloc) ? trPct(r.alloc, 0) : "—") + (trNum(r.leverage) ? ` · ${r.leverage.toFixed(1)}x` : "");
    const cp = trNum(r.cash_pct) ? r.cash_pct : trNum(r.cash) && trNum(r.net_liq) && r.net_liq ? r.cash / r.net_liq : null;
    const cash = trNum(cp) ? trPct(cp, 0) + (trNum(r.cash) ? `<div class="sub">${trMoney(r.cash)}</div>` : "") : "—";
    const doing = trStr(r.doing) || trStr(r.holds) || "—";
    // What it holds goes under its name: a fifth column left no room for a
    // long sleeve name on a phone or in a third of a laptop's width.
    return `<tr><td class="tr-sl">${esc(trStr(r.label || r.name) || "?")}<div class="sub">${esc(doing)}</div></td>`
      + `<td class="r tr-nw">${alloc}</td><td class="r">${trMoney(r.net_liq)}</td><td class="r">${cash}</td></tr>`;
  }).join("");
  const asOf = sm.as_of || (sec.sleeves || {}).as_of;
  const sub = [rows.length ? `${rows.length} sleeve${rows.length === 1 ? "" : "s"}` : "no sleeves reported",
    asOf ? "as of " + trFmt(asOf) : ""].filter(Boolean).join(" · ");
  return `<div class="tr-card"><h4>Book</h4><div class="tr-big">${trMoney(total)}</div>`
    + `<div class="sub">${esc(sub)}</div>`
    + (rows.length ? `<table><tr><th>sleeve</th><th class="r">alloc</th><th class="r">net liq</th><th class="r">cash</th></tr>${body}</table>`
                   : `<p class="sub">${trBadge("unknown", "no sleeve data")} ${esc(trStr((sec.sleeves || {}).reason))}</p>`)
    + `</div>`;
}
function trDrawdown(doc) {
  const sl = (doc.sections || {}).sleeves || {}, rows = trSleeves(doc);
  const halt = trNum(sl.halt) ? sl.halt : 0.40, target = trNum(sl.target) ? sl.target : 0.34;
  const scale = Math.max(0.5, halt * 1.25);
  const pos = v => Math.min(100, Math.max(0, v / scale * 100)).toFixed(1) + "%";
  const meters = rows.map(r => {
    const name = esc(trStr(r.name || r.label) || "?");
    if (!trNum(r.drawdown))
      return `<div class="tr-dd"><div class="top"><b>${name}</b>${trBadge("unknown", "drawdown unknown")}</div>`
        + `<div class="tr-meter" role="img" aria-label="drawdown unknown"><u style="left:${pos(target)}"></u><b style="left:${pos(halt)}"></b></div></div>`;
    const left = halt - r.drawdown;
    const st = left <= 0 ? "bad" : r.drawdown >= target ? "warn" : "ok";
    const words = left <= 0 ? "at or past the halt" : `${(left * 100).toFixed(1)}pp to the halt`;
    return `<div class="tr-dd"><div class="top"><b>${name}</b><span class="mono">${trPct(r.drawdown)} from peak ${trMoney(r.peak)}</span></div>`
      + `<div class="tr-meter" role="img" aria-label="${esc(trPct(r.drawdown))} drawdown, halt at ${esc(trPct(halt, 0))}">`
      + `<i style="width:${pos(r.drawdown)}"></i><u style="left:${pos(target)}"></u><b style="left:${pos(halt)}"></b></div>`
      + `<div class="sub">${trBadge(st, words)} · amber tick = ${trPct(target, 0)} target, red = ${trPct(halt, 0)} halt</div></div>`;
  }).join("");
  const note = sl.peak_note || "Peak is the in-memory one, re-seeded each restart (DURABLE_PEAK is off), so this can understate the true drawdown.";
  // Not in the document: say whose figures the lines are.
  const levels = trNum(sl.halt) && trNum(sl.target) ? ""
    : "The halt and target lines are the design's 40% and 34%; trader_status.py doesn't report them.";
  return `<div class="tr-card"><h4>Drawdown vs the ${trPct(halt, 0)} halt</h4>`
    + (meters || `<p class="sub">${trBadge("unknown", "no sleeve data")}</p>`)
    + `<div class="tr-note">${esc(trStr(note))}${levels ? " " + esc(levels) : ""}</div></div>`;
}
function trDoing(doc) {
  const sec = doc.sections || {}, sm = sec.summary || {};
  let lines = Array.isArray(sm.doing) ? sm.doing : sm.doing ? [sm.doing] : [];
  if (!lines.length) lines = ["gate", "universe", "dispatches"].map(k => sec[k] && sec[k].reason ? `${k}: ${trStr(sec[k].reason)}` : "").filter(Boolean);
  const body = lines.length ? lines.map(l => `<p>${esc(trStr(l))}</p>`).join("")
    : `<p class="sub">${trBadge("unknown", "not reported")}</p>`;
  return `<div class="tr-card"><h4>What it's doing</h4>${body}</div>`;
}
// A tile's own entry: top-level watch (a list or a map), else the section's.
function trWatchItem(doc, id, sec) {
  const w = doc.watch;
  if (Array.isArray(w)) { const x = w.find(t => t && t.id === id); if (x) return x; }
  else if (w && typeof w === "object" && w[id]) return w[id];
  const s = (doc.sections || {})[sec];
  return s && s.watch && typeof s.watch === "object" && s.watch[id] ? s.watch[id] : null;
}
function trWatch(doc) {
  return TRADER_WATCH.map(([id, title, sec], i) => {
    const it = trWatchItem(doc, id, sec);
    let badge, reason;
    if (it) { badge = trBadge(it.status, it.label); reason = trStr(it.reason); }
    else {
      // Not reported on its own: say so, with what its section says, and no
      // colour borrowed from a section that may be about something else.
      const s = (doc.sections || {})[sec];
      badge = trBadge("unknown", "not reported");
      reason = s && s.reason ? `${sec}: ${trStr(s.reason)}` : `no ${sec} section`;
    }
    return `<div class="tr-w" data-watch="${id}"><div class="k">${i + 1}. ${esc(title)}</div>${badge}<span class="sub">${esc(reason)}</span></div>`;
  }).join("");
}
function trDoc(doc, tab) {
  const draw = TRADER_TAB_DRAW[trTabName(tab)];
  if (draw) return draw(doc);
  return trVerdict(doc)
    + `<div class="tr-grid">${trBook(doc)}${trDrawdown(doc)}${trDoing(doc)}</div>`
    + `<h4 class="tr-h">What to watch (resilience audit, tsk_6949469ad6)</h4>`
    + `<div class="tr-watch">${trWatch(doc)}</div>`;
}
// --- the drill-down tabs: Sleeves, Activity, Plumbing, Shadow ---
// Drawn from the same document as the summary. They read these optional
// fields, and say "not reported" (with the section's own reason) when a
// section or field is missing -- never a default number:
//   sections.sleeves.sleeves[]: history:[{date, net_liq, drawdown}] (null =
//     a NaN row), positions:[{symbol, qty, avg_cost, mark, upnl}],
//     state_as_of; sections.sleeves.history_note
//   sections.gate: on, since, ratio, ma, margin, window, history:[{date,
//     ratio, ma}], note
//   sections.universe: running/disk:{mode, decided, n, fresh}, going_in:[],
//     going_out:[], next_restart, last_rebalance
//   sections.dispatches: slots:[{at, slot, live, quotes, fallback, dropped,
//     orders, skipped, note}], events:[{at, level, text}], note
//   sections.fills: fills:[{at, sleeve, side, symbol, qty, price}],
//     rejections:[{kind: rejected|trimmed, at, text}], rejections_note
//   sections.host: daemon:{pid, since, head, commits_since, env_edited,
//     env_after_start}, next_restart, gateway:{listening, addr}, boot,
//     disk_free_gb, backups:[{name, at, age_days, status}], off_box,
//     last_page:{at, via}
//   sections.freshness: groups:[{name, label, n, oldest, newest, status,
//     note}], integrity, equity:{newest, nan_rows}
//   sections.jobs: jobs:[{label, schedule, last_ran, exit, running, missed,
//     note}], note
//   sections.health: checks:[name], runs:[{at, checks:{name: ok|fail}}], note
//   sections.env: keys:[{key, value}] (a secret's value is "(set)")
//   sections.shadow: c1:{label, status, start, end, days, report_at,
//     series:[{date, shadow, backtest}], series_note, stats:[{name, total,
//     vol, max_dd}], correlation, tracking_error, note}, blend:{status, label, reason, last}
const TRADER_TABS = [["summary", "Summary"], ["sleeves", "Sleeves"], ["activity", "Activity"],
  ["plumbing", "Plumbing"], ["shadow", "Shadow"], ["research", "Research"], ["companies", "Companies"], ["settings", "Settings"]];
const trList = v => Array.isArray(v) ? v.filter(x => x != null) : [];
const trObj = v => v && typeof v === "object" && !Array.isArray(v) ? v : {};
const trSec = (doc, k) => trObj((trObj(doc).sections || {})[k]);
const trCell = v => v == null || v === "" ? "—" : esc(trStr(v));
function trSigned(v, d) {
  if (!trNum(v)) return "—";
  const t = Math.abs(v * 100).toFixed(d == null ? 1 : d), zero = Number(t) === 0;
  return (zero ? "" : v > 0 ? "+" : "−") + t + "%";
}
const trFix = (v, d) => trNum(v) ? v.toFixed(d) : "—";
// A table's time: "Nov 18 13:00" in this device's zone, kept on one line.
function trShort(v) { const f = trFmt(v); return /^[A-Z][a-z]{2} [A-Z]/.test(f) ? f.slice(4) : f; }
// A section, or a field of one, that isn't there: said, with the section's reason.
// A section trader_status.py could only give as a status and reason (its
// _unknown/guard() shape, or a path with nothing to measure): say that, not a
// card of "unknown" rows.
function trBare(doc, k, keys) {
  const s = trSec(doc, k);
  if (!Object.keys(s).length || keys.some(x => s[x] !== undefined)) return "";
  // The card's title already carries the section's status badge.
  return `<p>${esc(trStr(s.reason) || "no " + k + " data")}</p>`;
}
function trMissing(doc, k, what) {
  const s = (trObj(doc).sections || {})[k];
  const why = s && s.reason ? `${k}: ${trStr(s.reason)}`
    : s && typeof s === "object" ? `the ${k} section has no such field` : `no ${k} section`;
  return `<p class="sub">${trBadge("unknown", (what || k) + " not reported")} ${esc(why)}</p>`;
}
// Its own words for a section, next to its card title.
function trSecBadge(doc, k) {
  const s = (trObj(doc).sections || {})[k];
  return s ? trBadge(s.status, TRADER_STATES[trStatus(s.status)][1]) : trBadge("unknown", "not reported");
}
function trScroll(table) { return `<div class="tr-x">${table}</div>`; }
// A line chart as SVG. rows: [{x, y}] (y null = a NaN row, marked in red and
// left as a gap); opts: fmt (a y value as text), ref and refLabel (a dashed red
// line, e.g. the halt), y2 (a second, dashed series) and y2Label. Each point
// carries its words in data-tip (the hover tooltip) and a <title>.
function trChart(rows, opts) {
  opts = opts || {};
  const W = 520, H = 150, L = 46, R = 8, T = 8, B = 20;
  const fmt = opts.fmt || (v => trNum(v) ? Math.round(v).toLocaleString("en-US") : "—");
  const ys = [];
  rows.forEach(r => { if (trNum(r.y)) ys.push(r.y); if (trNum(r.y2)) ys.push(r.y2); });
  if (trNum(opts.ref)) ys.push(opts.ref);
  if (!rows.length || !ys.length)
    return `<div class="tr-chart empty">${trBadge("unknown", "no points to draw")}</div>`;
  let lo = Math.min(...ys), hi = Math.max(...ys);
  if (hi === lo) { hi += Math.abs(hi) * 0.01 || 1; lo -= Math.abs(lo) * 0.01 || 1; }
  const pad = (hi - lo) * 0.06; lo -= pad; hi += pad;
  const n = rows.length, step = n > 1 ? (W - L - R) / (n - 1) : 0;
  const X = i => n > 1 ? L + i * step : (L + W - R) / 2;
  const Y = v => T + (hi - v) / (hi - lo) * (H - T - B);
  const path = key => {
    let d = "", pen = false;
    rows.forEach((r, i) => {
      if (!trNum(r[key])) { pen = false; return; }
      d += (pen ? "L" : "M") + X(i).toFixed(1) + " " + Y(r[key]).toFixed(1);
      pen = true;
    });
    return d;
  };
  const bw = Math.max(2, Math.min(8, step || 8));
  const isNan = r => r.nan !== undefined ? !!r.nan : r.y == null;
  const nan = rows.map((r, i) => isNan(r)
    ? `<rect class="nan" x="${(X(i) - bw / 2).toFixed(1)}" y="${T}" width="${bw.toFixed(1)}" height="${H - T - B}"></rect>` : "").join("");
  const grid = [hi - pad, (hi + lo) / 2, lo + pad].map(v =>
    `<line class="g" x1="${L}" x2="${W - R}" y1="${Y(v).toFixed(1)}" y2="${Y(v).toFixed(1)}"></line>`
    + `<text class="ax" x="${L - 4}" y="${(Y(v) + 3).toFixed(1)}" text-anchor="end">${esc(fmt(v))}</text>`).join("");
  const ref = trNum(opts.ref)
    ? `<line class="ref" x1="${L}" x2="${W - R}" y1="${Y(opts.ref).toFixed(1)}" y2="${Y(opts.ref).toFixed(1)}"></line>`
      + `<text class="reft" x="${W - R}" y="${(Y(opts.ref) - 3).toFixed(1)}" text-anchor="end">${esc(trStr(opts.refLabel))}</text>` : "";
  const lastI = rows.map(r => trNum(r.y)).lastIndexOf(true);
  const dot = lastI >= 0 ? `<circle class="dot" cx="${X(lastI).toFixed(1)}" cy="${Y(rows[lastI].y).toFixed(1)}" r="2.5"></circle>` : "";
  const hit = rows.map((r, i) => {
    const words = trStr(r.x) + " · " + (isNan(r) ? "NaN row (no value recorded)" : r.y == null ? "not reported" : fmt(r.y))
      + (opts.y2 && r.y2 !== undefined ? ` · ${trStr(opts.y2Label)} ${fmt(r.y2)}` : "");
    const x0 = n > 1 ? X(i) - step / 2 : L, w = n > 1 ? step : W - L - R;
    return `<rect class="hit" x="${x0.toFixed(1)}" y="0" width="${w.toFixed(1)}" height="${H}" data-tip="${esc(words)}"><title>${esc(words)}</title></rect>`;
  }).join("");
  const xl = `<text class="ax" x="${L}" y="${H - 5}">${esc(trStr(rows[0].x))}</text>`
    + (n > 1 ? `<text class="ax" x="${W - R}" y="${H - 5}" text-anchor="end">${esc(trStr(rows[n - 1].x))}</text>` : "");
  const label = esc(trStr(opts.label || "chart"));
  return `<svg class="tr-chart" viewBox="0 0 ${W} ${H}" role="img" aria-label="${label}">${grid}${nan}${ref}`
    + (opts.y2 ? `<path class="l2" d="${path("y2")}"></path>` : "")
    + `<path class="l" d="${path("y")}"></path>${dot}${hit}${xl}</svg>`;
}
// A chart's rows as a table, folded under it.
function trTable(head, rows) {
  if (!rows.length) return "";
  return `<details class="tr-tbl"><summary>table</summary>${trScroll(`<table><tr>${head.map((h, i) =>
    `<th${i ? ' class="r"' : ""}>${esc(h)}</th>`).join("")}</tr>${rows.map(r => `<tr${r.nan ? ' class="tr-nanrow"' : ""}>`
    + r.cells.map((c, i) => `<td${i ? ' class="r"' : ""}>${c}</td>`).join("") + "</tr>").join("")}</table>`)}</details>`;
}
function trSleeveCard(doc, r, halt) {
  const hist = trList(r.history).filter(h => typeof h === "object");
  const nanRows = hist.filter(h => !trNum(h.net_liq)).length;
  const head = `<h4 class="tr-name"><b>${esc(trStr(r.label || r.name) || "?")}</b>`
    + (r.label && r.name ? ` · ${esc(trStr(r.name))}` : "") + `</h4>`;
  const sub = [trNum(r.alloc) ? trPct(r.alloc, 0) + " of capital" : "", trNum(r.leverage) ? r.leverage.toFixed(1) + "x" : "",
    r.state_as_of ? "state file " + trFmt(r.state_as_of) : ""].filter(Boolean).join(" · ");
  const nums = `<div class="tr-nums"><div><div class="sub">net liq</div><div class="tr-big">${trMoney(r.net_liq)}</div></div>`
    + `<div><div class="sub">cash</div><div class="tr-big">${trMoney(r.cash)}</div></div>`
    + `<div><div class="sub">from peak</div><div class="tr-big">${trNum(r.drawdown) ? trSigned(-r.drawdown) : "—"}</div></div></div>`;
  let charts;
  if (!hist.length) charts = `<p class="sub">${trBadge("unknown", "history not reported")}</p>`;
  else {
    const nl = hist.map(h => ({x: h.date, y: trNum(h.net_liq) ? h.net_liq : null}));
    const dd = hist.map(h => ({x: h.date, y: trNum(h.drawdown) ? -h.drawdown * 100 : null, nan: !trNum(h.net_liq)}));
    const pctFmt = v => trNum(v) ? v.toFixed(0) + "%" : "—";
    const drawn = nanRows < hist.length;
    charts = `<p class="sub">Net liq, daily snapshots${nanRows ? ` · ${trBadge("bad", nanRows + " NaN row" + (nanRows === 1 ? "" : "s"))}${drawn ? " marked red" : ""}` : ""}</p>`
      + trChart(nl, {label: `${trStr(r.label || r.name)} net liq`})
      + `<p class="sub">Drawdown from the snapshots' running peak (dashed red = the ${trPct(halt, 0)} halt)</p>`
      + trChart(dd, {label: `${trStr(r.label || r.name)} drawdown`, fmt: pctFmt, ref: -halt * 100,
                     refLabel: `halt −${trPct(halt, 0)}`})
      + trTable(["date", "net liq", "drawdown"], hist.map(h => ({nan: !trNum(h.net_liq),
          cells: [esc(trStr(h.date)), trNum(h.net_liq) ? trMoney(h.net_liq) : trBadge("bad", "NaN"), trNum(h.drawdown) ? trSigned(-h.drawdown) : "—"]})));
  }
  let pos;
  if (!Array.isArray(r.positions)) pos = `<p class="sub">${trBadge("unknown", "positions not reported")}</p>`;
  else if (!r.positions.length) pos = `<p class="sub">no positions: all cash</p>`;
  else pos = trScroll(`<table><tr><th>pos</th><th class="r">qty</th><th class="r">avg cost</th><th class="r">mark</th><th class="r">uPnL</th></tr>`
    + trList(r.positions).map(p => `<tr><td>${trCell(p.symbol)}</td><td class="r">${trNum(p.qty) ? p.qty : "—"}</td>`
      + `<td class="r">${trFix(p.avg_cost, 2)}</td><td class="r">${trFix(p.mark, 2)}</td>`
      + `<td class="r">${trNum(p.upnl) ? (Math.round(p.upnl) > 0 ? "+" : Math.round(p.upnl) < 0 ? "−" : "") + Math.abs(Math.round(p.upnl)).toLocaleString("en-US") : "—"}</td></tr>`).join("")
    + `</table>`);
  return `<div class="tr-card">${head}<div class="sub">${esc(sub) || "—"}</div>${nums}${charts}<h4 class="tr-sh">Positions</h4>${pos}</div>`;
}
function trGateCard(doc) {
  const g = trSec(doc, "gate");
  const bare = trBare(doc, "gate", ["on", "gate_open", "ratio", "history"]);
  let body;
  if (!Object.keys(g).length) body = trMissing(doc, "gate");
  else if (bare) body = bare;
  else {
    const st = g.on === true ? trBadge("ok", "ON (risk-on)") : g.on === false ? trBadge("bad", "OFF (risk-off)") : trBadge("unknown", "state unknown");
    const avg = trNum(g.window) ? g.window + "-day avg" : "moving avg (window not reported)";
    const line = [g.since ? "since " + trStr(g.since) : "flip date unknown",
      trNum(g.ratio) ? `ratio ${g.ratio.toFixed(4)} vs ${avg} ${trFix(g.ma, 4)}` + (trNum(g.margin) ? ` (${trSigned(g.margin, 2)})` : "") : ""]
      .filter(Boolean).join(" · ");
    const h = trList(g.history).filter(x => typeof x === "object");
    body = `<p>${st} ${esc(line)}</p>`
      + (h.length ? `<p class="sub">HYG/LQD close ratio (solid) vs its ${trNum(g.window) ? g.window + "-day" : "moving"} average (dashed)</p>`
          + trChart(h.map(x => ({x: x.date, y: trNum(x.ratio) ? x.ratio : null, y2: trNum(x.ma) ? x.ma : null})),
                    {label: "credit gate ratio", fmt: v => trNum(v) ? v.toFixed(3) : "—", y2: true, y2Label: avg})
          + trTable(["date", "ratio", "avg", "gate"], h.map(x => ({cells: [esc(trStr(x.date)), trFix(x.ratio, 4), trFix(x.ma, 4),
              trNum(x.ratio) && trNum(x.ma) ? (x.ratio > x.ma ? trBadge("ok", "on") : trBadge("bad", "off")) : "—"]})))
        : `<p class="sub">${trBadge("unknown", "history not reported")}</p>`)
      + (g.note ? `<div class="tr-note">${esc(trStr(g.note))}</div>` : "");
  }
  return `<div class="tr-card"><h4>Credit gate (momentum's on/off switch) ${trSecBadge(doc, "gate")}</h4>${body}</div>`;
}
function trUniverseCard(doc) {
  const u = trSec(doc, "universe");
  let body;
  if (!Object.keys(u).length) body = trMissing(doc, "universe");
  else {
    const run = trObj(u.running), disk = trObj(u.disk);
    const known = run.mode && disk.mode;
    const same = known && run.mode === disk.mode && run.decided === disk.decided;
    const st = !known ? trBadge("unknown", "running vs disk unknown") : same ? trBadge("ok", "running = disk") : trBadge("warn", "running ≠ disk");
    const desc = (x, who) => x.mode ? `${who} <b>${esc(trStr(x.mode))}</b>` + (x.decided ? ` (decided ${esc(trStr(x.decided))})` : "")
      + (trNum(x.n) ? `, ${x.n} names` : "") + (trNum(x.fresh) ? `, pool ${trPct(x.fresh, 0)} fresh` : "") : `${who} unknown`;
    const ins = trList(u.going_in), outs = trList(u.going_out);
    const chips = ins.map(t => `<span class="tr-chip in">+${esc(trStr(t))}</span>`).join("")
      + outs.map(t => `<span class="tr-chip out">−${esc(trStr(t))}</span>`).join("");
    const moves = Array.isArray(u.going_in) || Array.isArray(u.going_out)
      ? `<p>At the next restart${u.next_restart ? " (" + esc(trFmt(u.next_restart)) + ")" : ""}: <b>${ins.length} in, ${outs.length} out</b></p>`
        + (chips ? `<div class="tr-chips">${chips}</div>` : "")
      : `<p class="sub">${trBadge("unknown", "names in/out not reported")}</p>`;
    body = `<p>${st} ${desc(run, "daemon loaded")}; ${desc(disk, "disk says")}</p>`
      + (!known && u.reason ? `<p class="sub">universe: ${esc(trStr(u.reason))}</p>` : "") + moves
      + (u.last_rebalance ? `<p class="sub">Latest rebalance: ${esc(trStr(u.last_rebalance))}</p>` : "");
  }
  return `<div class="tr-card"><h4>Momentum universe ${trSecBadge(doc, "universe")}</h4>${body}</div>`;
}
function trSleevesTab(doc) {
  const sl = trSec(doc, "sleeves"), rows = trSleeves(doc);
  const halt = trNum(sl.halt) ? sl.halt : 0.40;
  const cards = rows.length ? rows.map(r => trSleeveCard(doc, r, halt)).join("")
    : `<div class="tr-card"><h4>Sleeves</h4>${trMissing(doc, "sleeves", "sleeves")}</div>`;
  return (sl.history_note ? `<div class="tr-note tr-lead">${esc(trStr(sl.history_note))}</div>` : "")
    + `<div class="tr-grid">${cards}${trGateCard(doc)}${trUniverseCard(doc)}</div>`;
}
function trDispatchCard(doc) {
  const d = trSec(doc, "dispatches");
  let body;
  if (!Array.isArray(d.slots)) body = trMissing(doc, "dispatches", "dispatch slots");
  else if (!d.slots.length) body = `<p class="sub">no dispatches recorded</p>`;
  else body = trScroll(`<table><tr><th>when</th><th>slot</th><th>live quotes</th><th class="r">fallback</th><th class="r">dropped</th><th class="r">orders</th></tr>`
    + trList(d.slots).map(s => s.skipped
      ? `<tr class="tr-skip"><td class="tr-when">${trCell(trShort(s.at))}</td><td>${trCell(s.slot)}</td><td colspan="4">${trBadge("bad", "SKIPPED")} ${esc(trStr(s.note) || "no dispatch")}</td></tr>`
      : `<tr><td class="tr-when">${trCell(trShort(s.at))}</td><td>${trCell(s.slot)}</td><td>${trNum(s.live) && trNum(s.quotes)
          ? trBadge(s.live === s.quotes ? "ok" : "warn", s.live + "/" + s.quotes) : "—"}</td>`
        + `<td class="r">${trNum(s.fallback) ? s.fallback : "—"}</td><td class="r">${trNum(s.dropped) ? s.dropped : "—"}</td>`
        + `<td class="r">${trNum(s.orders) ? s.orders : "—"}</td></tr>`).join("") + `</table>`);
  return `<div class="tr-card"><h4>Dispatches ${trSecBadge(doc, "dispatches")}</h4>${body}`
    + (d.note ? `<div class="tr-note">${esc(trStr(d.note))}</div>` : "") + `</div>`;
}
function trFillsCard(doc) {
  const f = trSec(doc, "fills");
  let body;
  if (!Array.isArray(f.fills)) body = trMissing(doc, "fills", "fills");
  else if (!f.fills.length) body = `<p class="sub">no fills in the journal</p>`;
  else body = trScroll(`<table><tr><th>when</th><th>sleeve</th><th>side</th><th>sym</th><th class="r">qty</th><th class="r">price</th></tr>`
    + trList(f.fills).map(x => `<tr><td class="tr-when">${trCell(trShort(x.at))}</td><td>${trCell(x.sleeve)}</td><td>${trCell(x.side)}</td>`
      + `<td>${trCell(x.symbol)}</td><td class="r">${trNum(x.qty) ? x.qty : "—"}</td><td class="r">${trFix(x.price, 2)}</td></tr>`).join("")
    + `</table>`);
  let rej;
  if (!Array.isArray(f.rejections)) rej = trMissing(doc, "fills", "rejections and trims");
  else if (!f.rejections.length) rej = `<p class="sub">none recorded</p>`;
  else rej = `<div class="tr-rej">` + trList(f.rejections).map(x => {
    const k = x.kind === "trimmed" ? trBadge("warn", "trimmed") : trBadge("bad", x.kind ? trStr(x.kind) : "rejected");
    return `<div>${k} <span class="mono">${esc(trStr(x.text))}</span>${x.at ? ` <span class="sub">${esc(trFmt(x.at))}</span>` : ""}</div>`;
  }).join("") + `</div>`;
  return `<div class="tr-card"><h4>Fills (journal) ${trSecBadge(doc, "fills")}</h4>${body}`
    + `<h4 class="tr-sh">Rejections and trims</h4>${rej}`
    + (f.rejections_note ? `<div class="tr-note">${esc(trStr(f.rejections_note))}</div>` : "") + `</div>`;
}
function trEventsCard(doc) {
  const d = trSec(doc, "dispatches");
  let body;
  if (!Array.isArray(d.events)) body = trMissing(doc, "dispatches", "daemon events");
  else if (!d.events.length) body = `<p class="sub">no warnings, starts or stops</p>`;
  else body = trScroll(`<table><tr><th>when</th><th>level</th><th>what</th></tr>` + trList(d.events).map(e => {
    const lv = trStr(e.level).toUpperCase();
    const b = lv === "ERROR" ? trBadge("bad", "ERROR") : lv === "WARNING" ? trBadge("warn", "WARNING") : esc(lv || "—");
    return `<tr><td class="tr-when">${trCell(trShort(e.at))}</td><td>${b}</td><td class="tr-wrap">${esc(trStr(e.text))}</td></tr>`;
  }).join("") + `</table>`);
  return `<div class="tr-card"><h4>Daemon events</h4>${body}</div>`;
}
function trActivityTab(doc) {
  return `<div class="tr-grid">${trDispatchCard(doc)}${trFillsCard(doc)}${trEventsCard(doc)}</div>`;
}
function trHostCard(doc) {
  const h = trSec(doc, "host");
  if (!Object.keys(h).length) return `<div class="tr-card"><h4>Daemon and host</h4>${trMissing(doc, "host")}</div>`;
  const bare = trBare(doc, "host", ["daemon", "gateway", "running_vs_disk", "boot", "boot_time", "disk_free_gb", "backups"]);
  if (bare) return `<div class="tr-card"><h4>Daemon and host ${trSecBadge(doc, "host")}</h4>${bare}</div>`;
  const dm = trObj(h.daemon), gw = trObj(h.gateway), pg = trObj(h.last_page), rv = trObj(h.running_vs_disk);
  const row = (k, v) => `<tr><th>${esc(k)}</th><td>${v}</td></tr>`;
  const rows = [];
  // As trader_status.py judges it: a failed lookup is unknown (whatever PID
  // came back); no PID and no error is the daemon NOT RUNNING.
  const lookup = dm.error ? ` ${trBadge("unknown", "lookup failed")} ${esc(trStr(dm.error))}` : "";
  rows.push(row("daemon", h.daemon === undefined ? trBadge("unknown", "not reported")
    : dm.pid != null ? `PID ${esc(trStr(dm.pid))}` + (dm.since ? `, up since ${esc(trFmt(dm.since))}` : "") + lookup
    : dm.error ? lookup.trim() : trBadge("bad", "NOT RUNNING")));
  rows.push(row("code", dm.head || trNum(dm.commits_since)
    ? (dm.head ? `main is ${esc(trStr(dm.head))}` : "") + (trNum(dm.commits_since)
        ? `; ${dm.commits_since} commit(s) newer than the running process ` + (dm.commits_since > 0 ? trBadge("warn", "restart pending") : trBadge("ok", "running = disk")) : "")
      + (rv.git_error ? ` ${trBadge("unknown", "git failed")} ${esc(trStr(rv.git_error))}` : "")
    : rv.git_error ? `${trBadge("unknown", "git failed")} ${esc(trStr(rv.git_error))}` : "—"));
  rows.push(row(".env", dm.env_edited ? `edited ${esc(trFmt(dm.env_edited))}` + (dm.env_after_start === true
    ? ` ${trBadge("warn", "after the daemon started: not loaded")}` : dm.env_after_start === false ? ` ${trBadge("ok", "loaded")}` : "") : "—"));
  rows.push(row("next restart", h.next_restart ? esc(trFmt(h.next_restart)) : "—"));
  rows.push(row("gateway", gw.listening === true ? trBadge("ok", (trStr(gw.addr) || "port") + " listening")
    : gw.listening === false ? trBadge("bad", (trStr(gw.addr) || "port") + " not listening") : trBadge("unknown", "unknown")));
  rows.push(row("mini", [h.boot ? "booted " + esc(trFmt(h.boot)) : "", trNum(h.disk_free_gb) ? h.disk_free_gb + " GB free" : ""].filter(Boolean).join(" · ") || "—"));
  const bk = trList(h.backups).map(b => trBadge(b.status, trStr(b.name) + (trNum(b.age_days) ? ` ${b.age_days}d` : "")));
  rows.push(row("backups", (bk.length ? bk.join(" ") : Array.isArray(h.backups) ? trBadge("bad", "none found") : trBadge("unknown", "not reported"))
    + (h.off_box === false ? " · none off-box" : h.off_box === true ? " · copied off-box" : "")));
  rows.push(row("last page", pg.at ? esc(trFmt(pg.at)) + (pg.via ? " via " + esc(trStr(pg.via)) : "") : "—"));
  return `<div class="tr-card"><h4>Daemon and host ${trSecBadge(doc, "host")}</h4><table class="tr-kv">${rows.join("")}</table></div>`;
}
function trFreshCard(doc) {
  const f = trSec(doc, "freshness");
  let body;
  if (!Array.isArray(f.groups)) body = trMissing(doc, "freshness", "bar freshness");
  else body = trScroll(`<table><tr><th>group</th><th class="r">n</th><th>oldest</th><th>newest</th><th></th></tr>`
    + trList(f.groups).map(g => `<tr><td>${trCell(g.label || g.name)}</td><td class="r">${trNum(g.n) ? g.n : "—"}</td>`
      + `<td>${trCell(g.oldest)}</td><td>${trCell(g.newest)}</td><td>${trBadge(g.status, g.note)}</td></tr>`).join("") + `</table>`);
  const eq = trObj(f.equity);
  const extra = (f.integrity ? `<p class="sub">Integrity: ${esc(trStr(f.integrity))}</p>` : "")
    + (eq.newest || trNum(eq.nan_rows) ? `<p class="sub">Equity snapshots: newest ${trCell(eq.newest)}`
       + (trNum(eq.nan_rows) ? ` · ${eq.nan_rows} NaN row${eq.nan_rows === 1 ? "" : "s"}` : "") + `</p>` : "");
  return `<div class="tr-card"><h4>Bar freshness ${trSecBadge(doc, "freshness")}</h4>${body}${extra}</div>`;
}
function trJobsCard(doc) {
  const j = trSec(doc, "jobs");
  let body;
  if (!Array.isArray(j.jobs)) body = trMissing(doc, "jobs", "launchd jobs");
  else body = trScroll(`<table><tr><th>job</th><th>schedule</th><th>last ran</th><th>exit</th><th>missed</th></tr>`
    + trList(j.jobs).map(x => {
      // The status is trader_status.py's own when it gives one -- a KeepAlive
      // job with no PID is bad even at exit 0 -- with launchd's word as label.
      const words = x.running === true ? "running" : trNum(x.exit) ? "exit " + x.exit : "unknown";
      const ex = trBadge(x.status ? x.status : x.running === true || x.exit === 0 ? "ok" : trNum(x.exit) ? "bad" : "unknown", words);
      // Only calendar jobs have slots to miss: an interval job ("every 2m",
      // trSchedule's words for StartInterval) or KeepAlive can't.
      const ms = x.missed === true ? trBadge("bad", "missed") : x.missed === false ? "no"
        : /^(KeepAlive$|every \d)/.test(trStr(x.schedule)) ? "n/a" : trBadge("unknown", "unknown");
      return `<tr><td>${trCell(x.label)}${x.note ? ` ${trBadge("warn", x.note)}` : ""}</td><td class="mono">${trCell(x.schedule)}</td>`
        + `<td>${x.last_ran ? esc(trFmt(x.last_ran)) : "no log"}</td><td>${ex}</td><td>${ms}</td></tr>`;
    }).join("") + `</table>`);
  return `<div class="tr-card wide"><h4>Launchd jobs ${trSecBadge(doc, "jobs")}</h4>${body}`
    + (j.note ? `<div class="tr-note">${esc(trStr(j.note))}</div>` : "") + `</div>`;
}
function trHealthCard(doc) {
  const h = trSec(doc, "health");
  const runs = trList(h.runs).filter(r => typeof r === "object");
  let body;
  if (!Array.isArray(h.runs)) body = trMissing(doc, "health", "health-check history");
  else if (!runs.length) body = `<p class="sub">no health-check runs recorded</p>`;
  else {
    const names = trList(h.checks).length ? trList(h.checks) : [...new Set(runs.flatMap(r => Object.keys(trObj(r.checks))))];
    const cell = (r, k) => {
      const v = trObj(r.checks)[k], s = v === "ok" ? "ok" : v === "fail" ? "bad" : "none";
      const g = s === "ok" ? "✓" : s === "bad" ? "✕" : "·";
      const words = `${trStr(k)} at ${trFmt(r.at)}: ${s === "ok" ? "OK" : s === "bad" ? "FAIL" : "not run"}`;
      return `<td><span class="tr-hc ${s}" data-tip="${esc(words)}" title="${esc(words)}">${g}</span></td>`;
    };
    body = trScroll(`<table class="tr-hgrid"><tr><th>check</th>${runs.map(r => `<th class="c" title="${esc(trFmt(r.at))}">${esc(trStr(r.at).slice(5, 10))}</th>`).join("")}</tr>`
      + names.map(k => `<tr><td>${esc(trStr(k))}</td>${runs.map(r => cell(r, k)).join("")}</tr>`).join("") + `</table>`)
      + `<p class="sub">Last ${runs.length} runs, oldest → newest. ✓ OK · ✕ failed · · not run.</p>`;
  }
  return `<div class="tr-card wide"><h4>Health checks ${trSecBadge(doc, "health")}</h4>${body}`
    + (h.note ? `<div class="tr-note">${esc(trStr(h.note))}</div>` : "") + `</div>`;
}
function trEnvCard(doc) {
  const e = trSec(doc, "env");
  const body = Array.isArray(e.keys)
    ? `<table class="tr-kv">${trList(e.keys).map(k => `<tr><th class="mono">${trCell(k.key)}</th><td class="mono">${trCell(k.value)}</td></tr>`).join("")}</table>`
      + `<p class="sub">Only non-secret keys show a value; every other key shows as (set).</p>`
    : trMissing(doc, "env", ".env keys");
  return `<div class="tr-card"><h4>.env (non-secret keys) ${trSecBadge(doc, "env")}</h4>${body}</div>`;
}
function trPlumbingTab(doc) {
  return `<div class="tr-grid">${trHostCard(doc)}${trFreshCard(doc)}${trJobsCard(doc)}${trHealthCard(doc)}${trEnvCard(doc)}</div>`;
}
function trShadowTab(doc) {
  const s = trSec(doc, "shadow"), c = trObj(s.c1), b = trObj(s.blend);
  let c1;
  if (!Object.keys(c).length) c1 = trMissing(doc, "shadow", "C1 shadow");
  else {
    // Every day stays (a NaN day is drawn as one); a series with no figure at all is no curve.
    const ser = trList(c.series).filter(x => typeof x === "object");
    const curve = ser.some(x => trNum(x.shadow) || trNum(x.backtest));
    const span = [c.start && c.end ? `${trStr(c.start)} → ${trStr(c.end)}` : "", trNum(c.days) ? c.days + " days" : "",
      c.report_at ? "report " + trStr(c.report_at) : ""].filter(Boolean).join(" · ");
    const stats = trList(c.stats);
    c1 = `<p class="sub">${esc(span) || "—"}</p>`
      + (curve ? `<p class="sub">Shadow book (solid) vs its backtest over the same days (dashed), rebased${c.series_note ? ". " + esc(trStr(c.series_note)) : ""}</p>`
          + trChart(ser.map(x => ({x: x.date, y: trNum(x.shadow) ? x.shadow : null, y2: trNum(x.backtest) ? x.backtest : null})),
                    {label: "C1 shadow vs backtest", y2: true, y2Label: "backtest"})
          + trTable(["date", "shadow", "backtest"], ser.map(x => ({nan: !trNum(x.shadow), cells: [esc(trStr(x.date)), trMoney(x.shadow), trMoney(x.backtest)]})))
        // The note is the reason only when there was no list: with one, it describes the rebase.
        : `<p class="sub">${trBadge("unknown", "not reported")} shadow vs backtest curve${!Array.isArray(c.series) && c.series_note ? ": " + esc(trStr(c.series_note)) : ""}</p>`)
      + (stats.length ? trScroll(`<table><tr><th></th><th class="r">total</th><th class="r">vol</th><th class="r">max DD</th></tr>`
          + stats.map(x => `<tr><td>${trCell(x.name)}</td><td class="r">${trSigned(x.total)}</td><td class="r">${trPct(x.vol)}</td><td class="r">${trSigned(x.max_dd)}</td></tr>`).join("")
          + `</table>`) : "")
      + `<p class="sub">correlation ${trFix(c.correlation, 2)} · tracking error ${trPct(c.tracking_error)}${c.note ? ". " + esc(trStr(c.note)) : ""}</p>`;
  }
  const blend = Object.keys(b).length
    ? `<p>${trBadge(b.status, b.label)}</p><p class="sub">${esc(trStr(b.reason))}</p>` + (b.last ? `<p class="sub">Curve's last day: ${esc(trStr(b.last))}</p>` : "")
    : trMissing(doc, "shadow", "blend shadow");
  return `<div class="tr-grid"><div class="tr-card"><h4>${esc(trStr(c.label) || "Vol-managed multi-asset (C1) shadow")} ${c.status ? trBadge(c.status, TRADER_STATES[trStatus(c.status)][1]) : trSecBadge(doc, "shadow")}</h4>${c1}</div>`
    + `<div class="tr-card"><h4>Blend shadow</h4>${blend}</div></div>`;
}
const TRADER_TAB_DRAW = {sleeves: trSleevesTab, activity: trActivityTab, plumbing: trPlumbingTab, shadow: trShadowTab};
function trTabName(t) { return TRADER_TABS.some(x => x[0] === t) ? t : "summary"; }
// The whole view -- the tab `tab`, summary by default -- from one /api/trader
// answer, at `now` (seconds). Pure, so the tests draw fixtures with it.
// --- reading trader_status.py's own document ---
// What trader's scripts/trader_status.py (trader 8d47517) prints differs in its
// field names from what the cards above were written against. This reads the
// real document under the cards' names, filling a name only where the
// document lacks it, from a value the document actually carries -- never a
// default number. What it does not carry (alert delivery, backups, the halt and
// target levels, the history behind the charts) stays missing and is shown so.
const TR_DAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
function trSchedule(s) {
  if (typeof s === "string") return s;
  const p2 = n => String(n).padStart(2, "0");
  // One calendar entry: its days and its time, as launchd reads them (a
  // missing key is "every": no Minute is every minute of that hour).
  const when = x => trNum(x.Hour) ? p2(x.Hour) + ":" + (trNum(x.Minute) ? p2(x.Minute) : "**")
    : trNum(x.Minute) ? "hourly at :" + p2(x.Minute) : "every minute";
  const day = x => trNum(x.Weekday) ? TR_DAYS[x.Weekday % 7] : trNum(x.Day) ? "day " + x.Day : trNum(x.Hour) ? "daily" : "";
  const order = d => { const i = TR_DAYS.indexOf(d); return i < 0 ? 99 : i === 0 ? 7 : i; };
  if (Array.isArray(s) || (s && typeof s === "object" && !Array.isArray(s) && !trNum(s.StartInterval)
      && ["Hour", "Minute", "Weekday", "Day"].some(k => k in s))) {
    const xs = (Array.isArray(s) ? s : [s]).filter(x => x && typeof x === "object");
    if (!xs.length) return "";
    // Group by time; if every time runs on the same days, say "days times".
    const byTime = new Map();
    for (const x of xs) { const t = when(x); if (!byTime.has(t)) byTime.set(t, new Set()); byTime.get(t).add(day(x)); }
    const daysOf = t => [...byTime.get(t)].sort((a, b) => order(a) - order(b) || a.localeCompare(b));
    const keys = [...byTime.keys()].sort(), first = daysOf(keys[0]).join(",");
    const words = ds => ds === "Mon,Tue,Wed,Thu,Fri" ? "wkdays" : ds;
    const say = (d, t) => d ? d + " " + t : t;
    if (keys.every(t => daysOf(t).join(",") === first)) return say(words(first), keys.join(" "));
    return xs.map(x => say(day(x), when(x))).join("; ");
  }
  const o = trObj(s);
  if (trNum(o.StartInterval)) {
    const n = o.StartInterval;
    return n % 3600 === 0 ? `every ${n / 3600}h` : n % 60 === 0 ? `every ${n / 60}m` : `every ${n}s`;
  }
  return s == null ? "" : trStr(JSON.stringify(s));
}
const TR_SHADOW_MAX_BEHIND = 2;
function trNormalize(doc) {
  if (!doc || typeof doc !== "object" || !doc.sections || typeof doc.sections !== "object") return doc;
  const d = JSON.parse(JSON.stringify(doc)), S = d.sections;
  const put = (o, k, v) => { if (o && typeof o === "object" && o[k] === undefined && v !== undefined && v !== null) o[k] = v; };
  const sec = k => S[k] && typeof S[k] === "object" && !Array.isArray(S[k]) ? S[k] : null;
  const sm = sec("summary"), sl = sec("sleeves"), gate = sec("gate"), uni = sec("universe"), dis = sec("dispatches"),
        fil = sec("fills"), job = sec("jobs"), fr = sec("freshness"), hl = sec("health"), host = sec("host"),
        sh = sec("shadow"), env = sec("env");
  const genAt = trWhen(d.generated_at);
  const days = iso => { const t = trWhen(iso); return t != null && genAt != null ? Math.floor((genAt - t) / 86400) : null; };

  // Sleeves: allocation, drawdown, peak, what each holds.
  const rows = sl && Array.isArray(sl.sleeves) ? sl.sleeves.filter(r => r && typeof r === "object") : [];
  for (const r of rows) {
    put(r, "alloc", r.capital_pct); put(r, "drawdown", r.drawdown_from_state_peak);
    put(r, "peak", r.peak_value); put(r, "state_as_of", r.saved_at);
    if (Array.isArray(r.positions)) {
      r.positions = r.positions.map(p => {
        if (!p || typeof p !== "object") return p;
        const q = Object.assign({}, p);
        put(q, "qty", q.quantity); put(q, "mark", q.price);
        // market_value carries the contract multiplier (x100 for an option);
        // read it back from there rather than assume 1.
        const mult = trNum(q.market_value) && trNum(q.qty) && trNum(q.mark) && q.qty * q.mark
          ? Math.round(q.market_value / (q.qty * q.mark)) || 1 : 1;
        if (q.upnl === undefined && trNum(q.qty) && trNum(q.mark) && trNum(q.avg_cost)) q.upnl = (q.mark - q.avg_cost) * q.qty * mult;
        return q;
      });
      const own = r.holds !== undefined || r.doing !== undefined;     // the view's own names: left alone
      put(r, "holds", r.positions.filter(p => p && p.symbol).map(p => (trNum(p.qty) ? p.qty + " " : "") + p.symbol));
      if (!own)
        r.doing = [r.halted === true ? "HALTED" : "", r.paused === true ? "paused on a pending order" : "",
          r.positions.length ? "holds " + trStr(r.holds) : "all cash"].filter(Boolean).join("; ");
    }
  }
  if (sm) put(sm, "book_total", trNum(sm.total_net_liq) ? sm.total_net_liq : sl && trNum(sl.total_net_liq) ? sl.total_net_liq : undefined);

  // The verdict: the document gives only its word; the sections say why.
  if (typeof d.verdict === "string") {
    const by = sm && sm.by_section && typeof sm.by_section === "object" ? sm.by_section : null;
    const st = trStatus(d.verdict);
    const pick = s => by ? Object.keys(by).filter(k => by[k] === s) : [];
    const bad = pick("bad"), warn = pick("warn"), unk = pick("unknown");
    // The banner stays short: a bad section's first clause, the rest by name.
    // The tiles and tabs carry the full reasons.
    const brief = t => { const c = trStr(t).split(/;\s+/)[0]; return c.length > 140 ? c.slice(0, 139) + "…" : c; };
    const why = k => k + ": " + (sec(k) && sec(k).reason ? brief(sec(k).reason) : "no reason given");
    const n = (x, one, many) => x + " " + (x === 1 ? one : many);
    const headline = st === "ok" ? "Trading normally"
      : st === "bad" ? "Not OK" + (bad.length ? ": " + n(bad.length, "section", "sections") + " bad" : "")
          + (warn.length ? ", " + n(warn.length, "thing", "things") + " to look at" : "")
      : st === "warn" ? "OK, with " + n(warn.length || 1, "thing", "things") + " to look at"
      : "Status unknown";
    d.verdict = {status: st, headline, lines: bad.map(why),
                 look_at: warn.concat(unk.map(k => k + " (unknown)"))};
  }

  // What it is doing, in words the document already has.
  if (sm && sm.doing === undefined) {
    const lines = rows.map(r => trStr(r.label || r.name) + ": " + trStr(r.doing || r.reason))
      .concat(gate && gate.reason ? ["Credit gate: " + trStr(gate.reason).replace(/^credit gate\s+/i, "")] : [])
      .concat(fil && fil.reason ? ["Fills: " + trStr(fil.reason)] : []);
    if (lines.length) sm.doing = lines;
  }

  // The drill-down tabs' names.
  if (gate) {
    put(gate, "on", typeof gate.gate_open === "boolean" ? gate.gate_open : undefined);
    put(gate, "ma", gate.ratio_ma); put(gate, "window", gate.ma_days);
    if (gate.margin === undefined && trNum(gate.ratio) && trNum(gate.ratio_ma) && gate.ratio_ma) gate.margin = gate.ratio / gate.ratio_ma - 1;
  }
  const side = x => x && typeof x === "object" ? {mode: x.mode, decided: x.decided || x.as_of, n: x.names} : undefined;
  if (uni) { put(uni, "running", side(uni.loaded)); put(uni, "disk", side(uni.on_disk)); }
  if (dis && dis.slots === undefined && (Array.isArray(dis.recent) || Array.isArray(dis.missed_slots))) {
    const done = (Array.isArray(dis.recent) ? dis.recent : []).filter(x => x && typeof x === "object").map(x => ({
      at: x.at, slot: x.timing, live: x.live, quotes: x.total, fallback: x.stored_close_fallback,
      dropped: x.dropped, orders: x.orders}));
    const missed = (Array.isArray(dis.missed_slots) ? dis.missed_slots : []).map(x => x && typeof x === "object"
      // trader_status.py: {session, timing, slot (the slot's ISO time), logged_as}.
      ? {at: x.slot || x.at || x.session, slot: x.timing, skipped: true,
         note: x.logged_as ? trStr(x.logged_as) : "no dispatch heartbeat for this NYSE session slot"}
      : {at: trStr(x), skipped: true});
    // By real time, newest first: the ISO strings carry different offsets
    // (a slot's -05:00, a heartbeat's +00:00), so they can't be compared as text.
    dis.slots = done.concat(missed).sort((a, b) => (trWhen(b.at) || 0) - (trWhen(a.at) || 0));
  }
  if (fil && fil.fills === undefined && Array.isArray(fil.recent))
    fil.fills = fil.recent.filter(x => x && typeof x === "object").map(x => ({
      at: x.opened_at || x.at, sleeve: x.strategy, side: x.side, symbol: x.symbol, qty: x.quantity, price: x.fill_price}));
  const rvd = host && host.running_vs_disk && typeof host.running_vs_disk === "object" ? host.running_vs_disk : {};
  const commits = Array.isArray(rvd.commits_since_start) ? rvd.commits_since_start.length : null;
  const dm = host && host.daemon && typeof host.daemon === "object" ? host.daemon : null;
  const envAfter = dm && env && trWhen(env.as_of) != null && trWhen(dm.started) != null ? trWhen(env.as_of) > trWhen(dm.started) : null;
  if (host) {
    if (dm) {
      put(dm, "since", dm.started); put(dm, "head", rvd.head);
      put(dm, "commits_since", commits); put(dm, "env_edited", env ? env.as_of : undefined);
      put(dm, "env_after_start", envAfter == null ? undefined : envAfter);
    }
    const gw = host.gateway && typeof host.gateway === "object" ? host.gateway : null;
    if (gw) put(gw, "addr", trNum(gw.port) ? "port " + gw.port : undefined);
    put(host, "boot", host.boot_time);
  }
  if (fr) {
    const snap = fr.snapshot && typeof fr.snapshot === "object" ? fr.snapshot : null;
    const bars = fr.bars && typeof fr.bars === "object" ? fr.bars : null;
    if (snap) put(fr, "equity", {newest: snap.last_date});
    if ((bars || snap) && fr.groups === undefined)
      fr.groups = [bars && {name: "bars", label: "live symbols", status: bars.ok === true ? "ok" : bars.ok === false ? "warn" : "unknown",
                            note: bars.ok === true ? "fresh" : bars.ok === false ? "stale" : "unknown"},
                   snap && {name: "snapshot", label: "equity snapshot", newest: snap.last_date,
                            status: snap.ok === true ? "ok" : snap.ok === false ? "bad" : "unknown",
                            note: snap.ok === true ? "current" : snap.ok === false ? "behind" : "unknown"}].filter(Boolean);
  }
  if (job && Array.isArray(job.jobs))
    job.jobs = job.jobs.map(x => {
      if (!x || typeof x !== "object") return x;
      const y = Object.assign({}, x);
      if (y.schedule && typeof y.schedule === "object") y.schedule = trSchedule(y.schedule) || "—";
      put(y, "last_ran", y.last_output); put(y, "exit", y.last_exit);
      if (y.running === undefined && "pid" in y) y.running = y.pid != null;
      if (y.note === undefined && y.status && y.status !== "ok" && y.reason) y.note = trStr(y.reason);
      return y;
    });
  if (hl && Array.isArray(hl.checks) && hl.checks.some(c => c && typeof c === "object")) {
    const cs = hl.checks.filter(c => c && typeof c === "object" && c.name);
    hl.checks = cs.map(c => c.name);
    if (hl.runs === undefined) {
      const run = hl.last_scheduled_run && typeof hl.last_scheduled_run === "object" ? hl.last_scheduled_run : {};
      hl.runs = [{at: hl.as_of || run.log_mtime,
                  checks: Object.fromEntries(cs.map(c => [c.name, c.ok === true ? "ok" : c.ok === false ? "fail" : null]))}];
      put(hl, "note", "Checks as this status run found them (one column: trader_status.py reports no history).");
    }
  }
  if (env && env.keys === undefined && env.values && typeof env.values === "object")
    env.keys = Object.entries(env.values).map(([key, value]) => ({key, value}));
  if (sh) {
    const vm = sh.vm_multi_asset && typeof sh.vm_multi_asset === "object" ? sh.vm_multi_asset : null;
    const rec = sh.vm_multi_asset_recorded && typeof sh.vm_multi_asset_recorded === "object" ? sh.vm_multi_asset_recorded : null;
    const stat = (name, x) => x && typeof x === "object" ? {name, total: x.total, vol: x.vol, max_dd: x.mdd} : null;
    if (vm && sh.c1 === undefined)
      sh.c1 = {start: vm.start, end: vm.end, days: vm.days, report_at: vm.as_of, correlation: vm.correlation,
               tracking_error: vm.tracking_error, stats: [stat("shadow", vm.shadow), stat("backtest", vm.backtest)].filter(Boolean),
               note: rec ? `recorded book newest ${trStr(rec.newest)}` + (trNum(rec.sessions_behind) ? `, ${rec.sessions_behind} session(s) behind` : "") : undefined};
    // trader_status.py's series is already the cards' shape: [{date, shadow, backtest}].
    // Its reason when it has none: series_note, or unknown_fields.series when recorded.csv was unreadable.
    if (vm && sh.c1 && typeof sh.c1 === "object") {
      put(sh.c1, "series", vm.series);
      put(sh.c1, "series_note", vm.series_note != null ? vm.series_note : trObj(vm.unknown_fields).series);
    }
    const bc = sh.blend_curve && typeof sh.blend_curve === "object" ? sh.blend_curve : null;
    if (bc && sh.blend === undefined) {
      const sb = bc.sessions_behind;
      // trader's SHADOW_MAX_SESSIONS_BEHIND: two sessions behind is still fine.
      sh.blend = {status: trNum(sb) ? (sb <= TR_SHADOW_MAX_BEHIND ? "ok" : "warn") : "unknown",
                  label: trNum(sb) ? (sb ? sb + " session(s) behind" : "current") : "unknown",
                  reason: `data/shadow_blend/curve.csv: ${trNum(bc.rows) ? bc.rows + " rows, " : ""}newest ${trStr(bc.newest) || "unknown"}`,
                  last: bc.newest};
    }
  }

  // The ten watch tiles, from the sections that carry each one.
  if (d.watch === undefined) {
    const w = [];
    const add = (id, status, label, reason) => w.push({id, status, label, reason});
    if (dm) {
      const loaded = uni && uni.loaded && typeof uni.loaded === "object" ? uni.loaded : {};
      const disk = uni && uni.on_disk && typeof uni.on_disk === "object" ? uni.on_disk : {};
      const differ = loaded.mode && disk.mode && loaded.mode !== disk.mode;
      if (dm.pid == null) add("daemon", "bad", "daemon not running", trStr(dm.error) || trStr(host && host.reason));
      else {
        const pending = (commits || 0) > 0 || envAfter === true || differ;
        add("daemon", pending ? "warn" : commits == null && envAfter == null ? "unknown" : "ok",
            pending ? "restart pending" : commits == null && envAfter == null ? "unknown" : "running = disk",
            [`PID ${dm.pid}` + (dm.started ? ` up since ${trFmt(dm.started)}` : ""),
             commits != null ? `${commits} commit(s) since` : "",
             envAfter === true ? ".env edited after it started" : "",
             loaded.mode ? `loaded ${loaded.mode} universe` + (disk.mode ? `; disk says ${disk.mode}` : "") : ""]
              .filter(Boolean).join(" · "));
      }
    }
    if (dis && Array.isArray(dis.recent)) {
      const rec = (Array.isArray(dis.recent) ? dis.recent : []).filter(x => x && typeof x === "object");
      const last = rec[rec.length - 1], missed = Array.isArray(dis.missed_slots) ? dis.missed_slots.length : null;
      const win = trNum(dis.window_sessions) ? ` in ${dis.window_sessions} sessions` : "";
      if (last) add("dispatch", dis.status, `${trStr(last.timing) || "slot"} ${trFmt(last.at)}`,
        `${trNum(last.live) ? last.live : "?"}/${trNum(last.total) ? last.total : "?"} live quotes, `
        + `${trNum(last.stored_close_fallback) ? last.stored_close_fallback : "?"} fallback, ${trNum(last.dropped) ? last.dropped : "?"} dropped, `
        + `${trNum(last.orders) ? last.orders : "?"} order(s). `
        + (missed == null ? "Skipped slots unknown." : missed ? `${missed} skipped slot(s)${win}.` : `No skipped slot${win}.`));
      else add("dispatch", dis.status, "none recorded", trStr(dis.reason));
    }
    if (sl && rows.length && rows.some(r => typeof r.halted === "boolean" || typeof r.paused === "boolean")) {
      const halted = rows.filter(r => r.halted === true), paused = rows.filter(r => r.paused === true);
      const msgs = hl && Array.isArray(doc.sections.health.checks)
        ? doc.sections.health.checks.filter(c => c && (c.name === "halt" || c.name === "paused")).map(c => trStr(c.message)) : [];
      add("guards", halted.length ? "bad" : paused.length ? "warn" : "ok",
          halted.length ? "halted: " + halted.map(r => r.name).join(", ") : paused.length ? "paused: " + paused.map(r => r.name).join(", ") : "none tripped",
          msgs.length ? msgs.join("; ") : trStr(sl.reason));
    }
    if (fr && fr.snapshot && typeof fr.snapshot === "object") {
      const s = fr.snapshot, age = days(s.last_date), nan = Array.isArray(s.nan_dates) ? s.nan_dates : [];
      add("equity", s.ok === true ? "ok" : s.ok === false ? "bad" : "unknown",
          s.last_date ? `newest ${s.last_date}` + (age != null ? ` (${age}d)` : "") : "no snapshot",
          [s.ok === false ? trStr(s.message) : "", nan.length ? `NaN rows on ${nan.join(", ")}` : ""].filter(Boolean).join("; ") || "on schedule");
    }
    if (fr && fr.bars && typeof fr.bars === "object")
      add("bars", fr.bars.ok === true ? "ok" : fr.bars.ok === false ? "warn" : "unknown",
          fr.bars.ok === true ? "fresh" : fr.bars.ok === false ? "stale" : "unknown", trStr(fr.bars.message));
    if (job && Array.isArray(job.jobs)) {
      const js = doc.sections.jobs.jobs.filter(x => x && typeof x === "object");
      const missed = js.filter(x => x.missed === true).length, failing = js.filter(x => x.status && x.status !== "ok").length;
      add("jobs", job.status, missed ? `${missed} missed` : failing ? `${failing} exited non-zero` : `${js.length} ok`, trStr(job.reason));
    }
    if (host && host.gateway && typeof host.gateway === "object") {
      const g = host.gateway, port = trNum(g.port) ? "port " + g.port : "gateway";
      add("gateway", g.listening === true ? "ok" : g.listening === false ? "bad" : "unknown",
          g.listening === true ? port + " up" : g.listening === false ? port + " down" : "unknown", trStr(g.detail));
    }
    const envv = env && env.values && typeof env.values === "object" ? env.values : {};
    add("alerts", "unknown", "not reported", "trader_status.py doesn't report alert delivery (the last page, data/alert_state.json)"
      + (envv.ALERT_WEBHOOK_URL === "(set)" ? "; ALERT_WEBHOOK_URL is set in .env" : "") + ".");
    add("backups", "unknown", "not reported", "trader_status.py doesn't report backups (data/journal/*.bak-*, data/paper_state.bak-*)"
      + (host && trNum(host.disk_free_gb) ? `; ${host.disk_free_gb} GB free` : "") + ".");
    if (host && host.boot_time) {
      const t = trWhen(host.boot_time);
      add("uptime", t != null ? "ok" : "unknown", t != null && genAt != null ? "up " + dur(Math.max(0, Math.round(genAt - t))) : "unknown",
          `Last boot ${trFmt(host.boot_time)}.`);
    }
    d.watch = w;
  }
  return d;
}
// --- the Settings tab: values only the owner types ---
// trader_settings.py writes them into trader's .env. The page sends a value
// once, on Save, and never gets one back: /api/trader/settings answers only
// set / not set, when it was saved, and a masked contact (r…@gmail.com). The
// inputs are cleared the moment a save is sent. A poll updates only the state
// lines, so a half-typed value is never redrawn away. No <form>, and
// autocomplete off: a submitted password form is what a browser offers to
// keep in its password manager, which would copy the token off the mini.
let stAnswer = null, stAsk = 0, stMsg = {text: "", bad: false, refresh: false};
function stState(f, kind) {
  if (!stAnswer || !stAnswer.ok) return `${trBadge("unknown", "unknown")} ${esc(trStr(stAnswer && stAnswer.error) || "reading…")}`;
  const x = trObj(stAnswer[kind]);
  if (!x.set) return `${trBadge("unknown", "not set")}`;
  const when = x.at ? ` · saved ${esc(trFmt(x.at))}` : " · set by hand, before this card";
  let extra = "";
  if (kind === "edgar") extra = x.contact ? ` · ${esc(trStr(x.hint))}` : ` · ${trBadge("warn", "no email in it")}`;
  if (kind === "claude" && !x.headless) extra = ` · ${trBadge("warn", "LLM_BACKEND isn't headless")} save again to switch the write-ups to it`;
  return `${trBadge("ok", "set")}${when}${extra}`;
}
function stMsgHtml() {
  if (!stMsg.text) return "";
  return esc(stMsg.text) + (stMsg.refresh
    ? `<div><button class="ghost" onclick="stRefresh()">Queue the refresh (13F holders + company profiles)</button></div>` : "");
}
function stHtml() {
  const env = stAnswer && stAnswer.ok && !stAnswer.env_private && stAnswer.env
    ? `<p class="sub">${trBadge("warn", "readable by others")} trader's .env isn't mode 0600; the next save makes it so.</p>` : "";
  return `<div class="tr-grid"><div class="tr-card wide" id="stcard"><h4>Settings <span class="tr-st">owner only</span></h4>`
    + `<p class="sub">Values only you type, saved into trader's .env. This page never shows them back, and they are never put in an agent's prompt or a task. `
    + `The trading daemon reads none of these, so saving changes nothing live. Each save backs .env up first (data/env-backups/).</p>${env}`
    + `<div class="st-field"><label for="st-edgar">SEC contact for EDGAR requests</label>`
    + `<div class="st-state" id="st-edgar-state">${stState("st-edgar", "edgar")}</div>`
    + `<div class="st-row"><input id="st-edgar" type="email" inputmode="email" autocomplete="off" autocapitalize="off" spellcheck="false" placeholder="you@example.com" aria-label="SEC contact email" onkeydown="if (event.key === 'Enter') { event.preventDefault(); stSave('edgar'); }">`
    + `<button class="act" type="button" onclick="stSave('edgar')">Save</button></div>`
    + `<p class="sub">Sent as EDGAR_USER_AGENT="TraderJoe research &lt;email&gt;". SEC refuses 13F and insider requests without a contact.</p></div>`
    + `<div class="st-field"><label for="st-claude">Claude login for the company write-ups</label>`
    + `<div class="st-state" id="st-claude-state">${stState("st-claude", "claude")}</div>`
    + `<div class="st-row"><input id="st-claude" type="password" autocomplete="off" data-1p-ignore data-lpignore="true" autocapitalize="off" spellcheck="false" placeholder="sk-ant-…" aria-label="Claude login token" onkeydown="if (event.key === 'Enter') { event.preventDefault(); stSave('claude'); }">`
    + `<button class="act" type="button" onclick="stSave('claude')">Save</button></div>`
    + `<p class="sub">A token from <span class="mono">claude setup-token</span>. Saved as CLAUDE_CODE_OAUTH_TOKEN, with LLM_BACKEND=headless.</p></div>`
    + `<div class="st-msg${stMsg.bad ? " bad" : ""}" id="st-msg" role="status">${stMsgHtml()}</div>`
    + `</div></div>`;
}
function stDraw() {
  if (traderTab !== "settings") return;
  const b = document.getElementById("trbody");
  const card = document.getElementById("stcard");
  if (!card || !b || !b.innerHTML || b.innerHTML.indexOf('id="stcard"') < 0) { if (b) setHTML(b, stHtml()); return; }
  const set = (id, h) => { const e = document.getElementById(id); if (e && e.innerHTML !== h) e.innerHTML = h; };
  set("st-edgar-state", stState("st-edgar", "edgar"));
  set("st-claude-state", stState("st-claude", "claude"));
  set("st-msg", stMsgHtml());
  const m = document.getElementById("st-msg");
  if (m) m.className = "st-msg" + (stMsg.bad ? " bad" : "");
}
async function refreshSettings() {
  const ask = ++stAsk;
  let a;
  try { a = await readJSON("/api/trader/settings"); }
  catch (e) { a = {ok: false, error: "the dashboard did not answer (" + (e && e.message || e) + ")"}; }
  if (ask !== stAsk) return;
  stAnswer = a || {ok: false, error: "no answer from the dashboard"};
  stDraw();
}
async function stPost(body) {
  const r = await fetch("/api/trader/settings", {method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify(body), cache: "no-store"});
  try { return await r.json(); } catch (e) { return {ok: false, error: "the dashboard refused it (" + r.status + ")"}; }
}
async function stSave(field) {
  const input = document.getElementById("st-" + field);
  const value = input ? String(input.value || "").trim() : "";
  if (!value) { stMsg = {text: "Type a value first.", bad: true, refresh: false}; stDraw(); return; }
  // Gone from the page before it is even sent: nothing keeps it.
  if (input) input.value = "";
  stMsg = {text: "Saving…", bad: false, refresh: false}; stDraw();
  let a;
  try { a = await stPost({action: "save", field, value}); }
  catch (e) { a = {ok: false, error: "the dashboard did not answer"}; }
  if (a && a.ok) {
    if (a.status) stAnswer = a.status;
    stMsg = {text: `Saved. .env was backed up first (${trStr(a.backup) || "data/env-backups/"}).`, bad: false, refresh: true};
  } else stMsg = {text: "Not saved: " + (trStr(a && a.error) || "no answer"), bad: true, refresh: false};
  stDraw();
}
async function stRefresh() {
  stMsg = {text: "Queueing the refresh…", bad: false, refresh: false}; stDraw();
  let a;
  try { a = await stPost({action: "refresh"}); }
  catch (e) { a = {ok: false, error: "the dashboard did not answer"}; }
  stMsg = a && a.ok
    ? {text: `Queued ${trStr(a.task) || "the refresh"}: 13F holders, then company profiles.${a.held ? " " + trStr(a.held) : ""}`, bad: false, refresh: false}
    : {text: "Not queued: " + (trStr(a && a.error) || "no answer"), bad: true, refresh: true};
  stDraw();
}
function traderHtml(a, now, tab) {
  // Research reads its own catalog, not the status document.
  if (trTabName(tab) === "research") return rsHtml();
  // So does Companies: trader's company profiles.
  if (trTabName(tab) === "companies") return cpHtml();
  // And Settings: its own small answer, never the status document.
  if (trTabName(tab) === "settings") return stHtml();
  if (!a || typeof a !== "object") a = {ok: false, error: "no answer from the dashboard"};
  if (a.ok && a.doc) return trDoc(trNormalize(a.doc), tab);
  const doc = trNormalize(a.last_good), gen = doc ? trWhen(doc.generated_at) : null;
  const ageFrom = gen != null ? gen : a.last_good_at;
  const head = `<div class="tr-stale">${trBadge("unknown", "status unavailable:")} `
    + `${esc(trStr(a.error) || "unknown reason")}`
    + `<div class="sub">${doc ? `Below is the last good document, ${esc(trAgeWords(ageFrom != null ? now - ageFrom : null))}`
        + (doc.generated_at ? ` (generated ${esc(trFmt(doc.generated_at))})` : "") + "."
        : "No good document since the dashboard started, so there is nothing older to show."}</div></div>`;
  return head + (doc && doc.sections ? `<div class="tr-old">${trDoc(doc, tab)}</div>` : "");
}
function traderIsOpen() {
  return document.getElementById("tradermodal").style.display === "flex";
}
function toggleTrader() {
  const m = document.getElementById("tradermodal");
  const open = !traderIsOpen();
  showSheet(m, open);
  if (open) { trTab(traderTab); refreshTrader(); if (traderTab === "research") refreshResearch(); if (traderTab === "companies") refreshCompanies(); if (traderTab === "settings") refreshSettings(); }
}
// Which tab is shown: only what is drawn changes, from the answer already held.
function trTab(t) {
  const was = traderTab;
  traderTab = trTabName(t);
  if (was !== traderTab) swapIn(document.getElementById("trbody"));
  if (traderTab === "research" && was !== "research" && traderIsOpen()) refreshResearch();
  if (traderTab === "companies" && was !== "companies" && traderIsOpen()) refreshCompanies();
  if (traderTab === "settings" && was !== "settings" && traderIsOpen()) refreshSettings();
  for (const [k] of TRADER_TABS) {
    const b = document.getElementById("trtab-" + k);
    if (b) { b.className = "tr-tab" + (k === traderTab ? " on" : ""); b.setAttribute && b.setAttribute("aria-selected", String(k === traderTab)); }
    // On a phone the row scrolls sideways: keep the chosen tab in sight.
    if (b && k === traderTab && b.scrollIntoView && b.parentElement && b.parentElement.scrollWidth > b.parentElement.clientWidth)
      b.scrollIntoView({block: "nearest", inline: "nearest"});
  }
  drawTrader();
}
function drawTrader() {
  if (traderTab === "research") { rsDraw(); return; }
  if (traderTab === "companies") { cpDraw(); return; }
  if (traderTab === "settings") { stDraw(); return; }
  if (!traderAnswer) return;
  setHTML(document.getElementById("trbody"), traderHtml(traderAnswer, Date.now() / 1000, traderTab));
  trHideTip();
}
// The charts' hover tooltip: the words a point carries in data-tip, beside
// the pointer, or the finger on a phone (a tap; see the listeners below). Drawing only.
function trShowTip(target, x, y) {
  const tip = document.getElementById("trtip"), el = target && target.closest ? target.closest("[data-tip]") : null;
  if (!tip) return;
  if (!el) { trHideTip(); return; }
  tip.textContent = el.getAttribute("data-tip");
  tip.style.display = "block";
  const w = (typeof window !== "undefined" && window.innerWidth) || 1000;
  tip.style.left = Math.max(4, Math.min(x + 12, w - 240)) + "px";
  tip.style.top = (y + 14) + "px";
}
function trHideTip() {
  const tip = document.getElementById("trtip");
  if (tip) tip.style.display = "none";
}
async function refreshTrader() {
  const ask = ++traderAsk;
  let a;
  try { a = await readJSON("/api/trader"); }
  catch (e) { a = {ok: false, error: "the dashboard did not answer (" + (e && e.message || e) + ")", last_good: lastTrader}; }
  if (ask !== traderAsk) return;
  if (a && a.ok && a.doc) lastTrader = a.doc;
  else if (a && !a.last_good && lastTrader) a = Object.assign({}, a, {last_good: lastTrader});
  traderAnswer = a || {ok: false, error: "no answer from the dashboard"};
  drawTrader();
  const doc = a && a.ok ? a.doc : null;
  document.getElementById("trasof").textContent = doc && doc.generated_at
    ? "data as of " + trFmt(doc.generated_at) : "";
  if (traderTab === "research") refreshResearch();
  if (traderTab === "companies") refreshCompanies();
}
let lastTrader = null, traderAnswer = null, traderTab = "summary";
if (typeof window !== "undefined" && window.addEventListener)
  window.addEventListener("focus", () => { if (traderIsOpen()) refreshTrader(); });
{
  const tb = typeof document !== "undefined" && document.getElementById("trbody");
  if (tb && tb.addEventListener) {
    // A mouse hovers; a finger only taps. A tap may send no pointermove, and
    // its lift sends pointerleave straight after -- so a tap shows the tip on
    // click (which comes after that leave), tapping off a point hides it, and
    // only a mouse or pen leaving the charts hides it.
    tb.addEventListener("pointermove", e => trShowTip(e.target, e.clientX, e.clientY));
    tb.addEventListener("click", e => { if (!rsClick(e) && !cpClick(e)) trShowTip(e.target, e.clientX, e.clientY); });
    tb.addEventListener("pointerleave", e => { if (!e || e.pointerType !== "touch") trHideTip(); });
  }
}

// --- trader companies: the Companies tab ---
// Read-only, like the rest of the view: trader's trader/companies/profile.py
// writes data/companies/index.json and data/companies/<TICKER>.json (schema:
// trader docs/companies_schema.md); the dashboard only reads them
// (trader_companies.py) through two GETs:
//   /api/trader/companies             the index: one row a company
//   /api/trader/companies?ticker=<T>  one company's profile, whole
// Its buttons only change what is drawn: the list or a company's page, the
// search, and which source paragraph is in view. Every number on the page is
// a value from the profile, only formatted: none is worked out here (a
// ratio, a median, a growth figure -- trader computed and traced each one).
// A value the profile doesn't have is "not reported", with the profile's own
// reason from unknown[] when it gives one. Filing and model text is
// untrusted: everything is escaped, and only an https:// link is a link.
let cpAnswer = null, cpLast = null, cpAsk = 0, cpAskedAt = 0;
const cpDocs = {};
let cpView = {ticker: null};
let cpQuery = "";
let cpParaTo = "";                         // a source paragraph scrolled to once drawn
let cpParasOpen = false;                   // the source paragraphs stay open once a [n] is followed
let cpScrollTo = "";                       // ?sec=: a section scrolled to once it is drawn
// Text is a string or a number; anything else off-schema shows as nothing.
const cpE = v => esc(typeof v === "string" ? v : typeof v === "number" && isFinite(v) ? String(v) : "");
const cpNum = v => typeof v === "number" && isFinite(v);
const CP_NA = `<span class="sub">not reported</span>`;
function cpIndex() {
  const a = cpAnswer;
  return a && a.ok && a.index ? a.index : a && a.last_good ? a.last_good : null;
}
function cpList() {
  const x = cpIndex();
  return x && Array.isArray(x.companies) ? x.companies.filter(c => c && typeof c.ticker === "string") : [];
}
// The formats: each one only ever shows the value it is given.
function cpMoney(v) {
  if (!cpNum(v)) return "—";
  const a = Math.abs(v), s = v < 0 ? "−" : "";
  for (const [d, u] of [[1e12, "T"], [1e9, "B"], [1e6, "M"], [1e3, "K"]])
    if (a >= d) return s + "$" + (a / d).toLocaleString("en-US", {minimumFractionDigits: 1, maximumFractionDigits: 1}) + u;
  return s + "$" + a.toLocaleString("en-US", {maximumFractionDigits: 0});
}
function cpPct(v, signed) {
  if (!cpNum(v)) return "—";
  const t = Math.abs(v * 100).toFixed(1) + "%";
  return (v < 0 ? "−" : signed && v > 0 ? "+" : "") + t;
}
function cpFix(v, d, suffix) {
  if (!cpNum(v)) return "—";
  return (v < 0 ? "−" : "") + Math.abs(v).toLocaleString("en-US", {minimumFractionDigits: d, maximumFractionDigits: d}) + (suffix || "");
}
const cpX = v => cpFix(v, 1, "×");
const cpInt = v => cpFix(v, 0);
const cpPrice = v => cpNum(v) ? "$" + cpFix(v, 2) : "—";
function cpGet(o, path) {
  let x = o;
  for (const k of path.split(".")) { if (x == null || typeof x !== "object") return undefined; x = x[k]; }
  return x;
}
// The profile's own reason a field is missing: unknown[] by exact path, or a parent's.
function cpWhy(doc, path) {
  const u = doc && Array.isArray(doc.unknown) ? doc.unknown : [];
  const hit = u.find(x => x && x.field === path) || u.find(x => x && typeof x.field === "string" && path.startsWith(x.field + "."));
  return hit ? hit.reason : "";
}
// A value, or "not reported" -- and why, under it (block) or on hover (inline).
function cpOr(doc, path, fmt, block) {
  const v = cpGet(doc, path);
  if (cpNum(v)) return fmt(v);
  const why = cpWhy(doc, path);
  if (block) return CP_NA + (why ? ` <span class="sub cp-why">${cpE(why)}</span>` : "");
  return why ? `<span class="sub" title="${cpE(why)}">not reported</span>` : CP_NA;
}
function cpLink(url, words) {
  return typeof url === "string" && /^https:\/\/[^\s"<>]+$/.test(url)
    ? `<a href="${cpE(url)}" target="_blank" rel="noopener noreferrer">${words}</a>` : words;
}
const CP_STATUS = {ok: "ok", partial: "warn", refused: "warn", unavailable: "unknown", not_generated: "unknown"};
function cpStatus(word, label) {
  const s = typeof word === "string" ? word : "";
  return trBadge(CP_STATUS[s] || "unknown", (label ? label + " " : "") + (s ? s.replace(/_/g, " ") : "not reported"));
}

// --- the frame ---
function cpHead() {
  const a = cpAnswer, x = cpIndex();
  let h = "";
  if (a && !a.ok) {
    h += `<div class="tr-stale">${trBadge("unknown", "company index unavailable:")} ${cpE(a.error || "unknown reason")}`
      + `<div class="sub">${x ? "Below is the last index read" + (a.last_good_at ? ", " + cpE(trAgeWords(Date.now() / 1000 - a.last_good_at)) : "") + "."
        : "Nothing has been read since the dashboard started, so there is nothing older to show."}</div></div>`;
  }
  if (x && !cpView.ticker) h += `<div class="rs-meta sub">${cpE(cpList().length)} companies · index built ${cpE(trFmt(x.built_at) || "at an unknown time")}`
    + (x.unreadable_companies ? ` · ${cpE(x.unreadable_companies)} entries unreadable` : "") + ` · read-only research: nothing here trades</div>`;
  return h;
}
function cpHtml() {
  if (!cpAnswer) return `<div class="hint">Reading trader's company profiles…</div>`;
  return cpHead() + `<div class="rs-body cp-body">${cpView.ticker ? cpCompanyPage(cpView.ticker) : cpListPage()}</div>`;
}

// --- (1) the list ---
function cpMatches(c, q) {
  q = (q || "").trim().toLowerCase();
  if (!q) return true;
  const hay = [c.ticker, c.name].map(x => x == null ? "" : String(x)).join(" ").toLowerCase();
  return q.split(/\s+/).every(w => hay.includes(w));
}
function cpListPage() {
  const L = cpList();
  if (!L.length) return `<p class="sub">${trBadge("unknown", "no companies")} ${cpE(cpIndex() ? "The index lists no companies." : "No index has been read.")}</p>`;
  return `<div class="rs-filters"><input type="search" data-cpf="q" placeholder="Search tickers and names" value="${cpE(cpQuery)}" aria-label="search companies"></div>`
    + `<div id="cplist">${cpRows()}</div>`;
}
function cpRows() {
  const L = cpList(), shown = L.filter(c => cpMatches(c, cpQuery));
  const count = `<div class="sub rs-count">${shown.length} of ${L.length}${cpQuery ? ` · <button class="linkish" data-cp="clear">clear search</button>` : ""}</div>`;
  if (!shown.length) return count + `<p class="sub">No company matches.</p>`;
  return count + `<div class="rs-rows">` + shown.map(cpRow).join("") + `</div>`;
}
function cpRow(c) {
  const chips = [c.in_live_universe === true ? `<span class="rs-fam">live universe</span>` : c.in_live_universe === false ? `<span class="rs-fam">not in the live universe</span>` : "",
    c.on_watchlist === true ? `<span class="rs-fam">watchlist</span>` : ""].filter(Boolean).join(" ");
  const gaps = Array.isArray(c.gaps) ? c.gaps.filter(g => typeof g === "string") : [];
  const err = c.error || c.last_error;
  return `<div class="rs-row cp-row">`
    + `<button class="rs-open" data-cp="open" data-t="${cpE(c.ticker)}">`
    + `<span class="rs-name">${cpE(c.name || c.ticker)} <span class="sub mono">${cpE(c.ticker)}</span></span>`
    + `<span class="rs-tags">${chips}${c.as_of ? ` <span class="sub">as of ${cpE(c.as_of)}</span>` : ""}</span>`
    + (gaps.length ? `<span class="rs-why sub">gaps: ${gaps.map(g => `<span class="mono">${cpE(g)}</span>`).join(", ")}</span>` : "")
    + (err ? `<span class="rs-why sub">${trBadge("bad", c.error ? "build failed:" : "last build failed:")} ${cpE(err)}</span>` : "")
    + `</button>`
    + `<div class="cp-states">${cpStatus(c.summary_status, "summary")}${cpStatus(c.insiders_status, "insiders")}</div>`
    + `</div>`;
}

// --- (2) a company's own page ---
function cpCompanyPage(t) {
  const back = `<p class="rs-back"><button class="linkish" data-cp="list">← Companies</button></p>`;
  const got = cpDocs[t];
  if (!got) return back + `<div class="hint">Reading ${cpE(t)}'s profile…</div>`;
  if (!got.ok || !got.company || typeof got.company !== "object")
    return back + `<p class="sub">${trBadge("unknown", "profile unavailable")} ${cpE(got.error || "no profile")}</p>`;
  const d = got.company;
  let stale = "";
  if (got.stale) stale = `<div class="tr-stale">${trBadge("unknown", "profile unreadable now:")} ${cpE(got.error || "")}`
    + `<div class="sub">Below is the last good profile${got.last_good_at ? ", " + cpE(trAgeWords(Date.now() / 1000 - got.last_good_at)) : ""}.</div></div>`;
  if (got.listed && got.listed.last_error) stale += `<div class="tr-stale">${trBadge("warn", "last build failed:")} ${cpE(got.listed.last_error)}`
    + `<div class="sub">This is the previous profile, which still verified.</div></div>`;
  return back + stale + cpTop(d) + cpTiles(d)
    + `<div class="tr-grid cp-grid">`
    + `<div class="tr-card wide" data-cpsec="summary">${cpSummary(d)}</div>`
    + `<div class="tr-card wide" data-cpsec="price">${cpPriceCard(d)}</div>`
    + `<div class="tr-card wide" data-cpsec="financials">${cpFinancials(d)}</div>`
    + `<div class="tr-card" data-cpsec="peers">${cpPeers(d)}</div>`
    + `<div class="tr-card" data-cpsec="momentum">${cpMomentum(d)}</div>`
    + `<div class="tr-card wide" data-cpsec="events">${cpEvents(d)}</div>`
    + `<div class="tr-card wide" data-cpsec="insiders">${cpInsiders(d)}</div>`
    + `<div class="tr-card wide" data-cpsec="unknown">${cpUnknown(d)}</div>`
    + `</div>`
    + `<p class="sub cp-foot">Built ${cpE(trFmt(d.built_at) || d.built_at || "at an unknown time")} from <span class="mono">data/companies/${cpE(d.ticker)}.json</span>`
    + (d.trace && typeof d.trace === "object" ? `; ${cpE(Object.keys(d.trace).length)} numbers, each traced by trader to its source file` : "")
    + `. Read-only: nothing here trades.</p>`;
}
function cpTop(d) {
  const c = d.company || {}, p = d.price || {};
  const facts = [c.exchange, c.cik ? "CIK " + c.cik : "", c.sic ? `SIC ${c.sic} ${c.sic_description || ""}` : "",
    c.fiscal_year_end ? "fiscal year ends " + c.fiscal_year_end : ""].filter(Boolean).map(cpE).join(" · ");
  const uni = c.in_live_universe === true ? `in the live momentum sleeve's universe${c.universe_as_of ? " (as of " + cpE(c.universe_as_of) + ")" : ""}`
    : c.in_live_universe === false ? "not in the live universe" : "live universe not reported";
  const held = Array.isArray(c.held_by_sleeves) && c.held_by_sleeves.length
    ? "held by " + c.held_by_sleeves.map(cpE).join(", ") : "not held by the live book";
  return `<div class="cp-top"><div class="sub">${facts}</div>`
    + `<h3>${cpE(c.name || d.ticker)} <span class="sub mono">${cpE(d.ticker)}</span></h3>`
    + `<div class="sub">Close <b>${cpOr(d, "price.close", cpPrice)}</b>${p.date ? " on " + cpE(p.date) : ""} (trader's bar store) · ${uni} · `
    + `<span class="rs-fam">${held}</span>${c.on_watchlist === true ? ` <span class="rs-fam">on watchlist</span>` : ""}`
    + ` · as of ${cpE(d.as_of || "?")}</div>`
    + (c.watch_note ? `<p class="sub">Watchlist note: ${cpE(c.watch_note)}</p>` : "") + `</div>`;
}
function cpTiles(d) {
  const v = d.valuation || {}, m = d.momentum || {}, pe = d.peers || {}, q = (d.financials || {}).latest_quarter || {};
  // A tile: the value big, what it is, then its context -- or why it is missing.
  const tile = (path, fmt, key, sub) => {
    const x = cpGet(d, path), why = cpNum(x) ? "" : cpWhy(d, path);
    return `<div class="cp-tile"><div class="tr-big">${cpNum(x) ? fmt(x) : CP_NA}</div><div class="sub">${key}</div>`
      + (why ? `<div class="sub cp-tsub">${cpE(why)}</div>` : sub ? `<div class="sub cp-tsub">${sub}</div>` : "") + `</div>`;
  };
  return `<div class="cp-tiles">`
    + tile("valuation.market_cap", cpMoney, "Market cap",
      cpNum(v.shares_outstanding) ? `${cpE(cpInt(v.shares_outstanding))} shares (${cpE(v.shares_as_of || "?")}) × close` : "")
    + tile("valuation.pe", cpX, `P/E${v.fy_net_income_end ? ", FY " + cpE(v.fy_net_income_end) + " net income" : ""}`,
      cpNum(pe.median_pe) ? `peer median ${cpE(cpX(pe.median_pe))}${cpNum(pe.pe_vs_median) ? ` · ${cpE(cpPct(pe.pe_vs_median, true))} vs median` : ""}`
        : `peer median ${cpOr(d, "peers.median_pe", cpX)}`)
    + tile("momentum.ret_12_1", v => cpPct(v, true), "12-1 month return")
    + tile("momentum.vol_1y", v => cpPct(v, false), "1-year volatility", `SPY correlation ${cpOr(d, "momentum.corr_spy_1y", v => cpFix(v, 2))}`)
    + tile("momentum.below_52w_high", v => cpPct(v, true), "vs 52-week high",
      cpNum(m.high_52w) ? `high ${cpE(cpPrice(m.high_52w))}${m.high_52w_date ? " on " + cpE(m.high_52w_date) : ""}` : "")
    + tile("financials.latest_quarter.revenue_yoy", v => cpPct(v, true), `Revenue YoY${q.end ? ", quarter ended " + cpE(q.end) : ""}`,
      q.derived_q4 === true ? "fiscal Q4 derived from the 10-K" : "")
    + `</div>`;
}
function cpSummary(d) {
  const s = d.summary || {}, src = s.source || {};
  let h = `<h4>What it does</h4>`;
  const srcWords = src.form ? cpLink(src.url, `${cpE(src.form)}${src.filed ? " filed " + cpE(src.filed) : ""}`) : "";
  if (s.status !== "ok") {
    return h + `<p>${cpStatus(s.status, "summary")} ${cpE(s.reason || "no reason given")}</p>`
      + (srcWords ? `<p class="sub">Source: ${srcWords}, Item 1 (Business).</p>` : "");
  }
  const paras = s.paragraphs && typeof s.paragraphs === "object" ? s.paragraphs : {};
  const sent = Array.isArray(s.sentences) ? s.sentences : [];
  const refused = Array.isArray(s.refused) ? s.refused : [];
  h += sent.length ? `<p class="cp-sum">` + sent.map(x => `${cpE(x && x.text)}${Array.isArray(x && x.paragraphs)
      ? x.paragraphs.map(n => ` <button class="cp-ref" data-cp="para" data-n="${cpE(n)}" title="paragraph ${cpE(n)} of the filing">[${cpE(n)}]</button>`).join("") : ""}`).join(" ") + `</p>`
    : `<p class="sub">No sentence passed the check.</p>`;
  h += `<p class="sub">Written by a model from ${srcWords || "the 10-K"}, Item 1${s.prompt_version ? " (prompt " + cpE(s.prompt_version) + ")" : ""}. `
    + `Each sentence cites the filing's paragraphs it came from; a sentence that could not be traced to them is refused, not shown. `
    + `The check proves the words came from the filing, not that the summary is fair.</p>`;
  const keys = Object.keys(paras).sort((a, b) => (parseInt(a, 10) || 0) - (parseInt(b, 10) || 0));
  if (keys.length) h += `<details class="cp-paras"${cpParasOpen || cpParaTo ? " open" : ""}><summary>Source paragraphs (${keys.length})</summary>`
    + keys.map(k => `<p class="cp-para" data-cppara="${cpE(k)}"><b>[${cpE(k)}]</b> ${cpE(paras[k])}</p>`).join("") + `</details>`;
  if (refused.length) h += `<details class="cp-refused"><summary>Refused sentences (${refused.length})</summary>`
    + refused.map(r => `<p class="sub">${cpE(r && r.text)} — <i>${cpE(r && r.reason)}</i></p>`).join("") + `</details>`;
  return h;
}
function cpPriceCard(d) {
  const ph = d.price_history || {}, pts = Array.isArray(ph.points) ? ph.points.filter(p => p && typeof p.date === "string") : [];
  const t = d.ticker || "company";
  let h = `<h4>Price vs SPY</h4><div class="sub">Growth of 1 since ${cpE(ph.base_date || "?")}, every 5th shared close, trader's bar store</div>`;
  if (!pts.length) return h + `<p class="sub">${trBadge("unknown", "not reported")} ${cpE(cpWhy(d, "price_history") || "no price history in the profile")}</p>`;
  const series = [{label: t, short: t, cls: "s1", dates: pts.map(p => p.date), values: pts.map(p => cpNum(p.company) ? p.company : null)},
    {label: "SPY", short: "SPY", cls: "s2", dates: pts.map(p => p.date), values: pts.map(p => cpNum(p.spy) ? p.spy : null)}];
  const fmt = v => v.toFixed(2) + "×";
  return h + rsLegend(series) + rsChart(series, {fmt, base: 1, label: `${t} vs SPY, growth of 1`})
    + `<details class="tr-tbl"><summary>Table view (${pts.length} closes)</summary><div class="tr-x"><table>`
    + `<tr><th>date</th><th class="r">${cpE(t)}</th><th class="r">SPY</th></tr>`
    + pts.map(p => `<tr><td>${cpE(p.date)}</td><td class="r">${cpNum(p.company) ? cpE(fmt(p.company)) : "—"}</td><td class="r">${cpNum(p.spy) ? cpE(fmt(p.spy)) : "—"}</td></tr>`).join("")
    + `</table></div></details>`;
}
function cpFinancials(d) {
  const f = d.financials || {}, ann = Array.isArray(f.annual) ? f.annual.filter(y => y && typeof y === "object") : [], q = f.latest_quarter;
  let h = `<h4>Financial trend</h4>`;
  if (!ann.length) h += `<p class="sub">${trBadge("unknown", "not reported")} ${cpE(cpWhy(d, "financials.annual") || "no fiscal years in the profile")}</p>`;
  else {
    const cell = (i, k, fmt) => { const v = ann[i][k]; return cpNum(v) ? cpE(fmt(v)) : `<span class="sub" title="${cpE(cpWhy(d, `financials.annual.${f.annual.indexOf(ann[i])}.${k}`))}">—</span>`; };
    h += `<div class="tr-x"><table><tr><th>fiscal year end</th><th>filed</th><th class="r">revenue</th><th class="r">net income</th>`
      + `<th class="r">operating cash flow</th><th class="r">net margin</th><th class="r">cash − net income</th></tr>`
      + ann.map((y, i) => `<tr><td class="tr-nw">${cpE(y.fiscal_year_end)}</td><td class="tr-nw">${cpE(y.filed)}</td>`
        + `<td class="r">${cell(i, "revenue", cpMoney)}${y.revenue_q4_derived === true ? "*" : ""}</td><td class="r">${cell(i, "net_income", cpMoney)}</td>`
        + `<td class="r">${cell(i, "operating_cash_flow", cpMoney)}</td><td class="r">${cell(i, "net_margin", v => cpPct(v, false))}</td>`
        + `<td class="r${cpNum(y.cash_minus_net_income) && y.cash_minus_net_income < 0 ? " cp-neg" : ""}">${cell(i, "cash_minus_net_income", cpMoney)}`
        + `${cpNum(y.cash_minus_net_income) && y.cash_minus_net_income < 0 ? " ⚠" : ""}</td></tr>`).join("")
      + `</table></div>`;
    const gaps = ann.map((y, i) => [f.annual.indexOf(y), y]).flatMap(([i, y]) => ["revenue", "net_income", "operating_cash_flow", "net_margin", "cash_minus_net_income"]
      .filter(k => !cpNum(y[k])).map(k => [y.fiscal_year_end, k, cpWhy(d, `financials.annual.${i}.${k}`)])).filter(g => g[2]);
    if (gaps.length) h += `<ul class="sub cp-gaps">` + gaps.map(g => `<li>${cpE(g[0])} ${cpE(g[1].replace(/_/g, " "))}: ${cpE(g[2])}</li>`).join("") + `</ul>`;
  }
  if (q && typeof q === "object")
    h += `<p class="sub">Latest quarter, ended ${cpE(q.end || "?")} (filed ${cpE(q.filed || "?")}): revenue ${cpOr(d, "financials.latest_quarter.revenue", cpMoney)}, `
      + `${cpOr(d, "financials.latest_quarter.revenue_yoy", v => cpPct(v, true))} on the quarter ended ${cpE(q.prior_year_end || "?")}`
      + `${q.derived_q4 === true ? " (a fiscal Q4 derived from the 10-K)" : ""}.</p>`;
  h += `<div class="tr-note">SEC XBRL as first filed. Annual revenue is the fiscal year's four quarters; * includes a fiscal Q4 derived as annual − Q1−Q3. `
    + `Cash − net income below zero (⚠) means earnings ran ahead of cash.</div>`;
  return h;
}
function cpPeers(d) {
  const p = d.peers || {}, v = d.valuation || {}, c = d.company || {};
  const mem = Array.isArray(p.members) ? p.members.filter(x => x && typeof x === "object") : [];
  let h = `<h4>Valuation vs peers</h4>`;
  h += `<div class="tr-x"><table><tr><th>company</th><th class="r">market cap</th><th class="r">P/E</th><th>fiscal year</th></tr>`
    + `<tr class="cp-hit"><td><b>${cpE(d.ticker)}</b> <span class="sub">${cpE(c.name || "")}</span></td><td class="r">${cpE(cpMoney(v.market_cap))}</td>`
    + `<td class="r">${cpE(cpX(v.pe))}</td><td class="tr-nw">${cpE(v.fy_net_income_end || "")}</td></tr>`
    + mem.map(x => `<tr><td><b>${cpE(x.ticker)}</b> <span class="sub">${cpE(x.name || x.sic_description || "")}${x.sic ? " · SIC " + cpE(x.sic) : ""}</span></td>`
      + `<td class="r">${cpE(cpMoney(x.market_cap))}</td><td class="r">${cpE(cpX(x.pe))}</td><td class="tr-nw">${cpE(x.pe_fiscal_year_end || "")}</td></tr>`).join("")
    + `</table></div>`;
  if (!mem.length) h += `<p class="sub">${trBadge("unknown", "no peers")} ${cpE(cpWhy(d, "peers") || "the profile lists none")}</p>`;
  if (mem.length || cpNum(p.median_pe))
    h += `<p>Peer median P/E <b>${cpOr(d, "peers.median_pe", cpX)}</b> · ${cpE(d.ticker)} vs the median <b>${cpOr(d, "peers.pe_vs_median", v => cpPct(v, true))}</b></p>`;
  const fy = k => v[k] ? ` (FY ${cpE(v[k])})` : "";
  h += `<table class="tr-kv cp-val">`
    + `<tr><th>P/CF</th><td class="r">${cpOr(d, "valuation.pcf", cpX)}</td></tr>`
    + `<tr><th>Operating cash flow${fy("fy_operating_cash_flow_end")}</th><td class="r">${cpOr(d, "valuation.fy_operating_cash_flow", cpMoney)}</td></tr>`
    + `<tr><th>Net income${fy("fy_net_income_end")}</th><td class="r">${cpOr(d, "valuation.fy_net_income", cpMoney)}</td></tr>`
    + `<tr><th>Shares outstanding${v.shares_as_of ? " (" + cpE(v.shares_as_of) + ")" : ""}</th><td class="r">${cpOr(d, "valuation.shares_outstanding", cpInt)}</td></tr>`
    + `<tr><th>Split multiplier since that count</th><td class="r">${cpOr(d, "valuation.split_multiplier", v => cpFix(v, 2))}</td></tr>`
    + `</table>`
    + (p.rule ? `<div class="tr-note">How the peers were picked: ${cpE(p.rule)}</div>` : "");
  return h;
}
function cpMomentum(d) {
  const m = d.momentum || {};
  const row = (k, v, note) => `<tr><th>${k}</th><td class="r"><b>${v}</b></td><td class="sub">${note || ""}</td></tr>`;
  const hold = m.would_hold === true ? trBadge("ok", "yes") : m.would_hold === false ? trBadge("unknown", "no") : trBadge("unknown", "not decided");
  return `<h4>Momentum &amp; risk</h4><div class="tr-x"><table class="cp-mom">`
    + row("12-1 month return", cpOr(d, "momentum.ret_12_1", v => cpPct(v, true)), "close 21 bars ago / 252 bars ago")
    + row("Sleeve signal", cpOr(d, "momentum.sleeve_signal", v => cpPct(v, true)), "the live sleeve's raw ranking value: 126-bar return to 21 bars ago")
    + row("Rank on that signal", `${cpOr(d, "momentum.sleeve_rank", cpInt)} of ${cpOr(d, "momentum.universe_size", cpInt)}`, "across the live universe")
    + row("Risk-adjusted", cpOr(d, "momentum.risk_adjusted", v => cpFix(v, 2)), "sleeve signal / annualised volatility")
    + row("1-year volatility", cpOr(d, "momentum.vol_1y", v => cpPct(v, false)), "")
    + row("1-year max drawdown", cpOr(d, "momentum.max_drawdown_1y", v => cpPct(v, true)),
      m.max_drawdown_peak_date ? `peak ${cpE(m.max_drawdown_peak_date)}${m.max_drawdown_trough_date ? ", trough " + cpE(m.max_drawdown_trough_date) : ""}` : "")
    + row("52-week high", cpOr(d, "momentum.high_52w", cpPrice), `${m.high_52w_date ? cpE(m.high_52w_date) + " · " : ""}closes, not intraday highs`)
    + row("Correlation with SPY, 1 year", cpOr(d, "momentum.corr_spy_1y", v => cpFix(v, 2)), "")
    + `</table></div>`
    + `<p class="cp-hold"><b>Would the live momentum sleeve hold it?</b> ${m.would_hold_reason ? cpE(m.would_hold_reason) : hold}</p>`
    + (m.would_hold_note ? `<div class="tr-note">${cpE(m.would_hold_note)}</div>` : "");
}
function cpEvents(d) {
  const e = d.events || {}, it = Array.isArray(e.items) ? e.items.filter(x => x && typeof x === "object") : [];
  let h = `<h4>Recent events</h4><div class="sub">8-Ks and 10-K/10-Q filings since ${cpE(e.since || "?")}${e.source ? " · " + cpE(e.source) : ""}, newest first</div>`;
  if (!it.length) return h + `<p class="sub">${trBadge("unknown", "none")} ${cpE(cpWhy(d, "events") || "no filings in the window")}</p>`;
  return h + `<div class="tr-x"><table class="cp-ev"><tr><th>filed</th><th>form · items</th><th>plain English</th><th>topic</th></tr>`
    + it.map(x => {
      const items = Array.isArray(x.items) ? x.items.filter(i => i && typeof i === "object") : [];
      return `<tr><td class="tr-nw">${cpE(x.filed)}${x.report_date && x.report_date !== x.filed ? `<div class="sub">event ${cpE(x.report_date)}</div>` : ""}</td>`
        + `<td class="cp-form">${cpLink(x.url, cpE(x.form || "?"))}${items.length ? " " + items.map(i => `<span title="${cpE(i.name)}">${cpE(i.code)}</span>`).join(", ") : ""}</td>`
        + `<td class="tr-sl">${cpE(x.plain || "")}</td><td>${x.topic ? `<span class="rs-fam">${cpE(x.topic)}</span>` : ""}</td></tr>`;
    }).join("") + `</table></div>`;
}
function cpInsiders(d) {
  const s = d.insiders || {}, tx = Array.isArray(s.transactions) ? s.transactions.filter(x => x && typeof x === "object") : [];
  let h = `<h4>Insiders (Form 4)</h4><p>${cpStatus(s.status, "Form 4s")}${s.reason ? " " + cpE(s.reason) : ""}</p>`
    + `<div class="sub">Open-market buys and sales since ${cpE(s.since || "?")}: buys ${cpOr(d, "insiders.buy_value", cpMoney)}, sales ${cpOr(d, "insiders.sell_value", cpMoney)}`
    + `${s.amendments_not_read === true ? " · amended forms (4/A) exist and were not read" : ""}.`
    + `${s.status && s.status !== "ok" ? " Filings not read are not the same as insiders not trading." : ""}</div>`;
  if (!tx.length) return h + `<p class="sub">No transactions shown.</p>`;
  const plan = v => v === true ? "yes" : v === false ? "no" : `<span class="sub" title="the form predates the 10b5-1 box">—</span>`;
  return h + `<div class="tr-x"><table class="cp-ins"><tr><th>filed</th><th>who</th><th>role</th><th>type</th><th class="r">shares</th><th class="r">price</th>`
    + `<th class="r">value</th><th class="r">held after</th><th>10b5-1 plan</th></tr>`
    + tx.map(x => `<tr><td class="tr-nw">${cpLink(x.url, cpE(x.filed || "?"))}${x.txn_date && x.txn_date !== x.filed ? `<div class="sub">traded ${cpE(x.txn_date)}</div>` : ""}</td>`
      + `<td class="tr-sl">${cpE(x.owner || "")}</td>`
      + `<td class="tr-sl">${Array.isArray(x.roles) ? x.roles.map(cpE).join(", ") : ""}${x.officer_title ? `<div class="sub">${cpE(x.officer_title)}</div>` : ""}</td>`
      + `<td>${x.code === "P" ? "<b>" + cpE(x.kind || "purchase") + "</b>" : cpE(x.kind || x.code || "")}</td>`
      + `<td class="r">${cpE(cpInt(x.shares))}</td><td class="r">${cpE(cpPrice(x.price))}</td><td class="r">${cpE(cpMoney(x.value))}</td>`
      + `<td class="r">${cpE(cpInt(x.owned_after))}</td><td>${plan(x.plan_10b5_1)}</td></tr>`).join("")
    + `</table></div><div class="tr-note">Purchases are the documented signal; sales under a 10b5-1 plan carry little information.</div>`;
}
function cpUnknown(d) {
  const u = Array.isArray(d.unknown) ? d.unknown.filter(x => x && typeof x === "object") : [];
  return `<h4>What the profile could not read</h4>` + (u.length
    ? `<ul class="cp-unknown">` + u.map(x => `<li><span class="mono">${cpE(x.field)}</span>: ${cpE(x.reason)}</li>`).join("") + `</ul>`
    : `<p class="sub">Nothing: every field was read.</p>`);
}

// --- reading, and acting on the tab's own buttons ---
async function refreshCompanies(force) {
  if (!force && cpAnswer && Date.now() - cpAskedAt < 55000) { cpDraw(); cpLoadOpen(false); return; }
  const ask = ++cpAsk;
  cpAskedAt = Date.now();
  let a;
  try { a = await readJSON("/api/trader/companies"); }
  catch (e) { a = {ok: false, error: "the dashboard did not answer (" + (e && e.message || e) + ")"}; }
  if (ask !== cpAsk) return;
  if (a && a.ok && a.index) cpLast = a.index;
  else if (a && !a.last_good && cpLast) a = Object.assign({}, a, {last_good: cpLast});
  cpAnswer = a || {ok: false, error: "no answer from the dashboard"};
  cpDraw();
  cpLoadOpen(true);
}
function cpLoadOpen(again) { if (cpView.ticker) cpLoad(cpView.ticker, again); }
async function cpLoad(t, force) {
  if (!t || (cpDocs[t] && cpDocs[t].ok && !force)) { cpDraw(); return; }
  let a;
  try { a = await readJSON("/api/trader/companies?ticker=" + encodeURIComponent(t)); }
  catch (e) { a = {ok: false, error: "the dashboard did not answer (" + (e && e.message || e) + ")"}; }
  // A failed re-read keeps the profile already on screen, marked stale.
  if ((!a || !a.ok) && cpDocs[t] && cpDocs[t].ok)
    a = Object.assign({}, cpDocs[t], {stale: true, error: (a && a.error) || "no answer"});
  cpDocs[t] = a || {ok: false, error: "no answer"};
  cpDraw();
}
function cpOnTab() { return traderTab === "companies" && traderIsOpen(); }
function cpDraw() {
  if (traderTab !== "companies") return;
  const b = document.getElementById("trbody");
  if (b) setHTML(b, cpHtml());
  trHideTip();
  // Only once the page is really drawn: the profile can arrive before the index.
  const drawn = cpAnswer && cpView.ticker && cpDocs[cpView.ticker];
  if (cpParaTo && b && b.querySelector && drawn) {
    const el = b.querySelector(`[data-cppara="${cpParaTo.replace(/[^0-9A-Za-z]/g, "")}"]`);
    cpParaTo = "";
    if (el && el.scrollIntoView) el.scrollIntoView({block: "center"});
  }
  if (cpScrollTo && b && b.querySelector && drawn) {
    const el = b.querySelector(`[data-cpsec="${cpScrollTo}"]`);
    cpScrollTo = "";
    if (el && el.scrollIntoView) el.scrollIntoView({block: "start"});
  }
}
function cpGo(t) {
  cpView = {ticker: t || null};
  cpParasOpen = false;
  if (t) cpLoad(t);
  const b = document.getElementById("trbody");
  if (b) { swapIn(b); if (b.scrollIntoView) b.scrollTop = 0; }
  const box = document.querySelector && document.querySelector("#tradermodal .box");
  if (box) box.scrollTop = 0;
  cpDraw();
}
// The tab's buttons (data-cp), from the view's one click listener. True when it was one.
function cpClick(e) {
  const t = e && e.target, el = t && t.closest ? t.closest("[data-cp]") : null;
  if (!el || !el.getAttribute) return false;
  const act = el.getAttribute("data-cp");
  if (act === "open") cpGo(el.getAttribute("data-t"));
  else if (act === "list") cpGo(null);
  else if (act === "clear") { cpQuery = ""; cpDraw(); }
  else if (act === "para") { cpParaTo = el.getAttribute("data-n") || ""; cpParasOpen = true; cpDraw(); }
  else return false;
  if (e.preventDefault) e.preventDefault();
  return true;
}
function cpInput(e) {
  const el = e && e.target, k = el && el.getAttribute ? el.getAttribute("data-cpf") : null;
  if (k !== "q") return;
  cpQuery = el.value || "";
  const box = document.getElementById("cplist");
  if (box) setHTML(box, cpRows());
}
// The deep link's own words: t=<TICKER> (a company's page), else the list;
// sec=<section> scrolls to one of its cards.
function cpFromQuery(t, sec) {
  cpView = {ticker: typeof t === "string" && /^[A-Z.]{1,10}$/.test(t) ? t : null};
  cpScrollTo = /^[a-z]+$/.test(sec || "") ? sec : "";
}
function cpToQuery(q) { if (cpView.ticker) q.set("t", cpView.ticker); }
{
  const tb = typeof document !== "undefined" && document.getElementById("trbody");
  if (tb && tb.addEventListener) tb.addEventListener("input", cpInput);
  let cpT = 0;
  if (typeof window !== "undefined" && window.addEventListener)
    window.addEventListener("resize", () => { clearTimeout(cpT); cpT = setTimeout(() => { if (cpOnTab()) { const b = document.getElementById("trbody"); if (b) b._html = null; cpDraw(); } }, 200); });
}

// --- trader research: the Research tab ---
// Read-only, like the rest of the view: trader's scripts/research_catalog.py
// writes data/research/catalog.json (schema: trader docs/research_catalog_
// schema.md) and its study docs live in docs/; the dashboard only reads them
// (trader_research.py) through three GETs:
//   /api/trader/research            the catalog without curves, and the reports
//   /api/trader/research?entry=<id> one entry with its curves
//   /api/trader/report?name=<doc>   one study doc's markdown
// Its buttons only change what is drawn: which page (library, a strategy,
// compare, the map, reports, a report), the filters and the compare set.
// Nothing is a default number: a metric or a curve the catalog doesn't have
// is "not reported", with the catalog's own reason.
const RS_PAGES = [["library", "Library"], ["map", "Map"], ["compare", "Compare"], ["reports", "Reports"]];
// A verdict is its icon and word, never colour alone; the colour is the
// view's status classes (ok / warn / bad / unknown).
const RS_VERDICTS = {
  live: ["ok", "●", "live"], pass: ["ok", "✓", "passed"], lead: ["ok", "→", "lead"],
  shadow: ["warn", "◐", "shadow"], pending: ["warn", "…", "pending"],
  fail: ["bad", "✕", "failed"], null: ["unknown", "∅", "no effect"],
  drop: ["unknown", "–", "dropped"], superseded: ["unknown", "↷", "superseded"],
  retire: ["unknown", "⏏", "retired"], tool: ["unknown", "⚙", "tool"],
};
// The map's three groups: a categorical identity, in the fixed series order.
const RS_GROUPS = [["kept", "kept or still running", "s1", ["live", "shadow", "pending", "pass", "lead"]],
  ["failed", "failed its test", "s2", ["fail", "null"]],
  ["other", "dropped, superseded or a tool", "s0", ["drop", "superseded", "retire", "tool"]]];
const RS_METRICS = {
  cagr: "CAGR (a year)", vol: "Volatility (a year)", sharpe: "Sharpe", mdd: "Worst fall (max drawdown)",
  halt_margin_pp: "Room to the 40% halt", sharpe_h1: "Sharpe, first half", sharpe_h2: "Sharpe, second half",
  turnover: "Turnover", corr_live_book: "Correlation with the live book",
  d_sharpe_vs_plus_spy: "Sharpe gain vs book + 25% SPY", p_vs_plus_spy: "p (vs book + 25% SPY)",
};
const RS_KINDS = {json: "from the study's JSON", quote: "quoted from the write-up", derived: "derived",
  computed: "computed here by trader", missing: "not recorded"};
// The compare set's own colours: a slot per strategy, kept while it stays,
// so removing one never repaints the others.
const RS_MAX_CMP = 4;
let rsAnswer = null, rsLast = null, rsAsk = 0, rsAskedAt = 0;
const rsEntries = {}, rsReports = {};
let rsView = {page: "library", id: null, doc: null};
let rsFilter = {family: "", verdict: "", q: ""};
let rsCmp = [];                            // [{id, slot}]
let rsScrollTo = "";                       // ?sec=: a heading scrolled to once it is drawn
const rsE = v => esc(v == null ? "" : String(v));
const rsNum = v => typeof v === "number" && isFinite(v);
function rsCat() {
  const a = rsAnswer;
  return a && a.ok && a.catalog ? a.catalog : a && a.last_good ? a.last_good : null;
}
function rsList() { const c = rsCat(); return c && Array.isArray(c.entries) ? c.entries.filter(e => e && e.id) : []; }
function rsFind(id) { return rsList().find(e => e.id === id) || null; }
const rsOwn = (o, k) => Object.prototype.hasOwnProperty.call(o, k) ? o[k] : undefined;
function rsVerdict(status) {
  const v = rsOwn(RS_VERDICTS, status) || ["unknown", "?", status ? String(status) : "no verdict"];
  return `<span class="tr-st ${v[0]}" title="verdict: ${rsE(v[2])}"><span aria-hidden="true">${v[1]}</span> ${rsE(v[2])}</span>`;
}
function rsMetric(e, k) {
  const m = e && e.metrics || {}, ex = m.extra && typeof m.extra === "object" ? m.extra : {};
  const x = rsOwn(m, k) !== undefined ? m[k] : rsOwn(ex, k);
  return x && typeof x === "object" ? x : null;
}
// A metric's value as words, by its unit.
function rsFmt(v, unit) {
  if (!rsNum(v)) return "—";
  const sgn = (x, d) => (x > 0 ? "+" : x < 0 ? "−" : "") + Math.abs(x).toFixed(d);
  switch (unit) {
    case "fraction": return (v < 0 ? "−" : "") + Math.abs(v * 100).toFixed(1) + "%";
    case "ratio": return (v < 0 ? "−" : "") + Math.abs(v).toFixed(2);
    case "p": return v < 0.001 ? "p < 0.001" : "p = " + v.toFixed(3);
    case "pp": return sgn(v, 1) + "pp";
    case "days": return Math.round(v) + " days";
    default: return (Math.abs(v) >= 100 ? Math.round(v).toLocaleString("en-US") : v.toFixed(2)) + (unit ? " " + unit : "");
  }
}
function rsVal(e, k) { const m = rsMetric(e, k); return m && rsNum(m.value) ? m.value : null; }
// The halt margin, honestly: a monthly-harness drawdown only sees month-end
// marks, so (0.40 + its MaxDD) is an upper bound -- the daily margin is that
// or less (trader 552b783). Older catalogs give it as halt_margin_pp; newer
// ones as extra.halt_margin_upper_bound_pp (bound: "upper").
function rsMargin(e) {
  const m = rsMetric(e, "halt_margin_pp"), ub = rsMetric(e, "halt_margin_upper_bound_pp");
  // Read from the margin's own basis, not the entry's harness: a monthly study
  // can quote an engine sleeve's margin (T1-C1, M6).
  const monthly = /monthly harness/i.test((m && m.basis) || "");
  if (m && rsNum(m.value)) return {v: m.value, bound: monthly, basis: m.basis || ""};
  if (ub && rsNum(ub.value)) return {v: ub.value, bound: true, basis: ub.basis || ""};
  return {v: null, bound: false, why: (m && m.missing) || "no halt margin recorded"};
}
function rsMarginWords(g) {
  return rsNum(g.v) ? (g.bound ? "≤ " : "") + rsFmt(g.v, "pp") : "not reported";
}

// --- the frame: sub-pages, a staleness banner, the catalog's own line ---
function rsNav() {
  const p = rsView.page === "entry" ? "library" : rsView.page === "report" ? "reports" : rsView.page;
  return `<div class="rs-nav" role="tablist">` + RS_PAGES.map(([k, w]) =>
    `<button class="rs-pg${k === p ? " on" : ""}" role="tab" aria-selected="${k === p}" data-rs="page" data-page="${k}">`
    + `${rsE(w)}${k === "compare" && rsCmp.length ? ` <span class="rs-n">${rsCmp.length}</span>` : ""}</button>`).join("") + `</div>`;
}
function rsHead() {
  const a = rsAnswer, c = rsCat();
  let h = "";
  if (a && !a.ok) {
    h += `<div class="tr-stale">${trBadge("unknown", "research catalog unavailable:")} ${rsE(a.error || "unknown reason")}`
      + `<div class="sub">${c ? "Below is the last catalog read" + (a.last_good_at ? ", " + rsE(trAgeWords(Date.now() / 1000 - a.last_good_at)) : "") + "."
        : "Nothing has been read since the dashboard started, so there is nothing older to show."}</div></div>`;
  }
  if (c) h += `<div class="rs-meta sub">${rsE(rsList().length)} strategies · catalog built ${rsE(trFmt(c.generated_at) || "at an unknown time")}`
    + (c.source_commit ? ` from trader <span class="mono">${rsE(c.source_commit)}</span>` : "")
    + (c.unreadable_entries ? ` · ${rsE(c.unreadable_entries)} entries unreadable` : "") + `</div>`;
  return h;
}
function rsHtml() {
  if (!rsAnswer) return rsNav() + `<div class="hint">Reading trader's research catalog…</div>`;
  const p = rsView.page;
  let body;
  if (p === "entry") body = rsEntryPage(rsView.id);
  else if (p === "compare") body = rsComparePage();
  else if (p === "map") body = rsMapPage();
  else if (p === "reports") body = rsReportsPage();
  else if (p === "report") body = rsReportPage(rsView.doc);
  else body = rsLibraryPage();
  return rsNav() + rsHead() + `<div class="rs-body">${body}</div>`;
}

// --- (1) the library ---
function rsMatches(e, f) {
  if (f.family && e.family !== f.family) return false;
  if (f.verdict && e.status !== f.verdict) return false;
  const q = (f.q || "").trim().toLowerCase();
  if (!q) return true;
  const hay = [e.id, e.name, e.family, e.kind, e.status, e.what_it_is, e.digest_row, (e.verdict || {}).reason]
    .map(x => x == null ? "" : String(x)).join(" ").toLowerCase();
  return q.split(/\s+/).every(w => hay.includes(w));
}
function rsOpts(values, chosen, all) {
  return `<option value="">${rsE(all)}</option>` + values.map(([v, w, n]) =>
    `<option value="${rsE(v)}"${v === chosen ? " selected" : ""}>${rsE(w)} (${n})</option>`).join("");
}
function rsCounted(key, word) {
  const n = {};
  for (const e of rsList()) if (typeof e[key] === "string" && e[key]) n[e[key]] = (n[e[key]] || 0) + 1;
  return Object.keys(n).sort().map(k => [k, word ? word(k) : k, n[k]]);
}
function rsLibraryPage() {
  const L = rsList();
  if (!L.length) return `<p class="sub">${trBadge("unknown", "no strategies")} ${rsE(rsCat() ? "The catalog has no entries." : "No catalog has been read.")}</p>`;
  const fam = rsCounted("family"), ver = rsCounted("status", s => (RS_VERDICTS[s] || [0, 0, s])[2]);
  return `<div class="rs-filters">`
    + `<input type="search" data-rsf="q" placeholder="Search names, ideas, reasons" value="${rsE(rsFilter.q)}" aria-label="search strategies">`
    + `<select data-rsf="family" aria-label="family">${rsOpts(fam, rsFilter.family, "every family")}</select>`
    + `<select data-rsf="verdict" aria-label="verdict">${rsOpts(ver, rsFilter.verdict, "every verdict")}</select>`
    + `</div><div id="rslist">${rsRows()}</div>`;
}
function rsRows() {
  const L = rsList(), shown = L.filter(e => rsMatches(e, rsFilter));
  const count = `<div class="sub rs-count">${shown.length} of ${L.length}${rsFilter.family || rsFilter.verdict || rsFilter.q
    ? ` · <button class="linkish" data-rs="clear">clear filters</button>` : ""}</div>`;
  if (!shown.length) return count + `<p class="sub">Nothing matches these filters.</p>`;
  return count + `<div class="rs-rows">` + shown.map(rsRow).join("") + `</div>`;
}
function rsRow(e) {
  const g = rsMargin(e), inCmp = rsCmp.some(c => c.id === e.id);
  const fig = (label, v) => `<div class="rs-fig"><span class="sub">${label}</span><b>${v}</b></div>`;
  const sh = rsMetric(e, "sharpe"), cg = rsMetric(e, "cagr"), dd = rsMetric(e, "mdd");
  const canCmp = !!(e.series && e.series.strategy);
  return `<div class="rs-row">`
    + `<button class="rs-open" data-rs="open" data-id="${rsE(e.id)}">`
    + `<span class="rs-name">${rsE(e.name || e.id)}</span>`
    + `<span class="rs-tags">${rsVerdict(e.status)} <span class="rs-fam">${rsE(e.family || "no family")}</span>`
    + ` <span class="sub mono">${rsE(e.id)}</span></span>`
    + `<span class="rs-why sub">${rsE((e.verdict || {}).reason || "")}</span></button>`
    + `<div class="rs-figs">${fig("Sharpe", rsFmt(sh && sh.value, "ratio"))}${fig("CAGR", rsFmt(cg && cg.value, "fraction"))}`
    + `${fig("worst fall", rsFmt(dd && dd.value, "fraction"))}${fig("to halt", rsMarginWords(g))}</div>`
    + (canCmp ? `<button class="rs-add${inCmp ? " on" : ""}" data-rs="cmp" data-id="${rsE(e.id)}" aria-pressed="${inCmp}" title="${inCmp ? "remove from compare" : "add to compare"}">${inCmp ? "✓ comparing" : "+ compare"}</button>`
      : `<span class="rs-add none sub" title="${rsE((e.series || {}).missing || "no curve")}">no curve</span>`)
    + `</div>`;
}

// --- the charts: a time axis, one y scale, 2px lines, hover bands ---
// rows of series: {label, cls (s0..s4), dates, values, dash}. Dates are ISO
// days or YYYY-MM months, on one time axis, so weekly and monthly curves can
// share a chart.
function rsTime(d) {
  const m = /^(\d{4})-(\d{2})(?:-(\d{2}))?/.exec(d || "");
  if (!m) return null;
  return Date.UTC(+m[1], +m[2] - 1, m[3] ? +m[3] : 28);
}
// A chart is drawn at about the width it is seen at, so its words stay their
// real size: the tab's own width when the page has one (two charts a row
// past 1500px, as .rs-charts lays them out), less a card's padding.
function rsWidth(full) {
  const tb = typeof document !== "undefined" && document.getElementById("trbody");
  const w = (typeof window !== "undefined" && window.innerWidth) || 1000;
  let body = tb && tb.clientWidth > 0 ? tb.clientWidth : (w >= 1024 ? w - 300 : w - 24);
  if (!full && body >= 1500) body = (body - 12) / 2;
  return Math.round(Math.max(290, Math.min(1400, body - 30)));
}
function rsTicks(lo, hi, n) {
  const span = hi - lo || 1, raw = span / n, mag = Math.pow(10, Math.floor(Math.log10(raw)));
  const step = [1, 2, 2.5, 5, 10].map(x => x * mag).find(x => span / x <= n) || mag * 10;
  const out = [];
  for (let v = Math.ceil(lo / step) * step; v <= hi + 1e-9; v += step) out.push(+v.toFixed(10));
  return out;
}
function rsNearest(ts, t) {
  let lo = 0, hi = ts.length - 1;
  if (hi < 0) return -1;
  while (lo < hi) { const mid = (lo + hi) >> 1; if (ts[mid] < t) lo = mid + 1; else hi = mid; }
  return lo > 0 && Math.abs(ts[lo - 1] - t) < Math.abs(ts[lo] - t) ? lo - 1 : lo;
}
function rsChart(series, o) {
  o = o || {};
  const fmt = o.fmt || (v => v.toFixed(2));
  const S = series.map(s => {
    const pts = [];
    (s.dates || []).forEach((d, i) => { const t = rsTime(d); if (t != null) pts.push([t, rsNum(s.values[i]) ? s.values[i] : null, d]); });
    return Object.assign({}, s, {pts, ts: pts.map(p => p[0])});
  }).filter(s => s.pts.some(p => p[1] != null));
  if (!S.length) return `<div class="tr-chart empty">${trBadge("unknown", "no points to draw")}</div>`;
  const W = rsWidth(), narrow = W < 520, H = o.h || (narrow ? 190 : 230);
  const L = 46, R = S.length > 1 ? (narrow ? 64 : 92) : 14, T = 12, B = 24;
  let t0 = Infinity, t1 = -Infinity, lo = Infinity, hi = -Infinity;
  for (const s of S) for (const [t, v] of s.pts) { t0 = Math.min(t0, t); t1 = Math.max(t1, t); if (v != null) { lo = Math.min(lo, v); hi = Math.max(hi, v); } }
  if (rsNum(o.ref)) { lo = Math.min(lo, o.ref); hi = Math.max(hi, o.ref); }
  if (rsNum(o.base)) { lo = Math.min(lo, o.base); hi = Math.max(hi, o.base); }
  if (hi === lo) { hi += 1; lo -= 1; }
  const pad = (hi - lo) * 0.06; lo -= pad; hi += pad;
  if (t1 === t0) { t1 += 864e5; t0 -= 864e5; }
  const X = t => L + (t - t0) / (t1 - t0) * (W - L - R), Y = v => T + (hi - v) / (hi - lo) * (H - T - B);
  const grid = rsTicks(lo, hi, 4).map(v => `<line class="g" x1="${L}" x2="${W - R}" y1="${Y(v).toFixed(1)}" y2="${Y(v).toFixed(1)}"></line>`
    + `<text class="ax" x="${L - 5}" y="${(Y(v) + 3.5).toFixed(1)}" text-anchor="end">${rsE(fmt(v))}</text>`).join("");
  const y0 = new Date(t0).getUTCFullYear(), y1 = new Date(t1).getUTCFullYear();
  const every = Math.max(1, Math.ceil((y1 - y0 + 1) / (narrow ? 4 : 8)));
  let xt = "";
  for (let y = y0; y <= y1 + 1; y++) {
    const t = Date.UTC(y, 0, 1);
    if (t < t0 || t > t1 || (y - y0) % every) continue;
    xt += `<line class="g tick" x1="${X(t).toFixed(1)}" x2="${X(t).toFixed(1)}" y1="${H - B}" y2="${H - B + 4}"></line>`
      + `<text class="ax" x="${X(t).toFixed(1)}" y="${H - 6}" text-anchor="middle">${y}</text>`;
  }
  if (!xt) xt = `<text class="ax" x="${L}" y="${H - 6}">${rsE(S[0].pts[0][2])}</text>`;
  const ref = rsNum(o.ref) ? `<line class="ref" x1="${L}" x2="${W - R}" y1="${Y(o.ref).toFixed(1)}" y2="${Y(o.ref).toFixed(1)}"></line>`
    + `<text class="reft" x="${W - R - 4}" y="${(Y(o.ref) + 13).toFixed(1)}" text-anchor="end">${rsE(o.refLabel || "")}</text>` : "";
  const base = rsNum(o.base) ? `<line class="base" x1="${L}" x2="${W - R}" y1="${Y(o.base).toFixed(1)}" y2="${Y(o.base).toFixed(1)}"></line>` : "";
  const lines = S.map(s => {
    let d = "", pen = false;
    for (const [t, v] of s.pts) {
      if (v == null) { pen = false; continue; }
      d += (pen ? "L" : "M") + X(t).toFixed(1) + " " + Y(v).toFixed(1); pen = true;
    }
    return `<path class="ln ${s.cls}${s.dash ? " dash" : ""}" d="${d}"></path>`;
  }).join("");
  // Direct labels at each line's end (two or more series), nudged apart.
  let ends = "";
  if (S.length > 1) {
    const lab = S.map(s => { const p = [...s.pts].reverse().find(q => q[1] != null); return {s, y: Y(p[1]), v: p[1]}; })
      .sort((a, b) => a.y - b.y);
    for (let i = 1; i < lab.length; i++) if (lab[i].y - lab[i - 1].y < 13) lab[i].y = lab[i - 1].y + 13;
    const over = lab.length ? lab[lab.length - 1].y - (H - B) : 0;
    if (over > 0) lab.forEach(l => { l.y -= over; });
    ends = lab.map(l => `<text class="endl" x="${W - R + 6}" y="${(l.y + 4).toFixed(1)}">${rsE(fmt(l.v))} ${rsE(l.s.short || "")}</text>`).join("");
  }
  // Hover: a band per slice of time with every series' value there, and a crosshair.
  const nb = Math.min(narrow ? 48 : 90, Math.max(...S.map(s => s.pts.length)));
  const bw = (W - L - R) / nb;
  let bands = "";
  for (let i = 0; i < nb; i++) {
    const t = t0 + (i + 0.5) / nb * (t1 - t0), x = L + (i + 0.5) * bw;
    const parts = S.map(s => {
      const j = rsNearest(s.ts, t), p = j >= 0 ? s.pts[j] : null;
      return p && Math.abs(p[0] - t) <= Math.max(45 * 864e5, (t1 - t0) / nb) ? [p[2], `${s.label}: ${p[1] == null ? "not reported" : fmt(p[1])}`] : null;
    }).filter(Boolean);
    if (!parts.length) continue;
    const words = parts[0][0] + " · " + parts.map(p => p[1]).join(" · ");
    bands += `<g class="band"><line class="xh" x1="${x.toFixed(1)}" x2="${x.toFixed(1)}" y1="${T}" y2="${H - B}"></line>`
      + `<rect class="hit" x="${(L + i * bw).toFixed(1)}" y="0" width="${bw.toFixed(1)}" height="${H}" data-tip="${rsE(words)}"><title>${rsE(words)}</title></rect></g>`;
  }
  return `<svg class="rs-chart" viewBox="0 0 ${W} ${H}" role="img" aria-label="${rsE(o.label || "chart")}">`
    + `${grid}${xt}${base}${ref}${lines}${ends}${bands}</svg>`;
}
function rsLegend(series) {
  if (series.length < 2) return "";
  return `<div class="rs-legend">` + series.map(s => `<span><i class="sw ${s.cls}${s.dash ? " dash" : ""}"></i>${rsE(s.label)}</span>`).join("") + `</div>`;
}
// A chart's rows as a table, one row a year (the year's last point), folded under it.
function rsTable(series, fmt, unit) {
  const years = {};
  series.forEach((s, k) => (s.dates || []).forEach((d, i) => {
    const y = String(d).slice(0, 4); if (!/^\d{4}$/.test(y)) return;
    (years[y] = years[y] || {date: d, v: []});
    if (d >= years[y].date) years[y].date = d;
    years[y].v[k] = s.values[i];
  }));
  const ys = Object.keys(years).sort();
  if (!ys.length) return "";
  return `<details class="tr-tbl"><summary>table (each year's last point${unit ? ", " + rsE(unit) : ""})</summary><div class="tr-x"><table>`
    + `<tr><th>year</th>${series.map(s => `<th class="r">${rsE(s.label)}</th>`).join("")}</tr>`
    + ys.map(y => `<tr><td>${rsE(years[y].date)}</td>${series.map((s, k) =>
        `<td class="r">${rsNum(years[y].v[k]) ? rsE(fmt(years[y].v[k])) : "—"}</td>`).join("")}</tr>`).join("")
    + `</table></div></details>`;
}
const RS_CHARTS = {
  growth: {title: "Growth of $1", key: "growth", fmt: v => "$" + v.toFixed(2), base: 1},
  drawdown: {title: "Drawdown from the running peak", key: "drawdown", scale: 100, fmt: v => (v < 0 ? "−" : "") + Math.abs(v).toFixed(0) + "%",
    ref: -40, refLabel: "40% halt"},
  sharpe: {title: "Rolling 1-year Sharpe", key: "rolling_sharpe_1y", fmt: v => v.toFixed(1), base: 0},
};
function rsCurveSeries(curve, key, cls, label, dash, short, scale) {
  if (!curve || !Array.isArray(curve.dates) || !Array.isArray(curve[key])) return null;
  return {label, short, cls, dash, dates: curve.dates, values: curve[key].map(v => rsNum(v) ? v * (scale || 1) : null)};
}
function rsChartCard(kind, series, note, missing) {
  const c = RS_CHARTS[kind];
  const ok = series.filter(Boolean);
  // A curve with no value in it yet (a rolling Sharpe under a year old).
  if (ok.length && !ok.some(s => s.values.some(rsNum)))
    return `<div class="tr-card rs-cc"><h4>${rsE(c.title)}</h4><p class="sub">${trBadge("unknown", "not reported")} `
      + `${rsE(kind === "sharpe" ? "less than a year of data so far: a rolling 1-year Sharpe needs a full year" : "the curve has no values")}</p></div>`;
  if (!ok.length) return `<div class="tr-card rs-cc"><h4>${rsE(c.title)}</h4><p class="sub">${trBadge("unknown", "not reported")} ${rsE(missing || "no curve")}</p></div>`;
  return `<div class="tr-card rs-cc"><h4>${rsE(c.title)}</h4>${rsLegend(ok)}`
    + rsChart(ok, {fmt: c.fmt, ref: c.ref, refLabel: c.refLabel, base: c.base, label: c.title})
    + (note ? `<div class="tr-note">${rsE(note)}</div>` : "") + rsTable(ok, c.fmt) + `</div>`;
}

// --- (2) a strategy's own page ---
function rsEntryPage(id) {
  const slim = rsFind(id), got = rsEntries[id];
  const e = got && got.ok && got.entry ? got.entry : slim;
  if (!e) return `<p><button class="linkish" data-rs="page" data-page="library">← Library</button></p>`
    + `<p class="sub">${trBadge("unknown", "not in the catalog")} No strategy ${rsE(id)} in this catalog.</p>`;
  const v = e.verdict || {}, r = e.rules || {}, d = e.data || {}, s = e.series || {};
  const inCmp = rsCmp.some(c => c.id === e.id);
  const kv = (o, keys) => `<table class="tr-kv">` + keys.map(([k, w]) => `<tr><th>${rsE(w)}</th><td>${o[k] ? rsE(o[k]) : '<span class="sub">not reported</span>'}</td></tr>`).join("") + `</table>`;
  let charts;
  if (!got) charts = `<div class="hint">Reading its curves…</div>`;
  else if (!got.ok) charts = `<p class="sub">${trBadge("unknown", "curves unavailable")} ${rsE(got.error)}</p>`;
  else charts = rsEntryCharts(e);
  const g = rsMargin(e);
  return `<p class="rs-back"><button class="linkish" data-rs="page" data-page="library">← Library</button></p>`
    + `<div class="rs-title"><h3>${rsE(e.name || e.id)}</h3><div>${rsVerdict(e.status)} <span class="rs-fam">${rsE(e.family || "no family")}</span>`
    + ` <span class="sub">${rsE(e.kind || "")} · <span class="mono">${rsE(e.id)}</span>${e.digest_row ? " · digest row " + rsE(e.digest_row) : ""}</span>`
    + (s.strategy || (got && got.ok && got.entry.series && got.entry.series.strategy)
      ? ` <button class="rs-add${inCmp ? " on" : ""}" data-rs="cmp" data-id="${rsE(e.id)}" aria-pressed="${inCmp}">${inCmp ? "✓ comparing" : "+ compare"}</button>` : "")
    + `</div></div>`
    + `<div class="tr-verdict ${(RS_VERDICTS[e.status] || ["unknown"])[0]} rs-v"><p><b>Verdict:</b> ${rsE(v.reason || "no reason recorded")}</p></div>`
    + `<div class="rs-heads">`
    + [["Sharpe", rsFmt(rsVal(e, "sharpe"), "ratio")], ["CAGR", rsFmt(rsVal(e, "cagr"), "fraction")],
       ["Worst fall", rsFmt(rsVal(e, "mdd"), "fraction")], ["Room to the 40% halt", rsMarginWords(g)]]
      .map(([k, x]) => `<div><div class="sub">${k}</div><div class="tr-big">${x}</div></div>`).join("") + `</div>`
    + (g.bound && rsNum(g.v) ? `<div class="tr-note">Monthly harness: month-end marks never see an intra-month trough, so the daily margin is this or less.</div>` : "")
    + `<div class="tr-grid rs-text">`
    + `<div class="tr-card wide"><h4>What it is</h4><p>${rsE(e.what_it_is || "not reported")}</p></div>`
    + `<div class="tr-card"><h4>Why it might work</h4><p>${rsE(e.why_it_might_work || "not reported")}</p></div>`
    + `<div class="tr-card"><h4>Why it might not</h4><p>${rsE(e.why_it_might_not || "not reported")}</p></div>`
    + `<div class="tr-card"><h4>Rules as tested</h4>${kv(r, [["universe", "universe"], ["signal", "signal"], ["rebalance", "rebalance"], ["sizing", "sizing"]])}</div>`
    + `<div class="tr-card"><h4>Data</h4>${kv(d, [["window", "window"], ["inputs", "inputs"], ["harness", "harness"]])}</div>`
    + `</div>`
    + `<h4 class="tr-h" data-rssec="perf">Performance</h4>${charts}`
    + `<h4 class="tr-h" data-rssec="metrics">Metrics</h4>${rsMetricsTable(e)}`
    + `<h4 class="tr-h" data-rssec="sources">Sources</h4>${rsSources(e)}`;
}
function rsEntryCharts(e) {
  const s = e.series || {}, st = s.strategy, cp = s.comparator;
  const miss = s.missing || "the catalog has no curve for this strategy";
  const name = st && st.label ? st.label : "this strategy", cname = cp && cp.label ? cp.label : "comparator";
  const mk = (k, sc) => [rsCurveSeries(st, RS_CHARTS[k].key, "s1", name, false, "this", sc),
    rsCurveSeries(cp, RS_CHARTS[k].key, "s0", cname, true, "comp.", sc)];
  const res = s.resolution ? `${s.resolution} points` : "";
  const span = s.span && s.span.start ? `${s.span.start} → ${s.span.end}` : "";
  const top = [res, span, s.note].filter(Boolean).join(" · ");
  const book = e.kind === "book" ? " For a book the halt reads each sleeve's own drawdown, not this line: "
    + (((rsMetric(e, "halt_margin_pp") || {}).binding_sleeve) ? `the ${rsMetric(e, "halt_margin_pp").binding_sleeve} sleeve binds.` : "see the metrics.") : "";
  const ddNote = st ? `Drawn from the ${st.drawdown_curve || st.curve || "?"} curve.` + book : "";
  let live = "";
  if (s.live && s.live.strategy) {
    const L = s.live, c = L.computed || {}, b = c.book || {}, y = c.spy || {};
    live = `<h4 class="tr-h">Paper trading since the reset</h4><div class="tr-grid">`
      + rsChartCard("growth", [rsCurveSeries(L.strategy, "growth", "s1", L.strategy.label || "paper book", false, "paper"),
          rsCurveSeries(L.comparator, "growth", "s0", (L.comparator || {}).label || "SPY", true, "SPY")], L.note)
      + `<div class="tr-card"><h4>Paper vs SPY</h4><table><tr><th></th><th class="r">return</th><th class="r">vol</th><th class="r">worst fall</th></tr>`
      + [["paper book", b], ["SPY", y]].map(([w, x]) => `<tr><td>${w}</td><td class="r">${rsFmt(x.total_return, "fraction")}</td><td class="r">${rsFmt(x.vol_ann, "fraction")}</td><td class="r">${rsFmt(x.mdd, "fraction")}</td></tr>`).join("")
      + `</table><div class="tr-note">${rsE(c.method || "")}${b.start ? ` ${rsE(b.start)} → ${rsE(b.end)}, ${rsE(b.sessions)} sessions.` : ""}</div></div></div>`;
  }
  return (top ? `<div class="sub rs-span">${rsE(top)}</div>` : "") + `<div class="tr-grid rs-charts">`
    + rsChartCard("growth", mk("growth"), cp ? `Comparator: ${cname}, re-based to $1 at this strategy's start.` : "", miss)
    + rsChartCard("drawdown", mk("drawdown", 100), ddNote, miss)
    + rsChartCard("sharpe", mk("sharpe"), "Trailing one year, in excess of T-bills; blank until a full year exists.", miss)
    + `</div>` + live;
}
function rsMetricRow(e, k, label) {
  const m = rsMetric(e, k);
  const tip = m ? [m.basis, m.kind === "json" && m.source ? `${m.source}${Array.isArray(m.path) ? " → " + m.path.join(".") : ""}` : "",
    m.kind === "quote" && m.quote ? `“${m.quote}” (${m.source || "?"})` : "", m.formula ? m.formula + (m.derived_from ? " of " + m.derived_from : "") : "",
    m.method || "", m.binding_sleeve ? "binding sleeve: " + m.binding_sleeve : ""].filter(Boolean).join(" · ") : "";
  let val;
  if (!m) val = `<span class="sub">not reported</span>`;
  else if (!rsNum(m.value)) val = `<span class="sub">not reported${m.missing ? " — " + rsE(m.missing) : ""}</span>`;
  else val = `<b>${rsE(k === "halt_margin_pp" ? rsMarginWords(rsMargin(e)) : rsFmt(m.value, m.unit))}</b>`;
  return `<tr${tip ? ` data-tip="${rsE(tip)}" title="${rsE(tip)}"` : ""}><th>${rsE(label)}</th><td class="r">${val}</td>`
    + `<td class="sub">${m ? rsE(RS_KINDS[m.kind] || m.kind || "") : ""}${m && m.basis ? `<div class="rs-basis">${rsE(m.basis)}</div>` : ""}</td></tr>`;
}
function rsMetricsTable(e) {
  const c = rsCat() || {};
  const keys = Array.isArray(c.metric_keys) && c.metric_keys.some(k => typeof k === "string")
    ? c.metric_keys.filter(k => typeof k === "string") : Object.keys(RS_METRICS);
  const extra = Object.keys(((e.metrics || {}).extra) || {}).sort();
  return `<div class="tr-card"><div class="tr-x"><table class="rs-mt"><tr><th>metric</th><th class="r">value</th><th>how · measured on</th></tr>`
    + keys.map(k => rsMetricRow(e, k, rsOwn(RS_METRICS, k) || k.replace(/_/g, " "))).join("")
    + (extra.length ? `<tr class="rs-sep"><th colspan="3">More, from the studies</th></tr>` + extra.map(k => rsMetricRow(e, k, k.replace(/_/g, " "))).join("") : "")
    + `</table></div><div class="tr-note">Two Sharpes compare only when their bases match: engine vs monthly harness, T-bills vs rf=0. Hover or tap a row for where its number came from.</div></div>`;
}
// A doc the Reports list has opens inside the dashboard; anything else is its path.
function rsDocLink(path) {
  const name = String(path || "").replace(/^docs\//, "");
  const listed = rsAnswer && Array.isArray(rsAnswer.reports) && rsAnswer.reports.some(r => r.name === name);
  return listed ? `<button class="linkish mono" data-rs="report" data-doc="${rsE(name)}">${rsE(path)}</button>` : `<span class="mono">${rsE(path)}</span>`;
}
function rsSources(e) {
  const s = e.sources || {}, c = s.commit || {};
  const row = (w, xs, link) => {
    const a = (Array.isArray(xs) ? xs : xs ? [xs] : []).filter(Boolean);
    return a.length ? `<tr><th>${w}</th><td>${a.map(x => link ? rsDocLink(x) : `<span class="mono">${rsE(x)}</span>`).join("<br>")}</td></tr>` : "";
  };
  const body = row("primary", s.primary, true) + row("docs", s.docs, true) + row("scripts", s.scripts) + row("data", s.data)
    + (c.sha ? `<tr><th>commit</th><td><span class="mono">${rsE(c.sha)}</span> ${rsE(c.date || "")} — ${rsE(c.subject || "")}<div class="sub">${rsE(c.how || "")}</div></td></tr>` : "");
  return `<div class="tr-card">${body ? `<table class="tr-kv">${body}</table>` : `<p class="sub">${trBadge("unknown", "not reported")} no sources recorded</p>`}</div>`;
}

// --- (3) compare: two to four strategies on one chart ---
function rsSlot() {
  const used = new Set(rsCmp.map(c => c.slot));
  for (let i = 1; i <= RS_MAX_CMP; i++) if (!used.has(i)) return i;
  return 0;
}
function rsToggleCmp(id) {
  const i = rsCmp.findIndex(c => c.id === id);
  if (i >= 0) { rsCmp.splice(i, 1); return true; }
  if (rsCmp.length >= RS_MAX_CMP) { if (typeof toast === "function") toast(`Compare holds ${RS_MAX_CMP}; remove one first.`); return false; }
  rsCmp.push({id, slot: rsSlot()});
  rsLoadEntry(id);
  return true;
}
// Growth re-based to $1 at the first date every chosen curve shares (by
// time: a month is its 28th, as the charts place it).
function rsRebase(list) {
  list = list.filter(x => x.curve && Array.isArray(x.curve.dates) && x.curve.dates.length);
  const first = list.map(x => ({x, t: rsTime(x.curve.dates[0])})).filter(v => v.t != null);
  const lasts = list.map(x => rsTime(x.curve.dates[x.curve.dates.length - 1])).filter(t => t != null);
  const latest = first.length ? first.reduce((a, b) => b.t > a.t ? b : a) : null;
  const common = latest && lasts.length && latest.t <= Math.min(...lasts);
  return {from: common ? latest.x.curve.dates[0] : null, series: list.map(x => {
    const ds = x.curve.dates, g = Array.isArray(x.curve.growth) ? x.curve.growth : [];
    if (!common) return {label: x.label, short: x.short, cls: x.cls, dates: ds, values: g};
    let i0 = ds.findIndex(d => { const t = rsTime(d); return t != null && t >= latest.t - 3 * 864e5; });
    if (i0 < 0) i0 = 0;
    const b = g.slice(i0).find(rsNum);
    return {label: x.label, short: x.short, cls: x.cls, dates: ds.slice(i0), values: g.slice(i0).map(v => rsNum(v) && b ? v / b : null)};
  })};
}
function rsComparePage() {
  const L = rsList();
  const pick = L.filter(e => e.series && e.series.strategy && !rsCmp.some(c => c.id === e.id));
  const picker = rsCmp.length < RS_MAX_CMP && pick.length
    ? `<select data-rsf="add" aria-label="add a strategy to compare"><option value="">+ add a strategy…</option>`
      + pick.map(e => `<option value="${rsE(e.id)}">${rsE(e.name || e.id)}</option>`).join("") + `</select>` : "";
  const chips = rsCmp.map(c => { const e = rsFind(c.id) || {name: c.id};
    return `<span class="rs-chip"><i class="sw s${c.slot}"></i>${rsE(e.name || c.id)}<button class="linkish" data-rs="cmp" data-id="${rsE(c.id)}" aria-label="remove ${rsE(e.name || c.id)}">✕</button></span>`; }).join("");
  const head = `<div class="rs-cmphead">${chips}${picker}</div>`;
  if (rsCmp.length < 2) return head + `<p class="sub">Pick two to four strategies with curves — here, or with “+ compare” in the Library — to overlay them.</p>`;
  const got = rsCmp.map(c => ({c, a: rsEntries[c.id]}));
  if (got.some(x => !x.a)) return head + `<div class="hint">Reading their curves…</div>`;
  const bad = got.filter(x => !x.a.ok || !x.a.entry.series || !x.a.entry.series.strategy);
  const good = got.filter(x => !bad.includes(x)).map(x => ({e: x.a.entry, cls: "s" + x.c.slot, curve: x.a.entry.series.strategy}));
  const warn = bad.map(x => `<p class="sub">${trBadge("unknown", "no curve")} ${rsE((rsFind(x.c.id) || {}).name || x.c.id)}: ${rsE(x.a.ok ? (x.a.entry.series || {}).missing || "no curve" : x.a.error)}</p>`).join("");
  const lab = x => ({label: x.e.name || x.e.id, short: (x.e.id || "").slice(0, 10), cls: x.cls, curve: x.curve});
  const rb = rsRebase(good.map(lab));
  const one = (k, sc) => good.map(x => rsCurveSeries(x.curve, RS_CHARTS[k].key, x.cls, x.e.name || x.e.id, false, (x.e.id || "").slice(0, 10), sc));
  const mixed = new Set(good.map(x => (x.e.series || {}).resolution)).size > 1;
  const bases = new Set(good.map(x => ((x.e.data || {}).harness) || "?")).size > 1;
  const notes = [mixed ? "Weekly and monthly curves share the time axis; monthly ones are smoother and their drawdowns shallower." : "",
    bases ? "These were measured on different harnesses (engine vs monthly), so their Sharpes are not strictly comparable." : ""].filter(Boolean).join(" ");
  const table = `<div class="tr-card"><div class="tr-x"><table class="rs-mt"><tr><th>metric</th>${good.map(x => `<th class="r"><i class="sw ${x.cls}"></i> ${rsE(x.e.name || x.e.id)}</th>`).join("")}</tr>`
    + ["sharpe", "cagr", "vol", "mdd", "halt_margin_pp", "sharpe_h1", "sharpe_h2", "corr_live_book", "d_sharpe_vs_plus_spy"].map(k =>
      `<tr><th>${rsE(RS_METRICS[k])}</th>${good.map(x => { const m = rsMetric(x.e, k);
        return `<td class="r">${k === "halt_margin_pp" ? rsE(rsMarginWords(rsMargin(x.e))) : m && rsNum(m.value) ? rsE(rsFmt(m.value, m.unit)) : '<span class="sub">not reported</span>'}</td>`; }).join("")}</tr>`).join("")
    + `<tr><th>verdict</th>${good.map(x => `<td class="r">${rsVerdict(x.e.status)}</td>`).join("")}</tr></table></div></div>`;
  return head + warn + (notes ? `<div class="tr-note">${rsE(notes)}</div>` : "")
    + `<div class="tr-grid rs-charts">`
    + rsChartCard("growth", rb.series, rb.from ? `Each re-based to $1 at ${rb.from}, the first date all of them share.` : "They share no dates, so each starts at its own $1.")
    + rsChartCard("drawdown", one("drawdown", 100), "Each from its own running peak.")
    + rsChartCard("sharpe", one("sharpe"), "Trailing one year, in excess of T-bills.")
    + `</div><h4 class="tr-h" data-rssec="table">Side by side</h4>${table}`;
}

// --- (4) the map: every idea by Sharpe against its room to the halt ---
function rsGroup(status) { return RS_GROUPS.find(g => g[3].includes(status)) || RS_GROUPS[2]; }
function rsMapPage() {
  const L = rsList();
  const pts = [], off = [];
  for (const e of L) {
    const sh = rsVal(e, "sharpe"), g = rsMargin(e);
    if (sh != null && rsNum(g.v)) pts.push({e, x: sh, y: g.v, bound: g.bound, grp: rsGroup(e.status)});
    else off.push({e, why: sh == null ? "Sharpe " + (((rsMetric(e, "sharpe") || {}).missing) || "not reported") : "halt margin " + (g.why || "not reported")});
  }
  if (!pts.length) return `<p class="sub">${trBadge("unknown", "nothing to plot")} No strategy has both a Sharpe and a halt margin.</p>`;
  const W = rsWidth(true), narrow = W < 520, H = narrow ? 300 : 400, Lm = 44, R = 14, T = 14, B = 34;
  const xs = pts.map(p => p.x), ys = pts.map(p => p.y).concat([0]);
  let x0 = Math.min(...xs), x1 = Math.max(...xs), y0 = Math.min(...ys), y1 = Math.max(...ys);
  const px = (x1 - x0) * 0.06 || 0.1, py = (y1 - y0) * 0.08 || 1;
  x0 -= px; x1 += px; y0 -= py; y1 += py;
  const X = v => Lm + (v - x0) / (x1 - x0) * (W - Lm - R), Y = v => T + (y1 - v) / (y1 - y0) * (H - T - B);
  const grid = rsTicks(y0, y1, 4).map(v => `<line class="g" x1="${Lm}" x2="${W - R}" y1="${Y(v).toFixed(1)}" y2="${Y(v).toFixed(1)}"></line>`
    + `<text class="ax" x="${Lm - 5}" y="${(Y(v) + 3.5).toFixed(1)}" text-anchor="end">${v > 0 ? "+" : ""}${v}</text>`).join("")
    + rsTicks(x0, x1, narrow ? 4 : 7).map(v => `<line class="g" x1="${X(v).toFixed(1)}" x2="${X(v).toFixed(1)}" y1="${T}" y2="${H - B}"></line>`
    + `<text class="ax" x="${X(v).toFixed(1)}" y="${H - B + 14}" text-anchor="middle">${v.toFixed(1)}</text>`).join("");
  const axes = `<text class="ax at" x="${(Lm + W - R) / 2}" y="${H - 4}" text-anchor="middle">Sharpe →</text>`
    + `<text class="ax at" x="${Lm + 4}" y="${T + 10}">room to the halt (pp) ↑</text>`;
  const halt = `<line class="ref" x1="${Lm}" x2="${W - R}" y1="${Y(0).toFixed(1)}" y2="${Y(0).toFixed(1)}"></line>`
    + `<text class="reft" x="${W - R - 4}" y="${(Y(0) + 12).toFixed(1)}" text-anchor="end">40% halt: below would have tripped</text>`;
  // Kept ideas drawn last, so they sit on top.
  const order = [...pts].sort((a, b) => RS_GROUPS.indexOf(b.grp) - RS_GROUPS.indexOf(a.grp));
  const dots = order.map(p => {
    const tip = `${p.e.name || p.e.id} · Sharpe ${rsFmt(p.x, "ratio")} · ${p.bound ? "≤ " : ""}${rsFmt(p.y, "pp")} to the halt · ${(RS_VERDICTS[p.e.status] || [0, 0, p.e.status])[2]}`
      + (p.bound ? " · monthly harness: an upper bound" : "") + ` · ${((rsMetric(p.e, "sharpe") || {}).basis) || ""}`;
    return `<g class="pt" data-rs="open" data-id="${rsE(p.e.id)}" data-tip="${rsE(tip)}"><title>${rsE(tip)}</title>`
      + `<circle class="hit" cx="${X(p.x).toFixed(1)}" cy="${Y(p.y).toFixed(1)}" r="12"></circle>`
      + `<circle class="dot ${p.grp[2]}${p.bound ? " hollow" : ""}" cx="${X(p.x).toFixed(1)}" cy="${Y(p.y).toFixed(1)}" r="5"></circle></g>`;
  }).join("");
  const live = pts.find(p => p.e.id === "LIVE-BOOK");
  const lab = live ? `<text class="endl" x="${(X(live.x) + 8).toFixed(1)}" y="${(Y(live.y) - 8).toFixed(1)}">live book</text>` : "";
  const legend = `<div class="rs-legend">` + RS_GROUPS.map(g => `<span><i class="dotk ${g[2]}"></i>${rsE(g[1])} (${pts.filter(p => p.grp === g).length})</span>`).join("")
    + `<span><i class="dotk s0 hollow"></i>hollow = monthly harness, an upper bound</span></div>`;
  const table = `<details class="tr-tbl"><summary>table (${pts.length} plotted, highest Sharpe first)</summary><div class="tr-x"><table><tr><th>strategy</th><th class="r">Sharpe</th><th class="r">to halt</th><th>verdict</th></tr>`
    + [...pts].sort((a, b) => b.x - a.x).map(p => `<tr><td><button class="linkish" data-rs="open" data-id="${rsE(p.e.id)}">${rsE(p.e.name || p.e.id)}</button></td>`
      + `<td class="r">${rsFmt(p.x, "ratio")}</td><td class="r">${p.bound ? "≤ " : ""}${rsFmt(p.y, "pp")}</td><td>${rsVerdict(p.e.status)}</td></tr>`).join("")
    + `</table></div></details>`;
  const offList = off.length ? `<details class="tr-tbl"><summary>${off.length} not plotted (no Sharpe or no halt margin)</summary><ul class="rs-off">`
    + off.map(o => `<li><button class="linkish" data-rs="open" data-id="${rsE(o.e.id)}">${rsE(o.e.name || o.e.id)}</button> <span class="sub">— ${rsE(o.why)}</span></li>`).join("") + `</ul></details>` : "";
  return `<div class="tr-card"><h4>Every idea: Sharpe against room to the 40% halt</h4>${legend}`
    + `<svg class="rs-chart rs-map" data-rssec="plot" viewBox="0 0 ${W} ${H}" role="img" aria-label="scatter of ${pts.length} strategies by Sharpe and halt margin">`
    + `${grid}${halt}${axes}${dots}${lab}</svg>`
    + `<div class="tr-note">Tap a dot to open it. Up and right is better: more return per unit of risk, and further from the kill switch. Sharpes are on different bases (engine vs monthly harness, T-bills vs rf=0); hover a dot for its own.</div>`
    + table + offList + `</div>`;
}

// --- (5) the study write-ups ---
function rsReportsPage() {
  const R = rsAnswer && Array.isArray(rsAnswer.reports) ? rsAnswer.reports : [];
  if (!R.length) return `<p class="sub">${trBadge("unknown", "no reports")} No study docs found in trader's docs/.</p>`;
  return `<div class="rs-reps">` + R.map(r => `<button class="rs-rep" data-rs="report" data-doc="${rsE(r.name)}">`
    + `<span class="rs-name">${rsE(r.title || r.name)}</span>`
    + `<span class="sub">${rsE(r.date || "undated")} · ${r.kind === "pre-registration" ? "pre-registration" : "study"} · <span class="mono">${rsE(r.name)}</span></span></button>`).join("") + `</div>`;
}
function rsReportPage(name) {
  const a = rsReports[name];
  const back = `<p class="rs-back"><button class="linkish" data-rs="page" data-page="reports">← Reports</button></p>`;
  if (!a) return back + `<div class="hint">Reading ${rsE(name)}…</div>`;
  if (!a.ok) return back + `<p class="sub">${trBadge("unknown", "report unavailable")} ${rsE(a.error)}</p>`;
  return back + `<div class="sub rs-span">${rsE(a.date || "")} · <span class="mono">docs/${rsE(a.name)}</span></div>`
    + `<article class="rs-doc">${rsMd(a.text || "", a.name)}</article>`;
}
// Markdown, as trader writes it: headings, paragraphs, lists, tables, code,
// quotes, rules, emphasis, links and pictures. Escaped first; a picture is
// only ever one the doc names, from /api/trader/asset; a link to another
// study doc opens it here, any other link is a plain new-tab link.
function rsInline(s, doc) {
  // Code, pictures and links become placeholders as they are found, so no
  // later pattern (a link's, emphasis) ever scans markup this wrote -- a
  // picture's alt text could otherwise open a link inside its own attribute.
  const keep = [], codes = [];
  const put = h => { keep.push(h); return "\x00K" + (keep.length - 1) + "\x00"; };
  const attr = v => String(v).replace(/'/g, "&#39;");
  const plain = v => String(v).replace(/\x00K(\d+)\x00/g, (_, i) => codes[+i] != null ? codes[+i] : "");
  s = s.replace(/`([^`]+)`/g, (_, c) => { const k = keep.length; codes[k] = c; return put("<code>" + c + "</code>"); });
  s = s.replace(/!\[([^\]]*)\]\(\s*([^)\s]+)\s*\)/g, (_, alt, src) => {
    const raw = src.replace(/&amp;/g, "&");
    return put(/^[\w.\-\/]+$/.test(raw) && !raw.startsWith("/") && !raw.includes("..")
      ? `<img class="rs-img" data-rssec="picture" alt="${attr(plain(alt))}" src="/api/trader/asset?name=${encodeURIComponent(doc)}&amp;path=${encodeURIComponent(raw)}">`
      : `<span class="sub">[picture: ${plain(alt)}]</span>`);
  });
  s = s.replace(/\[([^\]]+)\]\(\s*([^)\s]+)\s*\)/g, (_, text, href) => {
    if (/^https?:\/\/[^"'<>\s]+$/.test(href)) return put(`<a href="${attr(href)}" target="_blank" rel="noopener noreferrer">`) + text + put("</a>");
    const name = href.replace(/^(\.\/|docs\/)/, "").split("#")[0];
    const listed = /^[\w.\-]+$/.test(name) && rsAnswer && Array.isArray(rsAnswer.reports) && rsAnswer.reports.some(r => r.name === name);
    return listed ? put(`<button class="linkish" data-rs="report" data-doc="${attr(name)}">`) + text + put("</button>")
      : text + put(` <span class="sub mono">(${href})</span>`);
  });
  s = s.replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>").replace(/(^|[^\w*])\*([^*\s][^*]*)\*(?!\w)/g, "$1<i>$2</i>")
       .replace(/(^|[^\w])_([^_\s][^_]*)_(?!\w)/g, "$1<i>$2</i>");
  for (let n = 0; n < 3 && s.includes("\x00K"); n++) s = s.replace(/\x00K(\d+)\x00/g, (_, i) => keep[+i]);
  return s;
}
function rsMd(src, doc) {
  const lines = esc(String(src)).replace(/\r/g, "").split("\n");
  const out = [];
  let para = [], list = null;
  const flushP = () => { if (para.length) { out.push("<p>" + rsInline(para.join(" "), doc) + "</p>"); para = []; } };
  const flushL = () => { if (list) { out.push(`<${list.t}>` + list.items.map(x => "<li>" + rsInline(x, doc) + "</li>").join("") + `</${list.t}>`); list = null; } };
  const cells = l => l.trim().replace(/^\|/, "").replace(/\|$/, "").split("|").map(c => c.trim());
  for (let i = 0; i < lines.length; i++) {
    const l = lines[i];
    if (/^\s*```/.test(l)) {
      flushP(); flushL();
      const code = [];
      for (i++; i < lines.length && !/^\s*```/.test(lines[i]); i++) code.push(lines[i]);
      out.push("<pre><code>" + code.join("\n") + "</code></pre>");
      continue;
    }
    const h = /^(#{1,6})\s+(.*)$/.exec(l);
    if (h) { flushP(); flushL(); const n = Math.min(6, h[1].length + 1); out.push(`<h${n}>${rsInline(h[2], doc)}</h${n}>`); continue; }
    if (/^\s*(-{3,}|\*{3,}|_{3,})\s*$/.test(l)) { flushP(); flushL(); out.push("<hr>"); continue; }
    if (/^\s*\|/.test(l) && i + 1 < lines.length && /^\s*\|?\s*:?-{2,}/.test(lines[i + 1])) {
      flushP(); flushL();
      const head = cells(l), rows = [];
      for (i += 2; i < lines.length && /^\s*\|/.test(lines[i]); i++) rows.push(cells(lines[i]));
      i--;
      out.push(`<div class="tr-x"><table><tr>${head.map(c => `<th>${rsInline(c, doc)}</th>`).join("")}</tr>`
        + rows.map(r => `<tr>${r.map(c => `<td>${rsInline(c, doc)}</td>`).join("")}</tr>`).join("") + `</table></div>`);
      continue;
    }
    const q = /^\s*&gt;\s?(.*)$/.exec(l);
    if (q) { flushP(); flushL(); out.push(`<blockquote>${rsInline(q[1], doc)}</blockquote>`); continue; }
    const li = /^\s*(?:([-*+])|(\d+)[.)])\s+(.*)$/.exec(l);
    if (li) {
      flushP();
      const t = li[1] ? "ul" : "ol";
      if (!list || list.t !== t) { flushL(); list = {t, items: []}; }
      list.items.push(li[3]);
      continue;
    }
    if (!l.trim()) { flushP(); flushL(); continue; }
    if (list && /^\s{2,}\S/.test(l)) { list.items[list.items.length - 1] += " " + l.trim(); continue; }
    flushL();
    para.push(l.trim());
  }
  flushP(); flushL();
  return out.join("\n");
}

// --- reading, and acting on the tab's own buttons ---
async function refreshResearch(force) {
  if (!force && rsAnswer && Date.now() - rsAskedAt < 55000) { rsDraw(); rsLoadOpen(false); return; }
  const ask = ++rsAsk;
  rsAskedAt = Date.now();
  let a;
  try { a = await readJSON("/api/trader/research"); }
  catch (e) { a = {ok: false, error: "the dashboard did not answer (" + (e && e.message || e) + ")"}; }
  if (ask !== rsAsk) return;
  if (a && a.ok && a.catalog) rsLast = a.catalog;
  else if (a && !a.last_good && rsLast) a = Object.assign({}, a, {last_good: rsLast});
  // A failed read keeps the reports it had, so docs still open and link.
  if (a && !Array.isArray(a.reports) && rsAnswer && Array.isArray(rsAnswer.reports)) a = Object.assign({}, a, {reports: rsAnswer.reports});
  rsAnswer = a || {ok: false, error: "no answer from the dashboard"};
  rsDraw();
  rsLoadOpen(true);
}
// What is on screen beyond the list: the open strategy, the compare set, the
// open report. Asked again on a real refresh (a 304 when nothing changed), so
// a rebuilt catalog reaches an open page too.
function rsLoadOpen(again) {
  if (rsView.page === "entry" && rsView.id) rsLoadEntry(rsView.id, again);
  if (rsView.page === "report" && rsView.doc) rsLoadReport(rsView.doc, again);
  for (const c of rsCmp) rsLoadEntry(c.id, again);
}
async function rsLoadEntry(id, force) {
  if (!id || (rsEntries[id] && rsEntries[id].ok && !force)) { rsDraw(); return; }
  let a;
  try { a = await readJSON("/api/trader/research?entry=" + encodeURIComponent(id)); }
  catch (e) { a = {ok: false, error: "the dashboard did not answer (" + (e && e.message || e) + ")"}; }
  rsEntries[id] = a || {ok: false, error: "no answer"};
  rsDraw();
}
async function rsLoadReport(name, force) {
  if (!name || (rsReports[name] && rsReports[name].ok && !force)) { rsDraw(); return; }
  let a;
  try { a = await readJSON("/api/trader/report?name=" + encodeURIComponent(name)); }
  catch (e) { a = {ok: false, error: "the dashboard did not answer (" + (e && e.message || e) + ")"}; }
  rsReports[name] = a || {ok: false, error: "no answer"};
  rsDraw();
}
function rsOnTab() { return traderTab === "research" && traderIsOpen(); }
function rsDraw() {
  if (traderTab !== "research") return;
  const b = document.getElementById("trbody");
  if (b) setHTML(b, rsHtml());
  trHideTip();
  const waiting = !rsAnswer || (rsView.page === "entry" ? !rsEntries[rsView.id]
    : rsView.page === "compare" ? rsCmp.some(c => !rsEntries[c.id]) : rsView.page === "report" ? !rsReports[rsView.doc] : false);
  if (rsScrollTo && b && b.querySelector && !waiting) {
    const el = b.querySelector(`[data-rssec="${rsScrollTo}"]`);
    rsScrollTo = "";
    if (el && el.scrollIntoView) el.scrollIntoView({block: "start"});
  }
}
function rsGo(page, arg) {
  if (page === "entry") { rsView = {page, id: arg, doc: null}; rsLoadEntry(arg); }
  else if (page === "report") { rsView = {page, id: null, doc: arg}; rsLoadReport(arg); }
  else rsView = {page: RS_PAGES.some(p => p[0] === page) ? page : "library", id: null, doc: null};
  const b = document.getElementById("trbody");
  if (b) { swapIn(b); if (b.scrollIntoView) b.scrollTop = 0; }
  const box = document.querySelector && document.querySelector("#tradermodal .box");
  if (box) box.scrollTop = 0;
  rsDraw();
}
// The tab's buttons (data-rs), from the view's one click listener. True when it was one.
function rsClick(e) {
  const t = e && e.target, el = t && t.closest ? t.closest("[data-rs]") : null;
  if (!el || !el.getAttribute) return false;
  const act = el.getAttribute("data-rs"), id = el.getAttribute("data-id");
  if (act === "open") rsGo("entry", id);
  else if (act === "page") rsGo(el.getAttribute("data-page"));
  else if (act === "report") rsGo("report", el.getAttribute("data-doc"));
  else if (act === "cmp") { if (rsToggleCmp(id)) rsDraw(); }
  else if (act === "clear") { rsFilter = {family: "", verdict: "", q: ""}; rsDraw(); }
  else return false;
  if (e.preventDefault) e.preventDefault();
  return true;
}
// The filters: the list below them redrawn, not the inputs (typing keeps focus).
function rsInput(e) {
  const el = e && e.target, k = el && el.getAttribute ? el.getAttribute("data-rsf") : null;
  if (!k) return;
  if (k === "add") { if (e.type === "change" && el.value) { rsToggleCmp(el.value); rsDraw(); } return; }
  rsFilter[k] = el.value || "";
  const box = document.getElementById("rslist");
  if (box) setHTML(box, rsRows());
}
// The deep link's own words: rs=map|compare|reports|entry|report, id, ids, doc.
function rsFromQuery(p, id, idList, doc, sec) {
  p = p || "";
  rsScrollTo = /^[a-z]+$/.test(sec || "") ? sec : "";
  const ids = [...new Set((idList || "").split(",").map(s => s.trim()).filter(Boolean))].slice(0, RS_MAX_CMP);
  if (ids.length) { rsCmp = []; for (const x of ids) rsCmp.push({id: x, slot: rsSlot()}); }
  if (p === "entry" && id) rsView = {page: "entry", id, doc: null};
  else if (p === "report" && doc) rsView = {page: "report", id: null, doc};
  else rsView = {page: RS_PAGES.some(x => x[0] === p) ? p : "library", id: null, doc: null};
}
function rsToQuery(q) {
  if (rsView.page !== "library") q.set("rs", rsView.page);
  if (rsView.page === "entry" && rsView.id) q.set("id", rsView.id);
  if (rsView.page === "report" && rsView.doc) q.set("doc", rsView.doc);
  if (rsCmp.length) q.set("ids", rsCmp.map(c => c.id).join(","));
}
{
  const tb = typeof document !== "undefined" && document.getElementById("trbody");
  if (tb && tb.addEventListener) {
    tb.addEventListener("input", rsInput);
    tb.addEventListener("change", rsInput);
  }
  let rsT = 0;
  if (typeof window !== "undefined" && window.addEventListener)
    window.addEventListener("resize", () => { clearTimeout(rsT); rsT = setTimeout(() => { if (rsOnTab()) { const b = document.getElementById("trbody"); if (b) b._html = null; rsDraw(); } }, 200); });
}

// --- projects overview and per-project boards ---
// The task panel answers "what needs me"; this answers "where is each project".
// Read through the bot's /tasks route (overview, board, task), which reuses a
// cached branch survey and release plan rather than asking git per poll. Every
// button is one the task panel already offers, through taskAction.
const UNFILED = "__unfiled__";            // board.UNFILED: work under no project
const BOARD_COLUMNS = [["backlog", "Backlog"], ["running", "Running"],
  ["review", "In review"], ["needs", "Needs you"], ["done", "Done · 14d"]];
let boardProject = null;                  // null: overview; "": all; UNFILED; a slug
let pageSlug = null;                      // a project's own page (projectPage), over the board
// "Show conversation turns": every message a thread takes is a task (recovery,
// cost, the turn lock), but it is the conversation, not work, so the board,
// the overview, the task panel and the badge leave them to their threads unless
// asked. Remembered per device; off by default. The bot decides which tasks
// are turns (tasks.on_board) -- this only says whether to ask for them.
const TURNS_KEY = "silkworm.showTurns";
let showTurns = false;
try { showTurns = localStorage.getItem(TURNS_KEY) === "1"; } catch (e) { showTurns = false; }
function withTurns(payload) {
  return showTurns ? Object.assign({}, payload, {turns: true}) : payload;
}
function setShowTurns(on) {
  showTurns = !!on;
  try { localStorage.setItem(TURNS_KEY, showTurns ? "1" : "0"); } catch (e) {}
  const box = document.getElementById("bturns");
  if (box) box.checked = showTurns;
  renderBoard();
  refreshTaskBadge();
  const panel = document.getElementById("taskmodal");
  if (panel && panel.style.display === "flex") renderTasks();
}
let boardDetailId = null;
let boardRows = [];                       // the overview's projects, for the picker
let lastSessions = [];                    // from loadList, for the unfiled threads
let boardTimer = null;
let boardAsk = 0;                         // newest board request; older answers are dropped
let boardForm = null;                     // the open modal form: {kind, ...}; null when closed
let boardInfo = null;                     // the open project's name and readiness, from `board`
let formProjects = [];                    // /projects list, with each one's `unready`
let formRoles = [];                       // /tasks roles: name, hint, default, held_if_unready
let goalBounds = {min: 0, max: 0};        // scoping.validate's, from the roles route

function boardIsOpen() {
  return document.getElementById("boardmodal").style.display === "flex";
}
function toggleBoard() {
  const m = document.getElementById("boardmodal");
  const open = !boardIsOpen();
  showSheet(m, open);
  if (open) {
    skelIfEmpty(document.getElementById(boardProject === null ? "bover" : "bboard"),
                boardProject === null ? "grid" : "card", 4);
    refreshBoard();
  } else closeDetail();
}
function closeBoard() {
  showSheet(document.getElementById("boardmodal"), false);
  closeDetail();
}
function setBoardCol(k) {
  boardCol = k;
  const c = document.querySelector(".bcols");
  if (c) c.dataset.show = k;
  document.querySelectorAll(".bpick button").forEach(b =>
    b.className = b.dataset.col === k ? "on" : "");
}
function setBoardProject(p) {
  boardProject = p;
  pageSlug = null;
  taskPageId = null;
  spendOpen = false;
  boardCol = "";
  // Back to the overview is back to all of it: a filter left set would only
  // turn it straight back into a board.
  if (p === null) for (const id of ["brole", "bstate", "bq"]) document.getElementById(id).value = "";
  closeDetail();
  refreshBoard();
}
function boardSearch() {
  clearTimeout(boardTimer);
  boardTimer = setTimeout(renderBoard, 250);
}
function refreshBoard() {
  renderBoard();
  if (boardDetailId) openCard(boardDetailId);
}
// Mirrors costs.fmt: unknown is "$?", a floor is "+", never a silent zero.
function fmtCost(c) {
  if (!c) return "";
  const usd = c.usd || 0;
  if (!usd && !c.complete) return "$?";
  return (usd >= 100 ? `$${Math.round(usd).toLocaleString("en-US")}` : `$${usd.toFixed(2)}`)
    + (c.complete ? "" : "+");
}
function boardFilters() {
  const proj = document.getElementById("bproj");
  const keep = boardProject === null ? "*" : boardProject;
  const listed = ["*", "", UNFILED, ...boardRows.map(p => p.slug)].includes(keep);
  // Rewritten only when the options change, so a poll does not shut the
  // picker while it is open.
  setHTML(proj, `<option value="*">overview</option><option value="">all projects</option>`
    + boardRows.map(p => `<option value="${esc(p.slug)}">${esc(p.title)}</option>`).join("")
    + `<option value="${UNFILED}">unfiled</option>`
    // a slug the overview has not listed yet
    + (listed ? "" : `<option value="${esc(keep)}">${esc(keep)}</option>`));
  if (proj.value !== keep) proj.value = keep;
  const turnsBox = document.getElementById("bturns");
  if (turnsBox && turnsBox.checked !== showTurns) turnsBox.checked = showTurns;
  document.getElementById("bvover").className = boardProject === null ? "on" : "";
  document.getElementById("bvall").className = boardProject === "" ? "on" : "";
  document.getElementById("bvunfiled").className = boardProject === UNFILED ? "on" : "";
}
function fillSelect(id, values, label) {
  const sel = document.getElementById(id);
  const keep = sel.value;
  setHTML(sel, `<option value="">${label}</option>` + values.map(v =>
    `<option value="${esc(v)}">${esc(v)}</option>`).join(""));
  const want = values.includes(keep) ? keep : "";
  if (sel.value !== want) sel.value = want;
}
async function renderBoard() {
  const box = document.querySelector("#boardmodal .box");
  if (box && box.classList) box.classList.toggle("pagemode", !!(pageSlug || taskPageId || spendOpen));
  if (pageSlug || taskPageId || spendOpen) {
    // None of the seg's three views is the one showing.
    for (const id of ["bvover", "bvall", "bvunfiled"]) {
      const b = document.getElementById(id);
      if (b) b.className = "";
    }
    return spendOpen ? loadSpend() : taskPageId ? loadTaskPage() : loadProjectPage();
  }
  const role = document.getElementById("brole").value;
  const state = document.getElementById("bstate").value;
  const q = document.getElementById("bq").value.trim();
  // A filter typed on the overview means "find it", which is a board.
  if (boardProject === null && (role || state || q)) boardProject = "";
  if (boardProject === null) {
    setHTML(document.getElementById("bboard"), "");
    return loadOverview();
  }
  setHTML(document.getElementById("bover"), "");
  boardFilters();
  // A new filter is a new set of columns: the phone's tab goes back to the
  // first that has something in it.
  const fkey = [boardProject, role, state, q].join("\u0000");
  if (fkey !== boardFilterKey) { boardFilterKey = fkey; boardCol = ""; }
  // A poll in flight when a filter changes must not land on top of the
  // filtered answer: only the newest request draws.
  const ask = ++boardAsk;
  const r = await taskRead(withTurns({action: "board", project: boardProject, role, state, q}));
  if (ask !== boardAsk) return;
  const el = document.getElementById("bboard");
  if (!r.ok) { setHTML(el, `<div class="hint">${esc(r.error || "bot offline")}</div>`); return; }
  fillSelect("brole", r.roles || [], "any role");
  fillSelect("bstate", ["proposed", "queued", "running", "blocked", "awaiting_approval",
                        "needs_input", "failed", "done"], "any state");
  boardInfo = r.info || null;
  drawKeyed(el, boardHead(boardInfo) + renderColumns(r)
    + (boardProject === UNFILED ? unfiledThreads() : ""), ".bcard[data-id]", "data-id");
}
// The open project's name, whether it can take unsupervised work, and its
// settings. Only on a project's own board: "all" and "unfiled" have none.
function boardHead(info) {
  if (!info) return "";
  return `<div class="bhead"><h3>${esc(info.title)}</h3>${
    info.unready ? `<span class="warn" title="work the runner would take on its own is held in Needs you instead">⚠ ${
      esc(info.unready)}</span>` : ""}<button class="act" onclick="newTaskForm()">+ New task</button>${
    info.release ? `<button class="ghost" onclick="releaseForm('${esc(info.slug)}')">Release…</button>` : ""}<button class="ghost" onclick="projectSettings('${
    esc(info.slug)}')">⚙ Settings</button><button class="ghost" title="readiness, health, landings, releases, branches" onclick="openProjectPage('${
    esc(info.slug)}')">Project page</button></div>`;
}
// --- a project's own page ---------------------------------------------------------
// ?view=project&slug=<p>: everything about one project in one place -- its
// readiness, its latest health checks and what is decided or being done about
// each, its App Store and TestFlight state where it is an app, what landed and
// was released in the last two weeks, what waits on you, what is queued and
// running, and its unmerged branches. Read through the bot's /tasks `project`
// action (board.project_page): stored health results and the board's cached
// survey and release plan, so opening it makes no network call of its own.
// Read-only but for the buttons the inbox and the board already have.
const HEALTH_ICON = {ok: "🟢", warn: "🟡", fail: "🔴", unknown: "⚪"};
let pageData = null;
let pageScrollTo = "";        // ?sec=<section>: scrolled into view once drawn
let pageMediaTo = "";         // ?media=<path>: opened in the viewer once drawn
const PAGE_SECTIONS = ["needs", "app", "health", "running", "queued", "unmerged", "landed", "releases"];
// A link to a project's page, for a row that is itself a link: the press
// opens the page and goes no further.
function projLink(slug, label, cls) {
  if (!slug || slug === UNFILED) return "";
  return `<span class="${cls || "proj"} plink" role="link" title="open ${esc(slug)}'s page" onclick="event.stopPropagation();openProjectPage('${
    esc(slug)}')">${esc(label || slug)}</span>`;
}
function openProjectPage(slug) {
  if (!slug || slug === UNFILED) return;
  const tm = document.getElementById("taskmodal");
  if (tm && tm.style.display === "flex") toggleTasks();
  closeDetail();
  if (pageSlug !== slug) pageData = null;
  pageSlug = slug;
  taskPageId = null;
  spendOpen = false;
  boardProject = slug;          // the board's own Back and project picker follow
  if (!boardIsOpen()) toggleBoard(); else renderBoard();
}
async function loadProjectPage() {
  const slug = pageSlug, ask = ++boardAsk;
  setHTML(document.getElementById("bboard"), "");
  const el = document.getElementById("bover");
  if (!pageData || pageData.slug !== slug) skelIfEmpty(el, "card", 4);
  const r = await taskRead({action: "project", project: slug});
  if (ask !== boardAsk || pageSlug !== slug) return;     // superseded meanwhile
  if (!r || !r.ok) {
    // Could not ask is not "nothing here": said, the last page kept.
    if (!pageData) setHTML(el, `<div class="bhead"><button class="ghost" onclick="setBoardProject(null)">‹ Projects</button><h3>${
      esc(slug)}</h3></div><div class="hint">${esc((r && r.error) || "bot offline")}</div>`);
    return;
  }
  pageData = r.page;
  drawKeyed(el, projectPageHtml(r.page), ".pgsec[data-sec]", "data-sec");
  if (pageScrollTo) {
    // Only a section the page has: the key comes from the address.
    const key = PAGE_SECTIONS.includes(pageScrollTo) ? pageScrollTo : "";
    pageScrollTo = "";
    const sec = key && el.querySelector && el.querySelector(`.pgsec[data-sec="${key}"]`);
    if (sec && sec.scrollIntoView) sec.scrollIntoView({block: "start"});
  }
}
function pgSection(key, title, n, body, empty) {
  return `<section class="pgsec" data-sec="${key}"><h4>${title}${n === null ? "" : ` · ${n}`}</h4>${
    body || `<div class="off">${empty || "none"}</div>`}</section>`;
}
function pgCheck(c) {
  const since = c.since ? ` · since ${age(c.since)}` : "";
  return `<div class="pgrow hc st-${esc(c.status)}"><div><span title="${esc(c.status)}">${
    HEALTH_ICON[c.status] || "?"}</span> <b>${esc(c.check)}</b> <span class="off">${esc(c.status)}${since}${
    c.checked_at ? ` · checked ${age(c.checked_at)}` : ""}${
    c.last_known ? ` · last known ${esc(c.last_known)}` : ""}</span>${
    c.link ? ` <a class="ghost" href="${esc(c.link)}" target="_blank" rel="noopener">open ↗</a>` : ""}</div>
    ${c.summary ? `<div class="pgsum">${esc(c.summary)}</div>` : ""}${
    c.action ? `<div class="pgact k-${esc(c.action_kind)}">→ ${esc(c.action)}</div>` : ""}${
    (c.evidence || []).length && c.status !== "ok" ? `<details class="pgev"><summary>evidence · ${
      c.evidence.length}</summary>${c.evidence.map(e => `<div>${esc(e)}</div>`).join("")}</details>` : ""}</div>`;
}
// A long list shows its first few, the rest a tap away: a busy fortnight
// lands forty things, and the sections under it would scroll off the phone.
const PG_SHOWN = 8;
function pgMore(rows, shown) {
  const n = shown || PG_SHOWN;
  if (rows.length <= n) return rows.join("");
  return rows.slice(0, n).join("") + `<details class="pgev pgmore"><summary>${rows.length - n} more</summary>${
    rows.slice(n).join("")}</details>`;
}
function pgTask(t) {
  return `<div class="pgrow open" onclick="openCard('${esc(t.id)}')"><div class="tt">${esc(t.title)}</div>
    <div class="sub">${esc(t.id)} · ${esc(t.role)} · ${age(t.created)}${t.attempts > 1 ? ` · attempt ${t.attempts}` : ""}${
      t.queue_pos ? ` · <span class="qpos">${t.priority ? "📌 " : ""}#${t.queue_pos} in queue</span>` : ""}</div></div>`;
}
function projectPageHtml(pg) {
  const rd = pg.readiness || {};
  const yes = (on, label, tip) => `<span class="${on ? "on" : "off"}" title="${esc(tip || "")}">${on ? "✓" : "✗"} ${label}</span>`;
  const needs = (pg.needs || []).filter(notGone);
  const store = pg.app || [];
  const checks = (pg.health || []).filter(c => !store.some(s => s.check === c.check));
  const fail = pg.main_failing, bad = pg.checkout_failing;
  const head = `<div class="bhead pghead"><button class="ghost" onclick="setBoardProject(null)" title="all projects">‹ Projects</button>
    <h3>${esc(pg.title)} <span class="slug">${esc(pg.slug)}</span>${pg.archived ? ` <span class="off">archived</span>` : ""}</h3>
    <button class="act" onclick="setBoardProject('${esc(pg.slug)}')">Board →</button>${
    pg.release && (pg.release.targets || []).length ? `<button class="ghost" onclick="releaseForm('${esc(pg.slug)}')">Release…</button>` : ""}<button class="ghost" onclick="projectSettings('${
    esc(pg.slug)}')">⚙ Settings</button></div>
    <div class="pgready">${yes(rd.test_cmd, "tests", rd.test_cmd || "no test command")} · ${
      yes(rd.auto_merge, "auto-merge", "reviewed, verified work lands without asking")} · ${
      yes(rd.publish, "publish", "the base is pushed to origin after each landing")}${
      pg.ci_gate ? ` · <span class="on" title="GitHub workflows that must pass before landing">✓ CI gate: ${esc(pg.ci_gate)}</span>` : ""}${
      rd.test_cmd ? ` <code class="pgcmd">${esc(rd.test_cmd)}</code>` : ""}${
      rd.unready ? `<div class="warn">⚠ ${esc(pg.slug)} ${esc(rd.unready)}</div>` : ""}${
      fail ? `<div class="warn">🔴 ${esc(fail.line)}</div>` : ""}${
      bad ? `<div class="warn">⚠️ ${esc(bad.line)}</div>` : ""}${
      pg.cost_week ? `<div class="off">this week ${fmtCost(pg.cost_week)}</div>` : ""}</div>`;
  const secs = [
    pgSection("needs", "Needs you", needs.length, pgMore(needs.map(inboxCard), 3), "nothing waits on you here"),
    store.length ? pgSection("app", "App Store &amp; TestFlight", null, store.map(pgCheck).join("")) : "",
    pgSection("health", "Health", checks.length, checks.map(pgCheck).join(""),
      pg.health_unread ? `<span class="warn">the health store could not be read (see the bot log)</span>` : "no checks have run for it"),
    pgSection("running", "Running", (pg.running || []).length, (pg.running || []).map(pgTask).join(""), "nothing running"),
    pgSection("queued", "Queued", (pg.queued || []).length, pgMore((pg.queued || []).map(pgTask)), "nothing queued"),
    pgSection("unmerged", "Unmerged branches", (pg.unmerged || []).length, (pg.unmerged || []).map(u =>
      `<div class="pgrow open" onclick="openCard('${esc(u.id)}')"><div class="tt">${esc(u.title || u.id)}</div>
        <div class="sub"><code>${esc(u.branch || "")}</code> · ${u.commits === null || u.commits === undefined ? "?" : u.commits} commit${
          u.commits === 1 ? "" : "s"}${u.local === false ? " · on the remote only" : ""}</div></div>`).join("")),
    pgSection("landed", `Landed · ${pg.days || 14}d`, (pg.landed || []).length, pgMore((pg.landed || []).map(l =>
      `<div class="pgrow open" onclick="openCard('${esc(l.id)}')"><div><code>${esc(l.head)}</code> ${esc(l.title)}</div>
        <div class="sub">${age(l.at)}${l.base ? ` · onto ${esc(l.base)}` : ""}${
          l.published === true ? " · pushed" : l.published === false ? " · not pushed" : ""}</div></div>`)), "nothing landed"),
    pgSection("releases", `Releases · ${pg.days || 14}d`, (pg.releases || []).length, (pg.releases || []).map(t =>
      `<div class="pgrow"><code>${esc(t.tag)}</code> <span class="off">${age(t.at)}</span></div>`).join("")
      + (pg.release ? `<div class="pgpend">${releaseText(pg.release)}</div>` : ""),
      pg.release ? `nothing released${releaseText(pg.release)}` : "nothing released"),
  ];
  return head + `<div class="pgrid">${secs.join("")}</div>`;
}
// On a phone the board is one column at a time (CSS shows the one named by
// data-show), picked from a row of tabs; on a laptop the tabs are hidden and
// all five columns stand side by side. The pick lasts until the project changes.
let boardCol = "", boardFilterKey = "";
function renderColumns(r) {
  // What was swiped away is not drawn while its Undo runs (pendingGone).
  const cols = {};
  for (const [k, v] of Object.entries(r.columns || {})) cols[k] = (v || []).filter(notGone);
  const n = k => (cols[k] || []).length;
  if (!BOARD_COLUMNS.some(([k]) => k === boardCol))
    boardCol = n("needs") ? "needs" : (BOARD_COLUMNS.find(([k]) => n(k)) || BOARD_COLUMNS[0])[0];
  return `<div class="bpick">` + BOARD_COLUMNS.map(([k, label]) =>
    `<button data-col="${k}" class="${k === boardCol ? "on" : ""}" onclick="setBoardCol('${k}')">${
      label}<b>${n(k)}</b></button>`).join("") + `</div>`
    + `<div class="bcols" data-show="${boardCol}">` + BOARD_COLUMNS.map(([k, label]) => {
    const items = cols[k] || [];
    return `<div class="bcol" data-col="${k}"><h4>${label} · ${items.length}</h4>${
      items.map(boardCard).join("") || `<div class="hint">—</div>`}</div>`;
  }).join("") + `</div>`;
}
function cardReview(t) {
  const rv = t.review;
  if (!rv) return "";
  const n = rv.findings + rv.followups;
  return `<div class="rv ${rv.ok ? "ok" : "bad"}" title="${esc(rv.summary || "")}">${
    rv.ok ? "✓ review passed" : "⚑ review flagged"}${n ? ` · ${rv.findings} finding${
    rv.findings === 1 ? "" : "s"}${rv.followups ? `, ${rv.followups} follow-up${
    rv.followups === 1 ? "" : "s"}` : ""}` : ""}</div>`;
}
function cardLanding(t) {
  // The same words as the task panel's landing(); a card only drops the detail.
  if (t.landing) return landing({result: {landing: t.landing}});
  if ((t.state === "done" || t.state === "cancelled") && t.unmerged)
    return `<div class="land bad">not landed — ${esc(t.unmerged.branch || "its branch")} holds ${
      t.unmerged.commits === null ? "?" : t.unmerged.commits} commit(s)${
      t.unmerged.why ? ": " + esc(t.unmerged.why) : ""}</div>`;
  return "";
}
function cardButtons(t) {
  // taskButtons() is the task panel's; its Thread button closes that panel,
  // so here it closes this one instead.
  let b = taskButtons(t).split("toggleTasks();jumpTo(").join("closeBoard();jumpTo(");
  // Only before it has run: after that, Send back with notes is the edit.
  if ((t.state === "proposed" || t.state === "queued") && t.role !== "reviewer")
    b += `<button class="ghost" onclick="editTaskForm('${esc(t.id)}')">Edit…</button>`;
  if (t.state === "queued" && t.role !== "reviewer")
    b += t.priority
      ? `<button class="ghost" title="back to its place, oldest first" onclick="runNext('${esc(t.id)}',false)">Unpin</button>`
      : `<button class="ghost" title="the runner claims this before older queued work" onclick="runNext('${esc(t.id)}',true)">Run next</button>`;
  // Land (or Refile, for a stranded branch) and Drop, for finished work the
  // survey says never reached the base -- the unmerged strip's buttons.
  if ((t.state === "done" || t.state === "cancelled") && t.unmerged
      && !(t.landing && t.landing.reworked_by)) {
    b += (t.unmerged.stranded
      ? `<button class="ghost" title="a new task takes the branch over, is reviewed and lands it" `
        + `onclick="if(confirm('Refile ${esc(t.unmerged.branch || t.id)} to land? A new task takes it over, and is reviewed before it lands.'))taskAction('${esc(t.id)}','refile')">Refile</button>`
      : t.state === "done" ? `<button class="ghost" title="rebase onto the base, test, merge, test" `
        + `onclick="taskAction('${esc(t.id)}','land')">Land</button>` : "")
      + `<button class="ghost" title="delete the branch; its commits are kept under a tag" `
      + `onclick="if(confirm('Drop ${esc(t.unmerged.branch || t.id)}? Its commits are kept under a discarded/ tag.'))taskAction('${esc(t.id)}','drop')">Drop</button>`;
  }
  return b;
}
function boardCard(t) {
  const cost = fmtCost(t.cost_total);
  return `<div class="bcard" data-id="${esc(t.id)}"${swipeAttr(t)} onclick="openCard('${esc(t.id)}')">
    <div class="tt">${esc(t.title || t.id)}</div>
    <div class="sub">${t.project && boardProject === "" ? `${projLink(t.project)} · ` : ""}${
      esc(t.role)}${t.lens ? ` · <span class="lens" title="the nightly review lens it came from">${esc(t.lens)}</span>` : ""}${t.state === "blocked" || t.state === "proposed" || t.state === "failed"
        || t.state === "needs_input" || t.state === "awaiting_approval"
        ? ` · <span class="st st-${esc(t.state)}">${esc(t.state)}</span>` : ""} · ${
      age(t.created)}${cost ? ` · <span title="API list-price equivalent, not billed">${cost}</span>` : ""}${
      t.attempts > 1 ? ` · attempt ${t.attempts}` : ""}${
      t.queue_pos ? ` · <span class="qpos" title="its place in the runner's queue, all projects">${
        t.priority ? "📌 " : ""}#${t.queue_pos} in queue</span>` : ""}</div>
    ${t.why ? `<div class="why">${esc(t.why)}</div>` : ""}${yoursToDo(t)}${
      t.research && t.research.line ? `<div class="rv ok">🔎 ${esc(t.research.line)}</div>` : ""}${cardReview(t)}${cardLanding(t)}
    <div class="acts" onclick="event.stopPropagation()">${cardButtons(t)}</div></div>`;
}
function unfiledThreads() {
  // Conversations filed under no project. Task-run threads are left out: the
  // tasks they narrate are on the board above.
  const rows = lastSessions.filter(s => !s.project && !putAway(s) && (s.kind || "thread") !== "task");
  return `<div class="bthreads"><div class="hint">💬 ${rows.length} thread${
    rows.length === 1 ? "" : "s"} with no project</div>` + rows.map(s =>
    `<button class="ghost b" title="${esc(s.key)}" onclick="closeBoard();jumpTo('${esc(s.key)}')">${
      esc(s.title || s.key)} · ${age(s.updated)}</button>`).join("") + `</div>`;
}
async function loadOverview() {
  const ask = ++boardAsk;
  const r = await taskRead(withTurns({action: "overview"}));
  if (ask !== boardAsk || boardProject !== null) return;   // superseded meanwhile
  const el = document.getElementById("bover");
  if (!r.ok) { setHTML(el, `<div class="hint">${esc(r.error || "bot offline")}</div>`); return; }
  boardRows = r.projects || [];
  boardFilters();
  drawKeyed(el, renderOverview(r), ".pcard[data-slug]", "data-slug");
}
function renderOverview(r) {
  const cards = (r.projects || []).map(projectCard);
  const u = r.unfiled;
  const threads = lastSessions.filter(s => !s.project && !putAway(s) && (s.kind || "thread") !== "task").length;
  if (u) cards.push(projectCard(u, threads));
  return `<div class="bhead"><h3>Projects</h3><button class="act" onclick="newProjectForm()">+ New project</button><button class="ghost" title="spend per project per week, at API list price" onclick="openSpend()">💰 Spend</button></div>`
    + `<div class="pcards">${cards.join("") || `<div class="hint">No projects yet.</div>`}</div>`
    + archivedSection(r.archived || [])
    + (r.note ? `<div class="hint u-mt2">Costs are ${esc(r.note)}.</div>` : "");
}
// Archived projects, collapsed, so one can be brought back from where it went.
function archivedSection(rows) {
  if (!rows.length) return "";
  return `<details class="parch"><summary>Archived · ${rows.length}</summary>${rows.map(p =>
    `<div class="arow" data-slug="${esc(p.slug)}">${projLink(p.slug, p.title, "")} <span class="slug">${esc(p.slug)}</span>
      · ${p.tasks} task${p.tasks === 1 ? "" : "s"}
      <button class="ghost" onclick="archiveProject('${esc(p.slug)}',false)">Unarchive</button>${
      p.tasks ? `<button class="ghost" onclick="retireProject('${esc(p.slug)}')" title="dismiss its open tasks">Retire…</button>` : ""}</div>`).join("")}</details>`;
}
function releaseText(rel) {
  if (!rel) return "";
  if (rel.error) return `<div class="row warn"><span class="lbl">release</span>release.toml: ${esc(rel.error)}</div>`;
  const parts = (rel.targets || []).map(t => t.commits
    ? `<b>${esc(t.target)}</b> ${t.commits} commit${t.commits === 1 ? "" : "s"} → ${esc(t.version || "?")}`
    : `<span class="off">${esc(t.target)} nothing pending</span>`);
  return `<div class="row"><span class="lbl">release</span>${parts.join(" · ") || "no targets"}</div>`;
}
function projectCard(p, threads) {
  const c = p.counts || {};
  const order = ["proposed", "queued", "running", "blocked", "awaiting_approval",
                 "needs_input", "failed", "done", "cancelled"];
  const chips = order.filter(k => c[k]).map(k =>
    `<span class="st st-${k}">${k} ${c[k]}</span>`).join("");
  const running = (p.running || []).map(t => esc(t.title || t.id)).join(" · ");
  const last = p.last_landed;
  const um = p.unmerged || {};
  const rd = p.readiness;
  const yes = (on, label, tip) => `<span class="${on ? "on" : "off"}" title="${esc(tip || "")}">${on ? "✓" : "✗"} ${label}</span>`;
  const slug = p.slug === UNFILED ? UNFILED : p.slug;
  return `<div class="pcard" data-slug="${esc(slug)}" onclick="${p.slug === UNFILED
    ? `setBoardProject('${esc(slug)}')` : `openProjectPage('${esc(slug)}')`}">
    <h3>${esc(p.title)}${p.slug !== UNFILED ? ` <span class="slug">${esc(p.slug)}</span>` : ""}${
      p.needs ? ` <span class="st st-failed">${p.needs} need you</span>` : ""}${
      p.slug !== UNFILED ? `<button class="ghost gear" title="settings" onclick="event.stopPropagation();projectSettings('${esc(p.slug)}')">⚙</button>` : ""}</h3>
    ${p.main_failing ? `<div class="row"><span class="warn" title="the base fails its own suite: new work is paused, and tasks failing only these tests are held">🔴 ${esc(p.main_failing.line)}</span></div>` : ""}
    ${p.checkout_failing ? `<div class="row"><span class="warn" title="the project's own checkout fails tests a clean worktree of the same commit passes: landings are held, not refused, until it passes">⚠️ ${esc(p.checkout_failing.line)}</span></div>` : ""}
    ${p.health ? `<div class="row"><span class="warn" title="a health check Silkworm runs on this project (silkworm health)">${p.health.status === "fail" ? "🔴" : "🟡"} ${esc(p.health.line)}</span></div>` : ""}
    <div class="row chips">${chips || `<span class="off">no tasks</span>`}</div>
    <div class="row"><span class="lbl">running</span>${running || `<span class="off">nothing</span>`}</div>
    <div class="row"><span class="lbl">last landed</span>${last
      ? `<code>${esc(last.head)}</code> ${esc(last.title)} · ${age(last.at)}` : `<span class="off">nothing recorded</span>`}</div>
    <div class="row"><span class="lbl">unmerged</span>${um.branches
      ? `<span class="warn">${um.branches} branch${um.branches === 1 ? "" : "es"} · ${um.commits}${um.unknown ? "+?" : ""} commit${um.commits === 1 ? "" : "s"}</span>`
      : `<span class="off">none</span>`}</div>
    ${rd ? `<div class="row"><span class="lbl">ready</span>${
      yes(rd.test_cmd, "tests", rd.test_cmd || "no test command")} · ${
      yes(rd.auto_merge, "auto-merge")} · ${yes(rd.publish, "publish")}${
      rd.unready ? `<div class="off u-xs">${esc(rd.unready)}</div>` : ""}</div>` : ""}
    <div class="row"><span class="lbl">this week</span>${fmtCost(p.cost_week) || `<span class="off">$0</span>`}</div>
    ${releaseText(p.release)}${p.slug !== UNFILED && releaseButton(p.slug, p.release)
      ? `<div class="row">${releaseButton(p.slug, p.release)}</div>` : ""}
    ${threads !== undefined ? `<div class="row"><span class="lbl">threads</span>${threads} with no project</div>` : ""}
  </div>`;
}
function closeDetail() {
  boardDetailId = null;
  const el = document.getElementById("bdetail");
  showSheet(el, false, "block", "ghost-detail");
  setHTML(el, "");
}
async function openCard(id) {
  boardDetailId = id;
  const r = await taskRead({action: "task", id});
  if (boardDetailId !== id) return;      // another card was opened meanwhile
  const el = document.getElementById("bdetail");
  if (!r.ok) { setHTML(el, `<div class="hint">${esc(r.error || "bot offline")}</div>`); el.style.display = "block"; return; }
  setHTML(el, renderDetail(r.task));
  el.style.display = "block";
}
function renderDetail(t) {
  const events = (t.events || []).slice().reverse().map(e =>
    `<div class="ev"><span class="k k-${esc(e.kind || "")}">${esc(e.kind || "")}</span>
     <span class="t">${e.at ? age(e.at) : ""}</span>
     <span class="d">${esc(e.detail || "")}</span></div>`).join("");
  const reviews = (t.reviews || []).map(x => `${esc(x.id)} (${esc(x.state || "")})`).join(", ");
  const l = (t.result || {}).landing;
  return `<button class="ghost xclose" onclick="closeDetail()" title="close" aria-label="close">✕</button>
    <h3>${esc(t.title || t.id)}</h3>
    <div class="sub">${esc(t.id)} · ${esc(t.role || "")}${t.lens ? ` · lens: ${esc(t.lens)}` : ""} · <span class="st st-${esc(t.state)}">${esc(t.state)}</span>${
      t.project ? ` · ${projLink(t.project)}` : " · unfiled"} · ${esc(t.source || "")} · ${age(t.created)}${costText(t)}${
      t.branch ? ` · ${esc(t.branch)}${t.commits ? ` (${t.commits})` : ""}` : ""}</div>
    <div class="acts u-mt2">${cardButtons(t)}<button class="ghost" onclick="openTaskPage('${esc(t.id)}')" title="the task in full: result, changes, images, cost, timeline">Full page</button>${t.thread_link
      ? `<a class="ghost" href="${esc(t.thread_link)}" target="_blank">Slack thread ↗</a>` : ""}</div>
    ${yoursToDo(t)}
    <div class="sect">goal</div><pre class="goal">${esc(t.goal || "")}</pre>
    ${t.research && (t.result || {}).text
      ? `<div class="sect">findings</div><pre class="goal">${esc(t.result.text)}</pre>` : ""}
    ${findings(t)}
    ${t.state === "failed" ? `<div class="sect">why it stopped</div><div class="rev">${esc(lastEvent(t))}</div>` : ""}
    ${(t.result || {}).review ? `<div class="sect">review</div>${review(t)}` : ""}
    ${reviews ? `<div class="sub">reviewed by ${reviews}</div>` : ""}
    ${l || (t.result || {}).landed ? `<div class="sect">landing</div>${landing(t)}${l ? `<div class="sub">${
      esc(l.stage || "")}${l.base ? ` · onto ${esc(l.base)}` : ""}${l.at ? ` · ${age(l.at)}` : ""}${
      l.detail && l.landed ? `<div>${esc(String(l.detail))}</div>` : ""}</div>` : ""}` : ""}
    <div class="sect">events · ${(t.events || []).length}</div>${events || `<div class="hint">none</div>`}`;
}

// --- a task's own page ---------------------------------------------------------------
// ?task=<id>: one task in full, readable top to bottom -- its title and state
// said in plain words, the step it left for you (with the same buttons Needs
// you has for it, through the same actions), its reply drawn as markdown, what
// it changed in git (branch, commits, files with lines added and removed), the
// images it produced, what it cost with its reviews and reruns, and a timeline
// from filing to landing. Read through the bot's /tasks `page` action
// (board.task_page; git read-only via taskchanges), drawn over the board's
// sheet as a project's page is. Its images are its thread's own, from the
// window the task ran in.
let taskPageId = null, taskPageData = null;
const TP_SECTIONS = ["state", "result", "changes", "images", "videos", "models", "cost", "timeline", "links"];
function openTaskPage(id) {
  if (!id) return;
  const tm = document.getElementById("taskmodal");
  // On a laptop the list stays, docked beside the page (the split).
  if (tm && tm.style.display === "flex" && !desk()) toggleTasks();
  closeDetail();
  if (taskPageId !== id) taskPageData = null;
  taskPageId = id;
  pageSlug = null;
  spendOpen = false;
  if (!boardIsOpen()) toggleBoard(); else renderBoard();
  if (desk()) deskSync();          // the split from its first frame, not the next tick
}
function closeTaskPage() {
  // In the split, back is the list it was opened from.
  if (desk() && document.getElementById("taskmodal").style.display === "flex") {
    taskPageId = null; taskPageData = null; closeBoard(); deskSync(); return;
  }
  const back = taskPageData && taskPageData.project;
  taskPageId = null; taskPageData = null;
  if (back) openProjectPage(back); else setBoardProject(null);
}
// The images a task produced: its thread's, Claude's own, from when it was
// filed until a little after it finished (a thread can be a long conversation).
function taskImages(pg, files, kind) {
  const from = (pg.created || 0) - 60, to = pg.finished ? pg.finished + 600 : Infinity;
  const is = kind === "video" ? isVideo : isImage;
  return (files || []).filter(f => f && f.direction !== "in" && is(f) && f.exists
                              && (f.ts || 0) >= from && (f.ts || 0) <= to)
    .sort((a, b) => (a.ts || 0) - (b.ts || 0));
}
// Its .scad and .stl files -- the run's own, from its thread, in its window
// -- each a chip that opens the 3D viewer (openModelFile).
function taskModels(pg, files) {
  const from = (pg.created || 0) - 60, to = pg.finished ? pg.finished + 600 : Infinity;
  return (files || []).filter(f => f && isModelFile(f) && f.exists && (f.ts || 0) >= from && (f.ts || 0) <= to)
    .sort((a, b) => (a.ts || 0) - (b.ts || 0));
}
async function loadTaskPage() {
  const id = taskPageId, ask = ++boardAsk;
  setHTML(document.getElementById("bboard"), "");
  const el = document.getElementById("bover");
  if (!taskPageData || taskPageData.id !== id) skelIfEmpty(el, "card", 4);
  const r = await taskRead({action: "page", id});
  if (ask !== boardAsk || taskPageId !== id) return;     // superseded meanwhile
  if (!r || !r.ok) {
    // Could not ask is not "no such task": said, the last page kept.
    if (!taskPageData) setHTML(el, `<div class="bhead"><button class="ghost" onclick="closeTaskPage()">‹ Back</button><h3>${
      esc(id)}</h3></div><div class="hint">${esc((r && r.error) || "bot offline")}</div>`);
    return;
  }
  let files = [];
  if (r.page.thread) {
    try { files = await readJSON("/api/artifacts?key=" + encodeURIComponent(r.page.thread)); }
    catch (e) { files = []; }
    if (ask !== boardAsk || taskPageId !== id) return;
  }
  taskPageData = r.page;
  const got = Array.isArray(files) ? files : [];
  const imgs = taskImages(r.page, got), vids = taskImages(r.page, got, "video");
  taskMedia = imgs.concat(vids);          // what the viewer steps through, from this page
  taskFiles = got;                        // the file sheet's records, for this page's links
  drawKeyed(el, taskPageHtml(r.page, imgs, vids, got), ".pgsec[data-sec]", "data-sec");
  if (pageMediaTo) {
    // ?task=<id>&media=<path>: one of its own only.
    const want = pageMediaTo;
    pageMediaTo = "";
    if (taskMedia.some(f => f.path === want)) openMedia(want, "task");
  }
  if (pageScrollTo) {
    // Only a section the page has: the key comes from the address.
    const key = TP_SECTIONS.includes(pageScrollTo) ? pageScrollTo : "";
    pageScrollTo = "";
    const sec = key && el.querySelector && el.querySelector(`.pgsec[data-sec="${key}"]`);
    if (sec && sec.scrollIntoView) sec.scrollIntoView({block: "start"});
  }
}
// Open its thread in the dashboard, the board's sheet out of the way.
function tpThread(el) {
  const key = el && el.dataset ? el.dataset.thread : "";
  if (!key) return;
  if (boardIsOpen()) toggleBoard();
  openTarget("/?thread=" + encodeURIComponent(key));
}
function tpStamp(ts) {
  if (!ts) return "";
  return `<span class="tpwhen" title="${esc(new Date(ts * 1000).toLocaleString())}">${age(ts)}</span>`;
}
function tpTask(t, why) {
  if (!t) return "";
  return `<div class="pgrow open" onclick="openTaskPage('${esc(t.id)}')"><div class="tt">${esc(t.title || t.id)}</div>
    <div class="sub">${why ? `${esc(why)} · ` : ""}${esc(t.id)}${t.role ? ` · ${esc(t.role)}` : ""} · <span class="st st-${
      esc(t.state)}">${esc(t.state)}</span></div></div>`;
}
function tpChanges(c) {
  if (c === null || c === undefined) return `<div class="off">no repository: nothing in git to show</div>`;
  if (c.not_run) return `<div class="off">it has not run yet, so it has changed nothing</div>`;
  const commits = c.commits, files = c.files;
  const head = `<div class="sub">${c.branch ? `<code>${esc(c.branch)}</code>` : ""}${
    c.range ? ` · ${c.landed ? "landed as " : ""}<code>${esc(c.range)}</code>` : ""}${
    c.base ? ` · onto ${esc(c.base)}` : ""}</div>`;
  const err = c.error ? `<div class="warn">${esc(c.error)}</div>` : "";
  const cl = commits === null || commits === undefined ? "" : commits.length
    ? `<div class="tplbl">${c.commit_count} commit${c.commit_count === 1 ? "" : "s"}</div><ul class="tpcommits">${
      commits.map(x => `<li><code>${esc(x.sha.slice(0, 8))}</code> ${esc(x.subject)}</li>`).join("")}</ul>${
      c.commit_count > commits.length ? `<div class="off">and ${c.commit_count - commits.length} more</div>` : ""}`
    : `<div class="off">no commits</div>`;
  const n = v => v === null || v === undefined ? "bin" : v;
  const fl = files === null || files === undefined || !files.length ? "" :
    `<div class="tplbl">${c.file_count} file${c.file_count === 1 ? "" : "s"} · <span class="tpadd">+${
      c.added || 0}</span> <span class="tprem">−${c.removed || 0}</span></div><table class="tpfiles">${
      files.map(f => `<tr><td class="p">${esc(f.path)}</td><td class="tpadd">+${n(f.added)}</td><td class="tprem">−${
        n(f.removed)}</td></tr>`).join("")}</table>${
      c.file_count > files.length ? `<div class="off">and ${c.file_count - files.length} more</div>` : ""}`;
  return head + err + cl + fl;
}
function tpCost(pg) {
  const c = pg.cost || {};
  const runs = (c.runs || []).map((r, i) => `<div class="tprow"><span>run ${i + 1}</span>${tpStamp(r.at)}<b>${
    r.usd === null || r.usd === undefined ? "$?" : "$" + r.usd.toFixed(2)}</b></div>`).join("");
  const own = !runs && c.own !== null && c.own !== undefined
    ? `<div class="tprow"><span>its runs</span><b>$${c.own.toFixed(2)}</b></div>` : "";
  const line = (r, what) => `<div class="tprow"><span class="plink" role="link" onclick="openTaskPage('${
    esc(r.id)}')">${what} ${esc(r.id)}</span><span class="off">${esc(r.state)}</span><b>${
    r.usd === null || r.usd === undefined ? (r.ran ? "$?" : "—") : "$" + r.usd.toFixed(2)}</b></div>`;
  const catchups = (c.catchups || []).map(r => line(r, "catch-up")).join("");
  const revs = (c.reviews || []).map(r => `<div class="tprow"><span class="plink" role="link" onclick="openTaskPage('${
    esc(r.id)}')">review ${esc(r.id)}</span><span class="off">${esc(r.state)}</span><b>${
    r.usd === null || r.usd === undefined ? (r.ran ? "$?" : "—") : "$" + r.usd.toFixed(2)}</b></div>`).join("");
  const total = fmtCost(c.total);
  return `<div class="tptotal">${total ? `<b>${esc(total)}</b> in all` : `<span class="off">nothing spent yet</span>`}${
    c.attempts > 1 ? ` · ${c.attempts} attempts` : ""}</div>${runs || own}${revs}${catchups}${
    total ? `<div class="off">${esc(pg.note || "")}</div>` : ""}`;
}
function tpTimeline(tl) {
  return `<ol class="tptime">${(tl || []).map(e => `<li class="k-${esc(e.kind || "")}">${tpStamp(e.at)}<b>${
    e.id ? `<span class="plink" role="link" onclick="openTaskPage('${esc(e.id)}')">${esc(e.label)}</span>` : esc(e.label)}</b>${
    e.detail && !e.id ? ` <span class="d">${esc(e.detail)}</span>` : ""}</li>`).join("")}</ol>`;
}
function taskPageHtml(pg, imgs, vids, files) {
  const it = pg.item;
  const back = pg.project ? `‹ ${esc(pg.project_title || pg.project)}` : "‹ Projects";
  const head = `<div class="bhead pghead"><button class="ghost" onclick="closeTaskPage()" title="back">${back}</button>
    <h3>${esc(pg.title)}</h3></div>
    <div class="tpsub sub">${esc(pg.id)} · ${esc(pg.role)}${pg.project ? ` · ${projLink(pg.project, pg.project_title)}` : " · unfiled"}${
      pg.source ? ` · ${esc(pg.source)}` : ""} · filed ${tpStamp(pg.created)}</div>`;
  const step = pg.needs_user ? `<div class="tpneed">🙋 <b>Yours to do:</b> <code>${esc(pg.needs_user.action)}</code>${
    pg.needs_user.why ? `<div>${esc(pg.needs_user.why)}</div>` : ""}</div>` : "";
  // Left off while its Undo shows, as the inbox leaves the card out (pendingGone).
  const acts = it && notGone(it) ? inboxButtons(it) : {btns: "", chip: ""};
  const state = `<section class="pgsec tpst" data-sec="state"><div class="tpstate"><span class="st st-${esc(pg.state)}">${
    esc(pg.state.replace("_", " "))}</span> ${esc(pg.state_words)}</div>${step}${
    it && it.line && !pg.needs_user ? `<div class="iline">${esc(it.line)}</div>` : ""}${acts.chip}${
    acts.btns ? `<div class="acts tpacts">${acts.btns}</div>` : ""}</section>`;
  const text = (pg.text || "").trim();
  const result = `<section class="pgsec" data-sec="result"><h4>Result</h4>${
    pg.text_cut ? `<div class="off">the reply is long; this is its end</div>` : ""}${
    text ? `<div class="tpmd md">${md(text)}</div>` : `<div class="off">${
      pg.state === "running" ? "still working; its reply shows here when it finishes" : "no reply recorded"}</div>`}${
    review(pg)}${landing(pg)}${pg.goal ? `<details class="pgev tpgoal"><summary>What it was asked</summary><pre class="goal">${
      esc(pg.goal)}</pre></details>` : ""}</section>`;
  const changes = pgSection("changes", "What changed", null, tpChanges(pg.changes));
  // Tiles, as on its thread's messages, opening the viewer on this page's own.
  const tiles = fs => `<div class="tpimgs">${fs.map(f => `<figure class="tpimg">${mediaTile(f, "task")}<figcaption>${
    esc(f.name)}</figcaption></figure>`).join("")}</div>`;
  const images = imgs.length ? pgSection("images", "Images", imgs.length, tiles(imgs)) : "";
  const videos = vids && vids.length ? pgSection("videos", "Videos", vids.length, tiles(vids)) : "";
  const mfs = taskModels(pg, files);
  const modelsSec = mfs.length ? pgSection("models", "3D models", mfs.length,
    `<div class="atts">${mfs.map(f => attachHtml(f, "task")).join("")}</div>`) : "";
  const cost = pgSection("cost", "Cost", null, tpCost(pg));
  const timeline = pgSection("timeline", "Timeline", (pg.timeline || []).length, tpTimeline(pg.timeline));
  const kids = (pg.children || []).map(t => tpTask(t, "filed from it")).join("")
    + (pg.reviews || []).map(t => tpTask(t, "its review")).join("")
    + (pg.catchups || []).map(t => tpTask(t, "caught up by")).join("");
  const links = pgSection("links", "Links", null, `<div class="tplinks">${pg.thread
    ? `<button class="ghost" data-thread="${esc(pg.thread)}" onclick="tpThread(this)">💬 Its thread</button>` : ""}${
    pg.thread_link ? `<a class="ghost" href="${esc(pg.thread_link)}" target="_blank" rel="noopener">Slack ↗</a>` : ""}${
    pg.project ? `<button class="ghost" onclick="openProjectPage('${esc(pg.project)}')">🗂 Project page</button>` : ""}</div>${
    pg.parent ? tpTask(pg.parent, "filed from") : ""}${kids}`);
  return head + `<div class="tpage">${state}${result}${changes}${images}${videos}${modelsSec}${cost}${timeline}${links}</div>`;
}

// --- releasing a project, from its card or its board -----------------------------
// One modal, three stages: the plan (what is pending per target, a level for
// each, the dependency order, and each target's preview run as it opens), the
// confirmation (exactly what will reach production), and the release's own
// progress, polled. Every step asks the bot's /releases route; the page holds
// no rule of its own. A start carries the fingerprint of the plan the
// confirmation showed, and the route refuses one that no longer matches.
async function releaseCall(payload) {
  return (await (await fetch("/api/releases", {method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(payload)})).json());
}
function releaseButton(slug, rel) {
  if (!rel || rel.error || !(rel.targets || []).length) return "";
  return `<button class="act" title="what is pending, its previews, then a confirmation" onclick="event.stopPropagation();releaseForm('${esc(slug)}')">Release…</button>`;
}
// The targets ticked, and the level chosen for each.
function releaseSelection() {
  const f = boardForm || {};
  const offer = f.offer || {targets: []};
  const names = offer.targets.filter(t => {
    const box = document.getElementById(`rsel-${t.target}`);
    return box ? box.checked : t.pending > 0;
  }).map(t => t.target);
  const levels = {};
  for (const n of names) {
    const sel = document.getElementById(`rlvl-${n}`);
    let lvl = sel ? sel.value : (f.levels || {})[n] || "patch";
    if (lvl === "version") {
      // Chosen, not yet typed: kept as the choice, so the box appears.
      const v = (document.getElementById(`rver-${n}`) || {}).value || "";
      lvl = v.trim() || "version";
    }
    levels[n] = lvl;
  }
  return {targets: names, levels};
}
async function releaseForm(slug) {
  openModal(`<div class="tform"><h3>Release ${esc(slug)}</h3>
    <div class="hint">⏳ working out what is pending…</div></div>`,
    {kind: "release", slug, stage: "plan", previews: {}, levels: {}});
  const r = await releaseCall({action: "plan", slug});
  const f = boardForm;
  if (!f || f.kind !== "release" || f.slug !== slug) return;   // closed meanwhile
  if (!r.ok) { document.getElementById("fbox").innerHTML = `<div class="tform"><h3>Release ${
    esc(slug)}</h3><div class="err">${esc(r.error || "bot offline")}</div>${modalButtons("closeModal", "Close")}</div>`; return; }
  f.offer = r;
  // Releasing everything pending is one plan; the levels start where the
  // route put them, a patch each.
  if (r.running) {
    // Its progress only if it is the dashboard's or the board's own, still
    // going; one started by `!release` is told in its thread, and the plan
    // below says a release is running.
    const st = await releaseCall({action: "status", slug});
    if (boardForm !== f) return;
    if (st.run && !st.run.finished) return releaseProgress(slug);
  }
  drawReleasePlan();
  if (r.blocked) return;                 // nothing to confirm; no previews either
  for (const t of r.targets) if (t.pending && (t.preview || []).length) runPreview(slug, t.target);
}
async function runPreview(slug, target) {
  const f = boardForm;
  f.previews[target] = {running: true};
  drawPreview(target);
  const r = await releaseCall({action: "preview", slug, target});
  if (boardForm !== f) return;
  f.previews[target] = r;
  drawPreview(target);
}
function previewHtml(target) {
  const p = ((boardForm || {}).previews || {})[target];
  if (!p) return "";
  if (p.running) return `<div class="note"><span class="spin">⏳</span> running ${esc(target)}'s preview…</div>`;
  if (!p.ok) return `<div class="err">preview: ${esc(p.error || "failed")}</div>`;
  return (p.steps || []).map(s => `<div class="note">preview <code>${esc(s.command)}</code>${
    s.ok ? "" : ` <span class="err">exit ${esc(String(s.code))}</span>`}</div><pre class="goal">${
    esc((s.output || "").trim() || "(no output)")}</pre>`).join("");
}
function drawPreview(target) {
  const el = document.getElementById(`rpv-${target}`);
  if (el) el.innerHTML = previewHtml(target);
}
function releaseLevels(t, single) {
  const v = t.versions || {};
  const opts = [["patch", `patch → ${v.patch || "?"}`], ["minor", `minor → ${v.minor || "?"}`]];
  // Major and an explicit version are for one target on its own, as !release has it.
  if (single) opts.push(["major", `major → ${v.major || "?"}`], ["version", "exact version…"]);
  const want = (boardForm.levels || {})[t.target] || "patch";
  const cur = opts.find(o => o[0] === want) ? want : (single && /^\d/.test(want) ? "version" : "patch");
  return `<select id="rlvl-${esc(t.target)}" onchange="releaseChanged()">${opts.map(o =>
    `<option value="${o[0]}"${o[0] === cur ? " selected" : ""}>${esc(o[1])}</option>`).join("")}</select>${
    cur === "version" ? `<input type="text" id="rver-${esc(t.target)}" placeholder="x.y.z" value="${
      esc(/^\d/.test(want) ? want : "")}" onchange="releaseChanged()">` : ""}`;
}
function drawReleasePlan() {
  const f = boardForm, r = f.offer;
  const chosen = f.chosen || r.targets.filter(t => t.pending).map(t => t.target);
  const single = chosen.length === 1;
  const rows = r.targets.map(t => `<div class="rtarget">
    <label class="choice"><input type="checkbox" id="rsel-${esc(t.target)}"${
      chosen.includes(t.target) ? " checked" : ""}${t.pending ? "" : " disabled"} onchange="releaseChanged()">
      <span><b>${esc(t.target)}</b> · ${t.pending ? `${t.pending} change${t.pending === 1 ? "" : "s"}` : "nothing pending"} since ${
        esc(t.last || "the start")} · ${t.ship === "tag" ? "the tag is the release" : "deploys from here"}${
        (t.after || []).length ? ` · after ${esc(t.after.join(", "))}` : ""}</span></label>
    ${t.pending ? `<div class="line">${releaseLevels(t, single)}</div>` : ""}
    ${(t.commits || []).map(c => `<div class="note"><code>${esc(c)}</code></div>`).join("")}${
      t.pending > (t.commits || []).length ? `<div class="note">…and ${t.pending - t.commits.length} more</div>` : ""}
    <div id="rpv-${esc(t.target)}">${previewHtml(t.target)}</div></div>`).join("");
  document.getElementById("fbox").innerHTML = `<div class="tform"><h3>Release ${esc(f.slug)}</h3>
    <div class="sub">from ${esc(r.base)} — nothing ships until you confirm</div>${rows}
    <label>order</label><div id="rorder">${releaseOrder(r)}</div>
    <div class="err" id="tferr">${esc(r.blocked ? `Can't release: ${r.blocked}` : "")}</div>
    <div class="acts"><button class="act" id="rgo" onclick="confirmRelease()"${
      r.blocked || !r.confirm ? " disabled" : ""}>Release…</button>
      <button class="ghost" onclick="closeModal()">Cancel</button></div></div>`;
}
function releaseOrder(r) {
  const steps = (r.steps || []).filter(s => s.commits);
  return steps.length ? steps.map((s, i) => `${i + 1}. <b>${esc(s.target)}</b> → <code>${
    esc(s.tag || "")}</code> (${esc(s.level)})`).join("<br>") : `<span class="off">nothing</span>`;
}
// A changed tick or level is a new plan, from the route: its order, its
// versions, its refusals and a new fingerprint.
async function releaseChanged() {
  const f = boardForm;
  if (!f || f.kind !== "release") return;
  const sel = releaseSelection();
  if (sel.targets.length !== 1)          // major/exact only for one target alone
    for (const n of sel.targets)
      if (["major", "version"].includes(sel.levels[n]) || /^\d/.test(sel.levels[n])) sel.levels[n] = "patch";
  f.chosen = sel.targets; f.levels = sel.levels;
  f.offer = Object.assign({}, f.offer, {confirm: ""});
  drawReleasePlan();
  if (!sel.targets.length) { formError("Tick a target to release."); return; }
  if (Object.values(sel.levels).includes("version")) {
    formError("Type the exact version, x.y.z."); return;   // nothing to confirm until then
  }
  const r = await releaseCall({action: "plan", slug: f.slug, ...sel});
  if (boardForm !== f) return;
  if (!r.ok) { formError(r.error || "bot offline"); document.getElementById("rgo").disabled = true; return; }
  f.offer = r;
  drawReleasePlan();
}
// The last look: exactly what reaches production, from the route's own words.
function confirmRelease() {
  const f = boardForm;
  if (!f || !f.offer || !f.offer.confirm || f.offer.blocked) return;
  f.stage = "confirm";
  document.getElementById("fbox").innerHTML = `<div class="tform"><h3>Release ${esc(f.slug)}?</h3>
    <div class="warn">This reaches production and cannot be undone from here:</div>
    <ul class="reffects">${(f.offer.effects || []).map(e => `<li>${esc(e)}</li>`).join("")}</ul>
    <div class="err" id="tferr"></div>
    <div class="acts"><button class="act" onclick="startRelease()">Yes, release</button>
      <button class="ghost" onclick="drawReleasePlan()">Back</button>
      <button class="ghost" onclick="closeModal()">Cancel</button></div></div>`;
}
async function startRelease() {
  const f = boardForm;
  if (!f || f.stage !== "confirm") return;
  // Exactly what the confirmed plan was asked with: no targets is "everything
  // pending", which the route orders differently from the same names listed.
  const sel = f.chosen ? {targets: f.chosen, levels: f.levels || {}} : {};
  const r = await releaseCall({action: "start", slug: f.slug, confirm: f.offer.confirm,
                               by: "dashboard", ...sel});
  if (boardForm !== f) return;
  if (!r.ok) {
    // The plan moved under the confirmation: show the new one to read again.
    if (r.offer) { f.offer = r.offer; drawReleasePlan(); }
    formError(r.error || "bot offline");
    return;
  }
  releaseProgress(f.slug);
}
function releaseProgress(slug) {
  const f = boardForm;
  f.stage = "running";
  document.getElementById("fbox").innerHTML = `<div class="tform"><h3>Releasing ${esc(slug)}</h3>
    <div id="rprog"><span class="spin">⏳</span> starting…</div>
    <div class="note">Also posted to its Slack thread.</div>
    <div class="acts"><button class="ghost" onclick="closeModal()">Close</button></div></div>`;
  pollRelease(slug);
}
async function pollRelease(slug) {
  const f = boardForm;
  if (!f || f.kind !== "release" || f.stage !== "running") return;
  const r = await releaseCall({action: "status", slug});
  if (boardForm !== f) return;
  const run = r.run;
  const el = document.getElementById("rprog");
  if (!run) { el.textContent = "no release recorded"; return; }
  const done = !!run.finished;
  el.innerHTML = (run.lines || []).map(l => `<pre class="goal">${esc(l)}</pre>`).join("")
    + (done ? `<div class="${run.ok ? "on" : "err"}">${run.ok ? "✓ released " + esc((run.released || []).join(", "))
      : "✗ stopped" + ((run.released || []).length ? " after " + esc(run.released.join(", ")) : "")}</div>`
      : `<div><span class="spin">⏳</span> running…</div>`);
  f.finished = done;
  if (!done) setTimeout(() => pollRelease(slug), 2000);
  else loadOverview();
}

// --- what was spent --------------------------------------------------------------
// ?view=spend[&sec=weeks|top|roles]: per project per week for twelve weeks
// (stacked bars, a table under them), this week against the four before it,
// the month's dearest tasks (each opens its page) and the split by role.
// Read through the bot's /tasks `spend` action (spend.py), which windows the
// task records exactly as the daily digest does, so the two agree. Every
// figure is an API list-price equivalent; "+" is a floor (some runs recorded
// no cost) and "$?" all unknown -- never a silent zero. Read-only: its only
// buttons go somewhere else.
let spendOpen = false, spendData = null;
const SP_SECTIONS = ["weeks", "top", "roles"];
function openSpend() {
  const tm = document.getElementById("taskmodal");
  if (tm && tm.style.display === "flex") toggleTasks();
  closeDetail();
  spendOpen = true;
  pageSlug = null;
  taskPageId = null;
  if (!boardIsOpen()) toggleBoard(); else renderBoard();
}
async function loadSpend() {
  const ask = ++boardAsk;
  setHTML(document.getElementById("bboard"), "");
  const el = document.getElementById("bover");
  if (!spendData) skelIfEmpty(el, "card", 3);
  const r = await taskRead({action: "spend"});
  if (ask !== boardAsk || !spendOpen) return;          // superseded meanwhile
  if (!r || !r.ok) {
    // Could not ask is not "spent nothing": said, over the last view if there is one.
    const why = `<div class="hint warn">could not refresh: ${esc((r && r.error) || "bot offline")}</div>`;
    setHTML(el, spendData ? spendHtml(spendData).replace("</h3></div>", "</h3></div>" + why)
      : `<div class="bhead"><button class="ghost" onclick="setBoardProject(null)">‹ Projects</button><h3>Spend</h3></div>${why}`);
    return;
  }
  spendData = r.spend;
  drawKeyed(el, spendHtml(r.spend), ".pgsec[data-sec]", "data-sec");
  if (pageScrollTo) {
    const key = SP_SECTIONS.includes(pageScrollTo) ? pageScrollTo : "";
    pageScrollTo = "";
    const sec = key && el.querySelector && el.querySelector(`.pgsec[data-sec="${key}"]`);
    if (sec && sec.scrollIntoView) sec.scrollIntoView({block: "start"});
  }
}
function spName(key) { return key === UNFILED ? "unfiled" : key; }
// A week by the day it ends on (its last whole day), "22 Nov".
function spDay(ts) {
  return new Date(ts * 1000).toLocaleDateString("en-GB", {day: "numeric", month: "short"});
}
function spWeekName(w) { return `${spDay(w.start)} – ${spDay(w.end - 1)}`; }
// The week's figure for one series: a project's own, or the folded rest's.
function spPart(w, s) {
  const p = w.projects || {};
  const keys = s.slot ? [s.key] : (s.of || []);
  const figs = keys.map(k => p[k]).filter(Boolean);
  if (!figs.length) return null;
  return {usd: figs.reduce((a, f) => a + (f.usd || 0), 0), complete: figs.every(f => f.complete)};
}
function spSwatch(s) { return `<i class="spsw s${s.slot}"></i>`; }
function spChart(sp) {
  // A phone gets a narrower drawing, so its text is drawn near its own size
  // rather than shrunk with a laptop's; every other week is named there.
  const narrow = typeof window !== "undefined" && window.innerWidth > 0 && window.innerWidth <= 700;
  const W = narrow ? 360 : 640, H = narrow ? 230 : 220, L = 40, R = 6, T = 16, B = 22;
  const weeks = sp.weeks || [], series = sp.series || [];
  const max = Math.max(0, ...weeks.map(w => (w.total || {}).usd || 0));
  if (!weeks.length) return `<div class="off">no weeks to draw</div>`;
  // A round top for the axis: 1, 2 or 5 times a power of ten.
  const mag = Math.pow(10, Math.floor(Math.log10(Math.max(max, 1))));
  const top = [1, 2, 5, 10].map(m => m * mag).find(v => v >= max) || mag * 10;
  const y = v => T + (H - T - B) * (1 - v / top);
  const step = (W - L - R) / weeks.length, bw = Math.max(6, step * 0.62);
  const grid = [0, top / 2, top].map(v => `<line class="g" x1="${L}" x2="${W - R}" y1="${y(v)}" y2="${y(v)}"/>`
    + `<text class="ax" x="${L - 6}" y="${y(v) + 3}" text-anchor="end">$${v >= 1000 ? (v / 1000) + "k" : v}</text>`).join("");
  const bars = weeks.map((w, i) => {
    const x = L + i * step + (step - bw) / 2;
    let base = 0, segs = "";
    for (const s of series) {
      const f = spPart(w, s);
      if (!f || !f.usd) continue;
      const y0 = y(base), y1 = y(base + f.usd);
      // A 2px gap of the surface between segments; a sliver still shows.
      const h = Math.max(1, y0 - y1 - (base ? 2 : 0));
      segs += `<rect class="seg s${s.slot}" x="${x.toFixed(1)}" y="${(y0 - (base ? 2 : 0) - h).toFixed(1)}" width="${bw.toFixed(1)}" height="${h.toFixed(1)}" rx="1.5"/>`;
      base += f.usd;
    }
    const tot = w.total || {}, last = i === weeks.length - 1;
    const tip = `${spWeekName(w)}: ${fmtCost(tot) || "$0"}` + series.map(s => {
      const f = spPart(w, s);
      return f ? `\n  ${s.slot ? spName(s.key) : "other"} ${fmtCost(f)}` : "";
    }).join("");
    // Labelled selectively: this week's total, and a "+" over any floor.
    const lab = last ? fmtCost(tot) || "$0" : (tot.complete === false ? "+" : "");
    // The last bar's label ends at the bar's right edge, so it never runs off the drawing.
    return segs + (lab ? `<text class="${last ? "now" : "ax"}" x="${(last ? x + bw : x + bw / 2).toFixed(1)}" y="${(y(tot.usd || 0) - 4).toFixed(1)}" text-anchor="${last ? "end" : "middle"}">${esc(lab)}</text>` : "")
      + (!narrow || (weeks.length - 1 - i) % 2 === 0
        ? `<text class="ax" x="${(x + bw / 2).toFixed(1)}" y="${H - 6}" text-anchor="middle">${esc(spDay(w.end - 1))}</text>` : "")
      + `<rect class="hit" x="${(L + i * step).toFixed(1)}" y="${T}" width="${step.toFixed(1)}" height="${H - T - B}"><title>${esc(tip)}</title></rect>`;
  }).join("");
  return `<svg class="spchart" viewBox="0 0 ${W} ${H}" role="img" aria-label="spend per project per week, last ${weeks.length} weeks">${grid}<line class="base" x1="${L}" x2="${W - R}" y1="${y(0)}" y2="${y(0)}"/>${bars}</svg>`;
}
function spLegend(sp) {
  const weeks = sp.weeks || [];
  return `<div class="splegend">${(sp.series || []).map(s => {
    const all = weeks.map(w => spPart(w, s)).filter(Boolean);
    const f = {usd: all.reduce((a, x) => a + x.usd, 0), complete: all.every(x => x.complete)};
    const name = s.slot ? spName(s.key) : `other: ${(s.of || []).map(spName).join(", ")}`;
    return `<span class="spli" title="${esc(name)}">${spSwatch(s)}${(s.slot && projLink(s.key, spName(s.key), "spn")) || `<span class="spn">${s.slot ? esc(name) : `other · ${(s.of || []).length}`}</span>`} <b>${fmtCost(f) || "$0"}</b></span>`;
  }).join("")}</div>`;
}
// The chart as numbers: every week by every series, for whoever cannot tell
// the colours apart (and to read a figure exactly).
function spTable(sp) {
  const series = sp.series || [], weeks = (sp.weeks || []).slice().reverse();
  return `<details class="pgev sptable"><summary>table</summary><div class="tr-x"><table><tr><th>week</th>${
    series.map(s => `<th class="r">${esc(s.slot ? spName(s.key) : "other")}</th>`).join("")}<th class="r">total</th></tr>${
    weeks.map(w => `<tr><td class="tr-nw">${esc(spWeekName(w))}</td>${series.map(s =>
      `<td class="r">${fmtCost(spPart(w, s)) || "–"}</td>`).join("")}<td class="r"><b>${fmtCost(w.total) || "$0"}</b></td></tr>`).join("")}</table></div></details>`;
}
function spTrend(sp) {
  if (sp.trend === null || sp.trend === undefined) return `<span class="off">no spend in the ${sp.avg_weeks} weeks before to compare with</span>`;
  const pct = Math.round(sp.trend * 100);
  const word = pct > 0 ? `▲ ${pct}% above` : pct < 0 ? `▼ ${-pct}% below` : "level with";
  const floor = (sp.this_week || {}).complete === false || (sp.avg || {}).complete === false;
  return `${word} the ${sp.avg_weeks}-week average${floor ? ` <span class="off" title="some runs recorded no cost">(floors)</span>` : ""}`;
}
function spRoles(sp) {
  const wk = (sp.roles || {}).week || [], all = (sp.roles || {}).all || [];
  const names = [...new Set([...all.map(r => r.role), ...wk.map(r => r.role)])];
  if (!names.length) return "";
  const of = (rows, n) => rows.find(r => r.role === n);
  const most = Math.max(1, ...all.map(r => r.usd || 0));
  return `<div class="tr-x"><table class="sproles"><tr><th>role</th><th class="r">this week</th><th class="r">${
    (sp.weeks || []).length} weeks</th><th></th></tr>${names.map(n => {
    const a = of(all, n), w = of(wk, n);
    return `<tr><td>${esc(n)}</td><td class="r">${w ? fmtCost(w) : "–"}</td><td class="r">${a ? fmtCost(a) : "–"}</td><td class="spbar"><i style="width:${
      Math.round(100 * ((a && a.usd) || 0) / most)}%"></i></td></tr>`;
  }).join("")}</table></div>`;
}
function spTop(sp) {
  const t = sp.top || {}, rows = t.tasks || [];
  return rows.map((r, i) => `<div class="pgrow open" onclick="openTaskPage('${esc(r.id)}')"><div class="tt"><span class="sprank">${i + 1}</span> ${esc(r.title)}</div>
    <div class="sub"><b class="spusd">${fmtCost(r.cost)}</b> · ${esc(spName(r.project) || "unfiled")} · ${esc(r.role)} · ${esc(r.id)}</div></div>`).join("")
    + (t.unknown ? `<div class="off u-mt2">${t.unknown} more ran this month with no cost recorded, so cannot be ranked.</div>` : "");
}
function spendHtml(sp) {
  const head = `<div class="bhead pghead"><button class="ghost" onclick="setBoardProject(null)" title="all projects">‹ Projects</button><h3>Spend</h3></div>
    <div class="spnote">At API list price, not billed: the bot runs on a subscription, so these are what the same work would cost through the API.
      <b>+</b> marks a floor (some runs recorded no cost); <b>$?</b> means none did.</div>`;
  const tiles = `<div class="sptiles"><div class="sptile"><div class="k">this week</div><div class="tr-big">${fmtCost(sp.this_week) || "$0"}</div><div class="sub">${
    esc(spWeekName((sp.weeks || []).slice(-1)[0] || {start: sp.now - 604800, end: sp.now}))}</div></div>
    <div class="sptile"><div class="k">${sp.avg_weeks}-week average</div><div class="tr-big">${fmtCost(sp.avg) || "$0"}</div><div class="sub">the ${sp.avg_weeks} weeks before</div></div>
    <div class="sptile"><div class="k">trend</div><div class="sptrend">${spTrend(sp)}</div></div></div>`;
  const month = new Date((sp.month_start || 0) * 1000).toLocaleDateString("en-GB", {day: "numeric", month: "short"});
  const secs = [
    pgSection("weeks", `By project · ${(sp.weeks || []).length} weeks`, null, spLegend(sp) + spChart(sp) + spTable(sp)),
    pgSection("top", `Most expensive since ${esc(month)}`, ((sp.top || {}).tasks || []).length, spTop(sp), "nothing spent this month"),
    pgSection("roles", "By role", null, spRoles(sp), "nothing spent"),
  ];
  return head + tiles + `<div class="sppage">${secs.join("")}</div>`;
}

// --- creating and editing tasks and projects, in one modal ---
// New task, edit, project settings and new project all open the same modal:
// labelled fields, Cancel and Save, the route's error shown inside it.
// Cancel, Esc and a click outside close it and send nothing. Everything goes
// through the bot's own routes -- /tasks create, edit, run-next and /projects.
async function projectCall(payload) {
  return (await (await fetch("/api/projects", {method: "POST",
    headers: {"Content-Type": "application/json"},
    body: JSON.stringify(payload)})).json());
}
function modalIsOpen() {
  return document.getElementById("fmodal").style.display === "flex";
}
function openModal(html, form) {
  boardForm = form;
  document.getElementById("fbox").innerHTML = html;
  document.getElementById("fmodal").style.display = "flex";
}
function closeModal() {
  boardForm = null;
  showSheet(document.getElementById("fmodal"), false);
  document.getElementById("fbox").innerHTML = "";
}
document.addEventListener("keydown", e => {
  if (e.key === "Escape" && modalIsOpen()) closeModal();
});
function formError(msg) {
  document.getElementById("tferr").textContent = msg || "";
}
function modalButtons(save, label) {
  return `<div class="err" id="tferr"></div>
    <div class="acts"><button class="act" onclick="${save}()">${label}</button>
      <button class="ghost" onclick="closeModal()">Cancel</button></div>`;
}
async function loadFormChoices() {
  const [pr, rr] = await Promise.all([projectCall({action: "list"}), taskCall({action: "roles"})]);
  formProjects = (pr.projects || []).filter(p => !p.archived);
  formRoles = rr.roles || [];
  goalBounds = {min: rr.goal_min || 0, max: rr.goal_max || 0};
  return formRoles.map(x => x.name);
}
const titleCase = s => s ? s[0].toUpperCase() + s.slice(1) : s;
// The two roles as described choices. Names and descriptions both come from
// the roles route (roles.FILEABLE), so the page holds no copy of the list.
function roleChoices(current) {
  const extra = current && !formRoles.find(x => x.name === current)
    ? [{name: current, hint: "internal"}] : [];
  return formRoles.concat(extra).map(x =>
    `<label class="choice"><input type="radio" name="tfrole" value="${esc(x.name)}"${
      x.name === current ? " checked" : ""} onchange="taskFormWarn()">
      <span><b>${esc(titleCase(x.name))}</b>: ${esc(x.hint || "")}</span></label>`).join("");
}
function pickedRole() {
  const box = [...document.querySelectorAll('input[name="tfrole"]')].find(x => x.checked);
  return box ? box.value : (boardForm && boardForm.role) || "";
}
function pickRole(name) {
  if (boardForm) boardForm.role = name;
  for (const x of document.querySelectorAll('input[name="tfrole"]')) x.checked = x.value === name;
}
function projectTitle(slug) {
  const p = formProjects.find(x => x.slug === slug);
  return p ? p.title : slug;
}
// The goal's length, said as it is typed: the same bounds as the route.
function goalCheck() {
  const n = document.getElementById("tfgoal").value.trim().length;
  const why = !goalBounds.min ? ""
    : n < goalBounds.min ? `${goalBounds.min - n} more character${goalBounds.min - n === 1 ? "" : "s"} needed `
      + `— a task needs at least ${goalBounds.min}; whoever picks it up has only this to go on`
    : goalBounds.max && n > goalBounds.max ? `${n - goalBounds.max} characters over the ${goalBounds.max} limit — split it`
    : "";
  document.getElementById("tfgoalwhy").textContent = why;
  return why;
}
function taskFormHtml(t, fixedProject) {
  const projField = fixedProject
    ? `<label>project</label><div class="fixed">${esc(projectTitle(t.project))}</div>`
    : `<label>project</label><select id="tfproj" onchange="taskFormWarn()"><option value="">(no project)</option>${
        formProjects.map(p => `<option value="${esc(p.slug)}"${p.slug === (t.project || "") ? " selected" : ""}>${
          esc(p.title)}</option>`).join("")}</select>`;
  return `<div class="tform">
    <h3>${t.id ? `Edit ${esc(t.title || t.id)}` : `New task in ${esc(projectTitle(t.project))}`}</h3>
    ${t.id ? `<div class="sub">${esc(t.id)} · ${esc(t.state)} — editable until it runs; the change is recorded on the task.</div>` : ""}
    ${projField}
    <label>title <span class="note">(optional — the goal's first line otherwise)</span></label>
    <input type="text" id="tftitle" value="${esc(t.title || "")}">
    <label>What should it do?</label>
    <textarea id="tfgoal" oninput="goalCheck()" placeholder="whoever picks it up has only this to go on">${esc(t.goal || "")}</textarea>
    <div class="err" id="tfgoalwhy"></div>
    <label>role</label>${roleChoices(t.role)}
    <div class="warn" id="tfwarn"></div>
    ${t.id ? "" : `<label>when</label>
      <label class="choice"><input type="radio" name="tfstate" id="tfqueue" checked> <span><b>Queue now</b>: the runner picks it up in turn</span></label>
      <label class="choice"><input type="radio" name="tfstate" id="tfpropose"> <span><b>Propose for later</b>: waits on the board until you accept it</span></label>`}
    ${modalButtons("submitTaskForm", t.id ? "Save" : "Create task")}</div>`;
}
// Said before filing, from the rule the runner applies (projects.unready via
// /projects list), so work for a project that cannot take unsupervised work
// does not look queued and then turn up in Needs you.
function taskFormWarn() {
  const role = pickedRole();
  if (boardForm) boardForm.role = role;
  const sel = document.getElementById("tfproj");
  const slug = boardForm && boardForm.kind === "new" ? boardForm.project : (sel ? sel.value : "");
  const p = formProjects.find(x => x.slug === slug);
  const held = (formRoles.find(x => x.name === role) || {}).held_if_unready;
  const why = !held ? ""
    : p ? (p.unready || "") : "is not a registered project and cannot take unsupervised work";
  document.getElementById("tfwarn").textContent = why
    ? `⚠ ${slug || "a task with no project"} ${why}. The runner would hold this task in Needs you `
      + "instead of running it — propose it, pick a role it does not hold, or set the project up first."
    : "";
}
async function newTaskForm() {
  // Only from a project's own board: the project decides where it runs.
  const slug = boardProject && boardProject !== UNFILED ? boardProject : "";
  if (!slug) { toast("Open a project's board to add a task to it"); return; }
  await loadFormChoices();
  const role = (formRoles.find(x => x.default) || formRoles[0] || {}).name || "";
  openModal(taskFormHtml({project: slug, role}, true), {kind: "new", project: slug, role});
  taskFormWarn();
}
async function editTaskForm(id) {
  const [, r] = await Promise.all([loadFormChoices(), taskCall({action: "task", id})]);
  if (!r.ok) { toast(r.error || "bot offline"); return; }
  const t = r.task;
  // A task under an archived or unregistered project still shows where it is.
  if (t.project && !formProjects.find(p => p.slug === t.project))
    formProjects.push({slug: t.project, title: t.project, unready: ""});
  openModal(taskFormHtml(t, false), {kind: "edit", id, was: t, role: t.role});
  taskFormWarn();
}
async function submitTaskForm() {
  const f = boardForm || {};
  const fields = {role: pickedRole(),
                  title: document.getElementById("tftitle").value.trim(),
                  goal: document.getElementById("tfgoal").value.trim()};
  if (f.kind === "new") fields.project = f.project;
  else fields.project = document.getElementById("tfproj").value;
  if (goalCheck()) return;              // said inline already; the route would agree
  let r;
  if (f.kind === "edit") {
    // Only what changed, compared the way the route stores them, so an
    // unchanged field is not re-validated and stray spaces are no edit.
    const was = f.was || {};
    const norm = (k, v) => k === "title" ? (v || "").split(/\s+/).filter(Boolean).join(" ")
                                         : (v || "").trim();
    const payload = {action: "edit", id: f.id, by: "you"};
    for (const k of ["project", "role", "title", "goal"])
      if (norm(k, fields[k]) !== norm(k, was[k])) payload[k] = fields[k];
    r = await taskCall(payload);
  } else {
    r = await taskCall({action: "create", ...fields, by: "you",
      title: fields.title || undefined,
      state: document.getElementById("tfpropose").checked ? "proposed" : "queued"});
  }
  if (!r.ok) { formError(r.error || "refused"); return; }
  toast((f.kind === "edit" ? "Saved" : (r.task || {}).state === "proposed" ? "Proposed" : "Queued")
        + (r.held ? ` — ${r.held}` : ""));
  closeModal();
  if (boardIsOpen()) refreshBoard();
  refreshTaskBadge();
}
async function runNext(id, on) {
  const r = await taskCall({action: "run-next", id, on, by: "you"});
  toast(r.ok ? (on ? "Runs next" : "Back in its turn") : (r.error || "Not allowed"));
  if (boardIsOpen()) refreshBoard();
}

// --- a new project: directory, git, CLAUDE.md and registration in one step.
// The GitHub box is the only way a repository gets published from here.
// Mirrors projects.slugify, for the live location line only; the route makes
// the real slug.
function slugify(name) {
  const s = (name || "").trim().toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "");
  return s.slice(0, 40) || "untitled";
}
function newProjectForm(pre) {
  pre = pre || {};
  const existing = !!pre.path;
  openModal(`<div class="tform"><h3>New project</h3>
    <label>name</label><input type="text" id="npname" value="${esc(pre.name || "")}" oninput="projectFormWhere()">
    <label>What is it for? <span class="note">(one line; it goes into the project's CLAUDE.md)</span></label>
    <input type="text" id="nppurpose" value="">
    <label>location</label><div class="fixed" id="npwhere"></div>
    <label class="choice"><input type="checkbox" id="npexisting"${existing ? " checked" : ""} onchange="projectFormWhere()">
      <span>Use an existing folder instead</span></label>
    <div id="nppathrow" style="display:${existing ? "block" : "none"}"><input type="text" id="nppath" value="${esc(pre.path || "")}" placeholder="~/workspace/… or a full path"></div>
    <label class="choice"><input type="checkbox" id="npgithub">
      <span><b>Create a private GitHub repo</b>: makes a private repository and pushes this folder to it</span></label>
    ${modalButtons("submitProjectForm", "Create project")}</div>`, {kind: "project"});
  projectFormWhere();
}
function projectFormWhere() {
  const existing = document.getElementById("npexisting").checked;
  document.getElementById("nppathrow").style.display = existing ? "block" : "none";
  document.getElementById("npwhere").textContent = existing
    ? "the folder below, adopted as it is"
    : `~/workspace/${slugify(document.getElementById("npname").value)}`;
}
async function submitProjectForm() {
  const name = document.getElementById("npname").value.trim();
  if (!name) { formError("a project needs a name"); return; }
  const existing = document.getElementById("npexisting").checked;
  const path = existing ? document.getElementById("nppath").value.trim() : "";
  if (existing && !path) { formError("say which folder to use, or untick the box"); return; }
  const r = await projectCall({action: "new", name,
    purpose: document.getElementById("nppurpose").value.trim(),
    path, adopt: existing, github: document.getElementById("npgithub").checked});
  if (!r.ok) { formError(r.error || "Could not create it"); return; }
  const done = r.created || {};
  closeModal();
  toast(`${done.title || name} registered at ${done.cwd || "?"}`
        + (done.github_url ? ` · ${done.github_url}` : "")
        + ((done.notes || []).length ? ` · ${done.notes.join("; ")}` : ""));
  renderUnregistered();
  if (document.getElementById("taskmodal").style.display === "flex") toggleTasks();
  if (!boardIsOpen()) toggleBoard();
  setBoardProject(done.slug || slugify(name));
}

// --- project settings
async function projectSettings(slug) {
  const r = await projectCall({action: "get", slug});
  if (!r.ok) { toast(r.error || "bot offline"); return; }
  const p = r.project, sc = p.scope || {};
  const save = fn => `<button class="ghost" onclick="${fn}('${esc(slug)}')">Save</button></div>`;
  openModal(`<div class="tform" data-slug="${esc(slug)}"><h3>⚙ ${esc(p.title)} <span class="sub">${esc(slug)}</span></h3>
    <div class="sub">${esc(sc.cwd || "no directory")}${r.repo ? "" : " · not a git repository"}</div>
    ${r.unready ? `<div class="warn">⚠ ${esc(slug)} ${esc(r.unready)}</div>` : `<div class="note">ready: queued work and nightly review run unattended</div>`}
    <label>name</label><div class="line"><input type="text" id="pstitle" value="${esc(p.title || "")}">${save("saveProjectTitle")}
    <label>test command</label><div class="line"><input type="text" id="pstest" value="${esc(p.test_cmd || "")}" placeholder="e.g. ./bin/test">${save("saveTestCmd")}
    <div class="note">How work here is proven. Readiness needs it: without one nothing is verified, so nothing auto-merges and no unattended work runs.</div>
    <label>landing</label>
    <div class="line"><label class="u-m0"><input type="checkbox" id="psauto"${p.auto_merge ? " checked" : ""}
      onchange="setAutoMerge('${esc(slug)}',this.checked)"> auto-merge</label><span class="note">land reviewed, verified work without asking</span></div>
    <div class="line"><label class="u-m0"><input type="checkbox" id="pspublish"${p.publish ? " checked" : ""}
      onchange="setPublish('${esc(slug)}',this.checked)"> publish</label><span class="note">push the base to origin after each landing</span></div>
    <label>nightly review</label><div class="line"><input type="text" id="psideate" value="${esc(p.ideate_at || "")}" placeholder="off — or 02:00, 2am">${save("saveIdeate")}
    <label>review lenses</label><div class="line"><input type="text" id="pslenses" value="${esc((p.ideate_lenses || []).join(", "))}" placeholder="all — features, quality, correctness">${save("saveLenses")}
    <div class="note">What each night looks for, one lens a night in turn. Blank rotates all three.</div>
    <label>base branch</label><div class="line"><input type="text" id="psbase" value="${esc(r.base || "")}" placeholder="the default branch">${save("saveBase")}
    <div class="note">What its tasks build on and land onto. Blank is the repository's default branch.</div>
    <label>generated paths</label><div class="line"><input type="text" id="psgenerated" value="${esc((p.generated || []).join(", "))}" placeholder="none — e.g. ios/App/Info.plist">${save("saveGenerated")}
    <div class="note">Files the build rewrites. Never counted as uncommitted work: a task checkout holding only these is released, and they never make the base checkout dirty.</div>
    <div class="err" id="tferr"></div>
    <div class="acts">${p.archived
      ? `<button class="ghost" onclick="archiveProject('${esc(slug)}',false)">Unarchive</button>`
      : `<button class="ghost" onclick="archiveProject('${esc(slug)}',true)">Archive…</button>`}
      <button class="ghost" onclick="retireProject('${esc(slug)}')" title="archive it and dismiss its open tasks">Retire…</button>
      <button class="ghost" onclick="closeModal()">Close</button></div></div>`,
    {kind: "settings", slug});
}
// One settings write: the route's answer is shown, and the panel and board
// redrawn from what was stored rather than from what was typed.
async function settingsCall(payload, done) {
  const r = await projectCall(payload);
  if (!r.ok) {
    // Redrawn from what is stored (a refused toggle unticks itself), and the
    // reason written after that, or the redraw would wipe it.
    if (boardForm && boardForm.slug === payload.slug) await projectSettings(payload.slug);
    formError(r.error || "refused");
    return r;
  }
  toast(done);
  if (boardIsOpen()) renderBoard();
  if (boardForm && boardForm.kind === "settings") await projectSettings(payload.slug);
  return r;
}
async function saveProjectTitle(slug) {
  await settingsCall({action: "title", slug, title: document.getElementById("pstitle").value}, "Renamed");
}
async function saveTestCmd(slug) {
  const cmd = document.getElementById("pstest").value.trim();
  if (!cmd && !confirm(`Clear ${slug}'s test command?\n\nIts work is then never verified, so nothing `
                       + "auto-merges and it stops taking unattended work.")) return;
  await settingsCall({action: "test-cmd", slug, cmd: cmd || "off"}, cmd ? "Test command saved" : "Test command cleared");
}
async function saveGenerated(slug) {
  const paths = document.getElementById("psgenerated").value.trim();
  await settingsCall({action: "generated", slug, paths: paths || "off"},
                     paths ? "Generated paths saved" : "Generated paths cleared");
}
async function setAutoMerge(slug, on) {
  if (on && !confirm(`Turn auto-merge on for ${slug}?\n\nReviewed work that passes its tests then lands `
                     + "on the base branch with nobody approving it, and queued work there runs unattended.")) {
    document.getElementById("psauto").checked = false; return;
  }
  await settingsCall({action: "auto-merge", slug, on}, on ? "Auto-merge on" : "Auto-merge off");
}
async function setPublish(slug, on) {
  if (on && !confirm(`Turn publishing on for ${slug}?\n\nEvery landing is then pushed to origin — `
                     + "an outward change to the shared remote that is not quietly undone.")) {
    document.getElementById("pspublish").checked = false; return;
  }
  await settingsCall({action: "publish", slug, on}, on ? "Publishing on" : "Publishing off");
}
async function saveIdeate(slug) {
  const at = document.getElementById("psideate").value.trim();
  const off = !at || ["off", "none", "clear"].includes(at.toLowerCase());
  if (!off && !confirm(`Review ${slug} every night at ${at}?\n\nAn agent reads the project unattended `
                       + "and files proposals for you to accept.")) return;
  await settingsCall({action: "ideate", slug, at: off ? "off" : at}, off ? "Nightly review off" : "Nightly review set");
}
async function saveLenses(slug) {
  const lenses = document.getElementById("pslenses").value.trim();
  await settingsCall({action: "ideate-lenses", slug, lenses},
                     lenses ? "Review lenses saved" : "Review lenses: all");
}
async function saveBase(slug) {
  const branch = document.getElementById("psbase").value.trim();
  // Asked first without writing, so the confirmation can carry the warning.
  const c = await projectCall({action: "base", slug, branch, check: true});
  if (!c.ok) { formError(c.error || "refused"); return; }
  if (!confirm((branch ? `Build ${slug}'s tasks on ${branch}?` : `Build ${slug}'s tasks on the default branch?`)
               + "\n\nNew tasks are cut from it and land onto it."
               + (c.warning ? `\n\n⚠ ${c.warning}` : ""))) return;
  await settingsCall({action: "base", slug, branch, force: !!c.warning},
                     branch ? `Base: ${branch}` : "Base: the default branch");
}
async function archiveProject(slug, on) {
  if (on && !confirm(`Archive ${slug}?\n\nIt is hidden from the overview and project pickers, and its tasks and threads `
                     + "from the board, the inbox, the thread list, the Slack board and the digest (running and queued work still shows: archiving does not stop the queue). "
                     + "Nothing is deleted: its tasks keep their label and its settings stay as they are, "
                     + "and it can be brought back from Archived. To also close its open tasks, Retire it."))
    return;
  const r = await projectCall({action: on ? "archive" : "unarchive", slug});
  if (!r.ok) { if (modalIsOpen()) formError(r.error || "refused"); else toast(r.error || "refused"); return; }
  toast(on ? `${slug} archived` : `${slug} is back`);
  if (on && boardProject === slug) { closeModal(); setBoardProject(null); return; }
  if (boardForm && boardForm.kind === "settings") await projectSettings(slug);
  if (boardIsOpen()) renderBoard();
}

// Retire: archive, and dismiss its open tasks. Asked with the list of what
// would close (retire-plan); refused while one of its tasks runs.
async function retireProject(slug) {
  const p = await projectCall({action: "retire-plan", slug});
  if (!p.ok) { if (modalIsOpen()) formError(p.error || "refused"); else toast(p.error || "refused", 4000, {bad: true}); return; }
  if ((p.running || []).length) {
    const msg = `${slug} has ${p.running.length} running task${p.running.length === 1 ? "" : "s"}; wait for ${p.running.length === 1 ? "it" : "them"} to finish, or cancel, then retire.`;
    if (modalIsOpen()) formError(msg); else toast(msg, 5000, {bad: true});
    return;
  }
  const close = p.close || [];
  const list = close.slice(0, 12).map(t => `• ${t.state} — ${t.title || t.id}`).join("\n")
    + (close.length > 12 ? `\n…and ${close.length - 12} more` : "");
  if (!confirm(`Retire ${slug}?\n\nIt is archived` + (close.length
        ? `, and its ${close.length} open task${close.length === 1 ? " is" : "s are"} dismissed:\n${list}`
        : "; it has no open tasks to close.")
      + "\n\nDone tasks and their branches are left as they are. Unarchive brings the project back; dismissed tasks stay dismissed."))
    return;
  const r = await projectCall({action: "retire", slug});
  if (!r.ok) { if (modalIsOpen()) formError(r.error || "refused"); else toast(r.error || "refused", 5000, {bad: true}); return; }
  const left = (r.left || []).length;
  toast(`${slug} retired` + ((r.closed || []).length ? ` · ${r.closed.length} dismissed` : "")
        + (left ? ` · ${left} could not be` : ""), 5000, left ? {bad: true} : undefined);
  if (boardProject === slug) { closeModal(); setBoardProject(null); return; }
  if (modalIsOpen()) closeModal();
  if (boardIsOpen()) renderBoard();
}

// --- the inbox: what needs you ---
// The home screen, on a phone and a laptop: one list of everything waiting
// on you -- proposals, approvals, questions, failures, refused landings, the
// operator's ops plan, and each health check that names a decision of yours
// -- grouped by project, the most urgent first (inbox.py decides the order,
// and which buttons each item allows). Every button is a /tasks action the
// task panel already sends (taskAction), through the same route and checks.
// The reversible ones -- Accept, Dismiss, Retry -- go at once with Undo, as a
// swipe does (deferTask); the ones that cannot be taken back ask first.
// The operator's plan is its own card (planCardHtml): Run all, Run selected
// and Not now answer it as your typed reply in its thread would.
let inboxData = null, inboxAsk = 0;
let homeTab = "inbox";
const INBOX_BUTTON = {
  accept:  {label: "Accept", cls: "act", undo: true},
  dismiss: {label: "Dismiss", cls: "ghost", undo: true},
  retry:   {label: "Retry", cls: "ghost", undo: true},
  approve: {label: "Approve", cls: "act"},
  land:    {label: "Land", cls: "act"},
  drop:    {label: "Drop", cls: "ghost"},
  refile:  {label: "Refile to land", cls: "act"},
  close:   {label: "Close", cls: "act"},
  dig:     {label: "Dig deeper…", cls: "ghost"},
  rework:  {label: "Send back…", cls: "ghost"},
  resolve: {label: "Done", cls: "ghost"},
  release: {label: "Release", cls: "act"},
  discuss: {label: "Discuss", cls: "ghost"},
};
const INBOX_UNDONE = {accept: "Accepted", dismiss: "Dismissed", retry: "Retried"};
// Every item, in the sections inbox.py drew them in (Decide, Do, FYI); from a
// bot older than sections, its project groups.
function inboxItems(d) {
  if (d && d.sections) return d.sections.flatMap(s => s.items || []);
  return ((d && d.groups) || []).flatMap(g => g.items || []);
}
// The ones the badge counts: Decide and Do (inbox.COUNTED). FYI is shown with
// its own count but is waiting on something else, not on you.
function inboxCounted(it) { return it.counted !== false; }
// An item's buttons and the operator's suggestion, as its card draws them --
// and a task's own page, which offers exactly what Needs you would. With a
// suggestion, its button is the card's one primary button, first, and the
// rest are plain.
function inboxButtons(it) {
  const rec = it.recommendation && INBOX_BUTTON[it.recommendation.action]
    && (it.actions || []).includes(it.recommendation.action) ? it.recommendation : null;
  // A question's Send back is its answer: it resumes with what you say.
  const label = a => a === "rework" && it.state === "needs_input" ? "Answer…" : INBOX_BUTTON[a].label;
  const one = (a, cls) => `<button class="${cls}" data-act="${a}" data-id="${esc(it.id)}" data-round="${
      esc(it.round || "")}" data-state="${esc(it.state || "")}" data-thread="${esc(it.thread || "")}" data-title="${
      esc(it.title || "")}" onclick="inboxAct(this)">${esc(label(a))}</button>`;
  const acts = (it.actions || []).filter(a => INBOX_BUTTON[a]);
  const primary = rec ? one(rec.action, "act rec") : "";
  // Gold is the suggestion only: with none, no button is singled out.
  const rest = acts.filter(a => !rec || a !== rec.action).map(a => one(a, "ghost")).join("");
  // Said as whose it is: the operator's, or whoever else set it (your CLI).
  const who = rec && rec.by && rec.by !== "operator" ? `Suggested by ${rec.by}:` : "Operator suggests";
  const chip = rec ? `<span class="irec" title="a suggestion; it decides nothing">💡 ${esc(who)} <b>${
    esc(label(rec.action).replace("…", ""))}</b>${rec.why ? ` — ${esc(rec.why)}` : ""}</span>` : "";
  return {btns: primary + rest, primary, rest, chip};
}
// Later: away for a day, a week, or until the item changes -- kept on the
// mini (snoozes.py), so every device and the badge agree.
const SNOOZE_LABEL = {day: "For a day", week: "For a week", change: "Until something changes"};
function laterMenu(it) {
  return `<details class="ilater"><summary>Later</summary><div class="ilpop">${
    Object.keys(SNOOZE_LABEL).map(k => `<button class="ghost" data-snz="${k}" data-id="${esc(it.id)}" onclick="snoozeItem(this)">${
      SNOOZE_LABEL[k]}</button>`).join("")}</div></details>`;
}
function inboxCard(it) {
  if (it.kind === "plan") return planCardHtml(planForItem(it), "inbox");
  const isTask = it.kind !== "plan" && it.kind !== "decision";
  const {primary, rest, chip} = inboxButtons(it);
  const pl = it.plain || {what: it.title, why: it.line, ignored: "", steps: []};
  const swipe = it.kind === "proposal" ? swipeAttr({state: it.state, role: it.role}) : "";
  const steps = (pl.steps || []).length ? `<ol class="isteps">${pl.steps.map(x => `<li>${esc(x)}</li>`).join("")}</ol>` : "";
  const proj = it.project && it.project !== UNFILED && it.project !== "__operator__"
    ? projLink(it.project, it.project_title || it.project, "iproj") : `<span class="iproj">${esc(it.project_title || "")}</span>`;
  return `<div class="icard k-${esc(it.kind)} s-${esc(it.section || "decide")}" data-id="${esc(it.id)}"${swipe}>
    <div class="ihead"><span class="ikind k-${esc(it.kind)}">${esc(it.label || it.kind)}</span>${proj}<span class="iage">${
      it.at ? age(it.at) : ""}</span></div>
    <div class="iwhat${pl.pending ? " pending" : ""}">${esc(pl.what)}</div>
    ${pl.why ? `<div class="ipl"><b>Why it matters:</b> ${esc(pl.why)}</div>` : ""}${
      pl.ignored ? `<div class="ipl"><b>If ignored:</b> ${esc(pl.ignored)}</div>` : ""}${steps}
    ${primary ? `<div class="irow">${primary}${chip}</div>` : ""}
    <div class="acts">${rest}${laterMenu(it)}</div>
    <details class="iraw"><summary>Details</summary>
      <div class="tt${isTask ? " open" : ""}"${isTask ? ` onclick="openCard('${esc(it.id)}')"` : ""}>${esc(it.title)}</div>
      ${it.line ? `<div class="iline">${esc(it.line)}</div>` : ""}${isTask ? `<div class="iid">${esc(it.id)}</div>` : ""}</details></div>`;
}
// The sections as inbox.py drew them; from a bot without sections, every
// item a decision, as everything there was.
function inboxSections(d) {
  if (d && d.sections) return d.sections;
  const items = ((d && d.groups) || []).flatMap(g => (g.items || []).map(it =>
    ({...it, project: it.project || g.project, project_title: it.project_title || g.title})));
  return [{name: "decide", title: "Decide", says: "", items}, {name: "do", title: "Do", says: "", items: []},
          {name: "fyi", title: "FYI", says: "", items: []}];
}
let inboxShowSnoozed = false;
function snoozedHtml(d) {
  const away = ((d && d.snoozed) || []);
  if (!away.length) return "";
  const until = it => it.snooze && it.snooze.for === "change" ? "until it changes"
    : it.snooze && it.snooze.until ? `until ${new Date(it.snooze.until * 1000).toLocaleString()}` : "";
  const list = inboxShowSnoozed ? `<div class="isnzlist">${away.map(it =>
    `<div class="isnz" data-id="${esc(it.id)}"><span class="isnzw">${esc((it.plain || {}).what || it.title)}</span><span class="isnzu">${
      esc(until(it))}</span><button class="ghost" data-id="${esc(it.id)}" onclick="unsnoozeItem(this)">Bring back</button></div>`).join("")}</div>` : "";
  return `<div class="isnzline">${away.length} snoozed · <button class="linkish" onclick="toggleSnoozed()">${
    inboxShowSnoozed ? "hide" : "show"}</button></div>` + list;
}
function inboxHtml(d) {
  // Left out while their Undo shows, as on the board (pendingGone).
  const keep = it => notGone(it) && planItemShown(it);
  const secs = inboxSections(d).map(s => ({...s, items: (s.items || []).filter(keep)}));
  const n = secs.reduce((k, s) => k + s.items.filter(inboxCounted).length, 0);
  const all = secs.reduce((k, s) => k + s.items.length, 0);
  const ran = planRecent(), hasPlan = secs.some(s => s.items.some(i => i.kind === "plan"));
  const ranHtml = ran && !hasPlan ? `<div class="isec s-decide" data-section="plan"><h4>The operator's plan</h4>${
    planCardHtml(ran, "inbox")}</div>` : "";
  // Archived projects' items are left out (inbox.py); said, not silent.
  const sh = (d && d.shelved) || 0;
  const shHtml = sh ? `<div class="hint ishelved">${sh} item${sh === 1 ? "" : "s"} under archived projects not shown — Unarchive or Retire them from Projects › Archived.</div>` : "";
  const snz = snoozedHtml(d);
  if (!all && ranHtml) return ranHtml + snz + shHtml;
  if (!all) return `<div class="iempty"><b>Nothing needs you</b>Proposals, approvals, questions and failures turn up here.</div>` + snz + shHtml;
  const bulk = bulkPlan(d);
  const op = d && d.operator_thread;
  const tools = `<div class="itools">${op ? `<button class="ghost" id="walkbtn" onclick="walkThrough()">Walk me through it</button>` : ""}<button class="${
    bulk.take.length ? "act" : "ghost"}" id="bulkbtn" onclick="goWithAll()"${bulk.take.length ? "" : " disabled"} title="${
    bulk.take.length ? "shows what it will do and asks first" : "nothing here has a recommendation to go with"}">Go with all recommendations${
    bulk.take.length ? ` (${bulk.take.length})` : ""}</button></div>`;
  const fyi = all - n;
  // The tools are their own row: the phone's tab hides the heading (its
  // title bar says Needs you) but not them.
  const head = `<div class="ihd"><h3>Needs you</h3><span class="n">${n}${fyi ? ` · ${fyi} FYI` : ""}</span></div>${tools}`;
  const nav = `<div class="isecnav">${secs.map(s => `<button class="ghost ichip" data-sec="${esc(s.name)}" onclick="inboxJump('${
    esc(s.name)}')">${esc(s.title)}<b>${s.items.length}</b></button>`).join("")}</div>`;
  return head + nav + ranHtml + secs.filter(s => s.items.length).map(s =>
    `<div class="isec s-${esc(s.name)}" data-section="${esc(s.name)}" id="isec-${esc(s.name)}"><h4>${esc(s.title)}<span class="n">${
      s.items.length}</span></h4>${s.says ? `<div class="isays">${esc(s.says)}</div>` : ""}${
      s.items.map(inboxCard).join("")}</div>`).join("") + snz + shHtml;
}
function inboxJump(name) {
  for (const id of ["inbox", "inboxphone"]) {
    const box = document.getElementById(id);
    const el = box && box.querySelector ? box.querySelector(`[data-section="${name}"]`) : null;
    if (el && el.scrollIntoView && el.offsetParent !== null) el.scrollIntoView({behavior: "smooth", block: "start"});
  }
}
function toggleSnoozed() { inboxShowSnoozed = !inboxShowSnoozed; if (inboxData) drawInbox(inboxData); }
function drawInbox(d) {
  const html = inboxHtml(d);
  for (const id of ["inbox", "inboxphone"]) {
    const el = document.getElementById(id);
    // Not under a finger: a card mid-swipe stays the card it was (the next
    // poll, or the swipe's own redraw, catches up). Nor with a Later menu
    // open: the poll would close it under the finger choosing.
    if (!el || (swipe && swipe.on && el.contains(swipe.el))) continue;
    if (el.querySelector && el.querySelector("details.ilater[open]")) continue;
    setHTML(el, html);
  }
  // The badge's rule, as the bot's `count`: Decide and Do, not FYI, not snoozed.
  const n = inboxItems(d).filter(it => notGone(it) && planItemShown(it) && inboxCounted(it)).length;
  for (const id of ["inboxcount", "homecount"]) {
    const c = document.getElementById(id);
    if (c) c.textContent = n ? String(n) : "";
  }
  needInbox = n;
  if (lastSessions) showUnreadTotal(lastSessions);
}
// --- Later ---
async function snoozeItem(el) {
  const id = el.dataset.id, how = el.dataset.snz;
  const det = el.closest ? el.closest("details") : null;
  if (det) det.open = false;
  let r;
  try { r = await taskCall({action: "snooze", id, for: how}); }
  catch (e) { r = {ok: false, error: "could not reach the dashboard"}; }
  toast(r && r.ok ? `${r.note || "Snoozed"} — on every device` : `Not snoozed: ${(r && r.error) || "refused"}`,
        4000, r && r.ok ? undefined : {bad: true});
  loadInbox();
  refreshTaskBadge();
}
async function unsnoozeItem(el) {
  let r;
  try { r = await taskCall({action: "unsnooze", id: el.dataset.id}); }
  catch (e) { r = {ok: false, error: "could not reach the dashboard"}; }
  if (!r || !r.ok) toast(`Not brought back: ${(r && r.error) || "refused"}`, 4000, {bad: true});
  loadInbox();
  refreshTaskBadge();
}
// --- Go with all recommendations ---
// Every card whose suggestion is a button that needs nothing more from you:
// not Send back or Dig deeper (they need your words), not Done (that says you
// took a step, which only you know). Each goes through the same /tasks
// action its own button sends -- and so the same checks, refusals included.
const BULK_OK = new Set(["accept", "dismiss", "retry", "approve", "land", "drop", "refile", "close", "release"]);
function bulkPlan(d) {
  const take = [], skip = [];
  for (const it of inboxItems(d)) {
    if (!notGone(it) || !it.recommendation || !INBOX_BUTTON[it.recommendation.action]) continue;
    if (!(it.actions || []).includes(it.recommendation.action)) continue;
    (BULK_OK.has(it.recommendation.action) ? take : skip).push(it);
  }
  return {take, skip};
}
function bulkLine(it) {
  const a = INBOX_BUTTON[it.recommendation.action].label.replace("…", "");
  return `<li data-id="${esc(it.id)}"><b>${esc(a)}</b> — ${esc((it.plain || {}).what || it.title)} <span class="bproj">(${
    esc(it.project_title || it.project || "unfiled")})</span>${it.recommendation.why ? `<div class="bwhy">${esc(it.recommendation.why)}</div>` : ""}</li>`;
}
let bulkPending = null;
function goWithAll() {
  const plan = bulkPlan(inboxData);
  if (!plan.take.length) { toast("Nothing here has a recommendation to go with", 4000); return; }
  bulkPending = plan.take.map(it => ({id: it.id, action: it.recommendation.action, round: it.round || "",
                                      title: it.title || it.id}));
  const n = plan.take.length;
  const undoable = plan.take.some(it => ["approve", "land", "drop", "refile", "release", "close"].includes(it.recommendation.action));
  openModal(`<h3>Go with all ${n} recommendation${n === 1 ? "" : "s"}?</h3>
    <p class="bnote">Each is done exactly as its own button would, through the same checks — anything refused stays on Needs you, saying why.${
      undoable ? " Landing, approving, dropping and releasing can't be undone from here." : ""}</p>
    <ol class="bulklist">${plan.take.map(bulkLine).join("")}</ol>${
    plan.skip.length ? `<div class="bnote">Left for you (they need your words or your step first): ${
      plan.skip.map(it => esc((it.plain || {}).what || it.title)).join("; ")}</div>` : ""}
    <div class="err" id="tferr"></div>
    <div class="acts"><button class="act" id="bulkgo" onclick="runBulk()">Do all ${n}</button>
      <button class="ghost" onclick="closeModal()">Cancel</button></div>`, "bulk");
}
async function runBulk() {
  const list = bulkPending || [];
  bulkPending = null;
  closeModal();
  if (!list.length) return;
  let ok = 0;
  const bad = [];
  for (const x of list) {
    const p = {action: x.action, id: x.id};
    if (x.round) p.round = x.round;
    let r;
    try { r = await taskCall(p); }
    catch (e) { r = {ok: false, error: "could not reach the dashboard"}; }
    if (r && r.ok) ok++; else bad.push(`${x.title.slice(0, 40)}: ${(r && r.error) || "refused"}`);
  }
  toast(`Done ${ok} of ${list.length}` + (bad.length ? ` — not done: ${bad.join("; ")}` : ""),
        bad.length ? 9000 : 4000, bad.length ? {bad: true} : undefined);
  renderTasks();
  refreshTaskBadge();
  if (boardIsOpen()) refreshBoard();
  loadInbox();
}
// --- Walk me through it ---
// Opens the operator's thread and asks it, in your words, to take you through
// Needs you one item at a time, in the order the page shows them -- each with
// what it is, its recommendation, and a yes or no to answer.
function walkText(d) {
  const order = inboxSections(d).flatMap(s => (s.items || []).filter(notGone).map(it => `${it.id} (${s.title})`));
  return "Walk me through Needs you one item at a time: for each, say what it is in plain words, "
    + "your recommendation and why, and wait for my yes or no before the next."
    + (order.length ? ` In this order: ${order.join(", ")}.` : "");
}
async function walkThrough() {
  const key = inboxData && inboxData.operator_thread;
  if (!key) { toast("No operator thread yet — send !operator in Slack to start one", 5000, {bad: true}); return; }
  openThread(key);
  if (!active || active.key !== key) {
    // Not in the loaded list yet: sent straight to its thread all the same.
    const r = await sendOnce({key, text: walkText(inboxData), client_id: newClientId()});
    if (!r || !r.ok) toast(`Not sent: ${(r && r.error) || "refused"}`, 5000, {bad: true});
    return;
  }
  await sendText(walkText(inboxData));
}
async function loadInbox() {
  const ask = ++inboxAsk;
  let r;
  try { r = await taskRead({action: "inbox"}); }
  catch (e) { r = {ok: false, error: "could not reach the dashboard"}; }
  if (ask !== inboxAsk) return;               // a newer read is on its way
  if (!r || !r.ok) {
    // Could not ask is not "nothing needs you": said, and the last list kept.
    if (!inboxData) for (const id of ["inbox", "inboxphone"]) {
      const el = document.getElementById(id);
      if (el) setHTML(el, `<div class="hint">Could not read what needs you — ${esc((r && r.error) || "bot offline")}</div>`);
    }
    return;
  }
  inboxData = r;
  needInboxAt = Date.now();      // fresh from the bot; a redraw of this answer is not
  drawInbox(r);
}
async function inboxAct(el) {
  const d = el.dataset, id = d.id, act = d.act, round = d.round || "";
  const title = (d.title || id).trim();
  if (INBOX_BUTTON[act] && INBOX_BUTTON[act].undo) {
    deferTask(id, act, `${INBOX_UNDONE[act]}: ${title.slice(0, 60)}`, round ? {round} : null);
    redrawWork();
    return;
  }
  if (act === "approve") {
    if (!confirm(`Approve “${title}”?\n\nApproving lands it: its branch is rebased onto the base, `
                 + "tested and merged. That can't be undone from here.")) return;
    return taskAction(id, "approve");
  }
  if (act === "land") {
    if (!confirm(`Land “${title}”?\n\nIts branch is rebased onto the base, tested and merged. `
                 + "That can't be undone from here.")) return;
    return taskAction(id, "land");
  }
  if (act === "drop") {
    if (!confirm(`Drop the branch of “${title}”?\n\nThe branch is deleted; its commits are kept `
                 + "under a discarded/ tag.")) return;
    return taskAction(id, "drop");
  }
  if (act === "refile") {
    if (!confirm(`Refile the branch of “${title}” to land?\n\nA new task takes the `
                 + "branch over, is reviewed like any other, and lands it if it passes.")) return;
    return taskAction(id, "refile");
  }
  if (act === "resolve") {
    if (!confirm(`Mark “${title}” done?\n\nSay so once you have taken the step it left for you.`)) return;
    return taskAction(id, "resolve");
  }
  if (act === "close") return closeFindings(id, round);
  if (act === "dig") return digDeeper(id, round);
  if (act === "rework") return sendBack(id, d.state === "needs_input");
  if (act === "release") return releaseStep(id, round);
  if (act === "discuss") return openThread(d.thread);
}
function openThread(key) {
  if (!key) return;
  if (lastSessions.some(x => x.key === key)) openSession(key);
  else jumpTo(key);
}
// --- the operator's plan ---
// The ops the operator recorded for you to answer (`silkworm ops plan`), as a
// card: in its thread, and on Needs you. Run all, Run selected and Not now
// answer it as your typed reply in the thread would -- the first answer only,
// while it waits (a day), from your own device (bot.handle_plan) -- and each
// step's outcome comes back into the card as it runs. A typed yes still works.
let planView = null, planAsk = 0, planTick = 0, planDrawn = {};
const planTicks = new Map();          // plan id -> the entry numbers ticked
// Plans your Not now or × just cleared: gone from the screen at once, before
// the bot answers (and back, with what went wrong, if it refuses).
const planHidden = new Set();
const PLAN_STATE = {queued: "Waiting its turn", running: "Running…", ok: "✓ ok", failed: "✗ failed"};
function planFromItem(it) {
  // Drawn from the inbox's item until the plan itself has been read.
  return {id: it.id, thread: it.thread, at: it.at, status: "waiting", runnable: true, running: false,
          entries: (it.entries || []).map(e => ({n: e.n, command: e.command, description: "",
                                                 changes: "", used: false, result: null}))};
}
// The plan as it stands now: a waiting plan whose day has run out is expired
// here too, whatever the last read said (the bot refuses it all the same).
function planNow(c) {
  if (c && c.status === "waiting" && c.expires_at && Date.now() / 1000 >= c.expires_at && !c.running)
    return {...c, status: "expired", runnable: false};
  return c;
}
// How a plan is drawn: "full" -- its card, with what can be pressed -- only
// while it waits for you, while what you chose runs, and for ten minutes
// after your press's last result came in (to read them); "line" -- a single
// line saying what became of it, with its × -- once it can no longer be
// pressed (spent, answered, declined, expired, replaced); "none" once
// cleared (its ×, Not now, `silkworm ops plan --decline`), for good.
function planMode(c) {
  if (!c || c.dismissed || planHidden.has(c.id)) return "none";
  if (c.running || c.runnable) return "full";
  if (c.answered_via === "dashboard" && !c.declined) {
    const last = Math.max(0, ...(c.entries || []).map(e => (e.result && e.result.at) || 0));
    if (last && Date.now() / 1000 - last < 600) return "full";
  }
  return "line";
}
function planNote(c) {
  if (c.running) return "Running what you chose — each step's result appears here as it finishes.";
  const by = c.answered_by ? ` by ${c.answered_by}` : "";
  return {
    waiting: c.expires_at ? `Waits for your answer until ${new Date(c.expires_at * 1000).toLocaleString()} — or say “yes”, “do 2” in its thread.` : "",
    answered: c.declined ? `You said not now${by}: nothing in it runs.`
      : c.answered_via === "dashboard" ? `Answered on the dashboard${by}: only what was chosen runs.`
      : "Answered by your message in its thread: nothing more runs from here.",
    spent: "Every step has run.",
    expired: "Expired unanswered — a plan waits a day. The operator records it again to ask.",
    replaced: "The operator has moved to another thread: this plan can no longer run.",
  }[c.status] || "";
}
// The one line a plan that can no longer be pressed collapses to.
function planLineText(c) {
  const ents = c.entries || [], n = ents.length;
  const failed = ents.filter(e => e.result && e.result.state === "failed").length;
  const what = c.status === "spent" ? (n === 1 ? "its step has run" : `all ${n} steps have run`)
    : c.status === "expired" ? "expired unanswered"
    : c.status === "replaced" ? "replaced — the operator moved thread"
    : c.declined ? (c.answered_via === "dashboard" ? "you said not now" : "declined")
    : c.answered_via === "dashboard" ? "answered on the dashboard"
    : "answered in its thread";
  return what + (failed ? ` · ${failed} failed` : "");
}
function planX(c) {
  // The ×: clears the card whatever its state (a waiting plan is declined).
  return c.running ? "" : `<button class="ghost px" data-pact="dismiss" data-plan="${esc(c.id)}" title="${
    c.runnable ? "Not now, and clear it" : "Clear it"}" aria-label="Clear this plan" onclick="planPress(this)">×</button>`;
}
function planLeft(c) { return (c.entries || []).filter(e => !e.used); }
function planCardHtml(c, where) {
  c = planNow(c);
  const mode = planMode(c);
  if (mode === "none") return "";
  if (mode === "line") {
    // Needs you lists only what needs you: a plan done with is the thread's line.
    if (where === "inbox") return "";
    return `<div class="icard k-plan opcard pline" data-id="${esc(c.id)}" data-where="${where}" data-status="${
        esc(c.status || "")}"><span class="ikind k-plan">Ops plan</span><span class="plt">${esc(c.id)}: ${
        esc(planLineText(c))}</span><span class="iage">${c.at ? age(c.at) : ""}</span>${planX(c)}</div>`;
  }
  const live = !!c.runnable && !c.running, left = planLeft(c);
  const ticks = planTicks.get(c.id) || new Set();
  const picked = left.filter(e => ticks.has(e.n)).length;
  const ents = (c.entries || []).map(e => {
    const r = e.result, can = live && !e.used;
    const res = r && r.state
      ? `<div class="pres ${esc(r.state)}">${esc(PLAN_STATE[r.state] || r.state)}${
          r.state === "failed" && r.exit != null ? ` (exit ${esc(String(r.exit))})` : ""}</div>${
          r.tail ? `<pre class="ptail">${esc(r.tail)}</pre>` : ""}`
      : e.used ? `<div class="pres ok">Already run</div>` : "";
    return `<li class="pent"><input type="checkbox" data-plan="${esc(c.id)}" data-n="${esc(String(e.n))}"${
      can && ticks.has(e.n) ? " checked" : ""}${can ? "" : " disabled"} onchange="planTickEntry(this)" aria-label="step ${esc(String(e.n))}">
      <div class="pbody"><div class="pcmd"><b>${esc(String(e.n))}.</b>${esc(e.command)}</div>${
      e.description ? `<div class="pdesc">${esc(e.description)}</div>` : ""}${
      e.changes ? `<div class="pchg">Changes: ${esc(e.changes)}</div>` : ""}${res}</div></li>`;
  }).join("");
  const btn = (act, cls, label, on) => `<button class="${cls}" data-pact="${act}" data-plan="${esc(c.id)}"${
    on ? "" : " disabled"} onclick="planPress(this)">${label}</button>`;
  const n = (c.entries || []).length, note = planNote(c);
  const head = live ? `${left.length} step${left.length === 1 ? "" : "s"} waiting for you`
             : c.running ? "running" : {spent: "done", expired: "expired", replaced: "no longer live"}[c.status]
             || (c.declined ? "declined" : "answered");
  // Only what can be pressed is drawn as a button: a run's card, once
  // answered, keeps its results and its ×, not dead Run / Not now.
  const acts = live ? `<div class="acts">${btn("all", "act", "Run all", left.length)}${
      btn("selected", "ghost", `Run selected${picked ? ` (${picked})` : ""}`, picked)}${
      btn("decline", "ghost", "Not now", true)}</div>` : "";
  return `<div class="icard k-plan opcard" data-id="${esc(c.id)}" data-where="${where}" data-status="${
      esc(c.running ? "running" : c.status || "")}">
    <div class="ihead"><span class="ikind k-plan">Ops plan</span><span title="${esc(c.id)}">${esc(c.id)}</span><span class="iage">${
      c.at ? age(c.at) : ""}</span>${planX(c)}</div>
    <div class="tt">The operator's plan (${n} step${n === 1 ? "" : "s"}): ${esc(head)}</div>
    <ol class="pents">${ents}</ol>
    ${acts}${note ? `<div class="pnote">${esc(note)}</div>` : ""}</div>`;
}
// The plan your press just answered, still on Needs you while it runs and a
// little after: the inbox lists only plans waiting for an answer.
function planRecent() {
  const c = planView;
  if (!c || c.answered_via !== "dashboard" || c.declined) return null;
  return planMode(c) === "full" ? c : null;
}
// The plan an inbox item names, as last read from the bot: its own read when
// that is the same plan; none when a newer plan has replaced it.
function planForItem(it) {
  if (planHidden.has(it.id)) return null;
  if (planView && planView.id === it.id) return planView;
  if (planView && (planView.at || 0) > (it.at || 0)) return null;
  return planFromItem(it);
}
function planItemShown(it) {
  if (it.kind !== "plan") return true;
  const c = planForItem(it);
  return !!c && planMode(planNow(c)) === "full";
}
// Under the open thread when it is the plan's; drawn only when it changed.
function drawPlanThread() {
  const el = document.getElementById("tplan");
  const html = active && planView && planView.thread === active.key ? planCardHtml(planView, "thread") : "";
  if (el && planDrawn.thread !== html) { setHTML(el, html); planDrawn.thread = html; }
}
function drawPlan() {
  drawPlanThread();
  if (inboxData) drawInbox(inboxData);
}
async function loadPlan() {
  const ask = ++planAsk;
  let r;
  try {
    r = await (await fetch("/api/plan", {method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({action: "show"}), cache: "no-store"})).json();
  } catch (e) { return; }                      // the last card is kept
  if (ask !== planAsk || !r || !r.ok) return;
  if (JSON.stringify(r.plan || null) === JSON.stringify(planView)) { drawPlan(); return; }
  planView = r.plan || null;
  drawPlan();
}
// Read every tick while a plan runs (its results stream in), else now and then.
function planWanted() { return !!(planView && planView.running) || (++planTick % 4 === 0); }
function planTickEntry(el) {
  const id = el.dataset.plan, n = Number(el.dataset.n);
  const s = planTicks.get(id) || new Set();
  if (el.checked) s.add(n); else s.delete(n);
  planTicks.set(id, s);
  drawPlan();
}
function planCard(id) {
  if (planView && planView.id === id) return planView;
  const it = inboxItems(inboxData).find(i => i.kind === "plan" && i.id === id);
  return it ? planFromItem(it) : null;
}
async function planPress(el) {
  const id = el.dataset.plan, kind = el.dataset.pact, c = planNow(planCard(id));
  if (kind === "decline" || kind === "dismiss") return planClear(id, kind, c);
  if (!c || !c.runnable || c.running) return;     // drawn disabled: nothing to answer
  const left = planLeft(c), ticks = planTicks.get(id) || new Set();
  const what = kind === "all" ? left : left.filter(e => ticks.has(e.n));
  if (!what.length) { toast("Tick a step first, or press Run all", 4000, {bad: true}); return; }
  if (!confirm(`Run ${what.length} step${what.length === 1 ? "" : "s"} of the operator's plan?\n\n`
               + what.map(e => `${e.n}. ${e.command}`).join("\n")
               + "\n\nThis answers the plan as your “yes” in its thread would: steps left out never run. "
               + "That can't be undone from here.")) return;
  planAsk++;                 // a read sent before this press must not draw over its answer
  const body = {action: "run", plan_id: id, entries: kind === "all" ? "all" : what.map(e => e.n)};
  let r;
  try {
    r = await (await fetch("/api/plan", {method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify(body)})).json();
  } catch (e) { r = {ok: false, error: "could not reach the dashboard"}; }
  if (r && "plan" in r) planView = r.plan || null;
  if (!r || !r.ok) toast(`Not done: ${(r && r.error) || "refused"}`, 6000, {bad: true});
  else {
    planTicks.delete(id);
    toast("Running — each step's result appears on the card");
  }
  drawPlan();
  loadInbox();
}
// Not now, and the ×: the card goes at once; the bot declines the plan if it
// still waits (nothing in it runs) and clears it for good, so a reload does
// not bring it back. Refused, it comes back, saying why.
async function planClear(id, kind, c) {
  if (!id || (c && c.running)) return;
  planHidden.add(id);
  // Only one the bot still counts (waiting for you): a spent, answered or
  // expired plan's × clears what the bot already leaves out.
  const counted = !!(c && c.runnable && !c.running);
  if (counted) planClearing.set(id, 0);
  planTicks.delete(id);
  drawPlan();
  planAsk++;                 // a read sent before this press must not draw it back
  let r;
  try {
    r = await (await fetch("/api/plan", {method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({action: kind, plan_id: id})})).json();
  } catch (e) { r = {ok: false, error: "could not reach the dashboard"}; }
  if (counted) {
    if (r && r.ok) planClearing.set(id, Date.now());
    else planClearing.delete(id);
  }
  if (r && "plan" in r) planView = r.plan || null;
  if (!r || !r.ok) {
    planHidden.delete(id);
    toast(`Not done: ${(r && r.error) || "refused"}`, 6000, {bad: true});
  } else {
    toast(r.declined ? "Not now: the plan is declined, nothing in it runs" : "Cleared the plan");
  }
  drawPlan();
  loadInbox();
}
// Whether the inbox is on screen: no thread open, and on a phone its tab.
// Polled only then -- each read asks the branch survey.
function inboxVisible() {
  const b = document.body;
  if (b && b.classList && b.classList.contains("reading")) return false;
  return !phone() || homeTab === "inbox";
}
// Home, from anywhere: the open thread closed, the inbox shown.
function goHome() {
  if (active || (document.body && document.body.classList.contains("reading"))) closeSession();
  setHome("inbox");
}
// The phone's home: Needs you, or the thread list (two of the tab bar's tabs).
function setHome(tab) {
  homeTab = tab === "threads" ? "threads" : "inbox";
  if (document.body && document.body.classList) document.body.classList.toggle("home-threads", homeTab === "threads");
  if (homeTab === "inbox") loadInbox();
  tabSync();
}

// --- the phone's tab bar ---
// Needs you, Threads, Projects, Tasks, More: one bar at the bottom, in place
// of the header's emoji and the list's segment. A tab opens what the
// sidebar's item of the same name opens on a laptop (deskNav); More is a
// sheet of the rest. Which tab is lit is worked out from what is on screen
// (tabNow), so a deep link, a panel's ✕ or the back gesture all leave the bar
// right -- the bar is never the thing that remembers.
const TAB_NAMES = {inbox: "Needs you", threads: "Threads", projects: "Projects", tasks: "Tasks", more: "More"};
const MORE_NAMES = {trader: "Trader", playground: "Playground", spend: "Spend", learnings: "Learnings", settings: "Settings"};
// What More's rows have open, if any.
function moreSection() {
  if (boardIsOpen() && spendOpen) return "spend";
  if (traderIsOpen()) return "trader";
  if (playIsOpen() || mockIsOpen()) return "playground";
  if (panelOpen("learnmodal")) return "learnings";
  return "";
}
function tabNow() {
  if (moreSheetOpen()) return "more";
  if (boardIsOpen() && spendOpen) return "more";
  if (panelOpen("taskmodal")) return "tasks";
  // A task's own page is a page of Tasks', wherever it was opened from.
  if (boardIsOpen() && taskPageId) return "tasks";
  if (boardIsOpen()) return "projects";
  if (moreSection()) return "more";
  return homeTab;
}
function flipClass(el, c, on) {
  if (!el || !el.classList) return;
  if (on) el.classList.add(c); else el.classList.remove(c);
}
function tabSync() {
  const now = tabNow(), sec = moreSection();
  for (const k of Object.keys(TAB_NAMES)) {
    const el = document.getElementById("tb-" + k);
    if (!el) continue;
    const on = k === now;
    flipClass(el, "on", on);
    if (el.setAttribute) el.setAttribute("aria-selected", on ? "true" : "false");
  }
  for (const k of Object.keys(MORE_NAMES)) flipClass(document.getElementById("mr-" + k), "on", k === sec);
  const t = document.getElementById("tabtitle");
  const name = now === "more" ? (MORE_NAMES[sec] || "More") : TAB_NAMES[now];
  if (t && t.textContent !== name) t.textContent = name;
}
function phoneTab(k) {
  if (k === "more") {
    if (moreSheetOpen()) closeMoreSheet(); else openMoreSheet();
    return tabSync();
  }
  closeMoreSheet();
  if (k === "inbox" || k === "threads") {
    closePanels();
    if (active || (document.body && document.body.classList.contains("reading"))) closeSession();
    setHome(k);
  } else deskNav(k);                // projects, tasks: as the sidebar does
  tabSync();
}
function moreSheetOpen() {
  const el = document.getElementById("moresheet");
  return !!(el && el.classList && el.classList.contains("open"));
}
function openMoreSheet() {
  const el = document.getElementById("moresheet");
  if (el && el.classList) el.classList.add("open");
  tabSync();
}
function closeMoreSheet() {
  const el = document.getElementById("moresheet");
  if (el && el.classList) el.classList.remove("open");
  tabSync();
}
function moreGo(k) {
  closeMoreSheet();
  if (k === "settings") deskSettings();
  else deskNav(k);                  // trader, playground, spend, learnings
  tabSync();
}
// The Needs-you count on its tab: the badge's own (needsYouCount), so the
// tab, the app icon and the sidebar never show three different numbers.
function drawTabCount() {
  const el = document.getElementById("tbc-inbox");
  if (!el) return;
  const n = needsYouCount(), v = n ? String(n) : "";
  if (el.textContent !== v) el.textContent = v;
}

// --- phone ---
// Under 1024px wide the session list and the open thread take turns on the
// screen: body.reading shows the thread, and ‹ Sessions goes back. Opening one
// pushes a history entry, so the system back gesture does the same.
function phone() {
  return typeof matchMedia === "function" && matchMedia("(max-width: 1023px)").matches;
}
function showReading() {
  const body = document.body;
  if (!body || body.classList.contains("reading")) return;
  body.classList.add("reading");
  unstick(body);
  if (phone() && window.history) history.pushState({reading: true}, "");
}
function leaveReading() {
  if (document.body) {
    document.body.classList.remove("reading"); document.body.classList.remove("threadinfo");
    // back to the list: it slides in from the left (not on the first load,
    // which only draws)
    document.body.classList.add("back");
    setTimeout(() => document.body.classList.remove("back"), 400);
    unstick(document.body);
  }
  showJump(false); closeMoreSheet(); closeDrawer(); closeViewer();
  active = null;                 // stops the transcript poll; the list unhighlights
  loadList();
}
function closeSession() {
  if (window.history && history.state && history.state.reading) history.back();
  else leaveReading();
}
// A reload while a thread was open comes back on the list, but history still
// holds that thread's entry: one back gesture would then do nothing.
if (window.history && history.state && (history.state.reading || history.state.media) && history.replaceState)
  history.replaceState(null, "");
if (window.addEventListener)
  window.addEventListener("popstate", () => {
    // Talk, too: back leaves the call.
    if (talkIsOpen()) closeTalk();
    // A file's sheet goes with whatever back leaves (it has no entry of its own).
    if (fileSheetOpen()) closeFileSheet();
    // The viewer's first: back closes it, and stays in the thread.
    if (viewerOnBack()) return;
    if (document.body && document.body.classList.contains("reading")) leaveReading();
  });
// --- deep links ---
// Every view opens from the address: a bookmark, a notification, and
// bin/dashshots (which photographs each view in a simulator with no way to
// tap) all land on it the same way. Read once, then taken off the address
// bar, so a reload opens the list rather than this again.
//   ?thread=<key> | ?task=<id>            a thread, or a task's own page
//     [&sec=<section>]                    ...the task's page at a section (result, changes, timeline…)
//     [&drawer=1] [&tools=open] [&files=1]  ...its attachments drawer, its longest turn's calls
//                                         open, or its newest message with files in view
//     [&media=<path>]                     ...one of its images or videos in the viewer
//     [&file=<path>]                      ...one of its other files, in its sheet
//     [&talk=1]                           ...Talk mode on it (a spoken call)
//   ?view=inbox | threads                 the phone's home on Needs you (the default), or the list
//   ?view=stats | tasks[&tab=all] | projects | learnings
//   ?view=project&slug=<slug>[&sec=<section>]  the project's own page, at a section
//   ?view=board&slug=<slug | all | unfiled>  its board, every project's, or the unfiled lane's
//   ?view=trader[&tab=sleeves|activity|plumbing|shadow]
//   ?view=playground[&project=<slug>][&mock=<id>[&v=<n>][&w=phone|desktop][&comments=1]]
//                                         the mocks agents shared; one running full-screen
//   ?view=spend[&sec=weeks|top|roles]     what was spent, per project per week
//   ?card=<task id>                       a task's detail, over the board
//   ?modal=new-thread | new-project | new-task | settings&slug= | release&slug= | alerts
//        | keys | prefs                  the shortcut list, and the sidebar's Settings
//        | more                          the phone's More sheet
//   ?q=<words>                            search: threads and tasks
//   ?list=unread                          the list narrowed to unread threads
//   &theme=dark | light | auto            drawn in that theme, this view only
// Runs `fn` with transitions held: a link lands on the state it names, not
// on the way there (and a view never painted, as a screenshot's, would not
// run the transition at all).
function instantly(fn) {
  const b = document.body;
  if (b && b.classList) b.classList.add("instant");
  try { fn(); } finally {
    setTimeout(() => { if (b && b.classList) b.classList.remove("instant"); }, 1500);
  }
}
// Runs `fn` once the thread `key` is open and its first read drawn (gives
// up after twenty seconds).
function whenRead(key, fn, tries) {
  if (active && active.key === key && tview.key === key && tview.cursor > 0 && !tview.busy) return fn();
  if ((tries || 0) < 80) setTimeout(() => whenRead(key, fn, (tries || 0) + 1), 250);
}
// The same, once its files are read -- a thread whose transcript is gone
// still has them.
function whenFilesRead(key, fn, tries) {
  if (active && active.key === key && tview.key === key && (tview.cursor > 0 || tview.error) && !tview.busy) return fn();
  if ((tries || 0) < 80) setTimeout(() => whenFilesRead(key, fn, (tries || 0) + 1), 250);
}
async function openLink(q) {
  const view = q.get("view") || "", slug = q.get("slug") || "", modal = q.get("modal") || "";
  const thread = q.get("thread"), card = q.get("card"), words = q.get("q");
  if (q.get("theme")) applyTheme(q.get("theme"), false);
  if (q.get("list") === "unread") { unreadOnly = true; setHome("threads"); loadList(); }
  // A thread or a task: the notification's own way in (openTarget, below).
  if (q.get("task")) { pageScrollTo = q.get("sec") || ""; pageMediaTo = thread ? "" : q.get("media") || ""; }
  if (thread || q.get("task")) await openTarget("/?" + q.toString());
  // &media=<path>: one of the thread's images or videos, in the viewer.
  if (thread && q.get("media")) whenFilesRead(thread, () => instantly(() => {
    const want = q.get("media");
    if (threadFiles().some(f => f.path === want && isMedia(f))) openMedia(want, "thread");
  }));
  // &talk=1: Talk mode on the thread.
  if (thread && q.get("talk")) whenFilesRead(thread, () => instantly(() => {
    // &talkdebug=1: with its debug overlay open (the phone checklist's link).
    if (q.get("talkdebug")) talkStore("talkDebug", "1");
    openTalk(thread);
    // &talkset=1: with its settings (how it listens) open.
    if (q.get("talkset")) talkSettingsToggle(true);
  }));
  // &file=<path>: one of the thread's own files (only those), in its sheet.
  if (thread && q.get("file")) whenFilesRead(thread, () => instantly(() => {
    const want = q.get("file");
    if (threadFiles().some(f => f.path === want && f.exists)) openFileSheet({path: want, ctx: "thread"});
  }));
  // &drawer=1: the thread's attachments drawer; &tools=open: its longest turn's
  // line opened onto its chain -- once the thread has been read.
  // The drawer needs only the files (a thread whose transcript is gone has them).
  if (thread && q.get("drawer")) whenFilesRead(thread, () => instantly(() => openDrawer()));
  if (thread && (q.get("tools") || q.get("files"))) whenRead(thread, () => instantly(() => {
    if (q.get("files")) {
      // The newest message that came with files, its files at the top of the
      // chat (a long message's words would push a player out of sight).
      const b = chatItemsNow.filter(x => x.kind === "bubble" && x.files && x.files.length).pop();
      const msg = b && chatEls.get(b.id), m = scroller();
      const el = (msg && msg.querySelector && msg.querySelector(".atts")) || msg;
      if (el && m && el.getBoundingClientRect) {
        pinned = false;
        m.scrollTop += el.getBoundingClientRect().top - m.getBoundingClientRect().top - 12;
        noteAnchor();
      }
    }
    if (q.get("tools")) {
      const lines = chatItemsNow.filter(x => x.kind === "tools");
      const g = lines.sort((a, b) => b.steps.length - a.steps.length)[0];
      if (g) {
        // Opened as it would be once unfolded: no frame waited on.
        chatOpen.add(g.id); chatShown.add(g.id); pinned = false;
        redrawChat();
        const el = chatEls.get(g.id), m = scroller();
        if (el && m && el.getBoundingClientRect) {
          m.scrollTop += el.getBoundingClientRect().top - m.getBoundingClientRect().top - 12;
          noteAnchor();
        }
      }
    }
  }));
  if (view === "threads" || view === "stats") setHome("threads");
  if (view === "stats") {
    // Off the list's top on a phone (Spend has the figures); asked for by
    // link, it is shown there, open.
    if (document.body && document.body.classList) document.body.classList.add("stats-open");
    const d = document.getElementById("dashm");
    if (d) d.open = true;
  } else if (view === "inbox") {
    setHome("inbox");
  } else if (view === "tasks") {
    toggleTasks();
    if (q.get("tab") === "all") setTaskView("all");
  } else if (view === "project" && slug && slug !== "all" && slug !== "unfiled") {
    pageScrollTo = q.get("sec") || "";
    openProjectPage(slug);
  } else if (view === "projects" || view === "project" || view === "board" || card) {
    boardProject = view === "project" || view === "board"
      ? (slug === "all" ? "" : slug === "unfiled" ? UNFILED : slug) : null;
    pageSlug = null;
    taskPageId = null;
    spendOpen = false;
    if (!boardIsOpen()) toggleBoard(); else refreshBoard();
  } else if (view === "spend") {
    pageScrollTo = q.get("sec") || "";
    openSpend();
  } else if (view === "learnings") {
    toggleLearn();
  } else if (view === "trader") {
    traderTab = trTabName(q.get("tab") || "");
    if (traderTab === "research") rsFromQuery(q.get("rs"), q.get("id"), q.get("ids"), q.get("doc"), q.get("sec"));
    if (traderTab === "companies") cpFromQuery(q.get("t"), q.get("sec"));
    if (!traderIsOpen()) toggleTrader(); else trTab(traderTab);
    if (traderTab === "research") rsLoadOpen(false);
    if (traderTab === "companies") { if (!cpAnswer) refreshCompanies(); else cpLoadOpen(false); }
  } else if (view === "playground") {
    playProject = q.has("project") ? q.get("project") : null;
    if (!playIsOpen()) togglePlay(); else refreshPlay();
    if (q.get("mock")) await openMock(q.get("mock"), q.get("v"), q.get("w"), !!q.get("comments"));
  }
  if (card) openCard(card);
  if (modal === "new-thread") newThreadForm();
  else if (modal === "new-project") newProjectForm();
  else if (modal === "new-task") newTaskForm();
  else if (modal === "settings" && slug) projectSettings(slug);
  else if (modal === "release" && slug) releaseForm(slug);
  else if (modal === "alerts") openAlerts();         // the line opened; a phone's Needs you
  else if (modal === "more" && phone()) openMoreSheet();
  else if (modal === "notify") notifySettings();
  else if (modal === "keys") deskKeys();
  else if (modal === "prefs") deskSettings();
  tabSync();                     // the phone's tab bar lit for where it landed
  if (words) {
    document.body.classList.add("searching");     // the phone's search row
    const box = document.getElementById("search");
    box.value = words;
    box.dispatchEvent(new Event("input"));
  }
}
// The service worker only adds an offline page (it never keeps the dashboard
// itself); without one -- plain http, an old browser -- the dashboard works
// the same.
if (typeof navigator !== "undefined" && navigator.serviceWorker)
  navigator.serviceWorker.register("/sw.js", {scope: "/"}).catch(() => {});

// --- notifications ---
// Web push: the bot (push.py) notifies this device when a task needs you or a
// thread has a reply. iPhone allows it only in the installed home-screen app
// (iOS 16.4+), and only when asked from a tap.
function standalone() {
  return (typeof matchMedia === "function" && matchMedia("(display-mode: standalone)").matches)
    || (typeof navigator !== "undefined" && navigator.standalone === true);
}
function iosDevice() {
  const n = typeof navigator !== "undefined" ? navigator : {};
  return /iPhone|iPad|iPod/.test(n.userAgent || "")
    || (n.platform === "MacIntel" && n.maxTouchPoints > 1);     // iPadOS reads as a Mac
}
// What this device can do, before asking it anything.
function pushSupport() {
  if (iosDevice() && !standalone()) return "install";
  const has = typeof navigator !== "undefined" && !!navigator.serviceWorker
    && typeof window !== "undefined" && "PushManager" in window
    && typeof Notification !== "undefined";
  if (!has) return "unsupported";
  if (Notification.permission === "denied") return "denied";
  return Notification.permission === "granted" ? "granted" : "ask";
}
const PUSH_HELP = {
  install: "Add to Home Screen first: tap Share, then Add to Home Screen, and open "
         + "Silkworm from there. iPhone only allows notifications in the installed app.",
  unsupported: "This browser can't receive notifications.",
  denied: "Notifications are off for Silkworm. Turn them on in Settings › Notifications "
        + "› Silkworm, then tap 🔔 again.",
};
function b64uBytes(text) {
  const b = atob(text.replace(/-/g, "+").replace(/_/g, "/") + "===".slice((text.length + 3) % 4));
  return Uint8Array.from(b, c => c.charCodeAt(0));
}
function b64uOf(buf) {
  return btoa(String.fromCharCode(...new Uint8Array(buf)))
    .replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}
async function pushCall(payload) {
  try {
    return await (await fetch("/api/push", {method: "POST",
      headers: {"Content-Type": "application/json"}, body: JSON.stringify(payload)})).json();
  } catch (e) { return {ok: false, error: "could not reach the dashboard"}; }
}
// Subscribe (or refresh the subscription) and hand it to the bot. A
// subscription made with another key is useless and is replaced.
async function subscribePush() {
  const reg = await navigator.serviceWorker.ready;
  const k = await pushCall({action: "key"});
  if (!k.ok) throw new Error(k.error || "the bot has no push key");
  let sub = await reg.pushManager.getSubscription();
  const held = sub && sub.options && sub.options.applicationServerKey;
  if (sub && held && b64uOf(held) !== k.key) { await sub.unsubscribe(); sub = null; }
  if (!sub) sub = await reg.pushManager.subscribe({userVisibleOnly: true,
                                                  applicationServerKey: b64uBytes(k.key)});
  const r = await pushCall({action: "subscribe", subscription: sub.toJSON(),
                            agent: navigator.userAgent || ""});
  if (!r.ok) throw new Error(r.error || "refused");
  return r;
}
async function enableNotifications() {
  const support = pushSupport();
  if (PUSH_HELP[support] && support !== "denied") {
    toast(PUSH_HELP[support], 8000); renderNotify(); return;
  }
  // Straight from the tap, before any other await: iOS refuses a permission
  // request that is not.
  let perm = Notification.permission;
  if (perm !== "granted") perm = await Notification.requestPermission();
  if (perm !== "granted") { toast(PUSH_HELP.denied, 8000); renderNotify(); return; }
  try {
    await subscribePush();
    toast("Notifications are on for this device");
  } catch (e) {
    toast("Could not turn notifications on: " + (e && e.message || e), 8000);
  }
  renderNotify();
}
function renderNotify() {
  const btn = document.getElementById("notifybtn"), lbl = document.getElementById("notifylbl");
  if (!btn) return;
  const support = pushSupport();
  const words = {install: "Add to Home Screen first to get notifications",
                 unsupported: "This browser can't receive notifications",
                 denied: "Notifications are off in Settings", granted: "Notifications are on",
                 ask: "Enable notifications"}[support];
  btn.title = words;
  btn.className = "ghost hbtn" + (support === "granted" ? " on" : "");
  if (lbl) lbl.textContent = support === "granted" ? " On" : " Notify";
}
// --- notification settings ---
// What the phone is told, the owner's to choose: each kind and each project on
// or off, and quiet hours in their own time zone, which hold everything for
// one summary when they end -- except the urgent items ticked here (a trader
// halt, the Gateway down), which come through. Stored by the bot in push.json
// and applied where it sends (push.py); this screen only reads and saves it.
function browserZone() {
  try { return Intl.DateTimeFormat().resolvedOptions().timeZone || ""; } catch (e) { return ""; }
}
function nsBox(id, on, label, note) {
  return `<label class="choice"><input type="checkbox" id="${id}"${on ? " checked" : ""}>
    <span>${esc(label)}${note ? ` <span class="note">${esc(note)}</span>` : ""}</span></label>`;
}
function notifyHtml(r, projects) {
  const st = r.settings || {}, kinds = st.kinds || {}, off = st.projects || {};
  const q = st.quiet || {}, u = st.urgent || {}, picked = new Set(u.checks || []);
  const zone = q.tz || browserZone();
  return `<div class="tform"><h3>🔕 Notification settings</h3>
    <div class="sub">What this mini pushes to every device with notifications on.</div>
    <div class="nsgroup"><label>kinds</label>
      ${(r.kinds || []).map(k => nsBox("nsk_" + k.id, kinds[k.id] !== false, k.label)).join("")}</div>
    <div class="nsgroup"><label>projects</label>
      ${projects.length ? projects.map((p, i) => nsBox("nsp_" + i, off[p.slug] !== false, p.title || p.slug,
          p.title && p.title !== p.slug ? p.slug : "")).join("")
        : `<div class="note">no projects yet</div>`}
      <div class="note">Something with no project (a deploy, a thread outside one) follows its kind alone.</div></div>
    <div class="nsgroup"><label>quiet hours</label>
      ${nsBox("nsq_on", !!q.on, "Hold notifications during quiet hours",
              "sent as one summary when they end")}
      <div class="line">from <input type="time" id="nsq_start" value="${esc(q.start || "22:00")}">
        to <input type="time" id="nsq_end" value="${esc(q.end || "07:00")}"></div>
      <label>time zone</label><div class="line"><input type="text" id="nsq_tz" value="${esc(zone)}"
        placeholder="e.g. America/Los_Angeles"></div>
      ${r.quiet_now ? `<div class="warn">quiet hours now${r.held ? ` · ${r.held} held` : ""}</div>`
        : r.held ? `<div class="note">${r.held} held, sent within a minute</div>` : ""}</div>
    <div class="nsgroup"><label>urgent: may come through quiet hours</label>
      ${nsBox("nsu_bypass", u.bypass !== false, "Let the items ticked below through")}
      ${(r.urgent || []).map(x => nsBox("nsu_" + x.id, picked.has(x.id), x.label)).join("")}
      <div class="note">Urgent items still need their kind and project switched on.</div></div>
    ${modalButtons("saveNotifySettings", "Save")}</div>`;
}
async function notifySettings() {
  const [r, pr] = await Promise.all([pushCall({action: "settings"}), projectCall({action: "list"})
    .catch(() => ({projects: []}))]);
  if (!r.ok) { toast(r.error || "bot offline"); return; }
  const off = (r.settings || {}).projects || {};
  const projects = ((pr && pr.projects) || []).filter(p => !p.archived)
    .map(p => ({slug: p.slug, title: p.title || p.slug}));
  // A project switched off and since archived stays listed, so it can be
  // switched back on.
  for (const slug of Object.keys(off))
    if (!projects.find(p => p.slug === slug)) projects.push({slug, title: slug});
  openModal(notifyHtml(r, projects), {kind: "notify", projects, answer: r});
}
function notifyForm() {
  const f = boardForm || {}, r = f.answer || {};
  const on = id => !!(document.getElementById(id) || {}).checked;
  const val = id => String((document.getElementById(id) || {}).value || "").trim();
  const kinds = {}, projects = {};
  for (const k of r.kinds || []) kinds[k.id] = on("nsk_" + k.id);
  (f.projects || []).forEach((p, i) => { if (!on("nsp_" + i)) projects[p.slug] = false; });
  return {kinds, projects,
          quiet: {on: on("nsq_on"), start: val("nsq_start"), end: val("nsq_end"), tz: val("nsq_tz")},
          urgent: {bypass: on("nsu_bypass"),
                   checks: (r.urgent || []).filter(x => on("nsu_" + x.id)).map(x => x.id)}};
}
async function saveNotifySettings() {
  if (!boardForm || boardForm.kind !== "notify") return;
  const settings = notifyForm();
  if (settings.quiet.on && settings.quiet.start === settings.quiet.end) {
    formError("Quiet hours start and end at the same time."); return;
  }
  const r = await pushCall({action: "save-settings", settings});
  if (!r.ok) { formError(r.error || "refused"); return; }
  closeModal();
  toast(r.settings && r.settings.quiet && r.settings.quiet.on
    ? `Saved — quiet ${r.settings.quiet.start}–${r.settings.quiet.end}` : "Notification settings saved");
}
// Already allowed: keep the bot's copy of this device's subscription current
// (a push service can rotate it). Quietly; nothing here is asked of anyone.
if (pushSupport() === "granted") subscribePush().catch(() => {});
renderNotify();

// --- opening a thread or task from a notification ---
// The app opens on "/?thread=<key>" or "/?task=<id>" (a cold start), or the
// service worker posts {type: "open", url} to the page already open.
async function openTarget(href) {
  let q;
  try { q = new URL(href, location.href).searchParams; } catch (e) { return; }
  const thread = q.get("thread"), task = q.get("task");
  if (thread) {
    if (!lastSessions.length) { try { await loadList(); } catch (e) { /* drawn below anyway */ } }
    active = lastSessions.find(x => x.key === thread) ||
      {key: thread, title: "", kind: "thread", project: "", session_id: "", summary: "",
       events: [], turns: 0, cost: 0, updated: Date.now() / 1000, files: 0,
       resume_cmd: "", slack_link: "", running: false};
    loadList(); loadTranscript(true);
  } else if (task) {
    // Its own page: what it is, what it did, what it needs from you.
    openTaskPage(task);
  }
}
if (typeof navigator !== "undefined" && navigator.serviceWorker && navigator.serviceWorker.addEventListener)
  navigator.serviceWorker.addEventListener("message", e => {
    // A notification tapped: the user is here, and wants that, not a reload.
    if (e.data && e.data.type === "open") { lastTouch = Date.now(); openTarget(e.data.url); }
  });
if (typeof location !== "undefined"
    && /[?&](thread|task|view|card|modal|q|theme|list)=/.test(location.search || "")) {
  const target = new URLSearchParams(location.search);
  // Off the address bar, so a reload opens the list rather than this again.
  if (window.history && history.replaceState) history.replaceState(null, "", "/");
  openLink(target);
}

// --- updates ---
// A deploy restarts the dashboard with new code, but a page already open --
// above all the home-screen app, which iOS suspends and resumes rather than
// reloads -- keeps running the code it loaded. Nothing cached it: it was never
// asked for again. So the page knows its own build (PAGE_BUILD, stamped in by
// the server), and every response says the server's (X-Silkworm-Build); coming
// back to the screen asks outright (/api/build). When they differ the page
// reloads once onto the new code -- at once if nobody is in the middle of
// anything, else behind a banner -- and a draft in the composer comes along.
const PAGE_BUILD = "__BUILD__";
const UPDATED_TO = "silkworm-updated-to", DRAFT_KEY = "silkworm-draft";
const UPDATE_DISMISSED = "silkworm-update-dismissed";
// The banner's ×: away until a newer build is served, or the page is reloaded.
function dismissUpdate() {
  const s = store();
  if (s && servedBuild) s.setItem(UPDATE_DISMISSED, servedBuild);
  const bar = document.getElementById("updbar");
  if (bar) bar.classList.remove("on");
}
// Nobody touched the page for this long: reloading it takes nothing from them.
const UPDATE_IDLE_MS = 20000;
// How long a reload waits after noticing, so whatever brought the app back --
// a notification tap opening a task -- lands first and is seen to be in use.
const UPDATE_SETTLE_MS = 1200;
let lastTouch = 0, servedBuild = "";
// Reading counts as using it: scrolling and the wheel, not only taps and keys.
for (const k of ["pointerdown", "keydown", "touchstart", "input", "wheel", "scroll"])
  if (typeof document !== "undefined" && document.addEventListener)
    document.addEventListener(k, () => { lastTouch = Date.now(); }, {capture: true, passive: true});
function store() {
  try { return typeof sessionStorage !== "undefined" ? sessionStorage : null; } catch (e) { return null; }
}
// Something a reload would lose that a draft cannot carry: a form being
// filled in, files picked, a message still on its way -- or any panel open,
// since the reload brings back only the thread (a task opened from a
// notification, say, which is exactly how an idle app comes back).
const PANELS = ["fmodal", "taskmodal", "boardmodal", "learnmodal", "tradermodal", "playmodal"];
function midTask() {
  if (staged.reply.length || staged.nt.length) return true;
  if (mockIsOpen()) return true;
  for (const id of PANELS) {
    const el = document.getElementById(id);
    if (el && el.style.display === "flex") return true;
  }
  if (moreSheetOpen()) return true;
  if (document.body && document.body.classList.contains("searching")) return true;
  for (const items of outgoing.values()) if (items.some(it => it.payload)) return true;
  return false;
}
function draftText() {
  const box = document.getElementById("reply");
  return box && box.value && box.value.trim() ? box.value : "";
}
function noticeBuild(b) {
  if (!b || b === PAGE_BUILD) return;
  const first = servedBuild !== b;
  servedBuild = b;
  // The new worker, now rather than at the next navigation -- once per build,
  // not on every poll while the banner waits.
  if (first) try {
    if (typeof navigator !== "undefined" && navigator.serviceWorker && navigator.serviceWorker.getRegistration)
      navigator.serviceWorker.getRegistration().then(r => r && r.update()).catch(() => {});
  } catch (e) { /* the reload installs it all the same */ }
  const s = store();
  // Reloaded for this build once already and still not running it: something
  // is serving the old page. Say so; do not reload in a loop.
  const again = s && s.getItem(UPDATED_TO) === b;
  const bar = document.getElementById("updbar");
  const idle = () => !midTask() && !draftText() && Date.now() - lastTouch >= UPDATE_IDLE_MS;
  // Dismissed (×) for this build on this device: the next build asks again.
  // Kept here (this tab's sessionStorage, as UPDATED_TO), not on the mini: it
  // is this page that is out of date. Like the banner itself, a dismissed
  // build is not reloaded onto by itself; a manual reload or the next build does.
  if (s && s.getItem(UPDATE_DISMISSED) === b) { bar.classList.remove("on"); return; }
  if (again || bar.classList.contains("on") || !idle()) { bar.classList.add("on"); return; }
  if (!first) return;          // already waiting to reload for this build
  setTimeout(() => {
    if (idle()) applyUpdate(); else bar.classList.add("on");
  }, UPDATE_SETTLE_MS);
}
// Reload onto the new code, keeping the thread that is open and what was
// typed into its composer (the forms, files and sends midTask() guards are
// not carried: the banner waits for them).
function applyUpdate() {
  const s = store();
  const text = draftText();
  if (s) {
    if (servedBuild) s.setItem(UPDATED_TO, servedBuild);
    if (active && text) s.setItem(DRAFT_KEY, JSON.stringify({key: active.key, text}));
  }
  location.replace(active ? "/?thread=" + encodeURIComponent(active.key) : "/");
}
async function checkBuild() {
  try {
    const r = await fetch("/api/build", {cache: "no-store"});
    noticeBuild((await r.json()).build);
  } catch (e) { /* unreachable: the next poll asks again */ }
}
// What the last reload carried: the draft goes back into the composer of the
// thread it was typed in (the reload opened that thread, above).
(function () {
  const s = store();
  if (!s) return;
  const raw = s.getItem(DRAFT_KEY);
  s.removeItem(DRAFT_KEY);
  if (s.getItem(UPDATED_TO) === PAGE_BUILD) s.removeItem(UPDATED_TO);
  let d = null;
  try { d = raw ? JSON.parse(raw) : null; } catch (e) { d = null; }
  const box = document.getElementById("reply");
  if (!d || !d.text || !box || box.value) return;
  // `active` may not be set yet: the thread opens once the list has loaded.
  if (active && active.key !== d.key) return;
  box.value = d.text;
  growReply();
  setTimeout(growReply, 300);      // again once the thread has laid out
})();
if (typeof window !== "undefined" && window.addEventListener)
  window.addEventListener("pageshow", e => { if (e && e.persisted) checkBuild(); });

// --- desktop (min-width: 1024px) ---
// A laptop or a monitor gets the sidebar, the list beside what it opened,
// the selection in the address, keys and right-click menus (the CSS block
// "desktop" says how it looks). Nothing here runs under 1024px: the phone's
// page, its history entries and its swipes are untouched.
function desk() {
  return typeof matchMedia === "function" && matchMedia("(min-width: 1024px)").matches;
}
function panelOpen(id) {
  const el = document.getElementById(id);
  return !!el && !!el.style && el.style.display === "flex";
}
// Which list j/k walk when no panel is open: Needs you (home) or the threads.
let deskRegion = "inbox", kselKey = "";
const DESK_SECTIONS = ["inbox", "threads", "projects", "trader", "playground", "tasks", "spend", "learnings"];
// The sidebar item for what is on screen.
function deskSection() {
  if (boardIsOpen()) {
    if (spendOpen) return "spend";
    if (taskPageId && panelOpen("taskmodal")) return "tasks";
    return "projects";
  }
  if (panelOpen("taskmodal")) return "tasks";
  if (traderIsOpen()) return "trader";
  if (playIsOpen()) return "playground";
  if (panelOpen("learnmodal")) return "learnings";
  return active ? "threads" : "inbox";
}
// Every panel shut but `keep`: the sidebar shows one section at a time.
function closePanels(keep) {
  if (keep !== "tasks" && panelOpen("taskmodal")) showSheet(document.getElementById("taskmodal"), false);
  if (keep !== "board" && boardIsOpen()) { closeBoard(); taskPageId = null; spendOpen = false; }
  if (keep !== "trader" && traderIsOpen()) toggleTrader();
  if (keep !== "playground" && playIsOpen()) togglePlay();
  if (keep !== "learnings" && panelOpen("learnmodal")) toggleLearn();
  closeCtx();
}
function deskNav(k) {
  if (k === "inbox") { closePanels(); deskRegion = "inbox"; goHome(); }
  else if (k === "threads") {
    closePanels(); deskRegion = "threads";
    // A mail client's way: the section opens on its newest conversation.
    if (!active) { const c = document.querySelector("#list .card"); if (c && c.click) c.click(); }
  } else if (k === "tasks") { closePanels("tasks"); if (!panelOpen("taskmodal")) toggleTasks(); }
  else if (k === "projects") {
    closePanels("board");
    // The overview, as setBoardProject(null) makes it: a filter left set would
    // turn it straight back into the all-projects board.
    if (boardIsOpen()) setBoardProject(null);
    else {
      boardProject = null; pageSlug = null; taskPageId = null; spendOpen = false;
      for (const id of ["brole", "bstate", "bq"]) { const f = document.getElementById(id); if (f) f.value = ""; }
      closeDetail();
      toggleBoard();
    }
  } else if (k === "spend") { closePanels("board"); openSpend(); }
  else if (k === "trader") { closePanels("trader"); if (!traderIsOpen()) toggleTrader(); }
  else if (k === "playground") { closePanels("playground"); if (!playIsOpen()) togglePlay(); }
  else if (k === "learnings") { closePanels("learnings"); if (!panelOpen("learnmodal")) toggleLearn(); }
  deskSync();
}
// What is open, as the address names it (the deep links openLink reads), so
// a reload, a bookmark or a second window opens the same thing. A panel
// names the panel; with none, the open thread.
function deskQuery() {
  const q = new URLSearchParams();
  if (boardIsOpen()) {
    if (spendOpen) q.set("view", "spend");
    else if (taskPageId) {
      q.set("task", taskPageId);
      if (panelOpen("taskmodal")) q.set("view", "tasks");
    } else if (pageSlug) { q.set("view", "project"); q.set("slug", pageSlug); }
    else if (boardProject === null) q.set("view", "projects");
    else {
      q.set("view", "board");
      q.set("slug", boardProject === "" ? "all" : boardProject === UNFILED ? "unfiled" : boardProject);
    }
    if (boardDetailId && !taskPageId && !spendOpen) q.set("card", boardDetailId);
  } else if (panelOpen("taskmodal")) {
    q.set("view", "tasks");
    if (taskView === "all") q.set("tab", "all");
  } else if (traderIsOpen()) {
    q.set("view", "trader");
    if (traderTab && traderTab !== "summary") q.set("tab", traderTab);
    if (traderTab === "research") rsToQuery(q);
    if (traderTab === "companies") cpToQuery(q);
  } else if (playIsOpen() || mockIsOpen()) {
    q.set("view", "playground");
    if (playProject !== null) q.set("project", playProject);
    if (mockOpen) { q.set("mock", mockOpen.id); q.set("v", String(mockOpen.v)); q.set("w", mockOpen.w); }
  } else if (panelOpen("learnmodal")) q.set("view", "learnings");
  else if (active) q.set("thread", active.key);
  // The viewer, over what it was opened from: its file, to come back to.
  if (viewerIsOpen() && viewing && (viewCtx === "task" ? q.get("task") : q.get("thread"))) q.set("media", viewing);
  return q;
}
function deskUrl() {
  if (typeof location === "undefined" || typeof history === "undefined" || !history.replaceState) return;
  const s = deskQuery().toString(), want = s ? "/?" + s : "/";
  if ((location.pathname || "/") + (location.search || "") !== want) history.replaceState(history.state, "", want);
}
// The sidebar, the split and the address brought up to what is on screen:
// after a sidebar click, and every few hundred ms (panels open from many
// places, and every one of them is caught this way).
function deskSync() {
  const b = document.body;
  if (!b || !b.classList) return;
  if (!desk()) { b.classList.remove("tsplit"); return; }
  const split = boardIsOpen() && !!taskPageId && panelOpen("taskmodal");
  b.classList.toggle("tsplit", split);
  const sec = deskSection();
  for (const k of DESK_SECTIONS) {
    const el = document.getElementById("sn-" + k);
    if (!el || !el.classList) continue;
    el.classList.toggle("on", k === sec);
    if (k === sec) el.setAttribute("aria-current", "page"); else el.removeAttribute("aria-current");
  }
  const num = id => ((document.getElementById(id) || {}).textContent || "").replace(/\D+/g, "");
  const put = (id, v) => { const el = document.getElementById(id); if (el && el.textContent !== v) el.textContent = v; };
  put("snc-inbox", num("inboxcount") || num("homecount"));
  put("snc-tasks", num("taskbadge"));
  const unread = unreadConversations(lastSessions);
  put("snc-threads", unread ? String(unread) : "");
  const dot = document.getElementById("botdot"), sdot = document.getElementById("sndot");
  if (dot && sdot && sdot.className !== dot.className) sdot.className = dot.className;
  document.querySelectorAll("#tlist .task[data-task]").forEach(el =>
    el.classList.toggle("open-page", split && el.dataset.task === taskPageId));
  // the j/k selection survives a redraw of its list
  if (kselKey) {
    const front = kList(), sel = document.querySelector(".ksel");
    if (sel && !front.includes(sel)) sel.classList.remove("ksel");      // its list is not in front now
    if (!document.querySelector(".ksel")) {
      const el = front.find(e => kKey(e) === kselKey);
      if (el) el.classList.add("ksel");
    }
  }
  deskUrl();
}

// --- keys ---
// j/k move through the list in front (the open panel's tasks or cards, the
// threads while one is open, else Needs you), Enter opens, e accepts, d
// dismisses (by clicking the row's own button, so it is exactly what the
// click does), / or ⌘K search, Esc closes, ? lists them. None fires while
// a field has the keyboard: typing in the composer is typing.
function typingIn(t) {
  if (!t) return false;
  const tag = String(t.tagName || "").toLowerCase();
  return tag === "input" || tag === "textarea" || tag === "select" || !!t.isContentEditable;
}
function kList() {
  if (modalIsOpen()) return [];
  const tasks = panelOpen("taskmodal"), board = boardIsOpen();
  if (tasks && (!board || (document.body && document.body.classList.contains("tsplit"))))
    return [...document.querySelectorAll("#tlist .task[data-task]")];
  if (board) return pageSlug || taskPageId || spendOpen ? []
    : [...document.querySelectorAll("#bover .pcard, #bboard .bcard")];
  if (traderIsOpen() || panelOpen("learnmodal")) return [];
  if (active || deskRegion === "threads") return [...document.querySelectorAll("#list .card")];
  return [...document.querySelectorAll("#inbox .icard")];
}
// Which list is in front, by name: a selection belongs to its list (the same
// task is a row in Tasks and a card on the board; picked in one, it is not
// picked in the other).
function kKey(el) {
  if (!el || !el.classList) return "";
  const d = el.dataset || {};
  const list = el.classList.contains("task") ? "tasks" : el.classList.contains("icard") ? "inbox"
    : el.classList.contains("card") ? "threads" : "board";
  return list + ":" + (d.task || d.id || d.key || d.slug || "");
}
function kCurrent() {
  const els = kList();
  return els.find(e => e.classList.contains("ksel")) || (kselKey && els.find(e => kKey(e) === kselKey)) || null;
}
function kSelect(el) {
  document.querySelectorAll(".ksel").forEach(e => e.classList.remove("ksel"));
  if (!el) { kselKey = ""; return; }
  el.classList.add("ksel");
  kselKey = kKey(el);
  if (el.scrollIntoView) el.scrollIntoView({block: "nearest"});
}
function kMove(step) {
  const els = kList();
  if (!els.length) return;
  const cur = kCurrent();
  let i = cur ? els.indexOf(cur) : -1;
  if (i < 0) i = els.findIndex(e => e.classList.contains("active"));
  kSelect(els[i < 0 ? (step > 0 ? 0 : els.length - 1) : Math.max(0, Math.min(els.length - 1, i + step))]);
}
function kOpen(el) {
  if (!el) return;
  if (el.dataset && el.dataset.task && el.classList.contains("task")) return openTaskPage(el.dataset.task);
  if (el.classList.contains("icard")) {
    const t = el.querySelector(".tt.open");
    if (t && t.click) t.click();
    return;
  }
  if (el.click) el.click();
}
// e and d act as Needs you does, never more at once than a click there: an
// accept or dismiss waits behind Undo (as a swipe's does), an approval asks
// first -- it lands the branch. A Needs-you card's own button already does
// exactly that, so it is pressed; a task row's or a board card's acts at
// once on a click, so the key goes the Undo / confirm way instead.
const K_WORDS = {accept: /^(accept|approve)\b/i, dismiss: /^dismiss\b/i};
function kAct(el, what) {
  const b = [...el.querySelectorAll("button")].find(x => !x.disabled
    && ((x.dataset && (x.dataset.act === what || (what === "accept" && x.dataset.act === "approve")))
        || K_WORDS[what].test((x.textContent || "").trim())));
  if (!b) return toast(what === "accept" ? "Nothing to accept here" : "Nothing to dismiss here");
  if (el.classList.contains("icard")) return b.click();
  const d = el.dataset || {}, id = d.task || d.id || "";
  const title = ((el.querySelector(".tt") || {}).textContent || id).trim().replace(/\s+/g, " ");
  if (!id) return;
  if (what === "accept" && /^approve\b/i.test((b.textContent || "").trim())) {
    if (!confirm(`Approve “${title.slice(0, 80)}”?\n\nApproving lands it: its branch is rebased onto the base, `
                 + "tested and merged. That can't be undone from here.")) return;
    return taskAction(id, "approve");
  }
  deferTask(id, what, `${INBOX_UNDONE[what]}: ${title.slice(0, 60)}`);
  redrawWork();
}
function deskSearch() {
  closeCtx();
  const box = document.getElementById("search");
  if (!box) return;
  box.focus();
  if (box.select) box.select();
}
// Esc: the topmost thing closes. The image viewer, the drawer, a form and
// the search field close themselves (their own listeners); this goes first
// (capture), only to stand back for them.
function deskEscape(e) {
  if (mockIsOpen()) return;          // its own Escape closes it (the Playground)
  const t = e.target;
  if (t && t.id === "search") return;
  if (typingIn(t)) { if (t.id !== "reply" && t.blur) t.blur(); return; }
  if (viewerIsOpen() || drawerIsOpen() || modalIsOpen()) return;
  if (ctxOpen()) { closeCtx(); return; }
  const det = document.getElementById("bdetail");
  if (det && det.style.display && det.style.display !== "none") { closeDetail(); return deskSync(); }
  if (document.body.classList.contains("tsplit")) { taskPageId = null; taskPageData = null; closeBoard(); return deskSync(); }
  if (boardIsOpen()) { closeBoard(); taskPageId = null; spendOpen = false; return deskSync(); }
  if (traderIsOpen()) { toggleTrader(); return deskSync(); }
  if (playIsOpen()) { togglePlay(); return deskSync(); }
  if (panelOpen("learnmodal")) { toggleLearn(); return deskSync(); }
  if (panelOpen("taskmodal")) { toggleTasks(); return deskSync(); }
  if (kselKey) kSelect(null);
}
document.addEventListener("keydown", e => {
  if (!desk()) return;
  if (e.key === "Escape") return deskEscape(e);
  if (e.metaKey || e.ctrlKey || e.altKey || typingIn(e.target)) return;
  if (viewerIsOpen() || modalIsOpen()) return;
  if (ctxOpen() && (e.key === "ArrowDown" || e.key === "ArrowUp")) { e.preventDefault(); return ctxStep(e.key === "ArrowDown" ? 1 : -1); }
  const k = e.key;
  if (k === "/") { e.preventDefault(); deskSearch(); }
  else if (k === "?") { e.preventDefault(); deskKeys(); }
  else if (k === "j" || k === "k") { e.preventDefault(); kMove(k === "j" ? 1 : -1); }
  else if (k === "Enter") {
    // Enter on a focused button or link is that button's.
    if (t_isControl(e.target)) return;
    const el = kCurrent();
    if (el) { e.preventDefault(); kOpen(el); }
  } else if (k === "e" || k === "d") {
    const el = kCurrent();
    if (el) { e.preventDefault(); kAct(el, k === "e" ? "accept" : "dismiss"); }
  }
}, true);
function t_isControl(t) {
  return !!(t && t.closest && t.closest("button, a, summary, [role=menuitem], [tabindex], .grip"));
}
// Which region j/k walk on the home screen: wherever the pointer last was.
document.addEventListener("pointerdown", e => {
  if (!desk() || !e.target || !e.target.closest) return;
  if (e.target.closest("#list")) deskRegion = "threads";
  else if (e.target.closest("#inbox")) deskRegion = "inbox";
  if (ctxOpen() && !e.target.closest("#ctxmenu")) closeCtx();
}, true);
const DESK_KEYS = [["j / k", "next / previous in the list in front"], ["Enter", "open it"],
  ["e", "accept or approve it"], ["d", "dismiss it"], ["/ or ⌘K", "search threads and tasks"],
  ["Esc", "close the panel, dialog or menu on top"], ["?", "this list"],
  ["right-click", "a row's own actions"]];
function deskKeys() {
  openModal(`<div class="tform"><h3>⌨️ Keyboard shortcuts</h3>
    <div class="sub">On a laptop or desktop. None of them fires while you are typing.</div>
    <div class="keys">${DESK_KEYS.map(([k, d]) => `<span class="kbd">${esc(k)}</span><span>${esc(d)}</span>`).join("")}</div>
    <div class="acts"><button class="ghost" onclick="closeModal()">Close</button></div></div>`);
}
// Settings: what the phone keeps behind ⋯, in one place.
function deskSettings() {
  const lbl = document.getElementById("themelbl"), nl = document.getElementById("notifylbl");
  const row = (fn, icon, label, note) => `<button class="ghost" onclick="closeModal();${fn}">${icon} ${esc(label)}${
    note ? `<span class="note">${esc(note)}</span>` : ""}</button>`;
  openModal(`<div class="tform"><h3>⚙️ Settings</h3>
    <div class="sub">Theme and notifications for this browser; quiet hours for every device.</div>
    <div class="setrows">
      ${row("cycleTheme();deskSettings()", "◐", "Theme", lbl ? lbl.textContent.trim() : "")}
      ${row("enableNotifications()", "🔔", "Notifications on this device", nl ? nl.textContent.trim() : "")}
      ${row("notifySettings()", "🔕", "Notification kinds, projects and quiet hours", "")}
      ${row("nameAllThreads()", "✎", "Name every untitled thread", "")}
      ${row("deskNav('learnings')", "🧠", "Learnings", "")}
      ${row("deskKeys()", "⌨️", "Keyboard shortcuts", "?")}
    </div>
    <div class="acts"><button class="ghost" onclick="closeModal()">Close</button></div></div>`);
}

// --- right-click ---
// A row's menu is its own buttons (and Open): what a phone does by swiping
// or a tap on ×, a mouse does here, through the same handlers.
let ctxItemsNow = [];
function ctxOpen() {
  const m = document.getElementById("ctxmenu");
  return !!m && m.classList.contains("open");
}
function closeCtx() {
  const m = document.getElementById("ctxmenu");
  if (m && m.classList) { m.classList.remove("open"); setHTML(m, ""); }
  ctxItemsNow = [];
}
function ctxItems(row) {
  const out = [{label: "Open", run: () => kOpen(row)}], seen = new Set(["Open"]);
  row.querySelectorAll("button").forEach(b => {
    if (b.disabled) return;
    const text = (b.textContent || "").trim();
    const label = /[A-Za-z]{2}/.test(text) ? text : (b.getAttribute("title") || b.getAttribute("aria-label") || "");
    const name = titleCase(label.replace(/\s+/g, " ").replace(/\s*[›»]$/, ""));
    if (!name || seen.has(name)) return;
    seen.add(name);
    out.push({label: name, run: () => b.click()});
  });
  return out;
}
function openCtx(items, x, y) {
  const m = document.getElementById("ctxmenu");
  ctxItemsNow = items;
  setHTML(m, items.map((it, i) => (i === 1 ? "<hr>" : "")
    + `<button role="menuitem" data-i="${i}" onclick="ctxRun(${i})">${esc(it.label)}</button>`).join(""));
  m.classList.add("open");
  const w = m.offsetWidth || 220, h = m.offsetHeight || 40 * items.length;
  const vw = window.innerWidth || 1280, vh = window.innerHeight || 800;
  m.style.left = Math.max(4, Math.min(x, vw - w - 4)) + "px";
  m.style.top = Math.max(4, Math.min(y, vh - h - 4)) + "px";
  const first = m.querySelector("button");
  if (first && first.focus) first.focus();
}
function ctxRun(i) {
  const it = ctxItemsNow[i];
  closeCtx();
  if (it) it.run();
}
function ctxStep(d) {
  const bs = [...document.querySelectorAll("#ctxmenu button")];
  if (!bs.length) return;
  const i = bs.indexOf(document.activeElement);
  const n = bs[(i + d + bs.length) % bs.length];
  if (n && n.focus) n.focus();
}
const CTX_ROWS = "#list .card, #tlist .task, .bcard, .pcard, #inbox .icard";
document.addEventListener("contextmenu", e => {
  if (!desk() || !e.target || !e.target.closest) return;
  const row = e.target.closest(CTX_ROWS);
  if (!row || e.target.closest("a, input, textarea, select")) return;
  e.preventDefault();
  kSelect(row);
  openCtx(ctxItems(row), e.clientX, e.clientY);
});
for (const k of ["wheel", "scroll"])
  document.addEventListener(k, () => { if (ctxOpen()) closeCtx(); }, {capture: true, passive: true});
if (typeof window !== "undefined" && window.addEventListener) {
  window.addEventListener("blur", () => closeCtx());
  window.addEventListener("resize", () => { closeCtx(); gripFits.forEach(f => f()); deskWatch(); deskSync(); });
}

// --- resizable panes ---
// The thread list's width and the task list's (in the split): dragged on
// the line between, ←/→ when the grip has focus, double-click for the
// default. Kept in localStorage, as a CSS variable the desktop block reads.
const gripFits = [];
function gripWire(id, cssVar, key, min, maxOf, leftOf, widthOf) {
  const g = document.getElementById(id), root = document.documentElement;
  if (!g || !g.addEventListener || !root || !root.style) return;
  const set = w => {
    w = Math.round(Math.max(min, Math.min(maxOf(), w)));
    root.style.setProperty(cssVar, w + "px");
    try { localStorage.setItem(key, String(w)); } catch (e) { /* kept for this page only */ }
    g.setAttribute("aria-valuenow", String(w));
    return w;
  };
  // A width kept from a wider window is held to this one (and kept as it
  // was, for when the window is wide again).
  const fit = () => {
    let saved = NaN;
    try { saved = parseInt(localStorage.getItem(key) || "", 10); } catch (e) { saved = NaN; }
    if (saved > 0) root.style.setProperty(cssVar, Math.round(Math.max(min, Math.min(maxOf(), saved))) + "px");
  };
  fit();
  gripFits.push(fit);
  g.addEventListener("pointerdown", e => {
    if (e.button !== undefined && e.button !== 0) return;
    e.preventDefault();
    if (g.setPointerCapture && e.pointerId !== undefined) g.setPointerCapture(e.pointerId);
    g.classList.add("dragging"); document.body.classList.add("resizing");
    const move = ev => set(ev.clientX - leftOf());
    const up = () => {
      g.classList.remove("dragging"); document.body.classList.remove("resizing");
      g.removeEventListener("pointermove", move); g.removeEventListener("pointerup", up);
      g.removeEventListener("pointercancel", up); g.removeEventListener("lostpointercapture", up);
    };
    g.addEventListener("pointermove", move); g.addEventListener("pointerup", up); g.addEventListener("pointercancel", up);
    g.addEventListener("lostpointercapture", up);
  });
  g.addEventListener("dblclick", () => {
    root.style.removeProperty(cssVar);
    try { localStorage.removeItem(key); } catch (e) { /* nothing kept */ }
  });
  g.addEventListener("keydown", e => {
    if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
    e.preventDefault();
    set(widthOf() + (e.key === "ArrowRight" ? 24 : -24));
  });
}
const rectOf = sel => { const el = document.querySelector(sel); return el && el.getBoundingClientRect ? el.getBoundingClientRect() : {left: 0, width: 0}; };
gripWire("listgrip", "--list-w", "sw-list-w", 260,
         () => Math.min(680, (window.innerWidth || 1280) * 0.45),
         () => rectOf(".listcol").left, () => rectOf(".listcol").width);
gripWire("taskgrip", "--tlist-w", "sw-tlist-w", 320,
         () => Math.max(360, (window.innerWidth || 1280) - rectOf("#sidenav").width - 520),
         () => rectOf("#taskmodal").left, () => rectOf("#taskmodal").width);
// Only a wide window keeps this in step (a phone has no sidebar to keep, and
// no timer it does not need); one that is widened starts it then.
let deskTimer = 0, tabTimer = 0;
function deskWatch() {
  if (desk() && !deskTimer) deskTimer = setInterval(deskSync, 400);
  // The phone's tab bar, kept in step the same way (panels open and close
  // from many places).
  if (phone() && !tabTimer) tabTimer = setInterval(tabSync, 400);
}
deskSync();
deskWatch();

// --- polling ---
// Each poll waits for its last one, so a slow tunnel queues nothing; a hidden
// tab skips them all, and showing it again refreshes at once.
function poller(fn) {
  let busy = false;
  return async () => {
    if (busy || !visible()) return;
    busy = true;
    try { await fn(); } catch (e) { /* the next tick tries again */ } finally { busy = false; }
  };
}
const pollList = poller(loadList), pollStats = poller(loadStats),
      pollTranscript = poller(() => active ? loadTranscript(false) : null),
      pollLive = poller(() => threadBusy() ? loadTranscript(false) : null),
      pollBoard = poller(() => boardIsOpen() ? refreshBoard() : null),
      pollTrader = poller(() => traderIsOpen() ? refreshTrader() : null),
      pollInbox = poller(() => inboxVisible() ? loadInbox() : null),
      pollPlan = poller(() => planWanted() ? loadPlan() : null);
loadList(); loadStats(); loadInbox(); loadPlan();
setInterval(pollInbox, 5000);
setInterval(pollPlan, 2500);
setInterval(pollList, 5000);
setInterval(pollStats, 30000);
setInterval(pollTranscript, 4000);
setInterval(pollLive, 1500);
setInterval(pollBoard, 5000);
setInterval(pollTrader, TRADER_POLL_MS);
document.addEventListener("visibilitychange", () => {
  if (visible()) { checkBuild(); pollList(); pollStats(); pollTranscript(); pollBoard(); pollTrader(); pollInbox(); pollPlan(); }
});
</script>
</body>
</html>
"""

#: This code's build: a fingerprint of the page and the worker exactly as they
#: are served, so any change to either -- a deploy, a hand edit -- is a new
#: build, and nothing else is. The page carries it (PAGE_BUILD), every
#: response says it (X-Silkworm-Build), the HTML's ETag is it, and the
#: worker's cache is named for it.
BUILD = hashlib.sha256((PAGE + "\0" + SERVICE_WORKER_SRC).encode()).hexdigest()[:16]
PAGE = PAGE.replace("__BUILD__", BUILD)
PAGE_BYTES = PAGE.encode()
SERVICE_WORKER = SERVICE_WORKER_SRC.replace("__BUILD__", BUILD).encode()


if __name__ == "__main__":
    if not LOOPBACK and not TOKEN:
        # Failing closed: an unauthenticated bind beyond loopback would hand
        # arbitrary command execution to anything that can reach the port.
        raise SystemExit(
            f"VIZ_BIND={BIND} exposes the dashboard beyond loopback, which needs\n"
            "authentication. Set VIZ_TOKEN to a secret, e.g.\n\n"
            "    VIZ_TOKEN=$(python3 -c 'import secrets;print(secrets.token_urlsafe(32))')\n\n"
            "then open http://<host>:%d/?token=$VIZ_TOKEN once." % PORT)
    server = make_server(BIND, PORT)
    threading.Thread(target=warm_search, name="search-warm", daemon=True).start()
    # An IPv6 bind answers only on that address (::1 refuses 127.0.0.1).
    where = f"[{BIND}]" if ":" in BIND else ("127.0.0.1" if LOOPBACK else BIND)
    print(f"Silkworm visualizer: http://{where}:{PORT} (bot bridge on :{BOT_PORT})"
          + ("" if LOOPBACK else "  [token required]"))
    server.serve_forever()
