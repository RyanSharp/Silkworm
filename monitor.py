"""Continuous health: the cheap probes every few minutes, and what follows.

On 2026-12-16 at about 23:45 PT IB Gateway's API port went down and stayed
down for 17 hours: the trader's watchdog relaunched it every six minutes and
every relaunch failed. Silkworm's health checks ran once a day (health.py),
so it saw nothing until the next morning's pass -- after the open dispatch had
traded on stored closes -- and the operator only reported it. Before that,
from 2026-09-21, the trader's daily paper report had raised NameError at its
end every day; it still wrote its snapshot, so no staleness check failed.

This is the layer that keeps looking between those passes:

  1. Continuous checks. The cheap probes (FAST: the Gateway, dispatch
     freshness and live-quote share, the trader's own healthcheck, the
     report and its snapshot, new tracebacks in the trader's job logs, the
     bot and dashboard, the disk) run every couple of minutes while the
     market is open or Gateway is in its nightly restart, every few
     otherwise. The expensive daily checks (CI, App Store, backend drift) are
     untouched. A failure counts only once a second probe confirms it.
  2. Immediate escalation. A confirmed failure is recorded like the daily
     pass records one (health.record_result), so it opens the check's
     needs-you item and its phone notification -- through quiet hours for
     the URGENT kinds (push.URGENT: the Gateway, a missed dispatch) -- at
     once, and wakes the operator in its own thread with the evidence.
  3. Runbooks. Per check, what Silkworm does on its own at once (file a
     read-only diagnosis task, or a fix task carrying the traceback) and what
     only the owner can (logins, 2FA, live configuration). One incident --
     the Gateway down, and the dispatch that missed because of it -- files
     one task, and says in the operator's thread what was done.
  4. Crashes, not only staleness: health_probes.make_joblogs reads what the
     trader's job logs gained since the last probe.
  5. Recovery: when every check in an incident passes again, it says so once
     in the operator's thread and closes the incident.
  6. The network (netstate.py). On 2026-12-18 the router lost its internet
     three times; every probe that needs the internet fails then, and none of
     those failures is the thing it names. Each beat looks at the link, the
     internet by address and DNS first; while any is down, and for
     netstate.GRACE_S after, failures are held (not counted, not recorded) --
     the "network" check alone says what is wrong. When it is back, the
     outage is told once and everything is probed again at once.
  7. Self-heal before paging. A confirmed failure whose runbook has a `heal`
     (Tailscale serve gone or not answering: the `tailscale-on` op, the same
     `silkworm tailscale on` the owner would run -- serve only, tailnet only,
     never Funnel) is healed first and probed again; only a failure that
     outlives the heal opens its item and pages. Bounded: HEAL_GAP_S apart,
     HEAL_MAX times until the check passes.

Pure logic: the bot hands it the stores, the probes and callbacks, and runs
`tick()` on its own thread; tests replay recorded logs through it.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, time as dtime
from zoneinfo import ZoneInfo

import health
import netstate
import tasks

log = logging.getLogger("silkworm.monitor")

#: The checks run continuously: name -> (seconds between probes while active,
#: and otherwise). Everything else waits for the daily pass.
FAST = {
    "gateway": (120, 300),
    "dispatching": (120, 600),
    "joblogs": (120, 300),
    "healthcheck": (300, 900),
    "report": (300, 900),
    "silkworm": (120, 300),
    "disk": (600, 1800),
    "network": (60, 60),
    "tailscale": (120, 300),
}
#: Checks the network hold does not apply to: they are about the network.
NET_EXEMPT = ("network",)
#: DNS failing with the internet up is confirmed only after this long: at the
#: edges of an outage names fail for a minute while addresses already answer.
DNS_CONFIRM_S = 5 * 60
#: Self-heal bounds: never two heals of one check closer than this, and at
#: most HEAL_MAX until the check passes again.
HEAL_GAP_S = 10 * 60
HEAL_MAX = 3
#: After the grace, wait this long more before saying what the outage's held
#: checks say now: long enough for a real failure to confirm.
SETTLE_S = 5 * 60
#: How often the monitor's thread wakes to see what is due.
TICK_S = 60
#: A failure is confirmed by a second failing probe at least this much later.
CONFIRM_GAP_S = 90
#: A probe that failed once is looked at again this soon, not a full interval.
RECHECK_S = 100

#: The market: active from before the open dispatch to after the close one.
MARKET_TZ = ZoneInfo("America/New_York")
MARKET_HOURS = (dtime(8, 30), dtime(16, 30))
#: IB Gateway's nightly restart (local time): the port is down for a few
#: minutes every night, and that is not an incident.
NIGHTLY = (dtime(23, 30), dtime(0, 30))
#: Inside the nightly window, a down port is confirmed only once the
#: watchdog's relaunch has not brought it back after this long (a real login
#: takes up to ~150 s), after a second relaunch, or after NIGHT_MAX_S at all.
RELAUNCH_STUCK_S = 240
NIGHT_MAX_S = 15 * 60


# --- when ---------------------------------------------------------------------

def market_active(ts: float) -> bool:
    t = datetime.fromtimestamp(ts, MARKET_TZ)
    return t.weekday() < 5 and MARKET_HOURS[0] <= t.time() < MARKET_HOURS[1]


def nightly(ts: float, window=NIGHTLY) -> bool:
    t = datetime.fromtimestamp(ts).time()
    start, end = window
    return start <= t or t < end if start > end else start <= t < end


def active(ts: float) -> bool:
    """Whether a minute lost now costs something: the market open, or
    Gateway restarting for the night."""
    return market_active(ts) or nightly(ts)


def interval(check: str, ts: float) -> float:
    fast, slow = FAST.get(check, (300, 900))
    return fast if active(ts) else slow


# --- confirmation ---------------------------------------------------------------

#: A pending failure not seen again for this long is forgotten: a failure
#: hours ago and another now are two blips, not one confirmed failure.
STALE_PENDING_S = 15 * 60


def _gateway_lines(res: dict | None) -> bool:
    """A joblogs result whose every failure is the watchdog's lines in ibc.log."""
    parts = [p for p in ((res or {}).get("fingerprint") or "").split(",") if p]
    return bool(parts) and all(p.startswith("repeat:ibc.log:") for p in parts)


