"""In-app feedback the operator's daily sweep shows under Needs you.

People send feedback from inside an app (Mondays: Account > Send feedback) into
a table nobody looks at. This reads what is new there since the last sweep that
actually posted, so each item is shown once, and a failure to look is said as
one -- never taken for "nothing new".

Where to look is in health.toml, one table per project:

    [feedback.mondays]
    app = "Mondays"                    # what the sweep calls it
    ref = "twqhvixtqgdpwgmljnvm"       # its Supabase project

read as the database owner through the session pooler the project's env file
(~/.supabase/projects/<ref>.env) records, as the app's own Tools/feedback.sh
does. Strictly read-only: one SELECT, inside a read-only transaction that is
rolled back, on a session whose default is read-only too. The operator only
suggests what to do with each item; nothing here or in the sweep files a task,
replies to anyone, or writes to the app's database.

How far each project has been shown (created_at plus id, so two items sent in
the same microsecond are neither lost nor repeated) lives in feedback.json,
saved with jsonstore. It moves only once the sweep's message has posted, so a
sweep that failed to post shows the same items next time.

Standard library only (with envfile and jsonstore), so it can be run on its
own for a read-only look: `python3 feedback.py check --state /tmp/fb.json
[--mark]`.
"""

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tomllib
from datetime import datetime
from pathlib import Path

import envfile
import jsonstore

log = logging.getLogger("silkworm.feedback")

BASE_DIR = Path(__file__).resolve().parent
CONFIG = BASE_DIR / "health.toml"
STATE_NAME = "feedback.json"

#: psql: the build feedback.sh uses, else whatever is on PATH.
PSQL_CANDIDATES = ("/opt/homebrew/opt/postgresql@17/bin/psql",)
#: How long one project's read may take.
TIMEOUT_S = 30
#: At most this many items per project per sweep; the rest wait for the next,
#: in order, since the watermark stops at the last one shown.
MAX_ITEMS = 20
#: What of each item's text the sweep's message shows.
TEXT_MAX = 280
#: What of each item's text the operator reads, to suggest what to do with it.
CONTEXT_TEXT_MAX = 1200

#: The one query. Its parameters are psql variables (:'since', :'after_id',
#: :'lim'), quoted by psql as literals -- nothing is spliced into the text.
SELECT = (
    "select coalesce(json_agg(row_to_json(t) order by t.created_at, t.id), '[]'::json) "
    "from (select f.id::text as id, f.created_at, f.app_version, f.body, "
    "p.display_name as sender "
    "from public.feedback f left join public.profiles p on p.id = f.user_id "
    "where (f.created_at, f.id::text) > (:'since'::timestamptz, :'after_id') "
    "order by f.created_at, f.id::text "
    "limit :'lim'::int) t"
)
#: Everything sent to psql, in order: a read-only transaction around the
#: SELECT, rolled back. tests/test_feedback.py holds this to SELECT only.
STATEMENTS = ("begin transaction read only", SELECT, "rollback")
#: And the session itself defaults to read-only, so even a statement that got
#: past the transaction could not write.
PGOPTIONS = "-c default_transaction_read_only=on -c statement_timeout=20000"

#: The most the "New feedback" block may take of the sweep's one message:
#: room is kept for it there, and items past it wait for the next sweep (the
#: watermark stops at the last one the message shows).
BLOCK_MAX = 1600

#: The operator's suggestions, one line each at the end of its reply:
#: "FEEDBACK F2: reply — why", bulleted or bold or not. Case-sensitive and
#: with its F, so ordinary prose ("Feedback 2. the form…") is never taken.
SUGGESTION = re.compile(r"^[ \t]*(?:[-*•][ \t]+)?[*_`]*FEEDBACK[ \t]+F(\d+)[*_`]*[ \t]*"
                        r"[:.\-–—][*_`]*[ \t]*(.+?)[ \t]*[*_`]*[ \t]*$", re.M)


class Unavailable(Exception):
    """Feedback could not be read: the reason, with no credential in it."""


