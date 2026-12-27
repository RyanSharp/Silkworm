"""The publishing account registry, and connecting a YouTube channel to it.

docs/publishing.md, task P1.1. An account is a non-secret record in
`publishing/accounts.json` under the bot's home (jsonstore, git-ignored); its
secret lives in the one credential file the record names, in
~/.silkworm-publish/ (mode 700), written mode 600 and atomically. Nothing here
uploads or posts.

What this module promises, each pinned by tests/test_publishing_accounts.py:

- Every change to an account, and every connect, is refused inside a
  Silkworm turn (or any Claude Code shell): the switches and the tokens are
  the owner's, set from their own terminal on the mini.
- `connect_youtube` runs Google's installed-app flow with a loopback redirect
  and PKCE, writes the refresh token before touching the record, records the
  channel id `channels.list mine=true` reports, and refuses a channel already
  recorded for another account -- without writing that token anywhere.
- Nothing returned for printing contains a secret: every line passes through
  `scrub` with the values actually read or received.

Stdlib only: bin/silkworm imports this.
"""

from __future__ import annotations

import base64
import contextlib
import fcntl
import hashlib
import http.server
import json
import os
import re
import secrets
import socketserver
import stat
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import jsonstore
import redaction

DIR = "publishing"
ACCOUNTS_NAME = "accounts.json"
CRED_DIR = Path("~/.silkworm-publish")
CLIENT_NAME = "google-oauth-client.json"

#: Platform by id prefix. Ids are `<prefix>-<name>`; the id, not the handle,
#: is what posts and approvals will reference.
PREFIX = {"yt": "youtube", "bsky": "bluesky"}
ID_RE = re.compile(r"^(yt|bsky)-[a-z0-9][a-z0-9-]{0,39}$")
OWNER_RE = re.compile(r"^(studio|[a-z0-9][a-z0-9_-]{0,39})$")
SLOT_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
MAX_DAILY_CAP = 3

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
YT_API = "https://www.googleapis.com/youtube/v3"
#: Upload (P1.5), comments (pubinbound needs force-ssl) and metrics, asked for
#: once so a later phase doesn't need a second consent per channel.
SCOPES = ("https://www.googleapis.com/auth/youtube.upload",
          "https://www.googleapis.com/auth/youtube.force-ssl",
          "https://www.googleapis.com/auth/yt-analytics.readonly")
CONSENT_WAIT_S = 300

#: Environment that marks a Silkworm turn (bot.py sets these for every run it
#: starts) or any Claude Code shell. The owner's own terminal has none.
TURN_VARS = ("SILKWORM_THREAD", "SILKWORM_ROLE", "SILKWORM_TASK_ID",
             "SILKWORM_TASK_ROLE", "SILKWORM_BOT", "CLAUDECODE")


class Refused(Exception):
    """Why a command will not do what was asked; safe to print as is."""


# --- where things are --------------------------------------------------------

def accounts_path(home: Path) -> Path:
    return Path(home) / DIR / ACCOUNTS_NAME


def cred_dir(env=None) -> Path:
    env = os.environ if env is None else env
    return Path(env.get("SILKWORM_PUBLISH_CREDS") or CRED_DIR).expanduser()


def cred_path(acct_id: str, acct: dict, creds: Path) -> Path:
    named = (acct or {}).get("credentials")
    return Path(str(named)).expanduser() if named else Path(creds) / f"{acct_id}.json"


def in_turn(env=None) -> str:
    """Why this process is not the owner's own terminal, or ""."""
    env = os.environ if env is None else env
    for k in TURN_VARS:
        if (env.get(k) or "").strip():
            return k
    return ""


def refuse_in_turn(what: str, env=None) -> None:
    var = in_turn(env)
    if var:
        raise Refused(f"`silkworm social {what}` runs only from your own terminal on the mini, "
                      f"never inside a Silkworm turn or a Claude Code session ({var} is set)")


def scrub(text, known=()) -> str:
    return redaction.scrub(text, [k for k in known if k])


