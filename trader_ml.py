"""The Trader view's ML console: trader's scripts/ml_console.py, run from the dashboard.

Trader owns the engine and the honesty rules (trader docs/ml_console.md); this
module only runs its JSON CLI with arguments it has checked, caches the reads
for a moment, and keeps the owner's named presets. Every command prints one
JSON document; exit 0 is an answer, exit 2 a refused request ({"ok": false,
"errors": [...]}) that is handed on as it is.

Nothing here builds a shell command: argv is a list, each element chosen from a
fixed set or matched against a pattern (a job id, a strategy name), a run spec
goes in on stdin as JSON this module serialised, and the one piece of free text
(an unseal's reason) is one argv element, length-capped and stripped of
control characters. There is no route to the worker, `_run`, `--root` or
`ledger --verify` rewriting anything: the commands below are the whole API.

Stdlib only: the dashboard's interpreter is not trader's venv.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from pathlib import Path

import jsonstore

CLI = "scripts/ml_console.py"
#: A job id as the CLI makes them (j + UTC stamp + hex), with room to change.
JOB_RE = re.compile(r"j[0-9A-Za-z]{6,48}")
#: A strategy name; a strategy key is one or more joined by '+'.
STRAT_RE = re.compile(r"[a-z][a-z0-9_]{0,31}")
KEY_RE = re.compile(r"[a-z][a-z0-9_]{0,31}(\+[a-z][a-z0-9_]{0,31}){0,7}")
PRESET_RE = re.compile(r"[\w .,+()'-]{1,60}")
MAX_PRESETS = 60
MAX_SPEC_BYTES = 32 * 1024
MAX_REASON = 500
#: Seconds a command may take. submit only validates, seals and queues (the
#: work runs in trader's detached worker); a result can be a few MB.
TIMEOUTS = {"describe": 60, "list": 30, "status": 30, "result": 60, "curves": 90,
            "trials": 30, "ledger": 60, "validate": 60, "submit": 90, "cancel": 30,
            "unseal": 60, "promote": 90}
#: How long a read is served before the CLI runs again. A running job's
#: status is polled every few seconds, so its TTL is shorter than the poll.
TTL = {"describe": 300, "list": 2, "status": 2, "result": 15, "curves": 300,
       "trials": 10, "ledger": 15}
#: How long a FAILED read is served before it is tried again: briefly, so a
#: cold start or a passing error doesn't stick for a read's whole TTL.
FAIL_TTL = 5
#: The most points a curve is sent with (the chart is ~1,400 px at most).
CURVE_POINTS = 700

_lock = threading.Lock()
_cache: dict = {}
_presets_lock = threading.Lock()


#: trader's research venv (scikit-learn): the CLI refuses a gbt spec at
#: validate / submit unless it runs under it (docs/ml_console.md).
RESEARCH_PY = Path.home() / "venvs" / "trader-ml" / "bin" / "python"


def python_for(root: Path) -> Path:
    """The interpreter the CLI runs under: the research venv when it is there
    (so gbt validates), else trader's repo venv (lr only)."""
    return RESEARCH_PY if RESEARCH_PY.exists() else root / ".venv" / "bin" / "python3"


def _clean_text(s, limit: int) -> str:
    s = "".join(ch for ch in str(s or "") if ch == " " or (ch.isprintable() and ch not in "\r\n\t"))
    return s.strip()[:limit]


def check_argv(args: list) -> str:
    """Why this argv may not run, or "" if it may. The one gate every call
    passes; tests hold it to the API's exact shapes."""
    if not args or not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        return "not a command"
    cmd, rest = args[0], args[1:]
    if cmd in ("describe", "list", "ledger", "worker"):
        return "" if not rest else f"{cmd} takes no argument"
    if cmd in ("validate", "submit"):
        return "" if rest == ["-"] else f"{cmd} reads its spec from stdin only"
    if cmd in ("status", "result", "curves", "cancel"):
        return "" if len(rest) == 1 and JOB_RE.fullmatch(rest[0]) else "not a job id"
    if cmd == "trials":
        return "" if len(rest) == 1 and KEY_RE.fullmatch(rest[0]) else "not a strategy key"
    if cmd == "promote":
        if len(rest) in (1, 2) and JOB_RE.fullmatch(rest[0]) and rest[1:] in ([], ["--file"]):
            return ""
        return "not a job id"
    if cmd == "unseal":
        # The reason as one --reason=<text> element: a reason starting with
        # "-" can't then be read by argparse as an option of its own.
        reason = rest[1][len("--reason="):] if len(rest) == 2 and rest[1].startswith("--reason=") else ""
        if STRAT_RE.fullmatch(rest[0] if rest else "") and reason and reason == _clean_text(reason, MAX_REASON):
            return ""
        return "unseal needs a strategy and a reason"
    return f"{cmd!r} is not a console command"


