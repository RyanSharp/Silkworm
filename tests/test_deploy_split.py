"""A deploy restarts only what the change touches, and never waits on turns.

Two halves (README, "Deploys that do not wait"): a change that is nothing the
bot runs restarts the dashboard alone (deployscope.py, deploy_dashboard), the
bot neither drained nor restarted; a change that is restarts the bot under
whatever is running, which the new bot takes over (bot.adopt_runs, tested in
test_adopt.py) -- waiting only for what it cannot take over.
"""

from harness import *  # noqa: F401,F403

import urllib.request

import deployscope as DS


def _tree(files: dict) -> Path:
    d = Path(tempfile.mkdtemp())
    for name, text in files.items():
        (d / name).parent.mkdir(parents=True, exist_ok=True)
        (d / name).write_text(text)
    return d


def test_which_process_a_change_needs():
    print("\ndeployscope: a file is the dashboard's only when nothing else imports it")
    tree = _tree({
        "bot.py": "import shared\nimport lazy_user\n",
        "lazy_user.py": "def f():\n    import lazily\n",
        "lazily.py": "",
        "shared.py": "",
        "visualizer.py": "import shared\nimport vizonly\nfrom vizdeep import x\n",
        "vizonly.py": "import vizdeep\n",
        "vizdeep.py": "x = 1\n",
        "smoke.py": "",
    })
    mods = DS.modules(tree)
    check("visualizer.py and what only it reaches are the dashboard's",
          DS.viz_only_modules(mods) == {"visualizer", "vizonly", "vizdeep"},
          DS.viz_only_modules(mods))
    c = DS.classify(["visualizer.py", "vizonly.py", "assets/three/x.js"], tree)
    check("so a change to only those restarts only the dashboard",
          c["scope"] == DS.VIZ and not c["bot"], c)
    for path, why in (("shared.py", "imported by both"),
                      ("lazily.py", "imported only inside a bot function"),
                      ("smoke.py", "a script nothing imports"),
                      ("health.toml", "a file the bot reads"),
                      ("requirements.txt", "anything not placed"),
                      ("gone.py", "a module no longer there")):
        c = DS.classify(["visualizer.py", path], tree)
        check(f"one {why} needs the bot", c["scope"] == DS.BOT and c["bot"] == [path], c)
    c = DS.classify(["tests/test_x.py", "docs/a.md", "README.md", "bin/silkworm",
                     ".gitignore"], tree)
    check("tests, docs, the CLI and markdown need neither", c["scope"] == DS.NONE, c)
    unread = _tree({"bot.py": "import broken\n", "broken.py": "def (:\n",
                    "visualizer.py": "import v2\n", "v2.py": ""})
    check("a module that will not parse could import anything: nothing is the dashboard's "
          "alone beside it",
          DS.classify(["v2.py"], unread)["scope"] == DS.BOT,
          DS.classify(["v2.py"], unread))
    viz_broken = _tree({"bot.py": "import shared\n", "shared.py": "",
                        "visualizer.py": "import shared\nimport broken\n",
                        "broken.py": "def (:\n"})
    c = DS.classify(["bot.py", "shared.py"], viz_broken)
    check("an unreadable module the dashboard imports does not make the bot's files "
          "the dashboard's", c["scope"] == DS.BOT and c["bot"] == ["bot.py", "shared.py"]
          and not DS.viz_only_modules(DS.modules(viz_broken)), c)
    check("a difference git cannot read is the bot's",
          DS.between(tree, "nope", "nada")["scope"] == DS.BOT)
    real = DS.viz_only_modules(DS.modules(BASE))
    check("in this checkout: visualizer.py is the dashboard's, bot.py and the runner are not",
          "visualizer" in real and not {"bot", "claude_runner", "revision", "live"} & real,
          sorted(real))


