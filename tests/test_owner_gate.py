"""The owner-approval gate: work that waits on your word is landed by your word.

Two holes, both closed here. trader tsk_eee9de228f (LiveRunner market-on-close,
live order-placement code) asked to land only with the owner's approval, and:

- its own passing review auto-merged it at 15:06:18, a second before it parked
  in Needs you asking for that approval (roles.awaits_owner, resolve_review);
- a follow-up cut from its branch rather than main would carry its commits to
  the base with the follow-up's own landing (branches.stacked_on,
  bot.stacked_refusal), whatever the parent was waiting on.

Run by tests/run.py with every other tests/test_*.py; see tests/harness.py."""

from harness import *  # noqa: F401,F403

LOG = logging.getLogger("test")
ASK = {"action": "Approve landing silkworm/tsk_par (commit 6bbcba4): LiveRunner "
                 "close slot sends market-on-close orders",
       "why": "It is live order-placement code, so it lands only with the owner's approval.",
       "release": ""}


def test_what_reads_as_waiting_on_your_approval_to_land():
    import roles
    check("'Approve landing <branch>' is a landing ask", roles.landing_ask(ASK))
    check("as is a reason saying it lands only with your approval",
          roles.landing_ask({"action": "Read the diff", "release": "",
                             "why": "it merges only with your approval"}))
    for action in ("After this lands, run !release cadence ios first",
                   "Approve deploying the Edge Function after landing: supabase functions deploy x",
                   "Once this branch lands, run `silkworm deploy`.",
                   "Deploy migration 0041 with supabase db push"):
        check(f"a step after the landing is not one: {action[:40]}",
              not roles.landing_ask({"action": action, "why": "", "release": ""}))
    check("nor is a release, whatever it says",
          not roles.landing_ask({"action": "!release trader all", "why": "lands with your approval",
                                 "release": "trader all"}))
    check("a goal that says so gates its own landing",
          roles.awaits_owner({"goal": "Make LiveRunner send MOC orders. It is live-path "
                                      "code, so it lands only with the owner's approval."}))
    for why in ("lands with the owner\u2019s approval", "Do not land without the owner's approval",
                "must not be merged until the owner approves"):
        check(f"phrased as {why[:30]!r}", roles.awaits_owner({"goal": why}) != "")
    check("a goal that merely discusses approvals does not",
          not roles.awaits_owner({"goal": "Decide between landing on approval and making "
                                          "the unlanded state visible."}))
    check("an ordinary task does not", roles.awaits_owner({"goal": "fix it"}) == "")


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


def _commit(repo, g, name, text, at=None):
    """A commit, written at `at` (epoch seconds) when given, as a run would
    have written it then."""
    (repo / name).write_text(text)
    g("add", "-A")
    if at is None:
        g("commit", "-q", "-m", name)
    else:
        r = subprocess.run(["git", "commit", "-q", "-m", name], cwd=repo, text=True,
                           capture_output=True,
                           env={**os.environ, "GIT_AUTHOR_DATE": f"@{int(at)} +0000",
                                "GIT_COMMITTER_DATE": f"@{int(at)} +0000"})
        assert r.returncode == 0, r.stderr
    return g("rev-parse", "HEAD")


# A fixed clock for when each task ran and when each commit was written.
T0 = 1_000_000_000


def _ran(store, tid, *windows, then="needs_input"):
    """Replace a task's events with runs over these (start, end) offsets."""
    events = []
    for a, b in windows:
        events += [{"at": T0 + a, "kind": "running", "detail": ""},
                   {"at": T0 + b, "kind": then, "detail": ""}]
    store.update(tid, events=events)