def run_cli(cwd: str, args: list, stdin: str | None = None, timeout: float | None = None) -> tuple:
    """Run the CLI once: (document, "") or (None, why not). A refused request
    (exit 2, or ledger's exit 1) comes back as the document it printed."""
    why = check_argv(args)
    if why:
        return None, why
    if not cwd:
        return None, "no 'trader' project with a folder in projects.json"
    root = Path(cwd)
    if not (root / CLI).is_file():
        return None, f"{CLI} is not in {cwd} yet"
    py = python_for(root)
    if not py.exists():
        return None, f"no {RESEARCH_PY} and no .venv/bin/python3 in {cwd}"
    env = dict(os.environ, PYTHONPATH=str(root))
    env.pop("ML_CONSOLE_ROOT", None)        # the console's own data, never a stray override
    timeout = timeout or TIMEOUTS.get(args[0], 60)
    try:
        # Its own process group, killed whole on a timeout. submit's worker
        # starts in a session of its own (trader jobs.ensure_worker), so it
        # outlives this request and this kill.
        p = subprocess.Popen([str(py), CLI, *args], cwd=str(root), env=env,
                             stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                             errors="replace", start_new_session=True)
    except OSError as e:
        return None, f"could not run {CLI}: {e}"
    try:
        out, err = p.communicate(input=stdin, timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, 9)
        except OSError:
            p.kill()
        try:
            p.communicate(timeout=5)
        except Exception:
            pass
        return None, f"{CLI} {args[0]} timed out after {timeout:g}s"
    try:
        doc = json.loads(out)
    except ValueError:
        tail = (err or "").strip().splitlines()
        return None, (f"{CLI} {args[0]} exited {p.returncode} without JSON"
                      + (f": {tail[-1][:200]}" if tail else ""))
    if not isinstance(doc, dict):
        return None, f"{CLI} {args[0]} printed something other than an object"
    if p.returncode not in (0, 1, 2):
        return None, f"{CLI} {args[0]} exited {p.returncode}"
    return doc, ""


def _cached(cwd: str, args: list, clock, run) -> dict:
    """A read, served from the cache inside its TTL. A failure is cached too
    (briefly), with the last good answer beside it."""
    key = (cwd, tuple(args))
    with _lock:
        hit = _cache.get(key)
        now = clock()
        ttl = TTL.get(args[0], 5) if hit and hit["answer"].get("ok") else FAIL_TTL
        if hit and 0 <= now - hit["at"] < ttl:
            return hit["answer"]
    doc, why = run(cwd, args)
    with _lock:
        prev = _cache.get(key) or {}
        if doc is not None:
            answer = {"ok": doc.get("ok", True) is not False, "doc": doc, "fetched_at": now}
            if not answer["ok"]:
                answer["error"] = "; ".join(str(e) for e in doc.get("errors") or []) or "refused"
            good = doc if answer["ok"] else prev.get("good")
        else:
            answer = {"ok": False, "error": why, "fetched_at": now,
                      "last_good": prev.get("good"), "last_good_at": prev.get("good_at")}
            good = prev.get("good")
        _cache[key] = {"at": now, "answer": answer, "good": good,
                       "good_at": now if doc is not None and answer["ok"] else prev.get("good_at")}
        return answer


def forget(*cmds: str) -> None:
    """Drop cached reads of these commands (after a write that changes them)."""
    with _lock:
        for k in [k for k in _cache if k[1] and k[1][0] in cmds]:
            del _cache[k]


def _drawdown(vals: list) -> list:
    out, peak = [], None
    for v in vals:
        if isinstance(v, (int, float)) and v == v and v > 0:
            peak = v if peak is None else max(peak, v)
            out.append(v / peak - 1)
        else:
            out.append(None)
    return out