def test_deploy_scope_takes_the_dashboard_path_only_when_it_is_sure():
    cli = _load_cli()
    print("\ndeploy_scope: the dashboard alone only when the bot can be told and runs nothing changed")
    head, ran = "h" * 40, "r" * 40
    ok = {"online": True, "deploy": {"dashboard_only": True},
          "revision": {"started": ran}}
    viz = lambda repo, a, b: {"scope": "viz", "files": ["visualizer.py"], "viz": ["visualizer.py"],
                              "bot": []}
    bot = lambda repo, a, b: {"scope": "bot", "files": ["bot.py"], "bot": ["bot.py"], "viz": []}
    check("a dashboard-only change takes the dashboard path",
          cli.deploy_scope(ok, head, between=viz)["path"] == "dashboard")
    p = cli.deploy_scope(ok, head, between=bot)
    check("one the bot runs restarts the bot, naming the file",
          p["path"] == "bot" and "bot.py" in p["why"], p)
    for label, st in (("a bot not answering", {}),
                      ("a bot that cannot be told (from before this)",
                       {**ok, "deploy": {}}),
                      ("a bot running uncommitted code",
                       {**ok, "revision": {"started": ran, "dirty": True}}),
                      ("a bot whose revision is unknown", {**ok, "revision": {}})):
        check(f"{label}: the bot restarts", cli.deploy_scope(st, head, between=viz)["path"] == "bot")


class _Pin:
    def __init__(self, fail_boot=()):
        self.fail_boot = set(fail_boot)
        self.checked, self.marked, self.outages, self.booted = [], [], [], []

    def boot(self, sha, timeout=90):
        self.booted.append(sha)
        return sha not in self.fail_boot, "did not boot: visualizer.py exited\n    NameError"

    def checkout(self, sha, why=""):
        self.checked.append(sha)
        return True, "/live"

    def last_good(self):
        return "g" * 40

    def mark_good(self, sha, by="deploy"):
        self.marked.append(sha)

    def record_outage(self, entry):
        self.outages.append(entry)

    def stderr_tail(self, n=20):
        return ""


class _Mgr:
    def __init__(self, viz_ok=True):
        self.viz_ok = viz_ok
        self.calls = []

    def restart(self, labels=None):
        self.calls.append("both")
        return True

    def restart_viz(self):
        self.calls.append("viz")
        return self.viz_ok


def _dash(cli, *, viz_runs, takes=True, fail_boot=(), viz_ok=True):
    head, ran = "h" * 40, "r" * 40
    calls = []
    state = {"rev": ran}

    def call(path, payload):
        calls.append((path, dict(payload)))
        if path == "/status":
            return {"online": True, "slack": {"connected": True},
                    "deploy": {"dashboard_only": True, "adopts": True},
                    "revision": {"started": state["rev"]}}
        if path == "/revision":
            if takes:
                state["rev"] = payload["sha"]
                return {"ok": True}
            return {"ok": False, "error": "it changes what the bot runs: bot.py"}
        return {"ok": True}
    seq = list(viz_runs)

    def viz_rev():
        return {"revision": seq.pop(0) if len(seq) > 1 else seq[0]}
    pin, mgr, info = _Pin(fail_boot), _Mgr(viz_ok), {}
    t = [0.0]
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code, why = cli.deploy_onto(
            call, head, now=False, max_wait=3600, manager=mgr, pin=pin,
            scope=lambda st, h: {"path": "dashboard", "why": "1 file changed, none the bot runs"},
            viz_rev=viz_rev, info=info, confirm_s=10, clock=lambda: t[0],
            sleep=lambda s: t.__setitem__(0, t[0] + s))
    return code, why, out.getvalue(), calls, pin, mgr, info, state