# --- the registry --------------------------------------------------------------

_lock = threading.Lock()


def lock_path(home: Path) -> Path:
    return accounts_path(home).with_name(ACCOUNTS_NAME + ".lock")


@contextlib.contextmanager
def _registry(home: Path):
    """Hold the registry: this process's threads, and every other process
    (each `silkworm social` command is its own), wait while one reads,
    checks and writes accounts.json."""
    with _lock:
        path = lock_path(home)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)  # closing releases the flock


def load(home: Path, repair: bool = False) -> dict:
    acc = jsonstore.load(accounts_path(home), default={}, strict=False, repair=repair)
    return acc if isinstance(acc, dict) else {}


def _save(home: Path, accounts: dict) -> None:
    path = accounts_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    jsonstore.save(path, accounts)


def _platform(acct_id: str) -> str:
    m = ID_RE.match(acct_id or "")
    if not m:
        raise Refused(f"account ids look like yt-<name> or bsky-<name> (lower case), not {acct_id!r}")
    return PREFIX[m.group(1)]


def _check_fields(fields: dict) -> dict:
    out = {}
    if "owner" in fields and fields["owner"] is not None:
        if not OWNER_RE.match(fields["owner"]):
            raise Refused("owner is `studio` or a project slug")
        out["owner"] = fields["owner"]
    if "handle" in fields and fields["handle"] is not None:
        h = str(fields["handle"]).strip()
        if not h or len(h) > 100 or any(c.isspace() for c in h):
            raise Refused("a handle is one word, at most 100 characters")
        out["handle"] = h
    if "slots" in fields and fields["slots"] is not None:
        slots = [s.strip() for s in fields["slots"] if s.strip()]
        bad = [s for s in slots if not SLOT_RE.match(s)]
        if bad or not slots:
            raise Refused(f"slots are HH:MM, comma-separated (got {bad or 'none'})")
        out["slots"] = sorted(set(slots))
    if "daily_cap" in fields and fields["daily_cap"] is not None:
        cap = int(fields["daily_cap"])
        if not 1 <= cap <= MAX_DAILY_CAP:
            raise Refused(f"daily cap is 1 to {MAX_DAILY_CAP}")
        out["daily_cap"] = cap
    if "min_gap_h" in fields and fields["min_gap_h"] is not None:
        gap = float(fields["min_gap_h"])
        if gap < 4:
            raise Refused("the minimum gap between posts is at least 4 hours")
        out["min_gap_h"] = gap
    for k in ("enabled", "dry_run"):
        if k in fields and fields[k] is not None:
            out[k] = bool(fields[k])
    return out


def add(home: Path, acct_id: str, *, owner: str, handle: str = "", slots=None,
        daily_cap: int = 1, min_gap_h: float = 4, creds: Path | None = None, env=None) -> dict:
    """A new account: disabled, dry run on, not connected."""
    refuse_in_turn("account add", env)
    platform = _platform(acct_id)
    fields = _check_fields({"owner": owner, "handle": handle or None,
                            "slots": slots or ["17:00"], "daily_cap": daily_cap,
                            "min_gap_h": min_gap_h})
    creds = Path(creds or cred_dir(env))
    with _registry(home):
        accounts = load(home, repair=True)
        if acct_id in accounts:
            raise Refused(f"{acct_id} already exists (use `account edit`)")
        rec = {"platform": platform, "handle": fields.get("handle", ""), "owner": fields["owner"],
               "credentials": str(creds / f"{acct_id}.json"), "platform_account_id": "",
               "enabled": False, "dry_run": True, "slots": fields["slots"],
               "daily_cap": fields["daily_cap"], "min_gap_h": fields["min_gap_h"],
               "token_expires_at": None, "last_refresh_ok": None, "last_refresh_error": "",
               "created_at": time.time()}
        accounts[acct_id] = rec
        _save(home, accounts)
    return rec