def thin_curves(doc: dict, points: int = CURVE_POINTS) -> dict:
    """The curves, at most `points` per series: growth keeps each bucket's last
    value, drawdown (computed here at full resolution, from each series' own
    running peak) keeps each bucket's deepest, so no trough is lost."""
    dates = doc.get("dates") if isinstance(doc.get("dates"), list) else []
    n = len(dates)
    names = [k for k in ("tuned", "untuned", "spy") if isinstance(doc.get(k), list)]
    per = doc.get("per_strategy") if isinstance(doc.get("per_strategy"), dict) else {}
    series = {k: doc[k] for k in names}
    for s, v in per.items():
        if isinstance(v, dict):
            for k in ("tuned", "untuned"):
                if isinstance(v.get(k), list):
                    series[f"{s}.{k}"] = v[k]
        elif isinstance(v, list):
            series[f"{s}.tuned"] = v
    series = {k: v for k, v in series.items() if len(v) == n}
    dd = {k: _drawdown(v) for k, v in series.items()}
    step = max(1, -(-n // points)) if n else 1
    idx = [min(i + step, n) - 1 for i in range(0, n, step)]
    starts = list(range(0, n, step))

    def last(v):
        return [v[i] if isinstance(v[i], (int, float)) else None for i in idx]

    def deepest(v):
        out = []
        for a, b in zip(starts, idx):
            xs = [x for x in v[a:b + 1] if isinstance(x, (int, float))]
            out.append(min(xs) if xs else None)
        return out

    out = {"dates": [dates[i] for i in idx], "growth": {}, "drawdown": {},
           "points": len(idx), "of": n, "step": step,
           "note": (f"{n} sessions drawn as {len(idx)} points: growth at each point's last session, "
                    "drawdown the deepest in it (from each line's own running peak)") if step > 1 else ""}
    for k, v in series.items():
        # SPY is re-based to $1 at the first day, as the book curves start at 1.
        base = next((x for x in v if isinstance(x, (int, float)) and x > 0), None)
        g = last(v)
        if k == "spy" and base:
            g = [x / base if x is not None else None for x in g]
        out["growth"][k] = g
        out["drawdown"][k] = deepest(dd[k])
    return out


# --- presets -------------------------------------------------------------------

def _preset_path(base: Path) -> Path:
    return Path(base) / "ml_presets.json"


def presets(base: Path) -> dict:
    with _presets_lock:
        data = jsonstore.load(_preset_path(base), default={}, repair=False) or {}
    items = data.get("presets") if isinstance(data, dict) else None
    items = items if isinstance(items, dict) else {}
    return {"ok": True, "presets": [{"name": k, "spec": v.get("spec"), "saved_at": v.get("saved_at")}
                                    for k, v in sorted(items.items()) if isinstance(v, dict)]}


def save_preset(base: Path, name, spec, clock=time.time) -> dict:
    name = _clean_text(name, 200)
    if not PRESET_RE.fullmatch(name or ""):
        return {"ok": False, "error": "a preset name: letters, digits, spaces and . , + ( ) ' - (60 at most)"}
    if not isinstance(spec, dict):
        return {"ok": False, "error": "a preset is a run spec (an object)"}
    if len(json.dumps(spec)) > MAX_SPEC_BYTES:
        return {"ok": False, "error": "that spec is too big to keep"}
    with _presets_lock:
        p = _preset_path(base)
        data = jsonstore.load(p, default={}, repair=False) or {}
        items = data.get("presets") if isinstance(data, dict) and isinstance(data.get("presets"), dict) else {}
        if name not in items and len(items) >= MAX_PRESETS:
            return {"ok": False, "error": f"at most {MAX_PRESETS} presets: delete one first"}
        items[name] = {"spec": spec, "saved_at": clock()}
        jsonstore.save(p, {"v": 1, "presets": items})
    return presets(base)


def delete_preset(base: Path, name) -> dict:
    name = _clean_text(name, 60)
    with _presets_lock:
        p = _preset_path(base)
        data = jsonstore.load(p, default={}, repair=False) or {}
        items = data.get("presets") if isinstance(data, dict) and isinstance(data.get("presets"), dict) else {}
        if name not in items:
            return {"ok": False, "error": "no preset by that name"}
        del items[name]
        jsonstore.save(p, {"v": 1, "presets": items})
    return presets(base)


# --- the route's actions -----------------------------------------------------------

#: Actions that change something: the dashboard asks for the owner before these
#: when a request came through serve. OWNER_ONLY ones refuse loopback too.
WRITES = frozenset({"submit", "cancel", "unseal", "promote", "preset_save", "preset_delete", "worker"})
OWNER_ONLY = frozenset({"unseal", "promote"})
READS = frozenset({"describe", "list", "status", "result", "curves", "trials", "ledger",
                   "validate", "promote_preview", "presets", "overview"})


def _job(payload) -> str:
    j = str((payload or {}).get("job") or "")
    return j if JOB_RE.fullmatch(j) else ""


def _spec_json(payload) -> tuple:
    spec = (payload or {}).get("spec")
    if not isinstance(spec, dict):
        return None, "a run spec (an object) is needed"
    try:
        text = json.dumps(spec, allow_nan=False)
    except ValueError:
        return None, "a spec can't hold NaN or infinity"
    if len(text) > MAX_SPEC_BYTES:
        return None, "that spec is too big"
    return text, ""


def _answer(doc, why) -> dict:
    if doc is None:
        return {"ok": False, "error": why}
    if doc.get("ok") is False:
        errs = doc.get("errors") if isinstance(doc.get("errors"), list) else []
        return {"ok": False, "error": "; ".join(str(e) for e in errs) or "refused", "errors": errs, "doc": doc}
    return {"ok": True, "doc": doc}


def handle(action: str, payload: dict, cwd: str, base: Path, clock=time.time, run=None) -> dict:
    """One POST /api/trader/ml. The caller has already settled who may ask
    (WRITES, OWNER_ONLY); this checks the arguments and runs the CLI."""
    run = run or run_cli
    payload = payload if isinstance(payload, dict) else {}
    if action in ("describe", "list", "ledger"):
        return _cached(cwd, [action], clock, run)
    if action == "worker":
        # Start trader's worker for jobs left queued (after a reboot): no
        # trial, nothing submitted.
        got = _answer(*run(cwd, ["worker"]))
        forget("list", "status")
        return got
    if action == "overview":
        # The tab's one poll: the job list and, for each unfinished job, its
        # status (progress, why it waits).
        lst = _cached(cwd, ["list"], clock, run)
        live = {}
        if lst.get("ok"):
            for j in (lst["doc"].get("jobs") or [])[-50:]:
                if isinstance(j, dict) and j.get("state") in ("queued", "running", "paused") \
                        and JOB_RE.fullmatch(str(j.get("job_id") or "")):
                    live[j["job_id"]] = _cached(cwd, ["status", j["job_id"]], clock, run)
        return dict(lst, status=live)
    if action in ("status", "result", "curves"):
        job = _job(payload)
        if not job:
            return {"ok": False, "error": "not a job id"}
        got = _cached(cwd, [action, job], clock, run)
        doc = got.get("doc") if got.get("ok") else None
        # A run not done yet has no result (trader answers state + result:
        # null) and no curves ({}). Never cached, so the finished ones are
        # read the moment they exist.
        if (action == "result" and doc is not None and doc.get("state") != "done") or \
                (action == "curves" and doc is not None and not doc.get("dates")):
            with _lock:
                _cache.pop((cwd, (action, job)), None)
            state = str(doc.get("state") or "not finished")
            return {"ok": False, "pending": True, "state": state,
                    "error": f"no {action} yet: the run is {state}" + (f" ({doc['error']})" if doc.get("error") else "")}
        if action == "curves" and got.get("ok"):
            got = dict(got, doc=thin_curves(got["doc"]))
        return got
    if action == "trials":
        key = str(payload.get("key") or "")
        if not KEY_RE.fullmatch(key):
            return {"ok": False, "error": "not a strategy key"}
        return _cached(cwd, ["trials", key], clock, run)
    if action in ("validate", "submit"):
        text, why = _spec_json(payload)
        if text is None:
            return {"ok": False, "error": why}
        got = _answer(*run(cwd, [action, "-"], stdin=text))
        if action == "submit":
            forget("list", "status", "trials", "ledger")
        return got
    if action == "cancel":
        job = _job(payload)
        if not job:
            return {"ok": False, "error": "not a job id"}
        got = _answer(*run(cwd, ["cancel", job]))
        forget("list", "status")
        return got
    if action in ("promote_preview", "promote"):
        job = _job(payload)
        if not job:
            return {"ok": False, "error": "not a job id"}
        got = _answer(*run(cwd, ["promote", job] + (["--file"] if action == "promote" else [])))
        if action == "promote":
            forget("ledger", "result", "trials")
            # trader says filed: false (exit 0) when `silkworm task` failed.
            if got.get("ok") and got["doc"].get("filed") is not True:
                rc = got["doc"].get("returncode")
                return {"ok": False, "doc": got["doc"], "error": "trader could not file it (silkworm task "
                        + (f"exited {rc}" if rc is not None else "did not run") + "); nothing was filed"}
        return got
    if action == "unseal":
        strategy = str(payload.get("strategy") or "")
        reason = _clean_text(payload.get("reason"), MAX_REASON)
        if not STRAT_RE.fullmatch(strategy):
            return {"ok": False, "error": "not a strategy name"}
        if len(reason) < 10:
            return {"ok": False, "error": "say why (10 characters at least): it is kept in the ledger"}
        # The page's dialog sends back the words it showed; anything else
        # (a curl, an old page) is refused.
        if str(payload.get("confirm") or "") != f"unseal {strategy}":
            return {"ok": False, "error": f"confirm by sending confirm: 'unseal {strategy}'"}
        got = _answer(*run(cwd, ["unseal", strategy, "--reason=" + reason]))
        forget("result", "trials", "ledger", "list", "status")
        return got
    if action == "presets":
        return presets(base)
    if action == "preset_save":
        return save_preset(base, payload.get("name"), payload.get("spec"), clock)
    if action == "preset_delete":
        return delete_preset(base, payload.get("name"))
    return {"ok": False, "error": "unknown action"}