def test_a_dashboard_only_deploy_leaves_the_bot_alone_and_rolls_back():
    cli = _load_cli()
    print("\ndeploy: a dashboard-only change restarts the dashboard, never drains the bot")
    head, ran = "h" * 40, "r" * 40
    code, why, out, calls, pin, mgr, info, state = _dash(cli, viz_runs=[head])
    check("it succeeds", code == 0, f"{why}\n{out}")
    check("only the dashboard was restarted", mgr.calls == ["viz"], mgr.calls)
    check("the bot was never drained", not [c for c in calls if c[0] == "/drain"], calls)
    check("the commit was booted before anything moved, then pinned",
          pin.booted == [head] and pin.checked == [head], (pin.booted, pin.checked))
    check("the bot was told, and now reports the new revision",
          ("/revision", {"sha": head}) in calls and state["rev"] == head)
    check("it is the last known good", pin.marked == [head])
    check("and the deploy says which way it went", info.get("path") == "dashboard"
          and "only the dashboard" in cli.deployed_how(info), info)

    code, why, out, calls, pin, mgr, info, state = _dash(cli, viz_runs=["x" * 40, ran])
    check("a dashboard that comes back on the wrong revision fails the deploy",
          code == 1 and "did not come up on the dashboard" in why, why)
    check("and is rolled back to what the bot runs, restarted again",
          pin.checked == [head, ran] and mgr.calls == ["viz", "viz"], (pin.checked, mgr.calls))
    check("the bot is told the old revision, and was never restarted",
          ("/revision", {"sha": ran}) in calls and "both" not in mgr.calls)
    check("the rollback is recorded, and said", pin.outages and pin.outages[0]["rolled_back"]
          == {**pin.outages[0]["rolled_back"], "from": head, "to": ran, "ok": True}
          and f"rolled back to {ran[:8]}" in why, why)
    check("nothing is marked good", not pin.marked)

    code, why, out, calls, pin, mgr, info, state = _dash(cli, viz_runs=[head], takes=False)
    check("a bot that will not take the revision (it says it runs something changed) "
          "rolls the pin back, so its code on disk is what it runs",
          code == 1 and pin.checked == [head, ran] and "would not take it" in why
          and not pin.marked, f"{why} {pin.checked}")

    code, why, out, calls, pin, mgr, info, state = _dash(cli, viz_runs=[head], fail_boot=[head])
    check("a commit that does not boot moves nothing and restarts nothing",
          code == 1 and not pin.checked and not mgr.calls and "does not boot" in why, why)


def test_a_rollback_after_two_dashboard_deploys_goes_to_the_second():
    """After dashboard-only deploys the bot reports the last commit it took,
    not the one it booted from; a failed deploy after two of them rolls the
    dashboard back to the second -- not the boot commit, not the first, and
    not the pin's own last-good record."""
    cli = _load_cli()
    print("\ndeploy: two dashboard-only deploys, then a failed third, roll back to the second")
    booted, first, second, third = "b" * 40, "1" * 40, "2" * 40, "3" * 40
    state = {"rev": booted}
    calls = []

    def call(path, payload):
        calls.append((path, dict(payload)))
        if path == "/status":
            return {"online": True, "slack": {"connected": True},
                    "deploy": {"dashboard_only": True, "adopts": True},
                    "revision": {"started": state["rev"]}}
        if path == "/revision":
            state["rev"] = payload["sha"]
            return {"ok": True}
        return {"ok": True}
    pin, mgr = _Pin(), _Mgr()
    t = [0.0]

    def deploy(head, serves):
        calls.clear()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code, why = cli.deploy_onto(
                call, head, now=False, max_wait=3600, manager=mgr, pin=pin,
                scope=lambda st, h: {"path": "dashboard", "why": "visualizer.py only"},
                viz_rev=lambda: {"revision": serves}, info={}, confirm_s=10,
                clock=lambda: t[0], sleep=lambda s: t.__setitem__(0, t[0] + s))
        return code, why, out.getvalue()

    code, why, out = deploy(first, first)
    check("the first dashboard-only deploy succeeds", code == 0 and state["rev"] == first,
          f"{why}\n{out}")
    code, why, out = deploy(second, second)
    check("so does the second, and the bot now reports it", code == 0 and state["rev"] == second,
          f"{why}\n{out}")
    pin.checked.clear()
    calls.clear()
    mgr.calls.clear()

    def viz_rev():
        return {"revision": "x" * 40 if pin.checked[-1] == third else pin.checked[-1]}
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code, why = cli.deploy_onto(
            call, third, now=False, max_wait=3600, manager=mgr, pin=pin,
            scope=lambda st, h: {"path": "dashboard", "why": "visualizer.py only"},
            viz_rev=viz_rev, info={}, confirm_s=10,
            clock=lambda: t[0], sleep=lambda s: t.__setitem__(0, t[0] + s))
    check("a third that does not come up fails", code == 1
          and "did not come up on the dashboard" in why, f"{why}\n{out.getvalue()}")
    check("and the pin goes back to the second, the bot's reported revision",
          pin.checked == [third, second], pin.checked)
    check("not to the boot commit, the first, or the pin's last-good record",
          not {booted, first, pin.last_good()} & set(pin.checked[1:]), pin.checked)
    told = [c[1]["sha"] for c in calls if c[0] == "/revision"]
    check("during the third deploy the bot is told the second again, last, and still "
          "reports it", told and told[-1] == second and state["rev"] == second, calls)
    check("the rollback is recorded from the third to the second", pin.outages
          and pin.outages[-1]["rolled_back"]["from"] == third
          and pin.outages[-1]["rolled_back"]["to"] == second
          and pin.outages[-1]["rolled_back"]["ok"], pin.outages[-1:])
    check("only the dashboard was ever restarted", set(mgr.calls) == {"viz"}, mgr.calls)
    check("the second stays the last known good", pin.marked == [first, second], pin.marked)


