"""The Trader page's Settings card: values the owner types that no agent may
handle -- the SEC contact trader's EDGAR requests carry, and the Claude login
its company write-ups run under.

What a value may become, and where:

  * the SEC contact is saved as EDGAR_USER_AGENT="TraderJoe research <email>"
    (trader/companies/sources.py, thirteenf.py and the ingest scripts read it);
  * the Claude login is saved as CLAUDE_CODE_OAUTH_TOKEN, with LLM_BACKEND=
    headless beside it, so the write-ups (trader/companies/recommend.py and
    profile.py, through trader/ai/llm_backend.py) run `claude -p` on that
    login rather than on an API key.

Only ALLOWED_KEYS are ever written, in trader's .env, and nothing else in that
file is read out or changed: every save backs the file up first (mode 0600,
dated, under trader's data/env-backups/), changes only those lines, and
replaces the file atomically at mode 0600. The trading daemon reads none of
these keys, so a save changes nothing live.

A saved value never leaves this module: status() answers set / not set, when
it was set, and for the contact a masked hint (r…@gmail.com). Refusals name
what was wrong, never the value. Nothing here logs.

The dashboard (visualizer.py) calls this directly, only for the owner -- the
Tailscale identity, the cross-site checks and dashowner.verify, which a
process on the mini (an agent in a Silkworm turn) cannot pass. The bot never
sees a value.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import secrets
import threading
import time
from pathlib import Path

#: The one prefix the SEC contact goes out under; the owner types only the email.
EDGAR_PREFIX = "TraderJoe research "

#: Every key this module may write. A save of any other is refused.
ALLOWED_KEYS = frozenset({"EDGAR_USER_AGENT", "LLM_BACKEND", "CLAUDE_CODE_OAUTH_TOKEN"})

#: The card's fields, and the keys each one owns.
FIELDS = {
    "edgar": ("EDGAR_USER_AGENT",),
    "claude": ("CLAUDE_CODE_OAUTH_TOKEN", "LLM_BACKEND"),
}

#: Where backups go, inside trader's (gitignored) data/ -- the same folder the
#: operator's trader-env-set op backs up into.
BACKUPS = "data/env-backups"
#: When each field was last saved from the card (never its value).
SAVED = "settings-saved.json"

_EMAIL = re.compile(r"[A-Za-z0-9._%+-]{1,64}@(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,24}")
#: A long-lived token from `claude setup-token` (sk-ant-oat01-...).
_TOKEN = re.compile(r"sk-ant-[A-Za-z0-9_-]{16,500}")
#: What any written value may hold: printable ASCII, nothing a .env reader or
#: a shell would read as quoting, escaping or expansion.
_SAFE_VALUE = re.compile(r"[A-Za-z0-9 ._%+@:/=-]{1,600}")


#: One save at a time: the dashboard serves each request on its own thread,
#: and two saves reading the same old file would undo each other.
_LOCK = threading.Lock()


class Refused(Exception):
    """A save that did not happen. Its message never holds the value."""


def valid_email(text: str) -> bool:
    return isinstance(text, str) and len(text) <= 254 and _EMAIL.fullmatch(text) is not None


def valid_token(text: str) -> bool:
    return isinstance(text, str) and _TOKEN.fullmatch(text) is not None


def mask_email(text: str) -> str:
    """r…@gmail.com: the first letter and the domain, nothing between."""
    m = _EMAIL.search(text or "")
    if not m:
        return ""
    local, _, domain = m.group(0).partition("@")
    return f"{local[:1]}…@{domain}"


def updates_for(field: str, value) -> dict:
    """The .env lines a save of `field` writes, or Refused (naming the
    field's rule, never the value)."""
    value = value.strip() if isinstance(value, str) else ""
    if field == "edgar":
        if not valid_email(value):
            raise Refused("that doesn't look like an email address (name@example.com)")
        return {"EDGAR_USER_AGENT": EDGAR_PREFIX + value}
    if field == "claude":
        if not valid_token(value):
            raise Refused("that doesn't look like a token from `claude setup-token` "
                          "(it starts sk-ant-)")
        return {"LLM_BACKEND": "headless", "CLAUDE_CODE_OAUTH_TOKEN": value}
    raise Refused(f"unknown setting {str(field)[:40]!r}")


def _read_lines(env_path: Path) -> tuple:
    """(raw bytes, lines each keeping its \\n) -- or Refused."""
    if env_path.is_symlink() or not env_path.is_file():
        raise Refused(f"{env_path} is not a plain file")
    raw = env_path.read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise Refused(".env is not UTF-8; fix it by hand") from None
    # Lines end at \n and only there, as dotenv reads them (see ops.env_set).
    odd = set("\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029\ufeff\x00") & set(text)
    if odd or re.search(r"\r(?!\n)", text):
        raise Refused(".env holds line breaks other than \\n (or a BOM); fix it by hand")
    lines = re.split(r"(?<=\n)", text)
    if lines and lines[-1] == "":
        lines.pop()
    return raw, lines


def _pattern(key: str):
    return re.compile(r"^(\s*(?:export\s+)?)" + re.escape(key) + r"\s*=(.*?)(\r?\n)?$")


def _line(key: str, value: str) -> str:
    return f'{key}="{value}"' if " " in value else f"{key}={value}"


def _free(path: Path) -> Path:
    cand, n = path, 0
    while cand.exists() or cand.is_symlink():
        n += 1
        cand = path.with_name(f"{path.stem}-{n}{path.suffix}")
    return cand


def write_keys(trader_cwd, updates: dict, clock=time.time) -> Path:
    with _LOCK:
        return _write_keys(trader_cwd, updates, clock)


def _write_keys(trader_cwd, updates: dict, clock=time.time) -> Path:
    """(Under _LOCK.) Set each key of `updates` in trader's .env, after backing the file up.
    Returns the backup's path. Refused, writing nothing, for any key outside
    ALLOWED_KEYS, any unsafe value, a key set on more than one line, or a
    .env / backup folder that is a symlink."""
    if not updates:
        raise Refused("nothing to save")
    for key, value in updates.items():
        if key not in ALLOWED_KEYS:
            raise Refused(f"{str(key)[:60]!r} is not a setting this card may write")
        if not isinstance(value, str) or not _SAFE_VALUE.fullmatch(value):
            raise Refused(f"the value for {key} holds characters .env can't take safely")
    root = Path(trader_cwd)
    env = root / ".env"
    raw, lines = _read_lines(env)
    data = root / "data"
    if not data.is_dir():
        raise Refused(f"trader has no data/ in {root} to back .env up into")
    backups = data / "env-backups"
    if backups.is_symlink():
        raise Refused(f"{root}/{BACKUPS} is a symlink; refusing to write through it")
    for key in updates:
        hits = [i for i, ln in enumerate(lines) if _pattern(key).match(ln)]
        if len(hits) > 1:
            raise Refused(f"{key} is set on {len(hits)} lines of .env; fix that by hand")
    # The backup first: a copy of the file as it was, readable by no one else.
    backups.mkdir(parents=True, exist_ok=True)
    os.chmod(backups, 0o700)
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(clock()))
    backup = _free(backups / f"env.{stamp}.bak")
    fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(raw)
    os.chmod(backup, 0o600)
    for key, value in updates.items():
        pat = _pattern(key)
        hit = next((i for i, ln in enumerate(lines) if pat.match(ln)), None)
        if hit is not None:
            m = pat.match(lines[hit])
            lines[hit] = f"{m.group(1)}{_line(key, value)}{m.group(3) or ''}"
        else:
            if lines and not lines[-1].endswith("\n"):
                lines[-1] += "\n"
            lines.append(_line(key, value) + "\n")
    tmp = env.with_name(f".env.settings-{os.getpid()}-{secrets.token_hex(4)}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write("".join(lines).encode("utf-8"))
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, env)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    return backup