def confirmed(check: str, pending: dict, now: float, relaunches=None,
              res: dict | None = None) -> bool:
    """Whether a failure first seen at `pending["first"]` and seen
    `pending["count"]` times is real.

    Two failing probes CONFIRM_GAP_S apart, for every check. The Gateway's
    port inside its nightly restart needs more: that the watchdog's relaunch
    did not bring it back. `relaunches(since_ts)` -> the watchdog's relaunch
    times since then (epoch), or None when its log cannot be read."""
    first = pending.get("first")
    first = now if first is None else first
    count = int(pending.get("count") or 0)
    if count < 2 or now - first < CONFIRM_GAP_S:
        return False
    if check == "network":
        return now - first >= DNS_CONFIRM_S
    if not nightly(first):
        return True
    if check == "joblogs" and _gateway_lines(res):
        # The watchdog's own lines at the nightly restart: a single 'already
        # running' there is benign (2026-08-21); the Gateway check, which reads
        # the port, decides sooner whether this night is an incident.
        return now - first >= NIGHT_MAX_S
    if check != "gateway":
        return True
    if now - first >= NIGHT_MAX_S:
        return True
    got = relaunches(first - 300) if relaunches else None
    if not got:
        return False
    return len(got) >= 2 or now - max(got) >= RELAUNCH_STUCK_S


# --- runbooks ---------------------------------------------------------------------

#: Said to the diagnosis task and the operator: what is never theirs.
HANDS_OFF = ("Change nothing: do not kill, start or relaunch any process, log in, "
             "edit .env, launchd jobs or any configuration, or touch the trader's live "
             "trading code -- those are the owner's.")


def _evidence(rec: dict) -> str:
    ev = "\n".join(f"  {e}" for e in rec.get("evidence") or ()) or "  (none recorded)"
    return f"Evidence ({rec.get('project')}/{rec.get('check')}):\n{ev}"


def _since(rec: dict) -> str:
    return datetime.fromtimestamp(rec.get("last_changed") or time.time()).strftime(
        "%Y-%m-%d %H:%M")


def _gateway_goal(rec: dict) -> str:
    return (f"Diagnose why IB Gateway is down on the mini (failing since {_since(rec)}: "
            f"{rec.get('summary')}). Read-only: the tail of data/ibc.log and the newest "
            "~/ibc/logs/ibc-*.txt; `launchctl print gui/$(id -u)/com.traderjoe.gatewaywatch` "
            "and `.../com.traderjoe.papertrade`; `ps -ax` for IB Gateway, IBC and java "
            "processes; `lsof -nP -iTCP:4002`. Find out whether the watchdog's relaunch "
            "is failing (e.g. 'process is already running': a stuck Gateway the "
            "watchdog cannot replace), whether Gateway is waiting at a login, 2FA or "
            "dialog, and whether the paper daemon has been dispatching on stored "
            f"closes. {HANDS_OFF} End with the exact action the owner must take.\n\n"
            + _evidence(rec))


