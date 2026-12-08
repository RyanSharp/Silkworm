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


def _commit(repo, g, name, text):
    (repo / name).write_text(text)
    g("add", "-A"); g("commit", "-q", "-m", name)
    return g("rev-parse", "HEAD")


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
    # tie by which task came first -- see the gate test.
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
    lift({"land_if_ready", "landing_enabled", "stacked_refusal", "owner_approved",
          "task_live_paths"}, ns=ns,
         absent=tuple(n for n in LANDING_ROUTES if n != "task_store"))
    return ns["land_if_ready"]


def test_landing_refuses_a_follow_up_stacked_on_unapproved_work():
    import tasks as T
    repo, g = _repo()
    g("checkout", "-q", "-b", "silkworm/tsk_par")
    par = _commit(repo, g, "moc.py", "market on close\n")
    g("checkout", "-q", "-b", "silkworm/tsk_kid")
    _commit(repo, g, "early.py", "early closes\n")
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
    kid = store.create("From review: early closes", id="tsk_kid", project="p",
                       role="implementor", scope=scope, source="review",
                       source_ref=parent["id"])
    store.update("tsk_kid", verified=True)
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
    store2.create("From review: x", id="tsk_kid", project="p", role="implementor",
                  scope=scope)
    store2.update("tsk_kid", verified=True)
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