def _values(env: Path) -> dict:
    """The allowed keys' values, read the way dotenv reads them. Stays here."""
    out = {}
    try:
        lines = env.read_text().split("\n")
    except (OSError, UnicodeDecodeError):
        return out
    for line in lines:
        line = line.strip()
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, sep, rest = line.partition("=")
        key = key.strip()
        if sep and key in ALLOWED_KEYS:
            rest = rest.strip()
            if rest[:1] in "\"'" and rest[:1] and rest.find(rest[0], 1) > 0:
                rest = rest[1:rest.find(rest[0], 1)]
            else:
                rest = rest.split(" #", 1)[0].strip()
            out[key] = rest
    return out


def _saved(trader_cwd) -> dict:
    p = Path(trader_cwd) / BACKUPS / SAVED
    try:
        d = json.loads(p.read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def record_saved(trader_cwd, field: str, clock=time.time) -> None:
    """Note when `field` was saved -- the time only."""
    if field not in FIELDS:
        return
    d = _saved(trader_cwd)
    d[field] = time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(clock()))
    p = Path(trader_cwd) / BACKUPS / SAVED
    if p.is_symlink():
        return
    tmp = p.with_name(f".{SAVED}.{os.getpid()}")
    with contextlib.suppress(OSError):
        tmp.write_text(json.dumps(d))
        os.replace(tmp, p)