def test_a_branch_cut_from_another_tasks_branch_is_seen_carrying_it():
    import branches as B
    repo, g = _repo()
    g("checkout", "-q", "-b", "silkworm/tsk_par")
    par = _commit(repo, g, "moc.py", "market on close\n")
    g("checkout", "-q", "-b", "silkworm/tsk_kid")          # the follow-up, stacked
    _commit(repo, g, "early.py", "early closes\n")
    g("checkout", "-q", "main")
    g("checkout", "-q", "-b", "silkworm/tsk_clean")         # a follow-up done right
    _commit(repo, g, "other.py", "other\n")
    g("checkout", "-q", "main")

    found = B.stacked_on(repo, "silkworm/tsk_kid", "main")
    check("the stacked follow-up carries the parent's commit",
          found == {"silkworm/tsk_par": [par[:8]]}, str(found))
    check("one cut from the base carries nothing",
          B.stacked_on(repo, "silkworm/tsk_clean", "main") == {})
    check("and the parent carries nothing of the child's",
          B.stacked_on(repo, "silkworm/tsk_par", "main") == {})

    # Siblings cut from the same parent: each names the parent, not the other.
    g("checkout", "-q", "-b", "silkworm/tsk_sib", "silkworm/tsk_par")
    _commit(repo, g, "sib.py", "sibling\n")
    g("checkout", "-q", "main")
    found = B.stacked_on(repo, "silkworm/tsk_kid", "main")
    check("a sibling cut from the same parent is not blamed; the parent is",
          list(found) == ["silkworm/tsk_par"], str(found))
    g("branch", "-q", "-D", "silkworm/tsk_sib")

    # The parent sent back after the follow-up was cut: it gains a commit the
    # follow-up lacks, and is still what the follow-up carries.
    g("checkout", "-q", "silkworm/tsk_par")
    _commit(repo, g, "rework.py", "rework\n")
    g("checkout", "-q", "main")
    found = B.stacked_on(repo, "silkworm/tsk_kid", "main")
    check("a parent that grew since the follow-up was cut is still seen",
          found == {"silkworm/tsk_par": [par[:8]]}, str(found))
    # The reverse now overlaps as well (each has a commit the other lacks);
    # git cannot say whose the shared one is, and stacked_refusal breaks the
    # tie by whose run wrote it (written_here) -- see the gate tests.
    check("the overlap is visible from the parent's side too",
          list(B.stacked_on(repo, "silkworm/tsk_par", "main")) == ["silkworm/tsk_kid"])

    # A refused landing rebases the parent in place: new hashes, same change.
    _commit(repo, g, "moved.txt", "base moved\n")
    g("checkout", "-q", "silkworm/tsk_par"); g("rebase", "-q", "main")
    g("checkout", "-q", "main")
    found = B.stacked_on(repo, "silkworm/tsk_kid", "main")
    check("a parent rebased since is still recognised, by content",
          list(found) == ["silkworm/tsk_par"], str(found))

    # Once the parent has landed, its commits are the base's, not its own.
    g("merge", "-q", "--ff-only", "silkworm/tsk_par")
    g("branch", "-q", "-D", "silkworm/tsk_par")
    g("checkout", "-q", "-b", "silkworm/tsk_par", "HEAD")   # a leftover copy of it
    g("checkout", "-q", "main")
    check("a parent already landed is nobody's concern",
          B.stacked_on(repo, "silkworm/tsk_kid", "main") == {},
          str(B.stacked_on(repo, "silkworm/tsk_kid", "main")))


def _gate(store, attached):
    """land_if_ready with the real stacked_refusal, stopping at the checkout."""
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
          "IN_FLIGHT", "owner_approved",
          "task_live_paths", "written_here", "run_windows", "RUN_SLACK"}, ns=ns, time=time,
         absent=tuple(n for n in LANDING_ROUTES if n != "task_store"))
    return ns["land_if_ready"]


