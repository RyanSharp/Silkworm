"""New work is never built on another task's unlanded branch, and an approval
refused only for carrying in-flight work is kept rather than failed.

Replays 2026-12-12: trader Phase 1 (tsk_232a7bed61) started from research task
tsk_c7e97074e2's branch, which can never land, and Phases 2+4 (tsk_d75546e006)
and 3 (tsk_bf49d14096) from Phase 1's. Every landing was refused as stacked
(bot.stacked_refusal) and every Approve failed with it.

- worktrees.create never cuts a task's branch from another task's branch;
- a task that needs another's unlanded code waits for it (`waits_for`, deps.py):
  the queue does not claim it until that work has landed, and it then starts
  from the base, which has it -- filed with `task --after`, or by the run
  itself saying `wait-for` mid-turn;
- a landing refused only for carrying a task still queued, running or under
  review is held (merge.STACKED_HELD), approval and all, and lands by itself
  once that task lands (bot.release_held_stacked).

Run by tests/run.py with every other tests/test_*.py; see tests/harness.py."""

from harness import *  # noqa: F401,F403

LOG = logging.getLogger("test")


def _repo():
    repo = Path(tempfile.mkdtemp())

    def g(*a):
        r = subprocess.run(["git", *a], cwd=repo, capture_output=True, text=True)
        assert r.returncode == 0, (a, r.stderr)
        return r.stdout.strip()
    g("init", "-q", "-b", "main")
    g("config", "user.email", "t@example.invalid"); g("config", "user.name", "t")
    g("config", "commit.gpgsign", "false")
    (repo / "a.txt").write_text("a\n")
    g("add", "-A"); g("commit", "-q", "-m", "base")
    return repo, g


def _commit(repo, g, name, text):
    (repo / name).write_text(text)
    g("add", "-A")
    g("commit", "-q", "-m", name)
    return g("rev-parse", "HEAD")


def _store():
    import tasks as T
    return T.TaskStore(Path(tempfile.mkdtemp()) / "t.json")


def _done(store, tid, landed=""):
    import tasks as T
    store.transition(tid, T.RUNNING)
    store.transition(tid, T.DONE, "Review passed")
    store.update(tid, result={"review": {"ok": True, "summary": "fine"},
                              **({"landed": landed} if landed else {})})


def test_a_new_tasks_branch_is_never_cut_from_another_tasks_branch():
    import worktrees as W
    repo, g = _repo()
    main = g("rev-parse", "HEAD")
    g("checkout", "-q", "-b", "silkworm/tsk_aaaaaaaaaa")
    _commit(repo, g, "phase1.py", "phase one\n")
    g("checkout", "-q", "main")

    check("a task branch is not a base", W.not_a_base("silkworm/tsk_aaaaaaaaaa")
          and W.not_a_base("origin/silkworm/tsk_aaaaaaaaaa")
          and W.not_a_base("refs/heads/silkworm/tsk_aaaaaaaaaa"))
    check("a project's base is", not W.not_a_base("main")
          and not W.not_a_base("research/point-in-time-universe") and not W.not_a_base(""))

    path = W.create(repo, "tsk_bbbbbbbbbb", fetch=False, base="silkworm/tsk_aaaaaaaaaa")
    check("asked to start from another task's branch, it still gets a checkout",
          path is not None and path.exists())
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=path, capture_output=True,
                          text=True).stdout.strip()
    check("cut from the base, not from that branch", head == main, head)
    check("and carrying none of it", not (path / "phase1.py").exists())
    W.release(path)

    # A rerun of a task's *own* branch is reattached, not recreated: that
    # path is untouched, and is how rework keeps its commits.
    g("checkout", "-q", "-b", "silkworm/tsk_cccccccccc")
    own = _commit(repo, g, "mine.py", "mine\n")
    g("checkout", "-q", "main")
    back = W.attach(repo, "tsk_cccccccccc", "silkworm/tsk_cccccccccc", label="")
    check("its own branch comes back with its own commits",
          back is not None and subprocess.run(
              ["git", "rev-parse", "HEAD"], cwd=back, capture_output=True,
              text=True).stdout.strip() == own)
    W.release(back)


