"""The continuous health monitor (monitor.py): replayed against real logs.

2026-12-16/17: IB Gateway's port went down at ~23:45 PT and stayed down ~17h,
the watchdog's relaunch failing every six minutes; Silkworm saw it only in the
next morning's daily pass. 2026-08-18 on: the trader's paper report raised
NameError at its end every day, and no check failed. The fixtures under
tests/fixtures/monitor/ are those logs, excerpted (home directory scrubbed).
"""

from harness import *  # noqa: F401,F403

import types
from datetime import datetime

import health as H
import monitor as M
import push
import tasks as T

# Imported without its registrations reaching the global registry (the CI
# tests run H.run_all and must find only "ci" there).
P = _probes()
FIX = BASE / "tests" / "fixtures" / "monitor"
TRADER_CWD = "/replay/trader"


def _ts(*a) -> float:
    return datetime(*a).timestamp()


def _stamped_blocks(text: str) -> list:
    """ibc.log as [(time, block)]: each "[YYYY-MM-DD HH:MM:SS]" line with the
    unstamped IBC banner lines after it."""
    out = []
    for line in text.splitlines(keepends=True):
        m = _re.match(r"^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\]", line)
        if m:
            out.append([datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").timestamp(), line])
        elif out:
            out[-1][1] += line
    return out


class Replay(P.System):
    """A mini at a given moment: logs as they stood then, the Gateway port
    up or down, the trader's own health snippet answering accordingly."""

    def __init__(self, logs: dict, port_up, cwd=TRADER_CWD):
        self.t = 0.0
        self.logs = logs                 # relative path -> fn(now) -> (text, mtime)
        self.port_up = port_up           # fn(now) -> bool
        self.cwd = Path(cwd)

    def now(self):
        return self.t

    def clock(self):
        return 0.0

    def home(self):
        return Path("/replay/home")

    def env(self, name):
        return None

    def _log(self, path):
        rel = str(Path(path).relative_to(self.cwd)) if str(path).startswith(str(self.cwd)) \
            else str(path)
        fn = self.logs.get(rel)
        if fn is None:
            raise FileNotFoundError(path)
        return fn(self.t)

    def exists(self, path):
        if Path(path) in (self.cwd, self.cwd / ".venv/bin/python3"):
            return True
        try:
            self._log(path)
            return True
        except FileNotFoundError:
            return False

    def read_range(self, path, start, n):
        return self._log(path)[0].encode()[start:start + n]

    def read_tail(self, path, n):
        raw = self._log(path)[0].encode()
        return raw[-n:].decode("utf-8", "replace") if n else ""

    def stat(self, path):
        text, mtime = self._log(path)
        return types.SimpleNamespace(st_size=len(text.encode()), st_ino=1, st_mtime=mtime)

    def run(self, argv, timeout, cwd=None):
        name = Path(str(argv[0])).name
        if name.startswith("python"):
            up = self.port_up(self.t)
            data = {"label": "com.traderjoe.papertrade", "gateway": ["127.0.0.1", 4002],
                    "log": "data/paper_trade.log", "daemon": [True, "daemon PID=36042"],
                    "gateway_check": ([True, "Gateway 127.0.0.1:4002 listening"] if up else
                                      [False, "Gateway 127.0.0.1:4002 unreachable (1 tries 60s "
                                              "apart)"]),
                    "verdict": [True, "newest dispatch 2026-12-16 21:00 UTC close, 62/62 live"],
                    "due": "2026-12-16T21:00:00+00:00",
                    "newest": {"at": "2026-12-16T21:00:41+00:00", "describe": "close 62/62"}}
            return 0, "HEALTH_JSON " + json.dumps(data) + "\n", ""
        if name == "lsof":
            return 0, ("COMMAND PID USER FD TYPE DEVICE SIZE NODE NAME\npython3 36042 owner 9u "
                       "IPv4 0x1 0t0 TCP 127.0.0.1:50123->127.0.0.1:4002 (ESTABLISHED)\n"), ""
        raise P.Unavailable(f"{name} is not installed here")


def _rig(logs, port_up, checks, cfg_extra=None):
    """A Monitor over the trader alone, with the bot's escalation wired as
    bot.announce_health / recover_health wire it."""
    d = Path(tempfile.mkdtemp())
    store, ts = H.HealthStore(d / "health.json"), T.TaskStore(d / "tasks.json")
    sys_ = Replay(logs, port_up)
    cfg = {"trader": {"project": "trader", "ibc_log": "data/ibc.log", **(cfg_extra or {})}}
    reg = {n: c for n, c in P.register_all(sys_, cfg, registry={}).items() if n in checks}
    rec = {"slug": "trader", "scope": {"cwd": TRADER_CWD}}
    got = {"push": [], "told": [], "woke": [], "opened": []}
    quiet_all_day = dict(push.default_settings(),
                         quiet={"on": True, "start": "00:00", "end": "23:59", "tz": ""})

    def on_open(row, item):
        got["opened"].append((sys_.t, row["check"]))
        inc = M.escalate(store, ts, row, now=sys_.t, scope_for=lambda s: {"cwd": TRADER_CWD},
                         tell=lambda text: got["told"].append((sys_.t, text)),
                         wake=lambda goal, title, ref: got["woke"].append((sys_.t, goal, ref))
                         or "tsk_wake")
        if (inc or {}).get("joined") and not push.urgent(row):
            return                      # as bot.announce_health: one push per incident
        msg = push.health_message(row, item)
        got["push"].append({"at": sys_.t, "msg": msg,
                            "through_quiet": push.bypasses(msg, quiet_all_day)})

    def on_record(row):
        M.recover(store, row, now=sys_.t, tell=lambda text: got["told"].append((sys_.t, text)))

    def on_worse(row):                  # as bot.worse_health
        on_open(row, None)

    mon = M.Monitor(store, ts, lambda: [rec], lambda *a, **k: (_ for _ in ()).throw(
        H.GhUnavailable("no network in a replay")), registry=reg,
        scope_for=lambda s: {"cwd": TRADER_CWD}, on_open=on_open, on_record=on_record,
        on_worse=on_worse,
        on_beat=lambda now: M.reconcile(store, now=now,
                                        tell=lambda text: got["told"].append((now, text))),
        relaunches=M.watchdog_since(sys_, cfg), clock=lambda: sys_.t)
    return mon, sys_, store, ts, got


def _run(mon, sys_, start, end, step=60):
    t = start
    while t <= end:
        sys_.t = t
        mon.tick(t)
        t += step


def _monitor_tasks(ts):
    return [t for t in ts.all().values() if t.get("source") == "monitor"]


def _ibc_logs(blocks):
    def ibc(now):
        shown = [b for at, b in blocks if at <= now]
        last = max([at for at, _ in blocks if at <= now] or [0])
        return "".join(shown), last
    return {"data/ibc.log": ibc}


def test_monitor_replays_the_2026_12_16_gateway_outage():
    print("\nmonitor: the 12-16/17 Gateway outage, replayed from its ibc.log")
    blocks = _stamped_blocks((FIX / "ibc_2026-12-14_17.log").read_text())
    check("the fixture holds the real relaunch lines",
          len(P.watchdog_relaunches((FIX / "ibc_2026-12-14_17.log").read_text())) >= 10)
    down_at = _ts(2026, 12, 16, 23, 45)          # the watchdog saw it down at 23:46:15
    first_relaunch = _ts(2026, 12, 16, 23, 46, 15)
    back_at = _ts(2026, 12, 17, 0, 42)            # synthetic: really ~17h later

    mon, sys_, store, ts, got = _rig(_ibc_logs(blocks),
                                     lambda now: not (down_at <= now < back_at),
                                     ("gateway", "dispatching", "joblogs"))
    _run(mon, sys_, _ts(2026, 12, 16, 23, 30), _ts(2026, 12, 17, 0, 40))
    gw = [p for p in got["push"] if p["msg"]["signals"][0] == "trader/gateway"]
    check("the Gateway failure is pushed, and only it: what joins the incident is not",
          len(gw) == 1 and len(got["push"]) == 1, got["push"])
    pushed = gw[0]["at"] if gw else 1e18
    check("within ~10 minutes of the port going down (the old way: the next morning)",
          pushed - down_at <= 10 * 60,
          f"pushed {datetime.fromtimestamp(pushed):%H:%M:%S}, down ~{datetime.fromtimestamp(down_at):%H:%M}")
    check("and not before the watchdog's first relaunch had its chance (~4 min)",
          pushed - first_relaunch >= M.RELAUNCH_STUCK_S - 60, pushed - first_relaunch)
    check("through quiet hours: the Gateway is an URGENT kind", gw and gw[0]["through_quiet"])
    filed = _monitor_tasks(ts)
    check("one diagnosis task filed, read-only (researcher), at the front of the queue",
          len(filed) == 1 and filed[0]["role"] == "researcher"
          and filed[0]["state"] == T.QUEUED and (filed[0].get("priority") or 0) > 0
          and "Gateway" in filed[0]["title"], [(t["title"], t["role"]) for t in filed])
    check("filed, and said in the operator's thread, at the moment it was pushed",
          got["told"] and got["told"][0][0] == pushed, got["told"][:1])
    goal = filed[0]["goal"] if filed else ""
    check("its goal carries the evidence and keeps its hands off",
          "not listening" in goal and "relaunched Gateway" in goal and "Change nothing" in goal,
          goal[:400])
    check("the operator is woken in its thread, once, with the evidence",
          len(got["woke"]) == 1 and "not listening" in got["woke"][0][1]
          and filed and filed[0]["id"] in got["woke"][0][1], got["woke"])
    first = got["told"][0][1] if got["told"] else ""
    check("and the thread is told what was done and what is the owner's",
          filed and f"filed {filed[0]['id']}" in first and "Only you can" in first
          and "2FA" in first, first)
    joined = [t for _, t in got["told"] if "Also failing" in t]
    check("the watchdog's repeated relaunches (joblogs) join the same incident: no second task",
          len(joined) == 1 and "joblogs" in joined[0] and len(_monitor_tasks(ts)) == 1,
          [t for _, t in got["told"]])
    recovered = [t for _, t in got["told"] if "Recovered" in t]
    check("when the port is back and the relaunches age out, recovery is said once",
          len(recovered) <= 1)
    _run(mon, sys_, _ts(2026, 12, 17, 0, 41), _ts(2026, 12, 17, 1, 30))
    recovered = [t for _, t in got["told"] if "Recovered" in t]
    check("recovered: said exactly once, naming both checks, and the incident is closed",
          len(recovered) == 1 and "trader/gateway" in recovered[0]
          and "trader/joblogs" in recovered[0] and not store.incidents(),
          [t for _, t in got["told"]])
    item = H.open_item(ts, "trader", "gateway")
    check("and the check's needs-you item is closed with it", item is None)


def test_monitor_lets_a_normal_nightly_restart_pass():
    print("\nmonitor: the 12-14 nightly restart (one relaunch, back in minutes) is not paged")
    blocks = [b for b in _stamped_blocks((FIX / "ibc_2026-12-14_17.log").read_text())
              if b[0] < _ts(2026, 12, 15)]
    down, up = _ts(2026, 12, 14, 23, 44, 47), _ts(2026, 12, 14, 23, 49, 30)
    mon, sys_, store, ts, got = _rig(_ibc_logs(blocks), lambda now: not (down <= now < up),
                                     ("gateway", "joblogs"))
    _run(mon, sys_, _ts(2026, 12, 14, 23, 30), _ts(2026, 12, 15, 0, 30))
    check("no push, no task, no wake-up", not got["push"] and not _monitor_tasks(ts)
          and not got["woke"], got)
    check("and nothing recorded as failing", all(r["status"] != H.FAIL for r in store.all()))


def _report_runs():
    """The 2026-08 paper_report.log, split into its runs."""
    text = (FIX / "paper_report_2026-08.log").read_text()
    runs, cur = [], ""
    for line in text.splitlines(keepends=True):
        if line.startswith("Paper-trade report") and cur.strip():
            runs.append(cur)
            cur = ""
        cur += line
    runs.append(cur)
    return runs


def test_monitor_catches_the_report_nameerror_within_one_run():
    print("\nmonitor: the paper report's NameError (first on 2026-08-18), replayed")
    runs = _report_runs()
    check("the fixture is two clean runs, then crashing ones",
          "Traceback" not in runs[0] + runs[1] and "NameError" in runs[2] and len(runs) >= 4,
          [("NameError" in r) for r in runs])
    clean = runs[1]
    schedule = [(_ts(2026, 8, 14, 13, 30, 5), runs[0]), (_ts(2026, 8, 17, 13, 30, 5), runs[1]),
                (_ts(2026, 8, 18, 13, 30, 5), runs[2]), (_ts(2026, 8, 19, 13, 30, 5), runs[3]),
                # Synthetic: the day it is fixed, a clean run.
                (_ts(2026, 8, 20, 13, 30, 5), clean)]

    def report(now):
        done = [(at, r) for at, r in schedule if at <= now]
        return "".join(r for _, r in done), (done[-1][0] if done else 0)

    mon, sys_, store, ts, got = _rig({"data/paper_report.log": report}, lambda now: True,
                                     ("joblogs",),
                                     {"crash_logs": ["data/paper_report.log"]})
    _run(mon, sys_, _ts(2026, 8, 17, 14, 0), _ts(2026, 8, 18, 13, 29))
    check("clean days: nothing", not got["push"] and not _monitor_tasks(ts))
    _run(mon, sys_, _ts(2026, 8, 18, 13, 30), _ts(2026, 8, 19, 13, 29))
    filed = _monitor_tasks(ts)
    crash = H.REGISTRY  # noqa: F841 - only the replay's own registry runs
    check("the crash is pushed and a fix task filed within that run (before the next one)",
          len(got["push"]) == 1 and len(filed) == 1, (got["push"], filed))
    when = got["push"][0]["at"] if got["push"] else 1e18
    check("minutes after the crash, not a day", when - _ts(2026, 8, 18, 13, 30, 5) <= 10 * 60,
          datetime.fromtimestamp(when))
    goal = filed[0]["goal"] if filed else ""
    check("the fix task is an implementor's, carrying the traceback",
          filed and filed[0]["role"] == "implementor"
          and "NameError: name '_tracking_alert' is not defined" in goal
          and "_tracking_alert()" in goal and "regression test" in goal, goal[:500])
    check("a crash is not an URGENT kind: it waits for quiet hours to end",
          got["push"] and not got["push"][0]["through_quiet"])
    _run(mon, sys_, _ts(2026, 8, 19, 13, 30), _ts(2026, 8, 20, 13, 29))
    check("crashing again the next day is the same incident: still one task, no new push",
          len(_monitor_tasks(ts)) == 1 and len(got["push"]) == 1)
    _run(mon, sys_, _ts(2026, 8, 20, 13, 30), _ts(2026, 8, 20, 14, 0))
    rec = [t for _, t in got["told"] if "Recovered" in t]
    check("a clean run afterwards: recovered, said once, incident closed",
          len(rec) == 1 and "trader/joblogs" in rec[0] and not store.incidents(), got["told"])


def test_monitor_confirms_before_it_counts():
    print("\nmonitor: one failing probe is not a failure; two are")
    check("one probe never confirms", not M.confirmed("disk", {"first": 0, "count": 1}, 1000))
    check("two too close together do not", not M.confirmed("disk", {"first": 0, "count": 2}, 30))
    check("two at least CONFIRM_GAP_S apart do",
          M.confirmed("disk", {"first": 0, "count": 2}, M.CONFIRM_GAP_S))
    night = _ts(2026, 12, 16, 23, 46)
    p = {"first": night, "count": 3}
    check("the Gateway in its nightly window waits for the watchdog's relaunch to fail",
          not M.confirmed("gateway", p, night + 200, lambda since: [night + 15]))
    check("...confirmed once that relaunch is RELAUNCH_STUCK_S old and it is still down",
          M.confirmed("gateway", p, night + 15 + M.RELAUNCH_STUCK_S,
                      lambda since: [night + 15]))
    check("...or at a second relaunch",
          M.confirmed("gateway", p, night + 200, lambda since: [night + 15, night + 190]))
    check("...or after NIGHT_MAX_S whatever the log says",
          M.confirmed("gateway", p, night + M.NIGHT_MAX_S, lambda since: None))
    day = _ts(2026, 12, 17, 10, 0)
    check("outside the window, two probes are enough for the Gateway too",
          M.confirmed("gateway", {"first": day, "count": 2}, day + 120, lambda since: []))
    check("the market and the nightly restart are active; a Sunday afternoon is not",
          M.active(_ts(2026, 12, 17, 7, 0)) and M.active(_ts(2026, 12, 16, 23, 50))
          and M.active(_ts(2026, 12, 17, 0, 10)) and not M.active(_ts(2026, 12, 20, 15, 0)))
    check("active probes the Gateway every 2 min, otherwise every 5",
          M.interval("gateway", _ts(2026, 12, 17, 7, 0)) == 120
          and M.interval("gateway", _ts(2026, 12, 20, 15, 0)) == 300)
    check("only cheap checks run continuously: never CI, App Store or backend drift",
          not {"ci", "app-store", "testflight", "backend-drift", "credentials"} & set(M.FAST))


def test_monitor_unknown_neither_confirms_nor_clears():
    print("\nmonitor: a probe that cannot look neither confirms a failure nor clears one")
    d = Path(tempfile.mkdtemp())
    store, ts = H.HealthStore(d / "h.json"), T.TaskStore(d / "t.json")
    answers = iter([H.result(H.FAIL, "down", fingerprint="x"), H.unknown("offline"),
                    H.unknown("offline"), H.result(H.FAIL, "down", fingerprint="x")])
    reg = {"disk": H.Check("disk", lambda rec, gh: next(answers))}
    opened = []
    mon = M.Monitor(store, ts, lambda: [{"slug": "mini", "scope": {}}], None, registry=reg,
                    on_open=lambda row, item: opened.append(row))
    for t in (0, 200, 400):
        mon.next_at.clear()
        mon.tick(t)
    check("fail, unknown, unknown: not confirmed, nothing opened", not opened
          and (store.get("mini", "disk") or {}).get("status") == H.UNKNOWN)
    mon.next_at.clear()
    mon.tick(600)
    check("the next fail confirms it (the first is still pending)", len(opened) == 1)


def test_monitor_escalation_files_once_per_incident_and_recovers_once():
    print("\nmonitor: one incident, one task; recovery said once")
    d = Path(tempfile.mkdtemp())
    store, ts = H.HealthStore(d / "h.json"), T.TaskStore(d / "t.json")
    told, woke = [], []
    gw = {"project": "trader", "check": "gateway", "status": H.FAIL, "summary": "port down",
          "evidence": ["gateway: unreachable"], "last_changed": 100}
    disp = dict(gw, check="dispatching", summary="DEGRADED DISPATCH")
    kw = dict(scope_for=lambda s: {"cwd": "/x"}, tell=told.append,
              wake=lambda g, t, r: woke.append(r) or "tsk_w")
    inc = M.escalate(store, ts, gw, now=1000, **kw)
    check("the Gateway opens trader-broker and files its diagnosis",
          inc and inc["group"] == "trader-broker" and inc["task"] and len(woke) == 1)
    M.escalate(store, ts, disp, now=1100, **kw)
    M.escalate(store, ts, gw, now=1200, **kw)
    check("the dispatch it caused joins it: one task, one wake-up",
          len(_monitor_tasks(ts)) == 1 and len(woke) == 1
          and sorted(store.incidents()["trader-broker"]["failing"])
          == ["trader/dispatching", "trader/gateway"])
    store2 = H.HealthStore(d / "h2.json")
    M.escalate(store2, ts, gw, now=1300, **kw)
    check("an incident record lost (a fresh store) reuses the task still open",
          len(_monitor_tasks(ts)) == 1 and store2.incidents()["trader-broker"]["task_reused"])
    M.recover(store, dict(gw, status=H.OK, summary="up"), now=2000, tell=told.append)
    check("one member passing is not recovery", "trader-broker" in store.incidents()
          and not any("Recovered" in t for t in told))
    M.recover(store, dict(disp, status=H.WARN, summary="fine"), now=2100, tell=told.append)
    M.recover(store, dict(disp, status=H.OK, summary="fine"), now=2200, tell=told.append)
    check("the last one passing closes it, said once",
          sum("Recovered" in t for t in told) == 1 and not store.incidents())
    crash = dict(gw, check="joblogs", fingerprint="crash:paper_report.log:NameError: x",
                 summary="paper_report.log crashed: NameError: x")
    relaunches = dict(crash, fingerprint="repeat:ibc.log:watchdog: Gateway API")
    check("a traceback is its own incident; the watchdog's relaunches are the Gateway's",
          M.group_of(crash) == "trader-crash:paper_report.log"
          and M.group_of(relaunches) == "trader-broker")
    check("the trader's healthcheck failing on gateway/dispatch joins the Gateway's",
          M.group_of({"check": "healthcheck", "evidence": ["FAIL gateway: x", "FAIL daemon: y"]})
          == "trader-broker"
          and M.group_of({"check": "healthcheck", "evidence": ["FAIL universe: x"]})
          == "trader-health")
    check("disk files nothing: freeing space is the owner's",
          M.RUNBOOKS["disk"]["file"] is None
          and M.escalate(store, ts, {"project": "mini", "check": "disk", "status": H.FAIL,
                                     "summary": "4% free"}, now=3000, **kw)["task"] == "")
    check("a check with no runbook (CI) escalates nothing",
          M.escalate(store, ts, dict(gw, check="ci"), now=3100, **kw) is None)
    for name, rb in M.RUNBOOKS.items():
        if rb["file"]:
            role, title, goal = rb["file"]
            text = goal(dict(gw, check=name))
            hands_off = ("live" in text) if name != "silkworm" else "do not restart" in text
            check(f"{name}'s runbook files a known role and keeps its hands off",
                  role in ("researcher", "implementor") and hands_off, text[:200])


def test_joblogs_scan_reads_only_what_is_new():
    print("\njoblogs: a log's new bytes, read once; history is not news")
    tb = ("Traceback (most recent call last):\n  File \"x.py\", line 1, in <module>\n"
          "    main()\nNameError: name 'y' is not defined\n")
    log_ = {"text": "old run\n" + tb + "momentum\n"}

    def read(start, n):
        return log_["text"].encode()[start:start + n]

    def scan(st, now, mtime=None):
        size = len(log_["text"].encode())
        return P.scan_log(st, size, 1, now if mtime is None else mtime, read, now)
    st = scan(None, 0)
    check("first look marks the end, reports nothing (yesterday's traceback is history)",
          st["crash"] is None and st["off"] == len(log_["text"]))
    log_["text"] += "a\nb\n" + tb
    st = scan(st, 10)
    check("a new traceback is a crash, with its exception line",
          st["crash"] and st["crash"]["exc"] == "NameError: name 'y' is not defined")
    log_["text"] += "Traceback (most recent call last):\n  File \"z.py\", line 2\n"
    st2 = scan(st, 20)
    check("a traceback half-written is left for the next look",
          st2["off"] < len(log_["text"]) and st2["crash"]["exc"].startswith("NameError"))
    log_["text"] += "    boom()\nValueError: bad\n"
    st3 = scan(st2, 30)
    check("...and read whole once it is", st3["crash"]["exc"] == "ValueError: bad")
    log_["text"] += "".join(f"line {i}\n" for i in range(6))
    st4 = scan(st3, 40, mtime=40)
    check("a clean run after it, still being written: not yet over", st4["crash"])
    st5 = scan(st4, 40 + P.QUIET_S, mtime=40)
    check("quiet for QUIET_S after enough clean lines: over", st5["crash"] is None)
    # A log written every minute is never quiet for QUIET_S; its crash must
    # still end once it has gone on cleanly for STEADY_S.
    busy = {"ino": 1, "off": st3["off"], "crash": dict(st3["crash"]), "clean": 0, "hits": {}}
    t = 30
    for _ in range(4):
        t += 60
        log_["text"] += "".join(f"tick {t} {i}\n" for i in range(3))
        busy = scan(busy, t, mtime=t)
    check("a busy log, clean lines but within STEADY_S of the crash: not yet over",
          busy["crash"] and busy["clean"] >= P.CLEAN_LINES)
    t = 30 + P.STEADY_S
    log_["text"] += "tick\n"
    busy = scan(busy, t, mtime=t)
    check("a busy log written within the last minute, STEADY_S clean since the crash: over",
          busy["crash"] is None)
    busy2 = {"ino": 1, "off": len(log_["text"].encode()), "crash": dict(st3["crash"]), "clean": 0, "hits": {}}
    log_["text"] += "tick\n"
    busy2 = scan(busy2, 30 + P.STEADY_S, mtime=30 + P.STEADY_S)
    check("...but not on time alone: too few clean lines keeps it open", busy2["crash"])
    log_["text"] = "rotated\n" + tb
    st6 = scan(st5, 500)
    check("a log rotated (smaller than where we were) is read from its start",
          st6["crash"] and st6["crash"]["exc"].startswith("NameError"))
    pats = [{"regex": r"watchdog: Gateway API \d+ down", "repeat": 3, "window_min": 30}]
    text = "".join(f"[2026-12-17 00:{m:02d}:00] watchdog: Gateway API 4002 down\n"
                   for m in (4, 10, 16))
    log_["text"] = text
    st = P.scan_log({"ino": 1, "off": 0}, len(text), 1, 0, read,
                    _ts(2026, 12, 17, 0, 20), pats)
    check("repeated lines are counted by their own timestamps, within the window",
          len(st["hits"][pats[0]["regex"]]) == 3)
    st = P.scan_log(st, len(text), 1, 0, read, _ts(2026, 12, 17, 1, 0), pats)
    check("and age out of it", st["hits"][pats[0]["regex"]] == [])


def test_trader_snippet_asks_the_gateway_once():
    print("\ngateway: the trader's check asked once, not four times a minute apart")
    # Live on 2026-12-17: check_gateway()'s four tries 60 s apart ran past the
    # snippet's 60 s timeout whenever the port was down, so the gateway check
    # read "unknown" for exactly the outage it exists to see.
    check("the snippet calls check_gateway(attempts=1)",
          "check_gateway(attempts=1)" in P.TRADER_SNIPPET)


def test_report_and_silkworm_probes():
    print("\nreport and silkworm: the report ran and wrote its snapshot; the bot's own threads")
    import plistlib
    plist = plistlib.dumps({"StandardOutPath": f"{TRADER_CWD}/data/paper_report.log",
                            "StartCalendarInterval": [{"Hour": 13, "Minute": 30, "Weekday": w}
                                                      for w in range(1, 6)]})

    class S(Replay):
        def read_bytes(self, path):
            return plist

        def exists(self, path):
            return str(path).endswith(".plist") or super().exists(path)

    def run(log_mtime, snap):
        logs = {"data/paper_report.log": lambda now: ("x\n", log_mtime),
                "data/paper_equity.csv": lambda now: (snap, 0)}
        s = S(logs, lambda now: True)
        s.t = _ts(2026, 12, 17, 14, 0)
        return P.make_report(s, {"trader": {}})({"slug": "trader",
                                                  "scope": {"cwd": TRADER_CWD}}, None)
    fresh = "date,sleeve,v\n2026-12-16,A,1\n"
    r = run(_ts(2026, 12, 17, 13, 30, 9), fresh)
    check("ran at 13:30 and the snapshot is yesterday's: ok", r["status"] == H.OK, r)
    r = run(_ts(2026, 12, 16, 13, 30, 9), fresh)
    check("its log not written since yesterday: the run was missed", r["status"] == H.FAIL
          and "did not run" in r["summary"], r["summary"])
    r = run(_ts(2026, 12, 17, 13, 30, 9), "date,sleeve,v\n2026-12-09,A,1\n")
    check("a snapshot a week old fails", r["status"] == H.FAIL and "snapshot" in r["summary"])

    class Up(Replay):
        def connect(self, host, port, timeout):
            return port != 8790
    s = Up({}, lambda now: True)
    r = P.make_silkworm(s, {}, daemons_status=lambda: {
        "count": 9, "alive": 8, "dead": [{"name": "queue", "reason": "RuntimeError: x"}]})(
        {"slug": "mini"}, None)
    check("the dashboard down and a dead thread both fail, by name", r["status"] == H.FAIL
          and "dashboard" in r["summary"] and "queue" in r["summary"], r["summary"])


def test_bot_wires_the_monitor():
    print("\nbot: the monitor runs, escalates new failures and closes recovered ones")
    src = (BASE / "bot.py").read_text()
    check("a 'monitor' daemon runs it", 'daemons.start(_health_monitor, "monitor"' in src)
    announce = src.split("def announce_health", 1)[1].split("\ndef ", 1)[0]
    check("a newly opened item escalates, and pushes unless it joined an open incident",
          "escalate_health(rec)" in announce and 'get("joined")' in announce
          and "PUSH.event(push.health_message" in announce)
    run_health = src.split("def run_health", 1)[1].split("\ndef ", 1)[0]
    check("the daily pass hands every result to recovery too", "on_record=recover_health"
          in run_health)
    check("the monitor skips a beat while the daily pass runs", "HEALTH_BUSY.is_set()"
          in src.split("def _health_monitor", 1)[1].split("\ndef ", 1)[0])
    check("the silkworm check reads this process's threads",
          "health_probes.DAEMONS = daemons.status" in src)
    ns = lift("wake_operator", OPERATOR=types.SimpleNamespace(thread=lambda: ""),
              absent=("task_store",))
    check("no operator thread: no wake-up, and nothing raised", ns["wake_operator"]("g", "t", "r")
          == "")


# --- the independent review's findings, each pinned ---------------------------------

def test_monitor_review_urgent_push_and_runbook_survive_a_quieter_opener():
    print("\nmonitor: joblogs opening the Gateway's incident first swallows nothing")
    d = Path(tempfile.mkdtemp())
    store, ts = H.HealthStore(d / "h.json"), T.TaskStore(d / "t.json")
    lines = {"project": "trader", "check": "joblogs", "status": H.FAIL,
             "summary": "ibc.log: the Gateway relaunch failed 2 times",
             "fingerprint": "repeat:ibc.log:process is already running", "evidence": []}
    inc = M.escalate(store, ts, lines, now=1000)
    filed = _monitor_tasks(ts)
    check("the Gateway's incident opened by its watchdog's lines files the read-only "
          "Gateway diagnosis, never a code fix",
          inc["group"] == "trader-broker" and len(filed) == 1
          and filed[0]["role"] == "researcher" and "Gateway" in filed[0]["title"],
          [(t["role"], t["title"]) for t in filed])
    gw = {"project": "trader", "check": "gateway", "status": H.FAIL, "summary": "port down",
          "evidence": []}
    joined = M.escalate(store, ts, gw, now=1100)
    check("the Gateway then joins it ...", joined.get("joined") and len(_monitor_tasks(ts)) == 1)
    check("... and is still an URGENT kind, so the bot pushes it anyway",
          push.urgent(gw) and not push.urgent(lines))
    src = (BASE / "bot.py").read_text()
    announce = src.split("def announce_health", 1)[1].split("\ndef ", 1)[0]
    check("announce_health never folds an urgent push into an incident",
          'get("joined") or push.urgent(rec)' in announce)


def test_monitor_review_incidents_cannot_stick():
    print("\nmonitor: an incident nothing keeps open is closed, so its group is heard again")
    d = Path(tempfile.mkdtemp())
    store, ts = H.HealthStore(d / "h.json"), T.TaskStore(d / "t.json")
    told = []
    gw = {"project": "trader", "check": "gateway", "status": H.FAIL, "summary": "down",
          "evidence": []}
    store.record("trader", "gateway", H.result(H.FAIL, "down"), 1000)
    M.escalate(store, ts, gw, now=1000)
    store.forget("trader", "gateway")              # retired: the check no longer runs
    M.reconcile(store, now=1100, tell=told.append)
    check("a member retired: closed, said once", not store.incidents() and len(told) == 1, told)
    store.record("trader", "gateway", H.result(H.FAIL, "down"), 2000)
    M.escalate(store, ts, gw, now=2000)
    store.record("trader", "gateway", H.unknown("offline"), 2100)
    M.reconcile(store, now=2200)
    check("unknown for a while keeps it open", "trader-broker" in store.incidents())
    M.reconcile(store, now=2100 + M.UNSEEN_MAX_S + 1, tell=told.append)
    check("unknown for UNSEEN_MAX_S closes it", not store.incidents())
    a = {"project": "trader", "check": "joblogs", "status": H.FAIL, "evidence": [],
         "summary": "x", "fingerprint": "crash:paper_report.log:NameError"}
    b = dict(a, fingerprint="crash:paper_report.log:NameError,crash:paper_trade.log:KeyError")
    M.escalate(store, ts, b, now=3000)
    store.record("trader", "joblogs", H.result(H.FAIL, "x", fingerprint=a["fingerprint"]), 3100)
    M.reconcile(store, now=3200)
    check("one of two crashed logs running clean again is the same incident, smaller",
          M.covers(M.group_of(b), M.group_of(a)) and any(
              g.startswith("trader-crash") for g in store.incidents()))
    M.recover(store, dict(a, status=H.OK), now=3300)
    check("and recovery closes every incident the check is on",
          not any(g.startswith("trader-crash") for g in store.incidents()))
    store.set_incident("g1", {"group": "g1", "failing": ["trader/disk", "trader/joblogs"],
                              "members": ["trader/disk", "trader/joblogs"]})
    store.set_incident("g2", {"group": "g2", "failing": ["trader/joblogs"],
                              "members": ["trader/joblogs"]})
    M.recover(store, dict(a, status=H.OK), now=3400)
    check("a check on two incidents: the one it alone held closes, though the first "
          "still has another member", sorted(store.incidents()) == ["g1"]
          and store.incidents()["g1"]["failing"] == ["trader/disk"], store.incidents())


def test_monitor_review_second_crash_is_its_own_incident():
    print("\nmonitor: a second log crashing while the first still does is escalated")
    tb = ("Traceback (most recent call last):\n  File \"x.py\", line 1, in <module>\n"
          "    go()\nKeyError: 'px'\n")
    report_runs = _report_runs()
    logs = {"data/paper_report.log": lambda now: (report_runs[0]
                                                  + (report_runs[2] if now >= 2e9 + 100 else ""),
                                                  2e9 + 100),
            "data/paper_trade.log": lambda now: ("start\n" + (tb if now >= 2e9 + 1000 else ""),
                                                 2e9 + 1000)}
    mon, sys_, store, ts, got = _rig(logs, lambda now: True, ("joblogs",),
                                     {"crash_logs": ["data/paper_report.log",
                                                     "data/paper_trade.log"]})
    _run(mon, sys_, 2e9, 2e9 + 2400)
    filed = _monitor_tasks(ts)
    check("two crashes, two fix tasks, two notifications",
          len(filed) == 2 and len(got["push"]) == 2
          and "KeyError" in filed[-1]["goal"], [t["goal"][:80] for t in filed])


def test_monitor_review_nightly_watchdog_lines_and_stale_pending():
    print("\nmonitor: one 'already running' at the nightly restart is not paged; old blips expire")
    night = _ts(2026, 8, 21, 23, 45)
    res = {"fingerprint": "repeat:ibc.log:process is already running"}
    check("the watchdog's lines in the nightly window wait NIGHT_MAX_S",
          not M.confirmed("joblogs", {"first": night, "count": 3}, night + 600, None, res)
          and M.confirmed("joblogs", {"first": night, "count": 3}, night + M.NIGHT_MAX_S,
                          None, res))
    pat = next(p for p in P.PATTERNS if "already running" in p["regex"])
    check("and 'already running' needs two within its window", pat["repeat"] >= 2)
    d = Path(tempfile.mkdtemp())
    store, ts = H.HealthStore(d / "h.json"), T.TaskStore(d / "t.json")
    answers = iter([H.result(H.FAIL, "down"), H.result(H.FAIL, "down")])
    opened = []
    mon = M.Monitor(store, ts, lambda: [{"slug": "mini", "scope": {}}], None,
                    registry={"disk": H.Check("disk", lambda rec, gh: next(answers))},
                    on_open=lambda row, item: opened.append(row))
    mon.tick(1000)
    mon.next_at.clear()
    mon.tick(1000 + M.STALE_PENDING_S + 60)
    check("a failure hours after the last one starts over: not confirmed", not opened)


def test_monitor_review_offsets_are_bytes_and_one_lock():
    print("\njoblogs: offsets in bytes; the daily pass and the monitor share one lock")
    text = {"b": b"ok \xff\xfe line\n"}

    def read(start, n):
        return text["b"][start:start + n]
    st = P.scan_log({"ino": 1, "off": 0}, len(text["b"]), 1, 0, read, 10)
    check("a stray byte does not walk the offset past the end",
          st["off"] == len(text["b"]), st["off"])
    text["b"] += b"half a li"
    st2 = P.scan_log(st, len(text["b"]), 1, 0, read, 20)
    check("a half-written line waits", st2["off"] == st["off"])
    src = (BASE / "bot.py").read_text()
    rh = src.split("def run_health", 1)[1].split("\ndef ", 1)[0]
    hm = src.split("def _health_monitor", 1)[1].split("\ndef ", 1)[0]
    check("the daily pass holds HEALTH_LOCK, the monitor is built with it",
          "with HEALTH_LOCK:" in rh and "lock=HEALTH_LOCK" in hm)
    check("the daily pass leaves the fast checks to a living monitor (skip=), and hands "
          "them back if its thread died", "skip=skip" in rh and "daemons.dead()" in rh)
    d = Path(tempfile.mkdtemp())
    store, ts = H.HealthStore(d / "h.json"), T.TaskStore(d / "t.json")
    ran = []
    reg = {n: H.Check(n, lambda rec, gh, n=n: ran.append(n) or H.result(H.OK, "fine"))
           for n in ("disk", "ci")}
    H.run_all(store, ts, [{"slug": "mini"}], None, registry=reg, skip={"disk"})
    check("run_all(skip=) runs the rest, and keeps the skipped check's record",
          ran == ["ci"])


# --- the network: 2026-12-18's router outage -------------------------------------

class NetWorld(P.System):
    """The mini through 2026-12-18 15:50-18:40 PT, as its own logs tell it
    (tailscaled.log, bot.err.log): the router's internet gone 17:46-18:04:48
    (Tailscale offline, the router's UPnP external address 0.0.0.0), names
    failing on until the restart at 18:15; then, at 18:30, serve's config
    found missing (the case `silkworm tailscale on` fixes)."""

    def __init__(self, ts_fix):
        import netstate as N
        self.N, self.F = N, ts_fix
        self.t = _ts(2026, 12, 18, 15, 50)
        self.dns = ts_fix["status_running"]["Self"]["DNSName"].rstrip(".")
        live = ts_fix["serve_live"]
        self.serve = {"TCP": live["TCP"], "Web": {f"{self.dns}:443":
                                                   next(iter(live["Web"].values()))}}
        self.serve_lost_at = _ts(2026, 12, 18, 18, 30)
        self.heal_fixes = True
        self.heals = []

    def phase(self):
        t = self.t
        if _ts(2026, 12, 18, 17, 46) <= t < _ts(2026, 12, 18, 18, 4, 48):
            return self.N.OFFLINE
        if _ts(2026, 12, 18, 18, 4, 48) <= t < _ts(2026, 12, 18, 18, 15, 30):
            return self.N.DNS_DOWN
        return self.N.ONLINE

    def now(self):
        return self.t

    def clock(self):
        return 0.0

    def env(self, name):
        return None

    def network(self):
        return self.N._out(self.phase(), "192.168.254.254", "replayed")

    def resolve(self, name, timeout):
        return self.phase() == self.N.ONLINE

    def http_get(self, url, headers, timeout):
        if self.t >= self.serve_lost_at and not self.healed():
            raise P.Unavailable("refused")
        return 200, "{}"

    def healed(self):
        return bool(self.heals) and self.heal_fixes

    def run(self, argv, timeout, cwd=None):
        st = json.loads(json.dumps(self.F["status_running"]))
        st["Self"]["Online"] = self.phase() == self.N.ONLINE
        if argv[1:3] == ["serve", "status"]:
            gone = self.t >= self.serve_lost_at and not self.healed()
            return 0, json.dumps(self.F["serve_empty"] if gone else self.serve), ""
        return 0, json.dumps(st), ""


def _net_rig(world, also_failing=None):
    """A Monitor over the mini's network and tailscale checks, plus a stand-in
    for every check that needs the internet (it fails whenever the network
    is not online), wired as bot._health_monitor wires it."""
    d = Path(tempfile.mkdtemp())
    store, ts = H.HealthStore(d / "health.json"), T.TaskStore(d / "tasks.json")
    reg = {n: c for n, c in P.register_all(world, {}, registry={}).items()
           if n in ("network", "tailscale")}
    reg["tailscale"] = H.Check("tailscale", P.scrubbed(
        P.make_tailscale(world, {}, find_bin=lambda: "/opt/homebrew/bin/tailscale")),
        lambda r: r.get("slug") == "mini", "", P.DECISIONS["tailscale"])
    import netstate as N

    def needs_internet(rec, gh):
        if world.phase() != N.ONLINE:
            return H.result(H.FAIL, "github unreachable", ["urlopen error"])
        return H.result(H.OK, "fine")
    reg["silkworm"] = H.Check("silkworm", needs_internet, lambda r: r.get("slug") == "mini")
    got = {"opened": [], "told": [], "net": [], "heal": [], "healed": []}

    def on_open(row, item):
        got["opened"].append((world.t, row["check"], row["summary"]))

    def heal(op, row):
        world.heals.append((world.t, op))
        return {"ok": True, "tail": "serve --bg 8790"}

    mon = M.Monitor(store, ts, lambda: [{"slug": "mini", "scope": {}}], gh=None, registry=reg,
                    on_open=on_open, on_record=lambda row: M.recover(
                        store, row, now=world.t, tell=lambda t: got["told"].append(t)),
                    clock=lambda: world.t, net_look=world.network,
                    on_net=lambda ev, w: got["net"].append((world.t, ev, dict(w.last or {}))),
                    heal=heal, on_heal=lambda row, op, out, fixed: got["healed"].append(
                        (world.t, op, fixed)))
    return mon, store, got


def test_network_outage_holds_checks_and_heals_tailscale():
    print("\nthe router outage of 2026-12-18, replayed minute by minute")
    import netstate as N
    F = json.loads((BASE / "tests" / "fixtures" / "health" / "tailscale.json").read_text())
    w = NetWorld(F)
    mon, store, got = _net_rig(w)
    end = _ts(2026, 12, 18, 18, 50)
    statuses = []
    while w.t < end:
        mon.tick(w.t)
        statuses.append((w.t, (store.get("mini", "network") or {}).get("status")))
        w.t += 60
    at = lambda *hm: _ts(2026, 12, 18, *hm)  # noqa: E731
    opened = [(c, s) for t, c, s in got["opened"]]
    check("no item opened for tailscale or the internet-needing checks during the outage "
          "or its grace -- they were the router's, not theirs",
          not [o for o in got["opened"] if o[1] in ("silkworm", "tailscale")
               and o[0] < at(18, 30)], got["opened"])
    check("the outage is seen on its second bad look and told when it ends: down 17:47, up "
          "when names resolve again (18:16)",
          [(e, datetime.fromtimestamp(t).strftime("%H:%M")) for t, e, _ in got["net"]][:2]
          == [("down", "17:47"), ("up", "18:16")], got["net"])
    up = got["net"][1][2]
    check("the up event carries the outage: its worst state and the held checks",
          up.get("worst") == N.OFFLINE and "mini/silkworm" in (up.get("held") or [])
          and "mini/tailscale" in (up.get("held") or []), up)
    settled = [x for x in got["net"] if x[1] == "settled"]
    check("after the grace and a confirm window: settled, everything held passing again",
          len(settled) == 1 and at(18, 25) < settled[0][0] < at(18, 32)
          and set(settled[0][2]["after"].values()) == {H.OK}, settled)
    net_open = [o for o in got["opened"] if o[1] == "network"]
    check("the network check itself: DNS failing with the internet back opens its item "
          "once confirmed (5 min) -- the owner's DNS setting, not a hold",
          len(net_open) == 1 and at(18, 9) <= net_open[0][0] <= at(18, 12)
          and "DNS" in net_open[0][2], net_open)
    offline_rows = [s for t, s in statuses if at(17, 50) <= t < at(18, 4)]
    check("while the router was down the network check only warned",
          set(offline_rows) == {H.WARN}, set(offline_rows))
    check("and it recovers to ok after", statuses[-1][1] == H.OK, statuses[-1])
    check("18:30, serve's config gone: healed with tailscale-on once, before any page",
          [op for t, op in w.heals] == ["tailscale-on"] and at(18, 31) <= w.heals[0][0]
          <= at(18, 34) and got["healed"] and got["healed"][0][2] is True, (w.heals, got["healed"]))
    check("and the heal fixed it, so no tailscale item ever opened",
          not [o for o in got["opened"] if o[1] == "tailscale"]
          and (store.get("mini", "tailscale") or {}).get("status") == H.OK, got["opened"])


def test_a_heal_that_does_not_take_pages_and_is_bounded():
    print("\nself-heal: tried, probed again, paged when it did not take; never in a loop")
    F = json.loads((BASE / "tests" / "fixtures" / "health" / "tailscale.json").read_text())
    w = NetWorld(F)
    w.t = _ts(2026, 12, 18, 18, 20)
    w.heal_fixes = False
    mon, store, got = _net_rig(w)
    while w.t < _ts(2026, 12, 18, 20, 30):
        mon.tick(w.t)
        w.t += 60
    ts_open = [o for o in got["opened"] if o[1] == "tailscale"]
    check("the heal ran, did not take, and the item opened (the owner is paged) right after",
          w.heals and len(ts_open) == 1 and ts_open[0][0] == w.heals[0][0]
          and "does not forward" in ts_open[0][2], (w.heals, ts_open))
    gaps = [b[0] - a[0] for a, b in zip(w.heals, w.heals[1:])]
    check(f"at most {M.HEAL_MAX} heals, at least {M.HEAL_GAP_S // 60} min apart",
          len(w.heals) == M.HEAL_MAX and all(g >= M.HEAL_GAP_S for g in gaps), w.heals)
    check("each one told", len(got["healed"]) == M.HEAL_MAX
          and not any(f for _, _, f in got["healed"]))


def test_monitor_without_a_network_look_holds_nothing():
    print("\nno net_look (tests, an old caller): nothing held, as before")
    F = json.loads((BASE / "tests" / "fixtures" / "health" / "tailscale.json").read_text())
    w = NetWorld(F)
    w.t = _ts(2026, 12, 18, 17, 50)
    mon, store, got = _net_rig(w)
    mon.net_look = None
    for _ in range(5):
        mon.tick(w.t)
        w.t += 60
    check("the outage's failures confirm and open as they always did",
          [o[1] for o in got["opened"]].count("silkworm") == 1, got["opened"])


def test_daily_pass_waiting_out_an_outage_sees_it_end():
    import threading as _th
    import netstate as N
    print("\nthe daily pass waits out an outage -- and sees the network come back itself")
    clock = {"t": _ts(2026, 12, 18, 17, 50)}
    back = _ts(2026, 12, 18, 18, 5)

    def look():
        return N._out(N.OFFLINE if clock["t"] < back else N.ONLINE, "gw", "replayed")
    d = Path(tempfile.mkdtemp())
    store, ts = H.HealthStore(d / "health.json"), T.TaskStore(d / "tasks.json")
    mon = M.Monitor(store, ts, lambda: [], None, registry={}, clock=lambda: clock["t"],
                    net_look=look)
    mon.tick(clock["t"])
    clock["t"] += 60
    mon.tick(clock["t"])
    check("the outage is on when the pass starts", mon.net.quiet(clock["t"]))
    busy = _th.Event()
    busy.set()                      # as _health_scheduler holds it around run_health
    ran = []

    def sleep(s):
        clock["t"] += s
        if not busy.is_set() and not ran:
            mon.tick(clock["t"])    # the monitor's own loop: skipped while busy
    fake_health = types.SimpleNamespace(
        run_all=lambda *a, **k: ran.append(clock["t"]) or [], gh_cli=None, OK="ok")
    ns = lift("run_health", HEALTH=store, MONITOR=mon,
              daemons=types.SimpleNamespace(dead=lambda: []),
              time=types.SimpleNamespace(time=lambda: clock["t"], sleep=sleep),
              health=fake_health, HEALTH_LOCK=_th.RLock(), task_store=ts,
              health_probes=types.SimpleNamespace(projects_with_mini=lambda recs: []),
              project_store=types.SimpleNamespace(all=lambda **k: [], scope_for=None),
              announce_health=None, recover_health=None,
              log=types.SimpleNamespace(info=lambda *a: None),
              operator_tell=lambda text: None, monitor=M, netstate=N)
    ns["run_health"]()
    check("it runs once the network is back and the grace is over -- not after the 2h cap",
          ran and back + N.GRACE_S <= ran[0] <= back + N.GRACE_S + 120,
          [datetime.fromtimestamp(t).strftime("%H:%M") for t in ran])
    check("and the monitor told the outage's end on the way", mon.net.last
          and mon.net.last["end"] >= back, mon.net.last)