def test_landing_refuses_a_follow_up_stacked_on_unapproved_work():
    import tasks as T
    repo, g = _repo()
    g("checkout", "-q", "-b", "silkworm/tsk_par")
    par = _commit(repo, g, "moc.py", "market on close\n", at=T0 + 100)
    g("checkout", "-q", "-b", "silkworm/tsk_kid")
    _commit(repo, g, "early.py", "early closes\n", at=T0 + 300)
    g("checkout", "-q", "main")

    store = T.TaskStore(Path(tempfile.mkdtemp()) / "t.json")
    scope = {"cwd": str(repo)}
    parent = store.create("Make LiveRunner send MOC orders; it lands only with the "
                          "owner's approval.", id="tsk_par", project="p",
                          role="implementor", scope=scope)
    store.transition("tsk_par", T.RUNNING)
    store.transition("tsk_par", T.NEEDS_INPUT, "yours to do: approve landing")
    store.update("tsk_par", needs_user=ASK, verified=True,
                 result={"review": {"ok": True, "summary": "fine"}})
    _ran(store, "tsk_par", (0, 200))
    store.update("tsk_par", created=T0 - 100)
    kid = store.create("From review: early closes", id="tsk_kid", project="p",
                       role="implementor", scope=scope, source="review",
                       source_ref=parent["id"])
    store.update("tsk_kid", verified=True, created=T0 + 220)
    _ran(store, "tsk_kid", (250, 400), then="done")
    attached = []
    land = _gate(store, attached)

    r = land(store.get("tsk_kid"))
    check("auto-merge refuses the follow-up stacked on the parked parent",
          r.get("stage") == "stacked" and not r.get("landed") and not attached, repr(r))
    check("naming the task it would carry and its commit",
          "tsk_par" in r.get("detail", "") and par[:8] in r.get("detail", ""),
          r.get("detail", ""))
    check("and it is a refusal for a person, not a silent never",
          __import__("merge").needs_a_person(r))
    r = land(store.get("tsk_kid"), approved=True)
    check("approving the follow-up does not approve the parent it carries",
          r.get("stage") == "stacked" and not attached, repr(r))

    # And the parent's own landing is not blocked by the follow-up cut from
    # it, even once both have commits the other lacks.
    g("checkout", "-q", "silkworm/tsk_par")
    _commit(repo, g, "rework.py", "rework\n")
    g("checkout", "-q", "main")
    r = land(store.get("tsk_par"), approved=True)
    check("the parent lands on your Approve, not blocked by its own follow-up",
          r.get("stage") == "attach" and attached == ["silkworm/tsk_par"], repr(r))
    attached.clear()
    r = land(store.get("tsk_kid"))
    check("while the follow-up is still refused for carrying it",
          r.get("stage") == "stacked" and not attached, repr(r))

    # Unknown branches are refused too: nothing says what they are.
    g("branch", "-q", "-m", "silkworm/tsk_par", "silkworm/tsk_ghost")
    r = land(store.get("tsk_kid"))
    check("a carried branch with no task record is refused",
          r.get("stage") == "stacked" and "tsk_ghost" in r.get("detail", ""), repr(r))
    g("branch", "-q", "-m", "silkworm/tsk_ghost", "silkworm/tsk_par")

    # You approve the parent: then carrying it is carrying approved work.
    store.transition("tsk_par", T.DONE, "approve via you")
    r = land(store.get("tsk_kid"))
    check("once you approved the parent, the follow-up goes on to land",
          r.get("stage") == "attach" and attached == ["silkworm/tsk_kid"], repr(r))

    # A parent that cleared every gate itself -- reviewed, done, not waiting on
    # you, no live paths -- may be carried, as an auto-merge would land it.
    store2 = T.TaskStore(Path(tempfile.mkdtemp()) / "t.json")
    store2.create("refactor the cache", id="tsk_par", project="p",
                  role="implementor", scope=scope)
    store2.transition("tsk_par", T.RUNNING)
    store2.transition("tsk_par", T.DONE, "Review passed")
    store2.update("tsk_par", result={"review": {"ok": True, "summary": "fine"}})
    _ran(store2, "tsk_par", (0, 200), then="done")
    store2.update("tsk_par", created=T0 - 100)
    store2.create("From review: x", id="tsk_kid", project="p", role="implementor",
                  scope=scope)
    store2.update("tsk_kid", verified=True, created=T0 + 220)
    attached.clear()
    r = _gate(store2, attached)(store2.get("tsk_kid"))
    check("a reviewed, finished parent nobody had to approve is no bar",
          r.get("stage") == "attach", repr(r))
    store2.update("tsk_par", result={"review": {"ok": False, "summary": "flagged"}})
    r = _gate(store2, attached)(store2.get("tsk_kid"))
    check("a parent whose review did not pass is",
          r.get("stage") == "stacked" and "never passed a review" in r.get("detail", ""),
          repr(r))

    # A conflict rework hands this task the branch: that work is its own.
    store2.update("tsk_par", result={"review": {"ok": False}, "landing": {"reworked_by": "tsk_kid"}})
    r = _gate(store2, attached)(store2.get("tsk_kid"))
    check("work handed on to this task is not someone else's",
          r.get("stage") == "attach", repr(r))


def test_an_older_task_picking_up_newer_unapproved_work_is_refused():
    """Filed first is not written first. tsk_old is filed, waits in the queue;
    tsk_new is filed later, runs, and parks waiting on your approval; then
    tsk_old runs and cherry-picks tsk_new's unlanded commit. Landing tsk_old
    would land tsk_new's change, so it is refused -- which the old rule,
    'a task filed after this one cannot be what it carries', let through."""
    import tasks as T
    repo, g = _repo()
    g("checkout", "-q", "-b", "silkworm/tsk_new")
    new = _commit(repo, g, "moc.py", "market on close\n", at=T0 + 100)
    g("checkout", "-q", "main")
    g("checkout", "-q", "-b", "silkworm/tsk_old")
    r = subprocess.run(["git", "cherry-pick", new], cwd=repo, capture_output=True, text=True,
                       env={**os.environ, "GIT_COMMITTER_DATE": f"@{T0 + 500} +0000"})
    assert r.returncode == 0, r.stderr
    _commit(repo, g, "mine.py", "old's own\n", at=T0 + 510)
    g("checkout", "-q", "main")

    store = T.TaskStore(Path(tempfile.mkdtemp()) / "t.json")
    scope = {"cwd": str(repo)}
    store.create("refactor the scheduler", id="tsk_old", project="p",
                 role="implementor", scope=scope)
    store.create("Make LiveRunner send MOC orders; it lands only with the owner's "
                 "approval.", id="tsk_new", project="p", role="implementor", scope=scope)
    store.update("tsk_old", created=T0 - 1000, verified=True)
    store.update("tsk_new", created=T0 - 10, needs_user=ASK, verified=True,
                 result={"review": {"ok": True, "summary": "fine"}})
    store.transition("tsk_new", T.RUNNING)
    store.transition("tsk_new", T.NEEDS_INPUT, "yours to do: approve landing")
    _ran(store, "tsk_new", (0, 200))
    _ran(store, "tsk_old", (450, 600), then="done")
    attached = []
    land = _gate(store, attached)

    r = land(store.get("tsk_old"))
    check("the older task carrying the newer one's unapproved commit is refused",
          r.get("stage") == "stacked" and not attached and "tsk_new" in r.get("detail", ""),
          repr(r))
    r = land(store.get("tsk_old"), approved=True)
    check("approving it does not approve the newer task's change",
          r.get("stage") == "stacked" and not attached, repr(r))
    r = land(store.get("tsk_new"), approved=True)
    check("the newer task lands on your Approve, its own commit being its own",
          r.get("stage") == "attach" and attached == ["silkworm/tsk_new"], repr(r))