def test_the_queue_holds_a_task_until_the_work_it_needs_has_landed():
    import tasks as T
    import deps
    store = _store()
    p1 = store.create("Phase 1: company profiles", role="implementor", project="trader",
                      driver="queue")
    p2 = store.create("Phase 2+4: screens on top of profiles", role="implementor",
                      project="trader", waits_for=[p1["id"]], driver="queue")
    check("claimed first: the task it needs, not the one that needs it",
          (store.claim() or {}).get("id") == p1["id"])
    check("nothing else is claimable while that work has not landed",
          store.claim() is None)
    check("the hold says what it waits for",
          deps.outstanding(store.get(p2["id"]), store.get) == [p1["id"]])

    store.transition(p1["id"], T.DONE, "Review passed")
    store.update(p1["id"], result={"review": {"ok": True}})
    check("finished but not landed is still waited for -- its branch is not on "
          "the base yet", store.claim() is None)
    store.update(p1["id"], result={"review": {"ok": True}, "landed": "abc123"})
    check("once it has landed, the waiting task is claimed",
          (store.claim() or {}).get("id") == p2["id"])

    # Work that can never land is not waited for: the task runs without it.
    store2 = _store()
    a = store2.create("x", role="implementor", project="p", driver="queue")
    b = store2.create("y", role="implementor", project="p", waits_for=[a["id"]],
                      driver="queue")
    store2.transition(a["id"], T.CANCELLED, "dismissed")
    check("a cancelled dependency releases the wait",
          (store2.claim() or {}).get("id") == b["id"])
    c = store2.create("z", role="implementor", project="p", waits_for=["tsk_0000000000"],
                      driver="queue")
    check("so does one that no longer exists",
          (store2.claim() or {}).get("id") == c["id"])
    check("a landing that found nothing to land counts as landed",
          deps.landed({"result": {"landing": {"stage": "nothing-to-land"}}}))


def test_filing_refuses_to_wait_on_work_that_never_lands():
    import tasks as T
    store = _store()
    research = store.create("Design company research", role="researcher", project="trader",
                            id="tsk_c7e97074e2")
    p1 = store.create("Phase 1", role="implementor", project="trader", id="tsk_232a7bed61")
    other = store.create("Elsewhere", role="implementor", project="cadence", id="tsk_1111111111")
    ns = lift({"filing_waits"}, task_store=store)
    fw = ns["filing_waits"]

    waits, err, _ = fw("Phase 1", "trader", ["tsk_c7e97074e2"])
    check("waiting on a research task is refused: its branch never lands",
          err and "never lands" in err and not waits, err)
    check("and told how to use what it wrote instead", "git show" in err)
    waits, err, hint = fw("Phase 2+4 on Phase 1", "trader", ["tsk_232a7bed61"])
    check("waiting on an implementor's unlanded work is recorded",
          waits == ["tsk_232a7bed61"] and not err, f"{waits} {err}")
    check("several ids in one --after", fw("x", "trader", "tsk_232a7bed61, tsk_232a7bed61")[0]
          == ["tsk_232a7bed61"])
    _, err, _ = fw("x", "trader", ["tsk_1111111111"])
    check("a task in another project is refused", "cadence" in err, err)
    _, err, _ = fw("x", "trader", ["tsk_9999999999"])
    check("an unknown task is refused", "no task" in err, err)
    _, err, _ = fw("x", "trader", ["nonsense"])
    check("so is something that is not a task id", "not a task id" in err, err)

    waits, err, hint = fw("Rebase tsk_232a7bed61's branch onto main", "trader", [])
    check("naming a task in the goal does not make it wait -- 'land tsk_x' names "
          "one without needing its code", waits == [] and not err)
    check("but the filer is told the goal names unlanded work",
          hint == ["tsk_232a7bed61"], str(hint))
    check("naming a research task gives no such hint",
          fw("Following tsk_c7e97074e2's design", "trader", [])[2] == [])

    store.update("tsk_232a7bed61", result={"landed": "abc"})
    waits, err, _ = fw("Phase 3", "trader", ["tsk_232a7bed61"])
    check("work already landed is not waited for", waits == [] and not err)
    store.transition("tsk_1111111111", T.CANCELLED, "dismissed")
    _, err, _ = fw("x", "cadence", ["tsk_1111111111"])
    check("nor may a filing wait on cancelled work", "cancelled" in err, err)