def _dispatch_goal(rec: dict) -> str:
    return (f"Diagnose why the trader's paper daemon is failing its dispatch check "
            f"(since {_since(rec)}: {rec.get('summary')}). Read-only: the tail of "
            "data/paper_trade.log and data/heartbeat.log, `launchctl print "
            "gui/$(id -u)/com.traderjoe.papertrade`, whether IB Gateway's port 4002 is "
            "up. Say whether the book traded on stored closes, and what the owner "
            f"must do (restart the daemon, log Gateway in). {HANDS_OFF}\n\n" + _evidence(rec))


def _crash_goal(rec: dict) -> str:
    return (f"A trader job crashed: {rec.get('summary')}. Fix the cause in the trader's "
            "code with a regression test that fails before the fix, and say which job "
            "it was and what it skipped while crashing. Do not change the trader's "
            "live configuration (.env, launchd jobs) -- if the fix needs that, or "
            "touches live order code, stop and say so for the owner.\n\n" + _evidence(rec))


def _report_goal(rec: dict) -> str:
    return (f"Diagnose the trader's daily paper report (since {_since(rec)}: "
            f"{rec.get('summary')}). Read-only: data/paper_report.log, "
            "data/paper_equity.csv, `launchctl print gui/$(id -u)/com.traderjoe.paperreport`."
            f" Say why it did not run or did not write its snapshot. {HANDS_OFF}\n\n"
            + _evidence(rec))


def _healthcheck_goal(rec: dict) -> str:
    return (f"Diagnose the trader's own healthcheck failing (since {_since(rec)}: "
            f"{rec.get('summary')}). Read-only: data/paper_health.log and what each "
            f"failing check reads. {HANDS_OFF}\n\n" + _evidence(rec))


def _silkworm_goal(rec: dict) -> str:
    return (f"Diagnose Silkworm on the mini (since {_since(rec)}: {rec.get('summary')}). "
            "Read-only: `silkworm status`, logs/bot.log and the visualizer's log tail, "
            "`launchctl print gui/$(id -u)/com.silkworm.viz`. Say what stopped and the "
            "command that would bring it back; do not restart anything yourself.\n\n"
            + _evidence(rec))


_BROKER_NAMES = ("gateway", "daemon", "dispatch")


def _healthcheck_group(rec: dict) -> str:
    fails = [str(e)[5:].split(":", 1)[0].strip() for e in rec.get("evidence") or ()
             if str(e).startswith("FAIL ")]
    if fails and all(n in _BROKER_NAMES for n in fails):
        return "trader-broker"
    return "trader-health"


def _joblogs_group(rec: dict) -> str:
    """Repeated Gateway relaunches in ibc.log are the Gateway's incident; a
    traceback is a crash of the log's own: "trader-crash:<log>", so a second
    log crashing while the first still does is a second incident, not a
    rewording of the first."""
    parts = [p for p in (rec.get("fingerprint") or "").split(",") if p]
    if parts and all(p.startswith("repeat:ibc.log:") for p in parts):
        return "trader-broker"
    logs = sorted({p.split(":")[1] for p in parts if p.startswith("crash:")})
    return "trader-crash:" + ",".join(logs) if logs else "trader-crash"