def test_whose_shared_commits_are_is_read_from_when_they_were_written():
    store = __import__("tasks").TaskStore(Path(tempfile.mkdtemp()) / "t.json")
    store.create("a", id="tsk_a", project="p", role="implementor")
    store.create("b", id="tsk_b", project="p", role="implementor")
    store.update("tsk_a", created=T0 - 100)
    store.update("tsk_b", created=T0 - 50)
    ns = {"tasks": __import__("tasks")}
    lift({"written_here", "run_windows", "RUN_SLACK"}, ns=ns, time=time)
    here, windows = ns["written_here"], ns["run_windows"]
    _ran(store, "tsk_a", (0, 100), (300, 400))
    a = store.get("tsk_a")
    store.update("tsk_a", events=a["events"] + [{"at": T0 + 350, "kind": "priority"}])
    check("a run is ended only by a change of state, not other events",
          windows(store.get("tsk_a")) == [(T0, T0 + 100), (T0 + 300, T0 + 400)],
          str(windows(store.get("tsk_a"))))
    store.update("tsk_b", events=[{"at": T0 + 500, "kind": "running"}])
    check("a run still under way lasts until now",
          windows(store.get("tsk_b"), now=T0 + 900) == [(T0 + 500, T0 + 900)])
    _ran(store, "tsk_b", (150, 250))
    a, b = store.get("tsk_a"), store.get("tsk_b")
    check("written in my run, not theirs: mine", here(a, b, [T0 + 50]))
    check("written in a later run of mine: still mine", here(a, b, [T0 + 350]))
    check("written in theirs: theirs", not here(a, b, [T0 + 200]))
    check("one of several written in theirs: not all mine",
          not here(a, b, [T0 + 50, T0 + 200]))
    check("written outside every run: claimed by nobody", not here(a, b, [T0 + 280]))
    check("no change dated: not claimed", not here(a, b, []))
    check("a change git could not date: not claimed", not here(a, b, [T0 + 50, None]))
    check("written before the other task was filed: mine, whatever the events say",
          here(b, a, [T0 - 500]) and here({"events": []}, a, [T0 - 500]))
    check("but not when written after it was filed and outside my runs",
          not here({"events": []}, a, [T0 + 50]))
    _ran(store, "tsk_b", (50, 250))
    a, b = store.get("tsk_a"), store.get("tsk_b")
    check("written while both ran: claimed by neither, so the gate decides",
          not here(a, b, [T0 + 60]) and not here(b, a, [T0 + 60]))


def _two(store, scope, *, old_created, new_created):
    """tsk_new, waiting on your approval to land; tsk_old, an ordinary task."""
    import tasks as T
    store.create("refactor the scheduler", id="tsk_old", project="p",
                 role="implementor", scope=scope)
    store.create("Make LiveRunner send MOC orders; it lands only with the owner's "
                 "approval.", id="tsk_new", project="p", role="implementor", scope=scope)
    store.update("tsk_old", created=old_created, verified=True)
    store.update("tsk_new", created=new_created, needs_user=ASK, verified=True,
                 result={"review": {"ok": True, "summary": "fine"}})
    store.transition("tsk_new", T.RUNNING)
    store.transition("tsk_new", T.NEEDS_INPUT, "yours to do: approve landing")


def test_copies_and_overlaps_do_not_carry_work_past_the_gate():
    import tasks as T
    # A copy made by re-committing the other's files carries a new author
    # time; the original keeps the time it was written, and that is what counts.
    repo, g = _repo()
    g("checkout", "-q", "-b", "silkworm/tsk_new")
    _commit(repo, g, "moc.py", "market on close\n", at=T0 + 100)
    g("checkout", "-q", "main")
    g("checkout", "-q", "-b", "silkworm/tsk_old")
    g("checkout", "silkworm/tsk_new", "--", "moc.py")
    _commit(repo, g, "moc.py", "market on close\n", at=T0 + 520)  # same change, new time
    _commit(repo, g, "mine.py", "old's own\n", at=T0 + 530)
    g("checkout", "-q", "main")
    store = T.TaskStore(Path(tempfile.mkdtemp()) / "t.json")
    _two(store, {"cwd": str(repo)}, old_created=T0 - 1000, new_created=T0 - 10)
    _ran(store, "tsk_new", (0, 200))
    _ran(store, "tsk_old", (450, 600), then="done")
    attached = []
    r = _gate(store, attached)(store.get("tsk_old"))
    check("a re-committed copy of another task's unapproved change is refused",
          r.get("stage") == "stacked" and "tsk_new" in r.get("detail", "") and not attached,
          repr(r))

    # Both running at once: the change cannot be placed, so the gate decides.
    _ran(store, "tsk_new", (0, 600))
    _ran(store, "tsk_old", (0, 600), then="done")
    r = _gate(store, attached)(store.get("tsk_old"))
    check("a change written while both ran is not claimed by the task filed first",
          r.get("stage") == "stacked" and not attached, repr(r))