def test_a_run_that_needs_unlanded_work_goes_back_to_wait_for_it():
    """The run itself finds it needs another task's code: `wait-for` records
    it, and as the turn ends the task goes back to the queue, its branch set
    aside, to start again from the base once that work has landed."""
    import tasks as T
    import worktrees as W
    import discard
    repo, g = _repo()
    store = _store()
    p1 = store.create("Phase 1", role="implementor", project="trader", id="tsk_232a7bed61",
                      scope={"cwd": str(repo)}, driver="queue")
    store.create("Research", role="researcher", project="trader", id="tsk_c7e97074e2")
    p3 = store.create("Phase 3", role="implementor", project="trader", id="tsk_bf49d14096",
                      scope={"cwd": str(repo)}, driver="queue")
    store.transition(p3["id"], T.RUNNING)
    ns = lift({"wait_for_task", "park_for_deps", "filing_waits"}, task_store=store,
              log=LOG, worktrees=W, discard=discard)

    r = ns["wait_for_task"]({"id": p3["id"], "deps": ["tsk_c7e97074e2"]})
    check("a run may not wait on a research task's branch", not r["ok"]
          and "never lands" in r["error"], str(r))
    r = ns["wait_for_task"]({"id": "tsk_0000000000", "deps": [p1["id"]]})
    check("only from inside a task's own run", not r["ok"])
    r = ns["wait_for_task"]({"id": p3["id"], "deps": [p1["id"]]})
    check("waiting on Phase 1 is recorded on the running task",
          r["ok"] and store.get(p3["id"])["waits_for"] == [p1["id"]], str(r))

    # The run had started a branch; it is set aside, not kept for the rerun.
    wt = W.create(repo, p3["id"], fetch=False)
    _commit(wt, lambda *a: subprocess.run(["git", *a], cwd=wt, check=True,
                                          capture_output=True), "half.py", "half\n")
    line = ns["park_for_deps"](store.get(p3["id"]), wt, [p1["id"]], "need phase 1",
                               {"cost": 1.0}, "sid")
    rec = store.get(p3["id"])
    check("the task is back in the queue", rec["state"] == T.QUEUED, rec["state"])
    check("and says what it waits for", p1["id"] in line, line)
    check("its checkout is gone", not wt.exists())
    check("its branch set aside, so the rerun is cut from the base",
          not discard.tip(repo, "silkworm/" + p3["id"]))
    check("kept under discarded/, nothing lost",
          "discarded/" in subprocess.run(["git", "tag", "-l"], cwd=repo,
                                         capture_output=True, text=True).stdout)
    check("not claimed while Phase 1 has not landed",
          (store.claim() or {}).get("id") == p1["id"] and store.claim() is None)
    store.transition(p1["id"], T.DONE, "Review passed")
    store.update(p1["id"], result={"landed": "abc"})
    check("claimed once it has", (store.claim() or {}).get("id") == p3["id"])

    import deps
    note = deps.wait_note(store.get(p3["id"]), store.get)
    check("and its run is told the work it waited for is on its base",
          p1["id"] in note and "landed" in note, note)


def test_every_implementor_is_told_not_to_build_on_another_tasks_branch():
    import roles
    p = roles.system_prompt("implementor", bin="/x/silkworm")
    check("the implementor prompt forbids cherry-picking other task branches",
          "cherry-pick" in p and "silkworm/tsk_" in p)
    check("and names the way to wait instead", "/x/silkworm wait-for" in p)
    check("and the filing flag", "/x/silkworm task --after" in p)
    src = (BASE / "bot.py").read_text()
    body = src[src.index("def file_followups("):src.index("def resolve_review(")]
    check("review follow-ups are pointed at wait-for, not at the reviewed branch",
          "silkworm wait-for" in body)
    cli = (BASE / "bin" / "silkworm").read_text()
    check("the CLI takes --after and wait-for", '"--after"' in cli and 'cmd == "wait-for"' in cli)