class _AdoptingBot:
    """The bot's API as a deploy sees it: two running -- one mid-run (a
    restart would not cut it off), one finishing until `finishing_until`."""

    def __init__(self, clock, finishing_until=0.0, head="h" * 40):
        self.clock, self.finishing_until, self.head = clock, finishing_until, head
        self.restarted = False
        self.stopped = False
        self.calls = []

    def __call__(self, path, payload):
        self.calls.append(path)
        if path == "/drain" and (payload or {}).get("action") == "stop":
            self.stopped = True
        if path == "/status":
            if self.restarted:
                return {"online": True, "slack": {"connected": True},
                        "revision": {"started": self.head},
                        "adopted": {"prompts": ["tsk_turn"], "tasks": []}}
            return {"online": True, "slack": {"connected": True},
                    "deploy": {"adopts": True, "dashboard_only": True},
                    "revision": {"started": "o" * 40}}
        if path == "/drain":
            rows = [] if self.restarted else [
                {"id": "tsk_turn", "kind": "task", "title": "a long turn", "live": True,
                 "adoptable": True}]
            if not self.restarted and self.clock() < self.finishing_until:
                rows.append({"id": "tsk_verifying", "kind": "task", "title": "its tests",
                             "live": True, "adoptable": False})
            return {"ok": True, "draining": True, "adopts": True, "running": rows}
        return {}


def test_a_bot_restart_goes_out_under_running_turns():
    cli = _load_cli()
    print("\ndeploy: the bot restarts under running turns the new bot takes over")
    t = [0.0]
    restarts = []

    class Mgr:
        def restart(self):
            restarts.append(t[0])
            bot.restarted = True
            return True
    for finishing, label in ((0, "with only a turn mid-run"),
                             (90, "with a task finishing its tests for 90s")):
        t[0] = 0.0
        restarts.clear()
        bot = _AdoptingBot(lambda: t[0], finishing_until=finishing)
        info = {}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code, why = cli.deploy_onto(
                bot, bot.head, now=False, max_wait=7200, manager=Mgr(),
                scope=lambda st, h: {"path": "bot", "why": "it changes what the bot runs (bot.py)"},
                info=info, confirm_s=10, clock=lambda: t[0],
                sleep=lambda s: t.__setitem__(0, t[0] + s))
        text = out.getvalue()
        check(f"{label}: it deploys", code == 0, f"{why}\n{text}")
        want = finishing + cli.DEPLOY_SETTLE_S
        check(f"{label}: it restarts within a minute of what it cannot take over ending",
              restarts and want <= restarts[0] <= want + 10 and restarts[0] < finishing + 60,
              restarts)
        check(f"{label}: it names the turns it restarted under",
              info.get("under") == ["tsk_turn"] and "tsk_turn" in text, (info, text[-400:]))
        check(f"{label}: and says the new bot took them over",
              info.get("path") == "adopt" and info.get("adopted") == 1
              and "took over 1" in cli.deployed_how(info), info)
    check("a finishing task is still waited for, and said to be",
          "waiting on 1 running that a restart would cut off" in text
          and "tsk_verifying" in text, text)