def test_a_parent_whose_events_are_gone_still_lands_past_its_follow_up():
    """A follow-up is filed after the commits it was cut from, so the parent's
    claim does not rest on its run events -- a compaction or the 50-event cap
    can lose them, and a parent refused for its own follow-up would wait on a
    task that cannot land without it."""
    import tasks as T
    repo, g = _repo()
    g("checkout", "-q", "-b", "silkworm/tsk_par")
    _commit(repo, g, "moc.py", "market on close\n", at=T0 + 100)
    g("checkout", "-q", "-b", "silkworm/tsk_kid")
    _commit(repo, g, "early.py", "early closes\n", at=T0 + 300)
    g("checkout", "-q", "silkworm/tsk_par")
    _commit(repo, g, "rework.py", "rework\n", at=T0 + 400)
    g("checkout", "-q", "main")
    store = T.TaskStore(Path(tempfile.mkdtemp()) / "t.json")
    scope = {"cwd": str(repo)}
    store.create("p", id="tsk_par", project="p", role="implementor", scope=scope)
    store.create("From review: early closes", id="tsk_kid", project="p",
                 role="implementor", scope=scope)
    store.update("tsk_par", created=T0 - 100, verified=True, events=[])
    store.update("tsk_kid", created=T0 + 250, verified=True)
    attached = []
    r = _gate(store, attached)(store.get("tsk_par"), approved=True)
    check("the parent lands on your Approve though its run events are gone",
          r.get("stage") == "attach" and attached == ["silkworm/tsk_par"], repr(r))


def test_auto_merge_never_lands_work_that_waits_on_your_approval():
    import tasks as T
    store = T.TaskStore(Path(tempfile.mkdtemp()) / "t.json")
    repo, g = _repo()
    g("checkout", "-q", "-b", "silkworm/tsk_own")
    _commit(repo, g, "moc.py", "market on close\n")
    g("checkout", "-q", "main")
    store.create("make it so", id="tsk_own", project="p", role="implementor",
                 scope={"cwd": str(repo)})
    store.update("tsk_own", verified=True, needs_user=ASK)
    attached = []
    land = _gate(store, attached)
    r = land(store.get("tsk_own"))
    check("auto-merge does not land work whose run asked you to approve the landing",
          r.get("stage") == "owner-approval" and not attached and not r.get("landed"),
          repr(r))
    r = land(store.get("tsk_own"), approved=True)
    check("your Approve does", r.get("stage") == "attach"
          and attached == ["silkworm/tsk_own"], repr(r))


def test_a_passing_review_parks_owner_gated_work_for_approve():
    import merge as M
    import roles
    import tasks as T
    store = T.TaskStore(Path(tempfile.mkdtemp()) / "t.json")
    landed, posted = [], []

    def task_state(tid, state, detail=""):
        store.transition(tid, state, detail)

    ns = {"task_store": store, "tasks": T, "roles": roles, "merge": M, "log": LOG,
          "task_state": task_state, "branches": __import__("branches"),
          "projects": __import__("projects"),
          "app": types.SimpleNamespace(client=types.SimpleNamespace(
              chat_postMessage=lambda **kw: posted.append(kw.get("text")))),
          # The real gate decides; this records what it said, as land_and_record does.
          "land_and_record": lambda tid, *a, **k: landed.append(
              ns["land_if_ready"](store.get(tid))) or ns["record_landing"](
              store.get(tid), landed[-1]) or landed[-1],
          "project_store": types.SimpleNamespace(get=lambda s: None, scope_for=lambda s: {}),
          "tell_thread": lambda key, text: posted.append(text)}
    lift({"resolve_review", "rework_flagged_review", "rework_conflict", "send_back",
          "review_addendum", "_unsupervised", "MAX_REVIEW_REWORKS",
          "MAX_CONFLICT_REWORKS", "CONFLICT_STAGES", "record_landing",
          "land_if_ready", "landing_enabled", "unreviewed_role", "reverify_on_land"}, ns=ns,
         time=time, absent=("CLAUDE_CWD", "conflict_addendum", "file_followups",
                            "LANDING_UNDERWAY", "hold_landing_for_base",
                            "hold_landing_for_checkout", "repo_guard"))
    rec = store.create("LiveRunner MOC", project="p", role="implementor")
    store.transition(rec["id"], T.RUNNING)
    store.transition(rec["id"], T.BLOCKED, "awaiting review")
    store.update(rec["id"], needs_user=ASK, verified=True)
    PASS = '```json\n{"ok": true, "summary": "fine", "findings": []}\n```'
    ns["resolve_review"]({"id": "tsk_rev", "parent": rec["id"]}, "reviewer", PASS, "C", "1")
    after = store.get(rec["id"])
    check("a passing review does not land work that waits on your approval",
          [r.get("stage") for r in landed] == ["owner-approval"], str(landed))
    check("it waits in awaiting_approval, where Approve lands it",
          after["state"] == T.AWAITING_APPROVAL, after["state"])
    check("and the record says why it did not land",
          ((after.get("result") or {}).get("landing") or {}).get("stage") == "owner-approval",
          str((after.get("result") or {}).get("landing")))
    check("and the review verdict is kept", (after.get("result") or {}).get("review", {}).get("ok"))

    # Approve is the step it asked for: the task closes and the landing starts.
    started = []
    app_ns = {"task_store": store, "tasks": T, "log": LOG, "roles": roles,
              "holding": __import__("holding"),
              "start_landing": lambda tid, approved=False: bool(started.append((tid, approved)))}
    lift({"approve_task"}, ns=app_ns, absent=("tell_thread",))
    out = app_ns["approve_task"]({"id": rec["id"], "by": "you"})
    check("approving it closes it as done, not back to waiting on the same step",
          out.get("ok") and store.get(rec["id"])["state"] == T.DONE, str(out))
    check("and lands it on your word", started == [(rec["id"], True)], str(started))