def _gate(store, attached):
    """land_if_ready with the real stacked check, stopping at the checkout."""
    import branches as B
    import merge as M
    import tasks as T
    import worktrees as W

    class Projects:
        def scope_for(self, slug):
            return {}

        def get(self, slug):
            return {"auto_merge": True, "test_cmd": "true"}

    class Worktrees:
        BRANCH_PREFIX = W.BRANCH_PREFIX

        def __getattr__(self, name):
            return getattr(W, name)

        def attach(self, cwd, tid, branch):
            attached.append(branch)
            return None                       # stop before git merges anything

    ns = {"project_store": Projects(), "worktrees": Worktrees(), "merge": M,
          "branches": B, "tasks": T, "task_store": store, "log": LOG}
    lift({"land_if_ready", "landing_enabled", "stacked_refusal", "stacked_check",
          "IN_FLIGHT", "owner_approved", "task_live_paths", "written_here",
          "run_windows", "RUN_SLACK"}, ns=ns, time=time,
         absent=tuple(n for n in LANDING_ROUTES if n != "task_store"))
    return ns["land_if_ready"]


def test_an_approval_refused_only_as_stacked_on_queued_work_is_kept_and_lands_later():
    """tsk_d75546e006 carried Phase 1's commits while Phase 1 sat queued for a
    rerun. Approving it failed outright. Now it is held, approval kept, and
    lands by itself -- rebased onto the base -- as soon as Phase 1 does."""
    import tasks as T
    import merge as M
    repo, g = _repo()
    g("checkout", "-q", "-b", "silkworm/tsk_232a7bed61")
    _commit(repo, g, "profile.py", "phase one\n")
    g("checkout", "-q", "main")
    g("checkout", "-q", "-b", "silkworm/tsk_d75546e006")
    g("cherry-pick", "silkworm/tsk_232a7bed61")            # stacked, by copying
    _commit(repo, g, "screens.py", "phase two\n")
    g("checkout", "-q", "main")

    store = _store()
    scope = {"cwd": str(repo)}
    store.create("Phase 1", id="tsk_232a7bed61", project="trader", role="implementor",
                 scope=scope)
    store.transition("tsk_232a7bed61", T.RUNNING)
    store.transition("tsk_232a7bed61", T.QUEUED, "sent back to catch up")
    kid = store.create("Phase 2+4", id="tsk_d75546e006", project="trader",
                       role="implementor", scope=scope)
    _done(store, kid["id"])
    store.update(kid["id"], verified=True)
    attached = []
    land = _gate(store, attached)

    r = land(store.get(kid["id"]), approved=True)
    check("your approval is held, not refused, while Phase 1 is still queued",
          r.get("stage") == M.STACKED_HELD and not r.get("landed") and not attached, repr(r))
    check("which is nothing for a person to do", not M.needs_a_person(r))
    import push
    check("and sends no 'landing refused' notification",
          push.landing_message(store.get(kid["id"]), r) is None)
    import board
    check("the board says it is held, not that it waits for you",
          "held until the work it carries lands" in board.landing_words(r))
    check("and the summary says it is held",
          "held" in M.summary(r, "silkworm/tsk_d75546e006").lower())
    hs = store.get(kid["id"]).get("held_stacked") or {}
    check("the hold names what it waits for and keeps your approval",
          hs.get("on") == "tsk_232a7bed61" and hs.get("approved") is True, str(hs))

    # Waiting on you is not in flight: approving that is your move.
    store.transition("tsk_232a7bed61", T.RUNNING)
    store.transition("tsk_232a7bed61", T.AWAITING_APPROVAL, "flagged")
    r = land(store.get(kid["id"]), approved=True)
    check("work carried that waits on your approval is still refused, naming it",
          r.get("stage") == M.STACKED and "tsk_232a7bed61" in r.get("detail", ""), repr(r))
    store.update(kid["id"], held_stacked=hs)

    # release_held_stacked, with the real record_landing and a stand-in start.
    started = []
    ns = lift({"release_held_stacked", "_release_held_stacked", "_stacked_release",
               "carried_now", "record_landing"},
              task_store=store, tasks=T, merge=M, log=LOG, time=time,
              start_landing=lambda tid, approved=False: bool(started.append((tid, approved)))
              or True)
    store.update(kid["id"], result={**(store.get(kid["id"]).get("result") or {}),
                                    "landing": {"stage": M.STACKED_HELD}})
    check("nothing is released while Phase 1 has not landed",
          ns["release_held_stacked"]() == [] and not started)

    # Phase 1 lands: merged onto main.
    store.transition("tsk_232a7bed61", T.DONE, "approve via you")
    g("merge", "-q", "--ff-only", "silkworm/tsk_232a7bed61")
    store.update("tsk_232a7bed61", result={"landed": g("rev-parse", "HEAD")})
    out = ns["release_held_stacked"]("tsk_232a7bed61")
    check("as Phase 1 lands, the held landing goes again with your approval",
          out == [kid["id"]] and started == [(kid["id"], True)], f"{out} {started}")
    check("and the hold is spent", not store.get(kid["id"]).get("held_stacked"))
    attached.clear()
    r = land(store.get(kid["id"]), approved=True)
    check("the landing now goes on to rebase and merge: Phase 1's copy is on the base",
          r.get("stage") == "attach" and attached == ["silkworm/tsk_d75546e006"], repr(r))