def test_work_that_ends_during_the_boot_test_is_not_cut_off():
    cli = _load_cli()
    print("\ndeploy: a run that ends while the commit boots is waited for before the restart")
    t = [0.0]
    restarts, pinned = [], []
    bot = _AdoptingBot(lambda: t[0])

    class Pin:
        def last_good(self):
            return "o" * 40

        def boot(self, head):
            # Booting takes a while, and in it the turn's run ends: its task
            # now verifies for 30s, in the bot itself.
            t[0] += 40
            bot.finishing_until = t[0] + 30
            return True, "booted"

        def checkout(self, sha, why):
            pinned.append(sha)
            return True, "/pin"

        def mark_good(self, *a, **k):
            pass

    class Mgr:
        def restart(self):
            restarts.append(t[0])
            bot.restarted = True
            return True
    info = {}
    with contextlib.redirect_stdout(io.StringIO()):
        code, why = cli.deploy_onto(
            bot, bot.head, now=False, max_wait=7200, manager=Mgr(), pin=Pin(),
            scope=lambda st, h: {"path": "bot", "why": "bot.py"},
            info=info, confirm_s=10, clock=lambda: t[0],
            sleep=lambda s: t.__setitem__(0, t[0] + s))
    check("it deploys", code == 0, why)
    check("the restart waits for the run that ended during the boot test",
          restarts and restarts[0] >= bot.finishing_until, (restarts, bot.finishing_until))

    # ... and if that never ends, it gives up with the pin put back.
    t[0] = 0.0
    restarts.clear(), pinned.clear()
    bot = _AdoptingBot(lambda: t[0])

    class StuckPin(Pin):
        def boot(self, head):
            bot.finishing_until = 10 ** 9
            return True, "booted"
    with contextlib.redirect_stdout(io.StringIO()):
        code, why = cli.deploy_onto(
            bot, bot.head, now=False, max_wait=600, manager=Mgr(), pin=StuckPin(),
            scope=lambda st, h: {"path": "bot", "why": "bot.py"},
            info={}, confirm_s=10, clock=lambda: t[0],
            sleep=lambda s: t.__setitem__(0, t[0] + s))
    check("work that never ends: no restart, drain lifted, pin back on what runs",
          code == 1 and not restarts and pinned == [bot.head, "o" * 40]
          and bot.stopped, (code, why, restarts, pinned))


def test_the_operator_may_deploy_while_turns_run_on_a_bot_that_takes_them_over():
    cli = _load_cli()
    print("\noperator deploy: running turns are no reason to refuse when they are taken over")
    status = {"online": True, "revision": {"state": "stale", "behind": 2}}

    def call_for(adopts):
        def call(path, payload):
            if path == "/status":
                return {**status, "deploy": {"adopts": True}} if adopts else status
            if path == "/tasks":
                return {"tasks": [{"id": "tsk_other", "thread": "C9:9.9"}]}
            return {}
        return call
    saved = os.environ.get("SILKWORM_THREAD")
    os.environ["SILKWORM_THREAD"] = "C1:1.0"
    try:
        check("an older bot: another task running still refuses",
              "still running" in cli.operator_deploy_refusal(call_for(False), True, False))
        check("one that takes runs over: no refusal",
              cli.operator_deploy_refusal(call_for(True), True, False) == "")
        check("and the rest still holds: only after a turn, never skipping tests",
              cli.operator_deploy_refusal(call_for(True), False, False)
              and cli.operator_deploy_refusal(call_for(True), True, True))
    finally:
        if saved is None:
            os.environ.pop("SILKWORM_THREAD", None)
        else:
            os.environ["SILKWORM_THREAD"] = saved