#: Per check: `group(rec)` -- checks in one group are one incident; `file` --
#: the task Silkworm files at once (role, title, goal(rec)), or None; `safe`
#: -- what the operator may do on its own; `owner` -- what only the owner can.
RUNBOOKS = {
    "gateway": {
        "group": lambda rec: "trader-broker",
        "file": ("researcher", "Diagnose IB Gateway down", _gateway_goal),
        "safe": ["read `silkworm health` and the diagnosis task's findings",
                 "`silkworm ops run` read-only ops"],
        "owner": ["log IB Gateway in / approve 2FA on the mini",
                  "quit a stuck Gateway the watchdog cannot replace "
                  "('process is already running')",
                  "toggle the API socket setting off/on if the port stays unbound"],
    },
    "dispatching": {
        "group": lambda rec: "trader-broker",
        "file": ("researcher", "Diagnose missed or degraded trader dispatch", _dispatch_goal),
        "safe": ["read `silkworm health` and the diagnosis task's findings"],
        "owner": ["restart com.traderjoe.papertrade (an ops plan entry)",
                  "log IB Gateway in if it is down"],
    },
    "healthcheck": {
        "group": _healthcheck_group,
        "file": ("researcher", "Diagnose the trader's healthcheck failing", _healthcheck_goal),
        "safe": ["read `silkworm health` and the diagnosis task's findings"],
        "owner": ["anything touching the trader's live configuration"],
    },
    "joblogs": {
        "group": _joblogs_group,
        "file": ("implementor", "Fix crashing trader job", _crash_goal),
        "safe": ["follow the fix task; run-next it if the queue is long"],
        "owner": ["approve the fix if it touches live order code"],
    },
    "report": {
        "group": lambda rec: "trader-report",
        "file": ("researcher", "Diagnose the trader's paper report", _report_goal),
        "safe": ["read `silkworm health` and the diagnosis task's findings"],
        "owner": ["reinstall the report's launchd job if it is gone (an ops plan entry)"],
    },
    "silkworm": {
        "group": lambda rec: "silkworm-self",
        "file": ("researcher", "Diagnose Silkworm's dashboard or threads", _silkworm_goal),
        "safe": ["`silkworm status`"],
        "owner": ["`silkworm restart` if a thread or the dashboard stays down"],
    },
    "tailscale": {
        "group": lambda rec: "mini-tailscale",
        "file": None,
        "heal": lambda rec: tailscale_heal(rec),
        "safe": ["`silkworm tailscale status`", "the `tailscale-on` op (serve only, never Funnel)"],
        "owner": ["start or sign in to Tailscale on the mini if it is down or logged out",
                  "anything about Funnel or the Tailscale admin console"],
    },
    "network": {
        "group": lambda rec: "mini-network",
        "file": None,
        "safe": ["`silkworm health --probe --project mini`"],
        "owner": ["add public DNS (1.1.1.1, 8.8.8.8) after the router in the mini's Wi-Fi "
                  "settings, or restart the mini"],
    },
    "disk": {
        "group": lambda rec: "mini-disk",
        "file": None,
        "safe": ["file a research task measuring what fills the disk"],
        "owner": ["free space on the mini"],
    },
}

#: Tailscale troubles `tailscale-on` (`tailscale serve --bg <viz port>`) fixes.
TAILSCALE_HEALABLE = ("serve-missing", "serve-renamed:", "serve-down")
#: ...and those it must not be run over: a daemon down or logged out (the
#: owner's), and Funnel or extra handlers (serve --bg would leave them).
TAILSCALE_NOT_HEALABLE = ("down", "NeedsLogin", "NeedsMachineAuth", "Stopped", "funnel",
                          "serve-extra")


def tailscale_heal(rec: dict) -> str:
    """The op that heals this tailscale failure, or "" when only the owner can."""
    parts = [p for p in (rec.get("fingerprint") or "").split(",") if p]
    if any(p in TAILSCALE_NOT_HEALABLE for p in parts):
        return ""
    return "tailscale-on" if any(p.startswith(TAILSCALE_HEALABLE) for p in parts) else ""


def heal_for(rec: dict) -> str:
    rb = RUNBOOKS.get(rec.get("check") or "") or {}
    try:
        return (rb.get("heal") or (lambda r: ""))(rec) or ""
    except Exception:
        log.exception("monitor: the heal for %s", rec.get("check"))
        return ""


def covers(inc_group: str, group: str) -> bool:
    """Whether trouble in `group` is still the incident `inc_group`: the same
    group, or crashes in logs the incident already holds (one of two crashed
    logs running clean again is the same incident, smaller)."""
    if inc_group == group:
        return True
    a, b = inc_group.partition(":"), group.partition(":")
    if a[0] != "trader-crash" or b[0] != "trader-crash" or not b[2]:
        return False
    return set(b[2].split(",")) <= set(a[2].split(","))


def filing_for(rec: dict, group: str):
    """The task an incident opened by `rec` files: its own runbook's -- except
    that the Gateway's incident, opened by its watchdog's lines or the
    trader's healthcheck, files the Gateway's read-only diagnosis, never a
    code fix."""
    check = rec.get("check") or ""
    if group == "trader-broker" and check not in ("gateway", "dispatching"):
        return RUNBOOKS["gateway"]["file"]
    return (RUNBOOKS.get(check) or {}).get("file")


#: The prefix of everything the monitor files, so one incident is found again
#: from the task store after a restart.
REF = "monitor:"


def group_of(rec: dict) -> str:
    rb = RUNBOOKS.get(rec.get("check") or "")
    if not rb:
        return ""
    try:
        return rb["group"](rec) or ""
    except Exception:
        log.exception("monitor: the group of %s", rec.get("check"))
        return ""


