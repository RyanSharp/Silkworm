"""Slack bot that gives every thread its own Claude Code session.

DMs and @-mentions get replies in a thread; each thread maps to one headless
Claude session (resumed on every message). Features: live progress updates,
cost footers, per-thread model switching, !stop, file exchange, thread-context
bootstrap, Slack approval buttons, per-channel working dirs, session hygiene,
and a user allowlist.
"""

import base64
import binascii
import contextlib
import json
import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import sys
import threading
import types
import time
from datetime import datetime, timezone
import urllib.request
import uuid
from collections import OrderedDict
from pathlib import Path

from dotenv import load_dotenv
from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler

import artifacts
import backfill
import basered
import board
import branches
import ci
import costs
import credentials
import daemons
import dedup
import deps
import defer
import delivery
import digest
import feedback
import followthrough
import drain
import email_ingest
import git_guard
import harvester
import health
import health_probes  # noqa: F401 - registers the project-specific probes
import monitor
import netstate
import pubevents
import home
import ideation
import discard
import holding
import inbox
import plain
import snoozes
import spend
import jsonstore
import learnings_git
import mocks
import modelclick
import models
import repos
import revision
import roles
import scoping
import slack_health
import localslack
import threadnotes
import research
import slacklinks
import tasks
import taskchanges
import procs
import pubinbound
import push
import webthread
import voice
import envfile
import dashowner
import projects
import workspaces
import recovery
import releases
import retry
import merge
import operator_role
import ops
import outages
import live
import summaries
import turncost
import verify
import worktrees
from approvals import ApprovalManager, describe_tool
import claude_runner
import deployscope
from claude_runner import ClaudeError, ClaudeStopped, ClaudeTimeout, Injection, run_turn
from learnings import TYPES as LEARNING_TYPES, LearningStore, render_block
from localserver import LocalServer
from store import SessionStore

#: The code that is running: the pinned release checkout `silkworm deploy`
#: promotes into (live.py), or wherever this file is when run by hand.
CODE_DIR = Path(__file__).resolve().parent
#: The install: state files, .env, logs, workspace/, and the checkout Silkworm
#: lands onto. Not the code's directory, because the code runs from a pinned
#: checkout that landings never write into -- launchd passes SILKWORM_HOME.
#: Unset (run by hand from the main checkout), the two are the same place.
BASE_DIR = Path(os.environ.get("SILKWORM_HOME") or CODE_DIR).expanduser().resolve()

load_dotenv(BASE_DIR / ".env")
# This process lands, verifies and releases, and none of that is a task's
# turn. Were it ever started from inside one (a deploy run by hand from a task
# shell), it would inherit the implementor's role and its own landing would
# be refused by the very hooks that exist to leave landing to it.
git_guard.strip(os.environ)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("silkworm")

#: Resolved once, at import, because it is a fact about *this process* and the
#: checkout keeps moving underneath it -- Silkworm auto-merges onto its own
#: main, so asking git later answers a different question than "what am I
#: running". Everything that reports drift compares against this.
REVISION = revision.of(CODE_DIR)
# The mini's "revision" health check asks this process, not git: it is about
# what booted, which a check run later from the checkout cannot see.
health_probes.RUNNING = lambda: {**REVISION, "code_dir": str(CODE_DIR),
                                 "home": str(BASE_DIR), "live": live.read(BASE_DIR)}
# The mini's "silkworm" check reads this process's own background threads.
health_probes.DAEMONS = daemons.status

# --- Claude config ---------------------------------------------------------
CLAUDE_BIN = os.environ.get("CLAUDE_BIN", "claude")
CLAUDE_CWD = Path(os.environ.get("CLAUDE_CWD", BASE_DIR / "workspace"))
CLAUDE_MODEL = os.environ.get("CLAUDE_MODEL")
#: Whose account `!project new --github` creates the private repository under.
#: Blank lets `gh` use the account it is logged in as.
GITHUB_OWNER = os.environ.get("SILKWORM_GITHUB_OWNER", "").strip()
CLAUDE_EXTRA_ARGS = shlex.split(os.environ.get("CLAUDE_EXTRA_ARGS", ""))
# A turn may run as long as it is still working. The old 900s wall clock cut
# off real work -- a strategy backtest, a long refactor -- because elapsed
# time cannot tell progress from a wedge. 0 means no absolute cap.
CLAUDE_TIMEOUT = int(os.environ.get("CLAUDE_TIMEOUT", "0"))
# What actually ends a turn: silence. Generous, because a single tool call
# is legitimately quiet while it runs (Claude Code caps Bash at 10 minutes),
# so this only fires on a process that has genuinely stopped doing anything.
CLAUDE_IDLE_TIMEOUT = int(os.environ.get("CLAUDE_IDLE_TIMEOUT", "1800"))
# How many queued tasks run at once. One by default: an agent can work
# indefinitely, so a single worker burns the queue down over time, and nothing
# has to be merged against anything else -- the parallelism was buying speed
# nobody was waiting on, at the cost of conflicts somebody would be. Worktrees
# make raising it safe; each worker is a live Claude session, so it is a quota
# decision as much as a concurrency one.
TASK_WORKERS = int(os.environ.get("TASK_WORKERS", "1"))
# Reviews get a lane of their own. They are read-only, in a detached checkout
# and a fresh session, so nothing they do can collide with an implementor --
# but sharing its worker, every review waited out whatever implementor was
# running, which is hours at the median and days at p90, while the work it
# would approve sat blocked. One by default, so reviews still never run two at
# once. 0 hands reviews back to the task workers, as before the lane existed.
REVIEW_WORKERS = int(os.environ.get("REVIEW_WORKERS", "1"))
#: The roles the review lane claims, and the task workers therefore leave.
REVIEW_ROLES = frozenset({"reviewer"})
# Scheduled wake-ups (silkworm defer) get a lane too. A wake-up is a short
# check-in somebody is relying on to arrive on time; in the task lane it was
# requeued at its due time and then waited out every implementor and accepted
# proposal ahead of it -- over an hour, on 2026-10-12. It still waits on its
# own thread, never on unrelated work. 0 hands them back to the task workers.
WAKE_WORKERS = int(os.environ.get("WAKE_WORKERS", "1"))
#: Absolute, because a turn's PATH is not ours to assume.
#: The install's CLI, not the pinned checkout's: it reads the install's .env
#: and logs, and they are the install's.
SILKWORM_BIN = str(BASE_DIR / "bin" / "silkworm")
NAMING_MODEL = os.environ.get("NAMING_MODEL", "haiku")  # empty string disables
SUMMARY_MODEL = os.environ.get("SUMMARY_MODEL", "haiku")  # empty string disables
HARVEST_MODEL = os.environ.get("HARVEST_MODEL", "sonnet")
HARVEST_INTERVAL_H = float(os.environ.get("HARVEST_INTERVAL_H", "6"))  # 0 disables auto-harvest

# --- Gmail watching (off unless credentials are present) ---
GMAIL_USER = os.environ.get("GMAIL_USER", "").strip()
GMAIL_APP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
GMAIL_HOST = os.environ.get("GMAIL_HOST", "imap.gmail.com").strip()
GMAIL_MAILBOX = os.environ.get("GMAIL_MAILBOX", "INBOX").strip()
GMAIL_POLL_MIN = float(os.environ.get("GMAIL_POLL_MIN", "15"))
GMAIL_MAX_PER_RUN = int(os.environ.get("GMAIL_MAX_PER_RUN", "25"))
# Inbox triage proposes tasks from mail that looks like it wants a person. Off
# by default: you already read your inbox, so re-surfacing it mostly duplicates
# work you do anyway. Label-driven fact filing is the half that earns its keep.
GMAIL_TRIAGE = os.environ.get("GMAIL_TRIAGE", "").strip().lower() in ("1", "true", "yes")
EMAIL_STATE_FILE = BASE_DIR / "email_state.json"

# --- Publishing inbound (pubinbound.py): comments and mentions on our accounts --
# Polled every 15 minutes for each account in publishing/accounts.json that has
# a credential file; nothing to do, and nothing done, until v1 connects one.
# "off" stops the loop. The triage model is called with no tools at all.
PUBLISHING_INBOUND = os.environ.get("PUBLISHING_INBOUND", "on").strip().lower() not in (
    "0", "off", "false", "no")
INBOUND_MODEL = os.environ.get("INBOUND_MODEL", "haiku").strip() or "haiku"

# skip  = --dangerously-skip-permissions (full autonomy)
# slack = gated: every non-trivial tool call posts Approve/Deny buttons
# gated = plain --permission-mode (prompted actions are denied in headless)
CLAUDE_APPROVAL_MODE = os.environ.get("CLAUDE_APPROVAL_MODE", "skip").lower()
CLAUDE_PERMISSION_MODE = os.environ.get("CLAUDE_PERMISSION_MODE", "acceptEdits")
APPROVAL_PORT = int(os.environ.get("APPROVAL_PORT", "8787"))
APPROVAL_TIMEOUT = int(os.environ.get("APPROVAL_TIMEOUT", "300"))
APPROVAL_AUTO_ALLOW = {
    t.strip() for t in os.environ.get(
        "APPROVAL_AUTO_ALLOW",
        "Read,Glob,Grep,Task,TodoWrite,WebFetch,WebSearch,NotebookRead",
    ).split(",") if t.strip()
}

# --- Slack config ----------------------------------------------------------
ALLOWED_USERS = {
    u.strip() for u in os.environ.get("SLACK_ALLOWED_USERS", "").split(",") if u.strip()
}

# {"C0123ABC": "/path/to/repo", "channel-name": "/other/path"}  (JSON or a=b,c=d)
def _parse_channel_dirs(raw: str) -> dict[str, str]:
    raw = raw.strip()
    if not raw:
        return {}
    try:
        return {str(k): str(v) for k, v in json.loads(raw).items()}
    except json.JSONDecodeError:
        pairs = [p.split("=", 1) for p in raw.split(",") if "=" in p]
        return {k.strip().lstrip("#"): v.strip() for k, v in pairs}

CHANNEL_DIRS = _parse_channel_dirs(os.environ.get("CLAUDE_CHANNEL_DIRS", ""))

# How old an *empty* session record has to be before it is forgotten. Records
# with anything in them -- a title, a summary, cost history, files -- are kept
# for ever and retired by hiding instead; see SessionStore.forget_empty.
SESSION_MAX_AGE_DAYS = float(os.environ.get("SESSION_MAX_AGE_DAYS", "30"))
# Finished tasks are kept forever -- they are the project's history -- but
# past this the reply text and event log are dropped from them.
TASK_COMPACT_AFTER_DAYS = float(os.environ.get("TASK_COMPACT_AFTER_DAYS", "14"))
# Files a turn sent to Slack are kept locally, in artifacts/, for the
# visualizer. Past this age an uploaded one loses its bytes but keeps its
# record, and files no record names go after a day; see artifacts.py for the
# rule and why it is age and not size. ARTIFACT_PRUNE is the switch: off, the
# sweeper only logs what the rule would remove, so turning it on -- the first
# pass reclaims the months of video already there -- is a decision, not a
# side effect of deploying the code.
ARTIFACT_MAX_AGE_DAYS = float(os.environ.get("ARTIFACT_MAX_AGE_DAYS", "30"))
ARTIFACT_PRUNE = os.environ.get("ARTIFACT_PRUNE", "0") not in ("0", "false", "no", "")
SLACK_MSG_LIMIT = 3800

# When a thread is checked out to the terminal (!terminal), a Slack message
# normally gets held with a warning. With this on, Slack wins: the terminal
# session is force-closed and the message runs.
HANDOFF_SLACK_WINS = os.environ.get("HANDOFF_SLACK_WINS", "0") not in ("0", "false", "no", "")

# Channel (or DM channel) where terminal-initiated sessions (bin/silkworm)
# get their Slack anchor thread. Falls back to the bot's most recent DM.
SILKWORM_HOME_CHANNEL = os.environ.get("SILKWORM_HOME_CHANNEL", "").strip()

OUTBOX_ROOT = BASE_DIR / "outbox"
ARTIFACTS_ROOT = BASE_DIR / "artifacts"
# Uploads live here, not in the thread's working directory. A thread's cwd is
# usually a git repo, and writing screenshots into it leaves untracked noise in
# `git status` that is one careless `git add -A` from being committed.
UPLOADS_ROOT = BASE_DIR / "uploads"
HOOK_PATH = CODE_DIR / "approval_hook.py"

CLAUDE_CWD.mkdir(parents=True, exist_ok=True)
OUTBOX_ROOT.mkdir(exist_ok=True)
ARTIFACTS_ROOT.mkdir(exist_ok=True)
UPLOADS_ROOT.mkdir(exist_ok=True)

# --- Shared state -----------------------------------------------------------
store = SessionStore(BASE_DIR / "sessions.json")
task_store = tasks.TaskStore(BASE_DIR / "tasks.json")
project_store = projects.ProjectStore(BASE_DIR / "projects.json")
# Web push to the installed dashboard (push.py). A push.json that cannot be
# read turns push off rather than the bot: notifications are a convenience.
try:
    push_store = push.PushStore(BASE_DIR / "push.json")
except Exception:
    log.exception("push.json cannot be read; web push is off until it is fixed")
    push_store = None
PUSH = push.Notifier(push_store, current=task_store.get)
task_store.on_move = PUSH.task_moved
# Needs you's Later (snoozes.py): the cards the owner put away, kept here so
# every device and the badge see the same list.
SNOOZES = snoozes.Snoozes(BASE_DIR / "snooze.json")


def generated_paths(repo) -> list[str]:
    """The generated paths of every project living in the checkout at `repo`.

    What worktrees.changes leaves out of "uncommitted work", read live from the
    project store so a change in the settings applies to the next question.
    """
    try:
        target = Path(repo).expanduser().resolve()
    except (OSError, ValueError):
        return []
    out = []
    for rec in project_store.all():
        cwd = (rec.get("scope") or {}).get("cwd") or ""
        try:
            here = cwd and Path(cwd).expanduser().resolve() == target
        except (OSError, ValueError):
            here = False
        if here:
            out += [p for p in (rec.get("generated") or []) if p not in out]
    return out


worktrees.generated_lookup = generated_paths
#: Written once the startup cost correction has run; see correct_costs_once.
COST_CORRECTION_FILE = BASE_DIR / "cost_correction.json"
#: Every cost Silkworm shows is what the API would have charged at list price.
#: The bot runs on a subscription token, so none of it is a billed amount.
COST_NOTE = "(API list-price equiv.)"
# Created here, not beside its watchdog: /status reads it and the local server
# starts long before the watchdog thread does.
slack = slack_health.Health()
# LEARNINGS_FILE can point at a file inside a git repo to share across machines.
LEARNINGS_FILE = Path(os.environ.get("LEARNINGS_FILE", BASE_DIR / "learnings.json")).expanduser()
LEARNINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
LEARNINGS_AUTOSYNC = os.environ.get("LEARNINGS_AUTOSYNC", "0") not in ("0", "false", "no", "")
learnings = LearningStore(LEARNINGS_FILE)
_thread_locks: dict[str, threading.Lock] = {}
_thread_locks_guard = threading.Lock()
RUNNING: dict[str, object] = {}          # thread key -> RunHandle
#: task id -> RunHandle, for the same children keyed the way the board sees
#: them. RUNNING alone cannot answer "is *this task* still going", and that is
#: the question both cancelling and the worktree sweep need answered: a cancel
#: that only rewrites the record leaves an agent working in a checkout nobody
#: is protecting any more, which has already cost a task its first pass.
RUNNING_TASKS: dict[str, object] = {}
#: Where each claude child's output goes (claude_runner's spool): a file, not
#: a pipe, so a restart leaves every run's output readable, and its record
#: here says how to take it over. See adopt_runs.
RUNS_DIR = BASE_DIR / "runs"
#: Runs this process took over from the one before it (adopt_runs), from
#: startup until their handler has finished: the thread keys recovery must
#: leave alone, the task ids (each to its thread key) the requeue and the
#: orphan close-out must.
ADOPTING_KEYS: set = set()
ADOPTING_TASKS: dict = {}
#: Adopted queue runs waiting for a worker of their lane: (lane, task, record).
ADOPT_QUEUE: list = []
_adopt_lock = threading.Lock()
#: Closed when a turn dies of something global (quota, overload, network), so
#: the queue runner stops claiming until it is plausibly over instead of
#: walking the whole queue into the same wall. See retry.Hold.
RUNNER_HOLD = retry.Hold()
#: Set by `silkworm deploy` before a restart: the runner claims nothing new
#: while what is already running finishes. In this process only, and with a
#: deadline, so neither the restart nor an abandoned deploy can leave the queue
#: stopped. See drain.py.
DRAIN = drain.Drain()
#: How long a task whose interrupted session is still running waits to resume.
RESUME_WAIT_S = 60
ACTIVE_SESSIONS: dict[str, tuple[str, str]] = {}  # session_id -> (channel, thread_ts)
_seen_events: OrderedDict[str, None] = OrderedDict()
_users_cache: dict[str, str] = {}
_channels_cache: dict[str, str] = {}


def _thread_lock(key: str) -> threading.Lock:
    with _thread_locks_guard:
        return _thread_locks.setdefault(key, threading.Lock())


#: Serialises turns that share a git working tree, keyed by resolved path.
_repo_locks: dict[str, threading.Lock] = {}
_repo_locks_guard = threading.Lock()


def _repo_lock(cwd):          # -> threading.Lock | None
    # Unannotated on purpose: threading.Lock is a factory function, not a
    # class, so `threading.Lock | None` raises TypeError at import on 3.12.
    """The lock for a checkout, or None if this directory is not one.

    Only actual repo roots are serialised. The shared scratch directory holds
    a dozen unrelated projects, and locking that would queue every thread
    behind every other for no benefit.
    """
    try:
        path = Path(cwd).resolve()
    except Exception:
        return None
    if not (path / ".git").exists():
        return None
    with _repo_locks_guard:
        return _repo_locks.setdefault(str(path), threading.Lock())


@contextlib.contextmanager
def repo_guard(cwd, progress=None):
    """Hold a checkout for the duration of a turn.

    Thread locks are keyed by thread, so nothing stopped two sessions editing
    one working tree at once -- and filing a task under a project opens a
    *new* thread in that project's directory, which makes the collision the
    normal case rather than a corner. Two agents in one checkout do not merely
    race on files: one running `git checkout` moves the ground under the other.

    Taken inside the thread lock by the turns that use it, so the ordering is
    consistent and cannot deadlock. A landing takes it with no thread lock at
    all and holds it for two full suite runs, which is the point -- a live turn
    in the same checkout waits rather than editing under a rebase -- and it
    never goes on to want a thread lock, so there is still no cycle.

    A landing's test runs also take verify.project_lock, inside this one. That
    lock is innermost everywhere -- nothing is acquired while it is held -- so a
    verification waiting on it never comes back for a checkout.
    """
    lock = _repo_lock(cwd)
    if lock is None:
        yield
        return
    if not lock.acquire(blocking=False):
        log.info("waiting on another turn already working in %s", cwd)
        if progress:
            progress.update(":hourglass_flowing_sand: _Waiting for another thread "
                            "working in the same checkout…_")
        lock.acquire()
    try:
        yield
    finally:
        lock.release()


#: Turns running in each checkout right now, by resolved path. repo_guard
#: says whether a checkout is *held*, but not every turn takes it -- the
#: operator's does not -- and a landing that wants to switch a checkout's
#: branch has to know about all of them. See checkout_in_use.
_checkout_users: dict[str, int] = {}
_checkout_users_guard = threading.Lock()
#: Checkouts a landing has switched to their base right now (see
#: switched_checkout), and the condition turns wait on until they are back.
_switched_checkouts: set[str] = set()
_checkout_switched = threading.Condition(_checkout_users_guard)


def _under(path: str, roots) -> bool:
    p = Path(path)
    return any(p == Path(r) or Path(r) in p.parents for r in roots)


def _checkout_wait():
    """Stands in for a turn's RunHandle while it waits out a switched checkout.

    A landing holds the checkout for as long as its tests take, and the turn
    has no child yet: without this in RUNNING, `!stop`, the dashboard's cancel
    and /release all said nothing was running, and the wait could not be ended.
    Has the one method they call, stop().
    """
    waiter = types.SimpleNamespace(stopped=False, checkout_wait=True)

    def stop() -> None:
        with _checkout_switched:
            waiter.stopped = True
            _checkout_switched.notify_all()

    waiter.stop = stop
    return waiter


#: What a turn held out of a switched checkout shows while it waits.
SWITCHED_WAIT_NOTE = (":hourglass_flowing_sand: _Waiting for a landing to finish "
                      "testing in this checkout and put it back on its branch… "
                      "`!stop` to cancel._")


@contextlib.contextmanager
def using_checkout(cwd, progress=None, key: str = "", task_id: str = ""):
    """Count a turn as working in `cwd` for as long as it runs.

    A turn starting in a checkout a landing has switched to its base waits
    until it is back on its own branch. Ordinary turns already wait on
    repo_guard; the operator's takes none, and without this could start on the
    base and have the branch switched back under it mid-turn.

    While it waits it says so on `progress`, and stands in RUNNING under `key`
    and RUNNING_TASKS under `task_id` (_checkout_wait), so it can be stopped:
    then ClaudeStopped is raised, as a stopped turn would.
    """
    try:
        path = str(Path(cwd).resolve())
    except Exception:
        yield
        return
    waiter = None
    with _checkout_switched:
        if _under(path, _switched_checkouts):
            log.info("waiting for a landing to put %s back on its branch", path)
            waiter = _checkout_wait()
            # Inside the thread lock at both call sites, so nothing else of
            # this thread's is in RUNNING; setdefault all the same.
            if key:
                RUNNING.setdefault(key, waiter)
            if task_id:
                RUNNING_TASKS.setdefault(task_id, waiter)
        else:
            _checkout_users[path] = _checkout_users.get(path, 0) + 1
    if waiter:
        # Posted outside the lock: every turn entering or leaving any checkout
        # takes it, and Slack can be slow. Forced past the progress throttle,
        # or a "queued" or "waiting for another thread" note posted a moment
        # earlier would swallow it.
        if progress:
            try:
                progress.update(SWITCHED_WAIT_NOTE, force=True)
            except Exception:
                log.exception("could not post the switched-checkout wait note")
        with _checkout_switched:
            while _under(path, _switched_checkouts) and not waiter.stopped:
                _checkout_switched.wait()
            # Off the books under the same lock stop() takes, and the flag read
            # after, so a stop that landed as the wait ended is not lost.
            if RUNNING.get(key) is waiter:
                RUNNING.pop(key, None)
            if RUNNING_TASKS.get(task_id) is waiter:
                RUNNING_TASKS.pop(task_id, None)
            if waiter.stopped:
                raise ClaudeStopped("stopped while waiting for a landing")
            _checkout_users[path] = _checkout_users.get(path, 0) + 1
    try:
        yield
    finally:
        with _checkout_users_guard:
            left = _checkout_users.get(path, 1) - 1
            if left > 0:
                _checkout_users[path] = left
            else:
                _checkout_users.pop(path, None)


@contextlib.contextmanager
def switched_checkout(repo):
    """Hold turns out of `repo` while a landing has it switched to its base.

    Taken by merge.land (its `hold`) before it last asks checkout_in_use and
    let go once the checkout is back, so no turn of ours can start between
    that ask and the switch, or while it lasts. Turns already running were
    counted by the ask, which refuses the switch.
    """
    try:
        path = str(Path(repo).resolve())
    except Exception:
        yield
        return
    with _checkout_switched:
        _switched_checkouts.add(path)
    try:
        yield
    finally:
        with _checkout_switched:
            _switched_checkouts.discard(path)
            _checkout_switched.notify_all()


def checkout_in_use(repo, cwds=None) -> str | None:
    """Why the checkout at `repo` is in use, or None if nothing is in it.

    A turn of ours running in it or below it, or any `claude` process whose
    working directory is in it -- a person's own session included, which
    nothing here would otherwise know about. Not knowing (ps or lsof failed)
    counts as in use: the question is whether moving its branch could pull
    the ground from under someone, and "maybe" is a yes. `cwds` is injected
    for tests; None asks procs.
    """
    try:
        root = Path(repo).resolve()
    except Exception:
        return "its path could not be resolved"

    def inside(p) -> bool:
        try:
            q = Path(p).resolve()
        except Exception:
            return False
        return q == root or root in q.parents

    with _checkout_users_guard:
        turns = sum(n for p, n in _checkout_users.items() if inside(p))
    if turns:
        return f"{turns} turn{'s' if turns != 1 else ''} running in it"
    found = procs.claude_cwds() if cwds is None else cwds
    if found is None:
        return "could not check for claude sessions running in it"
    there = sorted(pid for pid, p in found.items() if inside(p))
    if there:
        return (f"a claude session is running in it (pid "
                f"{', '.join(map(str, there))})")
    return None


def _dedup(channel: str, ts: str) -> bool:
    """True if this event was already handled (mention + DM double-delivery)."""
    key = f"{channel}:{ts}"
    if key in _seen_events:
        return True
    _seen_events[key] = None
    while len(_seen_events) > 500:
        _seen_events.popitem(last=False)
    return False


def _already_handled(key: str, msg_ts: str) -> bool:
    """True if this thread has already started a turn for this message.

    _seen_events only lives as long as the process, so an event Slack
    redelivers after a restart (its ack died with the old process) looks new
    and runs a second time. Message timestamps within a thread only move
    forward, so anything at or behind the last one we picked up is a
    redelivery. The watermark is written when a turn *starts*, which is safe
    because recovery.py delivers the reply if that turn is cut short.
    """
    last = (store.get(key) or {}).get("last_msg_ts")
    if not last:
        return False
    try:
        return float(msg_ts) <= float(last)
    except (TypeError, ValueError):
        return False


# --- Slack formatting -------------------------------------------------------
MENTION_RE = re.compile(r"<@[UW][A-Z0-9]+>")


def to_mrkdwn(text: str) -> str:
    text = re.sub(r"^#{1,6}\s+(.+)$", r"*\1*", text, flags=re.MULTILINE)
    text = re.sub(r"\*\*(.+?)\*\*", r"*\1*", text)
    text = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"<\2|\1>", text)
    return text


def chunk(text: str, limit: int = SLACK_MSG_LIMIT) -> list[str]:
    if len(text) <= limit:
        return [text]
    chunks, current = [], ""
    for line in text.splitlines(keepends=True):
        if len(current) + len(line) > limit and current:
            chunks.append(current)
            current = ""
        while len(line) > limit:  # single monster line
            chunks.append(line[:limit])
            line = line[limit:]
        current += line
    if current:
        chunks.append(current)
    return chunks


def fmt_duration(ms: int) -> str:
    secs = int(ms / 1000)
    return f"{secs // 60}m{secs % 60:02d}s" if secs >= 60 else f"{secs}s"


def fmt_age(ts: float) -> str:
    days = (time.time() - ts) / 86400
    if days < 1:
        return f"{int(days * 24)}h ago"
    return f"{int(days)}d ago"


class ProgressMessage:
    """Single placeholder message updated with live tool activity."""

    def __init__(self, client, channel: str, thread_ts: str, ts: str | None = None):
        self.client = client
        self.channel = channel
        self.ts = None
        self._last_update = 0.0
        if ts:
            # A turn taken over after a restart (adopt_runs): its placeholder
            # is already in the thread, and the reply goes into that one.
            self.ts = ts
            return
        try:
            # The turn's own words: the dashboard draws them from the
            # transcript, so they are never also a note (localslack.quiet).
            with localslack.quiet():
                resp = client.chat_postMessage(
                    channel=channel, thread_ts=thread_ts,
                    text=":hourglass_flowing_sand: _Starting Claude…_")
            self.ts = resp["ts"]
        except Exception:
            log.exception("failed to post progress message")

    def update(self, text: str, force: bool = False) -> None:
        """Show `text`, at most every 1.5s unless `force` (a note that must
        not be swallowed by tool activity, or a status, just before it)."""
        if not self.ts:
            return
        now = time.monotonic()
        if not force and now - self._last_update < 1.5:
            return
        self._last_update = now
        try:
            with localslack.quiet():
                self.client.chat_update(channel=self.channel, ts=self.ts, text=text)
        except Exception:
            pass

    def finalize(self, text: str) -> None:
        if not self.ts:
            return
        try:
            with localslack.quiet():
                self.client.chat_update(channel=self.channel, ts=self.ts, text=text)
        except Exception:
            log.exception("failed to finalize progress message")
            self.ts = None

    def delete(self) -> None:
        """Remove the placeholder entirely, for a turn with nothing to say."""
        if not self.ts:
            return
        try:
            with localslack.quiet():
                self.client.chat_delete(channel=self.channel, ts=self.ts)
        except Exception:
            log.exception("failed to delete progress message")
        self.ts = None


WORKING, DONE, FAILED = "hourglass", "white_check_mark", "bangbang"
#: On a message whose turn the usage limit parked: it will be answered.
WAITING = "double_vertical_bar"


class ThreadReactions:
    """Status reactions on the thread parent and the message being answered.

    The parent carries the thread's *current* state, so a new turn clears the
    last outcome before working; each answered message keeps its own result
    permanently, as a record of how that turn went.
    """

    def __init__(self, client, channel: str, thread_ts: str, msg_ts: str | None):
        self.client = client
        self.channel = channel
        self.parent = thread_ts
        # In a DM the first message *is* the thread parent — reacting to both
        # would double up on one message. Web-relayed prompts have no real ts.
        self.msg = msg_ts if msg_ts and msg_ts != thread_ts else None

    def _apply(self, ts: str | None, add: str | None = None, remove: tuple = ()) -> None:
        if not ts:
            return
        for name in remove:
            self._call(self.client.reactions_remove, ts, name)
        if add:
            self._call(self.client.reactions_add, ts, name=add)

    def _call(self, fn, ts: str, name: str) -> None:
        try:
            fn(channel=self.channel, timestamp=ts, name=name)
        except Exception as e:
            # already_reacted / no_reaction just mean we're already in the
            # desired state; message_not_found means the message is gone.
            err = getattr(getattr(e, "response", None), "data", {}) or {}
            if err.get("error") not in ("already_reacted", "no_reaction",
                                        "message_not_found"):
                log.debug("reaction %s on %s failed: %s", name, ts, e)

    def working(self) -> None:
        self._apply(self.parent, add=WORKING, remove=(DONE, WAITING))
        self._apply(self.msg, add=WORKING, remove=(WAITING,))

    def done(self) -> None:
        self._apply(self.parent, add=DONE, remove=(WORKING, FAILED, WAITING))
        self._apply(self.msg, add=DONE, remove=(WORKING, WAITING))

    def failed(self) -> None:
        self._apply(self.parent, add=FAILED, remove=(WORKING, WAITING))
        self._apply(self.msg, add=FAILED, remove=(WORKING, WAITING))

    def waiting(self) -> None:
        """Parked until the usage limit resets: neither failed nor done."""
        self._apply(self.parent, add=WAITING, remove=(WORKING,))
        self._apply(self.msg, add=WAITING, remove=(WORKING,))

    def cleared(self) -> None:
        """Neither outcome — e.g. the user stopped the turn."""
        self._apply(self.parent, remove=(WORKING,))
        self._apply(self.msg, remove=(WORKING,))


# --- Permission / approval plumbing ----------------------------------------

def permission_args() -> list[str]:
    if CLAUDE_APPROVAL_MODE == "skip":
        return ["--dangerously-skip-permissions"]
    if CLAUDE_APPROVAL_MODE == "slack":
        settings = {"hooks": {"PreToolUse": [{
            "matcher": "*",
            "hooks": [{"type": "command",
                       "command": f'"{sys.executable}" "{HOOK_PATH}"',
                       "timeout": APPROVAL_TIMEOUT + 30}],
        }]}}
        return ["--permission-mode", "dontAsk", "--settings", json.dumps(settings)]
    return ["--permission-mode", CLAUDE_PERMISSION_MODE]


def claude_env(key: str = "", defers: int = 0, role: str = "", task_id: str = "") -> dict:
    # Never inherited: only a task turn carries the guard's variables, and only
    # the ones written below. Everything else this builds an env for -- naming,
    # summaries, a Slack turn -- is not a task, and must not be judged as one.
    env = git_guard.strip(dict(os.environ))
    # A grant is only ever the one handle_prompt hands its own turn.
    env.pop(operator_role.GRANT_VAR, None)
    # The install's path is the bot's business: a turn running a test suite
    # would otherwise point a fresh visualizer import at the live state.
    env.pop("SILKWORM_HOME", None)
    env["SILKWORM_BOT"] = "1"  # lets the global session_hook ignore our own runs
    # So a turn can schedule a wake-up against its own thread rather than
    # holding itself open until whatever it is watching finishes.
    env["SILKWORM_PORT"] = str(APPROVAL_PORT)
    if key:
        env["SILKWORM_THREAD"] = key
    env["SILKWORM_DEFERS"] = str(defers or 0)
    # Which role this run *is*, so the filing path can decide where its work
    # lands rather than believing what it claims. Set here and nowhere else: a
    # restricted role's allowlist is prefix-matched against the command as
    # typed, so it has no way to put an assignment in front of the CLI and
    # describe itself as something less supervised.
    env["SILKWORM_ROLE"] = role or "assistant"
    # Who is running git, for the hooks git_guard installs: an implementor or
    # researcher may commit to its own branch and nothing else, and may not
    # push. The landing
    # and the verifier run in this process, which never carries these.
    if task_id:
        env.update(git_guard.env_for(role or "assistant", task_id))
    if CLAUDE_APPROVAL_MODE == "slack":
        env["SLACK_BOT_APPROVAL_PORT"] = str(APPROVAL_PORT)
        env["SLACK_BOT_APPROVAL_TIMEOUT"] = str(APPROVAL_TIMEOUT)
    return env


def name_thread(key: str, prompt: str, reply: str) -> None:
    """Title a new thread with a cheap model; runs in the background."""
    if not NAMING_MODEL:
        return
    try:
        proc = subprocess.run(
            [CLAUDE_BIN, "-p", "--model", NAMING_MODEL, "--output-format", "text"],
            input=("Write a terse 3-6 word title for this conversation. "
                   "Reply with the title only — no quotes, no punctuation at the end.\n\n"
                   f"User: {prompt[:500]}\n\nAssistant: {reply[:500]}"),
            capture_output=True, text=True, timeout=60, cwd=CLAUDE_CWD, env=claude_env())
        title = proc.stdout.strip().strip("\"'").splitlines()
        title = title[0].strip()[:60] if title else ""
        if title:
            store.update(key, title=title)
            log.info("named thread %s: %r", key, title)
    except Exception:
        log.exception("naming failed for %s", key)


#: Where a turn's prompt counts as the conversation's own, so a retry of it
#: must never send it into the session a second time (delivery.py): a message
#: from you, from Slack or the dashboard, or a scheduled wake-up's check-in.
DELIVERY_SOURCES = ("slack", "ui", "defer")


def note_delivery(task_id: str | None, sent: dict, parked: bool) -> str:
    """After a turn died, record whether its prompt is already in the session.

    `sent` is {sid, prompt, since}: the session the turn ran on, the exact
    prompt it handed the CLI, and when. The CLI writes the prompt before its
    first request, so a turn that died of a usage limit three seconds in has
    usually delivered it anyway -- and the next turn on the session carries it.
    Found, the task's retry closes or nudges instead of resending (see
    execute_task, carry_pending). Not found, nothing changes: an earlier
    delivery on record still stands, and a prompt never written is resent.

    Only for a turn `parked` for an automatic retry. One that failed outright
    (a timeout -- which usually did part of the work -- or a retry budget
    spent) loses the record instead: a person's Retry of it is a request to
    run it, not to be told a later turn already did. Returns the session the
    prompt was found in, "" if none.
    """
    if not task_id:
        return ""
    try:
        if not parked:
            if (task_store.get(task_id) or {}).get("delivered"):
                task_store.update(task_id, delivered=None)
            return ""
        if not sent.get("sid"):
            return ""
        rec = task_store.get(task_id) or {}
        if rec.get("source") not in DELIVERY_SOURCES or tasks.isolated(rec):
            return ""
        sid = rec.get("session_id") or sent["sid"]
        path = harvester.find_transcript(sid)
        hit = delivery.find(path, sent.get("prompt") or "", sent.get("since") or 0)
        if hit:
            # What cut it off rides along: a retry's nudge names it, and so
            # does the dashboard's line for that nudge (delivery.nudge).
            task_store.update(task_id, delivered={"session_id": sid, **hit,
                                                   "cause": sent.get("cause") or ""})
            log.info("task %s: its prompt is already in session %s; a retry "
                     "will not send it again", task_id, sid[:8])
            return sid
    except Exception:
        log.exception("could not record whether %s's prompt was delivered", task_id)
    return ""


def carry_pending(key: str, session_id: str | None, task_id: str) -> None:
    """Close the parked turns this one has just answered.

    Called once a turn on `session_id` has replied: every prompt a dead turn
    left in that session unanswered went to the API with this turn's own, so
    those turns are recorded against this one and never retried into a
    second delivery. Only after the reply, never as the turn starts: a turn
    that is stopped or fails has answered nothing, and the parked ones must
    still be retried. Never raises: it must not cost the turn.
    """
    if not session_id:
        return
    try:
        carried = task_store.carry_delivered(key, session_id, task_id)
        if carried:
            log.info("turn %s answered the prompt(s) of %s, left in session %s",
                     task_id, ", ".join(carried), session_id[:8])
        for tid in carried:
            settle_marks(tid)
    except Exception:
        log.exception("could not record what turn %s answered", task_id)


#: What a parked turn's ":warning: <usage limit>" line in Slack becomes once a
#: later turn has answered its message: the warning was true when posted, and
#: left standing it says the message was never answered.
CARRIED_LINE = ("_:leftwards_arrow_with_hook: Cut off by {cause}; the message "
                "was answered in a later reply._")


def mark_parked(task_id: str | None, channel: str, msg_ts: str | None,
                progress_ts: str | None, parent_ts: str | None = None) -> None:
    """Remember where a turn parked for a retry left its failure in Slack:
    the owner's message (its :bangbang:), the thread's first message (whose
    :double_vertical_bar: or :bangbang: shows the thread's state) and the
    progress line now showing the error. If a later turn carries the message
    (carry_pending), settle_marks puts them right. A retry that is cut off
    again adds its own line; the owner's message and the thread's first stay
    the first turn's. Never raises."""
    if not task_id or not channel:
        return
    try:
        old = (task_store.get(task_id) or {}).get("slack_marks") or {}
        lines = [ts for ts in (old.get("progress") or []) if ts]
        if progress_ts and progress_ts not in lines:
            lines.append(progress_ts)
        task_store.update(task_id, slack_marks={
            "channel": old.get("channel") or channel,
            "msg": old.get("msg") or msg_ts or "",
            "parent": old.get("parent") or parent_ts or "",
            "progress": lines[-5:]})
    except Exception:
        log.exception("could not record where %s's failure shows in Slack", task_id)


def settle_marks(task_id: str) -> None:
    """A parked turn answered after all -- carried by a later turn, or by
    its own retry: its message was answered,
    so the owner's message loses its :bangbang: for a :white_check_mark:, and
    each line the turn left saying it hit a usage limit says it was answered
    later instead. The thread's first message, which the parked turn marked
    too, loses its :double_vertical_bar: and :bangbang: -- the thread is no
    longer waiting -- but gains no check mark: the turn that carried it may
    not be the thread's latest. Never raises: it must not cost the turn
    that carried it."""
    try:
        rec = task_store.get(task_id) or {}
        marks = rec.get("slack_marks") or {}
        channel = marks.get("channel")
        if not channel:
            return
        cause = delivery.CAUSES.get((rec.get("delivered") or {}).get("cause") or "",
                                    delivery.SOME_CAUSE)
        parent = marks.get("parent")
        if parent and parent != marks.get("msg"):
            for name in (FAILED, WAITING):
                try:
                    app.client.reactions_remove(channel=channel, timestamp=parent,
                                                name=name)
                except Exception as e:      # already so, or the message is gone
                    log.debug("reaction %s on %s: %s", name, parent, e)
        if marks.get("msg"):
            for fn, name in ((app.client.reactions_remove, FAILED),
                             (app.client.reactions_remove, WAITING),
                             (app.client.reactions_add, DONE)):
                try:
                    fn(channel=channel, timestamp=marks["msg"], name=name)
                except Exception as e:      # already so, or the message is gone
                    log.debug("reaction %s on %s: %s", name, marks["msg"], e)
        for ts in marks.get("progress") or []:
            try:
                app.client.chat_update(channel=channel, ts=ts,
                                       text=CARRIED_LINE.format(cause=cause))
            except Exception as e:
                log.debug("could not rewrite %s's line %s: %s", task_id, ts, e)
        task_store.update(task_id, slack_marks=None)
    except Exception:
        log.exception("could not settle %s's marks in Slack", task_id)


#: Added to a scheduled check-in that will carry a message of yours a dead
#: turn left unanswered: the check-in's quiet reply posts nothing, and would
#: leave that message answered in the session and never in the thread.
CARRY_NOTE = ("A message from the owner, left unanswered when an earlier turn "
              "was cut off, is in this session ahead of your check-in. Answer "
              "it in your reply; do not reply with only the quiet marker.")


def fail_or_retry(task_id: str | None, error: str, started: bool = True) -> bool:
    """Park a transient failure for a later retry instead of asking for help.

    Returns True if it was parked. Quota exhaustion and API overload are not
    failures a person can do anything about, so surfacing them would just
    train you to ignore the list.

    A transient failure is not about this task, so it also holds the queue
    runner off until the condition is plausibly over -- whether or not this
    task is parked. And `started=False` -- the turn died before its first tool
    call -- refunds the attempt the run cost: an outage that never let the
    work begin must not spend the budget that decides when a person looks.

    A usage limit (the 5-hour one or the weekly one) is refunded however far
    the run got, counts as no false start either, and is never given up on:
    it always lifts, at the time it states -- or, stating none, it is probed
    every retry.QUOTA_FALLBACK_S. The task records that it waits on the limit
    (`limit_wait`), which is what the thread and the dashboard show.
    """
    kind = retry.classify(error)
    usage = retry.is_usage_limit(error)
    until, known = 0.0, True
    if usage:
        until, known = retry.limit_wait(error)
        RUNNER_HOLD.close(until, error, cap=retry.hold_cap(error),
                          kind=kind, known=known)
    elif kind:
        RUNNER_HOLD.close(retry.wait_until(kind, error), error)
    if not task_id:
        return False
    task = task_store.get(task_id) or {}
    if usage:
        task = task_store.refund_attempt(task_id, false_start=False) or task
    elif kind and not started:
        task = task_store.refund_attempt(task_id) or task
    plan = retry.retry_at(error, task.get("attempts") or 0,
                          false_starts=task.get("false_starts") or 0)
    if not plan:
        return False
    kind, when = plan
    try:
        moved = {}
        if usage:
            since = (task.get("limit_wait") or {}).get("since") or retry.clock()
            moved["limit_wait"] = {"until": when, "known": known, "since": since,
                                   "cause": error[:160]}
        task_store.update(task_id, retry_at=when,
                          # Hand it to the runner: whatever was driving it (a
                          # Slack handler) is gone by the time it retries.
                          driver="queue")
        detail = (retry.limit_detail(when, known) if usage
                  else retry.describe(kind, when))
        task_store.transition(task_id, tasks.BLOCKED, detail, fields=moved or None)
    except Exception:
        log.exception("could not park %s for retry", task_id)
        return False
    log.info("task %s parked: %s", task_id, detail)
    return True


def restore_limit_hold(now: float | None = None) -> bool:
    """After a restart, hold the runner again for a usage limit still under
    way: the hold lives in memory, the parked turns on disk, and without this
    the first beat would claim straight into the wall. Returns whether it
    held."""
    now = now if now is not None else retry.clock()
    waits = [r["limit_wait"] for r in task_store.by_state(tasks.BLOCKED)
             if (r.get("limit_wait") or {}).get("until", 0) > now]
    if not waits:
        return False
    lw = max(waits, key=lambda w: w["until"])
    RUNNER_HOLD.close(lw["until"], lw.get("cause") or "usage limit",
                      cap=retry.hold_cap(lw.get("cause") or ""),
                      kind=retry.QUOTA, known=lw.get("known", True))
    return True


def limit_status(now: float | None = None) -> dict | None:
    """The usage-limit spell under way, for /status: {until, known, detail,
    parked}, or None. From the hold, or from parked turns should the hold
    have lapsed (or a restart lost it) before any turn got through."""
    now = now if now is not None else retry.clock()
    # Parked, not queued: one requeued and left unclaimed (a project held for
    # its base, say) is the queue's to explain, and would keep this up forever.
    parked = [r for r in task_store.by_state(tasks.BLOCKED) if r.get("limit_wait")]
    spell = RUNNER_HOLD.limit()
    if not spell and not parked:
        return None
    until = (spell or {}).get("until") or max(
        (r["limit_wait"].get("until") or 0) for r in parked)
    known = (spell or {}).get("known", True) if spell else all(
        r["limit_wait"].get("known", True) for r in parked)
    return {"until": until, "known": known, "parked": len(parked),
            "detail": retry.limit_detail(until, known, now),
            "resuming": until <= now}


def limit_line(task_id: str | None) -> str:
    """The progress line a turn parked on the usage limit leaves in its
    thread, in place of the raw error: what it waits for, and that it will
    carry on by itself. "" for any other turn."""
    lw = (task_store.get(task_id) or {}).get("limit_wait") if task_id else None
    if not lw or not lw.get("until"):
        return ""
    said = retry.limit_detail(lw["until"], lw.get("known", True))
    return (f":double_vertical_bar: _{said[:1].upper() + said[1:]}"
            f" -- this picks up where it stopped then, by itself._")


def limit_resumed(spell: dict) -> None:
    """A turn got through and that ended a usage-limit spell (RUNNER_HOLD.open
    said so, once): announce that the work it parked is resuming -- one
    notification, not one per thread. Never raises."""
    try:
        waiting = [r for r in task_store.all().values()
                   if r.get("limit_wait") and r.get("state") in
                   (tasks.BLOCKED, tasks.QUEUED, tasks.RUNNING)]
        log.info("usage limit lifted; %d parked turn(s) resuming", len(waiting))
        PUSH.event(push.limit_resumed_message(waiting, store.all()))
    except Exception:
        log.exception("could not announce the end of a usage limit")


def stop_task(task_id: str) -> bool:
    """Kill the child a task is running, if this process is running one.

    What `!stop` does, reachable by task id rather than by thread. False means
    there was nothing of ours to stop -- the task finished, or it was orphaned
    by a restart and its child (if any) belongs to reap_runaways now.
    """
    handle = RUNNING_TASKS.get(task_id)
    if not handle:
        return False
    try:
        handle.stop()
    except Exception:
        log.exception("could not stop the child running task %s", task_id)
        return False
    log.info("stopped the child running task %s", task_id)
    return True


def task_state(task_id: str | None, state: str, detail: str = "") -> None:
    """Move a task's state without ever breaking the turn it describes.

    The task record is bookkeeping around the reply; a lifecycle complaint must
    never cost the user their answer, so a refused transition is logged loudly
    and swallowed rather than raised.
    """
    if not task_id:
        return
    try:
        task = task_store.transition(task_id, state, detail)
        if state == tasks.DONE:
            # This thread just produced an answer, so any earlier failed turn
            # on it has been overtaken by events.
            task_store.supersede_failed(task.get("thread", ""),
                                        task.get("created") or time.time())
    except tasks.InvalidTransition:
        log.warning("task %s could not move to %s (bug in the executor's state handling)",
                    task_id, state)
    except Exception:
        log.exception("task %s state update to %s failed", task_id, state)


def refresh_brief(slug: str, event: str) -> None:
    """Rewrite a project's brief in the background after something happened.

    Rewritten rather than appended: a brief rides on every prompt for the
    project, so it has to stay a short living document rather than a log.
    """
    if not slug or not SUMMARY_MODEL or not event.strip():
        return

    def run():
        try:
            # Read from the file, not the record: the brief moved to
            # CLAUDE.md, and reading a field that no longer exists would make
            # every rewrite start from scratch and discard what was learned.
            current = project_store.brief_for(slug)
            prompt = projects.BRIEF_PROMPT.format(
                brief=current or "(nothing yet)", event=event[:3000])
            proc = subprocess.run(
                [CLAUDE_BIN, "-p", "--model", SUMMARY_MODEL, "--output-format", "text"],
                input=prompt, capture_output=True, text=True, timeout=120,
                cwd=str(CLAUDE_CWD), env=claude_env())
            text = " ".join(proc.stdout.split())
            if text:
                project_store.set_brief(slug, text)
                log.info("brief updated for project %s (%d chars)", slug, len(text))
        except Exception:
            log.exception("brief update failed for %s", slug)

    threading.Thread(target=run, daemon=True, name="brief").start()


def refresh_summary(key: str) -> None:
    """Re-summarize a thread in the background after a turn completes."""
    if not SUMMARY_MODEL:
        return

    def run():
        try:
            summaries.summarize_one(store, key, binary=CLAUDE_BIN,
                                    model=SUMMARY_MODEL, env=claude_env())
        except Exception:
            log.exception("summary refresh failed for %s", key)

    threading.Thread(target=run, daemon=True, name="summarizer").start()


# --- Plain-English Needs-you cards ---------------------------------------------
# A task's card (plain.py) is written once, in the background, by the cheap
# summary model when it turns up on Needs you without one written from what
# it says now: a new item, or one reworded. One writer at a time, one card at
# a time; a card the model could not write is tried again after an hour, not
# on every poll. The page shows the kind's own words meanwhile.
PLAIN_RETRY_S = 3600
_plain_lock = threading.Lock()
_plain_want: "OrderedDict[str, tuple]" = OrderedDict()   # task id -> (kind, section)
_plain_failed: dict = {}                                   # card key -> when it failed
_plain_busy = False


def want_plain(items) -> int:
    """Ask for cards for the Needs-you items still showing the kind's own
    words. Returns how many were newly asked for."""
    global _plain_busy
    if not SUMMARY_MODEL:
        return 0
    now, n = time.time(), 0
    with _plain_lock:
        for it in items or ():
            tid, kind = it.get("id") or "", it.get("kind") or ""
            if not (it.get("plain") or {}).get("pending") or kind not in plain.KIND_SAYS:
                continue
            rec = task_store.get(tid)
            if not rec or not plain.stale(rec, kind):
                continue
            if now - _plain_failed.get(plain.key_for(rec, kind), 0) < PLAIN_RETRY_S:
                continue
            if tid not in _plain_want:
                _plain_want[tid] = (kind, it.get("section") or "")
                n += 1
        if _plain_want and not _plain_busy:
            _plain_busy = True
            try:
                threading.Thread(target=_plain_writer, daemon=True, name="plain-cards").start()
            except Exception:
                _plain_busy = False        # the next poll tries again
                log.exception("could not start the plain-card writer")
        # Bounded: a failure is only remembered for its hour.
        for k in [k for k, at in _plain_failed.items() if now - at >= PLAIN_RETRY_S]:
            del _plain_failed[k]
    return n


def _plain_writer() -> None:
    global _plain_busy
    while True:
        with _plain_lock:
            if not _plain_want:
                _plain_busy = False
                return
            tid, (kind, section) = _plain_want.popitem(last=False)
        try:
            rec = task_store.get(tid)
            if not rec or not plain.stale(rec, kind):
                continue
            key = plain.key_for(rec, kind)

            def run(prompt: str) -> str:
                proc = subprocess.run(
                    [CLAUDE_BIN, "-p", "--model", SUMMARY_MODEL, "--output-format", "text"],
                    input=prompt, capture_output=True, text=True, timeout=120,
                    cwd=str(CLAUDE_CWD), env=claude_env())
                return proc.stdout

            card = plain.generate(rec, kind, run, project=rec.get("project") or "",
                                  now=time.time(), steps=section == "do")
            if card:
                task_store.set_plain(tid, card)
            else:
                with _plain_lock:
                    _plain_failed[key] = time.time()
                log.warning("plain card for %s: the model gave nothing usable", tid)
        except Exception:
            log.exception("plain card for %s failed", tid)
            with _plain_lock:
                try:
                    _plain_failed[plain.key_for(task_store.get(tid) or {}, kind)] = time.time()
                except Exception:
                    pass


def snooze_item(payload: dict, built: dict) -> dict:
    """Later on a Needs-you card: away for a day, a week, or until it changes
    (inbox.make_snooze), from `built`, the list as it stands now -- an item no
    longer on it cannot be put away."""
    iid = str(payload.get("id") or "")
    it = next((i for sec in built.get("sections") or () for i in sec["items"] if i["id"] == iid), None)
    if it is None:
        return {"ok": False, "error": "not on Needs you now; nothing to put away"}
    record, why = inbox.make_snooze(it, str(payload.get("for") or ""), time.time())
    if not record:
        return {"ok": False, "error": why}
    try:
        SNOOZES.put(iid, record)
    except OSError as e:
        return {"ok": False, "error": f"not snoozed: {e}"}
    return {"ok": True, "snooze": record,
            "note": {"day": "Snoozed for a day", "week": "Snoozed for a week",
                     "change": "Snoozed until it changes"}[record["for"]]}


# --- Terminal handoff ---------------------------------------------------------

def kill_terminal(session_id: str) -> bool:
    """Force-close an interactive `claude --resume <session_id>` process.

    Completed turns are already persisted in the session log, so this only
    loses an in-flight generation. Returns True if a process was killed.
    """
    pids = procs.session_pids(session_id)
    if not pids:
        return False
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
    deadline = time.time() + 3
    while time.time() < deadline:
        if not any(_alive(p) for p in pids):
            return True
        time.sleep(0.2)
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    return True


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def handle_session_event(payload: dict) -> dict:
    """Route for /session-event, POSTed by the global session_hook."""
    sid = payload.get("session_id")
    event = payload.get("hook_event_name")
    if not sid or event not in ("SessionStart", "SessionEnd"):
        return {}
    key = store.find_by_session(sid)
    if not key:
        return {}
    entry = store.get(key) or {}
    if not entry.get("checked_out"):
        return {}
    channel, thread_ts = key.split(":", 1)
    try:
        if event == "SessionStart":
            already_live = entry.get("terminal_live")
            store.update(key, terminal_live=True)
            if not already_live:
                app.client.chat_postMessage(
                    channel=channel, thread_ts=thread_ts,
                    text=":desktop_computer: Terminal session opened — this thread is live in the terminal.")
        else:  # SessionEnd
            store.update(key, checked_out=False, terminal_live=False)
            app.client.chat_postMessage(
                channel=channel, thread_ts=thread_ts,
                text=":leftwards_arrow_with_hook: Terminal session ended — thread reclaimed; "
                     "Slack messages run here again.")
        log.info("session event %s for %s", event, key)
    except Exception:
        log.exception("failed to handle session event for %s", key)
    return {}


# --- Files in / out ----------------------------------------------------------

def download_attachments(files: list[dict], dest_dir: Path, key: str) -> list[Path]:
    saved = []
    dest_dir.mkdir(parents=True, exist_ok=True)
    token = os.environ["SLACK_BOT_TOKEN"]
    for f in files or []:
        url = f.get("url_private_download") or f.get("url_private")
        if not url:
            continue
        name = Path(f.get("name") or f"file-{uuid.uuid4().hex[:6]}").name
        path = dest_dir / f"{int(time.time())}-{name}"
        try:
            req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
            with urllib.request.urlopen(req, timeout=60) as resp, open(path, "wb") as out:
                shutil.copyfileobj(resp, out)
            saved.append(path)
            store.add_file(key, {"name": name, "path": str(path),
                                 "direction": "in", "ts": time.time()})
        except Exception:
            log.exception("failed to download attachment %s", name)
    return saved


def upload_outbox(client, outbox: Path, channel: str, thread_ts: str, key: str) -> int:
    """Upload outbox files to the thread, then archive them for the visualizer."""
    count = 0
    archive_dir = ARTIFACTS_ROOT / key.replace(":", "__")
    for path in sorted(p for p in outbox.rglob("*") if p.is_file()):
        uploaded = False
        try:
            # Slack off: the archived copy below is the file -- recorded as
            # never uploaded, so retention keeps it (artifacts.py) and the
            # dashboard (thread, media viewer) serves it from there.
            if SLACK_ENABLED:
                client.files_upload_v2(channel=channel, thread_ts=thread_ts,
                                       file=str(path), title=path.name)
                uploaded = True
            count += 1
        except Exception:
            log.exception("failed to upload %s", path)
        try:
            archive_dir.mkdir(parents=True, exist_ok=True)
            # Marked in the name, not only the record, so retention can still
            # tell it is the only copy after the record is gone (artifacts.py).
            tag = "-" if uploaded else artifacts.UNSENT
            dest = archive_dir / f"{int(time.time())}{tag}{path.name}"
            shutil.move(str(path), dest)
            store.add_file(key, {"name": path.name, "path": str(dest),
                                 "direction": "out", "ts": time.time(),
                                 "uploaded": uploaded})
        except Exception:
            log.exception("failed to archive %s", path)
    shutil.rmtree(outbox, ignore_errors=True)
    return count


# --- Thread-context bootstrap -------------------------------------------------

def user_name(client, user_id: str) -> str:
    if user_id not in _users_cache:
        try:
            info = client.users_info(user=user_id)["user"]
            _users_cache[user_id] = info.get("profile", {}).get("display_name") or info.get("real_name") or user_id
        except Exception:
            _users_cache[user_id] = user_id
    return _users_cache[user_id]


def thread_context(client, channel: str, thread_ts: str, exclude_ts: str) -> str | None:
    """Transcript of an existing thread, for 'summarize this thread' mentions."""
    # The newest 50, not the first: replies come oldest-first, so a single page
    # of a long thread is its opening, not what was just being discussed.
    # read_tail looks at the last day first and keeps a partial read.
    try:
        msgs = backfill.read_tail(client, channel, thread_ts, keep_last=50,
                                  before=exclude_ts)
    except Exception as e:
        log.warning("could not fetch thread history (%s) — missing history scope?", e)
        return None
    lines = []
    for m in msgs:
        if m.get("ts") == exclude_ts or m.get("subtype"):
            continue
        who = "claude (this bot)" if m.get("user") == BOT_USER_ID or m.get("bot_id") else user_name(client, m.get("user", "?"))
        text = MENTION_RE.sub("", m.get("text", "")).strip()
        if text:
            lines.append(f"{who}: {text}")
    if not lines:
        return None
    transcript = "\n".join(lines)[-6000:]
    return f"Context — earlier messages in this Slack thread:\n{transcript}\n---\n"


# --- Per-channel working dirs -------------------------------------------------

def channel_name(client, channel: str) -> str | None:
    if channel not in _channels_cache:
        try:
            _channels_cache[channel] = client.conversations_info(channel=channel)["channel"].get("name", "")
        except Exception:
            _channels_cache[channel] = ""
    return _channels_cache[channel] or None


def resolve_cwd(client, channel: str) -> Path:
    if CHANNEL_DIRS:
        mapped = CHANNEL_DIRS.get(channel)
        if not mapped:
            name = channel_name(client, channel)
            if name:
                mapped = CHANNEL_DIRS.get(name)
        if mapped:
            p = Path(mapped).expanduser()
            if p.is_dir():
                return p
            log.warning("channel dir %s does not exist; using default", p)
    return CLAUDE_CWD


# --- Projects by directory -----------------------------------------------------

def file_by_directory(key: str, cwd) -> str:
    """The project this thread belongs to, filing it by directory if needed.

    A thread already filed keeps its project, and one unfiled on purpose
    (`!project none`) stays unfiled. Otherwise, a thread working inside a
    registered project's directory is that project's -- most specific wins,
    and Silkworm's scratch folder does not count as Silkworm (workspaces.py).
    Never raises: a lookup that fails files nothing rather than costing the turn.
    """
    entry = store.get(key) or {}
    if entry.get("project") or entry.get("unfiled"):
        return entry.get("project") or ""
    try:
        slug = workspaces.project_for(cwd, project_store.all(), scratch=CLAUDE_CWD)
        if slug:
            store.update(key, project=slug)
            log.info("filed thread %s under %s by its directory %s", key, slug, cwd)
        return slug
    except Exception:
        log.exception("filing %s by directory failed", key)
        return ""


def file_existing_by_directory() -> dict:
    """Once at startup: file every unfiled thread, and every unfiled task,
    whose directory is a registered project's. Through the stores, one save
    each, touching only records with no project -- so it is safe to repeat,
    and a second run files nothing."""
    records = project_store.all()
    threads = store.all()
    t = store.file_under(workspaces.threads_to_file(threads, records, scratch=CLAUDE_CWD))
    threads = store.all()                       # tasks follow their thread's new project
    k = task_store.file_under(workspaces.tasks_to_file(task_store.all(), threads, records,
                                                       scratch=CLAUDE_CWD))
    if t or k:
        log.info("filed %d thread(s) and %d task(s) under projects by directory", len(t), len(k))
    return {"threads": t, "tasks": k}


#: Where unregistered repositories are looked for: the workspace you keep
#: projects in, and Silkworm's own scratch folder, where six of them once
#: lived for weeks with nothing filed against them.
def discovery_roots() -> list:
    return [workspaces.ROOT, CLAUDE_CWD]


def unregistered_repos() -> list[str]:
    return workspaces.unregistered(discovery_roots(), project_store.all())


def _project_filer() -> None:
    """Startup pass: file existing threads and tasks by directory, and say
    which repositories in the workspace no project covers."""
    try:
        file_existing_by_directory()
    except Exception:
        log.exception("filing existing threads by directory failed")
    try:
        found = unregistered_repos()
        if found:
            log.warning("unregistered repos (no project covers them): %s", ", ".join(found))
    except Exception:
        log.exception("looking for unregistered repos failed")


def new_project_from_thread(key: str, arg: str) -> str:
    """`!project new ...`: make or adopt the project, register it, and move
    this thread into it. Returns the reply."""
    try:
        want = workspaces.parse_new(arg)
    except ValueError as e:
        return f":warning: {e}"
    # A turn in flight writes the directory it started in back when it ends,
    # which would quietly undo the move below. Commands take no thread lock,
    # so the check is here.
    if key in RUNNING or (store.get(key) or {}).get("pending"):
        return (":hourglass_flowing_sand: This thread has a turn running. Send "
                "`!project new` again once it has finished, so the move sticks.")
    try:
        done = workspaces.create(want["name"], project_store, path=want["path"],
                                 purpose=want["purpose"], github=want["github"],
                                 adopt=want["adopt"], owner=GITHUB_OWNER)
    except workspaces.Refused as e:
        return f":warning: Not created: {e}"
    except Exception as e:
        log.exception("creating project %r failed", want["name"])
        return f":warning: Creating it failed: {e}"
    entry = store.get(key) or {}
    moved = {"project": done["slug"], "cwd": done["cwd"], "unfiled": False}
    if entry.get("session_id") and entry.get("cwd") != done["cwd"]:
        # A session lives with the directory it ran in, and --resume from
        # another one cannot find it. Retired the way a lost one is -- the id
        # kept -- so the next turn starts there fresh, with the thread's
        # recent messages as its context.
        moved.update(session_id=None, previous_sessions=(
            (entry.get("previous_sessions") or []) + [entry["session_id"]])[-10:])
        store.add_event(key, "moved", f"into project {done['slug']} at {done['cwd']}")
    store.update(key, **moved)
    text = workspaces.describe(done) + "\nThis thread is filed under it and now works there."
    if not want["github"] and not done["repo"]:
        text += ("\nIt has no GitHub repository. `!project github create` makes a "
                 "private one and pushes to it, if you want that.")
    return text


def file_thread_under(key: str, name: str) -> str:
    """`!project <name>`: file this thread under a project, making the project
    on first use. Returns the reply.

    Filing never changes an existing project's scope: the thread's directory
    only seeds a project this call creates. The thread moves to where the
    project works -- a repo-less project's own home (whose CLAUDE.md only
    loads if the thread runs there), or a repo-backed one's checkout.
    """
    entry = store.get(key) or {}
    # Created on first use: needing to define a project before filing
    # anything is how a task system stops getting used.
    cwd = entry.get("cwd")
    proj = project_store.ensure(name, initial={"scope": {"cwd": cwd}} if cwd else None)
    slug = proj["slug"]
    home = project_store.home(slug, create=True)
    if home:
        where = str(home)
    else:
        # Repo-backed: home() is None because the directory is yours, not
        # because there is nowhere to go.
        where = (project_store.scope_for(slug) or {}).get("cwd") or ""
        if where and not Path(where).is_dir():
            where = ""
    moved = {"project": slug, "unfiled": False}
    if where and where != entry.get("cwd"):
        moved["cwd"] = where
        if entry.get("session_id"):
            # --resume cannot find a session from another directory; retire it
            # the way `!project new` does, id kept.
            moved.update(session_id=None, previous_sessions=(
                (entry.get("previous_sessions") or []) + [entry["session_id"]])[-10:])
        store.add_event(key, "moved", f"into project {slug} at {where}")
    store.update(key, **moved)
    return (f":card_index_dividers: Filed under *{proj['title']}* "
            f"(`{slug}`). Tasks from this thread inherit it.")


def github_for_thread_project(key: str) -> str:
    """`!project github`: a private GitHub repository for this thread's
    project, made only because it was asked for. Returns the reply."""
    slug = (store.get(key) or {}).get("project") or ""
    rec = project_store.get(slug) if slug else None
    if not rec:
        return "File this thread under a project first: `!project <name>`."
    cwd = (rec.get("scope") or {}).get("cwd") or ""
    if not cwd or not Path(cwd).is_dir():
        return f"*{slug}* has no directory to publish."
    url, note = workspaces.github_repo(cwd, rec["title"], owner=GITHUB_OWNER)
    if not url:
        return f":warning: {note}"
    ident = repos.identity(cwd)
    if ident.startswith("github.com/"):
        project_store.ensure(slug, scope={**project_store.scope_for(slug), "repo": ident})
    return f":octocat: Private repository for *{rec['title']}*: {url}"


# --- Commands -----------------------------------------------------------------

HELP = """*Commands* (send inside a thread):
• `!reset` / `!new` — start this thread's session over
• `!model <alias>` — switch this thread's model (`opus`, `sonnet`, `haiku`, …); `!model reset` for default
• `!stop` — kill the currently running turn in this thread
• `!learn do|avoid|note <text>` — add a learning for threads in this dir; prefix `global` for everywhere
• `!learnings` — show learnings that apply to this thread
• `!unlearn <id>` — remove a learning
• `!terminal` — check this thread out to your terminal (Slack messages held until you're done)
• `!back` — reclaim a checked-out thread for Slack
• `!takeover` — force-close the live terminal session and reclaim the thread
• `!stats` — this thread's session info (model, turns, cost)
• `!sessions` — list all active thread sessions
• `!help` — this message
• `!operator` — make this thread the operator's home: Silkworm's head agent, which works the routine pile (and sweeps daily); `!operator where` says which thread it is
• `!approve <accept|release|publish|trader-config|delete> <task id or project>` — let the operator do that one held-back thing, once (within a day); `!approve` lists what is approved. Never needed: tell the operator in its thread, or say yes to its plan (a trader live-config landing or publish lifts on a yes to its entry, or your message naming it: `land tsk_…`)
• `!project <name>` — file this thread's tasks under a project
• `!project github create` — make a private GitHub repo for this thread's project and push it
• `!project archive|unarchive [name]` — take a project (and its tasks and threads) off the board, inbox, pickers and digest, or bring it back
• `!project retire [name]` — archive it and dismiss its open tasks (shows them first)
• `!project new <Name> [path] [--github] [--adopt] -- <purpose>` — make (or adopt) a project's directory, git repo and CLAUDE.md, register it, and move this thread there; `--github` also creates a private GitHub repo
• `!release <project>` — what is ready to release, per target (nothing ships)
• `!release <project> <target|all> [patch|minor|major|x.y.z]` — release it, dependencies first
• `!deploy` — `silkworm deploy --after-turn` for this checkout's main: the full suite, then a restart onto it once nothing is running (nothing, if the bot already runs main); the outcome is posted here
Attach files to a message and Claude can read them; files Claude produces get uploaded back here.
"""


#: One !deploy at a time while its checks run (the full suite, minutes); once
#: handed off, `silkworm deploy`'s own lock says a deploy is pending.
_deploy_asking = threading.Lock()
#: How long !deploy waits for `deploy --after-turn`'s checks before saying so.
DEPLOY_CHECK_S = 45 * 60
#: Never handed to the deploy: the bot's own credentials. It talks to the bot
#: over localhost, and its suite has no business seeing them.
_DEPLOY_SECRET = re.compile(r"^(SLACK_|ANTHROPIC_|CLAUDE_CODE_OAUTH|GMAIL_|GITHUB_TOKEN|GH_TOKEN)")
_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def deploy_env(key: str) -> dict:
    """What `!deploy`'s `silkworm deploy --after-turn` runs with: a turn's
    environment in `key` (so it waits for that thread's turn and posts there),
    without the bot's credentials."""
    env = claude_env(key)
    for k in list(env):
        if _DEPLOY_SECRET.match(k):
            del env[k]
    return env


def _deploy_run(argv, env):
    """Run `deploy --after-turn` in its own process group, so a timeout stops
    its test suite too and not only bin/silkworm (the handed-off deploy has
    left that group by then: it starts a session of its own)."""
    proc = subprocess.Popen(argv, cwd=str(BASE_DIR), env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, start_new_session=True)
    try:
        out, err = proc.communicate(timeout=DEPLOY_CHECK_S)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGTERM)
        proc.communicate()
        raise
    return subprocess.CompletedProcess(argv, proc.returncode, out, err)


def deploy_noop_refusal(rev: dict) -> str:
    """Why !deploy would be a no-op, or "" if it may go ahead.

    Only a known `current` refuses: the running revision is main's HEAD, so
    the full suite and a restart would change nothing. `stale` is what a
    deploy is for, and `unknown` (no answer, or a dirty boot whose code
    exists nowhere on disk) is not "nothing to deploy" -- a deploy onto a
    clean commit is exactly what settles it. Whether anything is running is
    the deploy's own wait, not a reason to refuse here."""
    rev = rev or {}
    if rev.get("state") != "current":
        return ""
    return (f":white_check_mark: Nothing to deploy: the bot is already running main "
            f"({(rev.get('head') or '')[:8] or 'its HEAD'}).")


def deploy_command(key: str, post, runner=None, revision_now=None) -> str:
    """`!deploy`: `silkworm deploy --after-turn`, as the operator would run
    it, for this thread -- the dashboard's alert asks for it in the operator's
    thread. Returns the immediate reply; the checks (the full suite) run off
    the Slack handler and what they came to is posted through `post`. The
    deploy itself then waits for quiet, restarts onto main and posts its own
    outcome in this thread (bin/silkworm)."""
    if not _deploy_asking.acquire(blocking=False):
        return ":hourglass: A deploy asked for with !deploy is still running its checks."
    try:
        # Fresh, not the dashboard's 30s memo: a landing just now must count.
        nothing = deploy_noop_refusal((revision_now or (lambda: revision.state(BASE_DIR, REVISION, ttl=0)))())
    except Exception:
        log.exception("!deploy could not read the revision")
        nothing = ""
    if nothing:
        _deploy_asking.release()
        return nothing
    run = runner or _deploy_run

    def go():
        try:
            r = run([SILKWORM_BIN, "deploy", "--after-turn"], deploy_env(key))
            lines = [ln.strip() for ln in _ANSI.sub("", (r.stdout or "") + (r.stderr or "")).splitlines()
                     if ln.strip()]
            said = "\n".join(lines[-8:]) or "(it said nothing)"
            post((":rocket: Deploy handed off:\n" if r.returncode == 0
                  else ":x: Not deploying:\n") + f"```\n{said[-3000:]}\n```")
        except subprocess.TimeoutExpired:
            post(f":warning: The deploy's checks ran past {DEPLOY_CHECK_S // 60} minutes and were "
                 "stopped; nothing was handed off (logs/deploy-after-turn.log)")
        except Exception as e:
            log.exception("!deploy failed")
            post(f":x: Could not start the deploy: {e}")
        finally:
            _deploy_asking.release()

    threading.Thread(target=go, daemon=True, name="deploy-ask").start()
    return (":hourglass_flowing_sand: Deploying main after this turn: the checks (the full suite) "
            "run first, then it waits until nothing is running, restarts and confirms. "
            "What happens is posted here.")


#: Projects with a release in progress, so a second !release waits its turn.
_releasing: set[str] = set()
_releasing_guard = threading.Lock()


#: The start of release_command's reply when it did start a release.
RELEASE_STARTED = ":rocket:"


def release_drain_refusal() -> str:
    """Why no release may start now, or "" if one may.

    A deploy drains before it restarts, and the restart kills a release's
    daemon thread wherever it is: migrations pushed and functions not
    deployed, or a tag pushed and the targets after it never run. So while a
    drain is in force no release starts -- asked under `_releasing_guard`, so
    a release either was refused or is in `_releasing`, which the drain waits
    on (drain.busy)."""
    if DRAIN.remaining() <= 0:
        return ""
    why = DRAIN.reason()
    return (f"a deploy is draining the bot{f' ({why})' if why else ''}, and a restart "
            "would cut a release off part-way; nothing was released -- retry once "
            "the deploy has restarted it")


def release_checkout(slug: str) -> tuple[str, str]:
    """(repo, base) a project releases from: its own checkout, on its base
    branch (the project's, as it stands now; "main" when it names none). An
    empty repo when it has none to release from. The one reader of a project's
    base for every way of releasing -- `!release`, the dashboard, the board."""
    scope = project_store.scope_for(slug) or {}
    repo = scope.get("cwd") or ""
    if not repo or not worktrees.is_repo(repo):
        repo = ""
    return repo, scope.get("branch") or "main"


def release_command(arg: str, post, then=None) -> str:
    """`!release <project> [<target|all> [level]]`. Returns the immediate
    reply; the plan or the release itself runs off the Slack handler (a
    migration dry run or a deploy takes longer than Slack will wait) and
    reports through `post`. `then(ok)` is called when a release it started
    ends -- see run_release -- and never if it started none."""
    parts = arg.split()
    if not parts:
        return ("Usage: `!release <project>` to see what is ready, or "
                "`!release <project> <target|all> [patch|minor|major|x.y.z]` to release it.")
    slug = parts[0].lower()
    repo, base = release_checkout(slug)
    if not repo:
        return f"`{slug}` has no repository to release from."
    try:
        targets = releases.load(repo)
    except releases.ReleaseError as e:
        return f":warning: `{slug}`'s release.toml: {e}"
    if not targets:
        return (f"`{slug}` has no release targets. Merging is its release; add "
                f"`.silkworm/release.toml` to its repo to give it some.")
    if len(parts) == 1:
        threading.Thread(target=release_plan, args=(slug, repo, post),
                         daemon=True, name=f"plan-{slug}").start()
        return f":mag: Working out what `{slug}` has ready to release…"
    names = None if parts[1] == "all" else [parts[1]]
    level = parts[2] if len(parts) > 2 else "patch"
    if level not in releases.LEVELS and not releases.parse(level):
        return f"`{level}` is not patch, minor, major or a version like 1.2.0."
    with _releasing_guard:
        if slug in _releasing:
            return f"A release of `{slug}` is already running."
        refused = release_drain_refusal()
        if refused:
            return f":hourglass: Not releasing `{slug}`: {refused}."
        _releasing.add(slug)
    threading.Thread(target=run_release, args=(slug, repo, base, names, level, post),
                     kwargs={"then": then}, daemon=True, name=f"release-{slug}").start()
    return f"{RELEASE_STARTED} Releasing `{slug}` ({'everything pending' if names is None else names[0]}, {level})…"


def release_plan(slug: str, repo, post) -> None:
    """What `!release <project>` shows: per target, what is pending and what
    version it would become -- and, where a target has one, the output of its
    preview, so a migration is read before it is applied."""
    try:
        targets = releases.load(repo)
        lines = [f"*Ready to release in `{slug}`*"]
        for name, t in targets.items():
            commits = releases.pending(repo, t)
            last = releases.last_release(repo, t)[0] or "never released"
            if not commits:
                lines.append(f"• *{name}*: nothing since `{last}`")
                continue
            nxt = releases.fmt(releases.next_version(repo, t, "patch"))
            lines.append(f"• *{name}*: {len(commits)} change{'s' if len(commits) != 1 else ''} "
                         f"since `{last}` → `{name}/v{nxt}` as a patch "
                         f"({'tag' if t['ship'] == 'tag' else 'deploys from here'})"
                         + (f", after {', '.join(t['after'])}" if t["after"] else ""))
            lines += [f"    `{c[:90]}`" for c in commits[:5]]
            if len(commits) > 5:
                lines.append(f"    …and {len(commits) - 5} more")
            for step in releases.preview(repo, name):
                lines.append(f"    _preview_ `{step['command']}`:\n```\n"
                             f"{step['output'].strip()[-800:] or '(no output)'}\n```")
        lines.append("Release with `!release " + slug + " <target|all> [patch|minor|major|x.y.z]`.")
        post("\n".join(lines))
    except Exception as e:
        log.exception("release plan for %s failed", slug)
        post(f":warning: Could not work out the release plan: {e}")


def run_release(slug: str, repo, base: str, names, level: str, post,
                then=None, levels=None, expect: str = "") -> list[dict]:
    """Release in dependency order, stopping at the first failure. Holds the
    repo guard throughout, so a landing cannot move the base mid-release.

    `then(ok)` is told at the end whether it shipped: True only if something
    was released and nothing failed. "Nothing to release" is not success --
    whoever asked for a release did not get one, and should look.

    `levels` is a per-target choice ({target: level}) over `level`, from the
    dashboard; `expect` is the fingerprint of the plan a person confirmed, and
    the release only goes ahead if what it is about to ship still matches it
    -- checked here, under the guard, rather than only when it was asked for.
    """
    done = []
    ok = False
    try:
        with repo_guard(str(repo)):
            steps = release_steps(repo, names, level, levels)
            if expect and releases.fingerprint(slug, repo, base, steps) != expect:
                post(f":warning: What `{slug}` would ship changed after it was confirmed "
                     "(something landed, or a version moved). Nothing was released; "
                     "look at the plan again.")
                return done
            if not steps:
                post(f"`{slug}` has nothing to release.")
                return done
            for step in steps:
                name = step["target"]
                if not step["commits"]:
                    # Asked for by name and nothing to ship: say so, or the
                    # thread shows "Releasing…" and then nothing at all.
                    post(f"*{name}* has nothing to release since its last tag.")
                    continue
                try:
                    r = releases.release(repo, name, step["level"], base)
                except releases.ReleaseError as e:
                    post(f":x: *{name}* not released: {e}. Stopping here.")
                    return done
                done.append(r)
                if not r["released"]:
                    tail = next((s["output"] for s in reversed(r["steps"]) if not s["ok"]), "")
                    post(f":x: *{name}* not released: {r.get('error')}. Stopping here."
                         + (f"\n```\n{tail.strip()[-900:]}\n```" if tail else ""))
                    return done
                post(f":white_check_mark: *{name}* released as `{r['tag']}` "
                     f"({len(r['commits'])} change{'s' if len(r['commits']) != 1 else ''}).")
            ok = bool(done)
    except Exception as e:
        log.exception("release of %s failed", slug)
        post(f":warning: The release of `{slug}` errored: {e}")
    finally:
        with _releasing_guard:
            _releasing.discard(slug)
        # What is ready to release just changed; the board's cached plans
        # would otherwise offer Release… on it for another minute.
        _board_releases.clear()
        if then:
            try:
                then(ok)
            except Exception:
                log.exception("after releasing %s", slug)
    return done


def release_steps(repo, names, level: str = "patch", levels=None) -> list[dict]:
    """The release plan with each step's level resolved: `level` for the whole
    release, overridden per target by `levels` ({target: level}).

    Major and explicit versions are for one target named on its own, the rule
    `releases.plan` applies to `!release all major`: it is a decision about one
    thing, and the targets pulled in to go first stay at what they were given.
    """
    levels = {k: str(v).strip() for k, v in (levels or {}).items() if str(v or "").strip()}
    for name, lvl in levels.items():
        if lvl not in releases.LEVELS and not releases.parse(lvl):
            raise releases.ReleaseError(
                f"`{lvl}` is not patch, minor, major or a version like 1.2.0")
        if (lvl == "major" or releases.parse(lvl)) and list(names or []) != [name]:
            raise releases.ReleaseError(
                f"{lvl} is for releasing {name} on its own, not alongside other targets")
    targets = releases.load(repo)
    steps = releases.plan(repo, names, level)
    for step in steps:
        lvl = levels.get(step["target"])
        if lvl and step["commits"]:
            t = targets[step["target"]]
            v = releases.fmt(releases.next_version(repo, t, lvl))
            step.update(level=lvl, version=v, tag=f"{releases.tag_prefix(t)}{v}")
    return steps


#: The last release started from the dashboard or the board, per project: what
#: it has said so far, for the dashboard to poll. In memory on purpose -- a
#: restart kills a release with it, and the release's thread keeps the record.
_release_runs: dict[str, dict] = {}


def release_allowed(by: str) -> bool:
    """Whether `by` may release. A click on the Slack board names its user,
    who must be on the allowlist, as for every other command; the dashboard
    is loopback-only and trusted like the rest of these routes."""
    if (by or "").startswith("slack:"):
        return not ALLOWED_USERS or by.split(":", 1)[1] in ALLOWED_USERS
    return True


def _release_names(raw) -> list[str] | None:
    """Targets as a route receives them: a list, or nothing / "all" for
    everything pending."""
    if isinstance(raw, str):
        raw = [] if raw.strip().lower() in ("", "all") else [raw]
    names = [str(n).strip() for n in (raw or []) if str(n).strip()]
    return names or None


def release_offer(slug: str, names=None, levels=None, level: str = "patch") -> dict:
    """What a release of `slug` would do, for a person to confirm: per target
    what is pending and the versions it could take; the steps of this
    release in order; the exact effects on production; why it cannot go
    ahead, if it cannot; and `confirm`, the fingerprint a start must carry.

    Runs nothing but git (ready() fetches origin). Never a preview or a ship
    command -- those are the `preview` action and the release itself.

    `level` is for the whole release, as `!release <project> all <level>`;
    `levels` overrides it per target (see release_steps).
    """
    repo, base = release_checkout(slug)
    if not repo:
        return {"ok": False, "error": f"{slug} has no repository to release from"}
    try:
        targets = releases.load(repo)
        if not targets:
            return {"ok": False, "error": f"{slug} has no release targets"}
        steps = release_steps(repo, names, level, levels)
        rows = []
        for name in releases.order(targets, list(targets)):
            t = targets[name]
            commits = releases.pending(repo, t)
            versions = {}
            for lvl in releases.LEVELS:
                try:
                    versions[lvl] = releases.fmt(releases.next_version(repo, t, lvl))
                except releases.ReleaseError:
                    versions[lvl] = None
            rows.append({"target": name, "ship": t["ship"], "after": t["after"],
                         "last": releases.last_release(repo, t)[0] or "",
                         "pending": len(commits), "commits": commits[:5],
                         "versions": versions, "preview": t["preview"],
                         "describe": t.get("describe") or ""})
    except releases.ReleaseError as e:
        return {"ok": False, "error": str(e)}
    with _releasing_guard:
        running = slug in _releasing
    shipping = [s for s in steps if s["commits"]]
    blocked = (f"a release of {slug} is already running" if running
               else releases.ready(repo, base)
               or ("" if shipping else "nothing is pending for "
                   + (", ".join(names) if names else "any target"))
               or "")
    effects = [line for s in shipping
               for line in releases.effects(repo, targets[s["target"]], s, base)]
    return {"ok": True, "slug": slug, "base": base, "level": level, "targets": rows,
            "steps": [{"target": s["target"], "level": s["level"], "version": s["version"],
                       "tag": s["tag"], "commits": len(s["commits"])} for s in steps],
            "effects": effects, "blocked": blocked, "running": running,
            "confirm": "" if blocked else releases.fingerprint(slug, repo, base, steps)}


def release_thread(slug: str, by: str):
    """A post function for a release started away from a thread: the first
    line opens a thread in the home channel, the rest go under it, so the
    release has the same record `!release` leaves where it was typed."""
    where = {}

    def post(text: str) -> None:
        channel = home_channel()
        if not channel:
            return
        if not where:
            key = post_home(f":rocket: *Release* — `{slug}` (from {by or 'the dashboard'})",
                            f"Release {slug}")
            where["ts"] = key.split(":", 1)[1]
        app.client.chat_postMessage(channel=channel, thread_ts=where["ts"], text=text)
    return post


def start_release(slug: str, names, levels, confirm: str, by: str, post=None,
                  level: str = "patch") -> dict:
    """Start a release a person confirmed. The same run_release `!release`
    uses, under the same one-at-a-time rule, after the same refusals --
    and only with the fingerprint of the plan that was shown (release_offer),
    so a release is never started without its confirmation, nor with one for
    something other than what would now ship."""
    if not release_allowed(by):
        return {"ok": False, "error": "only people on the bot's allowlist can release"}
    offer = release_offer(slug, names, levels, level)
    if not offer["ok"]:
        return offer
    if offer["blocked"]:
        return {"ok": False, "error": offer["blocked"], "offer": offer}
    if not confirm:
        return {"ok": False, "error": "a release needs its confirmation: read what "
                                      "will reach production, then confirm it"}
    if confirm != offer["confirm"]:
        return {"ok": False, "offer": offer,
                "error": "what would ship has changed since it was confirmed; look again"}
    repo, base = release_checkout(slug)
    with _releasing_guard:
        if slug in _releasing:
            return {"ok": False, "error": f"a release of {slug} is already running"}
        refused = release_drain_refusal()
        if refused:
            return {"ok": False, "error": refused}
        _releasing.add(slug)
    run = {"slug": slug, "by": by, "started": time.time(), "finished": None,
           "effects": offer["effects"], "lines": [], "released": [], "ok": None}
    _release_runs[slug] = run
    tell = post or release_thread(slug, by)
    shipping = sum(1 for s in offer["steps"] if s["commits"])

    def say(text: str) -> None:
        run["lines"].append(text)
        try:
            tell(text)
        except Exception:
            log.exception("could not post the release of %s to its thread", slug)

    def go() -> None:
        try:
            say(f":rocket: Releasing `{slug}`, confirmed by {by or 'the dashboard'}:\n"
                + "\n".join(f"• {e}" for e in offer["effects"]))
            done = run_release(slug, repo, base, names, level, say,
                               levels=levels, expect=confirm)
            run["released"] = [r["tag"] for r in done if r.get("released")]
            run["ok"] = len(run["released"]) == shipping
        except Exception as e:                  # run_release reports its own
            log.exception("release of %s failed to run", slug)
            run["ok"] = False
            run["lines"].append(f":warning: {e}")
        finally:
            # Not _releasing: run_release frees it in its own finally, and a
            # second discard here could free a release started in between.
            run["finished"] = time.time()
    try:
        threading.Thread(target=go, daemon=True, name=f"release-{slug}").start()
    except Exception as e:
        with _releasing_guard:
            _releasing.discard(slug)
        return {"ok": False, "error": f"could not start: {e}"}
    return {"ok": True, "run": dict(run, lines=list(run["lines"]))}


def releasable_projects() -> list[dict]:
    """Projects with something ready to release, from the board's cached plans
    (git only, no fetch): what the Slack board offers a Release… on."""
    out = []
    for p in project_store.all():
        if p.get("archived"):
            continue
        rel = board_release(p["slug"]) or {}
        ready_ = [t for t in rel.get("targets") or [] if t.get("commits")]
        if ready_ and not rel.get("error"):
            out.append({"slug": p["slug"], "title": p.get("title") or p["slug"],
                        "targets": ready_})
    return out


def handle_releases(payload: dict) -> dict:
    """Route for /releases — releasing from the dashboard and the Slack board
    (localhost-trusted; a Slack click names its user, see release_allowed).

    `plan` says what would ship and returns the confirmation fingerprint;
    `preview` runs one target's preview commands (a migration dry run) and
    nothing else; `start` releases, given that fingerprint; `status` is the
    last started release's progress, for polling. `level` (patch, minor or
    major; default patch) is the whole release's, as `!release <project> all
    <level>`, and a start must carry the one its plan was shown at -- the
    fingerprint covers it. Not /release: that route
    frees a wedged thread.
    """
    action = payload.get("action", "plan")
    # Asked only of a request made from inside a turn (the CLI stamps those);
    # the dashboard and your own CLI never carry the stamp.
    payload.pop("_user_grant", None)
    if payload.get("caller_role") or payload.get("caller_thread"):
        refused = operator_refused("releases", action, payload)
        if refused:
            return refused
    slug = (payload.get("slug") or "").strip().lower()
    if action == "list":
        return {"ok": True, "projects": releasable_projects()}
    if not project_store.get(slug):
        return {"ok": False, "error": f"unknown project {slug!r}"}
    names = _release_names(payload.get("targets"))
    levels = payload.get("levels") if isinstance(payload.get("levels"), dict) else None
    level = str(payload.get("level") or "patch").strip().lower()
    if level not in releases.LEVELS:
        return {"ok": False, "error": f"`{level}` is not patch, minor or major"}
    if action == "plan":
        return release_offer(slug, names, levels, level)
    if action == "preview":
        target = (payload.get("target") or "").strip()
        repo, _ = release_checkout(slug)
        try:
            if not repo or target not in releases.load(repo):
                return {"ok": False, "error": f"{slug} has no target {target!r}"}
            with _releasing_guard:
                if slug in _releasing:
                    return {"ok": False, "error": f"a release of {slug} is running"}
            return {"ok": True, "target": target, "steps": releases.preview(repo, target)}
        except releases.ReleaseError as e:
            return {"ok": False, "error": str(e)}
    if action == "start":
        return start_release(slug, names, levels, (payload.get("confirm") or "").strip(),
                             str(payload.get("by") or "dashboard"), level=level)
    if action == "status":
        run = _release_runs.get(slug)
        with _releasing_guard:
            running = slug in _releasing
        return {"ok": True, "running": running,
                "run": dict(run, lines=list(run["lines"])) if run else None}
    return {"ok": False, "error": f"unknown action {action!r}"}


def handle_command(cmd: str, key: str, say, thread_ts: str) -> bool:
    """Returns True if the message was a command (already handled)."""
    lower = cmd.lower()
    if lower in ("!help", "!commands"):
        say(text=HELP, thread_ts=thread_ts)
    elif lower.startswith("!operator"):
        say(text=operator_command(cmd[len("!operator"):].strip(), key), thread_ts=thread_ts)
    elif lower.startswith("!brief"):
        arg = cmd[len("!brief"):].strip()
        slug = (store.get(key) or {}).get("project", "")
        if not slug:
            say(text="This thread isn't filed under a project — `!project <name>` first.",
                thread_ts=thread_ts)
        elif not arg:
            brief = project_store.brief_for(slug)
            say(text=(f":card_index_dividers: *{slug}* brief:\n{brief}" if brief
                      else f"No brief for *{slug}* yet. It writes itself as tasks "
                           "complete, or set one with `!brief <text>`."),
                thread_ts=thread_ts)
        elif arg.lower() in ("clear", "none"):
            project_store.set_brief(slug, "")
            say(text=f"Brief cleared for *{slug}*.", thread_ts=thread_ts)
        else:
            project_store.set_brief(slug, arg)
            say(text=f":card_index_dividers: Brief set for *{slug}*. "
                     "Tasks filed here will start with it.", thread_ts=thread_ts)
    elif lower.startswith("!project"):
        arg = cmd[len("!project"):].strip()
        entry = store.get(key) or {}
        if not arg:
            current = entry.get("project") or ""
            listing = ", ".join(f"`{p['slug']}`" for p in project_store.all(False)) or "none yet"
            say(text=(f"This thread files tasks under `{current}`." if current
                      else "This thread isn't filed under a project.")
                     + f"\nProjects: {listing}\n"
                       "`!project <name>` to file it here, `!project none` to unfile.",
                thread_ts=thread_ts)
        elif arg.lower() in ("none", "off", "clear"):
            # Remembered, so the thread's directory does not file it straight
            # back under the project it was taken out of.
            store.update(key, project="", unfiled=True)
            say(text="Unfiled — new tasks from this thread won't belong to a project.",
                thread_ts=thread_ts)
        elif (arg.lower() == "new" or arg.lower().startswith("new ")) \
                and not project_store.get(project_store.slug_for(arg)):
            # A project already called "New Something" is still filed under
            # by name; only an unknown "new ..." is a request to make one.
            say(text=new_project_from_thread(key, arg[3:].strip()), thread_ts=thread_ts)
        elif arg.lower().split()[0] in ("archive", "unarchive", "retire") \
                and not project_store.get(project_store.slug_for(arg)):
            say(text=shelve_from_slack(entry, arg), thread_ts=thread_ts)
        elif arg.lower() == "github" or arg.lower().startswith("github "):
            # Publishing is the one thing here that cannot be quietly undone,
            # so the bare word only explains; `github create` does it.
            if arg.lower().split()[1:] == ["create"]:
                say(text=github_for_thread_project(key), thread_ts=thread_ts)
            else:
                say(text="`!project github create` makes a *private* GitHub repository "
                         "for this thread's project and pushes to it.",
                    thread_ts=thread_ts)
        elif arg.lower().startswith("ideate"):
            slug = entry.get("project") or ""
            when = arg[6:].strip()
            if not slug:
                say(text="File this thread under a project first: `!project <name>`.",
                    thread_ts=thread_ts)
            elif not when:
                rec = project_store.get(slug) or {}
                cur = rec.get("ideate_at") or ""
                lenses = " → ".join(ideation.cycle(rec.get("ideate_lenses") or ()))
                say(text=(f"*{slug}* is reviewed nightly at *{cur}*, looking for "
                          f"{lenses} in turn." if cur
                          else f"*{slug}* has no nightly review. "
                               "`!project ideate 02:00` to add one."),
                    thread_ts=thread_ts)
            elif when.lower() == "lenses":
                # Asking, not setting: the bare word shows the cycle rather
                # than resetting a choice someone typed it to look at.
                rec = project_store.get(slug) or {}
                mine = ideation.cycle(rec.get("ideate_lenses") or ())
                say(text=(f"*{slug}*'s nightly review rotates {' → '.join(mine)}"
                          + ("" if rec.get("ideate_lenses") else " (the default)")
                          + ". `!project ideate lenses features,correctness` to choose, "
                          "`!project ideate lenses default` for all."),
                    thread_ts=thread_ts)
            elif when.lower().startswith("lenses "):
                # Which lenses the nightly review rotates through; "default"
                # is all of them. A typo is refused, not stored.
                say(text=set_ideate_lenses(slug, when[6:].strip())["message"],
                    thread_ts=thread_ts)
            elif when.lower() in ("off", "none", "stop", "clear"):
                project_store.ensure(slug, ideate_at="")
                say(text=f":crescent_moon: Nightly review off for *{slug}*.",
                    thread_ts=thread_ts)
            else:
                try:
                    at = projects.parse_at(when)
                except ValueError as e:
                    say(text=f":warning: {e}", thread_ts=thread_ts)
                else:
                    project_store.ensure(slug, ideate_at=at)
                    say(text=f":crescent_moon: *{slug}* will be reviewed nightly at "
                             f"*{at}*, and anything it finds lands in "
                             "*proposed* for you to accept or dismiss.",
                        thread_ts=thread_ts)
        elif arg.lower() == "test" or arg.lower().startswith("test "):
            # How this project proves its own work, for the verifier to run.
            slug = entry.get("project") or ""
            want = arg[4:].strip()
            if not slug:
                say(text="File this thread under a project first: `!project <name>`.",
                    thread_ts=thread_ts)
            elif not want:
                cur = (project_store.get(slug) or {}).get("test_cmd") or ""
                say(text=(f"*{slug}* verifies with `{cur}`." if cur
                          else f"*{slug}* has no test command, so its work is never "
                               "verified and never auto-merged."),
                    thread_ts=thread_ts)
            elif want.lower() in ("none", "off", "clear"):
                project_store.ensure(slug, test_cmd="")
                say(text=f":grey_question: *{slug}* will no longer be verified.",
                    thread_ts=thread_ts)
            else:
                project_store.ensure(slug, test_cmd=want)
                install_git_guards(slug)
                say(text=f":test_tube: *{slug}* verifies with `{want}`. Work that "
                         "fails it goes back to be fixed rather than to you.",
                    thread_ts=thread_ts)
        elif arg.lower() == "base" or arg.lower().startswith("base "):
            # Which branch this project's tasks build on. Fresh main unless a
            # project says otherwise -- the trader's research branch is
            # eighteen commits ahead of main, and building on main there would
            # silently discard all of it.
            slug = entry.get("project") or ""
            want = arg[4:].strip()
            if not slug:
                say(text="File this thread under a project first: `!project <name>`.",
                    thread_ts=thread_ts)
            elif not want:
                cur = (project_store.scope_for(slug) or {}).get("branch") or ""
                say(text=(f"*{slug}* branches from *{cur}*." if cur
                          else f"*{slug}* branches from the default branch."),
                    thread_ts=thread_ts)
            else:
                sc = project_store.scope_for(slug)
                sc["branch"] = "" if want.lower() in ("none", "default", "clear") else want
                project_store.ensure(slug, scope=sc)
                say(text=(f":herb: *{slug}* tasks now branch from *{sc['branch']}*."
                          if sc["branch"] else
                          f":herb: *{slug}* tasks branch from the default branch again."),
                    thread_ts=thread_ts)
        elif arg.lower() == "generated" or arg.lower().startswith("generated "):
            # Files this project's build rewrites, which are never uncommitted
            # work: a task checkout holding only these is released, and the
            # base checkout is not dirty over them.
            slug = entry.get("project") or ""
            want = arg[len("generated"):].strip()
            if not slug:
                say(text="File this thread under a project first: `!project <name>`.",
                    thread_ts=thread_ts)
            elif not want:
                cur = (project_store.get(slug) or {}).get("generated") or []
                say(text=(f"*{slug}* treats {', '.join(f'`{c}`' for c in cur)} as "
                          "generated, never as uncommitted work." if cur
                          else f"*{slug}* has no generated paths."),
                    thread_ts=thread_ts)
            else:
                try:
                    paths = projects.parse_paths(want)
                except ValueError as e:
                    say(text=f":warning: {e}", thread_ts=thread_ts)
                else:
                    project_store.ensure(slug, generated=paths)
                    say(text=(f":gear: *{slug}* now treats "
                              f"{', '.join(f'`{c}`' for c in paths)} as generated: "
                              "never uncommitted work, never committed by a landing."
                              if paths else
                              f":gear: *{slug}* has no generated paths now."),
                        thread_ts=thread_ts)
        elif arg.lower() == "ci" or arg.lower().startswith("ci "):
            # Whether GitHub CI gates this project's landings (ci.py): the
            # rebased commit is pushed as silkworm/<id>, and the base moves
            # only once the named workflows -- or all that run -- are green.
            slug = entry.get("project") or ""
            want = arg[2:].strip()
            if not slug:
                say(text="File this thread under a project first: `!project <name>`.",
                    thread_ts=thread_ts)
            elif not want:
                cur = (project_store.get(slug) or {}).get("ci_gate")
                say(text=(f"*{slug}* lands only once GitHub CI passes: "
                          f"{ci.describe(cur)}." if ci.parse(cur) else
                          f"*{slug}* does not wait for GitHub CI. "
                          "`!project ci all` or `!project ci Tests, Backend tests` turns it on."),
                    thread_ts=thread_ts)
            else:
                gate = ci.parse(want)
                project_store.ensure(slug, ci_gate=gate)
                say(text=(f":vertical_traffic_light: *{slug}* now lands only once GitHub "
                          f"CI passes on the rebased commit: {ci.describe(gate)}."
                          if gate else
                          f":vertical_traffic_light: *{slug}* no longer waits for GitHub CI."),
                    thread_ts=thread_ts)
        elif arg.lower() == "mail" or arg.lower().startswith("mail "):
            # The Gmail label whose mail belongs here. Defaults to the project's
            # title, so this is only needed when the label is named differently.
            slug = entry.get("project") or ""
            label = arg[4:].strip()
            if not slug:
                say(text="File this thread under a project first: `!project <name>`.",
                    thread_ts=thread_ts)
            elif label:
                project_store.ensure(slug, mail_label="" if label.lower() in
                                     ("none", "off", "clear") else label)
                say(text=f":inbox_tray: Mail labelled *{project_store.label_for(slug)}* "
                         "files its bookings and confirmations here.",
                    thread_ts=thread_ts)
            else:
                say(text=f"Drawing facts from the Gmail label "
                         f"*{project_store.label_for(slug) or '(none)'}*.",
                    thread_ts=thread_ts)
        else:
            say(text=file_thread_under(key, arg), thread_ts=thread_ts)
    elif lower in ("!reset", "!new"):
        store.drop(key)
        say(text="Session cleared — the next message in this thread starts fresh.", thread_ts=thread_ts)
    elif lower == "!stop":
        handle = RUNNING.get(key)
        if handle:
            handle.stop()
            say(text=":octagonal_sign: Stopping…", thread_ts=thread_ts)
        else:
            say(text="Nothing is running in this thread.", thread_ts=thread_ts)
    elif lower == "!deploy":
        say(text=deploy_command(key, lambda text: say(text=text, thread_ts=thread_ts)),
            thread_ts=thread_ts)
    elif lower.startswith("!release"):
        say(text=release_command(cmd[len("!release"):].strip(),
                                 lambda text: say(text=text, thread_ts=thread_ts)),
            thread_ts=thread_ts)
    elif lower.startswith("!model"):
        parts = cmd.split(None, 1)
        if len(parts) == 1:
            entry = store.get(key) or {}
            say(text=f"Current model: `{entry.get('model') or CLAUDE_MODEL or 'CLI default'}`. "
                     "Use `!model <alias>` or `!model reset`.", thread_ts=thread_ts)
        else:
            choice = parts[1].strip()
            if choice.lower() in ("reset", "default"):
                store.update(key, model=None)
                say(text="Model reset to default for this thread.", thread_ts=thread_ts)
            else:
                store.update(key, model=choice)
                say(text=f"This thread now uses `{choice}`.", thread_ts=thread_ts)
    elif lower.startswith("!learn") and not lower.startswith("!learnings"):
        entry = store.get(key) or {}
        cwd = entry.get("cwd") or str(CLAUDE_CWD)
        rest = cmd[len("!learn"):].strip()
        scope = cwd
        if rest.lower().startswith("global"):
            rest = rest[len("global"):].strip()
            scope = ""
        parts = rest.split(None, 1)
        ltype = parts[0].lower() if parts else ""
        body = parts[1].strip() if len(parts) > 1 else ""
        if ltype not in LEARNING_TYPES or not body:
            say(text="Usage: `!learn do|avoid|note <text>` (add `global` before the type "
                     "to apply everywhere). Example: `!learn avoid force-push to main`.",
                thread_ts=thread_ts)
        else:
            rec = learnings.add(ltype, body, scope, source=key)
            where = "everywhere" if not scope else f"threads under `{scope}`"
            say(text=f":brain: Learned ({ltype}, {where}): {body}\n_`{rec['id']}` — remove with "
                     f"`!unlearn {rec['id']}`. Applies to new turns in matching threads._",
                thread_ts=thread_ts)
    elif lower == "!learnings":
        entry = store.get(key) or {}
        cwd = entry.get("cwd") or str(CLAUDE_CWD)
        applic = learnings.applicable(cwd)
        if not applic:
            say(text="No learnings apply to this thread yet. Add one with "
                     "`!learn do|avoid|note <text>`.", thread_ts=thread_ts)
        else:
            lines = []
            for x in applic:
                tag = "🌍" if not x["scope"] else "📁"
                lines.append(f"{tag} *{x['type']}* — {x['text']}  `{x['id']}`")
            say(text=f"*Learnings for this thread ({len(applic)}):*\n" + "\n".join(lines),
                thread_ts=thread_ts)
    elif lower.startswith("!unlearn"):
        parts = cmd.split(None, 1)
        if len(parts) < 2:
            say(text="Usage: `!unlearn <id>` (get the id from `!learnings`).", thread_ts=thread_ts)
        elif learnings.delete(parts[1].strip()):
            say(text=":wastebasket: Removed.", thread_ts=thread_ts)
        else:
            say(text="No learning with that id.", thread_ts=thread_ts)
    elif lower in ("!terminal", "!handoff"):
        entry = store.get(key)
        if not entry or not entry.get("session_id"):
            say(text="No session in this thread yet — send a prompt first.", thread_ts=thread_ts)
        else:
            store.update(key, checked_out=True, terminal_live=False)
            cwd = entry.get("cwd", str(CLAUDE_CWD))
            say(text=(f":outbox_tray: Thread checked out to the terminal. Continue it with:\n"
                      f"```cd {cwd} && claude --resume {entry['session_id']}```\n"
                      "_Slack messages are held while it's checked out. When you exit the "
                      "terminal session the thread reclaims itself; `!back` reclaims without "
                      "the terminal, `!takeover` force-closes a live terminal session._"),
                thread_ts=thread_ts)
    elif lower == "!back":
        entry = store.get(key) or {}
        if not entry.get("checked_out"):
            say(text="This thread isn't checked out.", thread_ts=thread_ts)
        else:
            store.update(key, checked_out=False, terminal_live=False)
            say(text=":leftwards_arrow_with_hook: Thread reclaimed — Slack messages run here again.",
                thread_ts=thread_ts)
    elif lower == "!takeover":
        entry = store.get(key) or {}
        if not entry.get("checked_out"):
            say(text="This thread isn't checked out — nothing to take over.", thread_ts=thread_ts)
        else:
            killed = kill_terminal(entry.get("session_id", ""))
            store.update(key, checked_out=False, terminal_live=False)
            note = "closed the live terminal session and " if killed else "no terminal process found; "
            say(text=f":leftwards_arrow_with_hook: Took over — {note}the thread is back on Slack.",
                thread_ts=thread_ts)
    elif lower == "!stats":
        entry = store.get(key)
        if not entry:
            say(text="No session yet in this thread.", thread_ts=thread_ts)
        else:
            say(text=(f"*Session* `{entry.get('session_id', '?')[:8]}…`\n"
                      f"model: `{entry.get('model') or CLAUDE_MODEL or 'default'}` · "
                      f"cwd: `{entry.get('cwd', CLAUDE_CWD)}`\n"
                      f"turns: {entry.get('turns', 0)} · total cost: ${entry.get('cost', 0):.4f} {COST_NOTE} · "
                      f"last used {fmt_age(entry.get('updated', time.time()))}"),
                thread_ts=thread_ts)
    elif lower == "!sessions":
        entries = store.all()
        if not entries:
            say(text="No active sessions.", thread_ts=thread_ts)
        else:
            lines = []
            for k, v in sorted(entries.items(), key=lambda kv: -kv[1].get("updated", 0))[:20]:
                ch, ts = k.split(":", 1)
                name = v.get("title") or "thread"
                link = f"<{slacklinks.thread_link(ch, ts)}|{name}>"
                lines.append(f"• {link} — {v.get('turns', 0)} turns, ${v.get('cost', 0):.2f}, {fmt_age(v.get('updated', 0))}")
            say(text=f"*Active sessions ({len(entries)}):* _costs {COST_NOTE}_\n"
                     + "\n".join(lines), thread_ts=thread_ts)
    else:
        return False
    return True


# --- Main handler ---------------------------------------------------------------

#: The boot smoke test's switch (smoke.py), never set in a real install: Slack
#: is a stand-in on loopback and Socket Mode is not started, so bot.py can be
#: booted for real -- every import, store and route -- with no real token. It
#: refuses anything but a loopback stand-in, so it cannot quietly point a real
#: token somewhere else, and a deploy onto it fails its Slack check.
OFFLINE = os.environ.get("SILKWORM_OFFLINE", "") == "1"
#: The Slack switch (SLACK_ENABLED=0 in .env turns it off), read once, here.
#: Off: no Socket Mode connection, nothing posted to or read from Slack, and
#: no Slack-history recovery -- every Web API call is answered locally by
#: localslack.Client, so the dashboard is the whole interface. The tokens and
#: every thread, key and record stay as they are; turning it back on is the
#: switch and a restart. On or off, what the bot posts outside a turn is also
#: written to the thread's notes (threadnotes.py), which the dashboard draws.
SLACK_ENABLED = localslack.enabled(os.environ.get("SLACK_ENABLED"))
if not SLACK_ENABLED:
    app = App(client=localslack.Client(notes_root=BASE_DIR, live=False))
elif OFFLINE:
    _slack_api = os.environ.get("SILKWORM_SLACK_API", "").strip()
    if not _slack_api.startswith(("http://127.0.0.1:", "http://localhost:")):
        raise SystemExit("SILKWORM_OFFLINE=1 needs SILKWORM_SLACK_API on loopback")
    app = App(client=localslack.Client(notes_root=BASE_DIR, token=os.environ["SLACK_BOT_TOKEN"],
                                       base_url=_slack_api))
else:
    app = None


def start_slack(given, *, look=None, sleep=time.sleep, make=None) -> tuple:
    """(the App, its auth.test answer). Building the App asks Slack who we
    are. On 2026-12-18 the router's internet was down, so that raised;
    launchd started the bot again and it raised again -- 129 times --
    leaving no status server and no dashboard backend for the length of the
    outage. While the network is down (netstate.py), wait for it, saying so,
    instead of dying; with the network fine, wait at most
    netstate.BOOT_WAIT_ONLINE_S for Slack itself. Anything that is not the
    network (a bad token) raises at once, as before."""
    look = look or netstate.look
    make = make or (lambda: App(client=localslack.Client(
        notes_root=BASE_DIR, token=os.environ["SLACK_BOT_TOKEN"])))
    waited = 0.0          # with the network fine; an outage's own length is not counted
    while True:
        try:
            built = given if given is not None else make()
            return built, built.client.auth_test()
        except Exception as e:
            if not netstate.boot_should_wait(e):
                raise
            seen = look()
            if not netstate.down(seen["state"]) and waited >= netstate.BOOT_WAIT_ONLINE_S:
                raise
            log.warning("cannot reach Slack to start (%s); the network says %s (%s) -- "
                        "waiting for it rather than exiting", type(e).__name__,
                        seen["said"], seen["detail"])
            sleep(netstate.BOOT_RETRY_S)
            waited = waited + netstate.BOOT_RETRY_S if not netstate.down(seen["state"]) else 0.0


if SLACK_ENABLED and not OFFLINE:
    app, _AUTH = start_slack(app)
else:
    _AUTH = app.client.auth_test()
BOT_USER_ID = _AUTH["user_id"]
# The workspace URL, for linking a task to its thread from the Home tab.
TEAM_URL = _AUTH.get("url", "")

BOOTED = time.time()


def outage_summary() -> dict:
    """The open outage (none while this answers, unless one is mid-close) and
    the latest few, described -- see outages.py."""
    try:
        rows = outages.load(BASE_DIR)
    except Exception:
        log.exception("reading outages.json failed")
        return {"error": "outages.json could not be read"}
    return {"open": next((r for r in reversed(rows) if not r.get("end")), None),
            "recent": [dict(r, line=outages.describe(r)) for r in rows[-3:]]}


def slack_status(now: float | None = None) -> dict:
    """The Slack link for /status: `enabled` False when it was switched off
    (SLACK_ENABLED=0) -- off, not broken, so nothing reports it as down."""
    if not SLACK_ENABLED:
        return {"enabled": False, "connected": False, "off": True,
                "why": "SLACK_ENABLED=0: the dashboard is the interface"}
    return dict(slack.status(time.time() if now is None else now), enabled=True)


def handle_status(payload: dict) -> dict:
    """Route for /status — thread runtime state for the visualizer."""
    threads = {}
    for key, entry in store.all().items():
        threads[key] = {
            "running": key in RUNNING,
            "checked_out": bool(entry.get("checked_out")),
            "terminal_live": bool(entry.get("terminal_live")),
        }
    # "online" only ever meant "this HTTP server answered", which stayed true
    # through a seventeen-hour Slack outage. Report the link separately.
    # Reports what *this process* resolved, not what .env says now. Editing
    # .env without restarting is the normal case, and a check that reads the
    # file would call that fixed while the running bot still had the old value.
    auth = credentials.state(has_token=bool(os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")))
    auth.pop("expires_at", None)
    # Landed is not running: nothing restarts the bot when it merges onto its
    # own main, so the checkout moves on without the process. Reported as what
    # booted versus what is on disk, rather than one "version", because the
    # useful fact is the gap between them.
    # The Slack link is not the only thing that can stop while the process
    # stays up: every background loop ends for good on one escaped exception,
    # and a dead thread logs nothing further. Say which ones are gone.
    # A held runner looks exactly like an idle one from the board -- queued
    # work, not moving -- so say that it is holding, and why.
    # Where the code runs from and what the last outage was: the watchdog
    # tells a crash loop from a restart by the pid, and an outage the bot
    # could not report while it was down is reported here once it is up.
    return {"online": True, "threads": threads, "pid": os.getpid(), "booted": BOOTED,
            "code_dir": str(CODE_DIR), "live": live.read(BASE_DIR),
            "outages": outage_summary(),
            "slack": slack_status(), "auth": auth,
            "revision": revision.state(BASE_DIR, REVISION),
            "daemons": daemons.status(),
            "runner_hold": {"seconds": round(RUNNER_HOLD.remaining()),
                            "reason": RUNNER_HOLD.reason()[:160],
                            # A usage limit under way: until when, and how
                            # many turns it parked -- the dashboard's banner.
                            "limit": limit_status()},
            "drain": {"seconds": round(DRAIN.remaining()),
                      "reason": DRAIN.reason()[:160]},
            # Due, unclaimed, past the grace: a promise to check back that is
            # not being kept, and from the thread that looks like silence.
            "late_wakeups": task_store.late_wakeups(time.time()),
            # What the deploy may rely on this process for: taking over the
            # runs of the process it restarts (adopt_runs), and being told of
            # a dashboard-only deploy (handle_revision). And what this one
            # took over when it started.
            "deploy": {"adopts": True, "dashboard_only": True},
            "adopted": {k: list(v) if isinstance(v, list) else v
                        for k, v in ADOPTED.items()}}


def handle_drain(payload: dict) -> dict:
    """Route for /drain -- `silkworm deploy` readying this process to restart.

    `start` stops the runner claiming for `seconds` (capped; it lapses on its
    own), `stop` lifts it, `status` only reports. Every answer says what a
    restart now would kill, so the deploy can wait on that and name it.
    """
    action = payload.get("action") or "status"
    if action == "start":
        DRAIN.start(payload.get("seconds", drain.DEFAULT_S),
                    why=str(payload.get("why") or "deploy")[:120])
    elif action == "stop":
        DRAIN.stop()
    elif action != "status":
        return {"ok": False, "error": f"unknown action {action!r}"}
    return {"ok": True, "draining": DRAIN.remaining() > 0,
            "seconds": round(DRAIN.remaining()),
            "running": drain.busy(list(task_store.all().values()),
                                  landing=set(_landing_now),
                                  live=set(RUNNING_TASKS),
                                  releasing=set(_releasing),
                                  plans=set(_plan_runs),
                                  adoptable=adoptable_tasks()),
            # This process spools its runs: a restart takes them over, so a
            # deploy need not wait for them (adopt_runs).
            "adopts": True,
            "revision": REVISION.get("sha") or ""}


def handle_revision(payload: dict) -> dict:
    """Route for /revision -- a dashboard-only deploy saying the pinned
    checkout this process runs from has moved to `sha` without it.

    `silkworm deploy` restarts only the visualizer when nothing between the
    commit this process booted from and `sha` is anything it runs
    (deployscope.py). It is then running `sha` as surely as if it had
    restarted onto it, and says so in /status -- or every check comparing the
    running revision with main would call it stale for ever. Not on the
    deploy's word: the checkout it runs from must be at `sha`, clean, and
    the difference the dashboard's alone, by its own reading."""
    sha = str(payload.get("sha") or "").strip()
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        return {"ok": False, "error": "sha must be a full commit id"}
    if sha == REVISION.get("sha"):
        return {"ok": True, "sha": sha, "changed": False}
    if REVISION.get("dirty"):
        return {"ok": False, "error": "this process booted from uncommitted code"}
    now = revision.of(CODE_DIR)
    if now.get("sha") != sha or now.get("dirty"):
        return {"ok": False, "error": f"the checkout it runs from is at "
                                      f"{(now.get('sha') or 'nothing')[:8]}"
                                      f"{' (dirty)' if now.get('dirty') else ''}, not {sha[:8]}"}
    scope = deployscope.between(CODE_DIR, REVISION.get("booted") or REVISION.get("sha") or "",
                                sha, tree=CODE_DIR)
    if scope["scope"] == deployscope.BOT:
        return {"ok": False, "error": "it changes what the bot runs: "
                                      + (", ".join(scope["bot"][:8]) or scope.get("why", "?"))}
    before = REVISION.get("sha") or ""
    REVISION.setdefault("booted", before)
    REVISION.update(sha=sha, branch=now.get("branch") or REVISION.get("branch") or "")
    revision._cache.clear()
    log.info("revision: now %s (a dashboard-only deploy from %s; this process booted "
             "from %s)", sha[:8], before[:8], REVISION["booted"][:8])
    return {"ok": True, "sha": sha, "changed": True, "from": before}


def adoptable_tasks() -> set:
    """Tasks a restart now would not cut off: mid-run, their run spooled to
    a file the next process takes over. Not one setting up, or finishing --
    its tests, review and reply run in this process and would be lost."""
    return {tid for tid, h in list(RUNNING_TASKS.items())
            if getattr(h, "spool", None) and not h.ended.is_set() and not h.stopped}


def handle_tell(payload: dict) -> dict:
    """Route for /tell -- a line posted in a thread, as the bot.

    For `silkworm deploy --after-turn`, whose detached process outlives the
    turn that started it and has to say how the deploy went in that turn's
    thread. Localhost-only like every route here. Unlike tell_thread it
    reports a failure: the caller has somewhere else to put the message.
    """
    key = (payload.get("key") or "").strip()
    text = (payload.get("text") or "").strip()
    if not re.fullmatch(r"[A-Z0-9]+:[0-9.]+", key) or not text:
        return {"ok": False, "error": "unknown thread or empty message"}
    channel, thread_ts = key.split(":", 1)
    try:
        app.client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=text[:3900])
    except Exception as e:
        log.exception("could not post to %s", key)
        return {"ok": False, "error": f"could not post: {e}"}
    if payload.get("kind") == "deploy":
        # A deploy's result, which the owner's settings may switch off.
        PUSH.event(push.deploy_message(text, (store.get(key) or {}).get("project") or "", key))
    return {"ok": True}


#: How long /web-message waits on a !command for its replies, so the dashboard
#: can show them in the thread as Slack does. A command still going past this
#: (a release, a project with a GitHub push) keeps going; the rest of what it
#: says is in Slack.
WEB_COMMAND_WAIT_S = 8.0
#: Thread keys are a Slack channel and message ts.
THREAD_KEY_RE = re.compile(r"[A-Z0-9]+:[0-9.]+")


#: How long a repeat of a send still under way waits for the first's answer:
#: under the dashboard's own 20s wait on this route, so it answers in time.
WEB_REPEAT_WAIT_S = 15.0
#: Dashboard sends by their client id (webthread.Sends).
WEB_SENDS = webthread.Sends()
#: Asks who opened a /web-message connection (dashowner.from_visualizer).
WEB_PEER_PROBE = dashowner.Probe()


def handle_web_message(payload: dict, client=None, server=None) -> dict:
    """Route for /web-message — a message sent from the dashboard's composer.

    `dashboard_owner` -- the dashboard's word that you sent it, which opens
    your grant -- is kept only on a connection the visualizer's launchd job
    opened (dashowner.from_visualizer; `client`/`server` are the socket's two
    ends, which LocalServer reads off the connection). This port is loopback
    with no other gate, so anything else on the mini -- an agent's curl --
    could otherwise post one and act on your word. Dropped, the message still
    goes, as no one's in particular.

    Idempotent by `client_id`, an id the page gives each message: when the
    page cannot tell whether a send went through (the dashboard stopped
    waiting on a slow Slack post), it sends it again under the same id and
    gets the first send's answer -- the same thread, the same ref -- rather
    than a second thread. A repeat that arrives while the first is still
    under way waits for it (WEB_REPEAT_WAIT_S); a send that failed is
    forgotten, so a retry after a real refusal really retries. Without an id
    every send is new, as before. See deliver_web_message for the rest.
    """
    payload = dict(payload or {})
    if "dashboard_owner" in payload:
        ok, why = dashowner.from_visualizer(client, server, WEB_PEER_PROBE)
        if not ok:
            log.warning("web message: dashboard_owner dropped -- %s", why)
            payload.pop("dashboard_owner")
    cid = str(payload.get("client_id") or "")
    if not cid:
        return deliver_web_message(payload)
    if not webthread.CLIENT_ID_RE.fullmatch(cid):
        return {"ok": False, "error": "client_id must be 8-64 letters, digits, - or _"}
    first, slot = WEB_SENDS.begin(cid)
    if not first:
        answer = WEB_SENDS.wait(slot, WEB_REPEAT_WAIT_S)
        if answer is None:
            return {"ok": False, "pending": True,
                    "error": "still being sent — not confirmed yet"}
        return dict(answer, duplicate=True)
    try:
        answer = deliver_web_message(payload)
    except Exception:
        # It may have got as far as Slack: the thread can exist. Remembered
        # as unknown, not forgotten, so a repeat cannot start a second one.
        log.exception("dashboard send %s failed partway", cid)
        answer = {"ok": False, "unknown": True,
                  "error": "the bot failed partway through sending it — "
                           "look for it in the thread list"}
        WEB_SENDS.finish(cid, slot, answer, keep=True)
        return answer
    WEB_SENDS.finish(cid, slot, answer)
    return answer


#: Talk mode: the local speech service (speech_service.py, launchd
#: com.silkworm.voice) and the voice turns under way, for /voice-cancel.
VOICE_PORT = int(os.environ.get("SILKWORM_VOICE_PORT", str(voice.DEFAULT_PORT)))
SPEECH = voice.Speech(VOICE_PORT)
VOICE_TURNS = voice.Turns()
#: What each thread said aloud lately: its own voice, heard back, is dropped.
VOICE_SPOKEN = voice.Spoken()
_VOICE_ACKS: list = []


def voice_acks() -> list:
    """The pre-rendered acknowledgements, asked of the speech service once
    (and again after it was not there)."""
    if not _VOICE_ACKS:
        try:
            _VOICE_ACKS.extend(SPEECH.acks())
        except voice.SpeechError as e:
            log.warning("voice: no acknowledgements: %s", e)
    return list(_VOICE_ACKS)


def voice_vocab() -> str:
    """Whisper's prompt: the words you say to Silkworm, and every project's
    title (archived ones too: you still name them)."""
    try:
        titles = [p.get("title") or p.get("slug") for p in project_store.all()]
    except Exception:
        log.exception("voice: could not read project titles")
        titles = []
    return voice.vocab_prompt(titles)


def handle_voice(payload: dict, emit, client=None, server=None) -> None:
    """Route for /voice -- a question spoken in the dashboard's Talk mode,
    answered as speech, streamed (a LocalServer `stream` route).

    `{audio: base64 16 kHz mono WAV, key?, dashboard_owner?}`. Transcribed by
    the speech service, then sent exactly as a dashboard message is
    (deliver_web_message, so handle_prompt): into thread `key`, by default
    the operator's home thread; the same grant rules (a `dashboard_owner`
    kept only on a connection the visualizer opened, as /web-message), the
    same task, session and thread lock. What it says lands in the thread as
    a typed message does. Streams NDJSON events (voice.VoiceTurn): start {id},
    stt, ack, status, sentence {text, audio}, done {timings}. /voice-cancel
    with that id, or hanging up, stops the turn."""
    payload = dict(payload or {})
    owner = payload.get("dashboard_owner")
    if owner is not None:
        ok, why = dashowner.from_visualizer(client, server, WEB_PEER_PROBE)
        if not ok or not isinstance(owner, dict):
            log.warning("voice: dashboard_owner dropped -- %s", why)
            owner = None

    def refuse(why: str) -> None:
        emit({"stage": "done", "error": why, "timings": {}})
    try:
        wav = base64.b64decode(str(payload.get("audio") or ""), validate=True)
        voice.check_wav(wav)
    except (ValueError, binascii.Error) as e:
        return refuse(str(e) or "send audio as base64 WAV")
    key = str(payload.get("key") or "") or OPERATOR.thread()
    if not key:
        return refuse("no thread to talk in: name one, or start the operator (!operator)")
    if not THREAD_KEY_RE.fullmatch(key):
        return refuse("unknown thread")

    def deliver(text: str, hooks: dict) -> dict:
        message = {"key": key, "text": text}
        if owner:
            message["dashboard_owner"] = owner
        return deliver_web_message(message, voice_hooks=hooks)

    # What may have been sounding as you spoke: the page knows (it played
    # it, and when); a page that doesn't say gets what this thread said aloud
    # lately. A transcript of that is its own voice heard back, never sent.
    spoken = (voice.page_spoken(payload["spoken"]) if isinstance(payload.get("spoken"), list)
              else VOICE_SPOKEN.recent(key))
    turn = voice.VoiceTurn(SPEECH, emit, on_spoken=lambda text: VOICE_SPOKEN.record(key, text))
    VOICE_TURNS.add(turn)
    try:
        timings = turn.run(wav, vocab=voice_vocab(), deliver=deliver, acks=voice_acks(), spoken=spoken)
        log.info("voice turn %s in %s: %s", turn.id, key, json.dumps(timings))
    finally:
        VOICE_TURNS.remove(turn)


def handle_voice_cancel(payload: dict) -> dict:
    """Route for /voice-cancel -- stop voice turn `id` (its claude run within
    about a second; voice.VoiceTurn.stop)."""
    return {"ok": VOICE_TURNS.cancel(str((payload or {}).get("id") or ""))}


def handle_voice_audio(path: str) -> tuple:
    """GET /voice/audio/<id>.wav -- a clip the speech service made."""
    m = re.fullmatch(r"/voice/audio/([0-9a-f]{8,32})\.wav", path.split("?", 1)[0])
    if not m:
        return 404, "text/plain", b"not found"
    try:
        return 200, "audio/wav", SPEECH.audio(m.group(1))
    except voice.SpeechError as e:
        return 404, "text/plain", str(e).encode()


def deliver_web_message(payload: dict, voice_hooks: dict | None = None) -> dict:
    """One dashboard message, delivered (handle_web_message decides whether
    it is a new one).

    Localhost-only by construction (the LocalServer binds 127.0.0.1), so it is
    trusted like the machine owner: it bypasses the Slack allowlist. Not with
    your grant, though: that only on a `dashboard_owner` handle_web_message
    kept, having checked the visualizer sent it.

    Every message, prompt or !command, goes through handle_prompt -- the very
    path a Slack message takes -- so a command is handle_command's, never a
    second implementation, and a prompt is the same turn, session, task and
    thread lock whichever side sent it. The thread is the Slack thread: the
    message is posted there (webthread.echo) so the conversation reads whole
    in Slack too.

    `{new: true, text, project?, files?}` starts a thread: its first message
    is posted in the home channel as the thread's parent, and a `project` is
    filed with `!project <slug>` through handle_command before the first turn,
    so the thread inherits it exactly as one filed from Slack does.
    `{key, text, files?}` continues any thread, Slack-born or not.
    `files` are [{name, data (base64), type}], written into uploads/ the way
    Slack's file_share downloads are, and handed to the turn.

    Answers {ok, key, ref, link} at once for a prompt -- `ref` is the
    message's ts, the source_ref of the task its turn becomes, which is how
    the page follows it from sent to queued to running (handle_thread_state).
    A command is waited on (WEB_COMMAND_WAIT_S) and its replies come back.

    `voice_hooks`, from handle_voice only (a JSON caller cannot send one):
    a spoken question's hooks into its turn (handle_prompt), and
    voice_hooks["done"], set once handle_prompt has returned.
    """
    text = (payload.get("text") or "").strip()
    new = bool(payload.get("new"))
    key = "" if new else str(payload.get("key") or "")
    owner = payload.get("dashboard_owner") if isinstance(payload.get("dashboard_owner"), dict) else None
    project = str(payload.get("project") or "").strip()
    command = text.startswith("!")
    if not new and not THREAD_KEY_RE.fullmatch(key):
        return {"ok": False, "error": "unknown thread"}
    if not text and not payload.get("files"):
        return {"ok": False, "error": "empty message"}
    if command and payload.get("files"):
        return {"ok": False, "error": "a !command takes no attachments"}
    if project and not new:
        return {"ok": False, "error": "a project is chosen when a thread starts; "
                                      "in a thread, send `!project <name>`"}
    if new and command:
        return {"ok": False, "error": "start a thread with a message; !commands "
                                      "work once it exists"}
    if project and not project_store.get(project):
        return {"ok": False, "error": f"no project {project!r}"}
    try:
        decoded = webthread.decode_files(payload.get("files"))
    except webthread.Refused as e:
        return {"ok": False, "error": str(e)}
    names = [f["name"] for f in decoded]

    if new:
        channel = home_channel()
        if not channel:
            return {"ok": False, "error": "nowhere to start a thread: set "
                                          "SILKWORM_HOME_CHANNEL in .env"}
        try:
            # The page draws your message from the transcript: not a note.
            with localslack.quiet():
                resp = app.client.chat_postMessage(channel=channel,
                                                   text=webthread.echo(text, names))
        except Exception as e:
            log.exception("could not start a dashboard thread in %s", channel)
            return {"ok": False, "error": f"could not post to Slack: {e}"}
        thread_ts = resp["ts"]
        key = f"{channel}:{thread_ts}"
        # The parent is the message: there is no earlier thread to read in as
        # context, and handle_prompt reads none when the two are the same.
        msg_ts = thread_ts
    else:
        channel, thread_ts = key.split(":", 1)
        msg_ts = f"{time.time():.6f}"
    try:
        saved = webthread.write_files(UPLOADS_ROOT, key, decoded)
    except (OSError, webthread.Refused) as e:
        log.exception("could not save dashboard uploads for %s", key)
        if new:
            # Nothing will run under it, and trying again posts another: the
            # parent goes, so a retry is the only thread.
            try:
                app.client.chat_delete(channel=channel, ts=thread_ts)
            except Exception:
                log.exception("could not remove the dashboard thread %s", key)
        return {"ok": False, "error": f"could not save the files: {e}"}
    for f in saved:
        store.add_file(key, {"name": f["name"], "path": f["path"],
                             "direction": "in", "ts": time.time()})
    replies: list[str] = []
    # A command's replies come back in this answer while it is waited on, and
    # the page shows them there; what it says after the wait is a note in the
    # thread (localslack.Client), so nothing it says is Slack's alone.
    # Every reply is also a note in the thread (localslack.Client), which is
    # where the page draws it: kept, Slack or not.
    waited = [False]

    def say(text, thread_ts=thread_ts, **kwargs):
        if not waited[0]:
            replies.append(text)
        app.client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=text, **kwargs)

    if new and project:
        # Filed before the first turn, so that turn already runs where the
        # project works -- by the handler `!project` itself is.
        handle_command(f"!project {project}", key, say, thread_ts)
    filed = list(replies)
    waited[0] = not command          # a prompt's own answer is its turn's

    def run():
        try:
            if not new and not command:
                with localslack.quiet():          # the page draws your message
                    say(webthread.echo(text, names))
            event = {"channel": channel, "ts": msg_ts, "thread_ts": thread_ts,
                     "user": "", "text": text, "_web": True, "_web_files": saved,
                     # Who the dashboard vouched sent it, if it could
                     # (dashowner.verify); checked again in dashboard_owner.
                     "_web_owner": owner}
            if voice_hooks:
                event["_voice"] = voice_hooks
            handle_prompt(event, say, app.client)
        except Exception:
            log.exception("web message failed for %s", key)
        finally:
            if voice_hooks and voice_hooks.get("done") is not None:
                voice_hooks["done"].set()

    worker = threading.Thread(target=run, daemon=True, name="web-message")
    worker.start()
    out = {"ok": True, "key": key, "ref": msg_ts, "new": new,
           "link": slacklinks.thread_link(channel, thread_ts)}
    if command:
        worker.join(WEB_COMMAND_WAIT_S)
        waited[0] = True
        out["finished"] = not worker.is_alive()
        out["replies"] = list(replies)
    else:
        # A prompt's reply is the turn's, read from its transcript; only the
        # filing a new thread did first is said here.
        out["replies"] = filed
    return out


def handle_push(payload: dict) -> dict:
    """Route for /push — subscriptions and tests for web push (push.handle),
    from the dashboard's Enable notifications and `silkworm push`."""
    return push.handle(payload, push_store, PUSH)


def handle_thread_state(payload: dict) -> dict:
    """Route for /thread-state — what one thread is doing, for the dashboard's
    open thread: running, queued behind the running turn, how recent turns
    ended (webthread.thread_state)."""
    key = str(payload.get("key") or "")
    if not THREAD_KEY_RE.fullmatch(key):
        return {"ok": False, "error": "unknown thread"}
    state = webthread.thread_state(task_store.by_thread(key), key in RUNNING)
    entry = store.get(key) or {}
    state["checked_out"] = bool(entry.get("checked_out"))
    return state


def handle_register_terminal(payload: dict) -> dict:
    """Route for /register-terminal — bin/silkworm starting a tracked session.

    Posts an anchor message in Slack so the session has a thread from birth;
    the checkout/handoff machinery then treats it like any handed-off thread.
    """
    sid = payload.get("session_id", "").strip()
    if not sid:
        return {"ok": False, "error": "missing session_id"}
    cwd = payload.get("cwd") or str(CLAUDE_CWD)
    title = payload.get("title") or Path(cwd).name

    channel = SILKWORM_HOME_CHANNEL
    if not channel:  # fall back to the bot's most recently used DM
        dms = [k for k, v in sorted(store.all().items(),
                                    key=lambda kv: -kv[1].get("updated", 0))
               if k.startswith("D")]
        channel = dms[0].split(":", 1)[0] if dms else ""
    if not channel:
        return {"ok": False, "error": "set SILKWORM_HOME_CHANNEL in .env (no DM history to fall back to)"}

    try:
        resp = app.client.chat_postMessage(
            channel=channel,
            text=(f":thread: *{title}* — terminal session started via the silkworm CLI "
                  f"in `{cwd}`.\n_This thread follows it: when the terminal exits, "
                  "reply here to continue the session from Slack._"))
    except Exception as e:
        log.exception("failed to post terminal anchor")
        return {"ok": False, "error": f"could not post to {channel}: {e}"}

    ts = resp["ts"]
    key = f"{channel}:{ts}"
    store.update(key, session_id=sid, cwd=cwd, checked_out=True,
                 terminal_live=bool(payload.get("live")), title=title[:60])
    ACTIVE_SESSIONS[sid] = (channel, ts)
    log.info("registered terminal session %s -> %s", sid[:8], key)
    return {"ok": True, "key": key,
            "link": slacklinks.thread_link(channel, ts)}


HARVEST_STATE = BASE_DIR / "harvest_state.json"
# Where the task board is posted, by name or id; see home.Board.
BOARD_CHANNEL = os.environ.get("SILKWORM_BOARD_CHANNEL", "silkworm-board")
BOARD_STATE = BASE_DIR / "board.json"
BOARD_POLL_S = 60
# The daily digest goes to your DM at this local time ("off" to stop it); see
# digest.py. Its once-a-day marker lives here.
DIGEST_STATE = BASE_DIR / "digest.json"
DIGEST_AT = os.environ.get("DIGEST_AT", digest.DEFAULT_AT).strip()
#: How long after boot the digest's first beat waits, for startup recovery to
#: settle. Only the boot test (tests/test_slack_off.py) sets it lower.
DIGEST_SETTLE_S = float(os.environ.get("DIGEST_SETTLE_S", "120"))
# The operator (operator_role.py): its home thread, sweep day and your
# approvals; the notes it keeps; and when its daily sweep runs ("off" to stop).
OPERATOR = operator_role.State(BASE_DIR / "operator.json")
OPERATOR_NOTES = BASE_DIR / "operator_notes.md"
#: The turns you started in the operator's home thread, while they run
#: (operator_role.Grants): what lets it act on what you said.
OPERATOR_GRANTS = operator_role.Grants()
OPERATOR_SWEEP_AT = os.environ.get("OPERATOR_SWEEP_AT", operator_role.DEFAULT_SWEEP_AT).strip()
# In-app feedback the sweep shows under Needs you (feedback.py): how far each
# project's has been shown, moved only once a sweep's message has posted; and
# what this sweep read, by task id, from its turn's start to its post.
FEEDBACK = feedback.Watermarks(BASE_DIR / feedback.STATE_NAME)
SWEEP_FEEDBACK: dict = {}
# Project health checks (health.py): once a day, HEALTH_LEAD before the
# operator's sweep ("off" to stop), so its brief reads that morning's results;
# a warning HEALTH_WARN_DAYS old may get a fix proposal. Where the latest
# results live: unreadable, health is off -- not the bot.
HEALTH_LEAD = os.environ.get("HEALTH_LEAD", health.DEFAULT_LEAD).strip()
HEALTH_WARN_DAYS = health.warn_days(os.environ.get("HEALTH_WARN_DAYS"))
#: Set while a pass runs, so a sweep due meanwhile waits for its results.
HEALTH_BUSY = threading.Event()
HEALTH_AT, HEALTH_SCHEDULE = health.schedule(OPERATOR_SWEEP_AT, HEALTH_LEAD,
                                             operator_role.DEFAULT_SWEEP_AT, projects.parse_at)
try:
    HEALTH = health.HealthStore(BASE_DIR / "health.json")
except Exception:
    log.exception("health.json cannot be read; health checks are off until it is fixed")
    HEALTH = None
#: The continuous checks (monitor.py): the cheap probes every few minutes,
#: confirmed failures escalated at once. HEALTH_MONITOR=off stops them.
HEALTH_MONITOR = os.environ.get("HEALTH_MONITOR", "on").strip()
#: Held by the daily pass and each monitor beat: the two never record or
#: surface a check at once, nor write an incident over the other's.
HEALTH_LOCK = threading.RLock()
#: The running monitor.Monitor, once its thread has made it.
MONITOR = None
_harvest_lock = threading.Lock()


def run_harvest() -> dict:
    with _harvest_lock:
        result = harvester.harvest(store, learnings, binary=CLAUDE_BIN,
                                   model=HARVEST_MODEL, env=claude_env(),
                                   state_path=HARVEST_STATE)
    if result.get("added") and LEARNINGS_AUTOSYNC and learnings_git.is_git_backed(LEARNINGS_FILE):
        try:
            learnings_git.sync(LEARNINGS_FILE)
        except Exception:
            log.exception("auto-sync after harvest failed")
    return result


def handle_learnings(payload: dict) -> dict:
    """Route for /learnings — CRUD + harvest from the visualizer (localhost-trusted)."""
    action = payload.get("action")
    if action == "add":
        try:
            rec = learnings.add(payload.get("type", ""), payload.get("text", ""),
                                payload.get("scope", ""), source="web")
            return {"ok": True, "learning": rec}
        except ValueError as e:
            return {"ok": False, "error": str(e)}
    if action == "delete":
        return {"ok": learnings.delete(payload.get("id", ""))}
    if action == "toggle":
        return {"ok": learnings.set_enabled(payload.get("id", ""), bool(payload.get("enabled")))}
    if action == "harvest":
        try:
            return {"ok": True, **run_harvest()}
        except Exception as e:
            log.exception("manual harvest failed")
            return {"ok": False, "error": str(e)}
    if action == "sync":
        try:
            return learnings_git.sync(LEARNINGS_FILE)
        except Exception as e:
            log.exception("learnings sync failed")
            return {"ok": False, "error": str(e)}
    # list (optionally filtered to a thread's cwd)
    cwd = payload.get("cwd")
    return {"ok": True, "learnings": learnings.applicable(cwd) if cwd else learnings.all()}


def handle_titles(payload: dict) -> dict:
    """Route for /titles — name threads from their summaries (localhost-trusted)."""
    key, manual = payload.get("key"), (payload.get("title") or "").strip()
    if key and manual:                      # user typed one; no model needed
        store.update(key, title=manual[:60])
        return {"ok": True, "title": manual[:60]}
    if not NAMING_MODEL:
        return {"ok": False, "error": "NAMING_MODEL is empty (naming disabled)"}
    try:
        if key:
            title = summaries.title_one(store, key, binary=CLAUDE_BIN,
                                        model=NAMING_MODEL, env=claude_env(), force=True)
            return {"ok": bool(title), "title": title,
                    "error": "" if title else "no summary to name it from"}
        return {"ok": True, **summaries.backfill_titles(
            store, binary=CLAUDE_BIN, model=NAMING_MODEL, env=claude_env(),
            force=bool(payload.get("force")))}
    except Exception as e:
        log.exception("titling failed")
        return {"ok": False, "error": str(e)}


def approve_task(payload: dict) -> dict:
    """Approve flagged work — and land it, where a passing review would have.

    Approving is a person reading the reviewer's findings and deciding the work
    is fine, which is at least as strong as a review that found nothing to say.
    Mapping it to a bare transition made the one route through flagged work
    also the only route that never tried to merge: tsk_5fb51199eb reached
    `done` carrying four reviewed, test-passing commits that main did not have.

    Only from `awaiting_approval`. The same button is legal from `blocked`,
    where the task is still waiting on its review, and approving there must not
    merge work nobody has read yet.

    The task ends `done` whether or not the landing succeeds — approving is the
    user closing the item, and refusing to close it would only put the same
    task in front of them again. What happened to the branch is written to the
    record instead, which is what the board reads. A landing refused because
    the base moved does not stop there: start_landing hands the branch to a new
    implementor task to catch up (rework_finished), once.
    """
    tid = payload.get("id", "")
    task = task_store.get(tid)
    if not task:
        return {"ok": False, "error": "unknown task"}
    reviewed = task.get("state") == tasks.AWAITING_APPROVAL
    # Approving lands, so it refuses what Land refuses, and before it closes
    # anything: a role that is never reviewed has nothing here to approve.
    unreviewed = unreviewed_role(task)
    if reviewed and unreviewed:
        return {"ok": False, "error": unreviewed}
    if task.get("state") == tasks.NEEDS_INPUT:
        # Refused as it always was. needs_input -> done is legal now (Done,
        # Release), so without this a second click on Approve would close a
        # task it had just parked on your step.
        return {"ok": False, "error": "it is waiting on you: answer it, or "
                                      "take its step and mark it Done"}
    # Approving is one of the two moments a held checkout becomes unreachable;
    # see the note on dismiss in handle_tasks, which this mirrors.
    held = holding.for_task(task)
    note = holding.short(held) if held else ""
    said = f"approve via {payload.get('by', 'ui')}" + (f" ({note})" if note else "")
    asks = task.get("needs_user") if reviewed else None
    try:
        # Approving says the work is fine. It does not take the step the run
        # left for you, so a task carrying one waits for that instead of
        # closing -- closing it is how tsk_fd122a33d3's release was lost.
        # Unless the step it left was approving this very landing: Approve
        # is that step, taken, and the landing below is what it asked for.
        if not asks or roles.landing_ask(asks):
            done = task_store.transition(tid, tasks.DONE, said,
                                         refuse_running=tasks.RUNNING_BUSY)
        else:
            done = task_store.transition(tid, tasks.NEEDS_INPUT,
                                         f"{tasks.needs_user_detail(asks)} ({said})",
                                         refuse_running=tasks.RUNNING_BUSY,
                                         expect=tasks.AWAITING_APPROVAL)
    except tasks.NotEditable as e:
        return {"ok": False, "error": str(e)}
    except tasks.InvalidTransition as e:
        return {"ok": False, "error": f"not allowed: {e}"}
    if held:
        tell_thread(task.get("thread", ""), holding.note(held))
    if reviewed:
        # The task is already `done`; a failure to even begin the landing must
        # not be reported as a refused approval. It used to propagate, and the
        # dashboard renders any raised error as "Not allowed" -- so the user
        # re-clicked, the state was no longer awaiting_approval, and no landing
        # was ever attempted. That is the original silence, through new code.
        try:
            start_landing(tid, approved=True)
        except Exception:
            log.exception("could not start the landing for %s", tid)
    return {"ok": True, "note": note, "task": task_store.get(tid) or done}


def decide_findings(action: str, payload: dict) -> dict:
    """Close a research task's findings, or send it to Dig deeper.

    `close` is you having read them: the task is done, nothing further runs.
    `dig` is a follow-up question: the task is requeued with it appended, by
    the same send-back every other rework uses, and parks with new findings
    when it finishes. A dig needs the question -- a blank one would rerun the
    research with nothing new to go on -- and refusing it here is what makes
    cancelling the prompt cancel the action.

    Both refuse a task that is not a research task waiting on you, and a
    running one, under the store's lock (refuse_running, expect): a stale
    click on a published board is refused, never applied to whatever the
    task has become since. Discuss needs no route; it is a link to the thread.

    The state alone does not tell rounds apart: a Dig deeper parks the task in
    needs_input again, and a Close drawn before it would close the new
    findings unread. So a click carries the `round` it was drawn for
    (research.round_of), checked here and again under the lock (expect_round);
    one without it is asked only the state, as before.
    """
    tid = payload.get("id", "")
    task = task_store.get(tid)
    seen = str(payload.get("round") or "")
    why = research.refusal(task, seen)
    if why:
        return {"ok": False, "error": why}
    by = payload.get("by", "ui")
    try:
        if action == "close":
            moved = task_store.transition(tid, tasks.DONE, f"findings closed via {by}",
                                          refuse_running=tasks.RUNNING_BUSY,
                                          expect=tasks.NEEDS_INPUT, expect_round=seen)
            return {"ok": True, "task": moved}
        question = (payload.get("notes") or "").strip()
        if not question:
            return {"ok": False, "error": "say what to dig into; nothing was sent"}
        # The last round's refused next steps were said with its findings;
        # the new round says its own.
        moved = send_back(tid, research.dig_addendum(question, by),
                          f"dig deeper via {by}", by_user=True,
                          expect=tasks.NEEDS_INPUT, expect_round=seen,
                          next_steps_held=[])
        return {"ok": True, "task": moved}
    except tasks.NotEditable as e:
        return {"ok": False, "error": str(e)}
    except tasks.InvalidTransition as e:
        return {"ok": False, "error": f"not allowed: {e}"}


def take_step(action: str, payload: dict) -> dict:
    """The step a run left for you (`needs_user`), taken from the board.

    `resolve` is you saying you took it: the task is done. `release` takes it
    for you when it is a `!release` -- the same command, run the same way as
    typing it, posting into the task's thread -- and the task is done only if
    the release goes out. One that fails or finds nothing to ship leaves it in
    Needs you, with the reason in its thread: closing it then would be the
    original silence again. Only the command the run recorded can be run;
    nothing in the request names what to release.
    """
    tid = payload.get("id", "")
    task = task_store.get(tid)
    if not task:
        return {"ok": False, "error": "unknown task"}
    if task.get("state") != tasks.NEEDS_INPUT:
        return {"ok": False, "error": f"only work waiting on you; this one is {task.get('state')}"}
    asks = task.get("needs_user") or {}
    by = payload.get("by", "ui")
    # Every close is "only if it is still waiting on you", asked under the
    # store's lock: a release can take minutes, and a task sent back meanwhile
    # may be running again -- from where `done` is also legal. And only this
    # wait (tasks.parked_round): a research task dug into while its release
    # ran parks in needs_input again, and closing that round as "released"
    # would close findings nobody has read. A click carrying the round it was
    # drawn for is held to it from the start.
    seen = str(payload.get("round") or "")
    if seen and tasks.parked_round(task) != seen:
        return {"ok": False, "error": tasks.STALE_ROUND}
    waiting = tasks.parked_round(task)
    if action == "resolve":
        try:
            moved = task_store.transition(tid, tasks.DONE, f"done via {by}",
                                          expect=tasks.NEEDS_INPUT, expect_round=waiting)
        except tasks.InvalidTransition as e:
            return {"ok": False, "error": f"not allowed: {e}"}
        return {"ok": True, "task": moved}
    if not asks.get("release"):
        return {"ok": False, "error": "it did not leave a release to run"}
    # Checked again here, not only when it was recorded: records written
    # before that check, and anything else that reaches the store, still name
    # whatever the run wrote.
    if not roles.release_is_for(asks["release"], task.get("project")):
        return {"ok": False, "error": f"`!release {asks['release']}` is not a release of "
                                      f"this task's project ({task.get('project') or 'none'}); "
                                      "run it yourself if you mean it, then mark this Done"}
    # Approving parks a task with a step here and starts its landing. Shipping
    # the base while that branch is mid-landing, held, or after it was
    # refused, would release without the work and then close the task as if
    # it had. Held includes STACKED_HELD -- waiting for a task it carries to
    # land -- which needs_a_person rightly calls nothing for a person to do,
    # and is still not landed.
    landing = (task.get("result") or {}).get("landing") or {}
    if (landing.get("stage") in (LANDING_UNDERWAY, merge.BASE_FAILING,
                                 merge.CHECKOUT_FAILING, merge.STACKED_HELD)
            or merge.needs_a_person(landing)):
        return {"ok": False, "error": f"its branch has not landed ({landing.get('stage')}); "
                                      "land it first -- mark this Done, then Land it "
                                      "from its card -- and release after"}
    thread = task.get("thread", "")

    def post(text):
        tell_thread(thread, text)

    def then(ok):
        if not ok:
            return
        try:
            task_store.transition(tid, tasks.DONE,
                                  f"released via {by}: {asks['action']}"[:200],
                                  expect=tasks.NEEDS_INPUT, expect_round=waiting)
        except (tasks.InvalidTransition, KeyError):
            log.info("%s moved on while its release ran; leaving it be", tid)

    msg = release_command(asks["release"], post, then=then)
    post(f"`!release {asks['release']}` via {by}: {msg}")
    if not msg.startswith(RELEASE_STARTED):
        return {"ok": False, "error": msg}
    return {"ok": True, "note": "release under way; the result is posted to its thread"}


def land_or_drop(action: str, payload: dict) -> dict:
    """Decide what happens to a finished task's stranded branch.

    Land is Approve for work already closed: the same landing, rebase and
    suite twice, refused on conflict. Drop deletes the branch, tagging first
    whatever no other ref holds (discard.drop), so it is recoverable. Only on
    finished tasks -- anything earlier still has its own buttons, and a branch
    under a running task is that task's to change.
    """
    tid = payload.get("id", "")
    task = task_store.get(tid)
    if not task:
        return {"ok": False, "error": "unknown task"}
    if task.get("state") not in (tasks.DONE, tasks.CANCELLED):
        return {"ok": False, "error": f"only finished work; this one is {task.get('state')}"}
    task = dict(task, id=tid)
    taken = ((task.get("result") or {}).get("landing") or {}).get("reworked_by")
    if taken:
        return {"ok": False, "error": f"its branch was handed to {taken} to catch "
                                      "up with the base; act on that task instead"}
    if action == "land":
        unreviewed = unreviewed_role(task)
        if unreviewed:
            return {"ok": False, "error": unreviewed}
        if not start_landing(tid, approved=True):
            return {"ok": False, "error": "a landing for it is already under way"}
        return {"ok": True, "note": "landing under way — rebase, tests, merge, tests; "
                                    "the result is posted to its thread"}
    repo = branches.repo_for(task)
    branch = branches.name_for(task)
    if not repo:
        return {"ok": False, "error": "it has no repository to drop a branch from"}
    with repo_guard(str(repo)):
        deleted, tag, note = discard.drop(repo, branch)
    if not deleted:
        return {"ok": False, "error": note}
    # The copy a CI-gated landing pushed for GitHub to test: not left on
    # origin, where it would read as unmerged work for ever. Only that one --
    # nothing else on the remote is the drop's to delete.
    pushed = ((task.get("result") or {}).get("landing") or {}).get("ci_pushed")
    extra = ""
    if pushed:
        extra = (f"; deleted {pushed} from origin" if ci.delete_remote(repo, pushed)
                 else f"; could not delete {pushed} from origin")
    record_landing(task, {"eligible": False, "landed": False, "stage": "dropped",
                          "branch": branch,
                          "detail": f"kept as {tag}" if tag else "nothing on it was new"})
    return {"ok": True, "note": (f"dropped; recover with {tag}" if tag
                                 else "dropped") + extra}


#: How much of the original goal a refiled task carries. Its own instructions
#: come first and are short; the goal is context, and tasks have a size limit.
REFILE_GOAL_MAX = 2500


def refile_goal(task: dict, branch: str, base: str, why: str) -> str:
    """What an implementor refiled to land another task's branch is told."""
    tid = task.get("id") or ""
    goal = (task.get("goal") or task.get("title") or "").strip()
    if len(goal) > REFILE_GOAL_MAX:
        goal = goal[:REFILE_GOAL_MAX].rstrip() + " …"
    return (
        f"Refiled from {tid} ({why}) so that its work is reviewed and can land. "
        f"Its commits are on `{branch}`, which your checkout starts from. Read what "
        f"they change against the base (`git log {base}..HEAD`, `git diff "
        f"{base}...HEAD`). Keep what still serves the original goal below and take "
        f"out anything that should not be merged -- scratch output, caches, research "
        f"artifacts. Rebase onto `{base}`, resolving conflicts in favour of what the "
        f"base has since replaced, run the full test suite, and commit the result on "
        f"the branch. If nothing on it is worth landing, say so and leave the branch "
        f"with no commits beyond the base. Do not merge into, reset or push "
        f"`{base}`: Silkworm lands it after verification and review.\n\n"
        f"The original task's goal:\n\n{goal}")


def refile_to_land(payload: dict) -> dict:
    """Hand a finished task's stranded branch to a new implementor task.

    The other half of Drop, for branches nothing lands on its own
    (branches.STRANDED): a researcher's or an assistant's commits, which may
    not land unreviewed (unreviewed_role), and a dismissed or superseded
    task's, which were never approved. Like rework_finished, the work moves
    rather than the task: the branch becomes the new task's `silkworm/<id>` --
    the one name its first run reattaches -- and the old task records who took
    it over, which takes its row off the survey so nothing offers it twice. A
    branch left only on a remote is given a local branch at that remote tip.

    Queued, as a click is your decision; on a project that does not take
    unsupervised work the queue does not run it but moves it to Needs you
    with the reason (hold_unsupervised), and the reply says so.
    """
    tid = payload.get("id", "")
    task = task_store.get(tid)
    if not task:
        return {"ok": False, "error": "unknown task"}
    if task.get("state") not in (tasks.DONE, tasks.CANCELLED):
        return {"ok": False, "error": f"only finished work; this one is {task.get('state')}"}
    task = dict(task, id=tid)
    taken = ((task.get("result") or {}).get("landing") or {}).get("reworked_by")
    if taken:
        return {"ok": False, "error": f"its branch was already handed to {taken}"}
    repo = branches.repo_for(task)
    old = branches.name_for(task)
    if not repo:
        return {"ok": False, "error": "it has no repository to refile a branch from"}
    # The base's refs and the name they go by: "" in the project means its
    # default branch, which the survey resolves the same way.
    refs, base = branches.base_for(repo, task_base(task))
    gone = branches.nothing_to_land(repo, old, base)
    if gone:
        return {"ok": False, "error": gone}
    sid = tasks.new_id()
    new = worktrees.BRANCH_PREFIX + sid
    reason = branches.reason_for(task)
    why = branches.REASONS.get(reason) or "it never landed"

    def git(*args):
        return subprocess.run(["git", *args], cwd=str(repo), capture_output=True,
                              text=True, timeout=60)
    scope = {k: v for k, v in (task.get("scope") or {}).items() if k != "worktree"}
    before = (task.get("result") or {}).get("landing")

    def undo_mark():
        # Back to exactly what the record said: no landing invented for it.
        result = dict((task_store.get(tid) or {}).get("result") or {})
        if before is None:
            result.pop("landing", None)
        else:
            result["landing"] = before
        task_store.update(tid, result=result)
    try:
        with repo_guard(str(repo)):
            ref, sha = branches.work_tip(repo, old, refs)
            if not sha:
                return {"ok": False, "error": f"no copy of {old} holds work the base lacks"}
            # The local branch moves over when it is the work; otherwise the
            # new branch starts at the remote copy that is (branches.work_tip),
            # and an empty local ref is left for the prune.
            renamed = ref == f"refs/heads/{old}"
            held = git("worktree", "list", "--porcelain").stdout.splitlines()
            if renamed and f"branch refs/heads/{old}" in held:
                return {"ok": False, "error": f"{old} is checked out somewhere; "
                                              "release that checkout first"}
            # Said before the branch moves, as rework_finished does: no moment
            # in which the work is under the new name while the old record
            # still offers it.
            record_landing(task, {"eligible": False, "landed": False, "stage": "refiled",
                                  "branch": old, "reworked_by": sid,
                                  "detail": f"refiled as {sid} to be reviewed and landed"})
            r = (git("branch", "-m", old, new) if renamed
                 else git("branch", "--no-track", new, sha))
            if r.returncode != 0:
                undo_mark()
                return {"ok": False, "error": f"could not take over {old}: "
                                              + (r.stderr or "").strip()[-200:]}
            try:
                task_store.create(
                    refile_goal(task, new, base or "the base branch", why),
                    id=sid, title=f"Land: {(task.get('title') or tid)[:52]}",
                    role="implementor", project=task.get("project") or "",
                    state=tasks.QUEUED, driver="queue", isolate=True,
                    source="refile", source_ref=tid,
                    root=task.get("root") or tid, thread=task.get("thread") or "",
                    scope=scope, branch=new)
            except Exception as e:
                log.exception("could not file the refile of %s", tid)
                git(*(["branch", "-m", new, old] if renamed
                      else ["branch", "-D", new]))
                undo_mark()
                return {"ok": False, "error": f"could not file it: {e}"}
    except Exception as e:
        log.exception("refiling %s failed", tid)
        return {"ok": False, "error": f"refiling failed: {e}"}
    log.info("refiled %s's branch %s as %s (%s) via %s", tid, old, sid, reason,
             payload.get("by", "ui"))
    held_back = projects.unready(project_store.get(task.get("project") or ""))
    tell_thread(task.get("thread", ""),
                f":arrows_counterclockwise: *Refiled to land* as `{sid}`, which takes "
                f"over the branch (now `{new}`) to have it reviewed and landed.")
    return {"ok": True, "id": sid,
            "note": f"refiled as {sid} on {new}" + (
                f"; it will go to Needs you without running: "
                f"{task.get('project') or 'its project'} {held_back}"
                if held_back else "")}


def tidy_checkout(payload: dict) -> dict:
    """Remove a finished task's checkout whose only changes are generated.

    Generated files are what a build writes and the next build writes again
    (worktrees.changes leaves them out of "work"), so a checkout holding
    nothing else holds nothing anyone made. Anything more -- a file somebody
    wrote, an untracked directory -- is refused with what it holds: whether
    that is worth keeping is a person's call. So is a checkout a live task
    still owns. The branch goes only if it carries no commits (release()).
    """
    path = str(payload.get("path") or "").strip()
    try:
        where = Path(path).expanduser().resolve() if path else None
    except (OSError, ValueError):
        where = None
    # Only a directory directly under the worktrees root, belonging to a repo
    # that is somewhere else: release() would rmtree anything else it is given.
    tid = worktrees.task_of(where) if where else ""
    repo = worktrees.main_repo(where) if where and where.is_dir() else None
    if (not tid or not repo or where.parent != worktrees.ROOT.resolve()
            or repo.resolve() == where):
        return {"ok": False, "error": "not a task checkout"}
    path = str(where)
    owner = task_store.get(tid)
    if not owner:
        return {"ok": False, "error": f"no task {tid} owns it; a checkout nobody "
                                      "filed is not Silkworm's to remove"}
    if owner.get("state") not in tasks.TERMINAL or tid in live_worktree_tasks():
        return {"ok": False, "error": f"{tid} still owns it"}
    if worktrees.age_s(where) < worktrees.MIN_AGE_S:
        return {"ok": False, "error": "it was touched within the hour; leave it a while"}
    left = worktrees.changes(path)
    if left is None:
        return {"ok": False, "error": "git could not say what it holds"}
    if left:
        return {"ok": False, "error": "it holds work, not only generated files: "
                                      + ", ".join(left[:8])}
    with repo_guard(str(repo)):
        restored = worktrees.generated_changes(path)
        removed, note = worktrees.release(Path(path), delete_empty_branch=True)
    if not removed:
        return {"ok": False, "error": note or "it could not be removed"}
    log.info("tidied %s (%d generated file(s)) via %s", path, len(restored),
             payload.get("by", "ui"))
    return {"ok": True, "note": f"removed; {note}" if note else "removed"}


def _with_costs(items: list) -> list:
    """Each task with `cost_total`: its own cost plus its reviews', and
    whether that is complete. Copies -- the store's records are not touched."""
    by_id = task_store.all()
    records = list(by_id.values())
    reviews = costs.reviews_by_parent(records)
    kids = research.children_by_parent(records)
    # And, for research, the next steps it filed; and the thread as a link
    # built the one way (slacklinks) for Discuss.
    return [dict(t, cost_total=costs.total(t, reviews.get(t.get("id"), ())),
                 thread_link=slacklinks.for_key(t.get("thread") or ""),
                 research=board.findings(t, kids.get(t.get("id"), ())),
                 findings=research.has_findings(t),
                 # Which findings: Close and Dig deeper send it back (decide_findings).
                 round=research.round_of(t),
                 # Why Retry is not offered on it, or "" (tasks.no_retry).
                 no_retry=tasks.no_retry(t, by_id))
            for t in items]


def _spend(project: str = "") -> dict:
    """The last week's spend per project, for the panel's summary line."""
    rows = costs.by_project(task_store.all().values())
    if project:
        rows = {k: v for k, v in rows.items() if k == project}
    return {"spend": rows, "spend_line": costs.week_line(rows)}


#: The dashboard's boards poll every few seconds; the branch survey and the
#: release plans both ask git, so they are reused for a minute rather than
#: recomputed per render. Stale by up to that much is the price, and the
#: task panel's own "unmerged" action still asks fresh.
_board_survey = board.TTLCache()
_board_releases = board.TTLCache()
_board_tags = board.TTLCache()


def board_survey() -> list:
    """The unmerged-branch survey over every task, cached (see above).

    Keyed by the finished records as they stand, so a landing or a drop --
    each writes its outcome onto the task -- is seen on the next poll rather
    than a minute later, when Land would still be offered on a merged branch.
    The minute only covers what happens outside Silkworm, like a manual merge.
    """
    recs = list(task_store.all().values())
    return _board_survey.get(board.survey_key(recs),
                             lambda: unmerged_survey(recs))


_survey_refresh = threading.Lock()


def board_survey_now() -> list:
    """The survey for the badge's poll, which comes every five seconds from
    every open page: the cached one while fresh, else the last one while a
    fresh one is built on its own thread -- one at a time, so a slow git does
    not start a survey per poll, and the poll never waits on it. Only the
    first ever is waited for."""
    recs = list(task_store.all().values())
    hit = _board_survey.peek(board.survey_key(recs))
    if hit is not None:
        return hit
    last = _board_survey.latest()
    if last is None:
        return board_survey()
    if _survey_refresh.acquire(blocking=False):
        def refresh():
            try:
                board_survey()
            except Exception as e:
                log.warning("branch survey for the badge: %s", e)
            finally:
                _survey_refresh.release()
        threading.Thread(target=refresh, daemon=True, name="survey-refresh").start()
    return last


def board_release(slug: str):
    """A project's release plan per target, cached; None without a
    release.toml. Read-only: never runs a preview or ship command."""
    def compute():
        cwd = (project_store.scope_for(slug) or {}).get("cwd")
        return board.release_status(cwd) if cwd and worktrees.is_repo(cwd) else None
    return _board_releases.get(slug, compute)


def board_release_tags(slug: str) -> list:
    """The project's release tags of the page's window, with their dates,
    cached as the release plan is; [] without a repository."""
    def compute():
        cwd = (project_store.scope_for(slug) or {}).get("cwd")
        if not (cwd and worktrees.is_repo(cwd)):
            return []
        return releases.tags_since(cwd, time.time() - board.PAGE_DAYS * 86400)
    return _board_tags.get(slug, compute)


_task_changes = board.TTLCache()


def task_changes(rec: dict) -> dict | None:
    """What a task changed in git, for its page (taskchanges.for_task):
    read-only, through the operator's vetted git command, and cached a
    minute per task and record write -- a page polled every few seconds asks
    git once. None when the task has no repository to read."""
    landing = (rec.get("result") or {}).get("landing") or {}
    key = (rec.get("id"), str(landing.get("head") or ""), rec.get("updated"))

    def compute():
        out = taskchanges.for_task(rec, scope_for=project_store.scope_for,
                                   own_repo=CODE_DIR, own_sha=REVISION.get("sha") or "")
        if out and out.get("deployed"):
            out["deployed_at"] = BOOTED
        return out
    return _task_changes.get(key, compute)


def _task_title(raw, goal: str) -> tuple[str, str]:
    """(title, error) for a title typed into a form. Blank means "from the
    goal", which is what tasks.make does with no title at all."""
    title = " ".join((raw or "").split())
    if len(title) > scoping.MAX_TITLE_CHARS:
        return "", (f"a title is at most {scoping.MAX_TITLE_CHARS} characters; "
                    "put the rest in the goal")
    return title or (goal.strip().splitlines()[0][:60] if goal.strip() else ""), ""


def held_reason(task: dict) -> str:
    """Why the runner would hold this task rather than run it, or "".

    The same rule hold_unsupervised applies at claim time, asked up front, so
    a form can say so before the task is filed rather than after it has sat
    in Needs you."""
    waiting = deps.outstanding(task, task_store.get)
    if waiting:
        return (f"it waits for {', '.join(waiting)} to land, and starts from the "
                "base once that work is there")
    if task.get("role") != "implementor":
        return ""
    why = projects.unready(project_store.get(task.get("project") or ""))
    if not why:
        return ""
    return (f"{task.get('project') or 'a task with no project'} {why}: the runner "
            "would move it to Needs you instead of running it")


def filing_waits(goal: str, project: str, after, self_id: str = ""
                 ) -> tuple[list[str], str, list[str]]:
    """(waits_for, error, hint) for work being filed.

    `after` is the filer saying, in so many words, that this needs those
    tasks' code (`task --after <id>`): each must be one whose work can land
    (deps.refusal), and one already landed is simply not waited for. The
    task stays queued, unclaimed, until each has landed, and its branch is
    then cut from a base that has them -- never from their branches.

    Not inferred from the goal: "land tsk_x" or "rebase tsk_x's branch" names
    a task without needing its code, and would wait for ever on itself. A
    goal that names unlanded work and passes no --after gets `hint` back
    instead, so the filer can say which it meant."""
    if isinstance(after, str):
        after = [a for a in re.split(r"[\s,]+", after) if a]
    waits = []
    for tid in after or []:
        tid = tid.strip()
        dep = task_store.get(tid)
        why = deps.refusal(tid, dep, project, self_id)
        if why:
            return [], f"--after {tid}: {why}", []
        if not deps.landed(deps.current(dep, task_store.get)) and tid not in waits:
            waits.append(tid)
    loop = deps.cycle(self_id, waits, task_store.get)
    if loop:
        return [], (f"--after {loop}: {loop} already waits for {self_id} to land, "
                    "so neither would ever start"), []
    hint = [t for t in deps.mentioned(goal, task_store.get, project, self_id)
            if t not in waits and t not in (after or [])]
    return waits, "", hint


def wait_for_task(payload: dict) -> dict:
    """A running task saying it needs another task's unlanded code
    (`silkworm wait-for <id>`, from inside its own run).

    Recorded now; acted on when the turn ends (park_for_deps): the task goes
    back to the queue, its branch set aside, and is not claimed again until
    that work has landed -- then it starts from the base, which has it. Only
    the running task itself, on its own thread: nothing else may hold work
    back this way.
    """
    tid = (payload.get("id") or "").strip()
    rec = task_store.get(tid)
    if not rec:
        return {"ok": False, "error": "wait-for only works from inside a task's own run"}
    if rec.get("state") != tasks.RUNNING:
        return {"ok": False, "error": f"{tid} is {rec.get('state')}, not running"}
    if payload.get("thread") and rec.get("thread") and payload["thread"] != rec["thread"]:
        return {"ok": False, "error": "that is not this thread's task"}
    if not roles.needs_review(rec.get("role") or "assistant"):
        return {"ok": False, "error": f"a {rec.get('role')} task builds nothing that "
                                      "lands, so it has nothing to wait for"}
    waits, err, _hint = filing_waits("", rec.get("project") or "",
                                     payload.get("deps") or [], self_id=tid)
    if err:
        return {"ok": False, "error": err.replace("--after ", "")}
    if not waits:
        return {"ok": False, "error": "that work has already landed: it is on the "
                                      "base, so fetch and rebase onto the base instead"}
    merged = list(dict.fromkeys(list(rec.get("waits_for") or []) + waits))
    task_store.update(tid, waits_for=merged)
    log.info("task %s will wait for %s to land", tid, ", ".join(waits))
    return {"ok": True, "id": tid, "waits_for": merged}


def park_for_deps(task: dict, worktree, waiting: list, text: str, cost_fields: dict,
                  session_id: str) -> str:
    """Put a run that asked to wait (wait_for_task) back in the queue.

    Its branch is set aside -- tagged under discarded/, so nothing is lost --
    rather than kept: the next run must start from the base once the work it
    waits for is there, and attach() would otherwise hand it this branch
    again. Returns the line for the thread.
    """
    tid = task["id"]
    note = ""
    if worktree:
        repo = worktrees.main_repo(worktree)
        removed, why = worktrees.release(worktree, delete_empty_branch=True)
        branch = worktrees.BRANCH_PREFIX + tid
        if removed and repo and discard.tip(repo, branch):
            _deleted, tag, _n = discard.drop(repo, branch, remote=False)
            if tag:
                note = f" Its branch was set aside as `{tag}`."
        elif not removed:
            note = f" Its checkout was {why}; clear it before it runs again."
    task_store.update(tid, session_id=session_id,
                      result={"text": text[:4000], **cost_fields})
    task_store.transition(tid, tasks.QUEUED,
                          f"waits for {', '.join(waiting)} to land"[:200],
                          fields={"checkpoint": None})
    return (f":hourglass_flowing_sand: _Waiting for {', '.join(waiting)} to land; "
            f"this task starts again from the base once it has.{note}_")


def edit_task(payload: dict) -> dict:
    """Change a task that has not run yet: title, goal, project, role.

    The store refuses anything past queued, under the claim's own lock (see
    TaskStore.edit); this checks what the values may be, with the same rules
    as filing it. A new project brings that project's scope with it -- the
    directory a task acts in is its project's, and keeping the old one would
    run work for one project in another's checkout.
    """
    tid = payload.get("id", "")
    rec = task_store.get(tid)
    if not rec:
        return {"ok": False, "error": "unknown task"}
    # Asked again under the lock by the store; asked here as well so a refused
    # edit does not first make the new project's home directory.
    why = tasks.not_editable(rec.get("state"))
    if why:
        return {"ok": False, "error": f"not edited: {why}"}
    changes = {}
    if "goal" in payload:
        goal = (payload.get("goal") or "").strip()
        err = scoping.validate(goal)
        if err:
            return {"ok": False, "error": err}
        changes["goal"] = goal
        # A title that was only ever the old goal's first line follows the
        # goal, rather than naming work the task no longer describes.
        if "title" not in payload and rec.get("title") == _task_title("", rec.get("goal") or "")[0]:
            changes["title"] = _task_title("", goal)[0]
    if "title" in payload:
        title, err = _task_title(payload.get("title"),
                                 changes.get("goal", rec.get("goal") or ""))
        if err:
            return {"ok": False, "error": err}
        changes["title"] = title
    if "role" in payload:
        role = (payload.get("role") or "").strip()
        if role != rec.get("role"):
            err = roles.validate_filed(role)
            if err:
                return {"ok": False, "error": err}
            changes["role"] = role
    if "project" in payload:
        proj = (payload.get("project") or "").strip()
        if proj != (rec.get("project") or ""):
            if proj:
                prec = project_store.get(proj)
                if not prec:
                    return {"ok": False, "error": f"unknown project {proj!r}"}
                if prec.get("archived"):
                    return {"ok": False, "error": f"{proj} is archived; unarchive it first"}
                project_store.home(proj, create=True)
            changes["project"] = proj
            changes["scope"] = project_store.scope_for(proj) or {"cwd": str(CLAUDE_CWD)}
    try:
        t = task_store.edit(tid, changes, by=payload.get("by") or "the dashboard")
    except KeyError:
        return {"ok": False, "error": "unknown task"}
    except (tasks.NotEditable, ValueError) as e:
        return {"ok": False, "error": f"not edited: {e}"}
    return {"ok": True, "task": t, "held": held_reason(t)}


def recommend_task(payload: dict) -> dict:
    """Set (or clear) the operator's recommendation on a task: what the inbox
    card suggests you do with it, and why. It decides nothing -- no state
    moves, nothing runs -- so the operator may set it with no approval
    (operator_role.tasks_guard). Stamped with the task's state now: a task
    that moves on stops showing it (tasks.recommendation_for)."""
    tid = payload.get("id", "")
    rec = task_store.get(tid)
    if not rec:
        return {"ok": False, "error": "unknown task"}
    action = str(payload.get("recommend") or "").strip().lower()
    if action in ("clear", "none"):
        value, why = None, ""
    else:
        # Finished work waits on you only when git refused its landing (the
        # inbox's Land and Drop); anything else done or cancelled does not.
        landing = (rec.get("result") or {}).get("landing") or {}
        if rec.get("state") in tasks.TERMINAL and not (
                rec.get("state") == tasks.DONE and merge.needs_a_person(landing)):
            return {"ok": False, "error": f"not recommended: it is {rec.get('state')}; "
                                          "nothing is waiting on you there"}
        value, why = tasks.make_recommendation(action, payload.get("why") or "",
                                               str(payload.get("by") or "operator"),
                                               rec.get("state") or "",
                                               since=tasks.entered(rec))
        if why:
            return {"ok": False, "error": why}
    t = task_store.update(tid, recommendation=value)
    if t is None:
        return {"ok": False, "error": "unknown task"}
    return {"ok": True, "task": t,
            "note": "recommendation cleared" if value is None else f"recommends {value['action']}"}


def link_base_fix(payload: dict) -> dict:
    """Link a queued task to its project's failing-base item as the fix
    (`silkworm fixes-base <id> [--item <base-red id>]`), so the runner lets
    it through the hold (tasks.claim's `fixes_from`).

    For work already in the queue that was filed before it could say what it
    fixes -- tsk_5c129269af waited from 2026-11-25 behind the very failure it
    was filed to end. Queued only: it is work somebody already accepted, and
    the link only lets it run now rather than once the base passes, where its
    tests are still judged against the base's as any task's are. Not one
    already under another parent, whose link would be lost; not a proposal,
    which is the user's to accept first.
    """
    tid = str(payload.get("id") or "")
    rec = task_store.get(tid)
    if not rec:
        return {"ok": False, "error": "unknown task"}
    if rec.get("state") != tasks.QUEUED:
        return {"ok": False, "error": f"not linked: it is {rec.get('state')}; "
                                      "only queued work is held behind a red base"}
    slug = rec.get("project") or ""
    item = basered.open_item(project_store, task_store, slug)
    if not item:
        return {"ok": False, "error": f"not linked: {slug or 'its project'}'s base "
                                      "is not marked as failing its tests"}
    named = str(payload.get("item") or "").strip()
    if named and named != item["id"]:
        return {"ok": False, "error": f"not linked: {slug}'s failing base is tracked by "
                                      f"{item['id']}, not {named}"}
    if rec.get("parent") == item["id"]:
        return {"ok": True, "task": rec, "note": f"already the fix for {item['id']}"}
    if rec.get("parent"):
        return {"ok": False, "error": f"not linked: it is already under {rec['parent']}"}
    notes = " ".join(str(payload.get("notes") or "").split())[:300]
    try:
        t = task_store.link_fix(
            tid, item["id"], f"linked as the fix for {slug}'s failing base ({item['id']}) "
                             f"by {payload.get('by') or 'operator'}"
                             + (f": {notes}" if notes else ""))
    except ValueError as e:
        return {"ok": False, "error": f"not linked: {e}"}
    if t is None:
        return {"ok": False, "error": "unknown task"}
    log.info("task %s linked as the fix for %s's red base (%s)", tid, slug, item["id"])
    return {"ok": True, "task": t, "note": f"linked as the fix for {item['id']}"}


def handle_tasks(payload: dict, _decided: dict | None = None) -> dict:
    """Route for /tasks — read and triage tasks (localhost-trusted).

    `_decided` is never a request's: the grant operator_refused let this go
    ahead on, when it runs the action and then records who decided it."""
    action = payload.get("action", "list")
    if _decided is None:
        # The state the operator's guard judged, and the grant it went ahead
        # on, are ours to record, never the caller's to supply
        # (operator_refused stamps them).
        payload.pop("_guard_state", None)
        payload.pop("_user_grant", None)
        payload.pop("_lift", None)
        # Asked only of a request made from inside a turn (the CLI stamps
        # those); the dashboard and your own CLI never carry the stamp.
        if payload.get("caller_role") or payload.get("caller_thread"):
            refused = operator_refused("tasks", action, payload)
            if refused:
                return refused
            grant = payload.pop("_user_grant", None)
            lift = payload.pop("_lift", None)
            if grant:
                # On your word: the action itself, then the record of who
                # decided it, on what it was done to.
                try:
                    out = handle_tasks(payload, _decided=grant)
                except Exception:
                    if lift:
                        release_lift(lift)
                    raise
                if lift and not (out or {}).get("ok"):
                    release_lift(lift)          # nothing happened: still yours to give
                return record_user_decision(grant, action, payload, out, lift)
    project = payload.get("project") or ""
    # Conversation turns are recorded as tasks but listed with their thread,
    # not as work (tasks.on_board); `turns` asks for them too -- the board's
    # "Show conversation turns", `silkworm tasks --all`, and the callers that
    # must see every running turn (deploy's wait, status --json).
    turns = bool(payload.get("turns"))
    # Archived projects' tasks leave the all-projects lists and counts
    # (projects.unshelved), not only the pickers; asking for the project by
    # name, or `archived`, still shows them.
    shelved = set() if project or payload.get("archived") else archived_projects()
    def _filter(items):
        if shelved:
            items = projects.unshelved(items, shelved, by_id=task_store.all())
        return [t for t in items if (not project or (t.get("project") or "") == project)
                and tasks.on_board(t, turns)]
    # `slim`: rows cut to what the dashboard's task panel draws (board.panel_row);
    # the whole goal and reply come from `task` when a row is opened.
    rows = ((lambda ts: [board.panel_row(t) for t in ts]) if payload.get("slim")
            else (lambda ts: ts))
    def _inbox(survey=None) -> dict:
        # Needs you (inbox.py), as the home screen draws it and the badge
        # counts it. Read-only; the branch survey is the board's cached one.
        # Snoozed cards (Later) are left out of both.
        everyone = project_store.all()
        return inbox.build(
            task_store.all().values(), unmerged_rows=(survey or board_survey)(), shelved=shelved,
            plan=OPERATOR.plan(), health_rows=health_rows() or (),
            operator_thread=OPERATOR.thread() or "",
            project_titles={p["slug"]: p.get("title") or p["slug"] for p in everyone},
            snoozes=SNOOZES.all())
    if action == "list":
        state = payload.get("state")
        items = (task_store.by_state(state) if state
                 else sorted(task_store.all().values(),
                             key=lambda t: -(t.get("created") or 0)))
        return {"ok": True, "tasks": rows(_with_costs(_filter(items)[:200])),
                "counts": task_store.counts(turns, shelved), **_spend(project)}
    if action == "attention":
        return {"ok": True, "tasks": rows(_with_costs(_filter(task_store.needs_attention()))),
                "counts": task_store.counts(turns, shelved), **_spend(project)}
    if action == "counts":
        # The dashboard's badge, polled every five seconds: the counts and
        # nothing else, where `list` would hand it two hundred whole tasks.
        # `need` is Needs you's own count (plans, health decisions and
        # stranded branches as well as the tasks' states), so the badge is
        # right while the inbox is off screen and not polled: the task counts
        # alone said 7 against its 12 on 2026-11-28. None when it could not
        # be built -- the page then falls back to the task counts.
        try:
            need = _inbox(board_survey_now)["count"]
        except Exception as e:
            log.warning("counts: could not count Needs you: %s", e)
            need = None
        return {"ok": True, "counts": task_store.counts(turns, shelved), "need": need}
    if action == "watching":
        # Scheduled wake-ups specifically, not everything parked in `blocked`:
        # a quota-blocked retry is the system waiting on itself, while a watch
        # is a promise made to you, and only one of those is worth checking on.
        # Due-but-unclaimed ones are listed too, with how long they have
        # waited: a wake-up that is due and has not run is exactly the one
        # worth seeing, and it had left this list the moment it was requeued.
        now = time.time()
        out = []
        for tid, r in task_store.all().items():
            if not tasks.is_wakeup(r) or r.get("state") not in (tasks.BLOCKED, tasks.QUEUED):
                continue
            overdue = tasks.wake_overdue(r, now)
            in_s = (round((r.get("retry_at") or now) - now) if overdue is None
                    else -round(overdue))
            out.append({"id": tid, "goal": r.get("goal", ""),
                        "thread": r.get("thread", ""), "state": r.get("state"),
                        "in_s": in_s,
                        "late": overdue is not None and overdue > tasks.LATE_WAKE_S,
                        "depth": r.get("defers") or 0,
                        "remaining": defer.MAX_DEFERS - (r.get("defers") or 0)})
        return {"ok": True, "watching": sorted(out, key=lambda w: w["in_s"])}
    if action == "unmerged":
        # Finished work whose commits never reached the base. Its own action
        # rather than part of `list`: the badge polls `list` every five
        # seconds, and this asks git, so folding it in would run a survey
        # twice a minute to answer a question that only changes when you
        # merge something.
        # Every record of the project, turns too: a branch is a branch.
        rows = branches.survey([t for t in task_store.all().values()
                                if not project or (t.get("project") or "") == project],
                               scope_for=project_store.scope_for)
        return {"ok": True, "unmerged": rows, "summary": branches.line(rows)}
    if action == "overview":
        # One card per active project. Read-only; git is asked through the
        # caches above, not once per poll.
        everyone = project_store.all()
        live = [p for p in everyone if not p.get("archived")]
        return {"ok": True, **board.overview(
            everyone, list(task_store.all().values()), unmerged_rows=board_survey(),
            releases_by_slug={p["slug"]: board_release(p["slug"]) for p in live},
            health_rows=health_rows() or (), turns=turns)}
    if action == "board":
        # One project's columns -- or every project's, or board.UNFILED's.
        prec = project_store.get(project) if project and project != board.UNFILED else None
        return {"ok": True, "project": project, **board.board(
            projects.unshelved(task_store.all().values(), shelved), project,
            role=payload.get("role") or "", state=payload.get("state") or "",
            q=payload.get("q") or "", unmerged_rows=board_survey(), turns=turns),
            # For the header and the new-task form: what the project is called
            # and whether an implementor filed here would run or be held.
            "info": {"slug": prec["slug"], "title": prec.get("title") or prec["slug"],
                     "archived": bool(prec.get("archived")),
                     "unready": projects.unready(prec),
                     # Whether it has release targets, for the header's Release…
                     "release": bool((board_release(prec["slug"]) or {}).get("targets"))}
            if prec else None}
    if action == "spend":
        # The spend view (spend.py): what was spent per project per week,
        # this week against the four before it, the month's dearest tasks
        # and the split by role. Read-only, pure over the task records.
        return {"ok": True, "spend": spend.view(task_store.all().values(), unfiled=board.UNFILED)}
    if action == "project":
        # One project's page (board.project_page). Read-only: the stored
        # health results (no probe runs for it), the cached survey and
        # release plan, and its release tags read from git, cached.
        prec = project_store.get(project) if project and project != board.UNFILED else None
        if not prec:
            return {"ok": False, "error": f"unknown project {project!r}"}
        return {"ok": True, "page": board.project_page(
            prec, task_store.all().values(), unmerged_rows=board_survey(),
            health_rows=health_rows(), release=board_release(prec["slug"]),
            release_tags=board_release_tags(prec["slug"]),
            operator_thread=OPERATOR.thread() or "",
            action_of=lambda rec: health.action(rec, task_store,
                                                warn_after=HEALTH_WARN_DAYS))}
    if action == "page":
        # One task's page (board.task_page): read-only, its git changes from
        # task_changes (cached), its buttons inbox.py's own.
        rec = task_store.get(payload.get("id", ""))
        if not rec:
            return {"ok": False, "error": "unknown task"}
        try:
            changes = task_changes(rec)
        except Exception:
            log.exception("reading the changes of %s failed", rec.get("id"))
            changes = {"error": "git could not read the changes", "commits": None, "files": None}
        prec = project_store.get(rec.get("project") or "") if rec.get("project") else None
        return {"ok": True, "page": board.task_page(
            rec, task_store.all().values(), unmerged_rows=board_survey(), changes=changes,
            project_title=(prec or {}).get("title") or "")}
    if action == "inbox":
        # The dashboard's home screen: everything waiting on you, in Decide,
        # Do and FYI (inbox.py). Read-only but for two pieces of upkeep: the
        # cards still showing the kind's own words are asked for (want_plain,
        # in the background), and snoozes that ended are forgotten.
        built_at = time.time()
        built = _inbox()
        try:
            shown = [i for sec in built["sections"] for i in sec["items"]]
            want_plain(shown + built["snoozed"])
            SNOOZES.prune({i["id"] for i in shown}, {i["id"] for i in built["snoozed"]}, built_at)
        except Exception:
            log.exception("inbox upkeep failed")
        return {"ok": True, **built}
    if action == "snooze":
        return snooze_item(payload, _inbox())
    if action == "unsnooze":
        iid = str(payload.get("id") or "")
        if iid == "*":
            for k in list(SNOOZES.all()):
                SNOOZES.drop(k)
            return {"ok": True, "note": "every snoozed card is back"}
        return ({"ok": True, "note": "back on Needs you"} if SNOOZES.drop(iid)
                else {"ok": False, "error": "not snoozed"})
    if action == "recommend":
        return recommend_task(payload)
    if action == "fixes-base":
        return link_base_fix(payload)
    if action == "task":
        rec = task_store.get(payload.get("id", ""))
        if not rec:
            return {"ok": False, "error": "unknown task"}
        # The cached survey, as the board uses: without its row a stranded
        # done task's detail would never offer the Land and Drop its card does.
        return {"ok": True, "task": board.detail(rec, task_store.all().values(),
                                                 unmerged_rows=board_survey(),
                                                 full=bool(payload.get("full")))}
    if action == "roles":
        # What the form may offer, fetched rather than written into the page,
        # so the choices and the rule that enforces them cannot drift apart.
        return {"ok": True, "default": roles.DEFAULT_FILED,
                # scoping.validate's bounds, so the form can say a goal is too
                # short as it is typed; the route still decides.
                "goal_min": scoping.MIN_GOAL_CHARS, "goal_max": scoping.MAX_GOAL_CHARS,
                "roles": [{"name": n, "hint": h, "default": n == roles.DEFAULT_FILED,
                           # Whether the runner holds it on a project that is
                           # not ready -- asked of the rule itself, with no
                           # project, where every project rule says unready.
                           "held_if_unready": bool(held_reason({"role": n}))}
                          for n, h in roles.FILEABLE.items()]}
    if action == "holding":
        # Checkouts still holding uncommitted work. Its own action for the same
        # reason as `unmerged`: this walks every worktree and asks git about
        # each, and folding it into `list` would do that twice a minute.
        # Every record, not the filtered ones: attribution is what makes a row
        # readable, and a task filtered out of the view would turn its checkout
        # into an unattributable one rather than hiding it. The filter is
        # applied to the rows afterwards instead.
        rows = holding.survey(list(task_store.all().values()))
        if project:
            rows = [r for r in rows if r["project"] == project]
        return {"ok": True, "holding": rows, "summary": holding.line(rows)}
    if action == "ingest-email":
        try:
            return run_email_ingest()
        except Exception as e:
            log.exception("manual email ingest failed")
            return {"ok": False, "error": str(e)}
    if action == "create":
        try:
            # The same default and the same choices as filing from a
            # conversation (handle_file_task, via roles.FILEABLE). This route
            # used to default to `assistant`, whose review flag is False, so
            # the same sentence typed into the dashboard got no reviewer, no
            # verification and nothing that could ever land -- on a branch, in
            # its own worktree, with full permissions, and nothing saying so.
            #
            # Checked before the project is ensured, so a refused filing leaves
            # nothing behind.
            role = (payload.get("role") or roles.DEFAULT_FILED).strip()
            err = roles.validate_filed(role)
            if err:
                return {"ok": False, "error": err}
            # `make` checks the state is a real one; it cannot know that only
            # two of them are somewhere a *filing* may start. Queued means the
            # runner will take it, proposed means it waits for you to accept
            # it. Filed as `running`, it would be running with nothing running
            # it, and nothing would ever pick it up.
            state = payload.get("state") or tasks.QUEUED
            if state not in (tasks.QUEUED, tasks.PROPOSED):
                return {"ok": False, "error": f"cannot file a task as {state!r}"}
            # The same length rules as filing from a conversation: whoever
            # picks it up has only this to go on.
            goal = (payload.get("goal") or "").strip()
            err = scoping.validate(goal)
            if err:
                return {"ok": False, "error": err}
            title, err = _task_title(payload.get("title"), goal)
            if err:
                return {"ok": False, "error": err}
            proj = (payload.get("project") or "").strip()
            waits = []
            if payload.get("after"):
                waits, err, _hint = filing_waits(
                    goal, project_store.slug_for(proj) if proj else "",
                    payload.get("after"))
                if err:
                    return {"ok": False, "error": err}
            if proj:
                proj = project_store.ensure(proj)["slug"]
                # Give a repo-less project a home; running there is what makes
                # its CLAUDE.md load, with no injection on our part.
                project_store.home(proj, create=True)
            # A project's default scope saves repeating the directory on
            # every task filed under it.
            scope = payload.get("scope") or project_store.scope_for(proj) \
                or {"cwd": str(CLAUDE_CWD)}
            if not proj:
                # Work aimed at a project's directory belongs to that project.
                proj = workspaces.project_for(scope.get("cwd"), project_store.all(),
                                              scratch=CLAUDE_CWD)
            t = task_store.create(goal,
                                  title=title,
                                  role=role,
                                  project=proj,
                                  # Not "ui": a message typed into the web
                                  # chat is filed under that, and
                                  # scoping.is_work reads an assistant task
                                  # from it as a conversation turn. One
                                  # filed here is work you asked for.
                                  source=payload.get("source", "dashboard"),
                                  state=state,
                                  # Nobody is holding a live message for these,
                                  # so the runner is what will execute them.
                                  # An unrecognised one is refused by `make`,
                                  # which is what this route's ValueError
                                  # handler turns into an answer.
                                  driver=payload.get("driver") or "queue",
                                  # Filed work stands on its own, so it runs in
                                  # its own checkout rather than the tree you
                                  # are editing.
                                  isolate=True,
                                  thread=payload.get("thread", ""),
                                  filed_by=filer_role(payload),
                                  waits_for=waits,
                                  scope=scope)
            # Filed anyway -- it is a real request -- but said, so it does not
            # look queued and then quietly turn up in Needs you.
            return {"ok": True, "task": t, "held": held_reason(t)}
        except ValueError as e:
            return {"ok": False, "error": str(e)}
    if action == "edit":
        return edit_task(payload)
    if action == "wait-for":
        return wait_for_task(payload)
    if action == "contained":
        # Read-only: whether a task's branch is already on its base, by
        # content -- what an operator must show before it drops one.
        rec = task_store.get(payload.get("id", ""))
        if not rec:
            return {"ok": False, "error": "unknown task"}
        rec = dict(rec, id=payload.get("id"))
        ok, why = task_contained(rec)
        return {"ok": True, "contained": ok, "why": why,
                "branch": branches.name_for(rec)}
    if action == "tidy":
        return tidy_checkout(payload)
    if action == "run-next":
        try:
            t = task_store.run_next(payload.get("id", ""), on=payload.get("on", True) is not False,
                                    by=payload.get("by") or "the dashboard")
        except KeyError:
            return {"ok": False, "error": "unknown task"}
        except tasks.NotEditable as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "task": t}
    if action == "rework":
        # Send flagged work back with the reviewer's findings attached, so the
        # rerun addresses them rather than repeating the same thing.
        tid = payload.get("id", "")
        task = task_store.get(tid)
        if not task:
            return {"ok": False, "error": "unknown task"}
        review = (task.get("result") or {}).get("review") or {}
        findings = review.get("findings") or []
        notes = (payload.get("notes") or "").strip()
        parts = []
        if findings:
            parts.append(review_addendum(findings))
        if notes:
            # The user's own words carry more weight than the reviewer's, so
            # they go last and are labelled as coming from a person.
            parts.append(f"From {payload.get('by', 'the user')}:\n{notes}")
        if not parts:
            parts.append("Sent back for another pass.")
        try:
            # Counted when it carries findings, so the review gate does not
            # send the same work back on its own after a person already has.
            counts = ({"review_reworks": int(task.get("review_reworks") or 0) + 1,
                       "reworked_findings": list(task.get("reworked_findings") or [])
                       + list(findings)}
                      if findings else {})
            return {"ok": True, "task": send_back(tid, "\n\n".join(parts),
                                                  "sent back for rework",
                                                  by_user=True, **counts)}
        except tasks.NotEditable as e:
            return {"ok": False, "error": str(e)}
        except tasks.InvalidTransition as e:
            return {"ok": False, "error": f"not allowed: {e}"}
    if action == "approve":
        return approve_task(payload)
    if action in ("release", "resolve"):
        return take_step(action, payload)
    if action in ("close", "dig"):
        return decide_findings(action, payload)
    if action in ("land", "drop"):
        return land_or_drop(action, payload)
    if action == "refile":
        return refile_to_land(payload)
    if action in ("accept", "dismiss", "retry", "cancel"):
        target = {"accept": tasks.QUEUED, "retry": tasks.QUEUED,
                  "dismiss": tasks.CANCELLED, "cancel": tasks.CANCELLED}[action]
        tid = payload.get("id", "")
        # Cancelling a running task has to stop it, not just relabel it. It
        # used to do only the latter: the record said cancelled while the agent
        # carried on working and spending, in an isolated checkout that -- no
        # longer being owned by anything running -- the sweeper was then free
        # to delete underneath it. That happened, and took a task's first pass
        # of uncommitted work with it.
        note = ""
        rec = task_store.get(tid) or {}
        current = rec.get("state")
        # An operator's request was let through on the state its guard saw.
        # A queued task the runner claims after that is a running one the
        # guard never judged: cancelling it would kill its child. So the move
        # holds to the state the guard saw -- here, before anything is
        # stopped, and again under the store's lock in transition().
        seen = payload.get("_guard_state") or ""
        if seen and current != seen:
            return {"ok": False, "error": f"not allowed: the task is {current} now, "
                                          f"not {seen} as it was when checked"}
        if target == tasks.CANCELLED and current == tasks.RUNNING:
            note = ("stopped" if stop_task(tid) else
                    "no live child here — it was orphaned by a restart")
        elif target == tasks.CANCELLED and current == tasks.QUEUED and tid in RUNNING_TASKS:
            # A conversation's turn waiting out a landing (using_checkout) is
            # still queued -- it goes running once in -- but has a waiter here.
            note = "stopped" if stop_task(tid) else ""
        # Dismissing (and approving, in approve_task) is the moment a task stops
        # being anybody's business, and if its isolated checkout still holds uncommitted files
        # it is also the moment that work becomes unreachable -- nothing after
        # this will ever mention it again.
        #
        # So the checkout is handed back rather than reclaimed: named, with
        # what is in it, in the reply and durably in the task's own thread, and
        # left untouched on disk. Reclaiming it automatically was considered
        # and rejected on the evidence. Deleting is out by the standing rule.
        # The only non-destructive automatic reclaim is to commit the leftovers
        # onto the task's branch and release the tree -- and of the twenty-one
        # held checkouts this was written against, twenty were held by an
        # untracked .venv and a data directory. Committing those to the
        # project's own branch is a worse outcome than the problem. Whether
        # what is in there is worth keeping is a judgement about the files, so
        # it goes to the person who can make it, at the moment they are already
        # looking.
        held = holding.for_task(rec) if action == "dismiss" else None
        if held:
            note = f"{note}; {holding.short(held)}" if note else holding.short(held)
        try:
            moved = task_store.transition(
                tid, target, f"{action} via {payload.get('by', 'ui')}"
                + (f" ({note})" if note else ""),
                # Cancelling a running task is what stops it; requeueing one
                # would put a second run beside the first.
                refuse_running=tasks.RUNNING_BUSY if target == tasks.QUEUED else "",
                # A review is retried only while its task still waits on it
                # (tasks.review_wait) -- the rule the Retry buttons are drawn
                # by, checked again here under the store's lock.
                refuse_unwaited=action == "retry",
                # A Dismiss on research's findings carries the round it saw,
                # like Close: one drawn before a Dig deeper must not cancel
                # the findings that dig produced (decide_findings).
                expect_round=str(payload.get("round") or "") if action == "dismiss" else "",
                expect=seen)
            if held:
                tell_thread(rec.get("thread", ""), holding.note(held))
            return {"ok": True, "note": note, "task": moved}
        except tasks.NotEditable as e:
            return {"ok": False, "error": str(e)}
        except tasks.InvalidTransition as e:
            return {"ok": False, "error": f"not allowed: {e}"}
        except KeyError:
            return {"ok": False, "error": "unknown task"}
    return {"ok": False, "error": f"unknown action {action!r}"}


def handle_projects(payload: dict, _lifted: dict | None = None) -> dict:
    """Route for /projects — list, create and archive (localhost-trusted).

    `_lifted` is never a request's: the lift operator_refused let this go
    ahead on (publish, on your word), when it runs the action and records it."""
    action = payload.get("action", "list")
    # Asked only of a request made from inside a turn (the CLI stamps those);
    # the dashboard and your own CLI never carry the stamp.
    if _lifted is None:
        payload.pop("_user_grant", None)
        payload.pop("_lift", None)
    if _lifted is None and (payload.get("caller_role") or payload.get("caller_thread")):
        refused = operator_refused("projects", action, payload)
        if refused:
            return refused
        grant, lift = payload.pop("_user_grant", None), payload.pop("_lift", None)
        if lift:
            try:
                out = handle_projects(payload, _lifted=lift)
            except Exception:
                release_lift(lift)
                raise
            if not (out or {}).get("ok"):
                release_lift(lift)
                return out
            log.info("operator: %s %s on the word of %s (%s)%s", action,
                     payload.get("slug"), (grant or {}).get("user"), lift["via"],
                     operator_role.lift_note(lift))
            return dict(out, decided_via=lift["via"], lifted=lift)
    if action == "list":
        return {"ok": True,
                # So the nightly panel can show a project as paused rather
                # than merely quiet: the limit lives in one place and the page
                # compares against it instead of hard-coding a number.
                "proposal_limit": scoping.max_open_proposals(),
                # `unready` so a form can say an implementor filed there would
                # be held, using the rule that holds it rather than a copy.
                "projects": [dict(p, unready=projects.unready(project_store.get(p["slug"])))
                             for p in projects.summarise(
                    project_store.all(include_archived=bool(payload.get("archived"))),
                    list(task_store.all().values()), tasks.NEEDS_ATTENTION,
                    hidden=() if payload.get("archived") else
                    [p["slug"] for p in project_store.all() if p.get("archived")])]}
    if action == "get":
        # Everything the settings panel edits, as stored, and what follows
        # from it -- readiness is derived, never stored, so it cannot go stale.
        rec = project_store.get((payload.get("slug") or "").strip())
        if not rec:
            return {"ok": False, "error": "unknown project"}
        cwd = (rec.get("scope") or {}).get("cwd") or ""
        return {"ok": True, "project": rec, "unready": projects.unready(rec),
                "base": (rec.get("scope") or {}).get("branch") or "",
                "repo": bool(cwd and worktrees.is_repo(cwd))}
    if action == "title":
        slug = (payload.get("slug") or "").strip()
        if not project_store.get(slug):
            return {"ok": False, "error": f"unknown project {slug!r}"}
        title = " ".join((payload.get("title") or "").split())
        if not title:
            return {"ok": False, "error": "a project needs a name"}
        if len(title) > scoping.MAX_NAME_CHARS:
            return {"ok": False, "error": f"a name is at most {scoping.MAX_NAME_CHARS} characters"}
        # A name is how `!project <name>` and filing find a project, so two
        # cannot share one: the lookup would quietly pick either.
        other = project_store.slug_for(title)
        if other != slug and project_store.get(other):
            return {"ok": False, "error": f"`{other}` is already called that"}
        # Renamed, not re-keyed: the slug is what every task is filed under.
        return {"ok": True, "project": project_store.ensure(slug, title=title)}
    if action == "generated":
        # The dashboard's `!project generated`: paths the build regenerates,
        # which never count as uncommitted work.
        slug = (payload.get("slug") or "").strip()
        if not project_store.get(slug):
            return {"ok": False, "error": f"unknown project {slug!r}"}
        try:
            paths = projects.parse_paths(payload.get("paths") or "")
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "project": project_store.ensure(slug, generated=paths)}
    if action == "ci-gate":
        # The dashboard's `!project ci`: which GitHub workflows must pass on
        # the rebased commit before a landing moves the base.
        slug = (payload.get("slug") or "").strip()
        if not project_store.get(slug):
            return {"ok": False, "error": f"unknown project {slug!r}"}
        gate = ci.parse(payload.get("gate") or "")
        return {"ok": True, "project": project_store.ensure(slug, ci_gate=gate)}
    if action == "base":
        # Which branch this project's tasks build on and land onto -- the
        # dashboard's `!project base`. Checked against the repository: a name
        # that is not there would have every task cut from a fallback nobody
        # chose, and one already merged into the default branch is how
        # trader's research/point-in-time-universe broke landings for weeks.
        # That one is a warning, not a refusal, so the caller must say
        # `force` after seeing it; `check` asks without writing.
        slug = (payload.get("slug") or "").strip()
        rec = project_store.get(slug)
        if not rec:
            return {"ok": False, "error": f"unknown project {slug!r}"}
        want = (payload.get("branch") or "").strip()
        sc = dict(rec.get("scope") or {})
        if want.lower() in ("", "none", "default", "clear"):
            if payload.get("check"):
                return {"ok": True, "warning": "", "branch": ""}
            sc["branch"] = ""
            return {"ok": True, "warning": "", "branch": "",
                    "project": project_store.ensure(slug, scope=sc)}
        cwd = sc.get("cwd") or ""
        if not (cwd and worktrees.is_repo(cwd)):
            return {"ok": False, "error": f"{slug} has no repository to branch in"}
        got = branches.check_base(cwd, want)
        if not got["ok"]:
            return {"ok": False, "error": got["error"]}
        if payload.get("check"):
            return {"ok": True, "warning": got["warning"], "branch": want,
                    "default": got["default"]}
        if got["warning"] and not payload.get("force"):
            return {"ok": False, "error": got["warning"], "warning": got["warning"],
                    "needs_force": True}
        sc["branch"] = want
        return {"ok": True, "warning": got["warning"], "branch": want,
                "project": project_store.ensure(slug, scope=sc)}
    if action == "ensure":
        name = (payload.get("name") or "").strip()
        if not name:
            return {"ok": False, "error": "a project needs a name"}
        scope = payload.get("scope")
        return {"ok": True, "project": project_store.ensure(
            name, **({"scope": scope} if scope else {}))}
    if action == "new":
        # One step: directory, git, CLAUDE.md, registration -- and a private
        # GitHub repository only when the form's box says so.
        try:
            done = workspaces.create(
                payload.get("name") or "", project_store,
                path=(payload.get("path") or "").strip(),
                purpose=(payload.get("purpose") or "").strip(),
                github=payload.get("github") is True,
                adopt=payload.get("adopt") is True,
                owner=GITHUB_OWNER)
        except workspaces.Refused as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:
            log.exception("creating project %r failed", payload.get("name"))
            return {"ok": False, "error": f"failed: {e}"}
        return {"ok": True, "created": done, "message": workspaces.describe(done)}
    if action == "unregistered":
        return {"ok": True, "repos": unregistered_repos()}
    if action == "test-cmd":
        # How a project proves its own work. Set here as well as from Slack so
        # the dashboard can configure it; empty means unverified, which blocks
        # auto-merge rather than being treated as a pass.
        slug = (payload.get("slug") or "").strip()
        if not project_store.get(slug):
            return {"ok": False, "error": f"unknown project {slug!r}"}
        cmd = (payload.get("cmd") or "").strip()
        if cmd.lower() in ("off", "none", "clear"):
            cmd = ""
        rec = project_store.ensure(slug, test_cmd=cmd)
        install_git_guards(slug)
        return {"ok": True, "project": rec}
    if action == "auto-merge":
        slug = (payload.get("slug") or "").strip()
        rec = project_store.get(slug)
        if not rec:
            return {"ok": False, "error": f"unknown project {slug!r}"}
        on = bool(payload.get("on"))
        if on and not (rec.get("test_cmd") or "").strip():
            return {"ok": False,
                    "error": "set a test command first — nothing may land unproven"}
        rec = project_store.ensure(slug, auto_merge=on)
        install_git_guards(slug)            # may just have become ready
        return {"ok": True, "project": rec}
    if action == "publish":
        # Whether a landing is pushed. Separate from auto-merge on purpose:
        # landing is a decision about this checkout, publishing is one about
        # the remote, and a project can reasonably want the first without the
        # second. Refused without auto-merge, which is the only thing that
        # lands anything for this to publish.
        slug = (payload.get("slug") or "").strip()
        rec = project_store.get(slug)
        if not rec:
            return {"ok": False, "error": f"unknown project {slug!r}"}
        on = bool(payload.get("on"))
        if on and not rec.get("auto_merge"):
            return {"ok": False,
                    "error": "turn auto-merge on first — there is nothing to publish"}
        return {"ok": True, "project": project_store.ensure(slug, publish=on)}
    if action == "ideate":
        # Nightly review, set from the dashboard rather than only from Slack.
        # Validated here rather than in the page: "2am" should work, and a
        # typo should be refused with a reason rather than silently stored.
        slug = (payload.get("slug") or "").strip()
        if not project_store.get(slug):
            return {"ok": False, "error": f"unknown project {slug!r}"}
        want = (payload.get("at") or "").strip()
        if want.lower() in ("", "off", "none", "clear"):
            return {"ok": True, "project": project_store.ensure(slug, ideate_at="")}
        why = projects.unready(project_store.get(slug))
        if why:
            return {"ok": False, "error": f"{slug} {why}"}
        try:
            at = projects.parse_at(want)
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        return {"ok": True, "project": project_store.ensure(slug, ideate_at=at)}
    if action == "ideate-lenses":
        # The nightly review's lens override, from the dashboard. Same
        # validation as Slack's `!project ideate lenses ...`.
        slug = (payload.get("slug") or "").strip()
        out = set_ideate_lenses(slug, payload.get("lenses"))
        return {k: v for k, v in out.items() if k != "message"}
    if action == "brief":
        slug = payload.get("slug", "")
        if "brief" in payload:
            rec = project_store.set_brief(slug, payload.get("brief") or "")
            return {"ok": bool(rec), "project": rec,
                    "error": "" if rec else "unknown project"}
        return {"ok": True, "brief": project_store.brief_for(slug)}
    if action in ("retire-plan", "retire"):
        return retire_project(payload, action == "retire")
    if action in ("archive", "unarchive"):
        # Hidden from the overview and the pickers, and its tasks and threads
        # from the all-projects lists (projects.unshelved); nothing is
        # deleted, its tasks keep their label, and unarchiving brings it all
        # back.
        ok = project_store.set_archived(payload.get("slug", ""), action == "archive")
        return {"ok": ok, "error": "" if ok else "unknown project",
                "project": project_store.get(payload.get("slug", "")) if ok else None}
    return {"ok": False, "error": f"unknown action {action!r}"}


def archived_projects() -> set:
    """The archived projects' slugs: what the all-projects views leave out
    (projects.unshelved). The one place they are read for that."""
    return projects.archived_slugs(project_store.all())


def shelve_from_slack(entry: dict, arg: str) -> str:
    """`!project archive|unarchive|retire [name] [confirm]`: the dashboard's
    Archive, Unarchive and Retire, for this thread's project or the one named.

    Retire is shown first and done on `confirm`, as the dashboard asks before
    it: it closes tasks. With nothing open to close there is nothing to ask.
    """
    words = arg.split()
    verb = words[0].lower()
    rest = words[1:]
    confirm = bool(rest) and rest[-1].lower() == "confirm"
    if confirm:
        rest = rest[:-1]
    name = " ".join(rest).strip()
    slug = project_store.slug_for(name) if name else (entry.get("project") or "")
    if not slug:
        return f"Which project? `!project {verb} <name>`, or file this thread under one first."
    rec = project_store.get(slug)
    if not rec:
        return f"No project called `{name or slug}`."
    if verb in ("archive", "unarchive"):
        out = handle_projects({"action": verb, "slug": slug})
        if not out.get("ok"):
            return f"Could not {verb} `{slug}`: {out.get('error')}"
        return (f":file_cabinet: Archived *{rec.get('title') or slug}*: it and its tasks are off the "
                "board, the inbox, the pickers and the digest. `!project unarchive "
                f"{slug}` brings it all back." if verb == "archive" else
                f"*{rec.get('title') or slug}* is back.")
    plan = retire_project({"slug": slug}, act=False)
    if plan["running"]:
        return (f"`{slug}` has {len(plan['running'])} running task(s); wait for "
                "them to finish, or cancel them, then retire.")
    if plan["close"] and not confirm:
        lines = "\n".join(f"• `{t['id']}` {t['state']} — {t['title']}" for t in plan["close"][:15])
        more = f"\n…and {len(plan['close']) - 15} more" if len(plan["close"]) > 15 else ""
        return (f"Retiring *{rec.get('title') or slug}* archives it and dismisses its "
                f"{len(plan['close'])} open task(s):\n{lines}{more}\n"
                f"Done tasks and their branches are left as they are. "
                f"`!project retire {slug} confirm` to go ahead.")
    out = retire_project({"slug": slug}, act=True)
    if not out.get("ok"):
        return f"Could not retire `{slug}`: {out.get('error')}"
    left = out.get("left") or []
    return (f":file_cabinet: Retired *{rec.get('title') or slug}*: archived, "
            f"{len(out.get('closed') or [])} task(s) dismissed"
            + (f", {len(left)} could not be ({', '.join(l['id'] for l in left)})" if left else "")
            + f". `!project unarchive {slug}` brings the project back.")


def retire_project(payload: dict, act: bool) -> dict:
    """Retire a project: archive it and close its open work (projects.retire_plan).

    `act` False is the preview the confirmation shows. Archiving alone hides
    a project; retiring is for one you are done with, so nothing of it is
    left queued to run, waiting on you, or counted. Refused while one of its
    tasks runs -- Retire does not kill work -- and from inside a turn: it
    dismisses tasks, which is yours to decide, from the dashboard or with
    `!project retire` in Slack. Unarchiving brings the project back; the
    closed tasks stay closed. Each is closed as Dismiss closes it, on the
    state it was seen in, so one the runner claimed meanwhile is left alone.
    """
    slug = (payload.get("slug") or "").strip()
    rec = project_store.get(slug)
    if not rec:
        return {"ok": False, "error": "unknown project"}
    plan = projects.retire_plan(slug, task_store.all().values())
    def brief(t):
        return {"id": t.get("id"), "state": t.get("state"),
                "title": (t.get("title") or "")[:120]}
    preview = {"close": [brief(t) for t in plan["close"]],
               "running": [brief(t) for t in plan["running"]]}
    if not act:
        return {"ok": True, "slug": slug, "archived": bool(rec.get("archived")), **preview}
    if payload.get("caller_role") or payload.get("caller_thread"):
        return {"ok": False, "error": "retiring a project closes its open tasks, which is "
                                      "yours to decide: Retire on its dashboard page, or "
                                      "`!project retire` in Slack", **preview}
    if plan["running"]:
        n = len(plan["running"])
        return {"ok": False, "error": f"{n} of its tasks {'is' if n == 1 else 'are'} running; "
                                      "wait for it to finish, or cancel it, then retire",
                **preview}
    closed, left = [], []
    for t in plan["close"]:
        tid = t.get("id")
        try:
            held = holding.for_task(t)
            task_store.transition(tid, tasks.CANCELLED,
                                  f"dismiss via retire {slug}"
                                  + (f" ({holding.short(held)})" if held else ""),
                                  expect=t.get("state") or "")
            closed.append(tid)
            if held:
                tell_thread(t.get("thread", ""), holding.note(held))
        except (tasks.InvalidTransition, tasks.NotEditable, KeyError) as e:
            left.append({"id": tid, "error": str(e)})
        except Exception:
            log.exception("retire %s: closing %s failed", slug, tid)
            left.append({"id": tid, "error": "closing it failed"})
    ok = project_store.set_archived(slug, True)
    log.info("retired %s: closed %d task(s), %d left", slug, len(closed), len(left))
    return {"ok": ok, "slug": slug, "closed": closed, "left": left,
            "error": "" if ok else "unknown project",
            "project": project_store.get(slug)}


def handle_release(payload: dict) -> dict:
    """Route for /release — force-free a wedged thread (localhost-trusted).

    Automates the cleanup a stuck turn needs: kill the child (whether or not
    this process still owns it), clear the pending marker, finalize the frozen
    placeholder, and drop the stale hourglass. !stop can't do this, because a
    turn orphaned by a restart isn't in RUNNING any more.
    """
    key = payload.get("key", "")
    entry = store.get(key)
    if not entry:
        return {"ok": False, "error": "unknown thread"}

    handle = RUNNING.get(key)
    if handle:
        try:
            handle.stop()
        except Exception:
            log.exception("stopping owned turn failed for %s", key)

    pending = entry.get("pending") or {}
    sid = pending.get("session_id") or entry.get("session_id") or ""
    pids = procs.session_pids(sid)
    for pid in pids:
        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        except OSError:
            pass
    if pids:
        time.sleep(4)
        for pid in pids:
            if _alive(pid):
                try:
                    os.killpg(os.getpgid(pid), signal.SIGKILL)
                except OSError:
                    pass

    channel, _, thread_ts = key.partition(":")
    note = (":warning: _Turn released — it was killed after getting stuck. "
            "The thread's history is intact; send your message again to continue._")
    if pending.get("progress_ts"):
        try:
            with localslack.quiet():
                app.client.chat_update(channel=channel, ts=pending["progress_ts"], text=note)
            threadnotes.add(BASE_DIR, key, note)      # the placeholder was never one
        except Exception:
            log.exception("finalizing placeholder failed for %s", key)
    else:
        try:
            app.client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=note)
        except Exception:
            log.exception("posting release note failed for %s", key)
    try:
        ThreadReactions(app.client, channel, thread_ts, pending.get("msg_ts")).failed()
    except Exception:
        log.exception("clearing reactions failed for %s", key)

    recovery.clear_pending(store, key)
    # Only the turn it stopped: in the 4s above, the thread's next message
    # may have come in and put its own handle here.
    if handle is not None and RUNNING.get(key) is handle:
        RUNNING.pop(key, None)
    store.add_event(key, "released", f"stuck turn killed ({len(pids)} process(es))")
    log.warning("released thread %s (killed %d process(es))", key, len(pids))
    return {"ok": True, "killed": len(pids)}


def handle_summaries(payload: dict) -> dict:
    """Route for /summaries — regenerate thread summaries (localhost-trusted)."""
    if not SUMMARY_MODEL:
        return {"ok": False, "error": "SUMMARY_MODEL is empty (summaries disabled)"}
    force = bool(payload.get("force"))
    key = payload.get("key")
    try:
        if key:
            ok = summaries.summarize_one(store, key, binary=CLAUDE_BIN,
                                         model=SUMMARY_MODEL, env=claude_env(),
                                         force=True)
            return {"ok": ok, "summary": (store.get(key) or {}).get("summary", "")}
        return {"ok": True, **summaries.backfill(store, binary=CLAUDE_BIN,
                                                 model=SUMMARY_MODEL,
                                                 env=claude_env(), force=force)}
    except Exception as e:
        log.exception("summarize failed")
        return {"ok": False, "error": str(e)}


def handle_defer(payload: dict) -> dict:
    """Route for /defer — schedule a later turn on a thread.

    Deliberately a plain `blocked` task with a `retry_at`: the queue runner
    already requeues those when their time comes, so a wake-up costs nothing
    while it waits and survives a restart because it is a durable record
    rather than a sleeping process.
    """
    key = (payload.get("key") or "").strip()
    goal = (payload.get("goal") or "").strip()
    if not re.fullmatch(r"[A-Z0-9]+:[0-9.]+", key):
        return {"ok": False, "error": "no thread to schedule against"}
    if not goal:
        return {"ok": False, "error": "say what to check when it wakes"}
    try:
        delay = defer.parse_delay(payload.get("delay", ""))
        depth = defer.next_depth(payload.get("depth"))
    except ValueError as e:
        return {"ok": False, "error": str(e)}

    entry = store.get(key) or {}
    when = time.time() + delay
    task = task_store.create(
        goal, title=goal[:70], state=tasks.BLOCKED, driver="queue",
        source="defer", thread=key, project=entry.get("project") or "",
        # A wake-up resumes the conversation that scheduled it, as what it was:
        # the operator's thread wakes as the operator, on its allowlist.
        role=operator_role.ROLE if key == OPERATOR.thread() else "assistant",
        # The runner executes it, but it is the same conversation resuming the
        # same session: it belongs in the thread's checkout, not a worktree.
        isolate=False,
        scope={"cwd": entry.get("cwd") or str(CLAUDE_CWD)},
        retry_at=when, defers=depth,
    )
    log.info("scheduled wake-up %s on %s in %.0fs (depth %d)",
             task["id"], key, delay, depth)
    return {"ok": True, "id": task["id"], "at": when, "in_s": round(delay),
            "depth": depth, "remaining": defer.MAX_DEFERS - depth}


#: Filed per turn, so a plan that loses count cannot become fifty sessions.
_filed_this_turn: dict = {}


def filed_by_restricted_role(caller_role: str, key: str) -> bool:
    """Whether the run doing the filing is one that may not write.

    Not "unattended": an implementor runs unattended too, and files onto the
    queue, because it already has full autonomy directly. The question here is
    only whether this run is on an allowlist.

    Two independent reads, because either alone is a single point of failure.
    The role the bot put in the run's own environment is the direct answer,
    but it reaches this route back through the CLI; the role of whatever task
    is running on the thread is the bot's own record, which nothing outside
    the process touches. Either saying "restricted" is enough.

    An unrecognised name counts as restricted too: roles.get() reads a name it
    does not know as `assistant`, so a typo would otherwise be a way of buying
    full autonomy. No name at all is a person at a terminal, who files
    normally — being the person the proposed gate exists to ask.
    """
    if caller_role and (caller_role not in roles.ROLES
                        or roles.is_restricted(caller_role)):
        return True
    return any(roles.is_restricted(t.get("role") or "")
               for t in task_store.by_state(tasks.RUNNING)
               if t.get("thread") == key)


def research_parent(caller_role: str, caller_task: str, key: str) -> dict | None:
    """The research task a filing on `key` comes from, or None.

    Only ever a researcher task the bot itself has running on this thread:
    the request picks between those, it cannot name one anywhere else. Which
    one is the run's own task id, from the environment the bot set up for it;
    a run that says it is a researcher without one gets the one running here.
    Anything else on the thread is not research -- a Slack turn carries no
    task id and runs as assistant, and a researcher merely claimed and
    waiting for the thread's lock must not adopt what that turn files.
    """
    running = [t for t in task_store.by_state(tasks.RUNNING)
               if t.get("thread") == key and research.is_research(t)]
    named = [t for t in running if caller_task and t.get("id") == caller_task]
    if named:
        return named[0]
    if caller_role == research.ROLE and running:
        return running[0]
    return None


def begin_turn(key: str) -> None:
    """Give the turn about to run on this thread a fresh filing budget.

    Every path that starts a turn has to call this, not just the live Slack
    one. A task keeps the thread key it was first given for the rest of its
    life, so when the reset only happened on the Slack path, any task run a
    second time on the same key -- retried after a quota error, requeued after
    a restart, reworked, sent back -- began with a budget the previous run had
    already spent, and was refused without having filed anything. An ideator
    hit that way files nothing at all, which is its entire purpose. (Each
    night's pass is a new task on a new key, so it is a rerun that suffers,
    not the following night.)

    Called under the thread's lock, which is what makes it safe: several tasks
    can share one key -- a reviewer child, a wake-up, orphans handed back to
    the runner -- and resetting outside the lock would wipe the budget of a
    turn already running on it.

    A retry therefore gets a whole fresh budget rather than the remains of the
    attempt that failed. That is the intent: a retried pass re-derives its work
    from scratch, so what the last one spent says nothing about this one.
    """
    _filed_this_turn.pop(key, None)


def handle_file_task(payload: dict) -> dict:
    """Route for /file-task — a turn filing work it just scoped with the user.

    Separate from the dashboard's create: this one resolves the project and
    scope from the thread it was called in, so a conversation already bound to
    a project does not have to restate where its work belongs.
    """
    key = (payload.get("key") or "").strip()
    goal = (payload.get("goal") or "").strip()
    if not re.fullmatch(r"[A-Z0-9]+:[0-9.]+", key):
        return {"ok": False, "error": "no thread to file against"}

    # A proposal is not work yet. Nothing ran it past you, so it waits in
    # `proposed` until you accept it -- which is the whole point of a job that
    # thinks about your projects while you are asleep. It also files against
    # the smaller budget, because each one costs you a decision.
    #
    # Which of the two it is comes from the role that is filing, not only from
    # the flag it passed, because a flag is something a caller can leave off.
    # The ideator's allowlist is `Bash({bin} task:*)` -- a prefix, so it
    # permits an invocation with no --propose at all, and that filed straight
    # to `queued` as an implementor for the runner to execute overnight with
    # full write permissions. Read-only stops the ideator editing the tree; it
    # does not stop it commissioning an agent that will. Acceptance is a
    # person, every time, so a restricted role's work waits whatever it asked.
    caller_role = (payload.get("caller_role") or "").strip()
    restricted = filed_by_restricted_role(caller_role, key)
    # A research run's next steps are suggestions for you to decide on, not
    # work it may commission: each is a proposal, a child of the research
    # task, in its project -- through the same cap and dedup as the nightly
    # pass, whatever the CLI was asked for. The role alone is enough to force
    # the proposal; the running task is what it is filed under.
    parent = research_parent(caller_role, (payload.get("caller_task") or "").strip(), key)
    from_research = parent is not None or caller_role == research.ROLE
    propose = bool(payload.get("propose")) or restricted or from_research

    # Work you asked for, in so many words, in a turn you started in the
    # operator's thread: it files what you asked, past the open-proposal cap
    # and straight to the queue -- the cap rations ideas nobody asked for, and
    # on 2026-11-15 it refused one you did. Only there: the grant is the turn
    # you started (user_grant), so a sweep, a wake-up, ideation or a review's
    # follow-ups -- none of which you started -- never carry it.
    requested = None
    if payload.get("requested_by_user"):
        requested, why = requested_filing(payload, key, caller_role, parent, from_research)
        if why:
            log.info("refused a requested filing from %s: %s", key, why)
            return {"ok": False, "error": why, "refused": "requested"}
        propose = bool(payload.get("propose"))

    # A fix for a health check (`task --health <project>/<check>`): always a
    # proposal, always under the check's project, with the check's evidence
    # attached -- and once per (project, check) and trouble, which
    # health.proposal_refusal decides before any of the ordinary caps and
    # dedup below, which it does not replace. A decision that is the owner's
    # (a release, an App Review) is refused here: it is said, not filed.
    hrec, now, title = None, time.time(), goal[:70]
    hkey = str(payload.get("health") or "").strip().lower()
    if hkey:
        slug_check = hkey.split("/", 1)
        if len(slug_check) != 2 or not all(slug_check):
            return {"ok": False, "error": f"--health takes <project>/<check>, not {hkey!r}"}
        if HEALTH is None:
            return {"ok": False, "error": "health.json cannot be read, so no check can be proposed for"}
        hrec = HEALTH.get(*slug_check)
        err = health.proposal_refusal(hrec, task_store, now, warn_after=HEALTH_WARN_DAYS)
        if err:
            log.info("refused a health proposal for %s from %s: %s", hkey, key, err)
            return {"ok": False, "error": err}
        propose, parent, from_research = True, None, False
    state = tasks.PROPOSED if propose else tasks.QUEUED

    def held(err: str) -> None:
        """A refused next step, kept on the research task so it is said --
        or a refused health fix, kept on the check so the brief says why."""
        if hrec:
            try:
                health.hold_proposal(HEALTH, hrec["project"], hrec["check"], err)
            except Exception:
                log.exception("could not record a held health proposal for %s", hkey)
        if not parent:
            return
        try:
            rec = task_store.get(parent["id"]) or parent
            task_store.update(parent["id"], next_steps_held=research.with_held(
                rec, goal, err, time.time()))
        except Exception:
            log.exception("could not record a held next step on %s", parent["id"])

    # Named, not resolved. `ensure` creates the project's record and its home
    # directory on disk, which has to stay below the checks so a refused
    # filing leaves nothing behind; `slug_for` is the same key `by_project`
    # stores under, arrived at without writing anything -- and, unlike a bare
    # slugify, it finds a renamed project by its new title.
    entry = store.get(key) or {}
    proj = (payload.get("project") or entry.get("project") or "").strip()
    if parent:
        proj = parent.get("project") or ""
    # Filed from a failing base's own item, it is the fix, and goes under that
    # item so the runner does not hold it with the rest (basered.fix_item).
    # Not if it names another project: then it is not this base's fix.
    fixing = None if parent else basered.fix_item(
        task_store, key, (payload.get("caller_task") or "").strip())
    if fixing and (not proj or project_store.slug_for(proj) == fixing.get("project")):
        proj = fixing.get("project") or proj
    else:
        fixing = None
    # Filed anywhere else -- the operator's home thread, on your word -- it is
    # the fix when it names the item (`--fixes <id>`, or the id in its goal),
    # or is filed on your word against the project's red base (`--fixes
    # base`). Without this a fix filed away from the item's thread was held
    # with everything else, behind the failure it was filed to end.
    fixes = str(payload.get("fixes") or "").strip()
    if not fixing and not parent and not hrec:
        fixing = basered.named_fix(
            project_store, task_store, project_store.slug_for(proj) if proj else "",
            goal, fixes, on_users_word=requested is not None)
        if fixing:
            proj = fixing.get("project") or proj
    if fixes and not hrec and (not fixing or fixes not in ("base", fixing["id"])):
        why = (f"--fixes {fixes}: " + (
            "a research run's next steps are filed under it, not under a red base"
            if parent else
            f"this thread's work fixes {fixing['id']}, not {fixes}" if fixing else
            "only on the user's word (--requested-by-user), in a project (--project, "
            "or the thread's own) whose base fails its tests" if fixes == "base" else
            "names no open item of a failing base" + (f" in {proj}" if proj else ""))
            + "; file it without --fixes, or name the base-red item's id")
        held(why)
        return {"ok": False, "error": why}
    if hrec:
        proj, fixing = hrec["project"], None
    slug = project_store.slug_for(proj) if proj else ""

    # Proposals are also bounded across passes, not just within one: the
    # per-turn count starts at zero every run, so without this a nightly pass
    # keeps adding to a pile nobody has got to. Counted live from the board so
    # a pass that began while there was room still stops when the room runs
    # out. Only for a named project: `by_project("")` is every task filed
    # under no project at all, which is where mail triage puts its proposals,
    # and pooling those would refuse an unrelated filing over a count no
    # project panel can show. The nightly pass always names its project.
    open_now = (scoping.open_proposals(task_store.by_project(slug))
                if (propose or requested is not None) and slug else 0)
    if requested is not None:
        # Recorded, so the task says how full the board it skipped was.
        requested["open_proposals"] = open_now
    err = scoping.validate(goal, _filed_this_turn.get(key, 0), propose=propose,
                           open_now=0 if requested is not None else open_now,
                           slug=slug, research=from_research)
    if err:
        held(err)
        return {"ok": False, "error": err}
    if hrec:
        # Attached only now: the length rules above judged the operator's own
        # words, which the evidence would have made long enough whatever they were.
        goal = health.proposal_goal(goal, hrec, now)

    # A proposal the board already holds is refused, naming what it matched,
    # so the ideator's reply says "already open as X" instead of the morning
    # board saying it twice. Proposals only: work scoped with you in
    # conversation was agreed by the person this check exists to spare. Only
    # for a named project, for the same reason as the backlog count above.
    if propose and slug:
        # Never against the research it came out of, as file_followups never
        # weighs a review's followups against the task reviewed: a next step
        # shares that task's vocabulary by construction, and was refused as a
        # duplicate of the question it answers.
        # Nor a health fix against the check's own needs-you item, which
        # carries the same evidence by construction: it is the alarm, not
        # the work. Any other task like it is still a duplicate.
        err = dedup.duplicate(goal, task_store.by_project(slug), unmerged_survey,
                              title=title,
                              exclude=({parent["id"], parent.get("root") or parent["id"]}
                                       if parent else
                                       health.own_items(task_store, hrec["project"],
                                                        hrec["check"]) if hrec else ()))
        if err:
            log.info("refused a proposal from %s: %s", key, err)
            held(err)
            return {"ok": False, "error": err, "duplicate": True}

    role = (payload.get("role") or roles.DEFAULT_FILED).strip()
    err = roles.validate_filed(role)
    if err:
        held(err)
        return {"ok": False, "error": err}
    waits, err, hint = filing_waits(goal, slug, payload.get("after") or [])
    if err:
        held(err)
        return {"ok": False, "error": err}

    # Created only once the filing is going to happen. Naming a project makes
    # its record and its home directory on disk, and doing that above the
    # checks meant a refused filing still left one behind -- a write, done on
    # behalf of a role whose whole point is that it cannot write.
    if proj:
        proj = project_store.ensure(proj)["slug"]
        project_store.home(proj, create=True)

    scope = project_store.scope_for(proj) or {"cwd": entry.get("cwd") or str(CLAUDE_CWD)}
    # Filed by a nightly review, a proposal carries the lens that review looked
    # through, so what is accepted can be counted per lens. Read off the
    # ideation task the bot has running on this thread, never from the caller.
    lens = (ideation.filed_under(task_store, (payload.get("caller_task") or "").strip(), key)
            if propose and not parent and not hrec else "")
    task = task_store.create(
        goal, title=title, role=role, project=proj, lens=lens,
        # Work scoped with you is queued: it was already reviewed by the person
        # the proposed gate exists to ask. A proposal nobody has seen is not.
        state=state, driver="queue",
        source=(research.SOURCE if parent else
                "ideation" if propose else "scoped"),
        # Who filed it, so the operator may dismiss its own proposals and no
        # one else's (operator_role.tasks_guard).
        filed_by=filer_role({"caller_role": caller_role, "caller_thread": key}),
        # On your explicit request: past the cap, and whose word it was.
        **({"requested_by_user": requested} if requested is not None else {}),
        # Filed work, not the conversation that scoped it: whoever runs it
        # starts fresh, so it gets its own checkout.
        isolate=True,
        scope=scope,
        waits_for=waits,
        **({"parent": parent["id"], "root": parent.get("root") or parent["id"],
            "source_ref": parent["id"]} if parent else
           {"parent": fixing["id"], "root": fixing.get("root") or fixing["id"]}
           if fixing else
           {"source_ref": health.proposal_ref(hrec["project"], hrec["check"])}
           if hrec else {}),
    )
    _filed_this_turn[key] = _filed_this_turn.get(key, 0) + 1
    if requested is not None:
        try:
            task_store.record_decision(
                task["id"], f"filed on the request of {requested['by']} "
                f"({requested['source']}) via operator: {requested['notes']}",
                operator_role.DECIDED_BY, requested["ts"], via=requested["source"])
        except Exception:
            log.exception("could not record the request %s was filed on", task["id"])
    if hrec:
        # The check -> task link the brief reads ("proposal tsk_x open since
        # Tuesday"). Should it fail to save, proposal_of still finds the task
        # by its source_ref, so it is not filed twice.
        try:
            health.link_proposal(HEALTH, hrec["project"], hrec["check"], task["id"], now)
        except Exception:
            log.exception("could not link %s to health check %s", task["id"], hkey)
    log.info("filed task %s from %s (project=%s role=%s state=%s%s%s)",
             task["id"], key, proj or "-", role, state,
             " restricted-caller" if restricted else "",
             f" next step of {parent['id']}" if parent else "")
    if fixing:
        log.info("filed task %s fixes %s's red base (%s)", task["id"],
                 fixing.get("project") or "-", fixing["id"])
    return {"ok": True, "id": task["id"], "project": proj, "state": state,
            **({"fixes": fixing["id"]} if fixing else {}),
            "role": role, "cwd": scope.get("cwd", ""),
            "requested_by_user": requested is not None,
            **({"waits_for": waits} if waits else {}),
            **({"names_unlanded": hint} if hint else {}),
            **({"decided_via": requested["source"]} if requested is not None else {}),
            "remaining": scoping.limit_for(propose, from_research) - _filed_this_turn[key]}


def requested_filing(payload: dict, key: str, caller_role: str, parent, from_research
                     ) -> tuple[dict | None, str]:
    """({by, ts, notes, at}, "") for a filing the operator makes on your
    explicit request (`task --requested-by-user --notes "<your words>"`), or
    (None, why not).

    It must be the operator, in its home thread, in a turn you started there
    with your own message, Slack or dashboard (the live grant: user_grant), quoting what
    you asked for. Never a health fix (that has its own once-per-check rule)
    or a research run's next steps."""
    if filer_role({"caller_role": caller_role, "caller_thread": key}) != operator_role.ROLE:
        return None, ("--requested-by-user is the operator's, filing what the user asked "
                      "for in its own thread")
    if str(payload.get("health") or "").strip() or parent or from_research:
        return None, "--requested-by-user files the user's own request, not a health fix or research step"
    grant = user_grant({"caller_thread": key, "caller_grant": payload.get("caller_grant"),
                        "caller_task": payload.get("caller_task")})
    if not grant:
        return None, ("--requested-by-user only in a turn the user started with their own "
                      "message (Slack or the dashboard) in the operator's thread -- never a sweep, a wake-up "
                      "or ideation; file it as a proposal (the cap applies) or ask them")
    notes = " ".join(str(payload.get("notes") or "").split())
    if not notes:
        return None, "--requested-by-user needs --notes quoting what the user asked for"
    # The notes are the record that you asked: they must quote your message,
    # or the operator could file anything and say you wanted it.
    why = operator_role.request_quote_refusal(notes, grant.get("text") or "")
    if why:
        return None, why
    # And the goal is what you asked for: a real quote beside an unrelated
    # goal would file that goal past the cap on your word.
    why = operator_role.request_goal_refusal(payload.get("goal") or "", grant.get("text") or "")
    if why:
        return None, why
    return {"by": grant["user"], "ts": grant["ts"], "notes": notes[:500],
            "source": operator_role.grant_source(grant), "via": grant.get("via") or "",
            "at": time.time()}, ""


def handle_hide(payload: dict) -> dict:
    """Route for /hide — take a thread out of the dashboard's default list.

    Hidden, never deleted: dropping a record destroys its title, summary, cost
    history and file list along with the session, and "I am done looking at
    this" is not "erase what it cost me".
    """
    action = payload.get("action", "hide")
    if action == "bulk":
        days = float(payload.get("days") or 30)
        kinds = tuple(payload.get("kinds") or ())
        # The operator's home is pinned on the dashboard: tidy never puts it away.
        keys = store.hide_older_than(days, kinds=kinds, keep={OPERATOR.thread()} - {""})
        log.info("hid %d thread(s) untouched for %sd%s", len(keys), days,
                 f" (kinds={','.join(kinds)})" if kinds else "")
        return {"ok": True, "hidden": len(keys), "keys": keys}
    key = payload.get("key", "")
    if not store.get(key):
        return {"ok": False, "error": "unknown thread"}
    if action != "unhide" and key == OPERATOR.thread():
        # Pinned on the dashboard, which offers no hide for it.
        return {"ok": False, "error": "the operator's home thread is pinned, not hidden"}
    ok = store.set_hidden(key, action != "unhide")
    return {"ok": ok, "key": key, "hidden": action != "unhide"}


#: Plan ids whose entries this process is running for a press on the
#: dashboard: a restart would cut them off part-way, so a drain waits on them
#: (drain.busy) and none starts while one is in force.
_plan_runs: set[str] = set()
_plan_runs_guard = threading.Lock()


def plan_card_now() -> dict | None:
    """The last recorded plan as the dashboard's card (operator_role.plan_card)."""
    descriptions = {d["name"]: d["description"] for d in ops.describe()}
    card = operator_role.plan_card(OPERATOR.plan_view(), descriptions)
    if card:
        with _plan_runs_guard:
            card["running"] = card["id"] in _plan_runs
    return card


def handle_plan(payload: dict, client=None, server=None) -> dict:
    """Route for /plan -- the operator's recorded plan of ops, as the
    dashboard's card shows it (`show`), and the card's buttons: `run`
    (`entries`: "all" or the entry numbers ticked) and `decline` (Not now).

    A press answers the plan exactly as your typed reply in its thread would
    (OperatorState.answer_plan_from_dashboard): only the live plan -- recorded
    less than a day ago in the operator's current thread -- only while no
    answer has been given, and only once; what it does not choose never runs,
    and after it no message answers the plan. The bot then runs the chosen
    entries itself, one at a time, each claimed once (use_plan_entry), and
    writes each one's outcome onto the plan for the card to show.

    Your press, verifiably: a `dashboard_owner` the visualizer vouched for
    (dashowner.verify, as for a typed message that carries your grant) on a
    connection the visualizer's launchd job opened (from_visualizer) -- the
    same bar a "yes" typed in the dashboard's chat must clear. Never from
    inside a turn: a request the CLI stamped (a sweep, a wake-up, any turn)
    is refused, so nothing the operator does can press the button."""
    payload = dict(payload or {})
    action = str(payload.get("action") or "show")
    if action == "show":
        return {"ok": True, "plan": plan_card_now()}
    if action not in ("run", "decline", "dismiss"):
        return {"ok": False, "error": f"unknown action {action!r}"}
    if any(payload.get(k) for k in ("caller_role", "caller_thread", "caller_task",
                                    "caller_grant")):
        return {"ok": False, "refused": "turn",
                "error": "refused: a plan is answered by you, on the dashboard or in its "
                         "thread -- never from inside a turn (a sweep, a wake-up or any other)"}
    owner = None
    if "dashboard_owner" in payload:
        ok, why = dashowner.from_visualizer(client, server, WEB_PEER_PROBE)
        if ok:
            owner = dashboard_owner({"_web": True, "_web_owner": payload["dashboard_owner"]})
        else:
            log.warning("plan: dashboard_owner dropped -- %s", why)
    if not owner:
        return {"ok": False, "refused": "owner",
                "error": "refused: only you can answer the operator's plan -- open the "
                         "dashboard through Tailscale on your own device (or say yes in "
                         "its thread)"}
    plan_id = str(payload.get("plan_id") or "")
    via = f"dashboard ({owner.get('login') or '?'} on {owner.get('node') or '?'})"
    if action in ("decline", "dismiss"):
        # Not now, and the card's x: the card goes for good, whatever state
        # the plan is in -- a plan still waiting is declined (nothing in it
        # runs), one spent, answered, expired or replaced just cleared.
        if not plan_id:
            return {"ok": False, "error": "name the plan to clear (plan_id)"}
        with _plan_runs_guard:
            # (plan_card_now takes this guard too: answer it after, not in here.)
            running = plan_id in _plan_runs
            if not running:
                rec, what = OPERATOR.dismiss_plan(plan_id, by=str(owner.get("login") or ""),
                                                  via=via)
        if running:
            return {"ok": False, "error": "this plan is running what you chose; "
                                          "clear it once it has finished",
                    "plan": plan_card_now()}
        if not rec:
            return {"ok": False, "refused": "plan", "error": f"refused: {what}",
                    "plan": plan_card_now()}
        log.info("plan %s %s on the dashboard by %s", plan_id, what, owner.get("login"))
        if what == "declined":
            tell_thread(rec.get("thread") or "",
                        f":no_entry_sign: Not now -- you declined plan {plan_id} on the "
                        "dashboard; nothing in it runs.")
        return {"ok": True, "declined": what == "declined", "dismissed": True,
                "plan": plan_card_now()}
    want = payload.get("entries")
    live = OPERATOR.plan() or {}
    if want == "all":
        chosen = [e["n"] for e in live.get("entries") or [] if not e.get("used")]
    elif isinstance(want, list) and want:
        chosen = want
    else:
        return {"ok": False, "error": "tick at least one entry, or press Run all"}
    if not chosen and live.get("id") == plan_id:
        # Run all on the live plan with nothing left: an answer that runs
        # nothing is Not now's, never Run's. (Any other plan is refused below,
        # saying why.)
        return {"ok": False, "refused": "plan", "error": "refused: this plan has no entry left to run",
                "plan": plan_card_now()}
    with _plan_runs_guard:
        # Under the guard the drain waits on (drain.busy reads _plan_runs):
        # a run either was refused here or is in _plan_runs.
        if action == "run" and DRAIN.remaining() > 0:
            return {"ok": False, "refused": "drain",
                    "error": "a deploy is draining the bot, and a restart would cut the plan "
                             "off part-way; nothing ran -- press again once it has restarted"}
        if plan_id in _plan_runs:
            return {"ok": False, "error": "this plan is already running"}
        answered, why = OPERATOR.answer_plan_from_dashboard(
            plan_id, chosen, by=str(owner.get("login") or ""), via=via)
        if answered:
            # What the plan recorded as chosen (whole numbers, once each, in
            # order) -- never the request's own list.
            chosen = list(answered.get("chosen") or [])
            if chosen:
                _plan_runs.add(plan_id)
    if not answered:
        # Outside the guard: the card reads it too.
        return {"ok": False, "refused": "plan", "error": f"refused: {why}",
                "plan": plan_card_now()}
    log.info("plan %s run on the dashboard by %s: entries %s", plan_id,
             owner.get("login"), ", ".join(map(str, chosen)))
    for n in chosen:
        OPERATOR.set_entry_result(plan_id, n, {"state": "queued"})
    threading.Thread(target=run_plan_entries, name=f"plan-{plan_id}", daemon=True,
                     args=(answered, chosen, owner, via)).start()
    return {"ok": True, "running": chosen, "plan": plan_card_now()}


def run_plan_entries(plan: dict, chosen: list, owner: dict, via: str) -> None:
    """The entries of `plan` your press chose, run in order, each once: an op
    as `silkworm ops run` would (ops.run), a guarded entry as its dashboard
    button would (land or approve the task, turn publish on) -- you pressed
    it. Each one's outcome is written onto the plan (State.set_entry_result),
    and the thread is told what ran."""
    plan_id, lines = plan["id"], []
    by = str(owner.get("login") or "")
    try:
        for n in chosen:
            entry = next((e for e in plan.get("entries") or [] if e.get("n") == n), None)
            if not entry:
                continue
            OPERATOR.set_entry_result(plan_id, n, {"state": "running", "at": time.time()})
            if not OPERATOR.use_plan_entry(plan_id, n, run_by="dashboard",
                                           answer=plan.get("answered") or "-"):
                res = {"ok": False, "tail": "not run: it has already run, or the plan changed"}
            else:
                try:
                    res = run_plan_entry(plan_id, entry, by, via)
                except Exception as e:
                    log.exception("plan %s entry %s failed", plan_id, n)
                    res = {"ok": False, "tail": f"could not run it: {type(e).__name__}: {e}"}
                if res.get("not_started"):
                    # Never began (the op was already running): not spent, so
                    # the card does not call it run -- though only a new plan
                    # can ask for it again, this one being answered.
                    OPERATOR.release_plan_entry(plan_id, n)
            res.pop("not_started", None)
            res = dict(res, state="ok" if res.get("ok") else "failed", at=time.time(),
                       tail=str(res.get("tail") or "")[-ops.TAIL_CHARS:])
            OPERATOR.set_entry_result(plan_id, n, res)
            cmd = " ".join([entry["name"], *entry.get("args", [])])
            lines.append(f"{n}. `{cmd}` -- {'ok' if res['ok'] else 'failed'}"
                         + (f": {res['tail'][-200:]}" if res["tail"] and not res["ok"] else ""))
    finally:
        with _plan_runs_guard:
            _plan_runs.discard(plan_id)
    tell_thread(plan.get("thread") or "",
                f":arrow_forward: You ran plan {plan_id} from the dashboard:\n" + "\n".join(lines))


def run_plan_entry(plan_id: str, entry: dict, by: str, via: str) -> dict:
    """{ok, exit?, tail} of one entry, run on your press."""
    name, args, n = entry["name"], list(entry.get("args") or []), entry["n"]
    if entry.get("guard"):
        item = args[0] if args else ""
        if name == "publish":
            out = handle_projects({"action": "publish", "slug": item, "on": True})
        else:
            out = handle_tasks({"action": name, "id": item})
            if out.get("ok"):
                lift = {"guard": entry["guard"], "how": "plan", "plan_id": plan_id,
                        "entry": n, "via": operator_role.VIA_DASHBOARD}
                try:
                    task_store.record_decision(
                        item, f"{name} from the operator's plan {plan_id} entry {n}, "
                              f"pressed on the {via}", f"user via {via}"[:80],
                        f"dashboard:{plan_id}:{n}", via=via, lift=lift)
                except Exception:
                    log.exception("could not record the plan press on %s", item)
        return {"ok": bool(out.get("ok")),
                "tail": str(out.get("note") or out.get("error") or ("done" if out.get("ok")
                                                                    else "refused"))}
    p = ops.plan(name, args, ops_context())
    env = git_guard.strip(dict(os.environ))
    env.pop(operator_role.GRANT_VAR, None)
    record = {"by": by or "dashboard", "notes": f"plan {plan_id} entry {n}, pressed on the {via}",
              "caller_role": "", "thread": "", "task": "", "plan_id": plan_id,
              "plan_entry": n, "decided_via": via}
    try:
        rec = ops.run(p, env=env, log_path=OPS_LOG, record=record)
    except ops.Refused as e:
        return {"ok": False, "not_started": True,
                "tail": f"not run: {e} -- ask the operator to record it again"}
    return {"ok": bool(rec.get("ok")), "exit": rec.get("exit"), "tail": rec.get("tail") or ""}


#: The Playground's mocks (mocks.py): the bot is the one writer.
MOCKS = mocks.MockStore(BASE_DIR / "mocks")


def mock_thread(key: str, caller_task: str) -> str:
    """The thread a mock published now belongs to -- where "made by" links
    and your comments on it go -- or "". Not simply the thread the request
    names: a turn's environment is its own to change, and a comment is
    posted there. So it is the thread of the task the bot has running under
    `caller_task`, else `key` only if the bot has a turn running on it now --
    and never the operator's thread, whose messages it acts on."""
    running = task_store.by_state(tasks.RUNNING)
    mine = [t for t in running if caller_task and t.get("id") == caller_task]
    if mine:
        key = mine[0].get("thread") or ""
    elif not any(t.get("thread") == key for t in running):
        key = ""
    if not re.fullmatch(r"[A-Z0-9]+:[0-9.]+", key or "") or key == OPERATOR.thread():
        return ""
    return key


def open_model_file(payload: dict) -> dict:
    """/mocks open_file: {path, task?} -- a .scad or .stl a thread holds,
    clicked in the dashboard (its /api/models, behind its own gates), opened
    as a model: the one already published from these bytes, else rendered and
    published now (modelclick.py). The dashboard's only, never a turn's: one
    the CLI stamped is refused. The project is the named task's, else the
    thread's that holds the file; comments go to that thread -- never the
    operator's."""
    if payload.get("caller_role") or payload.get("caller_task") or payload.get("caller_thread"):
        return {"ok": False, "error": "opening a file as a model is the dashboard's, not a turn's"}
    path = str(payload.get("path") or "")
    sessions = store.all()
    key, _rec = modelclick.owner_of(sessions, path)
    if key is None:
        return {"ok": False, "error": "not a file of any thread"}
    project = ""
    tid = str(payload.get("task") or "").strip()
    t = task_store.get(tid) if tid else None
    if t:
        project = t.get("project") or ""
    else:
        tid = ""
        project = (sessions.get(key) or {}).get("project") or ""
    thread = "" if key == OPERATOR.thread() else key
    out = modelclick.open_file(path, sessions, MOCKS, project=project, thread=thread,
                               task=tid, openscad=models.openscad_path())
    if out.get("ok"):
        log.info("mocks: %s opened as %s v%s (%s)", Path(path).name, out["id"], out["version"],
                 "reused" if out.get("reused") else "rendered")
    return out


def handle_mocks(payload: dict) -> dict:
    """Route for /mocks -- `silkworm mock publish` and the Playground.

    publish: {path, title, project?, key, caller_task, kind?, order?}. kind
    "model" is `silkworm model publish`'s rendered STL parts. The CLI only names a
    path (a turn runs in a worktree; the store is this install's); the copy is
    made here, by mocks.collect's rules. The thread and task are the turn's
    own, from the environment the bot gave it -- what "made by" links to.
    comment: {id, v?, text}. Only recorded here; the page posts the same note
    into the mock's thread through /api/send, the dashboard's own send.
    """
    action = str(payload.get("action") or "")
    try:
        if action == "publish":
            key = mock_thread(str(payload.get("key") or "").strip(),
                              str(payload.get("caller_task") or ""))
            want = str(payload.get("project") or "").strip()
            if want:
                slug = project_store.slug_for(want)
                if not slug or not project_store.get(slug):
                    return {"ok": False, "error": f"no project {want!r}"}
            else:
                slug = ((store.get(key) or {}).get("project") or "") if key else ""
            kind = str(payload.get("kind") or "page")
            order = payload.get("order")
            order = [str(x) for x in order][:100] if isinstance(order, list) else None
            out = MOCKS.publish(str(payload.get("path") or ""), str(payload.get("title") or ""),
                                project=slug, task=str(payload.get("caller_task") or ""),
                                thread=key, by=str(payload.get("caller_role") or ""),
                                kind=kind, order=order)
            rec = out["mock"]
            log.info("mocks: %s v%d published (%s)", rec["id"], out["version"],
                     rec.get("project") or "no project")
            return {"ok": True, "id": rec["id"], "version": out["version"], "new": out["new"],
                    "title": rec["title"], "project": rec.get("project") or "", "kind": kind,
                    "link": f"/?view=playground&mock={rec['id']}&v={out['version']}"}
        if action == "open_file":
            return open_model_file(payload)
        if action == "comment":
            out = MOCKS.comment(str(payload.get("id") or ""), str(payload.get("text") or ""),
                                v=payload.get("v"), by="you")
            thread = out["mock"].get("thread") or ""
            # Never into the operator's thread, whatever the record says.
            if thread and thread == OPERATOR.thread():
                thread = ""
            return {"ok": True, "comment": out["comment"], "thread": thread}
    except mocks.Refused as e:
        return {"ok": False, "error": str(e)}
    except OSError as e:
        return {"ok": False, "error": f"could not store it: {e}"}
    return {"ok": False, "error": f"unknown action {action!r}"}



#: Every run of a named op (ops.py), and every refusal of a well-formed one.
OPS_LOG = BASE_DIR / "logs" / "ops.jsonl"


def ops_context() -> "ops.Context":
    return ops.Context(project=lambda slug: project_store.get(slug),
                       python=sys.executable, silkworm_bin=SILKWORM_BIN,
                       uid=os.getuid(), launch_agents=Path.home() / "Library" / "LaunchAgents")


def decline_ops_plan(payload: dict) -> dict:
    """`silkworm ops plan --decline`: the recorded plan's card cleared off
    the dashboard, so a stuck one can always go. A plan still waiting for its
    answer is declined (nothing in it runs, and no message answers it after,
    as Not now on its card); one already spent, answered, expired or replaced
    is just cleared, and nothing more from it runs. Your terminal, or the
    operator withdrawing its own plan from a turn in its own thread -- no other
    turn. Refused while entries a press chose are still running."""
    payload = payload or {}
    in_turn = bool(payload.get("caller_role") or payload.get("caller_thread"))
    if in_turn and (payload.get("caller_role") != operator_role.ROLE
                    or not OPERATOR.thread()
                    or payload.get("caller_thread") != OPERATOR.thread()):
        # Your answer is yours: from inside a turn, only the operator, in its
        # own thread, may withdraw the plan it recorded.
        return {"ok": False, "refused": "turn",
                "error": "only the operator, in its own thread, declines its plan from a turn "
                         "(or you, from your terminal or the dashboard)"}
    by = str(payload.get("by") or ("operator" if in_turn else "cli"))
    plan_id = str(payload.get("plan_id") or "")
    with _plan_runs_guard:
        rec = OPERATOR.plan_view()
        if rec and rec.get("id") in _plan_runs:
            return {"ok": False, "error": f"plan {rec['id']} is running what was chosen; "
                                          "decline it once it has finished"}
        rec, what = OPERATOR.dismiss_plan(plan_id, by=by, via=f"cli ({by})")
    if not rec:
        return {"ok": False, "error": what}
    log.info("plan %s %s by %s (ops plan --decline)", rec.get("id"), what, by)
    if what == "declined":
        tell_thread(rec.get("thread") or "",
                    f":no_entry_sign: Plan {rec.get('id')} declined (`silkworm ops plan "
                    f"--decline`, by {by}); nothing in it runs.")
    return {"ok": True, "plan_id": rec.get("id"), "outcome": what,
            "status": (OPERATOR.plan_view() or {}).get("status") or ""}


def handle_ops(payload: dict) -> dict:
    """Route for /ops: the named operations of ops.py -- `list`, `log`, and
    `run` (name, args, by, notes).

    The bot runs them, not the CLI: your grant lives here, and so does a
    process no turn's sandbox confines. A request from inside a turn (the CLI
    stamps those) may run an op that changes something only with the live
    grant of the turn you started in the operator's home thread (user_grant)
    -- so never from a sweep or a wake-up. One from your own terminal or the
    dashboard carries no stamp, and is you.
    """
    payload = payload or {}
    action = str(payload.get("action") or "list")
    if action == "list":
        return {"ok": True, "ops": ops.describe()}
    if action == "log":
        try:
            n = max(1, min(200, int(payload.get("n") or 20)))
        except (TypeError, ValueError):
            n = 20
        return {"ok": True, "runs": ops.read_log(OPS_LOG, n)}
    if action == "plan":
        return record_ops_plan(payload)
    if action == "show-plan":
        live = OPERATOR.plan()
        return {"ok": True, "plan": live, "lines": operator_role.plan_lines(live)}
    if action == "decline-plan":
        return decline_ops_plan(payload)
    if action != "run":
        return {"ok": False, "error": f"unknown action {action!r}"}
    name = str(payload.get("name") or "")
    args = payload.get("args") or []
    if not isinstance(args, list):
        return {"ok": False, "error": "args is a list", "refused": "args"}
    try:
        plan = ops.plan(name, args, ops_context())
    except ops.Refused as e:
        return {"ok": False, "error": str(e), "refused": "args"}
    in_turn = bool(payload.get("caller_role") or payload.get("caller_thread"))
    grant = user_grant(payload) if in_turn else None
    notes = str(payload.get("notes") or "")
    record = {"by": str(payload.get("by") or ("operator" if in_turn else "cli")),
              "notes": " ".join(notes.split())[:500],
              "caller_role": str(payload.get("caller_role") or ""),
              "thread": str(payload.get("caller_thread") or ""),
              "task": str(payload.get("caller_task") or "")}
    if grant:
        record.update(decided_by=grant["user"], decided_ts=grant["ts"],
                      decided_via=operator_role.grant_source(grant))
    # An entry of the plan the operator showed you, which your message
    # approved in plain words ("yes", "do 2"): that names it for you. Exactly
    # that entry, with exactly its arguments, once.
    entry_n, plan_id, why = payload.get("plan_entry"), "", ""
    if entry_n not in (None, ""):
        live = OPERATOR.plan() if in_turn else None
        # The recorded plan too, so a refusal says what became of it (run
        # from its card hours ago, say) rather than leave the operator to guess.
        why = (operator_role.plan_refusal(grant, entry_n, plan.name, plan.args, live,
                                          view=OPERATOR.plan_view())
               if in_turn else "refused: --plan-entry is for a turn answering a plan")
        if not why:
            plan_id, entry_n = live["id"], int(entry_n)
            record.update(plan_id=plan_id, plan_entry=entry_n)
    if not why:
        why = ops.refusal(plan, in_turn=in_turn, grant=grant, notes=notes,
                          planned=bool(plan_id))
    if not why and plan_id and not OPERATOR.use_plan_entry(plan_id, entry_n,
                                                            run_by=record["task"]):
        why = f"refused: entry {entry_n} of the plan has already run, or the plan changed"
    if why:
        log.info("ops: %s refused (%s)", plan.name, why[:120])
        ops.append_log(OPS_LOG, dict(record, at=time.time(), op=plan.name, args=plan.args,
                                     refused=why))
        return {"ok": False, "error": why, "refused": "grant"}
    env = git_guard.strip(dict(os.environ))
    env.pop(operator_role.GRANT_VAR, None)
    log.info("ops: running %s %s for %s%s", plan.name, plan.args, record["by"],
             f" on the word of {grant['user']} ({grant['ts']})" if grant else "")
    try:
        rec = ops.run(plan, env=env, log_path=OPS_LOG, record=record)
    except ops.Refused as e:
        if plan_id:
            # Never started: the entry is still there to run.
            OPERATOR.release_plan_entry(plan_id, entry_n)
        return {"ok": False, "error": str(e), "refused": "busy"}
    return {"ok": True, "run": rec}


def guarded_plan_entry(action: str, item: str) -> tuple[dict | None, str]:
    """A plan entry for a guarded action, or (None, why not): land or approve
    a task whose branch changes its project's live configuration (needs
    trader-config), or turn publish on where it is off (needs publish). With
    the guard it needs and a one-line summary of what changes live, for the
    user to read before saying yes. One that needs neither is refused: the
    user's plain word already covers it."""
    item = item.strip().strip("`").lower()
    if not re.fullmatch(r"[a-z0-9_][a-z0-9_.-]{0,80}", item):
        return None, f"`{item}` is not a task id or project"
    if action in ("land", "approve"):
        task = task_store.get(item)
        if not task:
            return None, f"no task {item}"
        paths = task_live_paths(task)
        if not paths:
            return None, (f"{item} changes none of its project's live configuration, so "
                          f"it needs no plan entry: the user's word ({action} {item}) "
                          "covers it")
        shown = ", ".join(paths[:6]) + (f" and {len(paths) - 6} more" if len(paths) > 6 else "")
        summary = (f"lands {branches.name_for(task)} into {task_base(task) or 'its base'}; "
                   f"changes {task.get('project') or 'its project'}'s live config: {shown}")
        return {"name": action, "args": [item], "guard": "trader-config",
                "summary": summary}, ""
    if action == "publish":
        rec = project_store.get(item)
        if not rec:
            return None, f"unknown project {item!r}"
        if item in operator_role.LIVE_CONFIG:
            return None, (f"{item}'s settings are its live configuration: that needs "
                          f"`!approve trader-config {item}`")
        if rec.get("publish"):
            return None, f"publish is already on for {item}"
        return {"name": "publish", "args": [item], "guard": "publish",
                "summary": (f"turns publish on for {item}: every landing there is "
                            "pushed to origin from then on")}, ""
    return None, f"`{action}` is not a guarded action a plan records (land, approve, publish)"


def record_ops_plan(payload: dict) -> dict:
    """/ops plan: the ops the operator just proposed to you, recorded as the
    one pending plan (operator_role.State.set_plan), numbered from 1.

    Only an operator turn in its home thread records one -- a sweep's
    included: it proposes, and nothing runs until a turn you start answers it.
    Each entry is checked as a run would be (ops.plan), and must change
    something: what only reads needs no one's yes. An entry may instead be a
    guarded action -- {action: land|approve|publish, item} -- that needs
    trader-config or publish lifted (guarded_plan_entry)."""
    thread = OPERATOR.thread()
    # Its home thread is where only its turns run (caller_is_operator reads
    # the thread as the operator's), and where your answer will come.
    if not thread or str(payload.get("caller_thread") or "") != thread:
        return {"ok": False, "refused": "plan",
                "error": "only an operator turn in its home thread records a plan"}
    entries = payload.get("entries")
    if not isinstance(entries, list) or not entries:
        return {"ok": False, "error": "a plan names at least one op", "refused": "args"}
    if len(entries) > operator_role.MAX_PLAN:
        return {"ok": False, "refused": "args",
                "error": f"at most {operator_role.MAX_PLAN} ops in one plan"}
    clean = []
    for i, e in enumerate(entries, 1):
        if isinstance(e, dict) and e.get("action"):
            entry, why = guarded_plan_entry(str(e.get("action")), str(e.get("item") or ""))
            if why:
                return {"ok": False, "error": f"entry {i}: {why}", "refused": "args"}
            clean.append(entry)
            continue
        if not isinstance(e, dict) or not isinstance(e.get("args") or [], list):
            return {"ok": False, "error": f"entry {i} is not {{name, args}}", "refused": "args"}
        try:
            p = ops.plan(str(e.get("name") or ""), list(e.get("args") or []), ops_context())
        except ops.Refused as err:
            return {"ok": False, "error": f"entry {i}: {err}", "refused": "args"}
        if p.read_only:
            return {"ok": False, "refused": "args",
                    "error": f"entry {i} (`{p.name}`) only reads: run it, it needs no yes"}
        clean.append({"name": p.name, "args": list(p.args)})
    by = str(payload.get("by") or "operator")
    rec = OPERATOR.set_plan(clean, by=by, thread=thread,
                            task=str(payload.get("caller_task") or ""))
    log.info("ops: plan %s recorded by %s: %s", rec["id"], by,
             "; ".join(operator_role.plan_lines(rec)))
    if any(e.get("guard") for e in rec["entries"]):
        # A yes to a guarded entry lands trader's live config or turns
        # publishing on: you read the entries as Silkworm recorded them, not
        # only as the operator retells them.
        tell_thread(thread, ":clipboard: Plan recorded -- a yes in this thread "
                    "(\"do 2\", \"all but 1\") approves these, as Silkworm has them:\n"
                    + "\n".join(operator_role.plan_lines(rec)))
    return {"ok": True, "plan": rec, "lines": operator_role.plan_lines(rec)}



server = LocalServer(APPROVAL_PORT)
server.route("/plan", handle_plan, peer=True)
server.route("/session-event", handle_session_event)
server.route("/status", handle_status)
server.route("/drain", handle_drain)
server.route("/revision", handle_revision)
server.route("/tell", handle_tell)
server.route("/web-message", handle_web_message, peer=True)
server.route("/voice", handle_voice, peer=True, stream=True)
server.route("/voice-cancel", handle_voice_cancel)
server.get("/voice/audio/", handle_voice_audio)
server.route("/thread-state", handle_thread_state)
server.route("/push", handle_push)
server.route("/register-terminal", handle_register_terminal)
server.route("/learnings", handle_learnings)
server.route("/summaries", handle_summaries)
server.route("/release", handle_release)
server.route("/releases", handle_releases)
server.route("/titles", handle_titles)
server.route("/tasks", handle_tasks)
server.route("/projects", handle_projects)
server.route("/ops", handle_ops)
server.route("/defer", handle_defer)
server.route("/file-task", handle_file_task)
server.route("/hide", handle_hide)
server.route("/mocks", handle_mocks)

approvals: ApprovalManager | None = None
if CLAUDE_APPROVAL_MODE == "slack":
    def _resolve_thread(session_id: str):
        if session_id in ACTIVE_SESSIONS:
            return ACTIVE_SESSIONS[session_id]
        key = store.find_by_session(session_id)
        if key:
            ch, ts = key.split(":", 1)
            return ch, ts
        return None

    approvals = ApprovalManager(
        app.client, timeout=APPROVAL_TIMEOUT,
        auto_allow=APPROVAL_AUTO_ALLOW, allowed_users=ALLOWED_USERS,
        resolve_thread=_resolve_thread)
    approvals.register(app)
    server.route("/approve", approvals.handle_request)

# The task board, for when the dashboard is out of reach: one message in a
# private channel, kept current. (It was the app's Home tab until that turned
# out to send Reply in Slack's Threads view to Home instead of the thread.)
# Its buttons call handle_tasks, the dashboard's own route, so the two cannot
# disagree about what a click is allowed to do.
BOARD = home.Board(
    state_path=BOARD_STATE, channel=BOARD_CHANNEL, bot_user=BOT_USER_ID,
    store=task_store, call=handle_tasks, allowed_users=ALLOWED_USERS,
    base_url=TEAM_URL,
    watching=lambda: handle_tasks({"action": "watching"}).get("watching", []),
    unmerged=lambda: branches.line(branches.survey(
        projects.unshelved(task_store.all().values(), archived_projects()),
        scope_for=project_store.scope_for)),
    releasable=releasable_projects, release_call=handle_releases,
    shelved=lambda: archived_projects())
home.register(app, BOARD)

server.start()


#: What a message the running turn took says in Slack, in place of its own
#: reply: the turn's reply answers it.
INJECTED_LINE = ":inbox_tray: _Sent into the running turn — answered in its reply._"


def not_injectable(handle) -> str:
    """Why the run in RUNNING for a thread is not one a message can be sent
    into, in words for the person whose message it is; "" if it is."""
    if handle is None:
        return "the turn ahead of it has not started its run yet"
    if getattr(handle, "checkout_wait", False) is True:
        return "the turn ahead of it is waiting for a landing to finish"
    if not getattr(handle, "conversation_task", ""):
        return ("the thread is busy with a queued task's run, a scheduled "
                "check-in or a review, which take no messages sent in")
    if not getattr(handle, "interactive", False):
        return "the operator's turn takes no messages sent in"
    return ""


def not_injected(key: str, task_id: str, why: str) -> bool:
    """A message not sent into the running turn: it queues behind it, and
    says why -- in the log and on its task, which the dashboard shows beside
    it in place of a bare "queued". Always False, for inject_into_turn."""
    log.info("thread=%s: %s not sent into the running turn: %s; queued behind it",
             key, task_id, why)
    try:
        task_store.update(task_id, not_injected={"why": why, "at": time.time()})
    except Exception:
        log.exception("could not record why %s was not sent in", task_id)
    return False


def inject_into_turn(key: str, prompt: str, task_id: str, on_written=None,
                     on_taken=None) -> bool:
    """Hand `prompt` to the turn running in thread `key` now, instead of
    queueing it behind that turn. True when the turn took it: the message is
    in its session and its reply answers it, and `task_id` -- the message's
    own task -- is closed, recorded against that turn, so nothing ever runs
    it again. False when it was not taken, and the caller queues it as
    before: no turn running, one that cannot take messages (a wake-up, a
    queued task's run, the operator's, one a restart orphaned), or one that
    ended before it took it.

    Exactly once: written only while the run will still read it
    (RunHandle.inject), and taken is the CLI's own echo of it. Taken is not
    yet answered: the message counts as delivered only once the run has
    replied to it (Injection.answered -- per message: a further turn that
    fails sends back only what it was answering, never a message an earlier
    result of the same run already answered, or that one would be answered
    twice). A run that took it and then failed, timed out or
    was stopped answered nothing, and the message goes back to the queue --
    the session holds it, but sending it again is the one way it is answered,
    and it is answered once. A message
    written but never echoed is looked for in the transcript before it is
    sent again -- a run stopped just as it took one -- and then counts as
    answered only if a reply follows it there, whatever the run's overall
    outcome; it is recorded on the task as written into the session, so a restart that hands the task to
    the runner checks the session before it runs it (execute_task)."""
    handle = RUNNING.get(key)
    into = getattr(handle, "conversation_task", "")
    why = not_injectable(handle)
    if why:
        return not_injected(key, task_id, why)
    inj = handle.inject(prompt)
    if inj is None:
        refusal = getattr(handle, "refusal", None)
        return not_injected(key, task_id, (callable(refusal) and refusal())
                            or "the running turn could not take it")
    log.info("thread=%s: %s written into running turn %s", key, task_id, into)
    sid = (((store.get(key) or {}).get("pending") or {}).get("session_id")
           or (task_store.get(into) or {}).get("session_id") or "")
    task_store.update(task_id, injected={"into": into, "session_id": sid,
                                         "at": inj.at, "prompt": prompt})
    try:
        on_written and on_written()     # as a turn's start: the watermark
    except Exception:
        log.exception("inject_into_turn: on_written failed for %s", task_id)
    state = inj.wait()
    echoed = state == Injection.TAKEN
    found = None
    if state != Injection.TAKEN and sid:
        # Stopped or killed just as the CLI took it: the session may hold it
        # all the same, and then it is not sent again.
        found = delivery.find(harvester.find_transcript(sid), prompt, inj.at)
        if found:
            state = Injection.TAKEN
    if state == Injection.TAKEN:
        # In the session now: the dashboard says so, rather than "sending"
        # for as long as the turn runs on (background work can keep it
        # going for many minutes after it answered).
        task_store.update(task_id, injected={"into": into, "session_id": sid,
                                             "at": inj.at, "prompt": prompt,
                                             "taken": True})
        try:
            on_taken and on_taken()
        except Exception:
            log.exception("inject_into_turn: on_taken failed for %s", task_id)
        handle.ended.wait()
        # Echoed: the run knows which of its results answered it. Found only
        # in the transcript: the run cannot say, and its overall outcome is
        # no evidence -- it may have succeeded on what it was already
        # answering and stopped before this one -- so the transcript decides:
        # answered only if a real reply follows the message there. Not found
        # again (None) is no evidence either: queued, never closed unanswered.
        if echoed:
            answered = inj.answered
        else:
            answered = delivery.carried(harvester.find_transcript(sid),
                                        found.get("uuid") or "") is True
        if not answered:
            state = "unanswered"
    if state != Injection.TAKEN:
        task_store.update(task_id, injected=None)
        return not_injected(key, task_id, {
            "unanswered": "the running turn took it but ended without answering it",
            Injection.DROPPED: "the running turn ended before it took it",
        }.get(state, f"the running turn did not answer it ({state})"))
    task_store.update(task_id, session_id=sid or None,
                      result={"text": "Sent into the running turn.",
                              "injected_into": into})
    task_state(task_id, tasks.RUNNING)
    task_state(task_id, tasks.DONE)
    try:
        took = list((task_store.get(into) or {}).get("absorbed") or [])
        took.append({"task": task_id, "at": inj.at})
        task_store.update(into, absorbed=took[-50:])
    except Exception:
        log.exception("could not record %s against turn %s", task_id, into)
    log.info("thread=%s: %s sent into running turn %s", key, task_id, into)
    return True


def handle_prompt(event: dict, say, client) -> None:
    channel = event["channel"]
    msg_ts = event["ts"]
    user = event.get("user", "")
    thread_ts = event.get("thread_ts", msg_ts)
    key = f"{channel}:{thread_ts}"
    # A turn the previous process started and this one took over (adopt_runs):
    # the message was handled when it arrived -- checked, recorded, made a
    # task, its placeholder posted. What is left is the run and what follows
    # it, done here exactly as for any turn.
    adopt = event.get("_adopt") if isinstance(event.get("_adopt"), dict) else None
    ameta = (adopt or {}).get("meta") or {}

    if not adopt and _dedup(channel, msg_ts):
        return
    if not adopt and not event.get("_web") and _already_handled(key, msg_ts):
        log.info("ignoring redelivered message %s on %s", msg_ts, key)
        return
    if not adopt and ALLOWED_USERS and not event.get("_web") and user not in ALLOWED_USERS:
        say(text="Sorry, you're not on this bot's allowlist.", thread_ts=thread_ts)
        return

    # You writing here -- a prompt or a !command, from Slack or the dashboard
    # -- means you have read what came before it (the dashboard's unread
    # count, unread.py). Slack's ts is when it was sent; a dashboard
    # message's is made up, so it is now. Never at the message's cost.
    try:
        if not adopt:
            store.note_owner(key, None if event.get("_web") else msg_ts)
    except Exception:
        log.exception("could not note the owner writing in %s", key)

    text = MENTION_RE.sub("", event.get("text", "")).strip()
    files = event.get("files") or []
    # Files sent from the dashboard, already written into uploads/ by
    # handle_web_message: [{name, path, mimetype, size}].
    web_files = (event.get("_web_files") or []) if event.get("_web") else []

    if text.lower().startswith("!approve"):
        # Before handle_command, because only here is it known who sent it.
        say(text=approve_command(text, user, event), thread_ts=thread_ts)
        if not event.get("_web") and store.get(key):
            store.update(key, last_msg_ts=msg_ts)
        return
    if text.startswith("!") and text.split()[0].lower() != "!approve":
        # The command itself, in the dashboard's copy of the thread, before
        # what it answers: a transcript never holds it.
        try:
            threadnotes.add(BASE_DIR, key, text, by="you")
        except Exception:
            log.exception("could not note the command in %s", key)
    if text.startswith("!") and handle_command(text, key, say, thread_ts):
        # Commands get the same redelivery guard as prompts: a restart-replayed
        # !reset or !takeover would otherwise run a second time. Only for
        # threads that already exist -- a command on an unknown thread has
        # nothing to protect, and recording one would create an empty entry.
        if not event.get("_web") and store.get(key):
            store.update(key, last_msg_ts=msg_ts)
        return
    if not text and not files and not web_files:
        say(text="Send me a prompt (or `!help`) and I'll spin up a Claude session for this thread.",
            thread_ts=thread_ts)
        return

    entry = store.get(key) or {}

    if entry.get("checked_out") and not adopt:
        if HANDOFF_SLACK_WINS:
            killed = kill_terminal(entry.get("session_id", ""))
            store.update(key, checked_out=False, terminal_live=False)
            if killed:
                say(text=":leftwards_arrow_with_hook: _Closed the live terminal session — Slack takes over._",
                    thread_ts=thread_ts)
            entry = store.get(key) or {}
        else:
            live = " (a terminal session is live right now)" if entry.get("terminal_live") else ""
            say(text=f":no_entry_sign: This thread is checked out to the terminal{live}. "
                     "Send `!takeover` to force-close it and run your message here, or `!back` "
                     "if the terminal is already done.",
                thread_ts=thread_ts)
            return

    session_id = entry.get("session_id")
    model = entry.get("model") or CLAUDE_MODEL
    cwd = Path(entry.get("cwd")) if entry.get("cwd") else resolve_cwd(client, channel)
    # The operator's home thread runs as the operator, on its allowlist, with
    # live state rebuilt into every turn. Every other thread is unchanged.
    role_name = roles.OPERATOR if key == OPERATOR.thread() else "assistant"

    # Assemble the prompt: [thread context] + text + [attachment notes]
    prompt = text or "(see the attached files)"
    # A question spoken in Talk mode (handle_voice): the same message, turn,
    # task and thread as a typed one, with its hooks -- the reply's text as
    # it streams, the tools it starts, the run's handle to stop it -- and an
    # instruction to answer for the ear, in the prompt only (the thread, the
    # task and the echo carry what you said). The instruction goes right
    # before the question, after any thread context: ahead of a long history
    # it sits far from what it governs and the spoken reply drifts long.
    voice_hooks = (event.get("_voice") or {}) if event.get("_web") else {}
    if voice_hooks.get("prefix"):
        prompt = voice_hooks["prefix"] + "\n\n" + prompt
    if session_id is None and thread_ts != msg_ts and not adopt:
        ctx = thread_context(client, channel, thread_ts, msg_ts)
        if ctx:
            prompt = ctx + "The user now says: " + prompt
    attached = []
    if files:
        saved = download_attachments(files, UPLOADS_ROOT / key.replace(":", "__"), key)
        by_name = {Path(f.get("name") or "").name: f for f in files}
        for path in saved:
            meta = by_name.get(path.name.split("-", 1)[-1], {})
            attached.append({"path": str(path), "mimetype": meta.get("mimetype") or "",
                             "size": meta.get("size")})
    attached += web_files
    prompt += webthread.attachment_note(attached)
    # The message alone, as a turn already running in this thread takes it:
    # that turn has the thread's context already.
    own = (text or "(see the attached files)") + webthread.attachment_note(attached)
    if adopt:
        prompt = adopt.get("prompt") or prompt     # what the run was given

    # Stable per-thread outbox path: this string ends up in --append-system-prompt,
    # and prompt caching is a byte-exact prefix match — a path that changes every
    # message invalidates the cache and re-bills the whole history at full price.
    outbox = OUTBOX_ROOT / key.replace(":", "__")
    system_note = (
        "You are replying inside Slack; keep responses conversational. "
        f"If you create a file the user should receive, copy it into {outbox} "
        "and it will be uploaded to the Slack thread automatically."
    )
    system_note += "\n\n" + defer.HOW_TO.format(bin=SILKWORM_BIN)
    system_note += "\n\n" + scoping.HOW_TO.format(bin=SILKWORM_BIN,
                                                   max=scoping.MAX_PER_TURN)
    if role_name != roles.OPERATOR:
        # The assistant's role prompt, which a Slack turn otherwise never reads.
        system_note += "\n\n" + roles.MOCK_NOTE.replace("{bin}", SILKWORM_BIN)
    learn_block = render_block(learnings.applicable(str(cwd)))
    if learn_block:
        system_note += "\n\n" + learn_block
    if role_name == roles.OPERATOR:
        system_note += "\n\n" + operator_note()

    # Every prompt is a task now. Created before the lock, so a message
    # waiting its turn is visibly queued rather than invisible.
    task = task_store.get(ameta.get("task") or "") if adopt else None
    task = task or task_store.create(
        text or "(attached files)",
        role=role_name,
        source="ui" if event.get("_web") else "slack",
        source_ref=msg_ts,
        thread=key,
        # Bound once with !project, inherited by every turn after -- or, for
        # a thread nobody filed, read off the directory it works in.
        project=file_by_directory(key, cwd),
        # A conversation is never isolated -- it runs where your uncommitted
        # edits are. Recorded rather than inferred, because a restart may hand
        # this very task to the queue runner (close_out_orphans) so the message
        # is not lost, and being run by the runner must not move where it runs.
        isolate=False,
        scope={"cwd": str(cwd), "repo": repos.identity(str(cwd))},
    )
    task_id = task["id"]

    progress = (ProgressMessage(client, channel, thread_ts, ts=ameta.get("progress_ts")) if adopt
                else ProgressMessage(client, channel, thread_ts))
    reactions = ThreadReactions(client, channel, thread_ts,
                                None if event.get("_web") else msg_ts)
    if not adopt:
        reactions.working()
    worked = [False]                  # reached a tool call; see execute_task
    mine = [None]                     # this turn's RunHandle; see release_turn
    turn_id = ameta.get("turn") or uuid.uuid4().hex   # names this turn's recovery marker
    sent: dict = {}                   # what reached the CLI; see note_delivery
    lock = _thread_lock(key)
    # A turn already running in this thread that can take more input takes
    # this message now, mid-turn, rather than answering it after (!commands
    # never come here: they were handled above).
    # Not a spoken one: its answer is to be heard, and a message taken into a
    # running turn is answered inside that turn's reply, which nobody speaks.
    # Nor a run taken over from the last bot: it is that turn, not a new message.
    if adopt:
        pass
    elif lock.locked() and not text.startswith("!") and not voice_hooks:
        def written() -> None:
            if not event.get("_web"):       # web prompts have a synthetic ts
                store.update(key, last_msg_ts=msg_ts)
        def taken() -> None:
            progress.update(":inbox_tray: _Sent into the running turn…_", force=True)
        if inject_into_turn(key, own, task_id, on_written=written, on_taken=taken):
            progress.finalize(INJECTED_LINE)
            reactions.done()
            return
    if not adopt:
        wait_for_adopted(key, lock, progress)
    if lock.locked():
        progress.update(":hourglass_flowing_sand: _Queued behind an earlier message in this thread…_")

    # The operator writes nothing in its checkout, and its own drop or tidy
    # of a Silkworm task takes this checkout's repo_guard inside the request
    # it makes -- which, held by its own turn, would wait on itself.
    guard = (contextlib.nullcontext() if role_name == roles.OPERATOR
             else repo_guard(cwd, progress))
    try:
        with lock, guard, using_checkout(cwd, progress, key, task_id):
            entry = store.get(key) or {}
            session_id = entry.get("session_id")
            log.info("thread=%s session=%s cwd=%s prompt=%r", key, session_id or "NEW", cwd, text[:120])
            # Recorded before the run so a restart mid-turn can find and finish
            # it. Inside the lock, so it describes the turn actually running.
            # A fresh session is named here, so the marker says which session
            # is running from the start (the dashboard follows it by that id).
            running_sid = recovery.mark_pending(store, key, msg_ts=reactions.msg,
                                                progress_ts=progress.ts,
                                                session_id=session_id, prompt=text,
                                                turn=turn_id)
            begin_turn(key)
            if not adopt:
                task_state(task_id, tasks.RUNNING)
            if not event.get("_web"):  # web prompts have a synthetic ts
                store.update(key, last_msg_ts=msg_ts)

            def on_init(sid: str) -> None:
                ACTIVE_SESSIONS[sid] = (channel, thread_ts)
                # A new session has no id until now; recovery needs it to find
                # the transcript if this process dies mid-turn.
                recovery.note_session(store, key, sid, turn=turn_id)
                # And the task's record says which session it is from the
                # start, not only once the turn has finished.
                task_store.update(task_id, session_id=sid)

            def on_activity(name: str, tool_input: dict) -> None:
                worked[0] = True
                progress.update(f":hourglass_flowing_sand: `{name}` {describe_tool(name, tool_input)[:120]}")
                if voice_hooks.get("on_activity"):
                    voice_hooks["on_activity"](name, tool_input)

            def on_start(handle) -> None:
                if voice_hooks.get("on_start"):
                    voice_hooks["on_start"](handle)
                mine[0] = handle
                # Says this is your conversation's turn, which may take a
                # message you send while it runs (inject_into_turn).
                handle.conversation_task = task_id
                RUNNING[key] = handle
                RUNNING_TASKS[task_id] = handle

            kwargs = dict(
                binary=CLAUDE_BIN, cwd=cwd,
                permission_args=roles.permission_args(role_name, permission_args(),
                                                      bin=SILKWORM_BIN),
                model=model, append_system_prompt=system_note,
                extra_args=CLAUDE_EXTRA_ARGS,
                # The operator's turn carries its role and task id, for the CLI
                # and for git_guard's hooks, which refuse it pushes and ref moves.
                env=(claude_env(key, role=role_name, task_id=task_id)
                     if role_name == roles.OPERATOR else claude_env(key)),
                timeout=CLAUDE_TIMEOUT, idle_timeout=CLAUDE_IDLE_TIMEOUT,
                on_init=on_init, on_activity=on_activity, on_start=on_start,
                new_session_id=running_sid,
                # The reply as it is written, for a spoken question only.
                on_text=voice_hooks.get("on_text"),
                # Your messages sent while it runs go into it. Not the
                # operator's: its grant is opened for the message that started
                # the turn, and a later one must not run under it.
                # Nor a spoken question's: what it answers is spoken, and a
                # typed message taken into it would be read aloud as its reply.
                interactive=role_name != roles.OPERATOR and not voice_hooks,
            )
            # The outbox dir is shared by every turn in this thread, so its
            # whole lifecycle (create -> upload -> remove) stays inside the lock.
            outbox.mkdir(parents=True, exist_ok=True)
            # Your own message in the operator's thread -- Slack, or the
            # dashboard's chat when it vouched it was you: for this turn only,
            # it may do what you told it (operator_role.Grants), and nothing
            # else's turn -- a sweep, a wake-up, an unvouched web message --
            # carries this.
            grant = ""
            if adopt:
                # The run was handed its grant in its environment, and goes
                # on sending it: the grant goes on being yours until it ends.
                grant = OPERATOR_GRANTS.restore(ameta.get("grant") or {})
            elif role_name == roles.OPERATOR and user_started(event, user):
                who, via = grant_starter(event, user)
                grant = OPERATOR_GRANTS.open(key, msg_ts, who, text, task_id,
                                             plan=pending_plan(msg_ts, text), via=via)
            if grant:
                kwargs["env"][operator_role.GRANT_VAR] = grant
            began = float(ameta.get("began") or 0) or time.time()
            # What a restarted bot needs to take this turn over (adopt_runs).
            kwargs.update(spool_dir=RUNS_DIR, adopt=adopt, spool_meta={
                "kind": "prompt", "key": key, "task": task_id, "turn": turn_id,
                "progress_ts": progress.ts, "began": began,
                "event": {k: event[k] for k in ("channel", "ts", "user", "thread_ts",
                                                "text", "_web") if k in event},
                "grant": OPERATOR_GRANTS.export(grant) if grant else {}})
            try:
                try:
                    sent.update(sid=running_sid, prompt=prompt, since=time.time())
                    result = run_turn(prompt, session_id=session_id, **kwargs)
                except (ClaudeStopped, ClaudeTimeout):
                    # A stop or a timeout says nothing about whether the session
                    # is still good — discarding it would throw away the whole
                    # thread's history over one slow turn.
                    raise
                except ClaudeError as e:
                    # Only a session that genuinely no longer exists justifies
                    # starting over. Every other error -- a mid-turn API hiccup,
                    # a tool failure, "Claude reported an error" -- says nothing
                    # about whether the session is resumable, and starting fresh
                    # silently discards the thread's entire history. If the
                    # transcript is on disk, the session is fine: surface the
                    # error and let the next message resume it.
                    if adopt:
                        raise     # a taken-over run is never re-sent afresh
                    if session_id is None or harvester.find_transcript(session_id):
                        raise
                    log.warning("session %s for %s has no transcript on disk; "
                                "starting a fresh session (%s)", session_id[:8], key, e)
                    store.add_event(key, "session-lost",
                                    f"transcript for {session_id[:8]} missing; started fresh")
                    # Keep the entry (title, cost, summary, files) and remember
                    # the old id rather than dropping everything on the floor.
                    prev = (entry.get("previous_sessions") or []) + [session_id]
                    store.update(key, session_id=None, previous_sessions=prev[-10:])
                    progress.update(":hourglass_flowing_sand: _Old session was gone — starting fresh…_")
                    # A new name, not the lost one the marker was written
                    # with, and the marker follows it.
                    kwargs["new_session_id"] = str(uuid.uuid4())
                    recovery.note_session(store, key, kwargs["new_session_id"], turn=turn_id)
                    sent.update(sid=kwargs["new_session_id"], since=time.time())
                    result = run_turn(prompt, session_id=None, **kwargs)

                spell = RUNNER_HOLD.open()
                if spell:
                    limit_resumed(spell)
                store.update(key, session_id=result.session_id, model=entry.get("model"), cwd=str(cwd))
                carry_pending(key, result.session_id, task_id)
                # The result reports the session's running total; what this
                # turn cost is the increase since its last one (turncost.py).
                turn_cost = store.add_cost(key, result.cost_usd, result.session_id,
                                           reply=result.text)
                if session_id is None and not entry.get("title"):
                    threading.Thread(target=name_thread, args=(key, text, result.text),
                                     daemon=True, name="namer").start()
                if result.session_id:
                    ACTIVE_SESSIONS[result.session_id] = (channel, thread_ts)
                uploaded = upload_outbox(client, outbox, channel, thread_ts, key)
            finally:
                OPERATOR_GRANTS.close(grant)
                shutil.rmtree(outbox, ignore_errors=True)

        total = (store.get(key) or {}).get("cost", 0.0)
        footer = (f"\n\n_:stopwatch: {fmt_duration(result.duration_ms)} · "
                  f"${turn_cost:.4f} · thread total ${total:.2f} {COST_NOTE}_")
        # A run that ended with its background work still going ended that
        # work too: something has to come back to it (followthrough.py).
        ft_note, _ = follow_through(key, text, result, began)
        if ft_note:
            threadnotes.add(BASE_DIR, key, ft_note)
        parts = chunk(to_mrkdwn(result.text + ("\n\n" + ft_note if ft_note else "")))
        parts[-1] += footer
        progress.finalize(parts[0])
        with localslack.quiet():          # the reply: in the transcript already
            for part in parts[1:]:
                say(text=part, thread_ts=thread_ts)

        if uploaded:
            log.info("uploaded %d file(s) from outbox for %s", uploaded, key)
        reactions.done()
        # A conversation in a project-bound thread is where most decisions get
        # made; without this the brief only ever learns from queued tasks.
        refresh_brief((store.get(key) or {}).get("project", ""),
                      f"Asked: {text[:500]}\n\nAnswered: {result.text[:1500]}")
        task_store.update(task_id, session_id=result.session_id,
                          result={"text": result.text[:4000],
                                  "cost": turn_cost,
                                  "cost_reported_total": result.cost_usd,
                                  "files_uploaded": uploaded})
        task_state(task_id, tasks.DONE)
        # The phone's notification for the reply (push.py), which Slack's own
        # used to be. Queued, never awaited: it cannot cost the turn anything.
        PUSH.reply(key, task_id, (store.get(key) or {}).get("title") or "",
                   project=(store.get(key) or {}).get("project") or "",
                   thread_kind=(store.get(key) or {}).get("kind") or "")
        refresh_summary(key)

    except ClaudeStopped:
        progress.finalize(":octagonal_sign: Stopped.")
        reactions.cleared()
        task_state(task_id, tasks.CANCELLED, "stopped by the user")
    except ClaudeTimeout as e:
        progress.finalize(f":warning: {e}")
        reactions.failed()
        store.add_event(key, "timeout", str(e))
        if not fail_or_retry(task_id, str(e), started=worked[0]):
            task_state(task_id, tasks.FAILED, str(e)[:160])
    except ClaudeError as e:
        store.add_event(key, "error", str(e)[:160])
        parked = fail_or_retry(task_id, str(e), started=worked[0])
        waiting = limit_line(task_id) if parked else ""
        # Cut off by the usage limit: not a failure, a wait -- the thread
        # says until when, and that it carries on by itself.
        progress.finalize(waiting or f":warning: {e}")
        if waiting:
            reactions.waiting()
        else:
            reactions.failed()
        sent["cause"] = retry.classify(str(e)) or ""
        held = note_delivery(task_id, sent, parked)
        if parked:
            mark_parked(task_id, channel,
                        None if event.get("_web") else msg_ts, progress.ts,
                        thread_ts)
        if held and not (store.get(key) or {}).get("session_id"):
            # A thread's first message, stranded in the session it began: the
            # thread is pointed at it, so the next message carries it rather
            # than starting a second session and the retry answering it again.
            store.update(key, session_id=held, cwd=str(cwd))
        if not parked:
            task_state(task_id, tasks.FAILED, str(e)[:160])
    except Exception:
        log.exception("unhandled error in thread %s", key)
        progress.finalize(":warning: Something went wrong — check the bot logs.")
        reactions.failed()
        task_state(task_id, tasks.FAILED, "unhandled error")
    finally:
        release_turn(key, task_id, mine[0], turn_id)


def _noted(event: dict):
    """(say, client) for a Slack event, through app.client -- the noting
    localslack.Client -- rather than the plain WebClient Bolt makes per
    request, so what the bot says there is the dashboard's too."""
    channel = event.get("channel")

    def say(text="", thread_ts=None, **kwargs):
        return app.client.chat_postMessage(channel=channel, thread_ts=thread_ts,
                                           text=text, **kwargs)
    return say, app.client


@app.event("app_mention")
def on_mention(event, say, client):
    handle_prompt(event, *_noted(event))


#: Subtypes that are still a person talking to us. A file upload arrives as a
#: message with subtype "file_share" -- dropping every subtype silently threw
#: away every screenshot before it reached the attachment handling.
HANDLED_SUBTYPES = {"file_share"}


def should_handle(event: dict) -> bool:
    """Whether an incoming message event is a DM from a human we should answer."""
    if event.get("channel_type") != "im":
        return False
    if event.get("bot_id") or event.get("user") == BOT_USER_ID:
        return False
    subtype = event.get("subtype")
    if subtype and subtype not in HANDLED_SUBTYPES:
        return False          # joins, edits, deletions, channel noise
    return True


@app.event("message")
def on_message(event, say, client):
    if should_handle(event):
        handle_prompt(event, *_noted(event))


# --- Housekeeping -----------------------------------------------------------------

def system_boot_time() -> float:
    try:
        if sys.platform == "darwin":
            out = subprocess.run(["sysctl", "-n", "kern.boottime"],
                                 capture_output=True, text=True).stdout
            m = re.search(r"sec = (\d+)", out)
            return float(m.group(1)) if m else 0.0
        with open("/proc/uptime") as f:  # linux
            return time.time() - float(f.read().split()[0])
    except Exception:
        return 0.0


def reconcile_checkouts() -> None:
    """Release checkouts that predate the current boot — their terminal
    sessions cannot have survived the reboot."""
    boot = system_boot_time()
    if not boot:
        return
    for key, entry in store.all().items():
        if entry.get("checked_out") and entry.get("updated", 0) < boot:
            store.update(key, checked_out=False, terminal_live=False)
            log.info("released stale pre-boot checkout %s", key)


def install_git_guards(slug: str = "") -> None:
    """Put the git guard (git_guard.GUARDED_ROLES) into every ready project's repository.

    Ready means unsupervised work may run there (projects.unready), which is
    exactly where nobody is watching what an implementor does with git. Run at
    startup and whenever a project's readiness or checkout changes; installing
    is idempotent, so it costs nothing to repeat. Never raises: a project whose
    repo cannot take the hooks is logged, and `silkworm status` says so.
    """
    try:
        rows = git_guard.ready_repos(project_store.all(include_archived=False))
    except Exception:
        log.exception("could not list projects for the git guard")
        return
    for name, cwd in rows:
        if slug and name != slug:
            continue
        try:
            res = git_guard.install(cwd)
        except Exception:
            log.exception("git guard: install into %s (%s) failed", cwd, name)
            continue
        if not res["ok"]:
            log.error("git guard: %s (%s) is unguarded: %s", name, cwd, res["error"])
        elif res["changed"]:
            log.info("git guard: installed %s into %s (%s)%s", ", ".join(res["changed"]),
                     cwd, name, f"; chained existing {', '.join(res['chained'])}"
                     if res["chained"] else "")


TASK_POLL_S = 10


#: The home "channel" when Slack is off and none is known: a thread key needs
#: one, and nothing is ever sent to it.
LOCAL_HOME = "D0LOCAL"


def home_channel() -> str:
    """Where a task with no thread of its own should report."""
    if SILKWORM_HOME_CHANNEL:
        return SILKWORM_HOME_CHANNEL
    # Never the stand-in channel threads got while Slack was off: Slack has no
    # such channel.
    dms = [k for k, v in sorted(store.all().items(), key=lambda kv: -kv[1].get("updated", 0))
           if k.startswith("D") and not k.startswith(LOCAL_HOME + ":")]
    if dms:
        return dms[0].split(":", 1)[0]
    # Slack off: a new thread still needs a channel for its key, and any will do.
    return "" if SLACK_ENABLED else LOCAL_HOME


def post_home(text: str, title: str, push_msg: dict | None = None) -> str:
    """Start a thread in the home channel with `text`, as an announcement: on
    record, so the dashboard lists it (titled `title`, kind "notice"), with its
    text a note there (localslack.Client), and a phone notification when
    `push_msg` is given. Its key; "" when there is nowhere to post. Raises
    what the post raised."""
    channel = home_channel()
    if not channel:
        return ""
    resp = app.client.chat_postMessage(channel=channel, text=text, unfurl_links=False,
                                       unfurl_media=False)
    key = f"{channel}:{resp['ts']}"
    if not store.get(key):
        store.update(key, title=" ".join(str(title).split())[:60], kind="notice")
    if push_msg:
        PUSH.event(dict(push_msg, url=f"/?thread={key}"))
    return key


def task_thread(task: dict) -> tuple[str, str]:
    """The Slack thread a task narrates into, creating one if it has none.

    A task created in the dashboard has nowhere to talk, so it gets an anchor
    message — the same trick terminal-started sessions use — and from then on
    it behaves like any other thread.
    """
    if task.get("thread") and ":" in task["thread"]:
        channel, _, thread_ts = task["thread"].partition(":")
        return channel, thread_ts
    channel = home_channel()
    if not channel:
        return "", ""
    resp = app.client.chat_postMessage(
        channel=channel,
        text=f":clipboard: *Task* — {task.get('title') or task['id']}\n"
             f"_{task['id']} · queued from {task.get('source', 'ui')}_")
    thread_ts = resp["ts"]
    key = f"{channel}:{thread_ts}"
    task_store.update(task["id"], thread=key)
    # Label it so the dashboard doesn't list a task run as an untitled
    # conversation sitting alongside real ones.
    store.update(key, kind="task",
                 title=f"Task: {(task.get('title') or task['id'])[:52]}")
    return channel, thread_ts


def tell_thread(key: str, text: str) -> None:
    """Put a line in a task's own thread, where it survives the toast.

    Never allowed to cost the action it is attached to: a task that could not
    be told about its checkout is a worse outcome than one that could not be
    approved. So a missing thread, a Slack outage or a malformed key logs and
    is swallowed.
    """
    if not key or ":" not in key or not text:
        return
    try:
        channel, thread_ts = key.split(":", 1)
        app.client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=text)
    except Exception:
        log.exception("could not post to %s", key)


def follow_through(key: str, goal: str, result, began: float, *,
                   wakeup: bool = False, quiet: bool = False,
                   depth: int = 0, can_schedule: bool = True) -> tuple[str, bool]:
    """What a finished turn left promised, and whether anything keeps it
    (followthrough.py): schedules a check on background work the run cut
    off, and says when a wake-up defers again. Returns (note for the thread,
    stalled), stalled meaning the turn should wait on you rather than close
    `done`. Never raises: it is attached to a reply already written."""
    try:
        left = list(getattr(result, "background_left", None) or [])
        pending = task_store.pending_wakeups(key)
        nxt = pending[0] if pending else None
        # Scheduled during this run: what it put off, as opposed to a watch
        # the thread already had.
        mine = [w for w in pending if (w.get("created") or 0) >= began]
        action = followthrough.decide(
            wakeup=wakeup, text=result.text, background_left=left,
            pending_at=nxt["retry_at"] if nxt else None, quiet=quiet,
            can_schedule=can_schedule)
        if action == "stopped":
            return followthrough.stopped_note(left), False
        if action == "follow_up":
            r = handle_defer({"key": key, "delay": followthrough.FOLLOW_UP_DELAY,
                              "goal": followthrough.follow_up_goal(goal, left),
                              "depth": depth})
            at = r.get("at") if r.get("ok") else None
            log.info("%s ended with background work still running (%s): %s",
                     key, "; ".join(left)[:200],
                     f"follow-up {r.get('id')} scheduled" if at
                     else f"no follow-up ({r.get('error')})")
            return followthrough.follow_up_note(left, at), at is None
        if action == "stalled":
            log.info("%s: wake-up ended without doing its job or scheduling it", key)
            return followthrough.stalled_note(result.text), True
        if left and nxt:
            # A check is coming; the work itself still stopped.
            return followthrough.follow_up_note(left, (mine or pending)[0]["retry_at"]), False
        if wakeup and not quiet and mine:
            return followthrough.deferred_note(mine[0]["retry_at"]), False
    except Exception:
        log.exception("follow-through check failed for %s", key)
    return "", False


def task_base(task: dict) -> str:
    """The base branch this task lands on, is measured against and reruns
    from: its project's base as it stands now (see branches.base_pref), not
    the copy of it the task took when filed."""
    return branches.base_pref(task, project_store.scope_for)


def unmerged_survey(records) -> list:
    """branches.survey measured against each project's current base. Handed
    to dedup by reference, where a bare branches.survey would measure every
    task against the base it was filed with."""
    return branches.survey(records, scope_for=project_store.scope_for)


def record_branch(tid: str, worktree, base: str) -> None:
    """Write down what this task left in git, before its checkout goes away.

    The worktree is about to be released and it is the only thing that knows
    which branch the work is on and what it was cut from. Afterwards the branch
    is still there but nothing points at it: eight finished tasks each left a
    commit nobody merged, and the board recorded eight plain `done`.

    Never allowed to cost a reply. A failure here loses the note, not the work,
    so it is logged and swallowed rather than raised into the turn.
    """
    try:
        repo = worktrees.main_repo(worktree)
        base = worktrees.base_ref(repo, fetch=False, prefer=base) if repo else ""
        made = worktrees.commits_on(worktree, base)
        branch = worktrees.branch_of(worktree)
        if not made or not branch:
            return                               # nothing to point anyone at
        task_store.update(tid, branch=branch, commits=made,
                          base=branches.base_name(repo, base) if repo else base)
    except Exception:
        log.exception("could not record the branch for %s", tid)


def review_branch(task: dict) -> str:
    """The branch a review has to stand on, or "" if there is none.

    An isolated implementor commits inside its own worktree, on
    `silkworm/<task-id>`, and nowhere else — and that checkout is released when
    its turn ends. So a review handed the scope the implementor *started* from
    arrives in the main checkout, on the base branch, and audits a tree the
    change never reached. It can then do nothing but believe the summary, which
    is the self-certification the gate exists to prevent — and since the
    landing chain runs off a passing review, that verdict is now one of the two
    things that merge work with nobody watching.

    Read off what the implementor actually left rather than assumed from the
    task id: a task that ran in the shared checkout has no branch of its own,
    and there is nothing to attach. record_branch writes it before the
    implementor's checkout goes away, which is the last moment anything knows.
    """
    if task.get("role") != "reviewer":
        return ""
    parent = task_store.get(task.get("parent") or "") or {}
    return parent.get("branch") or ""


def refuse_review(task: dict, branch: str, progress, channel: str,
                  thread_ts: str) -> None:
    """End a review that cannot reach the work, without letting it certify.

    The gate exists so that nothing completes on its own say-so, and the
    landing chain now merges off a passing verdict. A review that cannot get
    at the branch therefore has exactly one safe outcome: no verdict, and the
    work it was gating goes in front of a person. Failing the review alone
    would strand its parent in `blocked` with nothing left to unblock it.
    """
    tid, parent_id = task["id"], task.get("parent") or ""
    why = f"could not check out `{branch}`, so nothing was reviewed"
    log.warning("review %s of %s: %s", tid, parent_id, why)
    progress.finalize(f":hand: _Review not run — {why}._")
    parent = task_store.get(parent_id)
    # The no-verdict goes on the parent *before* the review is failed. Failing
    # a blocker releases whatever waits on it, and the release sends a waiter
    # with a result to awaiting_approval and one without to failed -- so
    # writing it afterwards lost the race to a rule that would otherwise agree.
    if parent:
        task_store.update(parent_id, result={
            **(parent.get("result") or {}),
            "review": roles.no_verdict(why)})
    task_state(tid, tasks.FAILED, why[:160])
    if not parent:
        return
    if (task_store.get(parent_id) or {}).get("state") == tasks.BLOCKED:
        task_state(parent_id, tasks.AWAITING_APPROVAL, why[:160])
    try:
        app.client.chat_postMessage(
            channel=channel, thread_ts=thread_ts,
            text=(f":hand: *Review could not run* — {why}. `{parent_id}` is "
                  f"waiting for you rather than completing unreviewed."))
    except Exception:
        log.exception("posting the refused review failed")


#: How long a message waits for a taken-over run of its thread to be picked
#: up by a worker before going ahead regardless.
ADOPT_WAIT_S = 1800


def wait_for_adopted(key: str, lock, progress=None, *, clock=time.monotonic,
                     sleep=time.sleep, limit: float | None = None) -> bool:
    """Hold a new message while this thread has a run a restart took over
    that no worker has picked up yet (a queued task's run waits in
    ADOPT_QUEUE for a worker of its lane). Its claude child is still going in
    the thread's session, but nothing holds the thread's lock until a worker
    runs it -- so without this the message would resume the same session
    beside it. Returns True when it had to wait."""
    if key not in ADOPTING_KEYS or lock.locked():
        return False
    if progress is not None:
        progress.update(":hourglass_flowing_sand: _Waiting for this thread's turn, "
                        "which a restart took over…_")
    end = clock() + (ADOPT_WAIT_S if limit is None else limit)
    while key in ADOPTING_KEYS and not lock.locked() and clock() < end:
        sleep(0.5)
    return True


def release_turn(key: str, tid: str, handle, turn: str) -> None:
    """Take a finished turn off the books: only its own entries, not the thread's.

    Runs after the thread lock is released, so the next turn on the thread may
    already be in -- a review claimed the moment its implementor parked, on
    the same thread. Popping by key alone then erased *that* turn: `!stop` and
    the dashboard said nothing was running, and a restart found no marker to
    recover it from.
    """
    if handle is not None and RUNNING.get(key) is handle:
        RUNNING.pop(key, None)
    if handle is not None and RUNNING_TASKS.get(tid) is handle:
        RUNNING_TASKS.pop(tid, None)
    recovery.clear_pending(store, key, turn=turn)
    # A taken-over turn is over: from here it is no different from any other.
    adopt_done(key, tid)


def adopt_done(key: str, tid: str) -> None:
    """Take a run a restart took over off the books (idempotent). release_turn
    does it as the turn ends; the handler that ran it does it again when it
    returns, so a return before the turn (a checkout that would not attach, a
    role it does not know) cannot leave its thread skipped by recovery and
    the reaper until the next restart."""
    with _adopt_lock:
        ADOPTING_TASKS.pop(tid, None)
        if key not in ADOPTING_TASKS.values():
            ADOPTING_KEYS.discard(key)


def rerun_clears(task: dict) -> dict:
    """The stale verdict a starting run must shed, as fields to write; {} if none.

    `verified` False is the last verification failing. The run starting now
    replaces that work, so the verdict is not about it -- and both gates below
    (verification, then review) skip a task whose `blocked_on` is set, so a
    review id left from the failed pass made tsk_b0abaa88af's rerun close
    `done` unverified and unreviewed, which no Land would ever accept.
    """
    if not roles.needs_review(task.get("role") or "assistant"):
        return {}
    if task.get("verified") is False:
        return {"verified": None, "blocked_on": []}
    return {}


def execute_task(task: dict, adopt: dict | None = None) -> None:
    """Run one claimed task. Already in `running` — the claim did that.

    `adopt`: the spool record of this task's run, which the previous process
    started and a restart cut it off from (adopt_runs). Nothing is started:
    the run is read from its file to its end, and everything after it --
    verification, review, the reply, the task's closing -- is done here once,
    exactly as if this process had started it."""
    tid = task["id"]
    ameta = (adopt or {}).get("meta") or {}
    role_name = task.get("role") or "assistant"
    # A role we cannot recognise is not run. roles.get() now falls back to
    # read-only rather than to the unrestricted assistant template, so this is
    # belt and braces -- but a task whose permissions are a guess should stop
    # and say so rather than quietly run under permissions nobody chose.
    if not roles.known(role_name):
        log.error("task %s names unknown role %r; refusing to run it", tid, role_name)
        task_state(tid, tasks.FAILED, f"unknown role {role_name!r}")
        return
    fresh = roles.is_fresh(role_name)
    scope = task.get("scope") or {}
    cwd = Path(scope.get("cwd") or CLAUDE_CWD)
    channel, thread_ts = task_thread(task)
    if not channel:
        log.error("task %s has nowhere to report (set SILKWORM_HOME_CHANNEL)", tid)
        task_state(tid, tasks.FAILED, "no Slack channel to report into")
        return

    key = f"{channel}:{thread_ts}"

    # A turn a restart killed is resumed, not redone. Its checkpoint names the
    # session it was running (written the moment that session began), and the
    # session holds the goal and everything already done towards it -- running
    # the goal again from a fresh session re-spent all of that, on every one of
    # the restarts that kept interrupting work. One shot: the turn's end (the
    # finally below) takes it off the record, so a failure is retried as
    # ordinary work; only another kill leaves one. Without a transcript there
    # is nothing to resume, and the run starts fresh as before.
    checkpoint = task.get("checkpoint") or {}
    # Taken over, the run is not resumed: it never stopped.
    resume_sid = "" if adopt else (checkpoint.get("session_id") or "")
    lost_sid = ""
    if resume_sid and not harvester.find_transcript(resume_sid):
        log.warning("task %s: interrupted session %s has no transcript on disk; "
                    "starting it fresh", tid, resume_sid[:8])
        lost_sid, resume_sid = resume_sid, ""
    # A message written into a running turn just before a restart: that
    # turn's child may still be alive, and may take it yet. Not looked for in
    # its session until the child is gone (below, under the lock).
    wait_sid = resume_sid or (task.get("injected") or {}).get("session_id") or ""
    if not adopt and wait_sid and procs.session_alive(wait_sid):
        # The restart did not kill its child: children run in their own
        # session, and outlive the bot. Resuming now would put a second
        # process on the same session in the same checkout while the first is
        # still writing to both. Wait for it -- recovery delivers its reply --
        # and then resume whatever it left. Not an attempt, and not a false
        # start either: those are capped, and a long turn would run the cap
        # out and fail a task that was never even tried.
        log.info("task %s: interrupted session %s is still running; "
                 "resuming once it exits", tid, wait_sid[:8])
        try:
            task_store.update(tid, attempts=max(0, (task.get("attempts") or 1) - 1),
                              retry_at=time.time() + RESUME_WAIT_S)
            task_store.transition(tid, tasks.BLOCKED,
                                  "waiting for its interrupted session to exit")
        except Exception:
            log.exception("could not park %s behind its live session", tid)
        return

    if task.get("held_base"):
        # Running again -- retried by a person -- is no longer waiting on the
        # base; left on, release_held would act on it later, mid-review.
        task_store.update(tid, held_base=None)
    if task.get("held_checkout"):
        # Likewise for a landing held for its checkout: this run's branch is
        # not the one that was held, and must not be landed half-done.
        task_store.update(tid, held_checkout=None)
    if task.get("held_stacked"):
        # And for one held for a task it carried: this run is new work.
        task_store.update(tid, held_stacked=None)
    stale = rerun_clears(task)
    if stale:
        # A run following a failed verification is new work, verified and
        # reviewed afresh. send_back_for_tests clears these as it requeues;
        # this catches a record requeued some other way, or before it did.
        task_store.update(tid, **stale)
        task = {**task, **stale}

    progress = (ProgressMessage(app.client, channel, thread_ts, ts=ameta.get("progress_ts")) if adopt
                else ProgressMessage(app.client, channel, thread_ts))

    # Self-contained work in a repository gets its own checkout. It cannot then
    # leave your working tree dirty or on another branch, and it no longer
    # queues behind a conversation about the same repo. Only self-contained
    # work: a worktree cannot see uncommitted changes in your main tree, so a
    # conversation about what you are editing right now must stay where you are
    # editing it.
    #
    # That decision is on the record (`isolate`), taken when the task was made.
    # It used to be read off `driver`, which close_out_orphans rewrites at
    # startup so an orphaned Slack message is re-run rather than dropped -- and
    # that quietly moved the conversation into a worktree the user's edits were
    # not in, then committed to silkworm/<task-id> instead of their branch.
    worktree = None
    # Where the *thread* lives, as distinct from where this turn runs. A turn
    # in a worktree must never leave that path behind as the thread's home: the
    # worktree is released when the turn ends, so every later message in that
    # thread fails with "working directory no longer exists" -- permanently,
    # and with no obvious connection to the task that caused it.
    home_cwd = cwd
    # A read-only role has nothing to isolate: it cannot write, so a worktree
    # buys nothing and leaves an empty branch behind every run -- one per
    # project per night once ideation is scheduled.
    #
    # A review does not branch, it borrows. The work it has to read is already
    # committed on the implementor's branch, so it gets a checkout of *that*
    # branch rather than a fresh one off the base — a fresh one would hold none
    # of it. `borrowed` then marks the branch under this turn as somebody
    # else's: not this task's work to record, and not this task's branch to
    # tidy away. The checkout is keyed by the implementor's id, not the
    # review's, so that it lives exactly as long as the work in it is
    # unresolved: the sweep keeps what a non-terminal task owns, and the
    # implementor stays blocked until the verdict lands.
    borrowed = review_branch(task)
    # Taken over: the run is working in the checkout it was given, which is
    # on the record and still there -- not a fresh look at the branch, which
    # a review's own droppings would make refuse.
    was_in = (scope.get("worktree") or "") if adopt else ""
    was_in = Path(was_in) if was_in and Path(was_in).is_dir() else None
    if borrowed:
        progress.update(":deciduous_tree: _Checking out the work to review…_")
        worktree = was_in or (
            worktrees.attach(cwd, task["parent"], borrowed, label="review", detach=True)
            if worktrees.is_repo(cwd) else None)
        if not worktree:
            # No checkout, no review. Carrying on in the main tree is worse
            # than not reviewing at all: the prompt has already promised this
            # reviewer a checkout of `borrowed`, so it runs `git log
            # <fork point>..HEAD` there and reads whatever has landed on the
            # base branch since — other people's commits, which it will find
            # nothing wrong with. A passing verdict on those then lands work
            # nobody looked at. So the gate refuses instead.
            refuse_review(task, borrowed, progress, channel, thread_ts)
            return
        cwd = worktree
        task_store.update(tid, scope={**scope, "worktree": str(worktree)})
    elif (tasks.isolated(task) and worktrees.is_repo(cwd)
            and not roles.get(role_name).get("restricted")):
        progress.update(":deciduous_tree: _Setting up an isolated checkout…_")
        # A rerun goes back to the branch it was working on: its commits are
        # there. The directory normally survives a restart (create() hands
        # back one that exists); if it did not, the branch did, and is
        # reattached -- create() would treat a leftover branch as half-made,
        # set it aside under discarded/ and start from the base without it.
        # Not only on resume: work sent back for its review's findings, or to
        # catch up with a base that moved, is told to fix *that* branch, and
        # a fresh one off the base would hold none of what it is fixing.
        worktree = (was_in
                    or worktrees.attach(cwd, tid, worktrees.BRANCH_PREFIX + tid, label="")
                    or worktrees.create(cwd, tid, base=task_base(task)))
        if worktree:
            cwd = worktree
            task_store.update(tid, scope={**scope, "worktree": str(worktree)})

    # `--resume` finds a session by the directory it ran in. One that ran
    # somewhere else -- the main checkout, because its worktree could not be
    # made that time -- cannot be resumed from here, and the failure would not
    # be transient: it would fail the task outright. Start it fresh instead.
    if resume_sid and checkpoint.get("cwd") and Path(checkpoint["cwd"]) != Path(cwd):
        log.warning("task %s: interrupted session %s ran in %s, not %s; "
                    "starting it fresh", tid, resume_sid[:8], checkpoint["cwd"], cwd)
        lost_sid, resume_sid = resume_sid, ""
    if resume_sid:
        why = ("the usage limit" if checkpoint.get("cause") == retry.QUOTA
               else "a restart")
        log.info("task %s: resuming session %s after %s", tid, resume_sid[:8], why)
        progress.update(f":arrows_counterclockwise: _Resuming where {why} "
                        "interrupted this…_")

    outbox = OUTBOX_ROOT / key.replace(":", "__")
    system_note = (
        "You are completing a task; report the outcome concisely. "
        f"If you create a file the user should receive, copy it into {outbox}."
    )
    if role_name == roles.OPERATOR and operator_role.is_sweep(task):
        pass                     # its own instructions come with operator_note
    elif task.get("source") == "defer":
        system_note += "\n\n" + defer.WAKE_NOTE
    else:
        system_note += "\n\n" + defer.HOW_TO.format(bin=SILKWORM_BIN)
    role_system = roles.system_prompt(role_name, bin=SILKWORM_BIN)
    if role_name == roles.OPERATOR:
        # Its role, the sweep's instructions if this is one, and the live
        # state -- rebuilt now, not remembered from the session.
        system_note += "\n\n" + operator_note(task)
    elif role_system:
        system_note += "\n\n" + role_system
    # Not on a wake-up: a watch already has its own way to say "over to you"
    # (defer.STOPPED), and its quiet replies are matched exactly.
    asks_user = roles.asks_user(role_name) and task.get("source") != "defer"
    if asks_user:
        system_note += "\n\n" + roles.NEEDS_USER_NOTE
    learn_block = render_block(learnings.applicable(str(cwd)))
    if learn_block:
        system_note += "\n\n" + learn_block
    waited = deps.wait_note(task, task_store.get)
    if waited:
        system_note += "\n\n" + waited

    # Whether the turn got as far as a tool call. One that died before that --
    # a quota message, typically, three seconds in -- never started the work,
    # and must not be charged an attempt for it.
    worked = [False]
    ended = [False]
    mine = [None]                     # this turn's RunHandle, once it has one
    # The session to resume once the usage limit lifts, if one cut this off.
    keep_checkpoint = [""]
    turn_id = ameta.get("turn") or uuid.uuid4().hex   # names this turn's recovery marker
    sent: dict = {}                   # what reached the CLI; see note_delivery
    lock = _thread_lock(key)
    # As in handle_prompt: the operator writes nothing here, and holding the
    # checkout would make its own drop or tidy of a Silkworm task wait on it.
    guard = (contextlib.nullcontext() if role_name == roles.OPERATOR
             else repo_guard(cwd, progress))
    try:
        with lock, guard, using_checkout(cwd, progress, key, tid):
            entry = store.get(key) or {}
            # A fresh role starts its own session; resuming the thread's would
            # hand the reviewer the very conversation it is meant to audit. An
            # interrupted turn's own session is not that: it is this task's,
            # whatever the role, and it is resumed.
            if adopt:
                session_id, prompt = adopt.get("session") or None, adopt.get("prompt") or ""
            elif resume_sid:
                session_id, prompt = resume_sid, (
                    delivery.LIMIT_RESUME if checkpoint.get("cause") == retry.QUOTA
                    else tasks.RESUME_PROMPT)
            else:
                session_id = None if fresh else (task.get("session_id") or entry.get("session_id"))
                if session_id and session_id == lost_sid:
                    session_id = None        # gone from disk; --resume would fail
                prompt = task.get("goal", "")
                # A retry whose prompt the session already holds (note_delivery)
                # is never sent it again. Carried by a later request -- a
                # wake-up that ran meanwhile, typically -- it was answered
                # there; still waiting at the end of the session, it is
                # nudged. Read under the thread's lock, so no turn can carry
                # it between the look and the run.
                got = (task_store.get(tid) or {}).get("delivered") or {}
                # Written into a running turn, then orphaned by a restart
                # before it was known whether the turn took it: if the
                # session holds it, it is that turn's, not this run's.
                inj = task.get("injected") or {}
                if not got and inj.get("session_id"):
                    hit = delivery.find(harvester.find_transcript(inj["session_id"]),
                                        inj.get("prompt") or "", inj.get("at") or 0)
                    if hit:
                        got = {"session_id": inj["session_id"], **hit, "cause": ""}
                        task_store.update(tid, delivered=got)
                        # It is that session's message, answered there or not
                        # yet: carried, or nudged on it -- never sent fresh
                        # into another (the thread may record no session yet,
                        # when the turn it went into started one).
                        session_id = inj["session_id"]
                if got and session_id and got.get("session_id") == session_id:
                    was = delivery.carried(harvester.find_transcript(session_id),
                                           got.get("uuid") or "")
                    if was:
                        raise delivery.Carried()
                    if was is False:
                        prompt = delivery.nudge(got.get("cause") or "")
            # Named before the run, fresh or resumed, so the thread's marker
            # says which session this run is -- for a review on its
            # implementor's thread too. Without it the dashboard has nothing
            # to follow and calls a working run stalled.
            running_sid = recovery.mark_pending(store, key, msg_ts=None,
                                                progress_ts=progress.ts,
                                                session_id=session_id, prompt=prompt,
                                                turn=turn_id)
            begin_turn(key)
            if (not fresh and task.get("source") == tasks.WAKE_SOURCE
                    and task_store.waiting_delivered(key, session_id)):
                system_note += "\n\n" + CARRY_NOTE
            outbox.mkdir(parents=True, exist_ok=True)

            def on_start(handle) -> None:
                mine[0] = handle
                RUNNING[key] = handle
                RUNNING_TASKS[tid] = handle

            def on_activity(name: str, tool_input: dict) -> None:
                worked[0] = True
                progress.update(f":hourglass_flowing_sand: `{name}` "
                                f"{describe_tool(name, tool_input)[:120]}")

            def on_init(sid: str) -> None:
                # Should Claude name it otherwise, the marker follows.
                recovery.note_session(store, key, sid, turn=turn_id)
                # The moment the session exists, not when the turn ends:
                # a restart kills the turn before it ends, and then this
                # is the only record of what to resume.
                task_store.update(tid, session_id=sid,
                                  checkpoint={"session_id": sid, "at": time.time(),
                                              "cwd": str(cwd)})

            try:
                began = float(ameta.get("began") or 0) or time.time()
                sent.update(sid=running_sid, prompt=prompt, since=time.time())
                result = run_turn(
                    prompt, session_id=session_id,
                    # What a restarted bot needs to take this run over.
                    spool_dir=RUNS_DIR, adopt=adopt, spool_meta={
                        "kind": "task", "key": key, "task": tid, "turn": turn_id,
                        "progress_ts": progress.ts, "began": began},
                    binary=CLAUDE_BIN, cwd=cwd,
                    permission_args=roles.permission_args(role_name, permission_args(),
                                                        bin=SILKWORM_BIN),
                    model=entry.get("model") or CLAUDE_MODEL,
                    append_system_prompt=system_note, extra_args=CLAUDE_EXTRA_ARGS,
                    env=claude_env(key, task.get("defers") or 0, role=role_name,
                                   task_id=tid),
                    timeout=CLAUDE_TIMEOUT, idle_timeout=CLAUDE_IDLE_TIMEOUT,
                    on_init=on_init, new_session_id=running_sid,
                    on_activity=on_activity,
                    on_start=on_start,
                )
                ended[0] = True
                spell = RUNNER_HOLD.open()
                if spell:
                    limit_resumed(spell)
                # A fresh run must not repoint the thread at its throwaway
                # session, or the next Slack message resumes the review.
                if not fresh:
                    store.update(key, session_id=result.session_id,
                                 cwd=str(home_cwd))
                    carry_pending(key, result.session_id, tid)
                    # A parked turn's own retry has answered it -- nudged or
                    # resent -- so its earlier warning is put right too.
                    settle_marks(tid)
                # A quiet check-in posts nothing (below), so it is not the
                # thread's last reply either: the list keeps the one before.
                quiet = task.get("source") == "defer" and result.text.strip() == defer.QUIET
                # A sweep's FEEDBACK suggestion lines become its "New
                # feedback" note (below); the thread list's preview is the
                # reply without them, as Slack and the dashboard show it.
                shown = (feedback.split_suggestions(result.text)[0]
                         if role_name == roles.OPERATOR and operator_role.is_sweep(task)
                         else result.text)
                turn_cost = store.add_cost(key, result.cost_usd, result.session_id,
                                           reply=None if quiet else shown)
                uploaded = upload_outbox(app.client, outbox, channel, thread_ts, key)
            finally:
                shutil.rmtree(outbox, ignore_errors=True)

        total = (store.get(key) or {}).get("cost", 0.0)
        footer = (f"\n\n_:stopwatch: {fmt_duration(result.duration_ms)} · "
                  f"${turn_cost:.4f} · thread total ${total:.2f} {COST_NOTE}_")
        # Background work this run left running stopped with it; a wake-up
        # that promised later and arranged nothing did not do its job.
        # Only the thread's own conversation, resumed in its home checkout,
        # is something a scheduled check can pick back up: not a run in a
        # task checkout of its own, nor a fresh session (a reviewer's).
        # And an operator's turn never parks in Needs you (roles.py); its
        # incident wake-ups say what they did in the operator thread.
        ft_note, stalled = follow_through(
            key, task.get("goal") or "", result, began,
            wakeup=tasks.is_wakeup(task) and role_name != roles.OPERATOR,
            quiet=result.text.strip() == defer.QUIET,
            depth=task.get("defers") or 0,
            can_schedule=not worktree and not fresh)
        if role_name == roles.OPERATOR and operator_role.is_sweep(task):
            # The sweep promises one message: what it did, what needs you.
            # Never swallowed as "nothing yet", never chunked into several.
            # Beneath the health brief, which is Silkworm's to write: what
            # the probes found is not the model's to paraphrase.
            try:
                brief = health_brief()
            except Exception:
                log.exception("operator: building the health brief failed")
                brief = "*Project health:* the brief could not be built (see the bot log)."
            # The reply is the transcript's; the brief, which it is not, is
            # the dashboard's note.
            # New in-app feedback, listed by Silkworm under Needs you with the
            # operator's suggestion for each; its watermark moves only once
            # this message has posted (and, for the dashboard, been noted).
            reply, fb_block, fb_results = sweep_feedback_block(tid, result.text)
            with localslack.quiet():
                posted = operator_role.post_sweep(app.client, channel, thread_ts,
                                                  progress.ts, to_mrkdwn(reply), footer,
                                                  SLACK_MSG_LIMIT, brief=brief,
                                                  tail=fb_block)
            threadnotes.add(BASE_DIR, f"{channel}:{thread_ts}", brief)
            if ft_note:
                tell_thread(key, ft_note)
                threadnotes.add(BASE_DIR, key, ft_note)
            noted = (threadnotes.add(BASE_DIR, f"{channel}:{thread_ts}", fb_block)
                     if fb_block else "")
            advance_feedback(fb_results, posted == 1 and (noted or not fb_block))
            SWEEP_FEEDBACK.pop(tid, None)
            task_store.update(tid, session_id=result.session_id,
                              result={"text": reply[:4000],
                                      **costs.add_run(task_store.get(tid), turn_cost),
                                      "cost_reported_total": result.cost_usd,
                                      "files_uploaded": uploaded})
            task_state(tid, tasks.DONE, "sweep reported")
            return

        if task.get("source") == "defer" and result.text.strip() == defer.QUIET:
            # The check ran and found nothing worth interrupting for. Say
            # nothing: a watch that narrates every poll is worse than no watch.
            # But only if it actually scheduled the next one -- "nothing yet"
            # with no successor is a watch that quietly stopped watching, which
            # is the exact silence this whole mechanism exists to prevent.
            task_store.update(tid, session_id=result.session_id,
                              result={"text": defer.QUIET,
                                      **costs.add_run(task_store.get(tid), turn_cost),
                                      "cost_reported_total": result.cost_usd})
            if task_store.has_pending_wakeup(key) and not stalled:
                if ft_note:
                    # Quiet about the watch, not about work that just stopped.
                    progress.finalize(ft_note)
                    threadnotes.add(BASE_DIR, key, ft_note)
                else:
                    progress.delete()
                task_state(tid, tasks.DONE, "nothing to report yet")
            else:
                progress.finalize(defer.STOPPED + (f"\n\n{ft_note}" if ft_note else ""))
                task_state(tid, tasks.NEEDS_INPUT, "watch ended without scheduling")
            return

        # The run asked to wait for another task's work (`wait-for`): it
        # goes back to the queue rather than on to verification, and starts
        # again from the base once that work has landed (deps.py).
        # Whenever the run newly asked, even if that work landed meanwhile:
        # told to stop without committing, the run did, and carrying on to
        # verification would review a turn left unfinished on purpose. It
        # simply starts again from the base, which now has the work.
        now = task_store.get(tid) or {}
        asked = [t for t in now.get("waits_for") or []
                 if t not in (task.get("waits_for") or [])]
        waiting = ([] if borrowed else
                   list(dict.fromkeys(asked + deps.outstanding(now, task_store.get))))
        if waiting:
            line = park_for_deps(task, worktree, waiting, result.text,
                                 costs.add_run(task_store.get(tid), turn_cost)
                                 | {"cost_reported_total": result.cost_usd},
                                 result.session_id)
            worktree = None                      # released (or named) already
            if ft_note:
                line += "\n\n" + ft_note
            parts = chunk(to_mrkdwn(result.text + "\n\n" + line))
            progress.finalize(parts[0])
            with localslack.quiet():
                for part in parts[1:]:
                    app.client.chat_postMessage(channel=channel, thread_ts=thread_ts,
                                                text=part)
            threadnotes.add(BASE_DIR, f"{channel}:{thread_ts}", line)
            return

        # Verify before the checkout is released: it is the only place the work
        # exists. Running afterwards pointed at a deleted directory, which
        # verify.run reported as "could not run" -- correctly -- and the caller
        # read as "nothing to verify". Every task passed unverified, silently.
        checked = None
        # Work left uncommitted is invisible to everything after this: the
        # suite would test it, but the reviewer checks the branch out and
        # finds nothing, and landing has nothing to land -- one Cadence task
        # was reviewed as "could not check out", approved, and closed with
        # its three changes still loose in a checkout. So it goes back first.
        loose = (worktrees.uncommitted(worktree)
                 if (worktree and not borrowed and roles.needs_review(role_name)
                     and not task.get("blocked_on")) else [])
        if roles.needs_review(role_name) and not task.get("blocked_on") and not loose:
            checked = verify_work(task, cwd)
            if checked["ran"]:
                task_store.update(tid, verified=bool(checked["ok"]))

        wt_note = ""
        if worktree and (checked is None or checked.get("ok") or not checked["ran"]):
            # A failure keeps its checkout: the next attempt reattaches the
            # branch anyway, but leaving it makes the failure inspectable.
            #
            # A borrowed branch is left strictly alone. Recording it would file
            # the implementor's commits against the review, and letting go of
            # it as an empty branch would discard the very work the review just
            # read — release() only deletes a branch it believes has nothing on
            # it, and "nothing on it" is a count against a base that has read
            # as zero before now. It must also be gone before resolve_review
            # below: a passing verdict lands, and the landing reattaches this
            # same branch, which git refuses while another worktree holds it.
            if not borrowed:
                record_branch(tid, worktree, task_base(task))
            removed, note = worktrees.release(worktree,
                                              delete_empty_branch=not borrowed)
            worktree = None                      # released; finally need not repeat it
            if borrowed:
                # The ordinary note would claim the implementor's branch as
                # this turn's work. A *failed* release is the opposite: it is
                # the only record that the branch is still checked out, and
                # the landing a few lines below will refuse to reattach it
                # for a reason nothing else anywhere states.
                if not removed:
                    log.warning("the review's checkout was not released: %s", note)
                    wt_note = (f"\n\n_:deciduous_tree: The checkout this review "
                               f"read {note} — the branch is still held._")
            elif note:
                wt_note = (f"\n\n_:deciduous_tree: Worked in an isolated checkout — {note}._"
                           if removed else
                           f"\n\n_:deciduous_tree: Isolated checkout {note}._")

        verdict = ("\n\n" + verify.summary(checked)) if checked else ""
        if ft_note:
            verdict += "\n\n" + ft_note
        parts = chunk(to_mrkdwn(result.text + wt_note + verdict))
        parts[-1] += footer
        progress.finalize(parts[0])
        with localslack.quiet():          # the reply: in the transcript already
            for part in parts[1:]:
                app.client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=part)
        # What is not in the transcript -- where it worked, how its checks
        # went -- is the dashboard's too.
        threadnotes.add(BASE_DIR, f"{channel}:{thread_ts}", (wt_note + verdict).strip())
        # Added to, not replaced: a task sent back for rework runs again under
        # the same id, and overwriting would report only its last run.
        # Written on every run, None included: a rerun that finishes the job
        # must not still be carrying the last run's request.
        task_store.update(tid, session_id=result.session_id,
                          result={"text": result.text[:4000],
                                  **costs.add_run(task_store.get(tid), turn_cost),
                                  "cost_reported_total": result.cost_usd,
                                  "files_uploaded": uploaded},
                          needs_user=(roles.parse_needs_user(result.text,
                                                             task.get("project"))
                                      if asks_user else None))
        if loose and send_back_uncommitted(task, loose, channel, thread_ts):
            return
        if checked and not checked["ok"] and checked["ran"]:
            # The base first: failing only what it fails on its own is not
            # this change's doing, and bouncing it would be one more lap of a
            # failure no task can fix.
            if hold_for_base(task, checked, channel, thread_ts):
                return
            if send_back_for_tests(task, checked, channel, thread_ts):
                return
        if not resolve_review(task, role_name, result.text, channel, thread_ts):
            # Done -- or, if this run said the rest is yours, waiting on you.
            ending, why = tasks.ending(task_store.get(tid))
            if stalled and ending == tasks.DONE:
                # It promised a step nothing will take: never a quiet `done`.
                # The note is in the reply above.
                ending, why = (tasks.NEEDS_INPUT,
                               "ended without doing its job or scheduling it")
            task_state(tid, ending, why)
            parked = task_store.get(tid) or {}
            # A stalled wake-up's note is in its reply; the research
            # "Findings ready" line is no part of it.
            if (ending == tasks.NEEDS_INPUT and parked.get("state") == tasks.NEEDS_INPUT
                    and not stalled):
                tell_thread(key, roles.over_to_you(parked.get("needs_user"))
                            if parked.get("needs_user") else research.parked_note(
                                parked, research.children(tid, task_store.all().values())))
        # Not one resumed after the usage limit: the limit's end was announced
        # once for every thread it parked (turn_got_through), not per reply.
        if (task.get("source") == tasks.WAKE_SOURCE and not task.get("limit_wait")
                and (task_store.get(tid) or {}).get("state") == tasks.DONE):
            # A scheduled check reporting back is the conversation resuming,
            # so it notifies as a reply does. One that found nothing returned
            # above, unannounced; reply_message refuses defer.QUIET as well.
            # One that parked for you has its needs-you notification instead.
            PUSH.reply(key, tid, (store.get(key) or {}).get("title") or "",
                       text=result.text, source=task.get("source"),
                       project=task.get("project") or "",
                       thread_kind=(store.get(key) or {}).get("kind") or "")
        refresh_summary(key)
        refresh_brief(task.get("project", ""),
                      f"Task: {task.get('goal', '')[:500]}\n\n"
                      f"Outcome: {result.text[:1500]}")
    except delivery.Carried:
        # Nothing to say and nothing to run: the turn that carried it replied.
        progress.delete()
        try:
            task_store.transition(tid, tasks.DONE, "answered in a later turn",
                                  fields={"carried_into": "a later turn"})
            settle_marks(tid)
        except Exception:
            log.exception("could not close %s as carried", tid)
        log.info("task %s: its prompt was carried by a later turn; not sent again", tid)
    except ClaudeStopped:
        progress.finalize(":octagonal_sign: Stopped.")
        task_state(tid, tasks.CANCELLED, "stopped by the user")
    except ClaudeError as e:
        parked = fail_or_retry(tid, str(e), started=worked[0])
        waiting = limit_line(tid) if parked else ""
        progress.finalize(waiting or f":warning: {e}")
        sent["cause"] = retry.classify(str(e)) or ""
        # A timeout usually did part of the work: not a prompt left unanswered.
        held = note_delivery(tid, sent, parked and not isinstance(e, ClaudeTimeout))
        if parked and not isinstance(e, ClaudeTimeout):
            mark_parked(tid, channel, None, progress.ts)
        # Work cut off by the usage limit is resumed in its own session, not
        # started again (see the finally): unless its prompt is a message the
        # session holds unanswered, which its retry nudges or finds carried.
        if (waiting and not held and sent.get("sid")
                and (task.get("source") not in DELIVERY_SOURCES or tasks.isolated(task))
                and (worked[0] or delivery.find(harvester.find_transcript(sent["sid"]),
                                                sent.get("prompt") or "",
                                                sent.get("since") or 0))):
            keep_checkpoint[0] = sent["sid"]
        if not parked:
            task_state(tid, tasks.FAILED, str(e)[:160])
    except Exception as e:
        log.exception("task %s failed", tid)
        progress.finalize(":warning: Task failed — check the bot logs.")
        task_state(tid, tasks.FAILED, str(e)[:160])
    finally:
        if worktree:
            # Any path out of the turn that did not release it. release() keeps
            # a dirty tree, so a failed task's partial work survives.
            try:
                if not borrowed:
                    record_branch(tid, worktree, task_base(task))
                worktrees.release(worktree, delete_empty_branch=not borrowed)
            except Exception:
                log.exception("could not release worktree %s", worktree)
        # The turn ended here, in this process, so there is nothing to resume.
        # Only a turn killed outright -- by a restart -- leaves one behind.
        # Except a resume that died before doing anything (a quota wall right
        # after the restart, typically): that is a false start, retried later,
        # and the retry should still resume rather than redo the work.
        if keep_checkpoint[0]:
            try:
                task_store.update(tid, checkpoint={
                    "session_id": keep_checkpoint[0], "at": time.time(),
                    "cwd": str(cwd), "cause": retry.QUOTA})
            except Exception:
                log.exception("could not keep %s's session to resume", tid)
        elif ended[0] or worked[0] or not resume_sid:
            try:
                task_store.update(tid, checkpoint=None)
            except Exception:
                log.exception("could not clear the checkpoint on %s", tid)
        release_turn(key, tid, mine[0], turn_id)


#: How many times work may be sent back for failing its own tests before it
#: stops and asks. A change that cannot pass after this many goes is not one
#: more attempt away from passing.
MAX_VERIFY_ATTEMPTS = int(os.environ.get("MAX_VERIFY_ATTEMPTS", "2"))


def verify_work(task: dict, cwd) -> dict:
    """Run the project's own tests against this task's checkout.

    Evidence, not judgement: a subprocess and an exit code, with no model in
    between that could report a suite as green when it was not. Returns the
    raw result; `ran=False` means there was nothing to run, which callers must
    not confuse with failing.
    """
    proj = project_store.get(task.get("project") or "") or {}
    cmd = (proj.get("test_cmd") or "").strip()
    if not cmd:
        return {"ran": False, "ok": False, "code": None,
                "output": "no test command is configured for this project"}
    log.info("verifying %s with %r in %s", task["id"], cmd, cwd)
    # Queued behind any other run of this project's suite -- a landing's,
    # most often. Not retried on a launch failure: a failure here sends the
    # work back for another attempt rather than rolling anything back.
    return verify.run(cmd, cwd, project=task.get("project"))


def send_back_for_tests(task: dict, result: dict, channel: str, thread_ts: str) -> bool:
    """Requeue failing work with the failure attached. True if it was sent back.

    The implementor gets the actual output rather than "it failed", and the
    attempt is counted -- a change that cannot pass after a couple of goes is
    not one more away from passing, and should cost a person's attention
    instead of another session.
    """
    tid = task["id"]
    tried = int(task.get("verify_attempts") or 0) + 1
    task_store.update(tid, verify_attempts=tried)
    if tried > MAX_VERIFY_ATTEMPTS:
        app.client.chat_postMessage(
            channel=channel, thread_ts=thread_ts,
            text=f":x: *Tests still fail after {tried} attempts.* Leaving it for you.\n"
                 f"```\n{result.get('output', '')[-1200:]}\n```")
        task_state(tid, tasks.AWAITING_APPROVAL,
                   f"tests still failing after {tried} attempts")
        return True
    app.client.chat_postMessage(
        channel=channel, thread_ts=thread_ts,
        text=f":arrows_counterclockwise: *Tests fail — sending it back* "
             f"(attempt {tried} of {MAX_VERIFY_ATTEMPTS}).")
    task_store.update(tid, goal=(task.get("goal", "") + "\n\n"
                                 + verify.rework_note(result)), checkpoint=None,
                      # The rerun is new work: it is verified and reviewed
                      # afresh. Both gates in execute_task are guarded by
                      # `not blocked_on`, so a review id left here -- one
                      # started for an earlier pass -- made the rerun skip
                      # both and close `done` with this run's failing verdict
                      # still on it, which no Land would then accept.
                      blocked_on=[], verified=None)
    task_state(tid, tasks.QUEUED, f"tests failed; sent back (attempt {tried})")
    return True


# --- a base that fails its own tests (basered.py) ------------------------------

def base_repo(task: dict) -> str:
    """The checkout a task's base lives in: its own scope's, else its project's."""
    return str((task.get("scope") or {}).get("cwd")
               or project_store.scope_for(task.get("project") or "").get("cwd") or "")


def current_base(repo, task: dict) -> tuple[str, str]:
    """(branch name, commit) of the base a task is measured against now, or
    ("", "") when there is none to name.

    The *local* branch's commit where there is one: that is what a landing
    rebases onto and merges into (merge.land reads it off the checkout), and
    every question about the base has to be about the same commit. Asking
    the verification about origin's and the landing about local's flapped
    between them -- origin fixed and not yet pulled released everything, the
    landing failed on local again, and round it went every minute.
    """
    if not repo or not worktrees.is_repo(repo):
        return "", ""
    ref = worktrees.base_ref(repo, fetch=False, prefer=task_base(task), fallback="")
    if not ref:
        return "", ""
    name = branches.base_name(repo, ref)

    def commit(r):
        try:
            return subprocess.run(["git", "rev-parse", "--verify", "-q", f"{r}^{{commit}}"],
                                  cwd=repo, capture_output=True, text=True,
                                  timeout=30).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return ""

    sha = (commit(f"refs/heads/{name}") if name else "") or commit(ref)
    return (name if sha else ""), sha


def run_base_suite(repo, slug: str, sha: str) -> dict:
    """The project's suite on a clean, detached checkout of base commit `sha`.

    Its own checkout, never the base's: the person builds in that one, and a
    landing may be holding it. Thrown away after, droppings and all -- nothing
    in it was ever anybody's work.
    """
    cmd = ((project_store.get(slug) or {}).get("test_cmd") or "").strip()
    if not cmd:
        return {"ran": False, "ok": False, "output": "no test command"}
    # Named for the project as well: two projects can share a repository,
    # and their suites are locked apart, not together.
    key = f"base-{projects.slugify(slug)}-{sha[:12]}"
    worktrees.drop_scratch(repo, worktrees.path_for(repo, key, "basecheck"))
    here = worktrees.attach(repo, key, sha, label="basecheck", detach=True)
    if not here:
        return {"ran": False, "ok": False,
                "output": f"could not check out the base at {sha[:8]}"}
    try:
        log.info("running %s's suite on its base %s", slug, sha[:8])
        return verify.run(cmd, here, project=slug, retry_launch=True)
    finally:
        worktrees.drop_scratch(repo, here)


def base_moved_on(repo, red_sha: str, sha: str) -> bool:
    """Whether `sha` comes after the commit the base was failing at.

    A green answer about an *older* commit -- one task measured against a stale
    remote-tracking ref -- must not clear a red base. Only git saying outright
    "not an ancestor" counts against it; a commit it cannot find (gc'd, never
    fetched) is not a reason to keep the project held for ever.
    """
    if red_sha == sha:
        return False
    if not red_sha:
        return True
    try:
        r = subprocess.run(["git", "merge-base", "--is-ancestor", red_sha, sha],
                           cwd=repo, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return True
    return r.returncode != 1


def ask_base(task: dict, failed, sha: str = "", base: str = "") -> dict | None:
    """Whether a task's failing tests are its base's own.

    {"held": bool, "state": main_failing or None}, or None when the base could
    not be asked -- no test command, no repository, a suite that would not
    run -- and the failure stands as the task's, exactly as before this
    existed. Asking also keeps the project's state current: a red base is
    recorded (and announced once), a later green one releases everything.
    """
    slug = task.get("project") or ""
    proj = project_store.get(slug) or {}
    if not slug or not (proj.get("test_cmd") or "").strip():
        return None
    repo = base_repo(task)
    if not sha:
        base, sha = current_base(repo, task)
    if not sha:
        return None
    seen = basered.check(project_store, slug, sha,
                         lambda s: run_base_suite(repo, slug, s))
    if seen is None:
        return None
    if seen["ok"]:
        red = proj.get("main_failing") or {}
        # Later on the same branch -- or another branch altogether, since the
        # project renamed its base: the old red commit is then no ancestor of
        # anything it will ever be asked about again.
        if red and ((base and red.get("base") and base != red["base"])
                    or base_moved_on(repo, red.get("sha", ""), sha)):
            threading.Thread(target=release_base, args=(slug, sha), daemon=True,
                             name=f"basegreen-{slug[:12]}").start()
        return {"held": False, "state": None}
    if not seen["failed"]:
        # Failed without naming a test -- a timeout, a crash, a hang. Nothing
        # could be held against that, so pausing the project for it would
        # cost every implementor and buy nothing. Unknown, not red.
        return None
    state, news = basered.mark_red(project_store, task_store, slug, seen, base,
                                   scope=project_store.scope_for(slug))
    if news:
        announce_red(slug, state)
    return {"held": basered.only_failing_on_base(failed, seen["failed"]),
            "state": state}


def announce_red(slug: str, state: dict) -> None:
    """Say once, in the home channel, that a project's base fails on its own,
    and make that message the thread of its one needs-you item."""
    channel = home_channel()
    if not channel:
        return
    try:
        key = post_home(
            (f":red_circle: *{basered.line(slug, state)}*\n"
             f"_{state.get('base') or 'base'} at `{(state.get('sha') or '')[:8]}` "
             "fails its own suite with no task's change on it. Its implementor "
             "work is paused, and tasks failing only these tests are held "
             "until a later commit passes._"), f"{slug}: base failing")
        if state.get("attention"):
            task_store.update(state["attention"], thread=key)
    except Exception:
        log.exception("announcing %s's failing base failed", slug)


def hold_for_base(task: dict, checked: dict, channel: str, thread_ts: str) -> bool:
    """Hold work whose only failures are its base's own. True if it was held.

    Not sent back -- nothing the implementor could do would fix the base --
    and not an attempt spent. Parked in `blocked`, waiting on no task: the
    project's one needs-you item speaks for all of them, and the base passing
    is what releases them (release_base), not anybody's click.
    """
    tid = task["id"]
    failed = checked.get("failed") or verify.failed_tests(checked.get("output", ""))
    try:
        verdict = ask_base(task, failed)
    except Exception:
        log.exception("asking %s's base about %s failed", task.get("project"), tid)
        return False
    if not verdict or not verdict["held"]:
        return False
    state = verdict["state"]
    basered.hold(task_store, tid, "verify", state.get("sha", ""))
    task_store.update(tid, blocked_on=[])
    task_state(tid, tasks.BLOCKED,
               f"held: {task.get('project')}'s base fails the same tests")
    try:
        app.client.chat_postMessage(
            channel=channel, thread_ts=thread_ts,
            text=(f":pause_button: *Held, not sent back.* Every test this fails "
                  f"also fails on {state.get('base') or 'the base'} at "
                  f"`{(state.get('sha') or '')[:8]}` with no change on it "
                  f"({basered.named(failed)}). It is verified again once the base "
                  "passes."))
    except Exception:
        log.exception("posting the hold on %s failed", tid)
    return True


def hold_landing_for_base(task: dict, result: dict, approved: bool) -> dict | None:
    """A landing refused only over the base's own failures, held instead.

    The record says stage merge.BASE_FAILING rather than a refusal: it needs
    no person, and nothing is sent back to catch up. The branch is landed
    again -- asked for the same way, by a person or by auto-merge -- once
    the base passes.
    """
    try:
        verdict = ask_base(task, result.get("failed") or [],
                           sha=result.get("onto") or "", base=result.get("base") or "")
    except Exception:
        log.exception("asking %s's base about landing %s failed",
                      task.get("project"), task.get("id"))
        return None
    if not verdict or not verdict["held"]:
        return None
    state = verdict["state"]
    basered.hold(task_store, task["id"], "landing", state.get("sha", ""), approved)
    return {**result, "stage": merge.BASE_FAILING,
            "detail": (f"every test that failed also fails on "
                       f"{state.get('base') or 'the base'} at "
                       f"{(state.get('sha') or '')[:8]} with no change on it "
                       f"({basered.named(result.get('failed'))}); landed again "
                       "once the base passes")}


def hold_landing_for_checkout(task: dict, result: dict, approved: bool) -> dict:
    """A landing that failed only in the project's own checkout, held.

    merge.land has already shown it: the identical tree passed in the
    worktree, and the checkout fails the same tests at the base with the
    branch taken back out. So the project gets its one needs-you item (once,
    however many landings hit it) and the task a mark, instead of a refusal
    accusing the branch of breaking main. Landed again, asked for the same
    way, once the checkout passes (release_checkout_hold).
    """
    slug = task.get("project") or ""
    try:
        state, news = basered.mark_checkout(
            project_store, task_store, slug, result, result.get("base") or "",
            scope=project_store.scope_for(slug))
        basered.hold_checkout(task_store, task["id"], state.get("sha", ""), approved)
        # It just failed there; the hourly look starts an hour from now.
        _checkout_probed_at[slug] = time.time()
    except Exception:
        log.exception("holding %s's landing for %s's checkout failed",
                      task.get("id"), slug)
        # Unheld, it must not read as held: nothing would ever look at it
        # again. A refusal is wrong about whose fault it is, but is seen.
        return {**result, "stage": "tests-after-merge",
                "detail": ("could not be held for the checkout, so refused instead: "
                           + str(result.get("detail") or ""))[:600]}
    if news:
        announce_checkout(slug, state)
    return result


def announce_checkout(slug: str, state: dict) -> None:
    """Say once that a project's checkout fails what its base passes, and make
    that message the thread of its one needs-you item."""
    channel = home_channel()
    if not channel:
        return
    cwd = project_store.scope_for(slug).get("cwd") or "its checkout"
    try:
        key = post_home(
            (f":warning: *{basered.checkout_line(slug, state)}*\n"
                  f"_{cwd} fails these on {state.get('base') or 'the base'} at "
                  f"`{(state.get('sha') or '')[:8]}` with or without a landing's "
                  "branch, while the same tree passes in a clean worktree -- so it "
                  "is something in the checkout (untracked or live files, .env, "
                  "data/), not a branch. Landings there are held, not refused, "
                  "and go again once it passes or this is closed._"), f"{slug}: checkout failing")
        if state.get("attention"):
            task_store.update(state["attention"], thread=key)
    except Exception:
        log.exception("announcing %s's failing checkout failed", slug)


def release_checkout_hold(slug: str, why: str) -> list[str]:
    """The checkout passes again (or a person says so): send held landings on."""
    state, _held = basered.clear_checkout(project_store, task_store, slug, why)
    if not state:
        return []
    return release_held_checkout(slug)


def release_held_checkout(slug: str) -> list[str]:
    """Land again every task held for `slug`'s checkout, approved as before.

    Only if it is still where the hold left it: a task cancelled since, or one
    whose landing has moved on, just loses the mark. A landing that fails in
    the checkout again simply holds again, under a fresh item.
    """
    released = []
    for t in basered.held_for_checkout(task_store, slug):
        if slug in basered.checkout_failing(project_store):
            break                                   # failing again meanwhile
        tid, hc = t["id"], t.get("held_checkout") or {}
        landing = (t.get("result") or {}).get("landing") or {}
        try:
            task_store.update(tid, held_checkout=None)
            # Only from where a landing is asked for: finished, or waiting
            # on approval. Anything else has since been retried or dropped.
            if (landing.get("stage") == merge.CHECKOUT_FAILING
                    and t.get("state") in (tasks.DONE, tasks.AWAITING_APPROVAL)):
                if not start_landing(tid, approved=bool(hc.get("approved"))):
                    record_landing(t, {
                        "eligible": True, "landed": False, "stage": "held-released",
                        "branch": branches.name_for(t),
                        "detail": "the checkout passes again, but its landing could "
                                  "not be restarted; Land it from its card"})
                released.append(tid)
        except Exception:
            log.exception("could not release %s after %s's checkout passed", tid, slug)
    return released


def carried_now(tid: str) -> dict | None:
    """The task that now holds `tid`'s work: itself, or whichever catch-up
    rework took its branch over (rework_finished), followed to the end."""
    return deps.current(task_store.get(tid), task_store.get)


#: One release pass at a time: the scheduler's beat and a landing finishing
#: would otherwise both read a hold before either cleared it, and start it twice.
_stacked_release = threading.Lock()


def release_held_stacked(landed_id: str = "") -> list[str]:
    with _stacked_release:
        return _release_held_stacked(landed_id)


def _release_held_stacked(landed_id: str = "") -> list[str]:
    """Land again every landing held for a carried task (merge.STACKED_HELD)
    whose carried task has since landed, approved exactly as before.

    Called as a landing succeeds, with that task's id, and on the scheduler's
    beat with none, which catches whatever a restart or a hand-landing left.
    A carried task that was cancelled or is gone will never land: the hold
    is turned into the ordinary stacked refusal, which says what to do. One
    still on its way, or waiting on you, keeps the hold -- approving or
    landing it is what releases this.

    The approval is kept only if the task it named landed its own work. One
    whose branch went to a catch-up rework landed *rewritten* commits, and the
    held branch's older copies of them no longer match by content: what the
    rebase leaves of them is nobody's work by the stacked check, and would
    land under an approval given to something else. That goes again as an
    unapproved landing -- the project's auto-merge, if it has one, else Land.
    """
    released = []
    for tid, rec in task_store.all().items():
        hs = rec.get("held_stacked") or {}
        if not hs:
            continue
        if landed_id and hs.get("on") != landed_id and (
                (carried_now(hs.get("on") or "") or {}).get("id") != landed_id):
            continue
        landing = (rec.get("result") or {}).get("landing") or {}
        try:
            if (landing.get("stage") != merge.STACKED_HELD
                    or rec.get("state") == tasks.CANCELLED):
                task_store.update(tid, held_stacked=None)       # moved on since
                continue
            other = carried_now(hs.get("on") or "")
            if other is not None and not deps.landed(other) \
                    and other.get("state") != tasks.CANCELLED:
                continue                                        # still to come
            task_store.update(tid, held_stacked=None)
            if other is None or other.get("state") == tasks.CANCELLED:
                record_landing(rec, {
                    "eligible": True, "landed": False, "stage": merge.STACKED,
                    "branch": branches.name_for(rec),
                    "detail": (f"{branches.name_for(rec)} carries work of "
                               f"{hs.get('on')}, which "
                               + ("is gone" if other is None else "was cancelled")
                               + " and will never land. Rebuild this branch from "
                               "the base without its commits, or Drop it.")})
                continue
            keep = bool(hs.get("approved")) and other.get("id") == hs.get("on")
            if not start_landing(tid, approved=keep):
                record_landing(rec, {
                    "eligible": True, "landed": False, "stage": "held-released",
                    "branch": branches.name_for(rec),
                    "detail": (f"{hs.get('on')} has landed"
                               + ("" if keep or not hs.get("approved") else
                                  f" (rewritten, as {other.get('id')})")
                               + ", but this landing could not be restarted; "
                               "Land it from its card")})
            released.append(tid)
        except Exception:
            log.exception("could not release %s's stacked hold", tid)
    return released


#: How often a failing checkout's suite is run again to see whether it passes.
#: A whole suite in the person's own checkout, so far apart, and skipped while
#: anything else holds that checkout.
CHECKOUT_PROBE_S = 3600
_checkout_probed_at: dict[str, float] = {}


def _probe_checkout(slug: str) -> None:
    """Run the suite in a failing checkout, as it stands, and release on a pass."""
    proj = project_store.get(slug) or {}
    if not proj.get("checkout_failing"):
        return
    cmd = (proj.get("test_cmd") or "").strip()
    cwd = project_store.scope_for(slug).get("cwd") or ""
    if not cmd or not cwd:
        # Nothing can prove it failing any more: let held work try again.
        release_checkout_hold(slug, "no test command or checkout to ask any more")
        return
    lock = _repo_lock(cwd)
    if lock is not None and not lock.acquire(blocking=False):
        return                         # a turn or landing has it; next time
    try:
        r = verify.run(cmd, cwd, project=slug, retry_launch=True)
    finally:
        if lock is not None:
            lock.release()
    if r.get("ran") and r.get("ok"):
        release_checkout_hold(slug, "its suite passes there again")


def probe_failing_checkouts(now: float | None = None) -> list[str]:
    """Release held landings of a checkout a person has closed the item for,
    or that is no longer marked; and, hourly, run the suite in each failing
    checkout to see if it passes now. Never runs a suite on the caller's
    thread. Returns the slugs started."""
    now = time.time() if now is None else now
    jobs = []
    for slug in sorted(basered.checkout_failing(project_store)):
        if basered.checkout_item_closed(project_store, task_store, slug):
            jobs.append((slug, lambda s: release_checkout_hold(s, "its item was closed")))
        elif now - _checkout_probed_at.get(slug, 0) >= CHECKOUT_PROBE_S:
            jobs.append((slug, _probe_checkout))
    jobs += [(slug, release_held_checkout) for slug in sorted(
        basered.stranded_checkout(project_store, task_store))]
    started = []
    for slug, job in jobs:
        key = f"checkout:{slug}"
        with _base_probes_guard:
            if key in _base_probes:
                continue
            _base_probes.add(key)
            _checkout_probed_at[slug] = now

        def run(slug=slug, job=job, key=key):
            try:
                job(slug)
            except Exception:
                log.exception("looking at %s's checkout failed", slug)
            finally:
                with _base_probes_guard:
                    _base_probes.discard(key)

        threading.Thread(target=run, daemon=True,
                         name=f"checkoutprobe-{slug[:12]}").start()
        started.append(slug)
    return started


#: Projects being asked about right now, so the beat does not start a second
#: suite run beside one still going.
_base_probes: set[str] = set()
_base_probes_guard = threading.Lock()
_base_probed_at: dict[str, float] = {}

#: How often a failing base is looked at for a new commit. A look is a
#: rev-parse; the suite only runs when the commit has changed.
BASE_PROBE_S = 60


def probe_failing_bases(now: float | None = None) -> list[str]:
    """Start a look at every failing base not looked at lately, and a release
    of any held work whose base is no longer failing. Returns the slugs
    started. Never runs a suite on the caller's thread."""
    now = time.time() if now is None else now
    jobs = [(slug, _probe_base) for slug in sorted(basered.failing(project_store))]
    jobs += [(slug, release_held) for slug in sorted(
        basered.stranded(project_store, task_store))]
    started = []
    for slug, job in jobs:
        with _base_probes_guard:
            if slug in _base_probes or now - _base_probed_at.get(slug, 0) < BASE_PROBE_S:
                continue
            _base_probes.add(slug)
            _base_probed_at[slug] = now

        def run(slug=slug, job=job):
            try:
                job(slug)
            except Exception:
                log.exception("looking at %s's base failed", slug)
            finally:
                with _base_probes_guard:
                    _base_probes.discard(slug)

        threading.Thread(target=run, daemon=True,
                         name=f"baseprobe-{slug[:12]}").start()
        started.append(slug)
    return started


def _probe_base(slug: str) -> None:
    proj = project_store.get(slug) or {}
    state = proj.get("main_failing") or {}
    if not state:
        return
    if not (proj.get("test_cmd") or "").strip():
        # Nothing can prove it failing any more, or passing: let it go
        # rather than hold its work against a suite that no longer exists.
        release_base(slug, state.get("sha") or "")
        return
    probe = {"project": slug, "scope": project_store.scope_for(slug)}
    base, sha = current_base(base_repo(probe), probe)
    if sha and (sha != state.get("sha") or base != state.get("base")):
        ask_base(probe, [], sha=sha, base=base)


def release_base(slug: str, sha: str) -> list[str]:
    """The base passes again: say so, and send held work on its way."""
    state, held = basered.recover(project_store, task_store, slug, sha)
    if not state:
        return []
    channel = home_channel()
    if channel:
        try:
            post_home((f":large_green_circle: *{slug} main is green again*"
                       + (f" at `{sha[:8]}`" if sha else "")
                       + (f" — releasing {len(held)} held task"
                          f"{'s' if len(held) != 1 else ''}." if held else ".")),
                      f"{slug}: base green again")
        except Exception:
            log.exception("announcing %s's green base failed", slug)
    return release_held(slug)


def release_held(slug: str) -> list[str]:
    """Send on every task held for `slug`'s base, now that it is not failing.

    A held verification is verified again; a held landing is landed again,
    approved exactly as it was the first time. Only if it is still where the
    hold left it: a task somebody since cancelled, retried or dropped the
    branch of has moved on, and only loses the mark. The mark goes once the
    task is on its way, so a restart part-way leaves the rest for the next
    beat (basered.stranded) rather than nowhere.
    """
    released = []
    for t in basered.held(task_store, slug):
        if slug in basered.failing(project_store):
            break                                   # red again meanwhile
        tid, hb = t["id"], t.get("held_base") or {}
        landing = (t.get("result") or {}).get("landing") or {}
        try:
            if hb.get("kind") == "landing":
                if (landing.get("stage") == merge.BASE_FAILING
                        and t.get("state") != tasks.CANCELLED):
                    task_store.update(tid, held_base=None)
                    if not start_landing(tid, approved=bool(hb.get("approved"))):
                        record_landing(t, {
                            "eligible": True, "landed": False, "stage": "held-released",
                            "branch": branches.name_for(t),
                            "detail": "the base passes again, but its landing could "
                                      "not be restarted; Land it from its card"})
                    released.append(tid)
                else:
                    task_store.update(tid, held_base=None)
            elif t.get("state") == tasks.BLOCKED and not t.get("blocked_on"):
                if not reverify_held(t):
                    # Another release has it, and clears the mark when it is
                    # done: clearing it here, mid-run, would leave a restart
                    # nothing to find it by. One that moved on loses it --
                    # unless that other run has just held it afresh, red at a
                    # later commit: that mark is not the one listed here.
                    with _reverify_guard:
                        busy = tid in _reverifying
                    now_hb = (task_store.get(tid) or {}).get("held_base") or {}
                    if not busy and now_hb.get("at") == hb.get("at"):
                        task_store.update(tid, held_base=None)
                    continue
                # Unless it was held afresh -- red again at a later commit.
                now_hb = (task_store.get(tid) or {}).get("held_base") or {}
                if now_hb.get("at") == hb.get("at"):
                    task_store.update(tid, held_base=None)
                released.append(tid)
            else:
                task_store.update(tid, held_base=None)
        except Exception:
            log.exception("could not release %s after %s's base passed", tid, slug)
    return released


_reverify_guard = threading.Lock()
_reverifying: set[str] = set()


def reverify_held(task: dict) -> bool:
    """Verify a held task again, and carry on from wherever that leaves it.
    False if it did nothing: another release has it, or it is no longer held.

    Its work is already committed on its branch, so this is the suite on a
    detached checkout of that branch -- not another session. Passing goes on
    to review exactly as a first-time pass does; failing is now a real
    failure, sent back as one. If the suite cannot be run here, the task goes
    back to the queue and its next run is verified the ordinary way.
    """
    tid = task["id"]
    # Once at a time per task. A green base releases its held tasks from two
    # places -- the moment it goes green, and the scheduler's stranded sweep
    # -- and both used to re-verify the same task at once, in the same
    # scratch checkout. One passed and started its review; the other lost its
    # files to the first one's cleanup, "failed", and sent the task back while
    # that review was running. The rerun then skipped verification and review
    # (its blocked_on named the orphaned review) and closed unproven: Mondays'
    # tsk_b0abaa88af, refused on every Land after.
    with _reverify_guard:
        if tid in _reverifying:
            log.info("%s is already being re-verified", tid)
            return False
        _reverifying.add(tid)
    try:
        channel, _, thread_ts = (task.get("thread") or "").partition(":")
        # The record now, not the one the caller listed: a second release that
        # lost the race above must not act on a task the first has moved on.
        # Blocked with nothing named is also a quota retry's shape, or a wait
        # for an interrupted session: only a verification hold is re-verified.
        now = task_store.get(tid) or {}
        if (now.get("state") != tasks.BLOCKED or now.get("blocked_on")
                or (now.get("held_base") or {}).get("kind") != "verify"):
            log.info("%s is no longer held (%s); not re-verifying it", tid, now.get("state"))
            return False
        task = now
        repo = base_repo(task)
        branch = branches.name_for(task)
        here = (worktrees.attach(repo, tid, branch, label="reverify", detach=True)
                if repo and worktrees.is_repo(repo) else None)
        checked = None
        if here:
            try:
                checked = verify_work(task, here)
            finally:
                worktrees.drop_scratch(repo, here)
        if not checked or not checked.get("ran"):
            task_store.update(tid, goal=task.get("goal", "") + (
                "\n\nThis task's tests failed only on tests its base was failing on "
                "its own, so it was held. The base passes now. Your work is on its "
                "branch: check it still passes and finish."), checkpoint=None)
            task_state(tid, tasks.QUEUED, "the base passes again; re-running it")
            return True
        task_store.update(tid, verified=bool(checked["ok"]))
        if checked["ok"]:
            if channel:
                tell_thread(task.get("thread", ""),
                            ":test_tube: _The base passes again, and so does this. "
                            "On to review._")
            resolve_review(task_store.get(tid) or task, task.get("role") or "implementor",
                           ((task.get("result") or {}).get("text") or ""),
                           channel, thread_ts)
            return True
        if not hold_for_base(task, checked, channel, thread_ts):
            send_back_for_tests(task, checked, channel, thread_ts)
        return True
    finally:
        with _reverify_guard:
            _reverifying.discard(tid)


#: Once is enough: a second run that still leaves its work loose is not going
#: to commit it on a third, and the files are worth a person's look.
MAX_COMMIT_ATTEMPTS = 1


def send_back_uncommitted(task: dict, files: list[str], channel: str,
                          thread_ts: str) -> bool:
    """Requeue work its implementor left uncommitted. True if it was handled.

    Committing it here instead would guess at intent -- a scratch file, a
    build output and the actual change all look alike from outside -- and the
    implementor is the one that knows which is which. Its checkout is kept, so
    the next run finds the files where it left them.
    """
    tid = task["id"]
    tried = int(task.get("commit_attempts") or 0) + 1
    task_store.update(tid, commit_attempts=tried)
    listing = "\n".join(f"  {f}" for f in files[:30])
    more = f"\n  …and {len(files) - 30} more" if len(files) > 30 else ""
    if tried > MAX_COMMIT_ATTEMPTS:
        app.client.chat_postMessage(
            channel=channel, thread_ts=thread_ts,
            text=f":warning: *Still uncommitted after {tried} runs* — nothing "
                 f"was reviewed. Leaving it for you:\n```\n{listing}{more}\n```")
        task_state(tid, tasks.AWAITING_APPROVAL,
                   f"left {len(files)} change(s) uncommitted after {tried} runs")
        return True
    app.client.chat_postMessage(
        channel=channel, thread_ts=thread_ts,
        text=f":arrows_counterclockwise: *Uncommitted work — sending it back* "
             f"({len(files)} file{'s' if len(files) != 1 else ''}). Review and "
             f"landing read the branch, and these are not on it.")
    task_store.update(tid, goal=(task.get("goal", "") + "\n\n" + (
        "Your last run left changes uncommitted in this task's checkout. Review "
        "and landing only see what is committed on the branch, so as it stands "
        "none of it can be reviewed or merged. Commit what belongs to the task, "
        "and remove or ignore anything that does not (scratch files, build "
        "output). Uncommitted:\n\n" + listing + more)), checkpoint=None)
    task_state(tid, tasks.QUEUED, f"left work uncommitted; sent back (run {tried})")
    return True


def file_followups(task: dict, followups: list[str],
                   duplicates: list | None = None,
                   held: list | None = None,
                   fates: dict | None = None) -> list[str]:
    """File a passing review's non-blocking findings as proposals.

    A review that passes the work completes it silently, and that rule is what
    lets the board reach empty: the most common thing a reviewer says is that
    it could not run the test suite, and stopping to ask about each of those
    would make "what needs me?" permanently full and therefore ignored.

    But silence must not also be how a real bug is lost. A reviewer that
    noticed something on the way past had nowhere to put it: on a completed
    task the finding is never read again. `proposed` is already the answer to
    "worth a decision, not worth interrupting for" -- it reaches the same view,
    and a dismiss is one click. So each followup becomes one.

    Capped like any other unattended pass. A review that finds ten things has
    not prioritised either, and every proposal costs a decision.

    What a cap refuses -- the project's standing limit on open proposals, or
    the per-pass one -- is handed back in `held` rather than only logged: it
    is not filed, and is not re-filed when room opens (the cap exists to limit
    decisions), but it is said in the thread and the digest, so a full board
    is not how it disappears. `fates` maps each finding to what became of it
    ("filed", "duplicate", "held" or "unfileable"), so whoever reports on the
    batch can put each under a heading that is true of it.
    """
    proj = task.get("project") or ""
    # Not the parent's scope verbatim: it carries the worktree that turn ran
    # in, which was released when the turn ended.
    scope = project_store.scope_for(proj) or {
        k: v for k, v in (task.get("scope") or {}).items() if k != "worktree"}
    filed = []
    limit = scoping.limit_for(propose=True)
    for finding in followups[:limit]:
        goal = (f"A review of {task['id']} ({task.get('title') or 'untitled'}) "
                f"found this alongside that task, rather than in it:\n\n"
                f"{finding}\n\n"
                "Check it is still true before changing anything -- the review "
                "read the tree as it was then, and main has moved since. If it "
                "is not, say so and stop.\n\n"
                # Its worktree is cut from the base (worktrees.create); this
                # keeps the run from rebuilding on the reviewed branch by hand,
                # which stacked_refusal would then refuse to land.
                f"Work from the base branch, not from {task['id']}'s branch: "
                "that task's change is not yet landed and is not this task's "
                "to carry. If this fix needs it, run `silkworm wait-for "
                f"{task['id']}` and stop without committing: this task then "
                "waits for that work to land and starts again from the base.")
        # Counted per finding rather than once for the batch: a review is the
        # other unattended producer of proposals, so it is held to the same
        # standing limit as the nightly pass -- otherwise a board too deep for
        # the ideator to touch keeps filling through this door instead, and
        # the panel reports it paused while it grows. Live, so the batch stops
        # at the limit rather than filing all five past it.
        open_now = (scoping.open_proposals(task_store.by_project(proj))
                    if proj else 0)
        err = scoping.validate(goal, propose=True, slug=proj, open_now=open_now)
        if err:
            log.warning("not filing a review followup on %s: %s", task["id"], err)
            # Held only when the standing limit is the reason: a goal too
            # long to file is refused on a full board too, and is not held.
            capped = err == scoping.backlog_refusal(proj, open_now)
            if held is not None and capped:
                held.append(finding)
            if fates is not None:
                fates[finding] = "held" if capped else "unfileable"
            continue
        # The same refusal the nightly pass gets, and recorded the same way:
        # a review is the other unattended producer of proposals, and a
        # follow-up repeating open or unmerged work costs a decision for
        # nothing. Said back to the caller, so the verdict shows what matched.
        title = f"From review: {finding[:52]}"
        # Not against the task under review, or the job it belongs to: a
        # follow-up is found next to that work and shares its words, and is
        # by definition not part of it.
        dup = (dedup.duplicate(goal, task_store.by_project(proj), unmerged_survey,
                               title=title,
                               exclude={task["id"], task.get("root") or task["id"]})
               if proj else "")
        if dup:
            log.info("not filing a review followup on %s: %s", task["id"], dup)
            if duplicates is not None:
                duplicates.append(dup)
            if fates is not None:
                fates[finding] = "duplicate"
            continue
        try:
            child = task_store.create(
                goal, title=title, role="implementor",
                project=proj, state=tasks.PROPOSED, driver="queue",
                # Filed work: whoever picks it up starts fresh, so it gets its
                # own checkout rather than whatever tree you are mid-edit in.
                isolate=True,
                source="review", source_ref=task["id"],
                root=task.get("root") or task["id"], scope=scope)
        except ValueError:
            log.exception("could not file a review followup on %s", task["id"])
            if fates is not None:
                fates[finding] = "unfileable"
            continue
        filed.append(child["id"])
        if fates is not None:
            fates[finding] = "filed"
    # Past the per-pass limit: never tried, and just as much held by a cap.
    if held is not None:
        held.extend(followups[limit:])
    if fates is not None:
        fates.update((f, "held") for f in followups[limit:])
    return filed


def review_addendum(findings: list) -> str:
    """What a task sent back for its review's findings is told."""
    return ("A review flagged this. Address the findings, then say what changed.\n\n"
            + "\n".join(f"- {f}" for f in findings))


def send_back(tid: str, addendum: str, why: str, by_user: bool = False,
              expect: str = "", expect_round: str = "", **fields) -> dict:
    """Requeue a task with `addendum` appended to its goal. The one way work
    is sent back for another pass -- by the dashboard, or by the gates below.

    Raises tasks.InvalidTransition, having changed nothing, if the task is
    somewhere it cannot be requeued from (closed while its review ran, say).
    The goal and the move are one write, so the runner can never claim the
    task between them and run it without the addendum.

    `by_user` is a person's send-back, and a person may not send back a task
    that is running: raises tasks.NotEditable. `running -> queued` is legal --
    it is how the runner sends back its own work when the tests fail, and that
    must keep working -- so the lifecycle alone let the dashboard requeue
    tsk_3172171f8b a minute after the runner claimed it. The run in flight
    never read the notes, and its end then raced the requeued copy.

    `expect` refuses (tasks.InvalidTransition) unless the task is still in
    that state under the store's lock -- for a click decided on what the task
    was a moment ago -- and `expect_round` unless it is still the same wait
    there (tasks.parked_round).
    """
    task = task_store.get(tid) or {}
    # Running is refused by the move itself, under the store's lock: asked
    # here first, the runner could claim the task between the asking and the
    # moving. can() would not catch it -- running -> queued is legal.
    if not tasks.can(task.get("state", ""), tasks.QUEUED):
        raise tasks.InvalidTransition(f"{task.get('state')} -> {tasks.QUEUED}")
    # Clear the previous cycle's review and verdict. Both the review gate and
    # verification are guarded by `not blocked_on`, so leaving the old
    # reviewer's id there made a reworked task skip both and go straight to
    # done -- unproven and unreviewed, the exact opposite of sending it back.
    # And no checkpoint: resuming would say "carry on" and the addendum would
    # never be read.
    return task_store.transition(
        tid, tasks.QUEUED, why,
        refuse_running=tasks.RUNNING_REFUSAL if by_user else "",
        expect=expect, expect_round=expect_round,
        # And no step left for you: that was the last run's, and a rerun that
        # never gets to the end -- held at the gate, failed -- would otherwise
        # still offer it, and Release or Done would close unreworked work.
        fields=dict(goal=f"{task.get('goal', '')}\n\n{addendum}",
                    driver="queue", blocked_on=[], verified=None,
                    checkpoint=None, needs_user=None, **fields))


#: How many times each kind of mechanical trouble is sent back on its own,
#: on a project that takes unsupervised work, before it costs a person a look.
#: Forty percent of reviews flagged their work, and every one of those -- and
#: every landing that conflicted because overlapping work merged first -- went
#: straight to the board, mostly with a fix the implementor could make itself.
#: Once each: a second flag, or a second conflict, is not mechanical any more.
MAX_REVIEW_REWORKS = 1
MAX_CONFLICT_REWORKS = 1
#: The landing refusals that mean "the base moved under this branch", which
#: the implementor can fix by catching up. The rest (no test command, a base
#: that cannot be read, a failed push...) are not its to fix.
CONFLICT_STAGES = ("rebase", "tests-after-rebase")


def _unsupervised(task: dict) -> bool:
    """A project that takes unsupervised work, and a task still waiting on the
    verdict in hand. Anything else -- one already rerun, failed or closed
    since -- routes as it always did rather than being requeued by a review
    that arrived late."""
    return (task.get("state") == tasks.BLOCKED and
            projects.unready(project_store.get(task.get("project") or "")) == "")


def rework_flagged_review(parent: dict, verdict: dict, channel: str,
                          thread_ts: str) -> bool:
    """Send flagged work back once on its own. True if it was sent back."""
    tried = int(parent.get("review_reworks") or 0)
    if (verdict.get("ok") or not verdict.get("findings")
            or not _unsupervised(parent) or tried >= MAX_REVIEW_REWORKS):
        return False
    try:
        send_back(parent["id"], review_addendum(verdict["findings"]),
                  "review flagged it; sent back automatically",
                  review_reworks=tried + 1,
                  reworked_findings=list(parent.get("reworked_findings") or [])
                  + list(verdict["findings"]))
    except tasks.InvalidTransition:
        return False
    tell_thread(f"{channel}:{thread_ts}",
                ":arrows_counterclockwise: *Sent back automatically* to address the "
                "review's findings — a second flag will come to you.")
    return True


def conflict_addendum(task: dict, outcome: dict, branch: str, why: str) -> str:
    """What work sent back to catch up with its base is told: where the base
    is, which files clashed, git's own words, and what to do about it."""
    stage = outcome.get("stage")
    base = outcome.get("base") or task_base(task) or "the base branch"
    onto = outcome.get("onto") or ""
    at = f" (at `{onto[:12]}` when the landing tried)" if onto else ""
    what = ("rebasing it onto the current base conflicts" if stage == "rebase"
            else "its tests fail once it is rebased onto the current base")
    files = outcome.get("conflicts") or []
    clash = ("Files that conflicted where the rebase stopped (later commits may "
             "conflict too):\n" + "\n".join(f"  {f}" for f in files[:30]) + "\n\n"
             if files else "")
    return (
        f"This work {why}, but it could not land: {what}. Overlapping work "
        f"merged after this branch started.\n\n{clash}"
        f"```\n{(outcome.get('detail') or '')[-1500:]}\n```\n\n"
        f"Bring `{branch}` up to date: rebase it onto `{base}`{at} -- "
        f"`git rebase {base}` in your checkout -- and resolve the conflicts or "
        f"failures that causes while keeping what this task set out to do. Take "
        f"the base's side wherever it has since replaced something this branch "
        f"also changed, and re-apply this task's change on top. Then run the "
        f"full test suite and commit the result on the branch. Do not merge "
        f"into, reset or push `{base}`: Silkworm lands it after verification "
        f"and review.")


def rework_conflict(task_id: str, outcome: dict, channel: str,
                    thread_ts: str) -> bool:
    """Send a branch that could not catch up with its base back once to do so.
    True if it was sent back."""
    task = task_store.get(task_id) or {}
    tried = int(task.get("conflict_reworks") or 0)
    stage = outcome.get("stage")
    if (stage not in CONFLICT_STAGES or not task or not _unsupervised(task)
            or tried >= MAX_CONFLICT_REWORKS):
        return False
    branch = outcome.get("branch") or branches.name_for(task)
    addendum = conflict_addendum(task, outcome, branch, "passed review")
    try:
        send_back(task_id, addendum, f"landing refused ({stage}); sent back "
                  "automatically to catch up with the base",
                  conflict_reworks=tried + 1)
    except tasks.InvalidTransition:
        return False
    tell_thread(f"{channel}:{thread_ts}",
                f":arrows_counterclockwise: *Sent back automatically* to bring its "
                f"branch up to date with the base ({stage}) — a second conflict "
                f"will come to you.")
    return True


def rework_finished(task_id: str, outcome: dict, channel: str = "",
                    thread_ts: str = "") -> str:
    """Hand a finished task's branch that could not catch up with its base to
    a new implementor task that will. Returns the new task's id, or "".

    Approve and Land act on work that is already closed: Approve closes the
    task before its landing starts, and Land is only offered on `done` or
    `cancelled` work. Those states are terminal -- the sweepers, compaction,
    branch pruning and the digest all rely on that -- so the task itself
    cannot be requeued the way rework_conflict requeues one still waiting on
    its review. Landing first and closing after would cover Approve, but not
    Land, which is where the stranded backlog actually sits; one path for both
    beats two.

    So the work moves instead. The branch is renamed to the new task's own
    `silkworm/<id>` -- the same commits and reflog, not a fresh branch off the
    base -- because that is the one branch the git guard lets an implementor
    move, and the name execute_task reattaches on its first run. The old task
    records who took its branch over, and its row leaves the unmerged survey:
    the work is the new task's now, and listed twice it would be offered for
    landing twice.

    Bounded by the same counter as rework_conflict, carried onto the new task:
    once on its own, and a second refusal parks the new task for a person
    through the ordinary review path. Only on projects that take unsupervised
    work -- anywhere else the queue would hold the new task at its gate.
    """
    task = task_store.get(task_id) or {}
    tried = int(task.get("conflict_reworks") or 0)
    if (outcome.get("stage") not in CONFLICT_STAGES
            or task.get("state") not in tasks.TERMINAL
            or ((task.get("result") or {}).get("landing") or {}).get("reworked_by")
            or projects.unready(project_store.get(task.get("project") or "")) != ""
            or tried >= MAX_CONFLICT_REWORKS):
        return ""
    repo = branches.repo_for(task)
    old = outcome.get("branch") or branches.name_for(task)
    if not repo or not old:
        return ""
    sid = tasks.new_id()
    new = worktrees.BRANCH_PREFIX + sid

    def git(*args):
        return subprocess.run(["git", *args], cwd=str(repo), capture_output=True,
                              text=True, timeout=60)
    scope = {k: v for k, v in (task.get("scope") or {}).items() if k != "worktree"}
    try:
        with repo_guard(str(repo)):
            # Held by a checkout (an implementor's, kept because it was left
            # dirty): renaming under it would move that checkout's branch too.
            held = git("worktree", "list", "--porcelain").stdout.splitlines()
            if f"branch refs/heads/{old}" in held:
                log.info("not reworking %s: %s is checked out somewhere", task_id, old)
                return ""
            # Said before the branch moves, so no moment exists in which the
            # work is on the new name while the old record still offers it:
            # a remote copy under the old name would put it back in the survey,
            # and Land there would restore it and hand it on a second time.
            record_landing(task, {**outcome, "branch": old, "reworked_by": sid})
            r = git("branch", "-m", old, new)
            if r.returncode != 0:
                log.warning("not reworking %s: could not take over %s: %s",
                            task_id, old, (r.stderr or "").strip()[-200:])
                record_landing(task, outcome)
                return ""
            try:
                task_store.create(
                    f"{task.get('goal', '')}\n\n" + conflict_addendum(
                        task, outcome, new, "was approved"),
                    id=sid, title=f"Catch up: {(task.get('title') or task_id)[:48]}",
                    role="implementor", project=task.get("project") or "",
                    state=tasks.QUEUED, driver="queue", isolate=True,
                    source="rework", source_ref=task_id,
                    root=task.get("root") or task_id, thread=task.get("thread") or "",
                    scope=scope, branch=new, conflict_reworks=tried + 1,
                    review_reworks=int(task.get("review_reworks") or 0),
                    reworked_findings=list(task.get("reworked_findings") or []))
            except Exception:
                log.exception("could not file the rework of %s", task_id)
                git("branch", "-m", new, old)
                record_landing(task, outcome)
                return ""
    except Exception:
        log.exception("reworking %s failed", task_id)
        return ""
    tell_thread(f"{channel}:{thread_ts}" if channel else task.get("thread", ""),
                f":arrows_counterclockwise: *Sent back automatically* as `{sid}`, "
                f"which takes over the branch (now `{new}`) to bring it up to date "
                f"with the base ({outcome.get('stage')}) — a second conflict will "
                f"come to you.")
    return sid


def stale_review(review: dict, parent: dict | None) -> str:
    """Why a finished review's verdict no longer applies to its parent, or "".

    Only a parent that has moved on to another pass: sent back to the queue,
    running again, or blocked again on that pass's own review or base hold.
    Every other state a review legitimately resolves from is
    left alone -- blocked on it, parked for approval, or ended while it ran
    (that case was always resolve_review's to cope with). From queued or
    running the moves it would make are refused anyway, and logged as an
    executor bug: the warning tsk_b0abaa88af's orphaned review left.
    """
    if not parent:
        return ""
    state = parent.get("state")
    pid = parent.get("id")
    if state in (tasks.QUEUED, tasks.RUNNING):
        return f"{pid} is {state} again"
    if state == tasks.BLOCKED and review.get("id") not in (parent.get("blocked_on") or ()):
        # Sent back and rerun while this review was in the lane: the rerun is
        # blocked on its own, newer review, or held for its base. Applying
        # this verdict would land (or park) the new pass before anyone read
        # it. Only a review that really exists: a waiter whose blocked_on
        # names something else entirely is not this check's to judge.
        if parent.get("held_base"):
            return f"{pid} is held for its base"
        newer = [b for b in (parent.get("blocked_on") or ())
                 if (task_store.get(b) or {}).get("role") == "reviewer"
                 and (task_store.get(b) or {}).get("parent") == pid]
        if newer:
            return f"{pid} is waiting on a newer review ({newer[0]})"
    return ""


def resolve_review(task: dict, role_name: str, text: str,
                   channel: str, thread_ts: str) -> bool:
    """Apply the review gate. Returns True if the task's fate is already settled.

    An implementor does not finish on its own say-so: its output goes to a
    reviewer with fresh context, and the task waits. The reviewer's verdict
    then either completes it silently or puts it in front of the user with
    specific findings — which is the whole point, spending tokens so that only
    flagged work costs attention.

    That leaves a third thing a reviewer says, and it used to have nowhere to
    go: a real problem that is not this task's fault. Routing on `ok` alone
    meant it was written to a completed task and never read. It now gets its
    own destination — `findings` stop the task, `followups` are filed as
    proposals, and `unverified` is recorded and nothing else — so no finding
    depends on the user opening a task that is already done.
    """
    tid = task["id"]
    if roles.needs_review(role_name) and not task.get("blocked_on"):
        # Not the implementor's scope verbatim: it carries the worktree that
        # turn ran in, which was released a few lines ago. What the review
        # needs is the branch the work was left on — which it checks out for
        # itself when its turn starts, since that may be hours from now and
        # holding a directory open across a queue is how the last attempt at
        # this ended up special-casing quota failures.
        scope = {k: v for k, v in (task.get("scope") or {}).items()
                 if k != "worktree"}
        # From the store, not the dict in hand. record_branch wrote the branch
        # moments ago, on the way out of the checkout — the only moment
        # anything knew it — and the record this turn has been carrying since
        # it was claimed predates that. Read the stale one and the prompt names
        # no branch, which is the whole bug wearing a smaller hat.
        branch = (task_store.get(tid) or task).get("branch") or ""
        # Resolved the way execute_task resolves it, including the fallback.
        # Read straight off the scope, a task filed against a project with a
        # base branch but no directory (`!base` on a repo-less project writes
        # exactly that) left this empty while the review still ran in
        # CLAUDE_CWD — so the prompt named the branch and then told it to look
        # in "?", and dropped the two commands worth having.
        here = str(scope.get("cwd") or CLAUDE_CWD)
        where = str(worktrees.path_for(here, tid, "review")) if branch else here
        child = task_store.create(
            roles.review_goal(task, text, cwd=where, branch=branch,
                              base=worktrees.fork_point(
                                  here, branch, task_base(task))
                              if branch else ""),
            role="reviewer", driver="queue",
            # Not isolated in the ordinary sense: a fresh worktree off the base
            # branch would hold none of the work. It gets a checkout of the
            # implementor's own branch instead — see review_branch.
            isolate=False,
            # Without an explicit title it would be the review prompt's first
            # line ("Goal that was given:"), which reads as nonsense in a list.
            title=f"Review: {(task.get('title') or tid)[:46]}",
            source="review", source_ref=tid, parent=tid,
            root=task.get("root") or tid, thread=f"{channel}:{thread_ts}",
            scope=scope)
        task_store.update(tid, blocked_on=[child["id"]])
        task_state(tid, tasks.BLOCKED, f"awaiting review {child['id']}")
        return True

    parent_id = task.get("parent")
    if role_name != "reviewer" or not parent_id:
        return False
    verdict = roles.parse_verdict(text)
    parent = task_store.get(parent_id)
    moved = stale_review(task, parent)
    if moved:
        # Its parent was sent back (or is waiting on a newer review) while
        # this one ran: the verdict is about work that is being redone. Acting
        # on it would land or park a task that is queued or running -- the
        # move is refused, logged as an executor bug, and the review's word
        # is lost anyway -- or worse, mark the rerun reviewed before it has
        # been. The rerun gets its own review.
        log.info("review %s of %s is stale (%s); its verdict is not applied",
                 task["id"], parent_id, moved)
        try:
            app.client.chat_postMessage(
                channel=channel, thread_ts=thread_ts,
                text=f":information_source: _Review of an earlier pass — {moved}; "
                     f"the rerun is reviewed on its own._")
        except Exception:
            log.exception("posting the stale review note failed")
        return False

    # A passing verdict completes the task silently. What it must not do is
    # swallow whatever the reviewer found that it did not consider blocking:
    # those go out as proposals, so they reach the same view by the route
    # built for things worth a decision but not an interruption.
    filed: list[str] = []
    duplicates: list[str] = []
    held: list[str] = []
    fates: dict = {}
    if parent and verdict["ok"] and verdict["followups"]:
        try:
            filed = file_followups(parent, verdict["followups"], duplicates,
                                   held, fates)
        except Exception:
            log.exception("filing review followups for %s failed", parent_id)
            # The ids it filed before raising are lost with its return value,
            # so a "filed" fate here has no id to show: say it as noted
            # rather than under no heading at all.
            fates = {f: v for f, v in fates.items() if v != "filed"}
    verdict = {**verdict, "filed": filed}
    if duplicates:
        verdict["duplicates"] = duplicates
    if held:
        # Dated so the digest can say it within its window; never re-filed.
        verdict["held"] = held
        verdict["held_at"] = time.time()

    note = (":white_check_mark: *Review passed* — " if verdict["ok"]
            else ":mag: *Review flagged this* — ") + (verdict["summary"] or "")
    if verdict["findings"]:
        note += "\n" + "\n".join(f"• {f}" for f in verdict["findings"])
    if verdict["followups"]:
        # One heading per outcome, each listing only what it says happened:
        # a finding the cap held back is not "filed", and one that was filed
        # is not merely "noted".
        if filed:
            said = [f for f in verdict["followups"] if fates.get(f) == "filed"]
            note += "\n_Filed for you to accept or dismiss:_\n" + "\n".join(
                f"• {f} `{i}`" for f, i in zip(said, filed))
            if len(said) != len(filed):     # the same words given twice
                note += "\n" + "  ".join(f"`{i}`" for i in filed[len(said):])
        if duplicates:
            note += "\n_Not filed, already on the board:_\n" + "\n".join(
                f"• {d.rsplit(' — not filed', 1)[0]}" for d in duplicates)
        if held:
            note += ("\n_Not filed, held back by the proposal cap"
                     " (triage the board; these will not be re-filed):_\n"
                     + "\n".join(f"• {f}" for f in held))
        # Nothing filed it -- filing failed, or it would not make a valid goal.
        rest = [f for f in verdict["followups"]
                if fates.get(f) not in ("filed", "duplicate", "held")]
        if rest:
            note += "\n_Also noted, alongside the task:_\n" + "\n".join(
                f"• {f}" for f in rest)
    if verdict["unverified"]:
        note += "\n_The review could not check:_ " + "; ".join(verdict["unverified"])
    # A second flag parks, and the person deciding should see what the first
    # review asked for as well as what is still wrong. Read from its own field,
    # not the previous `result.review`: the rerun's turn rewrites `result`
    # whole, so that is gone by the time the second verdict arrives.
    earlier = list((parent or {}).get("reworked_findings") or [])
    if not verdict["ok"] and earlier:
        verdict["earlier"] = earlier
        note += "\n_Flagged on the earlier pass, and sent back:_\n" + "\n".join(
            f"• {f}" for f in verdict["earlier"])
    try:
        app.client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=note)
    except Exception:
        log.exception("posting the review verdict failed")
    if parent:
        task_store.update(parent_id, result={**(parent.get("result") or {}),
                                             "review": verdict})
        stranded = ""
        # A project gated on GitHub CI waits up to ci.DEADLINE_S for it, and
        # this is the review lane: holding it that long would hold every
        # project's reviews. So that landing runs on its own thread, started
        # once the task is closed -- the way Approve's does, refusals and the
        # hand-on of a conflict included (start_landing, rework_finished).
        land_later = verdict["ok"] and bool(ci.parse(
            (project_store.get((parent or {}).get("project") or "") or {}).get("ci_gate")))
        # Work that lands only on your word is not landed by a review passing:
        # tsk_eee9de228f, live order-placement code, did exactly that a second
        # before it parked asking you to approve the landing. It waits in
        # awaiting_approval instead, where Approve lands it.
        owner = roles.awaits_owner(task_store.get(parent_id) or parent) \
            if verdict["ok"] else ""
        # Work whose branch changes live configuration or live order code
        # (live_gate) is refused by the landing gate itself. Asked here only
        # to keep such a landing off the CI thread, so it runs below, where
        # its refusal parks the task: decided by the landing's own outcome,
        # not this answer, which a branch the landing restores from origin
        # can make wrong.
        if verdict["ok"] and not owner and live_gate(task_store.get(parent_id) or parent):
            land_later = False
        if owner:
            land_later = False
            # Through the landing gate, which refuses it (merge.OWNER_APPROVAL)
            # and writes that refusal on the record, so the board says why.
            land_and_record(parent_id, channel, thread_ts)
            stranded = "review passed; it lands only when you Approve it"
        if verdict["ok"]:
            if not land_later and not owner:     # if it is, it starts below
                # Land before completing: if the landing refuses, that is worth
                # knowing in the same breath as the verdict rather than later.
                outcome = land_and_record(parent_id, channel, thread_ts)
                if outcome.get("stage") == merge.OWNER_APPROVAL:
                    owner = str(outcome.get("detail") or "").split("; it lands when", 1)[0] \
                        or "it lands only on your approval"
                    stranded = "review passed; it lands only when you Approve it"
                elif merge.needs_a_person(outcome):
                    # Reviewed, proven, and still not on the base. Nobody has
                    # looked at why, and `done` would say there is nothing to
                    # look at -- which is how the same gap got implemented twice
                    # on two different nights, each time at the price of a
                    # session and a reviewer.
                    #
                    # A parent the user closed while its review was still running
                    # cannot be parked -- `done` is terminal, and task_state
                    # swallows the refusal rather than costing the reviewer its
                    # reply. The record still carries the refusal, which is what
                    # the board reads, so it does not become silent again.
                    stranded = f"review passed but the landing refused " \
                               f"({outcome.get('stage')})"
                # A conflict with work that merged first is the implementor's to
                # fix, once, before it is anybody else's.
                if stranded and rework_conflict(parent_id, outcome, channel, thread_ts):
                    return False
        elif rework_flagged_review(task_store.get(parent_id) or parent, verdict,
                                   channel, thread_ts):
            return False
        if stranded:
            task_state(parent_id, tasks.AWAITING_APPROVAL, stranded[:160])
            if owner and (task_store.get(parent_id) or {}).get("state") == tasks.AWAITING_APPROVAL:
                tell_thread(f"{channel}:{thread_ts}",
                            f":lock: *Not landed:* {owner}. It waits in Needs you; "
                            f"Approve lands it.")
        elif verdict["ok"]:
            # Reviewed and landed, and still possibly not finished: a run that
            # left you the release waits for it rather than reading as done.
            # Read off the record: the run that asked was hours ago.
            ending, why = tasks.ending(task_store.get(parent_id))
            task_state(parent_id, ending, why or verdict["summary"][:160])
            parked = task_store.get(parent_id) or {}
            # Only if it did park there: a parent closed while its review ran
            # stays closed (task_state swallows the refusal), and the thread
            # must not be told it is waiting.
            if ending == tasks.NEEDS_INPUT and parked.get("state") == tasks.NEEDS_INPUT:
                tell_thread(f"{channel}:{thread_ts}",
                            roles.over_to_you(parked.get("needs_user")))
            if land_later:
                start_landing(parent_id)
        else:
            task_state(parent_id, tasks.AWAITING_APPROVAL, verdict["summary"][:160])
    return False


def landing_enabled(task: dict) -> bool:
    """Has this task's project asked Silkworm to merge on its behalf?

    Kept apart from the rest of the gate because it is the one refusal that is
    not a problem: a project that never opted in was always going to end with a
    branch, and saying so on every task would make the marker meaningless.
    """
    return bool((project_store.get(task.get("project") or "") or {}).get("auto_merge"))


def unreviewed_role(task: dict) -> str:
    """Why this task's branch may never land, or "" if its role allows it.

    Only a role that goes through review has work a landing was built for. A
    researcher runs unattended in its own worktree with write access -- trader
    research writes caches and runs backtests -- and its prompt says to change
    nothing that needs merging, but a prompt is not a gate: if it commits, the
    branch survives it and shows up as stranded work, and Land or Approve would
    merge it with no reviewer having read a line. The same holds for an
    `assistant` task. Asked of the role, which nothing rewrites after a run.
    """
    role = task.get("role") or "assistant"
    if roles.needs_review(role):
        return ""
    a = "an" if role[:1] in "aeiou" else "a"
    return (f"{a} {role} task is never reviewed, so its branch cannot be "
            "landed: Drop it, or refile the change as an implementor task so "
            "it is reviewed first")


def reverify_on_land(task: dict) -> bool:
    """Whether a Land may re-verify work whose verdict reads `False`.

    Only finished work that never gave up: a task parked after failing its
    tests MAX_VERIFY_ATTEMPTS times is past that count, and approving it means
    "stop trying", not "merge it".
    """
    return (task.get("state") == tasks.DONE
            and int(task.get("verify_attempts") or 0) <= MAX_VERIFY_ATTEMPTS)


def land_if_ready(task: dict, approved: bool = False) -> dict:
    """Land a task's branch if the project allows it and the work earned it.

    Everything here is a refusal by default. A project must opt in, must be
    able to prove itself, and the work must already have passed both its own
    tests and an independent review. Anything short of that leaves the branch
    where it is and says why.

    What comes back is a record rather than a sentence. It used to return the
    Slack line directly, which meant the caller could print it and nothing
    else: "not enabled", "never verified" and "the rebase conflicts" were one
    string, so every one of them ended the task as plainly `done`. `eligible`
    separates the two kinds -- False means it was never a candidate, True means
    git was asked and said no, which is the case that needs a person.
    """
    proj = project_store.get(task.get("project") or "") or {}
    scope = task.get("scope") or {}
    cwd = scope.get("cwd")
    # The same answer the unmerged survey uses, which honours the branch the
    # task actually recorded as its checkout closed rather than assuming the
    # convention. Two ways of naming it would be two things to keep in step.
    branch = branches.name_for(task)
    # The project's base now, not the one copied onto the task when it was
    # filed: eleven trader tasks were refused landing on a research branch
    # their project had stopped naming days before.
    base = task_base(task)

    def never(stage: str, detail: str = "") -> dict:
        return {"eligible": False, "landed": False, "stage": stage,
                "detail": detail, "branch": branch}

    # `approved` is a person saying "land this" -- Approve, or Land on
    # finished work. Auto-merge is the project saying it on their behalf, so
    # it gates only the landing nobody asked for. Without this split a
    # project with auto-merge off could not merge anything at all: approving
    # closed the task and left the branch, which is how 59 of them piled up.
    # Before anything else, approved or not: a person asking does not make up
    # for the review this role never had. Land and Approve refuse it up front
    # with the same words; this is the gate under both, and under auto-merge.
    unreviewed = unreviewed_role(task)
    if unreviewed:
        return never("unreviewed-role", unreviewed)
    # Work that waits on your word to land is landed by your word alone:
    # auto-merge is the project speaking for you, and here it may not.
    owner = "" if approved else roles.awaits_owner(task)
    if owner:
        return never(merge.OWNER_APPROVAL, f"{owner}; it lands when you Approve it")
    if not landing_enabled(task) and not approved:
        return never("not-enabled", "this project does not land its own work")
    if not (proj.get("test_cmd") or "").strip():
        return never("no-test-command",
                     "this project has no test command, so nothing proved it")
    # This is also what keeps `send_back_for_tests` honest. Work parked in
    # awaiting_approval because its tests failed MAX_VERIFY_ATTEMPTS times is
    # not verified, so approving it -- which means "stop trying", not "merge
    # it" -- cannot reach a merge through here.
    # Failed its tests: never, however it is asked for -- approving parked
    # work means "stop trying", not "merge it". Never tested, because the
    # project had no suite then: a person may ask, since landing runs the
    # suite itself, twice, before and after the merge.
    #
    # One exception to "never": a rerun that closed `done` without being
    # verified at all, carrying the verdict of the pass it replaced (the
    # stale-blocked_on bug rerun_clears now prevents). Nothing proved that
    # work failed -- its own run was never tested -- and a person asking to
    # land it is answered the way untested work is: the landing re-verifies
    # it, since merge.land runs the suite on the branch before it merges and
    # refuses if it fails. Told apart from work that gave up on its tests by
    # the attempt count: giving up is always past MAX_VERIFY_ATTEMPTS.
    if task.get("verified") is False and not (approved and reverify_on_land(task)):
        return never("unverified", "the change was never verified")
    if not approved and not task.get("verified"):
        return never("unverified", "the change was never verified")
    if not cwd:
        return never("no-checkout", "it has no checkout to land from")

    # The task's own worktree was released when its turn ended, so reattach the
    # branch. Rebasing and retesting need somewhere to happen that is not the
    # checkout being merged into.
    # Before looking for a checkout: a task that found its job already done
    # has nothing to land, and saying "could not check out" about it reads
    # as git refusing work that needs a person.
    empty = branches.nothing_to_land(
        cwd, branch, worktrees.base_ref(cwd, fetch=False,
                                        prefer=base, fallback=""))
    if empty:
        return never("nothing-to-land", empty)
    # Work that survives only on a remote copy -- the local ref reset to the
    # base or deleted -- is counted above, so it must also be what lands: the
    # checkout below takes the local branch.
    stuck = branches.restore_from_remote(
        cwd, branch, worktrees.base_ref(cwd, fetch=False,
                                        prefer=base, fallback=""))
    if stuck:
        return {"eligible": True, "landed": False, "stage": "restore",
                "branch": branch, "detail": stuck}
    # Before any checkout or suite run: what else this branch would land.
    onto = worktrees.base_ref(cwd, fetch=False, prefer=base, fallback="")
    stacked, carried, carried_state = (stacked_check(task, cwd, onto) if onto
                                       else ("", "", ""))
    if stacked and carried and carried_state in IN_FLIGHT:
        # Refused only for carrying work that is still on its way: held, with
        # the approval it came with, and landed by itself once that work has
        # (release_held_stacked) -- rebased onto the base, where the carried
        # commits then already are. On 2026-12-12 three approvals failed here
        # outright while the task they carried was simply still queued.
        task_store.update(task["id"], held_stacked={
            "on": carried, "approved": bool(approved), "at": time.time()})
        return {"eligible": True, "landed": False, "stage": merge.STACKED_HELD,
                "branch": branch,
                "detail": (f"{branch} carries work of {carried}, which is "
                           f"{carried_state}; this lands by itself, rebased onto "
                           f"the base, once {carried} lands"
                           + (" -- your approval is kept" if approved else ""))}
    if stacked:
        return {"eligible": True, "landed": False, "stage": merge.STACKED,
                "branch": branch, "detail": stacked}
    # The branch's own files, whatever its goal says: a change to live
    # configuration or live order code (operator_role.LIVE_CONFIG) lands on
    # your word alone. Asked here, once the branch is known to be local and
    # to hold work -- a missing one would fail closed and read as live.
    # Monitor-filed crash fixes are queued implementors on trader, where
    # auto-merge is on; their goal asks them to stop at live order code, but
    # a prompt is not a gate.
    live = "" if approved else live_gate(task)
    if live:
        return never(merge.OWNER_APPROVAL, f"{live}; it lands when you Approve it")

    here = worktrees.attach(cwd, task["id"], branch)
    if not here:
        # Git checks a branch out once, and the commonest holder is this
        # task's own checkout, kept because a build left regenerated files in
        # it: all seven Cadence landings refused on exactly that. Holding only
        # generated files, it is released and the landing goes on; holding
        # real changes, the refusal says where and what.
        freed, why = worktrees.free_branch(cwd, branch, task["id"])
        if freed:
            here = worktrees.attach(cwd, task["id"], branch)
        if not here:
            return {"eligible": True, "landed": False, "stage": "attach",
                    "branch": branch,
                    "detail": why or f"could not check out {branch}"}

    def run_tests(where):
        # One run of a project's suite at a time, and a launch failure -- the
        # simulator, not the code -- gets one more go before it refuses and
        # rolls the landing back. Taken inside repo_guard below; see
        # verify.project_lock for why that order cannot deadlock.
        return verify.run(proj["test_cmd"], where, project=task.get("project"),
                          retry_launch=True)

    def on_merge(base_name, before, switched_from=""):
        # What clear_interrupted_landings needs if a restart lands between the
        # fast-forward and the outcome being recorded. Raising here refuses the
        # merge, which is the point: unrecorded, that window reads as "nothing
        # was merged".
        record_landing(task, {"eligible": True, "landed": False,
                              "stage": LANDING_UNDERWAY, "branch": branch,
                              "detail": "merging", "checkpointed": True,
                              "base": base_name, "base_before": before,
                              **({"switched_from": switched_from}
                                 if switched_from else {})})

    gate = ci_gate_for(task, proj, cwd)
    try:
        # One landing per checkout at a time, for its whole length -- the CI
        # wait included, during which repo_guard itself is let go -- and then
        # the guard a turn takes, since landing touches the shared checkout.
        with landing_serial(cwd):
            with repo_guard(cwd):
                result = merge.land(here, cwd, branch, base,
                                    run_tests, publish=bool(proj.get("publish")),
                                    on_merge=on_merge,
                                    generated=list(proj.get("generated") or []),
                                    ci_gate=gate,
                                    switch=lambda: checkout_in_use(cwd),
                                    hold=lambda: switched_checkout(cwd))
    finally:
        worktrees.release(here)
    result = {**result, "eligible": True, "branch": branch}
    # Outside repo_guard and the checkout: asking the base runs the suite
    # again, on a checkout of its own.
    if result.get("stage") in ("tests-after-rebase", "tests-after-merge"):
        result = hold_landing_for_base(task, result, approved) or result
    elif result.get("stage") == merge.CHECKOUT_FAILING:
        result = hold_landing_for_checkout(task, result, approved)
    elif result.get("landed") and (project_store.get(task.get("project") or "")
                                   or {}).get("checkout_failing"):
        # The suite just passed in that very checkout, so whatever made it
        # fail there is gone. Only unmarked here: the beat sends on what was
        # held (probe_failing_checkouts, as stranded), under the one key that
        # keeps two releases of the same tasks from running at once.
        basered.clear_checkout(project_store, task_store, task["project"],
                               f"a landing passed its suite there at "
                               f"{str(result.get('head') or '')[:8]}")
    return result


#: One landing at a time per checkout. repo_guard alone used to do this, and
#: still does for everything but a CI wait, which lets repo_guard go so the
#: project's threads can use their checkout for the forty minutes it takes.
#: Without this a second landing would slip in then, merge first, and leave
#: the first refused as base-moved after all that waiting. Always taken before
#: repo_guard and never wanted by a turn, so it cannot form a cycle.
_landing_serial: dict = {}
_landing_serial_guard = threading.Lock()


@contextlib.contextmanager
def landing_serial(cwd):
    try:
        key = str(Path(cwd).resolve())
    except Exception:
        key = str(cwd)
    with _landing_serial_guard:
        lock = _landing_serial.setdefault(key, threading.Lock())
    with lock:
        yield


def ci_gate_for(task: dict, proj: dict, cwd):
    """The landing's ci.Gate if its project gates on GitHub CI, else None.

    It pushes the rebased commit as the task's own `silkworm/<id>`, waits for
    the project's required workflows, and while it waits steps out of the
    checkout's repo_guard (taken by land_if_ready) and records the landing as
    waiting for CI, so the board says so rather than "landing…".
    """
    want = ci.parse(proj.get("ci_gate"))
    if not want:
        return None

    @contextlib.contextmanager
    def outside():
        lock = _repo_lock(cwd)
        if lock is None:
            yield
            return
        lock.release()
        try:
            yield
        finally:
            lock.acquire()

    def on_wait(commit, names):
        record_landing(task, {"eligible": True, "landed": False,
                              "stage": ci.WAITING, "branch": name,
                              "checkpointed": True,
                              "ci_pushed": name,
                              "detail": f"{commit[:8]} pushed as {name}; "
                                        f"waiting for {', '.join(names)}"})

    # The task's own branch name, the way the survey names it: silkworm/<id>,
    # or the name it took over in a rework. ci.Gate refuses anything else.
    name = branches.name_for(task)
    gate = ci.Gate(want, name, on_wait=on_wait, outside=outside)
    # A copy an earlier attempt left on origin (a timeout keeps it) is this
    # gate's to clean up too, however this attempt ends -- a refusal before
    # the gate is reached included.
    prior = (((task.get("result") or {}).get("landing")) or {}).get("ci_pushed")
    if prior == name:
        gate.pushed = name
    return gate


def record_landing(task: dict, outcome: dict) -> None:
    """Write what the landing did onto the record, so it outlives the message.

    A Slack line scrolls away within the hour. Until this existed the only
    durable trace was `result.landed`, written on success alone, so a refusal
    left the record identical to a clean merge -- which is how five branches
    carrying eleven commits sat behind tasks that read as finished.
    """
    if not outcome.get("eligible") and outcome.get("stage") == "not-enabled":
        return                        # landing was never this project's model
    # Re-read rather than trust the caller's copy: a landing runs for minutes,
    # and merging its outcome into a dict fetched before it started would drop
    # anything written in between -- the review verdict, most of all.
    current = task_store.get(task["id"]) or task
    keep = ("eligible", "landed", "stage", "detail", "branch", "head", "base", "before",
            "checkpointed", "base_before", "conflicts", "onto", "reworked_by",
            "ci", "ci_pushed", "retryable", "switched_from", "returned")
    # Dated, so "what landed yesterday" is answerable from the record alone:
    # `updated` moves on any later write and cannot say.
    landing = {**{k: outcome[k] for k in keep if k in outcome}, "at": time.time()}
    # Which branch a CI gate left on origin is known only to the attempt that
    # pushed it. Carried over an outcome that does not say -- the "landing
    # under way" marker, a refusal before the gate -- so Drop and the next
    # landing can still remove it; an outcome that says "" has removed it.
    before = ((current.get("result") or {}).get("landing")) or {}
    if "ci_pushed" not in outcome and before.get("ci_pushed"):
        landing["ci_pushed"] = before["ci_pushed"]
    result = {**(current.get("result") or {}), "landing": landing}
    if outcome.get("landed"):
        result["landed"] = outcome.get("head")
    task_store.update(task["id"], result=result)


def land_and_record(task_id: str, channel: str = "", thread_ts: str = "",
                    approved: bool = False) -> dict:
    """Attempt a landing, record the outcome, and narrate it. Never raises."""
    task = task_store.get(task_id) or {"id": task_id}
    branch = branches.name_for(task)
    try:
        outcome = land_if_ready(task, approved=approved)
    except Exception:
        log.exception("landing %s failed", task_id)
        outcome = {"eligible": True, "landed": False, "stage": "errored",
                   "branch": branch, "detail": "the landing itself errored; "
                                               "see the bot log"}
    if outcome.get("landed") and task.get("verified") is not True:
        # Landed means the suite passed on the branch before the merge and
        # on the base after it: verified, whatever the record said before.
        try:
            task_store.update(task_id, verified=True)
        except Exception:
            log.exception("could not mark %s verified after landing it", task_id)
    try:
        record_landing(task, outcome)
    except Exception:
        log.exception("recording the landing of %s failed", task_id)
    if outcome.get("landed"):
        # Landings held for carrying this task's work can go now -- after the
        # record says it landed, which is what release_held_stacked reads.
        try:
            release_held_stacked(task_id)
        except Exception:
            log.exception("releasing landings held on %s failed", task_id)
    # The phone hears how it went, Slack thread or not. Queued; never raises.
    PUSH.event(push.landing_message(task_store.get(task_id) or task, outcome))
    if channel and outcome.get("stage") != "not-enabled":
        text = merge.summary(outcome, branch)
        # "Landed on main" reads as *this is now true*. When the repo being landed
        # into is the one this process is running from, it is not: nothing restarts
        # the bot, so the commit is on disk and the old code is still serving. Say
        # so here, where the claim is made, rather than leaving it to be discovered.
        if outcome.get("landed") and _is_own_checkout((task.get("scope") or {}).get("cwd")):
            text += "\n:warning: _This is Silkworm's own checkout — the running bot is still on `" \
                    f"{REVISION['sha'][:8] or 'unknown'}`. Run `silkworm deploy` to pick it up._"
        try:
            app.client.chat_postMessage(channel=channel, thread_ts=thread_ts,
                                        text=text)
        except Exception:
            log.exception("posting the landing result failed")
    return outcome



def _is_own_checkout(cwd) -> bool:
    """Whether a path is the tree this process was loaded from.

    An empty path is not it. `Path("").resolve()` is the *current* directory,
    which is this checkout whenever the bot runs from its own repo -- so the
    obvious one-liner answers "yes" to having been given nothing.
    """
    if not cwd:
        return False
    try:
        return Path(cwd).resolve() == BASE_DIR
    except (OSError, ValueError):
        return False

#: Landings under way in this process, so a second request for the same task
#: cannot start one beside it. A landing is not idempotent: both attempts would
#: be handed the same `land/<task-id>` checkout by worktrees.attach, and one
#: releasing it while the other rebases inside it destroys the work in flight.
_landing_now: set[str] = set()
_landing_guard = threading.Lock()

#: What a landing interrupted by a restart looks like on the record.
LANDING_UNDERWAY = "in-progress"


def start_landing(task_id: str, approved: bool = False) -> bool:
    """Run a landing off the calling thread, marking it as under way first.

    A landing rebases and runs the project's suite twice; the dashboard gives
    its call fifteen seconds. So the request cannot wait for it -- but nor can
    the record go quiet in the meantime, which is the whole failure being
    fixed, so the in-progress marker goes down before the thread starts.
    """
    task = task_store.get(task_id)
    if not task or not (approved or landing_enabled(task)):
        return False
    with _landing_guard:
        # Two Approve clicks land in two server threads, and both read the
        # task's state before either writes it, so both believe they are the
        # one approving it. Only one may go on to touch git.
        if task_id in _landing_now:
            log.info("a landing for %s is already under way", task_id)
            return False
        _landing_now.add(task_id)
    record_landing(task, {"eligible": True, "landed": False,
                          "stage": LANDING_UNDERWAY,
                          "branch": branches.name_for(task),
                          "detail": "landing under way", "checkpointed": True})

    def run():
        try:
            channel, thread_ts = "", ""
            # Deliberately not task_thread(): a task with nowhere to talk should
            # not get an anchor message posted for it hours after it finished.
            if task.get("thread") and ":" in task["thread"]:
                channel, _, thread_ts = task["thread"].partition(":")
            outcome = land_and_record(task_id, channel, thread_ts, approved=approved)
            # Approve and Land close the task before (or long before) this
            # point, so a conflict cannot send it back; the work moves to a new
            # task instead. See rework_finished.
            if merge.needs_a_person(outcome):
                try:
                    rework_finished(task_id, outcome, channel, thread_ts)
                except Exception:
                    log.exception("could not hand %s's branch on", task_id)
        except Exception:
            # land_and_record guards itself, so this is the thread dying before
            # it gets there. Leaving the marker would say "landing…" for ever.
            log.exception("the landing thread for %s died", task_id)
            try:
                record_landing(task_store.get(task_id) or task,
                               {"eligible": True, "landed": False,
                                "stage": "errored", "branch": branches.name_for(task),
                                "detail": "the landing thread died; see the bot log"})
            except Exception:
                log.exception("could not record the death of %s's landing", task_id)
        finally:
            with _landing_guard:
                _landing_now.discard(task_id)

    threading.Thread(target=run, daemon=True, name=f"land-{task_id[:12]}").start()
    return True


def _interrupted_landing_detail(task: dict, landing: dict) -> str:
    """Say what a killed landing left behind, as far as can be known.

    "Nothing was merged" is only true up to the fast-forward. `merge.land`
    moves the base *before* its post-merge suite, and resets it only if that
    suite finishes and fails -- so a restart during that run leaves the base
    carrying commits nothing finished proving, with no reset ever coming.

    `merge.land` checkpoints the base's name and commit just before it
    fast-forwards, so the marker says which side of that line the restart
    fell on. Asking git alone cannot: an empty branch is already an ancestor
    of the base, and the checkout may no longer be parked on it.
    """
    prefix = "the bot restarted while it was landing; "
    unsure = (prefix + "the base may already have moved without the tests "
              "after the merge finishing -- check it before trusting it")
    if not landing.get("checkpointed"):
        return unsure                 # written by a bot that did not checkpoint
    before, base = landing.get("base_before"), landing.get("base")
    if not before:
        return prefix + "nothing was merged"   # killed before the fast-forward
    cwd = (task.get("scope") or {}).get("cwd")
    branch = landing.get("branch") or ""
    try:
        now = subprocess.run(["git", "rev-parse", "--verify", "-q",
                              f"refs/heads/{base}"], cwd=cwd, capture_output=True,
                             text=True, timeout=30).stdout.strip()
        def is_ancestor(a, b):
            return subprocess.run(["git", "merge-base", "--is-ancestor", a, b],
                                  cwd=cwd, capture_output=True, text=True,
                                  timeout=30).returncode == 0
        # The branch brought something `before` lacked, and the base has it
        # now. Either half alone is not enough: an empty branch is on any base
        # that moved for some other reason.
        has = (not is_ancestor(branch, before)
               and is_ancestor(branch, f"refs/heads/{base}"))
    except Exception:
        # Startup must not stall on this: a checkout that cannot be asked gets
        # the answer that names both possibilities.
        return unsure
    if now == before:
        # Either the fast-forward never ran, or the post-merge suite failed and
        # put the base back -- both leave nothing merged.
        return prefix + "nothing was merged"
    if now and has:
        return (prefix + f"{branch} was fast-forwarded onto {base} "
                f"(from {before[:8]}), but the tests after the merge were never "
                f"seen to pass -- check {base} before trusting it")
    return unsure


def _switched_note(landing: dict) -> str:
    """What a killed landing that had switched the checkout left it on.

    merge.land puts a checkout it switched back in a `finally`, which a
    restart -- killing the daemon thread without unwinding -- never runs.
    """
    home, base = landing.get("switched_from"), landing.get("base")
    if not home or not base or home == base:
        return ""
    return (f". The checkout was on {home!r} and had been switched to {base!r} "
            f"for this landing, so it may still be on {base!r}: check it out "
            f"again with `git checkout {home}` once nothing is using it")


def clear_interrupted_landings() -> list[str]:
    """Rewrite landings a restart killed, so no row says "landing…" for ever.

    The landing runs on a daemon thread, which a restart ends without
    unwinding. The marker it left is durable and nothing else would ever
    revisit it, so the board would animate a merge that stopped happening days
    ago -- the same lie as silence, only moving. This is the task equivalent of
    `requeue_interrupted`, and like it, it runs before anything else can.
    """
    stale = []
    for tid, rec in task_store.all().items():
        landing = ((rec.get("result") or {}).get("landing")) or {}
        # Waiting for CI is before the fast-forward, so it reads as "nothing
        # was merged" below -- and Land picks the same runs up again.
        if landing.get("stage") not in (LANDING_UNDERWAY, ci.WAITING):
            continue
        try:
            record_landing(rec, {**landing, "stage": "interrupted",
                                 "detail": _interrupted_landing_detail(rec, landing)
                                           + _switched_note(landing)})
            stale.append(tid)
        except Exception:
            log.exception("could not clear the stale landing on %s", tid)
    if stale:
        log.info("cleared %d landing(s) a restart interrupted: %s",
                 len(stale), ", ".join(stale))
    return stale


_email_lock = threading.Lock()


def run_email_ingest() -> dict:
    """One Gmail pass. Off unless both credentials are set.

    Two halves, and they produce different things. Labelled mail is filed into
    the matching project as *facts* -- a booking is not an action item, and
    putting it on the board would mean clicking to dismiss something true.
    Inbox triage, which proposes tasks, is opt-in.
    """
    if not (GMAIL_USER and GMAIL_APP_PASSWORD):
        return {"ok": False, "error": "GMAIL_USER / GMAIL_APP_PASSWORD not set"}
    # Serialised like its harvest twin. The poller and the dashboard's
    # ingest-email action both land here, and two passes sharing one watermark
    # each read it, advance their own copy and write it back -- so the later
    # save drops whatever the other one marked seen, and that mail is proposed
    # a second time. The save itself is atomic; the read-modify-write is not.
    with _email_lock:
        # Non-strict: a watermark, so the worst case is re-reading some mail.
        state = jsonstore.load(EMAIL_STATE_FILE, default={}, strict=False) or {}
        common = dict(host=GMAIL_HOST, user=GMAIL_USER, password=GMAIL_APP_PASSWORD,
                      limit=GMAIL_MAX_PER_RUN, binary=CLAUDE_BIN,
                      model=NAMING_MODEL or "haiku", env=claude_env(),
                      cwd=str(CLAUDE_CWD))
        facts = email_ingest.ingest_facts(
            project_store, state.setdefault("labels", {}), **common)
        triaged = {}
        if GMAIL_TRIAGE:
            triaged = email_ingest.ingest(
                task_store, state, mailbox=GMAIL_MAILBOX, **common)
        jsonstore.save(EMAIL_STATE_FILE, state)
    return {"ok": True, **facts, "triaged": triaged}


_inbound_lock = threading.Lock()


def inbound_model(system: str, prompt: str) -> str:
    """The triage call: no tools (`--tools ""`), no MCP servers, a fixed system
    prompt, the comment as stdin data, run in an empty directory so no
    project's CLAUDE.md is read alongside it."""
    with tempfile.TemporaryDirectory(prefix="sw-inbound-") as cwd:
        proc = subprocess.run(
            [CLAUDE_BIN, "-p", "--model", INBOUND_MODEL, "--output-format", "text",
             "--strict-mcp-config", "--system-prompt", system, "--tools", ""],
            input=prompt, capture_output=True, text=True, timeout=120,
            cwd=cwd, env=claude_env())
    if proc.returncode != 0 and not proc.stdout.strip():
        raise RuntimeError(f"claude exited {proc.returncode}: {proc.stderr.strip()[-200:]}")
    return proc.stdout


def inbound_facts(app: str) -> str:
    """The app's brand facts (`.silkworm/brand.toml [facts]`, phase 1), when
    its repo has them; nothing otherwise."""
    if not app or app == "studio":
        return ""
    cwd = (project_store.scope_for(project_store.slug_for(app)) or {}).get("cwd") or ""
    path = Path(cwd) / ".silkworm" / "brand.toml" if cwd else None
    if not path or not path.is_file():
        return ""
    import tomllib
    facts = (tomllib.loads(path.read_text()).get("facts") or {})
    return "; ".join(f"{k}: {v}" for k, v in facts.items())[:800]


def inbound_file(item: dict, app: str) -> dict:
    """A social bug report onto the app's board as a proposal (cap, dedup and
    the shape rules as every other filing), or counted on the one it repeats."""
    return pubinbound.file_bug(item, app=app, task_store=task_store,
                               project_store=project_store, survey=unmerged_survey)


def run_inbound() -> dict:
    """One pass of publishing's inbound: poll, label, file. Serialised: the
    loop and any later 'poll now' share one store and one set of cursors."""
    with _inbound_lock:
        return pubinbound.run(BASE_DIR, run_model=inbound_model, file=inbound_file,
                              facts_for=inbound_facts)


def _inbound_poller() -> None:
    if not PUBLISHING_INBOUND:
        log.info("publishing inbound off (PUBLISHING_INBOUND)")
        return
    time.sleep(120)     # let the bot settle before reaching outside
    while True:
        try:
            got = run_inbound()
            if got.get("accounts"):
                log.info("inbound: %s", got)
        except Exception:
            log.exception("publishing inbound pass failed")
        time.sleep(pubinbound.POLL_EVERY_S)


def _email_watcher() -> None:
    if not (GMAIL_USER and GMAIL_APP_PASSWORD):
        log.info("gmail watching disabled (no GMAIL_USER / GMAIL_APP_PASSWORD)")
        return
    time.sleep(90)      # let the bot settle before reaching outside
    while True:
        try:
            run_email_ingest()
        except Exception:
            log.exception("gmail ingest failed")
        time.sleep(max(GMAIL_POLL_MIN, 5) * 60)


# --- is Slack actually connected? ---------------------------------------------

def _slack_repair(client) -> None:
    try:
        client.disconnect()
        client.connect()
    except Exception:
        log.exception("slack reconnect failed")
        return
    # Whatever arrived during the gap was never delivered; the socket does not
    # queue. Reconnecting is only half of coming back.
    try:
        run_backfill()
    except Exception:
        log.exception("backfill after reconnect failed")


def _slack_watchdog(handler) -> None:
    """Restart the process when the socket-mode link stays down.

    The process staying alive is not evidence that Slack can reach it: a
    websocket that breaks and re-breaks leaves a running bot nobody can talk
    to, which launchd's KeepAlive cannot see and the local HTTP server does not
    reflect. Interrupted turns are rescued by recovery.py on the way back up,
    so exiting is cheaper than the silence it replaces.
    """
    client = handler.client
    while True:
        time.sleep(slack_health.INTERVAL_S)
        try:
            action = slack.sample(bool(client.is_connected()), time.time())
        except Exception:
            log.exception("slack health check failed")
            continue
        if action == slack_health.REPAIR:
            # In its own thread: connect() can block, and a blocked repair must
            # not stall the sampler whose job is to escalate when it does not
            # take. That would reproduce the unbounded wait being fixed here.
            threading.Thread(target=_slack_repair, args=(client,), daemon=True,
                             name="slack-repair").start()
        elif action == slack_health.RESTART:
            # A restart cures a wedged socket, not a router without internet:
            # on 2026-12-18 one taken during an outage left a bot that could
            # not boot. While the network is down, keep waiting instead.
            seen = netstate.look()
            if netstate.down(seen["state"]):
                log.warning("slack link down, but so is the network (%s: %s); not "
                            "restarting -- the link comes back with it", seen["said"],
                            seen["detail"])
                continue
            os._exit(1)          # KeepAlive brings us back with a clean client


def run_backfill() -> dict:
    """Replay messages Slack could not deliver while we were disconnected.

    Socket Mode does not queue: a message sent while the link is down is gone,
    and nothing records that it existed. The Web API still has the thread, so
    read it back and hand anything past the watermark to the ordinary path,
    which already refuses redeliveries.

    Slack off (SLACK_ENABLED=0) there is no Slack history to read: nothing.
    """
    if not SLACK_ENABLED:
        return {"ok": True, "replayed": 0, "off": True}

    def replies(channel, thread_ts, oldest):
        return backfill.read_thread(app.client, channel, thread_ts, oldest=oldest)

    events = backfill.missed(store.all(), replies=replies,
                             bot_user_id=BOT_USER_ID,
                             handled_subtypes=HANDLED_SUBTYPES)
    for event in events:
        key = f"{event['channel']}:{event['thread_ts']}"
        log.info("backfilling missed message %s on %s", event["ts"], key)

        def say(text, thread_ts=event["thread_ts"], **kwargs):
            app.client.chat_postMessage(channel=event["channel"],
                                        thread_ts=thread_ts, text=text, **kwargs)
        try:
            handle_prompt(event, say, app.client)
        except Exception:
            log.exception("backfill failed for %s", key)
    if events:
        log.info("backfill: replayed %d missed message(s)", len(events))
    return {"ok": True, "replayed": len(events)}


def _backfiller() -> None:
    # After recovery, so a turn that was already in flight finishes delivering
    # before anything new is replayed into the same thread.
    time.sleep(20)
    try:
        run_backfill()
    except Exception:
        log.exception("backfill pass failed")


#: Remembers which expiry we have already warned about, so a new credential
#: re-arms the warning and an old one does not nag hourly.
_warned_expiry = [0.0]


def _credential_watcher() -> None:
    """Say something before the credentials die, not after.

    A restart cannot fix an expired token -- it is on disk, and restarting
    re-reads the same file -- so the only useful moment is beforehand. The
    refresh token's expiry does not roll forward when the access token is
    refreshed, which makes it a scheduled outage rather than a risk.
    """
    time.sleep(120)          # let the bot settle before it talks
    while True:
        try:
            st = credentials.state(has_token=bool(os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")))
            msg = credentials.warning(st)
            expiry = st.get("expires_at", 0.0)
            if msg and expiry != _warned_expiry[0]:
                if post_home(msg, "Claude credentials expiring",
                             push_msg={"title": "Claude credentials expiring",
                                       "body": " ".join(msg.split())[:120].strip(" *_`:"),
                                       "tag": "credentials", "kind": "health"}):
                    _warned_expiry[0] = expiry
                    log.warning("credential warning posted: %s", st.get("mode"))
            elif not msg:
                _warned_expiry[0] = 0.0      # healthy again; re-arm
        except Exception:
            log.exception("credential check failed")
        time.sleep(3600)


def set_ideate_lenses(slug: str, want) -> dict:
    """Set the lenses `slug`'s nightly review rotates through.

    `want` is "features,correctness", a list, or empty / "default" for the
    default cycle. An unknown lens name is refused with the ones that exist;
    nothing is written then. Returns {ok, project?, error?, message}.
    """
    if not project_store.get(slug):
        return {"ok": False, "error": f"unknown project {slug!r}",
                "message": f":warning: unknown project {slug!r}"}
    try:
        lenses = ideation.parse(want)
    except ValueError as e:
        return {"ok": False, "error": str(e), "message": f":warning: {e}"}
    rec = project_store.ensure(slug, ideate_lenses=lenses)
    shown = " → ".join(ideation.cycle(lenses))
    return {"ok": True, "project": rec,
            "message": (f":crescent_moon: *{slug}*'s nightly review now rotates "
                        f"{shown}." if lenses else
                        f":crescent_moon: *{slug}*'s nightly review rotates the "
                        f"default lenses, {shown}.")}


def run_ideation(slug: str) -> dict:
    """File the nightly look at one project as a task the runner will pick up.

    A task rather than a direct run, so it queues behind whatever else is
    happening, survives a restart, and shows up in the record like any other
    work. The ideator role is read-only: it can propose, and nothing else.
    """
    rec = project_store.get(slug) or {}
    why = projects.unready(rec)
    if why:
        log.info("not ideating on %s: it %s", slug, why)
        return {"ok": False, "error": f"{slug} {why}"}

    # A night that would only be refused at filing time is a session spent to
    # learn what the board already knew, so the pass does not start at all
    # while the project is at its standing limit. `ideate_on` is stamped
    # either way: the night has been dealt with, and re-deciding it every five
    # minutes until midnight would fill the log with the same answer.
    open_now = scoping.open_proposals(task_store.by_project(slug))
    if scoping.backlog_full(open_now):
        project_store.ensure(slug, ideate_on=datetime.now().strftime("%Y-%m-%d"))
        log.info("skipped nightly ideation for %s: %d proposals already waiting",
                 slug, open_now)
        return {"ok": True, "skipped": "backlog", "open": open_now,
                "limit": scoping.max_open_proposals()}

    scope = project_store.scope_for(slug) or {"cwd": str(CLAUDE_CWD)}
    # Tonight's lens: features, quality or correctness, rotated by project and
    # date (ideation.lens_for) unless the project names its own. One generic
    # goal under a prompt about gaps and risks made every night a night of
    # fixes; the lens is recorded on the task, and on each proposal it files,
    # so what gets accepted can be read per lens.
    lens = ideation.lens_for(slug, datetime.now(), rec.get("ideate_lenses") or ())
    goal = (
        f"Look over the {rec.get('title') or slug} project and propose work "
        "worth doing.\n\n"
        + ideation.goal_lens(lens) + "\n\n"
        "Read what is actually there before suggesting anything: the code, "
        "recent commits, the tests, CLAUDE.md. Then file each proposal with\n"
        f"    {SILKWORM_BIN} task --propose --project {slug} \"<goal>\"\n"
        f"at most {scoping.MAX_PROPOSALS} of them, fewer if fewer are "
        "warranted, and none at all if the project is in good shape. Each goal "
        "must stand alone: whoever picks it up will not have read this.\n\n"
        "A filing refused as a duplicate names the task it matched; do not "
        "rephrase it to get it past the check. Then say what you looked at, "
        "what you filed, and what was refused as a duplicate of what."
    )
    board = task_store.by_project(slug)

    # Told nothing, a fresh session re-derives last night's ideas and files them
    # again -- correctly, since a real gap is still there tomorrow. So the goal
    # carries the project's own board: what is still open, and what was proposed
    # and turned down. Otherwise every night costs the same dismissals over.
    note = scoping.board_note(*scoping.already_filed(board, time.time()))
    if note:
        goal += "\n\n" + note

    # Told nothing about them, a fresh session reads the base, finds a gap that
    # is already fixed on an unmerged branch, and files it again -- which is how
    # one fix came to be implemented twice, at the cost of two sessions and two
    # reviewers each time. So the goal carries the list.
    note = scoping.unmerged_note(branches.survey(board, scope_for=project_store.scope_for))
    if note:
        goal += "\n\n" + note

    task = task_store.create(goal, title=ideation.title(lens, rec.get('title') or slug),
                             role="ideator", project=slug, state=tasks.QUEUED,
                             lens=lens,
                             # Unattended work of its own, though the ideator
                             # being read-only means it is denied a checkout
                             # anyway -- one empty branch a night otherwise.
                             driver="queue", source="ideation", isolate=True,
                             scope=scope)
    project_store.ensure(slug, ideate_on=datetime.now().strftime("%Y-%m-%d"))
    log.info("filed nightly ideation %s (%s) for %s", task["id"], lens, slug)
    return {"ok": True, "id": task["id"], "lens": lens}


def _ideation_scheduler() -> None:
    """Fire each project's nightly look when its time comes round.

    Checked against the wall clock rather than slept precisely to, so a bot
    restarted at 02:00 still runs the pass when it comes back, and one that
    already ran today does not run twice.
    """
    time.sleep(180)
    while True:
        try:
            for slug in projects.due_for_ideation(
                    project_store.all(include_archived=False), datetime.now()):
                run_ideation(slug)
        except Exception:
            log.exception("ideation scheduler failed")
        time.sleep(300)


def digest_inputs(records) -> tuple[list, dict]:
    """The git-backed parts of the digest: unmerged branches, and release
    tags created in the window, per project. Each one that fails is left out
    rather than costing the whole message."""
    since = time.time() - digest.WINDOW_S
    try:
        rows = branches.survey(records, scope_for=project_store.scope_for)
    except Exception:
        log.exception("digest: branch survey failed")
        rows = []
    released = {}
    for rec in project_store.all(include_archived=False):
        repo = (rec.get("scope") or {}).get("cwd")
        try:
            if repo and worktrees.is_repo(repo):
                tags = releases.tagged_since(repo, since)
                if tags:
                    released[rec["slug"]] = tags
        except Exception:
            log.exception("digest: reading release tags for %s failed", rec.get("slug"))
    return rows, released


def send_digest(schedule, now: datetime) -> dict:
    """Post today's digest to the home DM -- never the board channel, where
    any message pushes the board up the screen -- and mark the day only once
    it has actually gone out, so a failure is retried on the next beat."""
    # Archived projects are left out, as from the board (projects.unshelved).
    records = projects.unshelved(task_store.all().values(), archived_projects())
    rows, released = digest_inputs(records)
    try:
        found = unregistered_repos()
    except Exception:
        log.exception("digest: looking for unregistered repos failed")
        found = []
    try:
        red = {p["slug"]: p["main_failing"] for p in project_store.all()
               if p.get("main_failing") and not p.get("archived")}
    except Exception:
        log.exception("digest: reading failing bases failed")
        red = {}
    text = digest.render(records, time.time(), branch_rows=rows, released=released,
                         when=now, failing=red, health=health_rows() or (),
                         outages=outages.load(BASE_DIR), unregistered=found)
    try:
        # Slack off there is no board channel to keep it out of.
        board_id = BOARD.channel(app.client) if SLACK_ENABLED else ""
    except Exception:
        board_id = ""
    sent = digest.post(app.client, home_channel(), text,
                       refuse=(board_id, BOARD.channel_name) if SLACK_ENABLED else ())
    if sent.get("ok"):
        schedule.mark(now)
        log.info("posted the daily digest to %s", sent["channel"])
        # Its own thread in the dashboard, and the phone's notification.
        key = sent.get("key") or ""
        if key and not store.get(key):
            store.update(key, title=f"Daily digest {now:%a %-d %b}", kind="notice")
        PUSH.event(push.digest_message(text, key))
    else:
        log.warning("daily digest not sent: %s", sent.get("error"))
    return sent


def _digest_scheduler() -> None:
    """Post the daily digest once a day, at DIGEST_AT or as soon after as the
    bot is up -- the same wall-clock catch-up as nightly ideation."""
    if DIGEST_AT.lower() in digest.OFF:
        log.info("daily digest off (DIGEST_AT=%s)", DIGEST_AT or "\"\"")
        return
    try:
        at = projects.parse_at(DIGEST_AT)
    except ValueError as e:
        log.error("daily digest off: DIGEST_AT %s", e)
        return
    schedule = digest.Schedule(DIGEST_STATE, at)
    time.sleep(DIGEST_SETTLE_S)         # let startup recovery settle first
    while True:
        try:
            now = datetime.now()
            if schedule.due(now):
                send_digest(schedule, now)
        except Exception:
            log.exception("digest scheduler failed")
        time.sleep(300)


# --- project health (health.py) ------------------------------------------------

def health_rows() -> list | None:
    """Every (project, check)'s latest result, or None when there is no store
    -- "could not be read", which no reader may take for "all healthy"."""
    try:
        return None if HEALTH is None else HEALTH.all()
    except Exception:
        log.exception("health: reading the store failed")
        return None


def announce_health(rec: dict, item: dict, opened: bool) -> None:
    """Say once, in the home channel, that a check failed (and make that
    message its item's thread, as base-red does), or that it passes again.
    A failure is also the phone's notification (push.health_message), which
    the owner's settings may switch off, hold for quiet hours, or -- a trader
    halt, the Gateway down -- send through them."""
    if opened:
        inc = escalate_health(rec)
        # One notification per incident -- but an URGENT kind (the Gateway, a
        # missed dispatch) always has its own, even joining an incident a
        # quieter check opened.
        if not (inc or {}).get("joined") or push.urgent(rec):
            PUSH.event(push.health_message(rec, item))
    channel = home_channel()
    if not channel:
        return
    slug, check = rec.get("project"), rec.get("check")
    if opened:
        text = (f":red_circle: *{slug} {check} is failing*: {rec.get('summary')}"
                + (f"\n<{rec['link']}|the run>" if rec.get("link") else ""))
    else:
        text = f":large_green_circle: *{slug} {check} is {rec.get('status')} again*: {rec.get('summary')}"
    key = post_home(text, f"{slug} {check} " + ("failing" if opened
                                                    else f"{rec.get('status')} again"))
    if opened and item and key:
        task_store.update(item["id"], thread=key)


def run_health() -> list[dict]:
    """Every applicable check on every active project, once. Off the hot
    path: the scheduler's own thread, gh as subprocesses, nothing locked
    that a turn needs."""
    if HEALTH is None:
        return []
    # The monitor's checks are its own while it runs: it confirms a failure
    # with a second probe before it counts, and this pass would not.
    # A dead monitor thread hands them back, and its "silkworm" check says so.
    alive = MONITOR is not None and "monitor" not in {d["name"] for d in daemons.dead()}
    skip = set(monitor.FAST) if alive else set()
    # The network down (or just back): this pass's failures would be the
    # outage's. Wait it out -- the monitor's hold says when, capped -- then run.
    # The scheduler holds HEALTH_BUSY meanwhile, so the monitor skips its
    # beats: this loop looks at the network itself, or the hold would never
    # see it come back and would last the whole cap.
    waited = 0
    while alive and waited < netstate.HOLD_MAX_S and MONITOR.look_network(time.time()):
        if not waited:
            log.info("health: the network is %s; the daily pass waits for it",
                     MONITOR.net.state)
        time.sleep(60)
        waited += 60
    with HEALTH_LOCK:
        rows = health.run_all(
            HEALTH, task_store,
            health_probes.projects_with_mini(project_store.all(include_archived=False)),
            health.gh_cli,
            scope_for=project_store.scope_for,
            on_open=lambda rec, item: announce_health(rec, item, True),
            on_close=lambda rec, item: announce_health(rec, item, False),
            on_record=recover_health, skip=skip)
        monitor.reconcile(HEALTH, tell=operator_tell)
    if alive:
        MONITOR.due_now()          # so the brief reads fresh results for them too
    log.info("health: %d check(s) run — %s", len(rows), ", ".join(
        f"{r['project']}/{r['check']} {r['status']}" for r in rows if r["status"] != health.OK)
        or "all ok")
    return rows


def _health_scheduler() -> None:
    """Run the health checks once a day at HEALTH_AT -- HEALTH_LEAD before the
    operator's sweep -- or as soon after as the bot is up: the same wall-clock
    catch-up as the digest and the sweep. The day is marked only once a pass
    has finished, so one that raised is tried again on the next beat."""
    if HEALTH_AT is None or HEALTH is None:
        log.info("health checks %s", HEALTH_SCHEDULE if HEALTH is not None
                 else "off: health.json cannot be read")
        return
    time.sleep(120)            # after startup recovery; before the sweep's first beat
    while True:
        try:
            now = datetime.now()
            if health.pass_due(now, HEALTH_AT, HEALTH.pass_on()):
                HEALTH_BUSY.set()
                try:
                    run_health()
                    HEALTH.mark_pass(now)
                finally:
                    HEALTH_BUSY.clear()
        except Exception:
            log.exception("health checks failed")
        time.sleep(300)


#: Publishing events (pubevents.py, docs/publishing-v2.md §2.4): the App
#: Store, TestFlight, !release tags and announce: lines read into release
#: campaigns. Local records only -- nothing is posted or pushed. "off" stops it.
PUBLISHING_EVENTS = os.environ.get("PUBLISHING_EVENTS", "on").strip()


def _publishing_events() -> None:
    """Poll the event sources: every 15 minutes while a version is in review
    or approved, otherwise hourly. The sources keep what they last saw on
    disk, so a restart re-reads and emits nothing it already did."""
    if not pubevents.enabled(PUBLISHING_EVENTS):
        log.info("publishing events: off (PUBLISHING_EVENTS=%s)", PUBLISHING_EVENTS)
        return
    time.sleep(180)            # after startup recovery and the first health beat
    while True:
        wait = pubevents.SLOW_S
        try:
            got = pubevents.run_once(project_store.all(include_archived=False))
            wait = pubevents.FAST_S if got["busy"] else pubevents.SLOW_S
        except Exception:
            log.exception("publishing events: the poll failed")
        time.sleep(wait)


def operator_tell(text: str) -> None:
    """A line in the operator's thread (where incidents are reported), else
    nowhere: the item's own announcement and push have already gone out."""
    tell_thread(OPERATOR.thread() or "", text)


def wake_operator(goal: str, title: str, ref: str) -> str:
    """Wake the operator in its own thread, now, about an incident -- the
    sweep's mechanism (a wake-up task on its thread), not a message from
    the user. Its id, or "" with no operator thread."""
    thread = OPERATOR.thread()
    if not thread:
        return ""
    task = task_store.create(goal, title=title[:80], role=operator_role.ROLE,
                             state=tasks.QUEUED, driver="queue", source=tasks.WAKE_SOURCE,
                             source_ref=ref, thread=thread, isolate=False,
                             scope={"cwd": str(BASE_DIR)})
    log.info("woke the operator with %s about %s", task["id"], title)
    return task["id"]


def escalate_health(rec: dict) -> dict | None:
    """A check's item just opened: its runbook (monitor.escalate) -- the task
    it files at once, the line in the operator's thread, the wake-up. The
    incident (`joined` when this check joined one already open), or None."""
    if HEALTH is None:
        return None
    try:
        return monitor.escalate(HEALTH, task_store, rec, scope_for=project_store.scope_for,
                                tell=operator_tell, wake=wake_operator)
    except Exception:
        log.exception("monitor: escalating %s/%s failed", rec.get("project"), rec.get("check"))
        return None


def recover_health(row: dict) -> None:
    """Every recorded result: one that passes takes its check off its
    incident, and the last one closes it (said once in the operator's thread)."""
    if HEALTH is None:
        return
    monitor.recover(HEALTH, row, tell=operator_tell)


def worse_health(row: dict) -> None:
    """A check already failing now fails for a further trouble (a second job
    log crashing): escalated, and notified, as a new incident of its own --
    its item was only reworded."""
    item = task_store.get(row.get("attention") or "") if row.get("attention") else None
    inc = escalate_health(row)
    if not (inc or {}).get("joined") or push.urgent(row):
        PUSH.event(push.health_message(row, item))


def _health_monitor() -> None:
    """The continuous checks (monitor.py): every TICK_S, whatever is due.
    Skips a beat while the daily pass runs, so the two never surface one
    check at once."""
    if HEALTH is None or monitor.parse_off(HEALTH_MONITOR):
        log.info("health monitor off (%s)", "health.json cannot be read" if HEALTH is None
                 else f"HEALTH_MONITOR={HEALTH_MONITOR}")
        return
    global MONITOR
    mon = monitor.Monitor(
        HEALTH, task_store,
        lambda: health_probes.projects_with_mini(project_store.all(include_archived=False)),
        health.gh_cli, scope_for=project_store.scope_for,
        on_open=lambda rec, item: announce_health(rec, item, True),
        on_close=lambda rec, item: announce_health(rec, item, False),
        on_record=recover_health, on_worse=worse_health,
        on_beat=lambda now: monitor.reconcile(HEALTH, now=now, tell=operator_tell),
        relaunches=monitor.watchdog_since(health_probes.SYSTEM), lock=HEALTH_LOCK,
        net_look=netstate.look, on_net=network_event, heal=monitor_heal,
        on_heal=heal_told)
    MONITOR = mon
    time.sleep(90)             # after startup recovery
    while True:
        if not HEALTH_BUSY.is_set():
            mon.tick()
        time.sleep(monitor.TICK_S)


def network_event(event: str, watch) -> None:
    """The monitor's network outage, told once in the operator's thread: when
    it began (said once it is back -- nothing reaches anyone before), and,
    after the grace, whether what it held passes again."""
    last = watch.last or {}
    if event == "up":
        held = last.get("held") or []
        operator_tell(f":satellite_antenna: The mini's network was down "
                      f"{netstate.describe(last)}. "
                      + (f"Held {len(held)} check(s) while it was ({', '.join(held)}); "
                         if held else "No check failed because of it; ")
                      + "probing everything again now.")
    elif event == "settled":
        after = last.get("after") or {}
        bad = sorted(k for k, v in after.items() if v in (health.FAIL, "unconfirmed"))
        if after:
            operator_tell(":white_check_mark: After the network outage every held check "
                          "passes again." if not bad else
                          f":warning: After the network outage still failing (or being "
                          f"confirmed): {', '.join(bad)}.")


def monitor_heal(op: str, row: dict) -> dict:
    """A runbook's heal (monitor.py): the named op, run as the owner's op
    would be (ops.py: no shell, its timeout, logged to ops.jsonl)."""
    try:
        p = ops.plan(op, [], ops_context())
    except ops.Refused as e:
        return {"ok": False, "tail": f"not run: {e}"}
    env = git_guard.strip(dict(os.environ))
    env.pop(operator_role.GRANT_VAR, None)
    record = {"by": "monitor", "notes": f"self-heal: {row.get('project')}/{row.get('check')} "
                                        f"{row.get('summary')}"[:300],
              "caller_role": "", "thread": "", "task": ""}
    try:
        rec = ops.run(p, env=env, log_path=OPS_LOG, record=record)
    except ops.Refused as e:
        return {"ok": False, "tail": f"not run: {e}"}
    return {"ok": bool(rec.get("ok")), "tail": rec.get("tail") or ""}


def heal_told(row: dict, op: str, out: dict, fixed: bool) -> None:
    operator_tell((":wrench: " if fixed else ":warning: ")
                  + f"{row.get('project')} {row.get('check')} was failing "
                  f"({row.get('summary')}); ran `{op}` on my own -- "
                  + ("it passes again." if fixed else
                     "it still fails, so it goes to you: "
                     + (str(out.get('tail') or '')[-200:] or "no output")))


def health_enabled() -> bool:
    return HEALTH is not None and HEALTH_AT is not None


def health_brief(now: float | None = None) -> str:
    """The sweep's per-project health brief, from the store as it is now --
    after the operator's turn, so a proposal it just filed is in it."""
    if HEALTH is None:
        return health.brief(None, task_store)
    if HEALTH_AT is None:
        return "*Project health:* checks are off (HEALTH_LEAD)."
    on = HEALTH.pass_on()
    today = datetime.now().strftime("%Y-%m-%d")
    return health.brief(health_rows(), task_store, now, warn_after=HEALTH_WARN_DAYS,
                        checked_on=("this morning" if on == today else
                                    f"last on {on} — today's pass has not run" if on
                                    else ""))


def health_action(rec: dict) -> str:
    """What is being done about one non-ok check, for the operator's context:
    and, where it may file a fix, the exact command."""
    kind, words = health.action(rec, task_store, warn_after=HEALTH_WARN_DAYS)
    if kind == "eligible":
        return (f"{words}: `{SILKWORM_BIN} task --propose --health "
                f"{rec.get('project')}/{rec.get('check')} \"<goal>\"`")
    return words


# --- the operator (operator_role.py) -------------------------------------------

def filer_role(payload: dict) -> str:
    """The role a filing request comes from, for the task's `filed_by`.

    `operator` by the same two signals operator_refused holds it to, so a
    proposal it files from its home thread is its own whichever one carried;
    otherwise the role the CLI stamped, and "" for a person.
    """
    if operator_role.caller_is_operator(payload, OPERATOR.thread()):
        return operator_role.ROLE
    return str((payload or {}).get("caller_role") or "")


def owner_approved(task: dict) -> bool:
    """Whether you approved this task: Approve, which records `approve via`."""
    return any(str(e.get("detail") or "").startswith("approve via")
               for e in (task or {}).get("events") or [])


def run_windows(task: dict, now: float | None = None) -> list:
    """[(start, end)] of each time this task ran, from its events.

    A run starts at a `running` event and ends at the next change of state;
    one still under way ends now. Events other than state changes (priority,
    edited, linked, decided) do not end a run."""
    now = time.time() if now is None else now
    out, start = [], None
    for e in (task or {}).get("events") or []:
        kind, at = e.get("kind"), e.get("at")
        if kind not in tasks.STATES or not isinstance(at, (int, float)):
            continue
        if kind == tasks.RUNNING:
            if start is None:
                start = float(at)
        elif start is not None:
            out.append((start, float(at)))
            start = None
    if start is not None:
        out.append((start, now))
    return out


# Git keeps author times to the second, and a commit can be written in the
# moment before the run's own events are stamped; a little slack either side.
RUN_SLACK = 5.0


def written_here(task: dict, other: dict, times: list) -> bool:
    """Whether the changes `task`'s branch shares with `other`'s are its own.

    Git cannot say which of two overlapping branches was cut from the other
    once both have gained commits of their own -- but each shared change keeps
    when it was first written (branches.shared_written), and each task records
    when it was filed and when it ran. A change is this task's if it was
    written before the other task existed -- a follow-up is always filed after
    the commits it was cut from -- or written during this task's run and not
    during the other's. Anything else is the other's, carried here by a
    cherry-pick, a checkout or a branch cut from it, and goes through its
    gates: a change written while both ran, a change git cannot date, one
    written outside every run.

    Not which task was filed first: a task filed earlier can run later, pick
    up a newer task's unlanded work, and would otherwise carry it past every
    gate that newer task was held at."""
    if not times:
        return False
    born = float(other.get("created") or 0)
    mine, theirs = run_windows(task), run_windows(other)

    def inside(t, windows):
        return any(a - RUN_SLACK <= t <= b + RUN_SLACK for a, b in windows)

    for t in times:
        if t is None:
            return False
        if born and t < born - RUN_SLACK:
            continue
        if not inside(t, mine) or inside(t, theirs):
            return False
    return True


def stacked_refusal(task: dict, repo, base: str) -> str:
    """Why this branch may not land because of another task's work on it, or ""."""
    return stacked_check(task, repo, base)[0]


#: A carried task in one of these is still on its way to landing by itself, so
#: a landing refused only for carrying it is held, not failed (merge.STACKED_HELD).
IN_FLIGHT = (tasks.QUEUED, tasks.RUNNING, tasks.BLOCKED)


def stacked_check(task: dict, repo, base: str) -> tuple[str, str, str]:
    """Why this branch may not land because of another task's work on it, or "".

    A branch cut from another task's branch rather than the base carries that
    task's commits, and landing it lands them -- whatever that task was
    waiting on. trader tsk_671c3ec005, a review follow-up, could have carried
    tsk_eee9de228f's live order-placement change to main while that task sat
    in Needs you for exactly that approval. So the carried task must have
    cleared every gate on its own: finished, passed its review, and not
    waiting on your word to land (awaits_owner) nor changing live
    configuration you have not approved -- or you approved it. Work handed on
    to this task (a conflict rework) is this task's own, and so is work its
    own runs wrote that the other took (written_here) -- decided by when the
    shared changes were written, not by which task was filed first.

    Checked whoever asks, Approve included: approving this task is not
    approving the one it carries, which you may never have seen.

    Returns (why, the carried task's id, its state): ("", "", "") if nothing
    stands in the way.
    """
    found = branches.stacked_on(repo, branches.name_for(task), base)
    for name, shas in sorted(found.items()):
        oid = name[len(worktrees.BRANCH_PREFIX):]
        other = task_store.get(oid)
        if other is None:
            why = "no task record says what it is"
        elif ((other.get("result") or {}).get("landing") or {}).get("reworked_by") == task["id"]:
            continue                            # handed to this task: its own work
        elif owner_approved(other):
            continue
        elif other.get("state") != tasks.DONE:
            why = (f"is waiting for you ({other.get('state')})"
                   if other.get("state") in (tasks.NEEDS_INPUT, tasks.AWAITING_APPROVAL)
                   else f"is {other.get('state')}, not finished")
        elif not ((other.get("result") or {}).get("review") or {}).get("ok"):
            why = "never passed a review"
        elif roles.awaits_owner(other):
            why = f"lands only on your approval: {roles.awaits_owner(other)}"
        else:
            live = task_live_paths(other)
            if not live:
                continue
            why = f"changes live configuration ({', '.join(live[:3])}) you have not approved"
        if other is not None and written_here(task, other, branches.shared_written(
                repo, base, branches.name_for(task), name)):
            # Its own runs wrote what they share: the other was cut from this
            # one (or took its work), and carries nothing of its own here.
            # Asked last, as it is the one check that costs git calls.
            continue
        n = len(shas)
        return ((f"{branches.name_for(task)} carries {n} commit{'s' if n != 1 else ''} "
                 f"of {name} ({', '.join(shas[:5])}), and {oid} {why}. Landing this "
                 f"would land that too, so nothing was merged. Approve or land {oid} "
                 f"first, or rebuild this branch from the base without its commits."),
                oid, (other or {}).get("state") or "")
    return "", "", ""


def task_contained(task: dict) -> tuple[bool, str]:
    """Whether a finished task's branch is already on its base, by content."""
    repo = branches.repo_for(task)
    if not repo:
        return False, "it has no repository"
    return operator_role.contained(repo, branches.name_for(task), task_base(task) or "HEAD")


def task_live_paths(task: dict) -> list:
    """The live-configuration paths a task's branch would land, if any."""
    prefixes = operator_role.LIVE_CONFIG.get((task.get("project") or "").lower())
    if not prefixes:
        return []
    repo = branches.repo_for(task)
    if not repo:
        return []
    base = task_base(task) or "HEAD"
    name = branches.name_for(task)
    # The copies that hold the work (branches.work_copies), not the local ref
    # by name: a local branch reset to the base while origin holds live code
    # changes nothing locally, so a passing review read it as clear and sent
    # its landing to the CI thread -- where land_if_ready, once
    # restore_from_remote had moved the ref, refused it as owner-approval and
    # the task stayed `done`, never parked for your Approve. Every copy with
    # work is read, so remote copies that disagree cannot hide one. Measured
    # against the base as the landing resolves it (task_base, no HEAD
    # fallback). No copy with work: the name, which fails closed if missing.
    refs = []
    try:
        bases, _ = branches.base_for(repo, task_base(task))
        refs = branches.work_copies(repo, name, bases)
    except Exception:
        log.exception("could not tell which copies of %s hold its work", name)
    hit = []
    for ref in refs or [name]:
        for path in operator_role.live_paths_touched(repo, ref, base, prefixes):
            if path not in hit:
                hit.append(path)
    return hit


def live_gate(task: dict) -> str:
    """Why a task's branch lands only on your word because of the files it
    changes -- its project's live configuration, for trader also the code
    that places live orders -- or "" if it changes none of them."""
    live = task_live_paths(task)
    if not live:
        return ""
    shown = ", ".join(live[:3]) + (f" and {len(live) - 3} more" if len(live) > 3 else "")
    return (f"it changes {task.get('project') or 'its project'}'s live configuration "
            f"({shown}), which lands only on your approval")


def user_started(event: dict, user: str) -> bool:
    """Whether a turn is one you started with your own message: a Slack
    message from someone on the allowlist (who approve_command lets give an
    approval), not the bot or another app -- or one typed in the dashboard's
    chat that the dashboard vouched is you (dashboard_owner)."""
    if event.get("_web"):
        return dashboard_owner(event) is not None
    return bool(user and not event.get("bot_id")
                and user != BOT_USER_ID
                and (not ALLOWED_USERS or user in ALLOWED_USERS))


def dashboard_owner(event: dict) -> dict | None:
    """{login, peer, node} of a dashboard message the dashboard vouched is
    yours (visualizer: dashowner.verify -- through tailscale serve as
    VIZ_TAILSCALE_LOGIN, past its cross-site checks, from another tailnet
    device, on a connection tailscaled opened -- and handle_web_message:
    sent by the visualizer itself), read again against VIZ_TAILSCALE_LOGIN
    here; None for any other message."""
    if not event.get("_web"):
        return None
    allowed = (os.environ.get("VIZ_TAILSCALE_LOGIN")
               or envfile.value(BASE_DIR / ".env", "VIZ_TAILSCALE_LOGIN") or "").strip()
    return dashowner.owner(event.get("_web_owner"), allowed)


def grant_starter(event: dict, user: str) -> tuple[str, dict]:
    """(who, provenance) for the grant of a turn user_started says you
    started: your Slack user and "slack", or your Tailscale login and the
    dashboard's word for where it came from."""
    owner = dashboard_owner(event)
    if owner:
        return owner["login"], dict(owner, via=operator_role.VIA_DASHBOARD)
    return user, {"via": operator_role.VIA_SLACK}


def pending_plan(msg_ts, text: str) -> dict | None:
    """The plan of ops your message answers: the live one, recorded before
    you sent it, answered by no earlier message of yours, and answered by
    this one -- it approves entries or says no (operator_role.State.answer_plan,
    which marks it answered by this one). A message that is no answer to it
    gets None and leaves it waiting. None too if it cannot be read -- your
    turn still runs, it approves no plan."""
    try:
        return OPERATOR.answer_plan(msg_ts, text)
    except Exception:
        log.exception("operator: could not read the pending plan")
        return None


def user_grant(payload: dict) -> dict | None:
    """The live grant a request carries, if it is from the turn you started
    in the operator's home thread that holds it, or None."""
    payload = payload or {}
    key = str(payload.get("caller_thread") or "")
    if not key or key != OPERATOR.thread():
        return None
    return OPERATOR_GRANTS.get(str(payload.get("caller_grant") or ""), key,
                               str(payload.get("caller_task") or ""))


def record_user_decision(grant: dict, action: str, payload: dict, out: dict,
                         lift: dict | None = None) -> dict:
    """After an action the operator took on your word went ahead: the task
    it was on (or the one it filed) records your message, where it came
    from, and decided_by -- and, when your word lifted trader-config or
    publish for it (`lift`), how: the plan id and entry, or your message
    naming it -- and the reply says whose word it went ahead on."""
    if not (out or {}).get("ok"):
        return out
    out = dict(out, decided_via=operator_role.grant_source(grant),
               **({"lifted": lift} if lift else {}))
    tid = str(payload.get("id") or "") or str(((out.get("task") or {}).get("id")) or "")
    if tid and tid != "new":
        try:
            task_store.record_decision(tid, operator_role.decision_note(grant, action, payload)
                                       + operator_role.lift_note(lift),
                                       operator_role.DECIDED_BY, grant["ts"],
                                       via=operator_role.grant_source(grant), lift=lift)
        except Exception:
            # The action happened; failing to say who decided must not
            # report it as not done.
            log.exception("could not record the user's decision on %s", tid)
    return out


def operator_refused(route: str, action: str, payload: dict) -> dict | None:
    """The bot's half of the operator's policy: a refusal, or None to go on.

    Asked at the top of /tasks, /projects and /releases, before anything is
    read or changed. Only of requests an operator turn made (the CLI stamps
    them; see operator_role.caller_is_operator) -- a click on the dashboard or
    your own CLI is never asked. An approval you gave is used up here, as the
    request it covers goes ahead.
    """
    if not operator_role.caller_is_operator(payload, OPERATOR.thread()):
        return None
    rec = None
    if route == "tasks":
        rec = task_store.get(str(payload.get("id") or ""))
        if rec:
            # handle_tasks holds the move to this state (see its cancel).
            payload["_guard_state"] = rec.get("state") or ""
        guard = operator_role.tasks_guard(
            action, payload, dict(rec, id=payload.get("id")) if rec else None,
            contained=task_contained, live_paths=task_live_paths)
    elif route == "projects":
        guard = operator_role.projects_guard(action, payload)
    else:
        guard = operator_role.releases_guard(action, payload)
    task_view = dict(rec, id=payload.get("id")) if rec else None
    if guard and guard[0] in operator_role.PLAN_GUARDS:
        # trader-config on a landing, and publish: your word lifts them for
        # one item, once -- a plan entry you said yes to, or your message
        # naming it (plan_guard_refused). Else an `!approve` of it still does.
        out = plan_guard_refused(route, action, payload, task_view, guard)
        if out is None:
            return None
        if not operator_role.check(OPERATOR, guard, consume=True, action=action):
            log.info("operator: %s %s went ahead on your approval of %s %s",
                     route, action, *guard)
            return None
        log.info("operator refused: %s %s (%s)", route, action, guard)
        return out
    # Your own words, in a turn you started in its home thread, lift what
    # SAID_GUARDS covers -- before any approval is looked at, so one you gave
    # for something else is not spent on what you just said.
    said = ""
    grant = user_grant(payload) if guard and guard[0] in operator_role.SAID_GUARDS else None
    if grant:
        said = operator_role.said_refusal(
            action, payload, dict(rec, id=payload.get("id")) if rec else None, grant,
            live_paths=task_live_paths if route == "tasks" else None)
        if not said:
            payload["_user_grant"] = grant
            if route == "releases":
                payload["by"] = f"operator, for {grant['user']} ({operator_role.grant_source(grant)})"
            log.info("operator: %s %s on the word of %s (message %s): %s", route, action,
                     grant["user"], grant["ts"], str(payload.get("notes") or "")[:200])
            return None
    if said and said == operator_role.refusal("trader-config", str(payload.get("id") or ""),
                                              action):
        # Refused on your word for trader's live configuration: what could
        # still lift it is an approval of that, not one of the accept guard
        # the request first hit -- left over, that would land it unasked.
        guard = ("trader-config", str(payload.get("id") or ""))
    why = operator_role.check(OPERATOR, guard, consume=True)
    if why:
        log.info("operator refused: %s %s (%s)", route, action, guard)
        return {"ok": False, "error": said or why, "refused": guard[0]}
    if guard:
        log.info("operator: %s %s went ahead on your approval of %s %s",
                 route, action, *guard)
    return None


def plan_guard_refused(route: str, action: str, payload: dict, task: dict | None,
                       guard: tuple) -> dict | None:
    """The refusal of a request that hit trader-config or publish, or None:
    your word lifted it for this one item (operator_role.guard_lift), and
    that lift is now claimed -- once -- and handed on in the payload
    (`_lift`, with `_user_grant`) for the action's record.

    Only in a turn you started in the operator's thread (user_grant): never
    a sweep or a wake-up. It must say what you decided (--notes)."""
    item = str(guard[1] or "")
    grant = user_grant(payload)
    no = {"ok": False, "refused": guard[0]}
    if not grant or operator_role.GUARDED_ACTIONS.get(action) != guard[0]:
        # No turn of yours, or a guarded thing no word lifts (trader's
        # settings): the refusal says what does.
        return dict(no, error=operator_role.refusal(guard[0], item, action))
    if not str(payload.get("notes") or "").strip():
        return dict(no, error=("refused for the operator: acting on the user's word needs "
                               "--notes quoting or paraphrasing what they decided"))
    # What else a landing needs -- the accept an Approve also is, or landing
    # work dismissed from review -- is an accept guard, which this same word
    # of yours, with --notes, lifts (said_refusal asks nothing more of a
    # landing or a publish).
    lift, why = operator_role.guard_lift(grant, guard[0], action, item,
                                         OPERATOR.plan(spent=True))
    if not lift:
        return dict(no, error=why)
    if lift["how"] == "plan":
        claimed = OPERATOR.use_plan_entry(lift["plan_id"], lift["entry"],
                                          run_by=str(payload.get("caller_task") or ""))
    else:
        claimed = OPERATOR.use_said_lift(lift["ts"], guard[0], item)
    if not claimed:
        return dict(no, error=(f"refused: the user's word lifted {guard[0]} for {item} "
                               "once, and that has been used; record a plan entry and "
                               "ask again"))
    payload["_user_grant"], payload["_lift"] = grant, lift
    log.info("operator: %s %s %s on the word of %s (%s)%s", route, action, item,
             grant["user"], lift["via"], operator_role.lift_note(lift))
    return None


def release_lift(lift: dict) -> None:
    """Give back a lift whose action did not happen: it is still yours to use."""
    try:
        if lift.get("how") == "plan":
            OPERATOR.release_plan_entry(lift["plan_id"], lift["entry"])
        else:
            OPERATOR.release_said_lift(lift["ts"], lift["guard"], lift["item"])
    except Exception:
        log.exception("operator: could not give back the lift %s", lift)


_CLI = {}


def _cli_module():
    """bin/silkworm loaded as a module, once (it has no .py name to import)."""
    if "mod" not in _CLI:
        import importlib.util
        from importlib.machinery import SourceFileLoader
        loader = SourceFileLoader("silkworm_cli", SILKWORM_BIN)
        spec = importlib.util.spec_from_loader("silkworm_cli", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        _CLI["mod"] = mod
    return _CLI["mod"]


def operator_status() -> dict | None:
    """`silkworm status --json`, computed in-process by the CLI's own code.

    The same function the command runs, asked of the same handlers, minus the
    HTTP hop to ourselves. None when it cannot be built, which the context
    says rather than leaving the section out.
    """
    try:
        cli = _cli_module()
        routes = {"/tasks": handle_tasks, "/status": handle_status}
        return cli.status_summary(lambda path, payload, timeout=30: routes[path](payload))
    except Exception:
        log.exception("operator: could not build status --json")
        return None


def operator_context(now: float | None = None) -> str:
    """The live-state block every operator turn and wake is given."""
    now = time.time() if now is None else now
    recs = []
    for rec in project_store.all(include_archived=False):
        recs.append({**rec, "_unready": projects.unready(rec)})

    def brief(rec):
        text = project_store.brief_for(rec["slug"])
        if not text:
            cwd = (rec.get("scope") or {}).get("cwd")
            md = Path(cwd) / "CLAUDE.md" if cwd else None
            text = md.read_text(errors="replace")[:1200] if md and md.is_file() else ""
        return text

    records = list(task_store.all().values())
    holds = {r["slug"]: r["main_failing"] for r in recs if r.get("main_failing")}
    released = {}
    for rec in recs:
        repo = (rec.get("scope") or {}).get("cwd")
        try:
            if repo and worktrees.is_repo(repo):
                tags = releases.tagged_since(repo, now - digest.WINDOW_S)
                if tags:
                    released[rec["slug"]] = tags
        except Exception:
            log.exception("operator: reading release tags for %s failed", rec.get("slug"))
    return operator_role.context(
        recs, brief, operator_status(),
        operator_role.recent_landings(records, now),
        operator_role.tail(BASE_DIR / "logs" / "deploy-after-turn.log"),
        holds, released, operator_role.read_notes(OPERATOR_NOTES),
        health_rows=health_rows(), health_actions=health_action,
        plan=OPERATOR.plan_view(now))


def sweep_feedback(tid: str, fresh: bool = False) -> list:
    """The new in-app feedback for sweep `tid` (feedback.check), read once per
    run and kept until its message posts. Never raises: a reader that blew up
    is a result that says it could not check, not one that says nothing new."""
    if fresh or tid not in SWEEP_FEEDBACK:
        try:
            got = feedback.check(feedback.sources(), FEEDBACK)
        except Exception as e:
            log.exception("operator: reading in-app feedback failed")
            got = [{"project": "feedback", "app": "in-app", "items": [], "more": False,
                    "error": f"the feedback check failed ({type(e).__name__})"}]
        SWEEP_FEEDBACK[tid] = got
    return SWEEP_FEEDBACK[tid]


def sweep_feedback_block(tid: str, reply: str) -> tuple[str, str, list]:
    """The sweep's reply without the operator's FEEDBACK suggestion lines, the
    "New feedback" block made from them (or ""), sized to the room the
    sweep's message keeps for it, and the results cut to what it shows."""
    results = sweep_feedback(tid)
    rest, said = feedback.split_suggestions(
        reply, [label for label, _, _ in feedback.numbered(results)])
    text, shown = feedback.render(results, said)
    return rest, text, shown


def advance_feedback(results, posted: bool) -> list:
    """Move the feedback watermarks past what a sweep showed -- only when its
    message posted, so one that did not shows the same items next time."""
    if not posted:
        log.warning("operator: the sweep did not post; its feedback shows again next time")
        return []
    try:
        return FEEDBACK.advance(results)
    except Exception:
        log.exception("operator: could not move the feedback watermark")
        return []


def operator_note(task: dict | None = None) -> str:
    """The operator's system prompt: its role, then the live state."""
    note = roles.system_prompt(operator_role.ROLE, bin=SILKWORM_BIN)
    if task is not None and operator_role.is_sweep(task):
        note += "\n\n" + operator_role.SWEEP_NOTE
        # What is new in the apps' feedback, read now, so the operator can
        # suggest a next step for each; nothing at all when nothing is new.
        fb = feedback.context(sweep_feedback(task.get("id") or "", fresh=True))
        if fb:
            note += "\n\n" + fb
    try:
        note += "\n\n" + operator_context()
    except Exception:
        log.exception("operator: building its context failed")
        note += "\n\n(Live state could not be assembled this turn; ask `status --json`.)"
    return note


def operator_command(arg: str, key: str) -> str:
    """`!operator`: make this thread the operator's home, or say which is.

    One home at a time; claiming moves it. The thread is pointed at Silkworm's
    own checkout, where its read-only git looks, and a session that ran
    somewhere else is set aside (kept in previous_sessions) rather than
    resumed from a directory it never ran in.
    """
    current = OPERATOR.thread()
    where = (slacklinks.thread_link(*current.split(":", 1)) if ":" in current else "")
    if arg.lower() in ("where", "status", "?"):
        return (f":compass: The operator lives in {where or current}." if current else
                "No operator thread yet. Send `!operator` in the thread you want it in.")
    if arg:
        return "usage: `!operator` (claim this thread) or `!operator where`"
    if current == key:
        return ":compass: This thread is already the operator's."
    entry = store.get(key) or {}
    fields = {"cwd": str(BASE_DIR)}
    if entry.get("session_id") and entry.get("cwd") != str(BASE_DIR):
        fields.update(session_id=None, previous_sessions=(
            (entry.get("previous_sessions") or []) + [entry["session_id"]])[-10:])
    if not entry.get("title"):
        fields["title"] = "Operator"
    store.update(key, **fields)
    OPERATOR.set_thread(key)
    log.info("operator thread is now %s (was %s)", key, current or "none")
    moved = f" It moved here from {where}." if current else ""
    sweep = ("" if OPERATOR_SWEEP_AT.lower() in digest.OFF else
             f" It sweeps daily at {OPERATOR_SWEEP_AT}, after the digest, and posts one message here.")
    return (":compass: This thread is now the operator's home: messages here go to "
            "Silkworm's head agent, with live state rebuilt into every turn." + sweep
            + moved + " It may land, retry, rework, drop proven-redundant branches, "
            "tidy and deploy on its own; accepting, releasing and real deletions "
            "wait for you to tell it here, and publishing and trader's live "
            "config for your word on that one item: a yes to its plan entry, or "
            "naming it (\"land tsk_…\"). `!approve` still works.")


def approve_command(text: str, user: str, event: dict) -> str:
    """`!approve <what> <item>`: lift one operator refusal, once.

    Only your own message makes one: an allowlisted person's Slack message,
    or one typed in the dashboard's chat that the dashboard vouched is you
    (dashboard_owner -- the same word that opens your operator grant), so
    with Slack off nothing needs a Slack message. Not the bot, not an
    unvouched web message, and no HTTP route of its own: the operator can
    reach the bot only through the CLI, and the CLI has nothing that writes
    these.
    """
    if event.get("_web"):
        owner = dashboard_owner(event)
        if owner is None:
            return (":no_entry: Approvals come from your own message: Slack, or the "
                    "dashboard when it can vouch it is you (VIZ_TAILSCALE_LOGIN).")
        user = owner["login"]
    elif (not user or user == BOT_USER_ID or event.get("bot_id")
            or (ALLOWED_USERS and user not in ALLOWED_USERS)):
        return ":no_entry: Only an allowlisted person can approve."
    guard, item, err = operator_role.parse_approve(text)
    if err:
        return f":warning: {err}"
    if not guard:
        live = OPERATOR.approvals()
        if not live:
            return "Nothing approved for the operator right now."
        return "Approved for the operator, once each:\n" + "\n".join(
            f"• `{a['guard']} {a['item']}` — {fmt_age(a['at'])}" for a in live)
    OPERATOR.approve(guard, item, by=user)
    log.info("operator approval: %s %s by %s", guard, item, user)
    return (f":white_check_mark: The operator may do this once, within a day: "
            f"{operator_role.GUARDS[guard]} — `{item}`.")


def register_mini() -> dict | None:
    """Make the pseudo-project "mini" a real, repo-less project, if absent.

    Health files the machine's own items (credentials, disk) under it; as a
    name with no record it rendered nowhere and a reply to one ran in the
    scratch folder. Its home is Silkworm's checkout, where the credential and
    disk tooling lives. Created once, at startup; an existing record -- its
    scope included -- is never touched."""
    try:
        made = project_store.register_if_absent(
            health_probes.MINI["slug"], health_probes.MINI["title"], {"cwd": str(BASE_DIR)})
    except Exception:
        log.exception("could not register the %s project", health_probes.MINI["slug"])
        return None
    if made:
        log.info("registered project %s (%s) at %s", made["slug"], made["title"], BASE_DIR)
    return made


def file_operator_sweep(now: datetime, digest_missed: bool = False) -> str:
    """File today's sweep as a wake-up on the operator's thread. Its id.

    `digest_missed`: today's digest never posted, and the sweep has stopped
    waiting for it. Said in the title and the goal, so the skip is visible on
    the board and the operator can mention it, not only in the log."""
    thread = OPERATOR.thread()
    goal = operator_role.SWEEP_GOAL.format(bin=SILKWORM_BIN)
    title = f"Operator sweep {now:%Y-%m-%d}"
    if digest_missed:
        goal += ("\n\nNote: today's digest did not post (it was due before this "
                 "sweep). Say so in your message, and check the bot log for why.")
        title += " (no digest)"
    task = task_store.create(
        goal,
        title=title,
        role=operator_role.ROLE, state=tasks.QUEUED, driver="queue",
        # The wake lane's source: it is the operator's conversation resuming,
        # in its own thread and directory, not work of its own.
        source=tasks.WAKE_SOURCE, source_ref=operator_role.SWEEP_REF,
        thread=thread, isolate=False, scope={"cwd": str(BASE_DIR)})
    OPERATOR.mark_sweep(now, task["id"])
    log.info("filed the operator's sweep %s on %s", task["id"], thread)
    return task["id"]


def _operator_scheduler() -> None:
    """File the operator's daily sweep once a day, after the digest -- the same
    wall-clock catch-up as nightly ideation and the digest."""
    if OPERATOR_SWEEP_AT.lower() in digest.OFF:
        log.info("operator sweep off (OPERATOR_SWEEP_AT=%s)", OPERATOR_SWEEP_AT or '""')
        return
    try:
        at = projects.parse_at(OPERATOR_SWEEP_AT)
    except ValueError as e:
        log.error("operator sweep off: OPERATOR_SWEEP_AT %s", e)
        return
    time.sleep(150)                     # after startup recovery, and the digest's beat
    while True:
        try:
            now = datetime.now()
            digest_on = DIGEST_AT.lower() not in digest.OFF
            last_on = digest.Schedule(DIGEST_STATE).last_on
            health_on = health_enabled()
            if HEALTH_BUSY.is_set():
                # A pass under way (a late restart, past the grace): this
                # morning's results are minutes off, so the sweep waits for them.
                time.sleep(60)
                continue
            if OPERATOR.sweep_due(now, at, last_on, digest_on,
                                  health_last_on=HEALTH.pass_on() if health_on else "",
                                  health_on=health_on):
                missed = OPERATOR.digest_missed(now, last_on, digest_on)
                if missed:
                    log.warning("today's digest has not posted %d min after the "
                                "operator sweep time; sweeping without it",
                                operator_role.DIGEST_GRACE_MIN)
                file_operator_sweep(now, digest_missed=missed)
        except Exception:
            log.exception("operator scheduler failed")
        time.sleep(300)


def _board_loop() -> None:
    """Keep the board message current. It redraws only when what it shows has
    changed (or its relative times have gone stale), so this is cheap."""
    while True:
        try:
            BOARD.sync(app.client)
        except Exception:
            log.exception("board sync failed")
        time.sleep(BOARD_POLL_S)


def _task_scheduler() -> None:
    """Requeue what a restart interrupted, then keep the board honest.

    Two jobs on one beat: retries whose time has come, and tasks waiting on a
    blocker that has already ended -- which are waiting for nothing, in a state
    that shows up nowhere.

    Deliberately one thread rather than one per worker: `blocked -> queued` is
    a state transition, and several workers racing to make the same one would
    have all but the first refused, filling the log with noise about nothing.
    """
    try:
        moved = task_store.requeue_interrupted(skip=set(ADOPTING_TASKS))
        if moved:
            log.info("requeued %d task(s) interrupted by a restart", moved)
    except Exception:
        log.exception("closing out interrupted tasks failed")
    try:
        restore_limit_hold()
    except Exception:
        log.exception("could not restore the usage-limit hold")
    try:
        # Titles and goals filed with the operator's "--by operator" still on
        # them, from before `silkworm task` took --by. Idempotent.
        cleaned = task_store.strip_leaked_flags()
        if cleaned:
            log.info("took a leaked --by off %d task(s): %s", len(cleaned),
                     ", ".join(cleaned))
    except Exception:
        log.exception("cleaning leaked --by from task titles failed")
    try:
        # A landing runs on a daemon thread, which a restart ends mid-merge. Its
        # marker is durable, so without this the board keeps saying "landing…"
        # about something that stopped days ago.
        clear_interrupted_landings()
    except Exception:
        log.exception("clearing interrupted landings failed")
    try:
        # A project's suite runs in its own session, so the restart that
        # ended the bot waiting on it did not end it. Nothing will read its
        # result or stop it at its timeout, and it holds its project's lock.
        ended = verify.end_abandoned()
        if ended:
            log.info("stopped test runs a restart left behind: %s", ", ".join(ended))
    except Exception:
        log.exception("stopping test runs left by a restart failed")
    try:
        # A press on the plan's card runs on a daemon thread too: what a
        # restart cut off is said to be, not left "running…" on the card.
        cut = OPERATOR.clear_interrupted_results()
        if cut:
            log.info("plan entries cut off by a restart: %s", ", ".join(map(str, cut)))
    except Exception:
        log.exception("clearing interrupted plan entries failed")
    # After the requeue, not before: a reviewer the restart is about to put
    # back in the queue has not stranded its parent, and auditing first would
    # say it had.
    while True:
        try:
            for tid in task_store.due_retries(time.time()):
                task_state(tid, tasks.QUEUED, "retry time reached")
            # A failing base is watched for the commit that fixes it: nothing
            # else would ask, since its implementor work is not being started.
            probe_failing_bases()
            # And a failing checkout for the moment it passes, or is closed.
            probe_failing_checkouts()
            # A landing held for a task it carries, once that task has landed
            # -- by its own landing (which releases it at once), by hand, or
            # across a restart.
            release_held_stacked()
            # Anything waiting on a task that ended is waiting for nothing.
            # Released here as well as when the blocker ends, so a task
            # stranded by a crash in between still reaches the board.
            task_store.release_stranded()
            # A review whose task has ended reviews nothing, and a failed one
            # sat in Needs you offering Retry for three weeks after its parent
            # was cancelled. Closed as a parent ends (TaskStore._close_reviews);
            # this pass, first run at startup, is for the ones that ended
            # before that rule, across a crash, or were filed just after.
            task_store.close_orphaned_reviews()
        except Exception:
            log.exception("task scheduler iteration failed")
        time.sleep(TASK_POLL_S)


def hold_unsupervised(task: dict) -> bool:
    """Refuse to run an implementor task for a project not ready for it.

    Checked here, where the queue starts work, rather than at each of the
    places a task can be created -- filed from a conversation, the dashboard,
    an accepted proposal, a retry, a send-back, a review's follow-up. One gate
    nothing can route around. It goes to needs_input with the reason, so it
    is on the board rather than silently parked.
    """
    if task.get("role") != "implementor":
        return False
    why = projects.unready(project_store.get(task.get("project") or ""))
    if not why:
        return False
    name = task.get("project") or "a task with no project"
    task_state(task["id"], tasks.NEEDS_INPUT, f"not run: {name} {why}"[:160])
    tell_thread(task.get("thread", ""),
                f":no_entry: Not run: `{name}` {why}. Configure it, then retry; "
                f"or run this one in a conversation, where you can see it.")
    return True


def lane_filter(lane: str) -> dict:
    """What a worker in `lane` may claim, as keyword arguments to claim().

    The review lane takes reviews and nothing else; the wake lane takes
    scheduled wake-ups and nothing else. The task workers take everything
    else -- and either of those too when its lane is switched off, or they
    would never run at all. A conversation turn the usage limit parked comes
    back through the wake lane too (tasks.quick_lane): you are waiting on its
    reply. Other quota retries -- work -- stay in the task lane.
    """
    if lane == "review":
        return {"only_roles": REVIEW_ROLES}
    if lane == "wake":
        return {"wakeups": True}
    out = {"except_roles": REVIEW_ROLES} if REVIEW_WORKERS > 0 else {}
    if WAKE_WORKERS > 0:
        out["wakeups"] = False
    return out


def busy_threads() -> set:
    """Threads with a turn running now, queue task or not.

    claim() already skips threads a queue task is running on, but a live Slack
    turn is no queue task: it only holds the thread's lock. A wake-up claimed
    under one would sit on that lock holding the wake lane, so every other
    thread's wake-up waited on this one's conversation.
    """
    with _thread_locks_guard:
        held = {k for k, lk in _thread_locks.items() if lk.locked()}
    return held | set(RUNNING)


def wake_skip() -> set:
    """Threads whose wake-up the wake lane must leave for now.

    Its own thread mid-turn (busy_threads), and also its checkout held: a
    wake-up runs in the thread's own directory, not a worktree, so
    execute_task takes repo_guard on it -- and a landing holds that for two
    full suite runs. Claimed anyway, it would park the lane's one worker on
    that lock while every other thread's wake-up waited behind it.
    """
    skip = busy_threads()
    for r in task_store.by_state(tasks.QUEUED):
        thread = r.get("thread")
        if not tasks.quick_lane(r) or not thread or thread in skip:
            continue
        lk = _repo_lock((r.get("scope") or {}).get("cwd") or CLAUDE_CWD)
        if lk is not None and lk.locked():
            skip.add(thread)
    return skip


def _task_worker(n: int, lane: str = "task") -> None:
    """Claim and run queued work, alongside the other workers.

    Safe to run several of these because the pieces underneath were built for
    it: `claim` selects and transitions under one lock, so no two workers get
    the same task, and every queued task works in its own git worktree, so no
    two of them share a checkout.

    A task waiting on its reviewer does not hold a worker -- the review is
    enqueued as its own task and the implementor parks in `blocked` -- so
    workers cannot all end up waiting on each other.

    Three lanes run this: the task workers, the review lane (see
    REVIEW_WORKERS) and the wake lane (WAKE_WORKERS), which differ only in
    what they may claim. All stop for
    the same hold and the same drain -- a quota wall kills a review exactly as
    it kills anything else, and a restart must wait for a review too.
    """
    claim_filter = lane_filter(lane)
    while True:
        try:
            # A run the last process started, taken over: before anything is
            # claimed, and whatever the hold or a drain says -- it is running
            # already, and this lane's worker is what it ran on.
            adopted = take_adopted(lane)
            if adopted:
                try:
                    execute_task(*adopted)
                finally:
                    meta = (adopted[1] or {}).get("meta") or {}
                    adopt_done(meta.get("key") or "", adopted[0].get("id") or "")
                continue
            # Held while something global (quota, overload) is killing turns.
            # Claiming anyway fails the next task the same way in seconds --
            # a fresh worktree each, parked unrun -- until the queue is empty.
            held = RUNNER_HOLD.remaining()
            if held:
                time.sleep(min(held, TASK_POLL_S))
                continue
            # Draining for a restart: what is running finishes, nothing new
            # starts, so the restart has nothing left to kill.
            draining = DRAIN.remaining()
            if draining:
                time.sleep(min(draining, TASK_POLL_S))
                continue
            # The wake lane waits for its own thread only: one mid-turn, or
            # whose checkout is held, is skipped, not claimed and waited on.
            busy = {"skip_threads": wake_skip()} if lane == "wake" else {}
            # No new implementor work where the base fails its own tests: it
            # would only be held for them. See basered.py.
            red = basered.failing(project_store) if lane == "task" else set()
            # Except work filed from the base-red item itself: that is the fix.
            task = task_store.claim(**claim_filter, **busy, hold_implementors=red,
                                    fixes_from={basered.SOURCE})
            if task and hold_unsupervised(task):
                continue
            if task:
                execute_task(task)
                continue           # drain without waiting, unless that closed the hold
        except Exception:
            log.exception("%s worker %d failed", lane, n)
        time.sleep(TASK_POLL_S)


#: How often to re-check for orphaned turns after the startup pass.
RECOVERY_SWEEP_S = 120


def lane_of(task: dict) -> str:
    """The lane whose worker would have claimed `task` (lane_filter's rule,
    the other way round)."""
    if REVIEW_WORKERS > 0 and (task.get("role") or "") in REVIEW_ROLES:
        return "review"
    if WAKE_WORKERS > 0 and tasks.quick_lane(task):
        return "wake"
    return "task"


def take_adopted(lane: str):
    """The next adopted run for a worker of `lane`, as execute_task's
    arguments, or None."""
    with _adopt_lock:
        for i, (ln, task, rec) in enumerate(ADOPT_QUEUE):
            if ln == lane:
                del ADOPT_QUEUE[i]
                return task, rec
    return None


def adopt_runs(runs_dir: Path | None = None) -> dict:
    """Take over the runs the previous process left: the restart is not the
    end of the turns that were running when it came.

    Every claude child writes to a file (claude_runner's spool) and runs in
    its own process group, so a restart -- a deploy, a crash -- leaves it
    working and its output readable. Each record left in the spool is a run
    nobody finished reading. Its task says who it was:

    - a conversation turn (its handler was a Slack or dashboard message): the
      turn is run again from handle_prompt, on a thread of its own, with the
      run read from its file instead of started -- so the reply goes into the
      placeholder it already has, the task closes once, and the thread's
      lock is held until it has;
    - a queued task or a wake-up: queued for the first worker of its lane,
      which runs execute_task the same way, before claiming anything new --
      verification, review and landing follow as for any run.

    A run whose child has finished meanwhile is taken over all the same: its
    whole answer is in the file. A record whose task is no longer running
    (cancelled, or gone) is dropped. Runs synchronously, before recovery and
    the requeue start: both must already know which turns are taken.
    Returns {"prompts": [...], "tasks": [...], "dropped": n}.
    """
    out = {"prompts": [], "tasks": [], "dropped": 0}
    # Output no record names is from a run nobody can take over (its bot
    # died before recording it): recovery has its transcript, so it goes.
    claude_runner.sweep_strays(runs_dir or RUNS_DIR)
    for rec in claude_runner.list_runs(runs_dir or RUNS_DIR):
        meta = rec.get("meta") or {}
        tid = meta.get("task") or ""
        task = task_store.get(tid) if tid else None
        if not task or task.get("state") != tasks.RUNNING or not meta.get("key"):
            log.info("dropping the record of run %s (task %s is %s)", rec.get("id"),
                     tid or "?", (task or {}).get("state") or "gone")
            claude_runner.remove_run(rec)
            out["dropped"] += 1
            continue
        alive = claude_runner.run_alive(rec)
        with _adopt_lock:
            ADOPTING_TASKS[tid] = meta["key"]
            ADOPTING_KEYS.add(meta["key"])
        if meta.get("kind") == "prompt":
            event = {**(meta.get("event") or {}), "_adopt": rec}
            event.setdefault("channel", meta["key"].split(":", 1)[0])
            event.setdefault("ts", task.get("source_ref") or meta["key"].split(":", 1)[1])

            def run(ev=event, key=meta["key"], tid=tid):
                try:
                    handle_prompt(ev, *_noted(ev))
                except Exception:
                    log.exception("taking over the turn on %s failed", ev.get("channel"))
                finally:
                    adopt_done(key, tid)
            threading.Thread(target=run, daemon=True, name=f"adopt-{tid}").start()
            out["prompts"].append(tid)
        else:
            with _adopt_lock:
                ADOPT_QUEUE.append((lane_of(task), task, rec))
            out["tasks"].append(tid)
        log.info("took over %s %s on %s (pid %s, %s)", meta.get("kind") or "task", tid,
                 meta["key"], rec.get("pid"), "running" if alive else "finished meanwhile")
    ADOPTED.update(out)
    return out


#: What adopt_runs took over at startup, for /status and the deploy's report.
ADOPTED: dict = {}


def run_recovery(wait_s: int | None = None, skip=None) -> dict:
    """Finish turns no live handler is driving any more.

    Runs at startup and then periodically. The startup pass alone is not
    enough: a turn still running when it fires is left pending, and nothing
    later would ever deliver its reply -- so restarting during a long turn
    silently swallowed the answer.
    """
    # A rescued reply is the transcript's words: never a note as well.
    def finalize(channel: str, thread_ts: str, ts: str, text: str) -> None:
        parts = chunk(to_mrkdwn(text))
        with localslack.quiet():
            app.client.chat_update(channel=channel, ts=ts, text=parts[0])
            for part in parts[1:]:
                app.client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=part)

    def say(channel: str, thread_ts: str, text: str) -> None:
        with localslack.quiet():
            for part in chunk(to_mrkdwn(text)):
                app.client.chat_postMessage(channel=channel, thread_ts=thread_ts, text=part)

    def reactions_for(channel: str, thread_ts: str, msg_ts):
        return ThreadReactions(app.client, channel, thread_ts, msg_ts)

    def on_outcome(key: str, recovered: bool) -> None:
        # A rescued reply means the turn actually succeeded, so its task should
        # say so. Without this every restart would file a false failure into
        # the "needs you" list, which is the noise that kills the board.
        tid = inline_task_for(key)
        if tid:
            task_state(tid, tasks.DONE if recovered else tasks.FAILED,
                       "recovered after a restart" if recovered
                       else "interrupted, produced no reply")

    kwargs = {} if wait_s is None else {"wait_s": wait_s}
    # A turn taken over (adopt_runs) is its handler's to finish, not recovery's.
    skip = set(skip or ()) | set(ADOPTING_KEYS)
    return recovery.recover(store, finalize=finalize, reactions_for=reactions_for,
                            say=say, on_outcome=on_outcome, skip=skip, **kwargs)


def inline_task_for(key: str) -> str | None:
    """The in-flight Slack-driven task for a thread, if there is one."""
    for tid, rec in task_store.all().items():
        if (rec.get("thread") == key and rec.get("state") == tasks.RUNNING
                and rec.get("driver") == "inline"):
            return tid
    return None


def repair_thread_cwds() -> int:
    """Repoint threads whose working directory has gone away.

    A turn that ran in a worktree used to leave that path as the thread's home,
    and a released worktree then broke every later message in it -- permanently,
    with nothing connecting the failure to the task that caused it. That bug is
    fixed, but 24 threads were already carrying dead paths, and a directory can
    always be moved or deleted by hand.

    Prefers the project's own directory, then the repository the worktree came
    from, then the default. Only ever runs when the recorded path is gone, so a
    thread deliberately pointed somewhere unusual is left alone.
    """
    fixed = 0
    for key, entry in store.all().items():
        cwd = entry.get("cwd")
        if not cwd or Path(cwd).is_dir():
            continue
        target = ""
        scoped = project_store.scope_for(entry.get("project") or "")
        if scoped.get("cwd") and Path(scoped["cwd"]).is_dir():
            target = scoped["cwd"]
        elif Path(cwd).parent == worktrees.ROOT:
            # ".../<repo>--<task>", ".../<repo>--land--<task>", "--review--"
            repo = Path(cwd).name.split(worktrees.SEP, 1)[0]
            guess = Path.home() / "workspace" / repo
            if guess.is_dir():
                target = str(guess)
        if not target:
            target = str(CLAUDE_CWD)
        store.update(key, cwd=target)
        log.info("thread %s pointed at a missing %s; now %s", key, cwd, target)
        fixed += 1
    return fixed


def close_out_orphans() -> None:
    """Settle inline tasks no handler in this process will ever drive.

    An inline task is driven by the Slack handler that created it, and that
    handler died with the previous process. Runs *before* recovery rather than
    after: the startup pass can wait an hour on a live child, and these records
    would claim work was in flight the whole time.

    Anything recovery is about to resolve is left alone -- but only the one
    turn it is about to resolve. Skipping every task on a thread that has a
    pending marker left a task stuck in `running` for sixteen hours: the
    conversation carried on, so the thread always had a marker, and the marker
    belonged to a newer turn each time. The marker names the live turn by its
    message, so match on that instead of on the thread.
    """
    live = {k: (e.get("pending") or {}).get("msg_ts")
            for k, e in store.all().items() if e.get("pending")}
    for tid, rec in task_store.all().items():
        if rec.get("driver") != "inline" or tid in ADOPTING_TASKS:
            continue                    # taken over: its handler is running again
        thread = rec.get("thread")
        if thread in live and rec.get("source_ref") == live[thread]:
            continue                    # this is the turn recovery will finish
        if rec.get("state") == tasks.RUNNING:
            task_state(tid, tasks.FAILED, "interrupted by a restart")
        elif rec.get("state") == tasks.QUEUED:
            # Never started, and its handler is gone -- but the work is still
            # wanted, so hand it to the queue runner rather than dropping it.
            #
            # Cancelling it and trusting the backfill was wrong. The backfill
            # keys on a single high-water mark, and messages are not processed
            # in arrival order: one that queued behind another, then died in a
            # restart, is invisible the moment any later message has run. That
            # silently lost real messages -- exactly the "3 deep and some go
            # missing" symptom. The record already holds the goal, thread and
            # project, so nothing needs to be recovered from Slack at all.
            #
            # Only *who* runs it changes. Where it runs is on the record
            # (`isolate`), so this cannot move a conversation about your
            # uncommitted edits into a worktree that does not have them.
            task_store.update(tid, driver="queue")
            log.info("task %s handed to the runner (its Slack handler is gone)", tid)


def _recoverer() -> None:
    try:
        n = repair_thread_cwds()
        if n:
            log.info("repointed %d thread(s) whose directory had gone", n)
    except Exception:
        log.exception("repairing thread working directories failed")
    try:
        close_out_orphans()
    except Exception:
        log.exception("closing out orphaned inline tasks failed")
    try:
        run_recovery()
    except Exception:
        log.exception("startup recovery failed")


def live_worktree_tasks() -> set:
    """Task ids whose isolated checkout must survive this sweep.

    Not just `running`. A task leaves that state the moment anything happens to
    it -- a cancel, a failure, a review gate -- while its checkout may still be
    the only place its work exists, and the child may still be in it. Keeping
    only `running` meant a cancel handed the very next sweep a live worktree to
    tidy away; a task that had just committed and was running its tests looked
    clean for minutes at a time, so the dirty check saved nothing.

    So: anything with a child of ours in it, plus anything that has not reached
    a terminal state. A finished or cancelled task has had its checkout
    released the ordinary way, and one still on disk for it really is litter.
    """
    live = ({tid for tid, r in task_store.all().items()
             if r.get("state") not in tasks.TERMINAL}
            | set(RUNNING_TASKS)
            # A landing under way: its `land` checkout is in use for as long
            # as the landing is -- up to ci.DEADLINE_S of CI wait besides the
            # suite runs -- and the task it lands is usually done already.
            | set(_landing_now))
    # And a review's checkout is keyed by the task it is reviewing, not by
    # itself, because the work in it is that task's. Cancelling a parent
    # mid-review is legal and drops it from the set above -- which would hand
    # the sweep the directory its reviewer is currently standing in.
    live |= {(task_store.get(t) or {}).get("parent") or "" for t in RUNNING_TASKS}
    return live - {""}


def _worktree_sweeper() -> None:
    """Remove isolated checkouts no live task owns.

    A restart orphans whatever was running, and an orphaned worktree is
    invisible: it costs disk and clutters `git worktree list` while looking
    like nothing at all. Dirty ones are always kept -- unfinished work is
    still work, and it is reported rather than tidied away.

    What is left to sweep, once live_worktree_tasks() has had its say, is
    checkouts belonging to tasks that are finished or that no longer exist at
    all. A restart-orphaned one is requeued rather than swept, and the next
    attempt picks the same checkout back up -- which is the better outcome
    anyway, since the work is already in it.
    """
    while True:
        # A project can become ready, or move its checkout, by more routes than
        # the ones that call this directly (a !project rebinding, a hand-edited
        # projects.json, a hook someone deleted). Idempotent, so repeating it
        # here bounds how long any of those leaves a repo unguarded.
        install_git_guards()
        try:
            n = worktrees.sweep(keep=live_worktree_tasks())
            if n:
                log.info("swept %d orphaned worktree(s)", n)
        except Exception:
            log.exception("worktree sweep failed")
        # Its own try: a repository git chokes on must not stop the worktree
        # sweep above from running next time, or the other way round.
        #
        # Under the landing guard, so no landing can start part-way through,
        # and skipping every one already running: Approve lands a task that is
        # already `done`, and its branch is not litter until that finishes.
        try:
            with _landing_guard:
                records = task_store.all().values()
                busy = set(_landing_now) | {
                    r.get("id") for r in records
                    if ((r.get("result") or {}).get("landing") or {}).get("stage")
                    == LANDING_UNDERWAY}
                branches.prune_merged(records, skip=busy,
                                       scope_for=project_store.scope_for)
        except Exception:
            log.exception("merged-branch prune failed")
        time.sleep(1800)


def _recovery_sweeper() -> None:
    """Collect orphaned turns as their children finish, for as long as we run.

    Its own thread, not a tail on the startup pass: that pass waits up to an
    hour on a live child, and a sweep sitting behind it would not engage until
    the very outage it exists to shorten was over. Running alongside is safe
    because recovery claims a thread before resolving it, so the two passes
    cannot both deliver the same reply.

    wait_s=0 collects only children that have already exited. Turns this
    process is running are skipped outright: their marker belongs to a live
    handler that will clear it.
    """
    while True:
        time.sleep(RECOVERY_SWEEP_S)
        try:
            stats = run_recovery(wait_s=0, skip=set(RUNNING))
            if stats.get("recovered") or stats.get("interrupted"):
                log.info("recovery sweep: %s", stats)
        except Exception:
            log.exception("recovery sweep failed")


def reap_runaways(max_age_s: float) -> int:
    """Kill claude children that have outlived any plausible turn.

    A turn's deadline lives in a threading.Timer inside this process, so a
    child orphaned by a restart has no deadline at all and can run forever --
    holding its thread's pending marker open and its lock unreleasable. Turns
    this process is actually running are left alone; they have their timer.
    """
    killed = 0
    for key, entry in store.all().items():
        pending = entry.get("pending")
        if not pending or key in RUNNING or key in ADOPTING_KEYS:
            continue
        started = pending.get("started", "")
        try:
            age = (datetime.now(timezone.utc)
                   - datetime.fromisoformat(started.replace("Z", "+00:00"))).total_seconds()
        except (TypeError, ValueError):
            continue
        if age < max_age_s:
            continue
        sid = pending.get("session_id") or entry.get("session_id") or ""
        pids = procs.session_pids(sid)
        if not pids:
            continue
        log.warning("reaping runaway turn on %s (session=%s, running %.1fh)",
                    key, sid[:8], age / 3600)
        store.add_event(key, "reaped", f"runaway turn killed after {age / 3600:.1f}h")
        for pid in pids:
            try:
                os.killpg(os.getpgid(pid), signal.SIGTERM)
            except OSError:
                pass
        time.sleep(5)
        for pid in pids:
            if _alive(pid):
                try:
                    os.killpg(os.getpgid(pid), signal.SIGKILL)
                except OSError:
                    pass
        killed += 1
    return killed


def _watchdog() -> None:
    # Generous: a legitimate long turn must never be mistaken for a runaway.
    # Keyed off the idle limit rather than the absolute cap, which is now
    # normally 0 -- deriving a bound from that would have made it a flat hour
    # and started reaping orphaned children in the middle of real work.
    bound = max(CLAUDE_IDLE_TIMEOUT * 2, CLAUDE_TIMEOUT * 2, 3600)
    while True:
        time.sleep(300)
        try:
            reap_runaways(bound)
        except Exception:
            log.exception("watchdog sweep failed")


def correct_costs_once(marker: Path | None = None) -> dict | None:
    """Correct the costs recorded while resumed turns reported running totals.

    Once: the marker file says it has run, and what it did. It is idempotent
    anyway -- see turncost.plan -- so a lost marker repeats a no-op, never a
    second correction. Through the stores, never by editing their files: the
    stores hold the state in memory and would write the edit back over.
    Runs before anything that could record a turn, so no new figure is
    measured from a session total the correction has not yet recorded.
    Never raises: a failure here must not keep the bot from starting. If the
    correction fails, the session totals it would have seeded are still
    recorded (turncost.seed), so new turns are measured right meanwhile.
    """
    marker = marker or COST_CORRECTION_FILE
    if marker.exists():
        return None
    try:
        summary = turncost.correct(task_store, store)
        log.info("cost correction: %d task(s) changed; tasks $%.2f -> $%.2f, "
                 "threads $%.2f -> $%.2f", summary["tasks_changed"],
                 summary["tasks_before"], summary["tasks_after"],
                 summary["threads_before"], summary["threads_after"])
        jsonstore.save(marker, dict(summary, at=time.time(),
                                    cutoff=turncost.CUTOFF))
        return summary
    except Exception:
        log.exception("cost correction failed; it will be tried at next start")
    # Without each session's last total, every thread's first resumed turn
    # would be charged that session's whole running total until a restart
    # retried. Seeding never overwrites a newer total, so it is safe alone.
    try:
        n = turncost.seed(task_store, store)
        log.info("cost correction failed; seeded the session totals of %d thread(s)", n)
    except Exception:
        log.exception("seeding session totals failed too")
    return None


def _sweep_pass() -> None:
    """Six-hourly tidy: empty session husks, finished tasks, yesterday's
    outboxes, and artifacts past their retention (artifacts.py).

    Threads are retired by hiding them, not by being deleted out from under
    you -- so the first step only removes records with nothing in them and no
    task pointing at them. See SessionStore.forget_empty.

    Every step is guarded, and separately. Only the compaction used to be, and
    the other two raise for real: the session step ends in a jsonstore save
    that a full or read-only disk fails, and `iterdir()` then `stat()` races
    the outbox directories turns create while this walks them. Either one
    ended the thread -- the only caller of forget_empty() and
    compact_older_than() -- so tasks.json would have grown forever with nothing
    in the log to say it had stopped being tidied. Separately rather than as
    one block because these are unrelated jobs: a sessions.json that cannot be
    written must not be the reason tasks.json never compacts again.
    """
    try:
        referenced = {r.get("thread") for r in task_store.all().values() if r.get("thread")}
        gone = store.forget_empty(SESSION_MAX_AGE_DAYS, keep=referenced)
        if gone:
            log.info("forgot %d empty session record(s) older than %sd: %s",
                     len(gone), SESSION_MAX_AGE_DAYS, ", ".join(gone))
    except Exception:
        log.exception("forgetting empty sessions failed")
    try:
        task_store.compact_older_than(TASK_COMPACT_AFTER_DAYS)
    except Exception:
        log.exception("compacting finished tasks failed")
    try:
        for orphan in OUTBOX_ROOT.iterdir():
            try:
                stale = orphan.is_dir() and orphan.stat().st_mtime < time.time() - 86400
            except OSError:
                continue          # created or removed under us mid-walk; not ours
            if stale:
                shutil.rmtree(orphan, ignore_errors=True)
    except Exception:
        log.exception("sweeping old outboxes failed")
    try:
        doomed = artifacts.plan(ARTIFACTS_ROOT, store.all(), ARTIFACT_MAX_AGE_DAYS)
        if doomed and ARTIFACT_PRUNE:
            n, freed = artifacts.apply(doomed, store)
            log.info("pruned %d artifact(s), %.1fMB", n, freed / 1e6)
        elif doomed:
            log.info("artifact retention is off (ARTIFACT_PRUNE); it would remove %s",
                     artifacts.summary(doomed))
    except Exception:
        log.exception("pruning artifacts failed")


def _sweeper() -> None:
    while True:
        try:
            _sweep_pass()
        except Exception:
            # Nothing above should reach here; this is so that whatever is
            # added to the pass next still costs one round rather than the
            # thread, the way every sibling loop in this file is written.
            log.exception("sweep pass failed")
        time.sleep(6 * 3600)


def _harvester() -> None:
    if HARVEST_INTERVAL_H <= 0:
        return
    time.sleep(120)  # let the bot settle after boot before the first pass
    while True:
        try:
            run_harvest()
        except Exception:
            log.exception("scheduled harvest failed")
        time.sleep(HARVEST_INTERVAL_H * 3600)


if __name__ == "__main__":
    correct_costs_once()
    reconcile_checkouts()
    install_git_guards()
    register_mini()
    # Before anything that settles what the last process left: the runs it
    # was reading are taken over, and recovery, the requeue and the orphan
    # close-out leave those alone.
    try:
        _took = adopt_runs()
        if _took["prompts"] or _took["tasks"]:
            log.info("took over %d turn(s) and %d task run(s) from before the restart",
                     len(_took["prompts"]), len(_took["tasks"]))
    except Exception:
        log.exception("taking over the previous process's runs failed")
    # Every long-lived loop is started through daemons.start, so /status can
    # tell when one has stopped. forever=False marks a startup pass that is
    # meant to finish; a feature switched off in .env returns at once on
    # purpose, so its loop is only expected to persist when it is switched on.
    # Background: an orphaned turn may still be writing, so this waits on it.
    daemons.start(_recoverer, "recoverer", forever=False)
    # Quiet hours that held notifications across this restart still end in
    # their summary.
    PUSH.resume()
    daemons.start(_recovery_sweeper, "rsweep")
    daemons.start(_worktree_sweeper, "wtsweep")
    daemons.start(_sweeper, "sweeper")
    daemons.start(_watchdog, "watchdog")
    if SLACK_ENABLED:
        # Reads Slack's history for what Socket Mode never delivered.
        daemons.start(_backfiller, "backfill", forever=False)
    daemons.start(_project_filer, "filer", forever=False)
    daemons.start(_task_scheduler, "tsched")
    if SLACK_ENABLED:
        # The board is a Slack channel's message; the dashboard is its own.
        daemons.start(_board_loop, "board")
    for _i in range(max(1, TASK_WORKERS)):
        daemons.start(_task_worker, f"task{_i}", args=(_i,))
    for _i in range(max(0, REVIEW_WORKERS)):
        daemons.start(_task_worker, f"review{_i}", args=(_i, "review"))
    for _i in range(max(0, WAKE_WORKERS)):
        daemons.start(_task_worker, f"wake{_i}", args=(_i, "wake"))
    daemons.start(_email_watcher, "email", forever=bool(GMAIL_USER and GMAIL_APP_PASSWORD))
    daemons.start(_inbound_poller, "inbound", forever=PUBLISHING_INBOUND)
    daemons.start(_credential_watcher, "creds")
    daemons.start(_ideation_scheduler, "ideate")
    daemons.start(_digest_scheduler, "digest",
                  forever=DIGEST_AT.lower() not in digest.OFF)
    daemons.start(_operator_scheduler, "operator",
                  forever=OPERATOR_SWEEP_AT.lower() not in digest.OFF)
    daemons.start(_harvester, "harvester", forever=HARVEST_INTERVAL_H > 0)
    daemons.start(_health_scheduler, "health", forever=health_enabled())
    daemons.start(_publishing_events, "pubevents",
                  forever=pubevents.enabled(PUBLISHING_EVENTS))
    daemons.start(_health_monitor, "monitor",
                  forever=HEALTH is not None and not monitor.parse_off(HEALTH_MONITOR))
    log.info("workspace=%s approval_mode=%s allowlist=%s channel_dirs=%d",
             CLAUDE_CWD, CLAUDE_APPROVAL_MODE,
             ",".join(ALLOWED_USERS) or "(everyone)", len(CHANNEL_DIRS))
    # Logged because "is the new limit actually in effect" is otherwise only
    # answerable by reading .env and trusting that the service was restarted.
    log.info("turn limits: cap=%s idle=%ds · task workers: %d · review workers: %d"
             " · wake workers: %d",
             f"{CLAUDE_TIMEOUT}s" if CLAUDE_TIMEOUT else "none",
             CLAUDE_IDLE_TIMEOUT, TASK_WORKERS, REVIEW_WORKERS, WAKE_WORKERS)
    # The resolved schedule, for the same reason: "when does health run now?"
    # answered by what this process read, not by what .env says.
    log.info("health checks: %s", HEALTH_SCHEDULE if HEALTH is not None
             else "off: health.json cannot be read")
    log.info("health monitor: %s", "off" if HEALTH is None or monitor.parse_off(HEALTH_MONITOR)
             else "continuous: " + ", ".join(f"{c} every {a // 60}/{b // 60} min"
                                             for c, (a, b) in monitor.FAST.items())
             + " (market or nightly restart / otherwise)")
    if os.environ.get("HEALTH_EVERY") is not None:
        log.warning("HEALTH_EVERY=%s is no longer read: health runs once a day before "
                    "the operator's sweep (HEALTH_LEAD); remove it from .env",
                    os.environ.get("HEALTH_EVERY"))
    # Same reason as the line above, one level down: a landed fix is not a
    # running fix, and this is the only place the answer is written down at the
    # moment it is still true. Everything else asks git, which by then is
    # describing the checkout rather than the process.
    log.info("slack: %s", "on" if SLACK_ENABLED else "off (SLACK_ENABLED=0)")
    log.info("revision: %s%s on %s%s", REVISION["sha"][:8] or "unknown",
             " (dirty)" if REVISION["dirty"] else "",
             REVISION["branch"] or "detached HEAD", f" · {BASE_DIR}")
    if not SLACK_ENABLED:
        log.warning("Slack is off (SLACK_ENABLED=0): no Socket Mode connection, no Slack "
                    "posts or history reads; the dashboard is the interface")
        threading.Event().wait()
    if OFFLINE:
        log.warning("SILKWORM_OFFLINE: not connecting to Slack (boot smoke test)")
        threading.Event().wait()
    slack_handler = SocketModeHandler(app, os.environ["SLACK_APP_TOKEN"])
    daemons.start(_slack_watchdog, "slack-health", args=(slack_handler,))
    slack_handler.start()