def test_review_follow_ups_start_from_the_base():
    src = (BASE / "bot.py").read_text()
    body = src[src.index("def file_followups("):src.index("def resolve_review(")]
    check("follow-ups are told to work from the base, not the reviewed branch",
          "not from {task['id']}'s branch" in body)
    import worktrees as W
    create = (BASE / "worktrees.py").read_text()
    create = create[create.index("def create("):create.index("def attach(")]
    check("an isolated task's worktree is cut from base_ref, never from another branch",
          'base = base_ref(repo, fetch, prefer=base)' in create)


def test_a_follow_up_carrying_live_order_code_is_refused_whatever_the_goal_says():
    """trader's order-placement code is on LIVE_CONFIG: a parent that changed
    LiveRunner is refused by which files it changed, even when neither its
    goal nor a needs_user step asked for your approval."""
    import tasks as T
    repo, g = _repo()
    g("checkout", "-q", "-b", "silkworm/tsk_par")
    (repo / "trader" / "runner").mkdir(parents=True)
    _commit(repo, g, "trader/runner/live.py", "class LiveRunner: moc = True\n")
    g("checkout", "-q", "-b", "silkworm/tsk_kid")
    _commit(repo, g, "early.py", "early closes\n")
    g("checkout", "-q", "main")
    store = T.TaskStore(Path(tempfile.mkdtemp()) / "t.json")
    scope = {"cwd": str(repo)}
    store.create("Send closing orders as MOC", id="tsk_par", project="trader",
                 role="implementor", scope=scope)
    store.transition("tsk_par", T.RUNNING)
    store.transition("tsk_par", T.DONE, "Review passed")
    store.update("tsk_par", result={"review": {"ok": True, "summary": "fine"}})
    store.create("From review: early closes", id="tsk_kid", project="trader",
                 role="implementor", scope=scope)
    store.update("tsk_kid", verified=True)
    attached = []
    r = _gate(store, attached)(store.get("tsk_kid"))
    check("a follow-up carrying an unapproved LiveRunner change is refused",
          r.get("stage") == "stacked" and not attached
          and "trader/runner/live.py" in r.get("detail", ""), repr(r))


def _monitor_fix(store, repo, tid):
    """A crash fix as monitor.py files it on trader: a queued implementor
    whose goal asks it to stop at live order code -- words, not a gate."""
    import monitor
    import tasks as T
    rec = {"project": "trader", "check": "joblogs", "summary": "paper_report.py: NameError",
           "evidence": ["FAIL joblogs: NameError"]}
    role, title, goal = monitor.RUNBOOKS["joblogs"]["file"]
    store.create(goal(rec), id=tid, title=title, role=role, project="trader",
                 scope={"cwd": str(repo)}, source="monitor",
                 source_ref=f"{monitor.REF}trader-crash@1")
    store.transition(tid, T.RUNNING)
    store.transition(tid, T.BLOCKED, "awaiting review")
    store.update(tid, verified=True)