def _open_filed(task_store, group: str) -> dict | None:
    for t in task_store.all().values():
        if (str(t.get("source_ref") or "").startswith(f"{REF}{group}@")
                and t.get("state") not in tasks.ENDED and t.get("source") == "monitor"):
            return t
    return None


def incident_note(rec: dict, inc: dict) -> str:
    """What is said in the operator's thread when an incident opens."""
    rb = RUNBOOKS.get(rec.get("check") or "") or {}
    lines = [f":rotating_light: *{rec.get('project')} {rec.get('check')} is failing* "
             f"(confirmed {datetime.fromtimestamp(inc['opened_at']):%H:%M}): "
             f"{rec.get('summary')}"]
    lines += [f"  {e}" for e in (rec.get("evidence") or [])[:4]]
    if inc.get("task"):
        lines.append(f"Done: filed {inc['task']} ({inc.get('task_title')}), run next.")
    elif inc.get("task_reused"):
        lines.append(f"Done: {inc['task_reused']} is already on it.")
    if rb.get("owner"):
        lines.append("Only you can: " + "; ".join(rb["owner"]) + ".")
    return "\n".join(lines)


def wake_goal(rec: dict, inc: dict) -> str:
    """The operator's wake-up for an incident: the evidence, what Silkworm
    already did, what it may do and what it may not."""
    rb = RUNBOOKS.get(rec.get("check") or "") or {}
    did = (f"Silkworm already filed {inc['task']} ({inc.get('task_title')}) and put it at "
           "the front of the queue" if inc.get("task") else
           f"{inc['task_reused']} is already open for this" if inc.get("task_reused")
           else "Silkworm filed nothing for this")
    return (f"Incident: {rec.get('project')}/{rec.get('check')} failing, confirmed by two "
            f"probes: {rec.get('summary')}\n\n{_evidence(rec)}\n\n"
            f"{did}, and said so in this thread; do not file it again. Take a closer "
            "look and say, in a few lines in this thread, what you found and anything "
            "you did. Yours to do on your own: "
            + "; ".join(rb.get("safe") or ["read-only checks"])
            + ". Only the owner's (put each under Needs you, numbered, with your "
            "recommendation): " + "; ".join(rb.get("owner") or ["none"])
            + ". Never the trader's live configuration. When the check passes again "
            "Silkworm says so here itself.")


def escalate(store: health.HealthStore, task_store, rec: dict, *, now: float | None = None,
             scope_for=None, tell=None, wake=None) -> dict | None:
    """A check's item just opened: open its incident, or join the one its
    group already has. Files the runbook's task (once per incident, at the
    front of the queue), says what was done in the operator's thread, and
    wakes the operator. Returns the incident, or None for a check with no
    runbook."""
    now = time.time() if now is None else now
    rb = RUNBOOKS.get(rec.get("check") or "")
    group = group_of(rec)
    if not rb or not group:
        return None
    k = health.key(rec.get("project") or "", rec.get("check") or "")
    found = [(g, i) for g, i in store.incidents().items() if covers(g, group)]
    group, inc = found[0] if found else (group, None)
    if inc:
        if k not in inc.get("failing", []):
            inc["failing"] = list(inc.get("failing") or []) + [k]
            inc["members"] = sorted(set(inc.get("members") or []) | {k})
            store.set_incident(group, inc)
            if tell:
                tell(f":warning: Also failing, same incident: *{rec.get('project')} "
                     f"{rec.get('check')}*: {rec.get('summary')}")
        # Joined, not opened: the incident's own notification has gone out,
        # and a second one for the same trouble is noise.
        return dict(inc, joined=True)
    inc = {"group": group, "opened_at": now, "lead": k, "members": [k], "failing": [k],
           "task": "", "task_title": "", "task_reused": "", "wake": ""}
    filing = filing_for(rec, group)
    if filing:
        reuse = _open_filed(task_store, group)
        if reuse:
            inc["task_reused"] = reuse["id"]
        else:
            role, title, goal = filing
            slug = rec.get("project") or ""
            try:
                t = task_store.create(
                    goal(rec)[:3900], title=title, role=role, state=tasks.QUEUED,
                    driver="queue", project=slug,
                    scope=dict((scope_for(slug) if scope_for else {}) or {}),
                    source="monitor", source_ref=f"{REF}{group}@{int(now)}")
                inc["task"], inc["task_title"] = t["id"], title
                try:
                    task_store.run_next(t["id"], True, by="monitor")
                except Exception:
                    log.exception("monitor: could not run %s next", t["id"])
            except Exception:
                log.exception("monitor: could not file the %s runbook task", k)
    store.set_incident(group, inc)
    if tell:
        try:
            tell(incident_note(rec, inc))
        except Exception:
            log.exception("monitor: could not say what was done about %s", k)
    if wake:
        try:
            inc["wake"] = wake(wake_goal(rec, inc), f"Incident: {k}",
                               f"{REF}{group}@{int(now)}") or ""
            store.set_incident(group, inc)
        except Exception:
            log.exception("monitor: could not wake the operator about %s", k)
    log.warning("monitor: incident %s opened by %s (task %s)", group, k,
                inc["task"] or inc["task_reused"] or "none")
    return inc