def test_a_held_landing_follows_a_catch_up_and_gives_up_on_cancelled_work():
    import tasks as T
    import merge as M
    store = _store()
    store.create("Phase 1", id="tsk_232a7bed61", project="trader", role="implementor")
    store.create("Catch up: Phase 1", id="tsk_2222222222", project="trader",
                 role="implementor")
    kid = store.create("Phase 3", id="tsk_bf49d14096", project="trader", role="implementor")
    _done(store, kid["id"])
    store.update(kid["id"], held_stacked={"on": "tsk_232a7bed61", "approved": True, "at": 1},
                 result={"landing": {"stage": M.STACKED_HELD}})
    started = []
    ns = lift({"release_held_stacked", "_release_held_stacked", "_stacked_release",
               "carried_now", "record_landing"},
              task_store=store, tasks=T, merge=M, log=LOG, time=time,
              start_landing=lambda tid, approved=False: bool(started.append((tid, approved)))
              or True)

    # Phase 1's landing conflicted; its branch went to a catch-up task.
    _done(store, "tsk_232a7bed61")
    store.update("tsk_232a7bed61", result={"landing": {"stage": "conflict",
                                                       "reworked_by": "tsk_2222222222"}})
    check("the catch-up holding Phase 1's work is what is waited for",
          ns["carried_now"]("tsk_232a7bed61")["id"] == "tsk_2222222222")
    check("so Phase 1 closing unlanded releases nothing",
          ns["release_held_stacked"]() == [] and not started)
    _done(store, "tsk_2222222222", landed="abc")
    check("the catch-up landing releases it -- but not on your approval: the "
          "catch-up rewrote what you approved it carrying",
          ns["release_held_stacked"]("tsk_2222222222") == [kid["id"]]
          and started == [(kid["id"], False)], str(started))

    # And a carried task that will never land turns the hold into a refusal.
    other = store.create("Phase 9", id="tsk_3333333333", project="trader", role="implementor")
    kid2 = store.create("Phase 10", id="tsk_4444444444", project="trader", role="implementor")
    _done(store, kid2["id"])
    store.update(kid2["id"], held_stacked={"on": other["id"], "approved": True, "at": 1},
                 result={"landing": {"stage": M.STACKED_HELD}})
    store.transition(other["id"], T.CANCELLED, "dismissed")
    started.clear()
    check("a cancelled carried task releases nothing to land",
          ns["release_held_stacked"]() == [] and not started)
    landing = (store.get(kid2["id"]).get("result") or {}).get("landing") or {}
    check("the hold becomes the stacked refusal, saying it will never land",
          landing.get("stage") == M.STACKED and "never land" in landing.get("detail", "")
          and not store.get(kid2["id"]).get("held_stacked"), str(landing))
    check("which is for a person", M.needs_a_person(landing | {"eligible": True}))