def test_auto_merge_never_lands_a_monitor_fix_that_touches_live_order_code():
    """monitor.py files 'Fix crashing trader job' as a queued implementor on
    trader, where auto_merge is on. Its goal says to stop at live order code,
    and does not say it lands only on your approval -- so the gate is the
    files the branch changes (operator_role.LIVE_CONFIG), not the goal."""
    import roles
    import tasks as T
    repo, g = _repo()
    for tid, path in (("tsk_live", "trader/runner/live.py"),
                      ("tsk_brk", "trader/brokers/ib.py"),
                      ("tsk_risk", "trader/risk/manager.py"),
                      ("tsk_safe", "scripts/paper_report.py")):
        g("checkout", "-q", "-b", f"silkworm/{tid}")
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        _commit(repo, g, path, f"fixed {tid}\n")
        g("checkout", "-q", "main")
    store = T.TaskStore(Path(tempfile.mkdtemp()) / "t.json")
    for tid in ("tsk_live", "tsk_brk", "tsk_risk", "tsk_safe"):
        _monitor_fix(store, repo, tid)
    check("the monitor's crash goal alone would not hold it for you",
          roles.awaits_owner(store.get("tsk_live")) == "")
    attached = []
    land = _gate(store, attached)
    for tid, path in (("tsk_live", "trader/runner/live.py"),
                      ("tsk_brk", "trader/brokers/ib.py"),
                      ("tsk_risk", "trader/risk/manager.py")):
        r = land(store.get(tid))
        check(f"auto-merge refuses a monitor fix changing {path}",
              r.get("stage") == "owner-approval" and not attached and not r.get("landed")
              and path in r.get("detail", ""), repr(r))
    r = land(store.get("tsk_live"), approved=True)
    check("your Approve lands it", r.get("stage") == "attach"
          and attached == ["silkworm/tsk_live"], repr(r))
    attached.clear()
    r = land(store.get("tsk_safe"))
    check("a monitor fix outside live code still lands unattended",
          r.get("stage") == "attach" and attached == ["silkworm/tsk_safe"], repr(r))


def _review_ns(store, outcome, landed, posted, started):
    import merge as M
    import roles
    import tasks as T

    def task_state(tid, state, detail=""):
        store.transition(tid, state, detail)

    ns = {"task_store": store, "tasks": T, "roles": roles, "merge": M, "log": LOG,
          "task_state": task_state, "branches": __import__("branches"),
          "projects": __import__("projects"),
          "app": types.SimpleNamespace(client=types.SimpleNamespace(
              chat_postMessage=lambda **kw: posted.append(kw.get("text")))),
          # What the landing gate answered; never merges anything here.
          "land_and_record": lambda tid, *a, **k: landed.append(tid) or dict(outcome),
          "start_landing": lambda tid, approved=False: bool(started.append(tid)),
          "project_store": types.SimpleNamespace(
              get=lambda s: {"auto_merge": True, "test_cmd": "true", "ci_gate": "all"},
              scope_for=lambda s: {}),
          "tell_thread": lambda key, text: posted.append(text)}
    lift({"resolve_review", "rework_flagged_review", "rework_conflict", "send_back",
          "review_addendum", "_unsupervised", "MAX_REVIEW_REWORKS",
          "MAX_CONFLICT_REWORKS", "CONFLICT_STAGES"}, ns=ns,
         time=time, absent=("CLAUDE_CWD", "conflict_addendum", "file_followups"))
    return ns


PASS_REVIEW = '```json\n{"ok": true, "summary": "fine", "findings": []}\n```'


def test_a_passing_review_parks_a_monitor_fix_touching_live_order_code():
    import tasks as T
    repo, g = _repo()
    g("checkout", "-q", "-b", "silkworm/tsk_live")
    (repo / "trader" / "runner").mkdir(parents=True)
    _commit(repo, g, "trader/runner/live.py", "class LiveRunner: pass\n")
    g("checkout", "-q", "main")
    store = T.TaskStore(Path(tempfile.mkdtemp()) / "t.json")
    _monitor_fix(store, repo, "tsk_live")
    landed, posted, started = [], [], []
    refusal = {"eligible": False, "landed": False, "stage": "owner-approval",
               "detail": "it changes trader's live configuration (trader/runner/live.py), "
                         "which lands only on your approval; it lands when you Approve it"}
    ns = _review_ns(store, refusal, landed, posted, started)
    ns["resolve_review"]({"id": "tsk_rev", "parent": "tsk_live"}, "reviewer", PASS_REVIEW,
                         "C", "1")
    after = store.get("tsk_live")
    check("a passing review does not start a CI-gated landing of live order code",
          started == [] and landed == ["tsk_live"], f"{started} {landed}")
    check("it waits in awaiting_approval, where Approve lands it",
          after["state"] == T.AWAITING_APPROVAL, after["state"])
    check("and the thread is told which live file holds it",
          any("Not landed" in (p or "") and "trader/runner/live.py" in p for p in posted),
          str(posted))