def _close(store, group: str, inc: dict, now: float, tell, why: str) -> dict:
    inc["closed_at"] = now
    store.set_incident(group, None)
    if tell:
        mins = (now - (inc.get("opened_at") or now)) / 60
        took = f"{mins / 60:.1f}h" if mins >= 90 else f"{mins:.0f} min"
        try:
            tell(f"{why}. Incident {group} closed after {took}"
                 + (f"; {inc['task']} may still finish its findings." if inc.get("task")
                    else "."))
        except Exception:
            log.exception("monitor: could not say %s recovered", group)
    return inc


def recover(store: health.HealthStore, row: dict, *, now: float | None = None,
            tell=None) -> list:
    """A check recorded ok or warn: take it off every incident's failing
    list, and close each that has none left, saying so once. The incidents
    closed."""
    if (row or {}).get("status") not in (health.OK, health.WARN):
        return []
    now = time.time() if now is None else now
    k = health.key(row.get("project") or "", row.get("check") or "")
    closed = []
    for group, inc in store.incidents().items():
        if k not in (inc.get("failing") or []):
            continue
        inc["failing"] = [x for x in inc["failing"] if x != k]
        if inc["failing"]:
            store.set_incident(group, inc)
            continue
        closed.append(_close(store, group, inc, now, tell,
                             f":large_green_circle: Recovered: *{', '.join(inc.get('members') or [k])}* "
                             f"passing again ({row.get('summary')})"))
    return closed


#: An incident whose members have all been unknown this long is closed: it
#: cannot be seen any more, and an open one would hold its whole group silent.
UNSEEN_MAX_S = 24 * 3600


def reconcile(store: health.HealthStore, *, now: float | None = None, tell=None) -> list:
    """Close incidents nothing keeps open any more, so none can hold its group
    silent forever: a member check no longer recorded (retired: its project
    archived, the check gone), one failing now for a different trouble (its
    group changed, as a second crashed log does), one passing, or every
    member unknown for UNSEEN_MAX_S. Run each beat; the incidents closed."""
    now = time.time() if now is None else now
    closed = []
    for group, inc in store.incidents().items():
        keep, recs = [], []
        for k in inc.get("failing") or []:
            slug, _, check = k.partition("/")
            rec = store.get(slug, check)
            if not rec or rec.get("status") in (health.OK, health.WARN):
                continue
            if rec.get("status") == health.FAIL and not covers(group, group_of(rec)):
                continue
            keep.append(k)
            recs.append(rec)
        unseen = bool(recs) and all(r.get("status") == health.UNKNOWN
                                    and now - (r.get("last_changed") or now) >= UNSEEN_MAX_S
                                    for r in recs)
        if keep and not unseen:
            if keep != inc.get("failing"):
                inc["failing"] = keep
                store.set_incident(group, inc)
            continue
        members = ", ".join(inc.get("members") or [])
        closed.append(_close(store, group, inc, now, tell,
                             f":white_circle: *{members}* no longer failing as this incident "
                             "(retired, or failing for another reason now)" if not keep else
                             f":white_circle: *{members}* unseen for {UNSEEN_MAX_S // 3600}h "
                             "(its checks cannot look)"))
    return closed


# --- the loop ------------------------------------------------------------------------