def test_a_wait_follows_its_dependency_into_a_catch_up_and_refuses_cycles():
    import tasks as T
    store = _store()
    x = store.create("Phase 1", role="implementor", project="p", id="tsk_5555555555",
                     driver="queue")
    y = store.create("Phase 2", role="implementor", project="p", id="tsk_6666666666",
                     driver="queue", waits_for=[x["id"]])
    store.transition(x["id"], T.RUNNING)
    store.transition(x["id"], T.DONE, "approve via you")
    xc = store.create("Catch up: Phase 1", role="implementor", project="p",
                      id="tsk_7777777777")
    store.update(x["id"], result={"landing": {"stage": "conflict", "reworked_by": xc["id"]}})
    check("a dependency whose branch went to a catch-up is still waited for",
          store.claim() is None)
    store.update(xc["id"], result={"landed": "abc"})
    check("and the catch-up landing it ends the wait, though the original never lands",
          (store.claim() or {}).get("id") == y["id"])

    a = store.create("A", role="implementor", project="p", id="tsk_8888888888")
    b = store.create("B", role="implementor", project="p", id="tsk_9999999999",
                     waits_for=[a["id"]])
    store.transition(a["id"], T.RUNNING)
    ns = lift({"wait_for_task", "filing_waits"}, task_store=store, log=LOG)
    r = ns["wait_for_task"]({"id": a["id"], "deps": [b["id"]]})
    check("a run may not wait for a task that waits for it", not r["ok"]
          and "neither would ever start" in r["error"], str(r))
    store.create("Rev", role="reviewer", project="p", id="tsk_aaaaaaaaab")
    store.transition("tsk_aaaaaaaaab", T.RUNNING)
    r = ns["wait_for_task"]({"id": "tsk_aaaaaaaaab", "deps": [b["id"]]})
    check("nor may a review, which builds nothing that lands", not r["ok"], str(r))


def _execute(store, replies_then):
    """execute_task with a run that calls `replies_then(tid)` mid-turn."""
    import threading
    import roles
    import tasks as T
    root = Path(tempfile.mkdtemp())
    told = []

    def run_turn(goal, **kw):
        replies_then(kw)
        return types.SimpleNamespace(text="Phase 1 is not on main yet; waiting for it.",
                                     cost_usd=0.1, duration_ms=1, session_id="s")
    fn = _bot_func("execute_task", tasks=T, task_store=store, store=tmp_store(),
                   roles=roles, Path=Path, run_turn=run_turn,
                   review_branch=lambda t: "", worktrees=__import__("worktrees"),
                   OUTBOX_ROOT=root / "outbox", SILKWORM_BIN="/x/silkworm",
                   permission_args=lambda: [], log=LOG,
                   task_thread=lambda t: ("C1", "1.0"), task_key=lambda t: "C1:1.0",
                   task_state=_task_state_for(store),
                   tell_thread=lambda key, text: told.append((key, text)),
                   defer=__import__("defer"),
                   _thread_lock=lambda key: threading.Lock(),
                   repo_guard=lambda *a, **k: contextlib.nullcontext(),
                   render_block=lambda _: "", chunk=lambda text: [text],
                   to_mrkdwn=lambda text: text, resolve_review=lambda *a, **k: False,
                   upload_outbox=lambda *a, **k: [], RUNNING={}, RUNNING_TASKS={},
                   COST_NOTE="(list)", ClaudeStopped=ClaudeStopped, ClaudeError=ClaudeError,
                   verify_work=lambda *a, **k: {"ran": True, "ok": True})
    return fn, root