def save(trader_cwd, field: str, value, clock=time.time) -> dict:
    """The card's Save: {"ok": True, "status": ...} or {"ok": False, "error"}.
    Neither ever holds the value."""
    try:
        backup = write_keys(trader_cwd, updates_for(field, value), clock)
    except Refused as e:
        return {"ok": False, "error": str(e)}
    except OSError as e:
        # strerror and the file's name; an OSError carries no written text.
        return {"ok": False, "error": f"couldn't save: {e.strerror or type(e).__name__}"}
    record_saved(trader_cwd, field, clock)
    return {"ok": True, "backup": backup.name, "status": status(trader_cwd)}


def status(trader_cwd, hint: bool = True) -> dict:
    """What the card shows: per field set / not set, when, and the masked
    contact (only with `hint`: the dashboard gives it to the owner alone).
    Never a value."""
    if not trader_cwd:
        return {"ok": False, "error": "no trader project in projects.json"}
    root = Path(trader_cwd)
    env = root / ".env"
    vals = _values(env)
    saved = _saved(root)
    ua = vals.get("EDGAR_USER_AGENT", "")
    token = vals.get("CLAUDE_CODE_OAUTH_TOKEN", "")
    try:
        mode = oct(env.stat().st_mode & 0o777)[2:]
    except OSError:
        mode = None
    return {
        "ok": True,
        "env": env.is_file(),
        "env_private": mode == "600",
        "edgar": {"set": bool(ua), "at": saved.get("edgar"),
                  "hint": mask_email(ua) if ua and hint else "",
                  # Set by hand to something with no email in it: SEC refuses that.
                  "contact": bool(ua) and bool(_EMAIL.search(ua))},
        "claude": {"set": bool(token), "at": saved.get("claude"),
                   "headless": vals.get("LLM_BACKEND", "") == "headless"},
    }


#: The one-off refresh the card's button queues once a setting is saved. Its
#: words are fixed: no value, and nothing the page sent, ever reaches it.
REFRESH_TITLE = "Trader: refresh 13F holders and company profiles"
REFRESH_GOAL = (
    "One-off data refresh for trader, after the owner saved the SEC contact and/or "
    "Claude login on the dashboard's Trader > Settings card. Run it in the main "
    "trader checkout (the trader project's own folder, not a task worktree: only "
    "it has the .env these jobs read), with that checkout's .venv/bin/python, one "
    "after the other:\n"
    "  1. python -m trader.companies.thirteenf ingest   (SEC 13F holders; needs EDGAR_USER_AGENT)\n"
    "  2. python -m trader.companies.profile             (company profiles; the business "
    "summaries use the Claude login)\n"
    "Both read .env themselves (python-dotenv). Never open, print, grep, copy or "
    "quote .env or any value in it -- not in commands, logs, replies or files; if "
    "a step fails on a credential, say which key and stop. Change no code and no "
    "other file outside trader's data/. Long steps: run them in the background, "
    "report progress every few minutes, and schedule a check rather than holding "
    "the turn. Report per step: exit code, how many companies/filings were "
    "written, and any refusal lines (e.g. www.sec.gov refusing the User-Agent)."
)


def refresh_task() -> dict:
    """The /tasks create payload for the refresh: assistant work on trader,
    queued, its goal fixed above."""
    return {"action": "create", "role": "assistant", "project": "trader",
            "state": "queued", "title": REFRESH_TITLE, "goal": REFRESH_GOAL}