class Monitor:
    """Run the FAST checks on their own cadence, confirm failures, record.

    `recs()` -> the project records (health_probes.projects_with_mini);
    `relaunches(rec, since_ts)` -> the watchdog's relaunch times for the
    nightly Gateway rule; the callbacks are health.record_result's, plus
    `on_worse(record)`: a check already failing that now fails for a further
    trouble (a second log crashing) -- escalated as its own incident.
    `on_beat(now)` runs after each tick (the bot: reconcile). `lock` is
    shared with the daily pass, so the two never surface one check at once.

    `net_look()` -> netstate.look() (None: no network hold); `on_net(event,
    watch)` hears "down", "up" and "settled" (the grace after it over:
    `watch.last["after"]` is what each held check says now). `heal(op, row)` -> {"ok", "tail"} runs a
    runbook's healing op (ops.py); `on_heal(row, op, out, fixed)` hears it.
    """

    def __init__(self, store, task_store, recs, gh, *, registry=None, scope_for=None,
                 on_open=None, on_close=None, on_record=None, on_worse=None,
                 on_beat=None, relaunches=None, clock=time.time, lock=None,
                 net_look=None, on_net=None, heal=None, on_heal=None):
        self.store, self.task_store, self.recs, self.gh = store, task_store, recs, gh
        self.registry, self.scope_for = registry, scope_for
        self.on_open, self.on_close, self.on_record = on_open, on_close, on_record
        self.on_worse, self.on_beat = on_worse, on_beat
        self.relaunches, self.clock = relaunches, clock
        self.net_look, self.on_net = net_look, on_net
        self.heal, self.on_heal = heal, on_heal
        self.net = netstate.Watch()
        self.held: dict = {}
        self.healed: dict = {}
        self.pending: dict = {}
        self.next_at: dict = {}
        self._lock = lock or threading.RLock()

    def due_now(self) -> None:
        """Probe everything at the next beat (after the daily pass)."""
        with self._lock:
            self.next_at.clear()

    def tick(self, now: float | None = None) -> list[dict]:
        """One look at whatever is due. Never raises."""
        now = self.clock() if now is None else now
        out = []
        with self._lock:
            self._network(now)
            try:
                recs = list(self.recs() or ())
            except Exception:
                log.exception("monitor: reading the projects failed")
                return out
            for rec in recs:
                if rec.get("archived"):
                    continue
                for check in health.checks_for(rec, self.registry):
                    if check.name not in FAST:
                        continue
                    try:
                        row = self._one(rec, check, now)
                    except Exception:
                        log.exception("monitor: %s/%s", rec.get("slug"), check.name)
                        row = None
                    if row:
                        out.append(row)
            if self.on_beat:
                try:
                    self.on_beat(now)
                except Exception:
                    log.exception("monitor: after the beat")
        return out

    def look_network(self, now: float | None = None) -> bool:
        """Look at the network now, outside a beat (the daily pass waiting out
        an outage holds HEALTH_BUSY, which skips beats). Whether the hold is
        still on."""
        now = self.clock() if now is None else now
        with self._lock:
            self._network(now)
            return self.net.quiet(now)

    def _network(self, now: float) -> None:
        """Look at the network first; tell an outage's start and end once."""
        if not self.net_look:
            return
        try:
            seen = self.net_look() or {}
        except Exception:
            log.exception("monitor: looking at the network")
            return
        event = self.net.observe(seen, now)
        if (not event and self.net.last and not self.net.last.get("settled")
                and not self.net.quiet(now)
                and now - (self.net.up_at or now) >= self.net.grace + SETTLE_S):
            # The grace is over and a failure since has had time to confirm:
            # say whether what the outage held passes now.
            event = "settled"
            self.net.last["settled"] = now
            # Everything held from the outage's start through its grace.
            self.net.last["held"] = sorted(self.held)
            self.net.last["after"] = {k: self._now_says(k) for k in sorted(self.held)}
        if event == "down":
            self.held.clear()
            log.warning("monitor: network down (%s: %s); holding every other check's "
                        "failures until it is back", seen.get("state"), seen.get("detail"))
        elif event == "up":
            held = sorted(self.held)
            log.warning("monitor: network back after %s; %d check(s) held (%s); probing "
                        "everything again", netstate.describe(self.net.last), len(held),
                        ", ".join(held) or "none")
            # What failed during the outage proves nothing: start over, now --
            # and again once the grace is over, before any of it can count.
            self.pending.clear()
            self.next_at.clear()
            self.net.last = dict(self.net.last or {}, held=held)
        if event and self.on_net:
            try:
                self.on_net(event, self.net)
            except Exception:
                log.exception("monitor: telling the network %s", event)

    def _now_says(self, k: str) -> str:
        if k in self.pending:
            return "unconfirmed"
        slug, _, check = k.partition("/")
        return (self.store.get(slug, check) or {}).get("status") or "not probed yet"

    def _try_heal(self, rec: dict, check, k: str, res: dict, now: float) -> dict:
        """A confirmed failure with a heal: run it (bounded) and probe again.
        Returns the result to record -- the new one if the heal fixed it."""
        op = heal_for(dict(res, check=check.name))
        if not op or not self.heal:
            return res
        h = self.healed.get(k) or {"at": 0.0, "count": 0}
        if h["count"] >= HEAL_MAX or now - h["at"] < HEAL_GAP_S:
            return res
        self.healed[k] = {"at": now, "count": h["count"] + 1}
        log.warning("monitor: %s failing (%s); healing with %s (try %d of %d)",
                    k, res.get("summary"), op, h["count"] + 1, HEAL_MAX)
        try:
            out = self.heal(op, dict(res, project=rec.get("slug"), check=check.name)) or {}
        except Exception as e:
            log.exception("monitor: healing %s", k)
            out = {"ok": False, "tail": f"{type(e).__name__}: {e}"}
        again = health.run_check(check, rec, health._bound(self.gh, self.store, check.name))
        fixed = again.get("status") in (health.OK, health.WARN)
        log.warning("monitor: %s after %s: %s (%s)", k, op, again.get("status"),
                    again.get("summary"))
        if self.on_heal:
            try:
                self.on_heal(dict(res, project=rec.get("slug"), check=check.name), op, out, fixed)
            except Exception:
                log.exception("monitor: telling the heal of %s", k)
        return again if fixed else res

    def _one(self, rec: dict, check, now: float) -> dict | None:
        slug = rec.get("slug") or ""
        k = health.key(slug, check.name)
        if now < self.next_at.get(k, 0):
            return None
        self.next_at[k] = now + interval(check.name, now)
        res = health.run_check(check, rec, health._bound(self.gh, self.store, check.name))
        prior = self.store.get(slug, check.name) or {}
        if (res["status"] == health.FAIL and check.name not in NET_EXEMPT
                and self.net.quiet(now)):
            # The network is down, or just back: this failure is the outage's,
            # not the check's. Not counted, not recorded; looked at again.
            self.held[k] = res.get("summary") or ""
            self.pending.pop(k, None)
            self.next_at[k] = min(self.next_at[k], now + RECHECK_S)
            log.info("monitor: %s failing while the network is %s; held: %s",
                     k, self.net.state, res["summary"])
            return None
        if res["status"] == health.FAIL and prior.get("status") != health.FAIL:
            p = self.pending.get(k)
            if not p or now - (p.get("last") or 0) > STALE_PENDING_S:
                p = {"first": now, "count": 0}
            p["count"] += 1
            p["last"] = now
            self.pending[k] = p
            rel = ((lambda since: self.relaunches(rec, since)) if self.relaunches else None)
            if not confirmed(check.name, p, now, rel, res):
                self.next_at[k] = min(self.next_at[k], now + RECHECK_S)
                log.info("monitor: %s failing, not yet confirmed (%d probe(s)): %s",
                         k, p["count"], res["summary"])
                return None
            log.warning("monitor: %s failure confirmed after %d probes over %.0fs: %s",
                        k, p["count"], now - p["first"], res["summary"])
        if res["status"] == health.FAIL:
            res = self._try_heal(rec, check, k, res, now)
        elif res["status"] in (health.OK, health.WARN):
            self.healed.pop(k, None)
        if res["status"] != health.UNKNOWN:
            self.pending.pop(k, None)
        row = health.record_result(
            self.store, self.task_store, slug, check.name, res,
            scope=(self.scope_for(slug) if self.scope_for else rec.get("scope")),
            now=now, on_open=self.on_open, on_close=self.on_close, on_record=self.on_record)
        if (row and self.on_worse and prior.get("status") == health.FAIL
                and res["status"] == health.FAIL and group_of(row)
                and not covers(group_of(prior), group_of(row))):
            try:
                self.on_worse(row)
            except Exception:
                log.exception("monitor: escalating %s's further trouble", k)
        return row


def parse_off(text: str | None) -> bool:
    """HEALTH_MONITOR: on unless it says off."""
    return str(text or "").strip().lower() in health.OFF + ("0",)


def watchdog_since(sys, config: dict | None = None):
    """The `relaunches(rec, since_ts)` the bot hands Monitor: the trader's
    watchdog log, read through health_probes."""
    import health_probes as P

    def read(rec, since_ts):
        cfg = (config if config is not None else P.load_config()).get("trader") or {}
        got = P.relaunches_since(sys, rec, cfg, datetime.fromtimestamp(since_ts))
        return None if got is None else [t.timestamp() for t in got]
    return read