def test_after_turn_says_which_way_it_deployed():
    cli = _load_cli()
    print("\ndeploy --after-turn: the thread is told which path the deploy took")
    for info, words in (({"path": "dashboard"}, "only the dashboard was restarted"),
                        ({"path": "adopt", "adopted": 2}, "took over 2"),
                        ({"path": "adopt", "under": []}, "none were running"),
                        ({"path": "drain"}, "once nothing was running")):
        check(f"{info['path']}: says so", words in cli.deployed_how(info), cli.deployed_how(info))
    src = (BASE / "bin" / "silkworm").read_text()
    body = src.split("def after_turn_run", 1)[1].split("\ndef ", 1)[0]
    check("the posted outcome is built from the path deploy_onto took",
          "deployed_how(info)" in body and "info=info" in body)


def test_restart_viz_touches_only_the_dashboard_job():
    cli = _load_cli()
    print("\nrestart_viz: launchd's dashboard job only")
    agents = Path(tempfile.mkdtemp())

    class M(cli.LaunchdManager):
        AGENTS = agents
        stopped, started = [], []

        def _stop(self, label):
            self.stopped.append(label)

        def _start(self, plist):
            self.started.append(plist.stem)

        def _write_plists(self):
            pass

        def _free_ports(self, labels=None):
            self.freed = labels

        def _wait_ports_free(self, timeout=15.0, labels=None):
            self.waited = labels
            return []

        def _report_up(self, verb, labels=None):
            self.reported = labels
            return True
    for lb in M.SERVICES:
        (agents / f"{lb}.plist").write_text("")
    (agents / f"{M.WATCHDOG}.plist").write_text("")
    m = M()
    ok = m.restart_viz()
    check("it stops and starts the dashboard and nothing else",
          ok and m.stopped == ["com.silkworm.viz"] and m.started == ["com.silkworm.viz"],
          (m.stopped, m.started))
    check("and frees, waits on and probes only the dashboard's port",
          m.freed == m.waited == m.reported == ["com.silkworm.viz"])


# --- for real: a dashboard-only commit, a running bot that is not touched -------

def _post(port, path, payload):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}",
                                 data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read())
    except Exception:
        return {}