def edit(home: Path, acct_id: str, env=None, **fields) -> dict:
    refuse_in_turn("account edit", env)
    changes = _check_fields(fields)
    if fields.get("clear_channel"):
        changes["platform_account_id"] = ""
    if not changes:
        raise Refused("nothing to change")
    with _registry(home):
        accounts = load(home, repair=True)
        if acct_id not in accounts:
            raise Refused(f"no account {acct_id}")
        accounts[acct_id].update(changes)
        _save(home, accounts)
        return accounts[acct_id]


def disable(home: Path, acct_id: str, env=None) -> dict:
    refuse_in_turn("account disable", env)
    return edit(home, acct_id, env=env, enabled=False)


def _record(home: Path, acct_id: str, **changes) -> None:
    with _registry(home):
        accounts = load(home, repair=True)
        if acct_id in accounts:
            accounts[acct_id].update(changes)
            _save(home, accounts)


# --- credentials -------------------------------------------------------------

def _ensure_dir(creds: Path) -> None:
    creds.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(creds, 0o700)


def write_cred(path: Path, data: dict) -> None:
    """Mode 600 from the first byte, flushed, and moved over the target."""
    path = Path(path)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()
    os.chmod(path, 0o600)


def read_client(creds: Path) -> tuple[dict, list]:
    """The OAuth client and the notes about it (e.g. its mode was tightened)."""
    path = Path(creds) / CLIENT_NAME
    if not path.exists():
        raise Refused(f"no OAuth client at {path}: put the Desktop app client JSON there "
                      "(docs/publishing.md, Phase 1 owner step 3)")
    notes = []
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        os.chmod(path, 0o600)
        notes.append(f"{path} was readable by others; it is mode 600 now")
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError) as e:
        raise Refused(f"{path} is not readable JSON ({type(e).__name__})")
    client = raw.get("installed") or raw.get("web") or raw
    if not client.get("client_id") or not client.get("client_secret"):
        raise Refused(f"{path} has no client_id/client_secret (is it the Desktop app client?)")
    if "web" in raw:
        notes.append("this is a Web application client; a Desktop app client is what step 3 asks for")
    return client, notes


def cred_state(acct_id: str, acct: dict, creds: Path) -> dict:
    """What the credential file says, without any secret in it."""
    path = cred_path(acct_id, acct, creds)
    if not path.exists():
        return {"set": False, "why": "no credential file"}
    mode = stat.S_IMODE(path.stat().st_mode)
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {"set": False, "why": "credential file unreadable"}
    key = "refresh_token" if acct.get("platform") == "youtube" else "app_password"
    return {"set": bool(data.get(key)), "why": "" if data.get(key) else f"no {key} in it",
            "channel_id": data.get("channel_id", ""), "obtained_at": data.get("obtained_at"),
            "mode_ok": not (mode & 0o077), "mode": oct(mode)}


# --- the network -----------------------------------------------------------------

def http_json(method: str, url: str, headers: dict | None = None,
              body: bytes | None = None, timeout: int = 30) -> tuple[int, dict]:
    req = urllib.request.Request(url, data=body, method=method, headers=dict(headers or {}))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw, status = r.read(), r.status
    except urllib.error.HTTPError as e:
        raw, status = e.read(), e.code
    try:
        return status, json.loads(raw or b"{}")
    except ValueError:
        return status, {"raw": raw[:200].decode("utf-8", "replace")}


def _google_error(what: str, status: int, body: dict) -> str:
    err = body.get("error") if isinstance(body, dict) else ""
    if isinstance(err, dict):
        msg = err.get("message") or err.get("status") or ""
    else:
        msg = " ".join(x for x in (str(err or ""), str((body or {}).get("error_description") or ""))
                       if x)
    return f"{what} answered {status}: {msg}".rstrip(": ")


def _form(d: dict) -> bytes:
    return urllib.parse.urlencode(d).encode()


FORM = {"Content-Type": "application/x-www-form-urlencoded"}