def test_execute_task_sends_a_run_that_asked_to_wait_back_to_the_queue():
    import tasks as T
    store = _store()
    dep = store.create("Phase 1", role="implementor", project="trader", id="tsk_232a7bed61")
    seen = []

    def asks(kw):
        seen.append(kw.get("append_system_prompt") or "")
        store.update("tsk_d75546e006", waits_for=[dep["id"]])   # `silkworm wait-for`
    fn, root = _execute(store, asks)
    rec = store.create("Phase 2+4", role="implementor", project="trader",
                       id="tsk_d75546e006", thread="C1:1.0", driver="queue",
                       isolate=False, scope={"cwd": str(root)},
                       held_stacked={"on": "tsk_x", "approved": True, "at": 1})
    store.transition(rec["id"], T.RUNNING, "claimed")
    fn(store.get(rec["id"]))
    after = store.get(rec["id"])
    check("a run that asked to wait goes back to the queue, not to review",
          after["state"] == T.QUEUED, after["state"])
    check("unverified: nothing it left is judged", after.get("verified") is None,
          str(after.get("verified")))
    check("saying what it waits for", dep["id"] in after["events"][-1]["detail"],
          str(after["events"][-1]))
    check("a rerun forgets a stale stacked hold", not after.get("held_stacked"))
    check("the implementor was told not to stack, and how to wait",
          "wait-for" in seen[0] and "cherry-pick" in seen[0])

    # The work it asked for landed before its turn ended: still back to the
    # queue -- it stopped without committing, as told -- and claimable at once.
    store2 = _store()
    d2 = store2.create("Phase 1", role="implementor", project="trader", id="tsk_232a7bed61")

    def asks_then_lands(kw):
        store2.update("tsk_bf49d14096", waits_for=[d2["id"]])
        store2.update(d2["id"], result={"landed": "abc"})
    fn2, root2 = _execute(store2, asks_then_lands)
    r2 = store2.create("Phase 3", role="implementor", project="trader", id="tsk_bf49d14096",
                       thread="C1:1.0", driver="queue", isolate=False,
                       scope={"cwd": str(root2)})
    store2.transition(r2["id"], T.RUNNING, "claimed")
    fn2(store2.get(r2["id"]))
    check("work that landed mid-turn still sends the unfinished turn round again",
          store2.get(r2["id"])["state"] == T.QUEUED, store2.get(r2["id"])["state"])
    check("and it is claimable straight away",
          (store2.claim() or {}).get("id") == r2["id"])

    # A run that asked for nothing finishes as it always did.
    store3 = _store()
    fn3, root3 = _execute(store3, lambda kw: None)
    r3 = store3.create("Phase 0", role="implementor", project="trader", thread="C1:1.0",
                       driver="queue", isolate=False, scope={"cwd": str(root3)})
    store3.transition(r3["id"], T.RUNNING, "claimed")
    fn3(store3.get(r3["id"]))
    check("a run that waited for nothing is not parked",
          store3.get(r3["id"])["state"] != T.QUEUED, store3.get(r3["id"])["state"])


def test_a_landing_releases_what_was_held_on_it_once_recorded():
    import merge as M
    store = _store()
    t = store.create("Phase 1", role="implementor", project="trader", id="tsk_232a7bed61")
    order = []

    def released(tid=""):
        order.append(("release", tid,
                      bool((store.get(tid) or {}).get("result", {}).get("landed"))))
        return []
    ns = lift({"land_and_record", "record_landing"}, task_store=store, merge=M, log=LOG,
              time=time, land_if_ready=lambda task, approved=False: {
                  "eligible": True, "landed": True, "stage": "done", "head": "abc",
                  "branch": "silkworm/tsk_232a7bed61", "base": "main"},
              release_held_stacked=released, _is_own_checkout=lambda c: False,
              REVISION={"sha": ""}, absent=("app",))
    ns["land_and_record"](t["id"])
    check("a landing releases the holds on it, after its record says it landed",
          order == [("release", t["id"], True)], str(order))
    src = (BASE / "bot.py").read_text()
    beat = src[src.index("probe_failing_checkouts()\n"):][:600]
    check("and the scheduler's beat looks again", "release_held_stacked()" in beat)
    body = src[src.index("def handle_file_task("):src.index("def requested_filing(")]
    check("handle_file_task files what --after asked for",
          "filing_waits(" in body and "waits_for=waits" in body)
    create = src[src.index('    if action == "create":'):][:6000]
    check("and so does the dashboard's create",
          'payload.get("after")' in create and "waits_for=waits" in create)