def test_a_dashboard_only_deploy_for_real():
    """Real processes, a real pinned checkout and a real boot test: a commit
    that changes only visualizer.py is deployed while the bot runs, and the
    bot is the same process afterwards, reporting the new revision; the
    dashboard runs it. A commit changing bot.py is the bot's to restart, and
    the bot will not claim it."""
    import live as L
    import smoke
    from test_deploy import _code_copy, _SHAS
    cli = _load_cli()
    print("\ndeploy, for real: a dashboard-only commit while the bot runs")

    def viz_edit(d):
        p = d / "visualizer.py"
        p.write_text(p.read_text() + "\n# a dashboard-only change\n")

    def bot_edit(d):
        p = d / "bot.py"
        p.write_text(p.read_text() + "\n# a change the bot runs\n")
    home = _code_copy(extra_commits=[("viz", viz_edit), ("bot", bot_edit)])
    good, viz_sha, bot_sha = _SHAS[home]
    old_live = os.environ.get("SILKWORM_LIVE_DIR")
    os.environ["SILKWORM_LIVE_DIR"] = str(Path(tempfile.mkdtemp()) / "live")
    slack = smoke.FakeSlack()
    port, vport = smoke.spare_port(), smoke.spare_port()
    env = smoke.boot_env(home, slack.url, port, vport)
    (home / ".env").write_text(f"APPROVAL_PORT={port}\n")
    procs_ = {}

    def start(name):
        smoke._stop(procs_.get(name))
        code = L.code_dir(home)
        logs = home / "logs"
        logs.mkdir(exist_ok=True)
        with open(logs / f"{name}.log", "ab") as so, open(logs / f"{name}.err.log", "ab") as se:
            procs_[name] = subprocess.Popen([sys.executable, str(code / f"{name}.py")],
                                            cwd=str(home), env=env, stdout=so, stderr=se,
                                            stdin=subprocess.DEVNULL, start_new_session=True)

    def viz_rev():
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{vport}/api/build", timeout=3) as r:
                return json.loads(r.read())
        except Exception:
            return {}

    class Mgr:
        full = 0

        def restart(self):
            Mgr.full += 1
            start("bot")
            start("visualizer")
            return True

        def restart_viz(self):
            start("visualizer")
            return True
    seen = []

    def call(path, payload):
        seen.append(path)
        ans = _post(port, path, payload)
        if path == "/status" and ans.get("online"):
            ans.setdefault("slack", {})["connected"] = True     # offline on purpose
        return ans
    try:
        ok, _ = L.checkout(home, good, why="test")
        start("bot")
        start("visualizer")
        up = (smoke._wait(procs_["bot"], lambda: _post(port, "/status", {}).get("online"), 60)[0]
              and smoke._wait(procs_["visualizer"], lambda: viz_rev().get("revision"), 60)[0])
        check("the good revision is pinned and both run", ok and up,
              smoke.tail(home / "logs" / "bot.err.log"))
        L.mark_good(home, good, "test")
        bot_pid = procs_["bot"].pid
        plan = cli.deploy_scope(call("/status", {}), viz_sha, repo=home)
        check("a visualizer.py-only commit is the dashboard's", plan["path"] == "dashboard", plan)
        check("a bot.py commit is the bot's",
              cli.deploy_scope(call("/status", {}), bot_sha, repo=home)["path"] == "bot")
        seen.clear()
        info = {}
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code, why = cli.deploy_onto(call, viz_sha, now=False, max_wait=60, manager=Mgr(),
                                        pin=L.Pin(home), repo=home, viz_rev=viz_rev,
                                        confirm_s=40, info=info)
        check("the deploy succeeds", code == 0, f"{why}\n{out.getvalue()[-1500:]}")
        check("by the dashboard path, with no drain and no bot restart",
              info.get("path") == "dashboard" and "/drain" not in seen and Mgr.full == 0,
              (info, seen))
        st = call("/status", {})
        check("the bot is the same process", st.get("pid") == bot_pid and
              procs_["bot"].poll() is None, (st.get("pid"), bot_pid))
        check("and reports the new revision as what it runs",
              (st.get("revision") or {}).get("started") == viz_sha, st.get("revision"))
        check("the dashboard runs it", viz_rev().get("revision") == viz_sha, viz_rev())
        rec = L.read(home)
        check("it is pinned and the last known good",
              rec.get("live") == viz_sha and rec.get("last_good") == viz_sha, rec)
        r = call("/revision", {"sha": bot_sha})
        check("the bot will not claim a revision its checkout is not at",
              r.get("ok") is False and "not" in (r.get("error") or ""), r)
        L.checkout(home, bot_sha, why="test")
        r = call("/revision", {"sha": bot_sha})
        check("nor one that changes what it runs, by its own reading",
              r.get("ok") is False and "bot.py" in (r.get("error") or ""), r)
        L.checkout(home, viz_sha, why="test")
    finally:
        for p in procs_.values():
            smoke._stop(p)
        slack.close()
        if old_live is None:
            os.environ.pop("SILKWORM_LIVE_DIR", None)
        else:
            os.environ["SILKWORM_LIVE_DIR"] = old_live