def my_channel(access: str, http, api: str | None = None) -> dict:
    """`channels.list mine=true`: the one channel this token acts for."""
    api = api or YT_API
    status, body = http("GET", f"{api}/channels?" + urllib.parse.urlencode(
        {"part": "id,snippet", "mine": "true"}), headers={"Authorization": f"Bearer {access}"})
    if status != 200:
        raise Refused(_google_error("YouTube channels.list", status, body))
    items = body.get("items") or []
    if not items:
        raise Refused("the Google identity you chose has no YouTube channel: pick the channel "
                      "(not just the Google account) in the consent screen")
    if len(items) > 1:
        raise Refused(f"channels.list mine=true returned {len(items)} channels; expected one")
    return {"id": items[0].get("id", ""),
            "title": ((items[0].get("snippet") or {}).get("title") or "")}


def refresh(client: dict, refresh_token: str, http) -> dict:
    status, body = http("POST", client.get("token_uri") or GOOGLE_TOKEN_URL, headers=FORM,
                        body=_form({"client_id": client["client_id"],
                                    "client_secret": client["client_secret"],
                                    "refresh_token": refresh_token,
                                    "grant_type": "refresh_token"}))
    if status != 200 or not body.get("access_token"):
        raise Refused(_google_error("Google token refresh", status, body))
    return body


# --- the loopback redirect ---------------------------------------------------------

class _Catcher(socketserver.TCPServer):
    allow_reuse_address = True

    def __init__(self):
        self.got: dict = {}
        self.done = threading.Event()
        super().__init__(("127.0.0.1", 0), _Handler)


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        if "code" not in q and "error" not in q:
            self.send_response(404)
            self.end_headers()
            return
        if not self.server.done.is_set():
            self.server.got = {k: v[0] for k, v in q.items()}
            self.server.done.set()
        ok = "code" in q
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(("Silkworm: consent received. Go back to the terminal.\n" if ok else
                          "Silkworm: consent was not given. Go back to the terminal.\n").encode())

    def log_message(self, *a):  # the request line carries the code: never log it
        pass