# --- where to look --------------------------------------------------------------------

def load_config(path=None) -> dict:
    try:
        with open(path or CONFIG, "rb") as f:
            return tomllib.load(f)
    except FileNotFoundError:
        return {}


def sources(config: dict | None = None) -> list[dict]:
    """The projects whose feedback the sweep reads, from health.toml's
    [feedback.<project>] tables, in the order they are written."""
    cfg = load_config() if config is None else config
    out = []
    for project, spec in ((cfg or {}).get("feedback") or {}).items():
        if not isinstance(spec, dict):
            continue
        out.append({"project": project, "app": str(spec.get("app") or project),
                    "kind": str(spec.get("kind") or "supabase"),
                    "ref": str(spec.get("ref") or "")})
    return out


# --- reading it -----------------------------------------------------------------------

def psql_bin() -> str | None:
    for c in PSQL_CANDIDATES:
        if os.access(c, os.X_OK):
            return c
    return shutil.which("psql")


def script() -> str:
    """The text psql runs: STATEMENTS, and nothing else."""
    return "".join(s + ";\n" for s in STATEMENTS)


def _scrub(text: str, known=()) -> str:
    out = str(text or "")
    for v in known:
        if v and len(v) >= 4:
            out = out.replace(v, "[redacted]")
    return out


def fetch_supabase(src: dict, mark: dict | None, *, limit: int = MAX_ITEMS,
                   home: Path | None = None, run=subprocess.run,
                   psql: str | None = None) -> list[dict]:
    """Feedback in `src`'s Supabase project newer than `mark`, oldest first,
    at most `limit`. Raises Unavailable with a reason that holds no secret."""
    ref = src.get("ref") or ""
    if not re.fullmatch(r"[a-z0-9]{10,40}", ref):
        raise Unavailable("no Supabase project ref in health.toml")
    env_file = (home or Path.home()) / ".supabase" / "projects" / f"{ref}.env"
    if not env_file.exists():
        raise Unavailable(f"no credential file for project {ref}")
    host = (envfile.value(env_file, "SUPABASE_DB_HOST") or "").strip()
    user = (envfile.value(env_file, "SUPABASE_DB_USER") or "").strip()
    password = envfile.value(env_file, "SUPABASE_DB_PASSWORD") or ""
    if not (host and user and password):
        raise Unavailable(f"the credential file for {ref} lacks the database host, "
                          "user or password")
    psql = psql or psql_bin()
    if not psql:
        raise Unavailable("psql is not installed")
    mark = mark or {}
    argv = [psql, "-h", host, "-p", "5432", "-U", user, "-d", "postgres",
            "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1",
            "-v", f"since={mark.get('created_at') or '-infinity'}",
            "-v", f"after_id={mark.get('id') or ''}",
            "-v", f"lim={int(limit)}", "-f", "-"]
    env = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
    env.update(PGPASSWORD=password, PGOPTIONS=PGOPTIONS, PGCONNECT_TIMEOUT="10",
               PGAPPNAME="silkworm-feedback")
    known = (password,)
    try:
        r = run(argv, input=script(), capture_output=True, text=True,
                timeout=TIMEOUT_S, env=env)
    except subprocess.TimeoutExpired:
        raise Unavailable(f"the database did not answer within {TIMEOUT_S}s") from None
    except OSError as e:
        raise Unavailable(_scrub(f"psql could not run: {e}", known)) from None
    if r.returncode != 0:
        why = next((ln.strip() for ln in (r.stderr or "").splitlines() if ln.strip()),
                   f"psql exited {r.returncode}")
        raise Unavailable(_scrub(why, known)[:300])
    out = (r.stdout or "").strip()
    try:
        rows = json.loads(out.splitlines()[-1] if out else "[]")
    except (ValueError, IndexError):
        raise Unavailable("the database's answer could not be read") from None
    if not isinstance(rows, list):
        raise Unavailable("the database's answer was not a list")
    items = []
    for row in rows:
        if not isinstance(row, dict) or not row.get("id") or not row.get("created_at"):
            continue
        items.append({"id": str(row["id"]), "created_at": str(row["created_at"]),
                      "sender": str(row.get("sender") or "").strip() or "(no name)",
                      "app_version": str(row.get("app_version") or "").strip(),
                      "body": str(row.get("body") or "")})
    return items