def test_a_review_pass_is_parked_by_the_landings_answer_not_its_own_guess():
    """The pre-check runs before the landing restores a branch that survives
    only on origin, so it can read every live path; the landing then sees the
    real files. A branch that landed must not be parked as 'not landed'."""
    import tasks as T
    repo, g = _repo()                      # no local silkworm/tsk_gone: fails closed
    store = T.TaskStore(Path(tempfile.mkdtemp()) / "t.json")
    _monitor_fix(store, repo, "tsk_gone")
    landed, posted, started = [], [], []
    ns = _review_ns(store, {"eligible": True, "landed": True, "stage": "landed"},
                    landed, posted, started)
    check("the pre-check reads a missing branch as live (fails closed)",
          ns["live_gate"](store.get("tsk_gone")) != "")
    ns["resolve_review"]({"id": "tsk_rev", "parent": "tsk_gone"}, "reviewer", PASS_REVIEW,
                         "C", "1")
    after = store.get("tsk_gone")
    check("it lands in this turn rather than on the CI thread",
          landed == ["tsk_gone"] and started == [], f"{landed} {started}")
    check("and what landed is not parked as waiting on you",
          after["state"] != T.AWAITING_APPROVAL
          and not any("Not landed" in (p or "") for p in posted),
          f"{after['state']} {posted}")


def test_a_review_pass_reads_live_code_held_only_on_origin():
    """A local branch reset to the base while origin holds live order code
    changes nothing locally. Read by name, the pre-check called it clear and
    sent the landing to the CI thread, where the landing -- having restored
    the branch from origin -- refused it as owner-approval and the task stayed
    `done`, never parked for your Approve. The pre-check reads the copy that
    holds the work (branches.work_tip), so the landing runs here and parks."""
    import tasks as T
    repo, g = _repo()
    bare = Path(tempfile.mkdtemp()) / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True,
                   capture_output=True)
    g("remote", "add", "origin", str(bare))
    g("push", "-q", "origin", "main")
    g("checkout", "-q", "-b", "silkworm/tsk_orig")
    (repo / "trader" / "runner").mkdir(parents=True)
    _commit(repo, g, "trader/runner/live.py", "class LiveRunner: moc = True\n")
    g("push", "-q", "origin", "silkworm/tsk_orig")
    g("checkout", "-q", "main")
    g("branch", "-f", "silkworm/tsk_orig", "main")     # the local ref, reset
    g("fetch", "-q", "origin")
    store = T.TaskStore(Path(tempfile.mkdtemp()) / "t.json")
    _monitor_fix(store, repo, "tsk_orig")
    landed, posted, started = [], [], []
    refusal = {"eligible": False, "landed": False, "stage": "owner-approval",
               "detail": "it changes trader's live configuration (trader/runner/live.py), "
                         "which lands only on your approval; it lands when you Approve it"}
    ns = _review_ns(store, refusal, landed, posted, started)
    check("the pre-check sees the live file on origin's copy",
          "trader/runner/live.py" in ns["live_gate"](store.get("tsk_orig")),
          ns["live_gate"](store.get("tsk_orig")))
    ns["resolve_review"]({"id": "tsk_rev", "parent": "tsk_orig"}, "reviewer", PASS_REVIEW,
                         "C", "1")
    after = store.get("tsk_orig")
    check("its landing runs in this turn, not on the CI thread",
          landed == ["tsk_orig"] and started == [], f"{landed} {started}")
    check("and it waits in awaiting_approval, where Approve lands it",
          after["state"] == T.AWAITING_APPROVAL, after["state"])


def test_the_live_gate_reads_every_remote_copy_when_they_disagree():
    """Local branch reset; origin holds three harmless commits, a second remote
    one commit to live order code. work_tip alone would pick origin's and read
    the branch as clear; every copy with work is read, so it is live."""
    import tasks as T
    repo, g = _repo()
    remotes = {}
    for r in ("origin", "other"):
        remotes[r] = Path(tempfile.mkdtemp()) / f"{r}.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remotes[r])], check=True,
                       capture_output=True)
        g("remote", "add", r, str(remotes[r]))
        g("push", "-q", r, "main")
    g("checkout", "-q", "-b", "silkworm/tsk_two")
    for i in range(3):
        _commit(repo, g, f"note{i}.txt", f"{i}\n")
    g("push", "-q", "origin", "silkworm/tsk_two")
    g("checkout", "-q", "-B", "silkworm/tsk_two", "main")
    (repo / "trader" / "runner").mkdir(parents=True)
    _commit(repo, g, "trader/runner/live.py", "class LiveRunner: moc = True\n")
    g("push", "-q", "other", "silkworm/tsk_two")
    g("checkout", "-q", "main")
    g("branch", "-f", "silkworm/tsk_two", "main")
    g("fetch", "-q", "--all")
    store = T.TaskStore(Path(tempfile.mkdtemp()) / "t.json")
    _monitor_fix(store, repo, "tsk_two")
    ns = _review_ns(store, {}, [], [], [])
    gate = ns["live_gate"](store.get("tsk_two"))
    check("a live file on any remote copy holds it for you",
          "trader/runner/live.py" in gate, gate)