def connect_youtube(home: Path, acct_id: str, *, http=http_json, browser=None, say=print,
                    creds: Path | None = None, env=None, replace: bool = False,
                    wait_s: float = CONSENT_WAIT_S, now=time.time,
                    auth_url: str | None = None, api: str | None = None) -> dict:
    """Consent once for one channel; returns {"channel_id", "title", "lines"}.

    `browser(url)` opens the consent page (the real one: webbrowser.open);
    `say(line)` shows a line to the owner, already scrubbed. Raises Refused,
    its message scrubbed of every secret this call saw.
    """
    refuse_in_turn("connect", env)
    auth_url, api = auth_url or GOOGLE_AUTH_URL, api or YT_API
    creds = Path(creds or cred_dir(env))
    accounts = load(home)
    acct = accounts.get(acct_id)
    if acct is None:
        raise Refused(f"no account {acct_id}: add it first with "
                      f"`silkworm social account add {acct_id} --owner …`")
    if acct.get("platform") != "youtube":
        raise Refused(f"{acct_id} is a {acct.get('platform')} account, not YouTube")
    client, notes = read_client(creds)
    known = [client["client_secret"]]
    lines = list(notes)
    for n in notes:
        say(n)

    verifier = base64.urlsafe_b64encode(secrets.token_bytes(48)).rstrip(b"=").decode()
    known.append(verifier)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(24)
    catcher = _Catcher()
    redirect = f"http://127.0.0.1:{catcher.server_address[1]}/"
    url = auth_url + "?" + urllib.parse.urlencode({
        "client_id": client["client_id"], "redirect_uri": redirect, "response_type": "code",
        "scope": " ".join(SCOPES), "access_type": "offline", "prompt": "consent select_account",
        "include_granted_scopes": "false", "state": state, "code_challenge": challenge,
        "code_challenge_method": "S256"})
    server = threading.Thread(target=catcher.serve_forever, kwargs={"poll_interval": 0.1},
                              daemon=True)
    server.start()
    try:
        say(f"Opening Google's consent page for {acct_id}. Choose the channel "
            f"{acct.get('handle') or acct_id} in the picker. If no browser opens, visit:")
        say(url)
        if browser:
            try:
                browser(url)
            except Exception:  # a missing browser is not fatal: the URL is printed
                pass
        if not catcher.done.wait(wait_s):
            raise Refused(f"no consent arrived within {int(wait_s)} s; nothing was written")
        got = catcher.got
    finally:
        catcher.shutdown()
        catcher.server_close()
    known.append(got.get("code", ""))
    try:
        if got.get("state") != state:
            raise Refused("the redirect's state did not match this run; nothing was written")
        if "error" in got:
            raise Refused(f"Google returned {got['error']}"
                          + (": " + got["error_description"] if got.get("error_description") else "")
                          + "; nothing was written")
        status, body = http("POST", client.get("token_uri") or GOOGLE_TOKEN_URL, headers=FORM,
                            body=_form({"code": got["code"], "client_id": client["client_id"],
                                        "client_secret": client["client_secret"],
                                        "redirect_uri": redirect, "grant_type": "authorization_code",
                                        "code_verifier": verifier}))
        known += [str(body.get("access_token") or ""), str(body.get("refresh_token") or "")]
        if status != 200 or not body.get("access_token"):
            raise Refused(_google_error("Google token exchange", status, body)
                          + "; nothing was written")
        if not body.get("refresh_token"):
            raise Refused("Google gave no refresh token; remove Silkworm's access at "
                          "myaccount.google.com/permissions and run connect again")
        channel = my_channel(body["access_token"], http, api)
        # The duplicate check, the token write and the record are one step
        # under the registry lock: two connects at once cannot both record
        # one channel, and the checks read the registry as it is now.
        with _registry(home):
            accounts = load(home, repair=True)
            acct = accounts.get(acct_id)
            if acct is None:
                raise Refused(f"{acct_id} was removed while consent ran; nothing was written")
            others = sorted(a for a, r in accounts.items()
                            if a != acct_id and r.get("platform") == "youtube"
                            and r.get("platform_account_id") == channel["id"])
            if others:
                raise Refused(f"that token is for channel {channel['id']} ({channel['title']}), "
                              f"already recorded for {', '.join(others)}; nothing was written. "
                              f"Run connect again and pick the other channel in Google's picker")
            old = acct.get("platform_account_id") or ""
            if old and old != channel["id"] and not replace:
                raise Refused(f"{acct_id} was connected to channel {old}; this consent is for "
                              f"{channel['id']} ({channel['title']}). Nothing was written; "
                              f"pass --replace to switch it")
            path = cred_path(acct_id, acct, creds)
            _ensure_dir(path.parent)
            at = now()
            write_cred(path, {"refresh_token": body["refresh_token"], "channel_id": channel["id"],
                              "channel_title": channel["title"], "obtained_at": at,
                              "scope": body.get("scope", " ".join(SCOPES))})
            acct.update(platform_account_id=channel["id"], channel_title=channel["title"],
                        credentials=str(path), connected_at=at, last_refresh_ok=at,
                        last_refresh_error="", token_expires_at=None)
            _save(home, accounts)
        done = f"{acct_id} connected to channel {channel['id']} ({channel['title']}); token saved"
        say(scrub(done, known))
        return {"channel_id": channel["id"], "title": channel["title"],
                "lines": lines + [scrub(done, known)]}
    except Refused as e:
        raise Refused(scrub(str(e), known)) from None
    except Exception as e:  # anything unexpected: still no secret in what it says
        raise Refused(scrub(f"connect failed: {type(e).__name__}: {e}", known)) from None


# --- status ----------------------------------------------------------------------

def _ago(ts, now: float) -> str:
    if not ts:
        return "never"
    d = max(0, now - float(ts))
    if d < 3600:
        return f"{int(d // 60)} min ago"
    if d < 86400 * 2:
        return f"{int(d // 3600)} h ago"
    return f"{int(d // 86400)} days ago"