FETCHERS = {"supabase": fetch_supabase}


def check(srcs, state: "Watermarks", fetchers=None, limit: int = MAX_ITEMS) -> list[dict]:
    """What is new in each source since its watermark. One result per source:
    {"project", "app", "items", "more", "error"} -- `error` set (and items
    empty) when it could not be read, never an empty list standing in for
    "could not look"."""
    fetchers = FETCHERS if fetchers is None else fetchers
    out = []
    for src in srcs:
        res = {"project": src["project"], "app": src.get("app") or src["project"],
               "items": [], "more": False, "error": None}
        fetch = fetchers.get(src.get("kind") or "supabase")
        try:
            if fetch is None:
                raise Unavailable(f"no reader for kind {src.get('kind')!r}")
            got = fetch(src, state.mark(src["project"]), limit=limit + 1)
            res["items"], res["more"] = got[:limit], len(got) > limit
        except Unavailable as e:
            res["error"] = str(e) or "unknown error"
        except Exception as e:                        # a bug, still said as a failure
            log.exception("feedback: reading %s failed", src["project"])
            res["error"] = f"{type(e).__name__}"
        out.append(res)
    return out


# --- how far each project has been shown -------------------------------------------------

class Watermarks:
    """feedback.json: per project, the last item a posted sweep showed."""

    def __init__(self, path: Path):
        self.path = Path(path)

    def _load(self) -> dict:
        data = jsonstore.load(self.path, default={}, strict=False)
        return data if isinstance(data, dict) else {}

    def mark(self, project: str) -> dict | None:
        got = self._load().get(project)
        return got if isinstance(got, dict) and got.get("created_at") else None

    def advance(self, results, now: float | None = None) -> list[str]:
        """Move each project that showed items to the last one shown. The
        projects it moved."""
        data, moved = self._load(), []
        for res in results or ():
            items = res.get("items") or []
            if res.get("error") or not items:
                continue
            last = items[-1]
            data[res["project"]] = {"created_at": last["created_at"], "id": last["id"],
                                    "at": datetime.fromtimestamp(now).isoformat(
                                        timespec="seconds") if now else
                                    datetime.now().isoformat(timespec="seconds")}
            moved.append(res["project"])
        if moved:
            jsonstore.save(self.path, data)
        return moved


# --- what the sweep says ----------------------------------------------------------------

def numbered(results) -> list[tuple[str, dict, dict]]:
    """Every new item, numbered F1, F2… across projects, in the order shown."""
    out = []
    for res in results or ():
        for item in res.get("items") or ():
            out.append((f"F{len(out) + 1}", res, item))
    return out


def _when(ts: str) -> str:
    try:
        d = datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone()
        return f"{d:%b} {d.day} {d:%H:%M}"
    except (ValueError, TypeError):
        return str(ts)[:16]