def status(home: Path, *, creds: Path | None = None, live: bool = False, http=http_json,
           env=None, now=time.time, api: str | None = None) -> list[dict]:
    """One row per account: set, channel matches, last refresh. Never a secret.

    `live` refreshes each YouTube token and asks channels.list who it is,
    recording the outcome; refused inside a turn, since it uses the tokens.
    """
    if live:
        refuse_in_turn("status --live", env)
    creds = Path(creds or cred_dir(env))
    client, known = None, []
    if live:
        try:
            client, _ = read_client(creds)
            known.append(client["client_secret"])
        except Refused:
            client = None
    rows = []
    t = now()
    for acct_id, acct in sorted(load(home).items()):
        cs = cred_state(acct_id, acct, creds)
        recorded = acct.get("platform_account_id") or ""
        if not recorded:
            match = "not connected"
        elif cs.get("channel_id") and cs["channel_id"] != recorded:
            match = f"DIFFERS (token says {cs['channel_id']})"
        else:
            match = "matches" if cs.get("set") else "recorded, no token"
        row = {"id": acct_id, "platform": acct.get("platform", ""), "owner": acct.get("owner", ""),
               "handle": acct.get("handle", ""), "enabled": bool(acct.get("enabled")),
               "dry_run": bool(acct.get("dry_run", True)), "set": bool(cs.get("set")),
               "set_why": cs.get("why", ""), "mode_ok": cs.get("mode_ok", True),
               "channel": recorded, "channel_title": acct.get("channel_title", ""),
               "channel_match": match, "last_refresh_ok": acct.get("last_refresh_ok"),
               "last_refresh_error": acct.get("last_refresh_error", "")}
        if live and acct.get("platform") == "youtube" and cs.get("set"):
            row.update(_live_check(home, acct_id, acct, creds, client, http, known, t, api))
        row["last_refresh"] = _ago(row["last_refresh_ok"], t)
        rows.append(row)
    return rows


def _live_check(home, acct_id, acct, creds, client, http, known, t, api=None) -> dict:
    if client is None:
        return {"last_refresh_error": "no usable OAuth client file"}
    try:
        cred = json.loads(cred_path(acct_id, acct, creds).read_text())
        known = known + [cred.get("refresh_token", "")]
        tok = refresh(client, cred["refresh_token"], http)
        known.append(tok.get("access_token", ""))
        if tok.get("refresh_token"):  # Google may rotate it: write it before anything else
            known.append(tok["refresh_token"])
            cred["refresh_token"] = tok["refresh_token"]
            write_cred(cred_path(acct_id, acct, creds), cred)
        ch = my_channel(tok["access_token"], http, api)
        recorded = acct.get("platform_account_id") or ""
        match = "matches (live)" if ch["id"] == recorded else f"DIFFERS (live: {ch['id']})"
        _record(home, acct_id, last_refresh_ok=t, last_refresh_error="")
        return {"last_refresh_ok": t, "last_refresh_error": "", "channel_match": match}
    except Exception as e:
        why = scrub(str(e) if isinstance(e, Refused) else f"{type(e).__name__}: {e}", known)
        _record(home, acct_id, last_refresh_error=why)
        return {"last_refresh_error": why}


def render_status(rows: list[dict]) -> list[str]:
    if not rows:
        return ["no publishing accounts yet: `silkworm social account add yt-<name> --owner …`"]
    out = []
    for r in rows:
        sw = ("enabled" if r["enabled"] else "disabled") + (", dry run" if r["dry_run"] else ", LIVE")
        cred = "set" if r["set"] else f"not set ({r['set_why']})"
        if r["set"] and not r["mode_ok"]:
            cred += ", file readable by others"
        title = f" {r['channel_title']}" if r.get("channel_title") else ""
        line = (f"{r['id']:<14} {r['platform']:<8} owner {r['owner']:<8} {sw}; "
                f"credentials {cred}; channel {r['channel'] or '-'}{title}: {r['channel_match']}; "
                f"last refresh {r['last_refresh']}")
        if r.get("last_refresh_error"):
            line += f" (last error: {r['last_refresh_error']})"
        out.append(line)
    return out