def _one_line(text: str, n: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= n else text[:n - 1].rstrip() + "…"


def wanted(results) -> bool:
    """Whether the sweep has anything to say about feedback: new items, or a
    project it could not read. Nothing new anywhere is silence."""
    return any(r.get("items") or r.get("error") for r in results or ())


def context(results) -> str:
    """What the operator is told in a sweep turn: the new items in full (to
    suggest from), the projects that could not be read, and the rules. ""
    when there is nothing to say."""
    if not wanted(results):
        return ""
    lines = ["## New in-app feedback (since the last sweep that posted)"]
    for label, res, item in numbered(results):
        ver = f", app {item['app_version']}" if item["app_version"] else ""
        lines.append(f"{label}. {res['app']} — {item['sender']}{ver}, "
                     f"{_when(item['created_at'])}:\n"
                     f"   {_one_line(item['body'], CONTEXT_TEXT_MAX)}")
    for res in results:
        if res.get("more"):
            lines.append(f"(more new {res['app']} feedback than this; the rest shows "
                         "next sweep)")
        if res.get("error"):
            lines.append(f"Couldn't check {res['app']} feedback: {res['error']}")
    if numbered(results):
        lines.append(
            "Silkworm lists these under your Needs you itself, sender and text "
            "included, so do not repeat them. Give your suggested next step for "
            "each as the very last lines of your reply, one per item, exactly:\n"
            "FEEDBACK F<n>: <reply | add to next release | bigger idea to discuss> "
            "— <one short line why>\n"
            "Suggestions only: never file a task, reply to the sender, or write "
            "to the app's database about feedback -- the user decides.")
    else:
        lines.append("Silkworm says this under Needs you itself; do not repeat it.")
    return "\n".join(lines)


def split_suggestions(reply: str, labels=None) -> tuple[str, dict]:
    """The operator's reply without its FEEDBACK lines, and those lines'
    suggestions by label ("F1": "..."). With `labels` (the items this sweep
    shows), only those are taken -- and with none, the reply is left whole."""
    reply = reply or ""
    if labels is not None and not labels:
        return reply.strip(), {}
    want = None if labels is None else set(labels)
    got = {}

    def take(m):
        label = f"F{int(m.group(1))}"
        if want is not None and label not in want:
            return m.group(0)
        got[label] = m.group(2).strip()
        return ""
    rest = SUGGESTION.sub(take, reply)
    rest = re.sub(r"\n{3,}", "\n\n", rest).strip()
    return rest, got


# --- device names, for the sweep block only -----------------------------------------------

#: Apple machine identifiers to marketing names, iPhone 12 through the iPhone
#: 17 family. Source: Adam Wolf's Apple device identifier list,
#: https://gist.github.com/adamawolf/3048717 (checked 2026-12-10, last active
#: 2026-12-08), with Apple's own "mini" casing. iPhone19,x is left out: only
#: conflicting reader comments name it so far, so those codes show raw.
IPHONE_NAMES = {
    "iPhone13,1": "iPhone 12 mini", "iPhone13,2": "iPhone 12",
    "iPhone13,3": "iPhone 12 Pro", "iPhone13,4": "iPhone 12 Pro Max",
    "iPhone14,2": "iPhone 13 Pro", "iPhone14,3": "iPhone 13 Pro Max",
    "iPhone14,4": "iPhone 13 mini", "iPhone14,5": "iPhone 13",
    "iPhone14,6": "iPhone SE (3rd generation)",
    "iPhone14,7": "iPhone 14", "iPhone14,8": "iPhone 14 Plus",
    "iPhone15,2": "iPhone 14 Pro", "iPhone15,3": "iPhone 14 Pro Max",
    "iPhone15,4": "iPhone 15", "iPhone15,5": "iPhone 15 Plus",
    "iPhone16,1": "iPhone 15 Pro", "iPhone16,2": "iPhone 15 Pro Max",
    "iPhone17,1": "iPhone 16 Pro", "iPhone17,2": "iPhone 16 Pro Max",
    "iPhone17,3": "iPhone 16", "iPhone17,4": "iPhone 16 Plus",
    "iPhone17,5": "iPhone 16e",
    "iPhone18,1": "iPhone 17 Pro", "iPhone18,2": "iPhone 17 Pro Max",
    "iPhone18,3": "iPhone 17", "iPhone18,4": "iPhone Air",
    "iPhone18,5": "iPhone 17e",
}
_IPHONE_CODE = re.compile(r"iPhone\d+,\d+")
_SEP = " · "


def readable_version(app_version) -> str:
    """The app's version string with an iPhone machine identifier shown as its
    name, the raw code kept in brackets ("iPhone 17 Pro Max [iPhone18,2]");
    an unknown code stays as it is. Anything else -- Android, or a string
    not in the app's "<version> · <device> · <OS>" shape -- passes through."""
    if not isinstance(app_version, str):
        return ""
    parts = app_version.split(_SEP)
    for i, part in enumerate(parts):
        code = part.strip()
        if _IPHONE_CODE.fullmatch(code) and code in IPHONE_NAMES:
            parts[i] = f"{IPHONE_NAMES[code]} [{code}]"
    return _SEP.join(parts)


def platform(app_version) -> str:
    """"iPhone" or "Android" as the version string says, else ""."""
    if not isinstance(app_version, str):
        return ""
    parts = [p.strip() for p in app_version.split(_SEP)]
    if any(_IPHONE_CODE.fullmatch(p) or p.startswith("iOS ") for p in parts):
        return "iPhone"
    if any(p.startswith("Android") for p in parts):
        return "Android"
    return ""


def render(results, suggestions: dict | None = None,
           limit: int = BLOCK_MAX) -> tuple[str, list]:
    """The "New feedback" block under Needs you, within `limit` chars, and
    the results cut to what it actually shows -- what the watermark may move
    past once it has posted. ("", results) when there is nothing new and
    nothing failed.

    Items go in order until the next would not fit; the rest are said to
    wait for the next sweep. Failures are always said."""
    if not wanted(results):
        return "", list(results or ())
    suggestions = suggestions or {}
    tail = []
    for res in results:
        if res.get("error"):
            tail.append(f"Couldn't check {res['app']} feedback: "
                        f"{_one_line(res['error'], 200)}")
    def note(res):
        return f"(more new {res['app']} feedback waits for the next sweep)"
    # Each project that has anything new may end up with its own "waits" note,
    # so room for every one of them is set aside before any item goes in.
    notes = sum(len(note(r)) + 1 for r in results
                if r.get("items") or r.get("more"))
    lines = ["*New feedback:*"]
    used = len(lines[0]) + sum(len(t) + 1 for t in tail) + notes
    shown = {id(r): [] for r in results}
    cut = False
    for label, res, item in numbered(results):
        tag = platform(item["app_version"])
        ver = readable_version(item["app_version"])
        ver = f" · {tag} · {ver}" if tag else (f" {ver}" if ver else "")
        say = suggestions.get(label) or "(no suggestion given)"
        line = (f"{label}. {item['sender']} · {res['app']}{ver} · "
                f"{_when(item['created_at'])} — "
                f"“{_one_line(item['body'], TEXT_MAX)}” → {_one_line(say, 200)}")
        if cut or used + len(line) + 1 > limit:
            cut = True
            continue
        lines.append(line)
        used += len(line) + 1
        shown[id(res)].append(item)
    out = []
    for res in results:
        items = shown[id(res)]
        more = bool(res.get("more")) or len(items) < len(res.get("items") or ())
        out.append({**res, "items": items, "more": more})
        if more:
            lines.append(note(res))
    return "\n".join(lines + tail)[:max(limit, 200)], out


def block(results, suggestions: dict | None = None, limit: int = BLOCK_MAX) -> str:
    """render()'s text alone."""
    return render(results, suggestions, limit)[0]


# --- run on its own -----------------------------------------------------------------------

def main(argv=None) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="feedback.py",
                                 description="Read-only look at new in-app feedback.")
    ap.add_argument("command", choices=["check"])
    ap.add_argument("--state", required=True,
                    help="watermark file to read (and with --mark, advance)")
    ap.add_argument("--mark", action="store_true",
                    help="advance the watermark past what was shown, as a posted sweep does")
    a = ap.parse_args(argv)
    state = Watermarks(Path(a.state))
    results = check(sources(), state)
    text = block(results)
    print(text or "(no new feedback)")
    if a.mark:
        moved = state.advance(results)
        print(f"(watermark moved for: {', '.join(moved) or 'none'})")
    return 1 if any(r.get("error") for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
