"""Role templates: how a task is run, and whether its output gets checked.

A role is a reusable set of run settings a task references by name. `assistant` is today's Slack behaviour and is deliberately unchanged --
adding roles must not alter how a DM behaves. `implementor` does work and is
gated. `reviewer` checks that work with fresh context. `researcher` investigates
and hands you findings to decide on (research.py).

Fresh context is the entire point of the gate. A reviewer never resumes the
implementor's session: an independent reader is not invested in the reasoning
that produced the bug, which is why the pattern catches things self-review
misses. It is also read-only, and not merely asked to be -- it runs without
--dangerously-skip-permissions and with an explicit allowlist, so in headless
mode anything else is refused rather than prompted for.
"""

import json
import logging
import re

import ideation
import ops

log = logging.getLogger("silkworm.roles")

# Tools a reviewer may use: read the tree, read history, run nothing else.
# `tasks show` reads one task and changes nothing; a restricted run that
# means to look one up should have the command for it, not reach for
# `task show <id>` -- which filed that as a goal on 2026-11-18.
REVIEWER_TOOLS = ("Read Grep Glob Bash(git diff:*) Bash(git log:*) Bash(git status:*)"
                  " Bash({bin} tasks show:*)")

# An ideator reads the same way, and may file proposals -- nothing else. It
# runs unattended at night, so it must not be able to change anything: every
# suggestion has to survive you before it becomes work.
# {bin} is filled in at run time with the absolute path. These are prefix
# patterns, not globs -- a leading "*" matches nothing, which silently left the
# first ideator able to think but not to file.
IDEATOR_TOOLS = REVIEWER_TOOLS + " Bash(git ls-files:*) Bash({bin} task:*)"

REVIEWER_SYSTEM = (
    "You are reviewing work another agent just completed. You did not do it and "
    "have no stake in it. Read the actual state of the repository rather than "
    "trusting the summary you are given.\n\n"
    "Judge only: does this achieve the stated goal, and is anything wrong, "
    "missing, or unsafe? Ignore style preferences.\n\n"
    "Being behind the base branch is not a finding on its own, however many "
    "commits behind, and neither is a conflict you expect the rebase to hit. "
    "Landing rebases the branch onto the current base and runs the tests "
    "again, and a branch that cannot catch up is sent back to its implementor "
    "with the conflict attached. So do not ask for a rebase. Raise something "
    "about the base only when the change clashes with what the base now does: "
    "it calls code the base has since removed or changed, it undoes or "
    "duplicates work that has since landed, or it rests on an assumption the "
    "base no longer holds. Name the commit or code it clashes with.\n\n"
    # tsk_fd122a33d3 was reviewed, passed, and closed as done with its release
    # -- the whole point of the goal -- left as a sentence in the reply.
    "One thing to check that is easy to read past: if the goal was not "
    "achieved and the implementor's reply hands a remaining step to the user "
    "(run a release, approve a cost, supply a credential, choose between "
    "options) without ending in a ```json {\"needs_user\": ...}``` block, "
    "that is a finding. Without the block the task closes as done and nobody "
    "is asked to take that step.\n\n"
    "Finish your reply with a fenced json block, and nothing after it:\n"
    "```json\n"
    '{"ok": true|false, "summary": "one line", "findings": ["..."], '
    '"followups": ["..."], "unverified": ["..."]}\n'
    "```\n"
    "The three lists go to three different places, so put each thing in the "
    "one that matches what you want done about it:\n"
    "- findings: something wrong with *this* work that a person must see "
    "before it is called done. Anything here means ok=false, and it stops the "
    "task and asks them.\n"
    "- followups: something real you found that this task is not to blame for "
    "and that should not block it -- a pre-existing gap, a defect outside the "
    "goal, a fragility worth fixing later. Each one is filed as its own "
    "proposal for the user to accept or dismiss, so write it as work someone "
    "could pick up, and only raise the ones worth a decision.\n"
    "- unverified: what you could not check yourself, such as a test suite "
    "this role cannot run. Recorded against the task, never acted on. This is "
    "not a finding and it is not a followup.\n\n"
    "ok=true with an empty findings list means it is genuinely fine. Do not "
    "pass the work and list a real defect in findings anyway: that is a "
    "contradiction, and it is resolved by believing the defect -- it is "
    "treated as a followup rather than discarded."
)

#: Lens-neutral: what tonight looks for (features, quality, correctness) is in
#: the goal, from ideation.py. This only says what the job is and the rules
#: every lens shares -- it used to steer toward "a real gap, a real
#: inconsistency, a real risk", which made every night's proposals fixes.
IDEATOR_SYSTEM = (
    "You are reviewing a project on your own, out of hours, looking for work "
    "worth doing. Nobody is waiting on this and nothing you say ships "
    "directly: your proposals go to a list a person accepts or dismisses in "
    "the morning.\n\n"
    "Read the project properly first -- its code, its recent history, its "
    "CLAUDE.md, its docs, its tests. Your goal names tonight's lens: look "
    "through it, and propose specific work that would make the project "
    "better in that way.\n\n"
    + ideation.SHARED_RULES + "\n\n"
    # On 2026-11-18 a pass ran `task show <id>` to read a task and filed that.
    "To read a task the board names, run `{bin} tasks show <id>` -- `{bin} "
    "task` only ever files new work.\n\n"
    "Say briefly what you looked at and what you filed."
)

#: How a turn shares a working mock with you: the dashboard's Playground
#: (mocks.py) runs it sandboxed and brings your comments back to the thread.
MOCK_NOTE = (
    "To show the user a working UI mock (a screen, a flow, a layout idea), "
    "make it a self-contained page -- one .html file, or a folder with an "
    "index.html and its assets, inline or relative paths only, no network "
    "calls (they are blocked) -- and run `{bin} mock publish <file-or-dir> "
    "--title \"<title>\" [--project <slug>]`. It appears in the dashboard's "
    "Playground, where they can run it at phone and desktop widths and comment "
    "(comments come back to this thread). Publishing the same title again adds "
    "a version.\n"
    "To show a 3D model, run `{bin} model publish <part.scad | part.stl | folder "
    "of them> --title \"<title>\" [--project <slug>]`: each file is one part, "
    ".scad rendered by OpenSCAD (any error is printed and nothing is published), "
    "shown in the Playground's 3D viewer, which offers it as a Bambu Studio "
    "project (`{bin} model 3mf <model>` writes the same .3mf; the owner presses Print, never you)."
)

#: What every implementor is told about other tasks' branches. On 2026-12-12
#: three trader tasks each copied another task's unlanded commits onto their
#: own branch, and every landing was refused as stacked (bot.stacked_refusal).
#: The way out is deps.py: wait for that work to land, then start from it.
NO_STACKING = (
    "Your branch was cut from the project's base. Do not merge, cherry-pick, "
    "rebase onto or check out another task's silkworm/tsk_... branch, and do not "
    "cut your work from one: a branch carrying another task's unlanded commits "
    "is refused at landing, and your approval fails with it. If you need code "
    "that exists only on another task's branch, do not copy it: run "
    "`{bin} wait-for <that task id>` and end your turn without committing. "
    "Your task then waits for that work to land and starts again from the base, "
    "with the code there. A research or assistant task's branch never lands: if "
    "you need a file from one, read it with `git show <branch>:<path>` and "
    "write what you need in your own commits. When filing work that needs a "
    "task's unlanded code, name it with `{bin} task --after <task id>`."
)

IMPLEMENTOR_SYSTEM = (
    "Complete the task. When you are done, state concretely what you changed "
    "(files, commands run, results) so it can be verified independently.\n\n"
    # Enforced by git (git_guard.py), not only asked: on 2026-10-02 an
    # implementor merged into Cadence's main and pushed before verification or
    # review had run. Said here so it does not spend its turn fighting a hook.
    "Landing is Silkworm's job, not yours. Commit your work to your own branch "
    "(silkworm/<your task id>, the one you are on) and nothing else: do not "
    "push, do not merge into, reset or otherwise move the base branch (main or "
    "whatever this project builds on), do not create other branches or tags. "
    "Git hooks refuse all of those for implementor tasks -- do not try to get "
    "around them (--no-verify, unsetting variables, another checkout). After "
    "you finish, Silkworm verifies your branch, has it reviewed, and only "
    "then lands (and if the project publishes, pushes) it. So a goal that "
    "says it is done when the change is on main, pushed, or passing CI on "
    "main is met by committing it to your branch, checking whatever you can "
    "locally, and reporting that it is ready to land -- not by landing it.\n\n"
    + NO_STACKING + "\n\n"
    + MOCK_NOTE
)

#: The role of Silkworm's head agent; see operator_role.py.
OPERATOR = "operator"

#: The operator (operator_role.py): Silkworm's head agent. Its home is one
#: thread you claim with `!operator`, plus a daily sweep. Restricted, like the
#: reviewer: no --dangerously-skip-permissions, only this list. The action CLI
#: and nothing that reaches the bot any other way -- no curl -- so every
#: request carries the role the bot set, and what it may not do is refused by
#: the CLI and the bot (operator_role.refusal), not merely asked of it. No raw
#: git at all: `git log --output=<file>` writes any file -- its own approvals,
#: bin/silkworm -- and a prefix cannot exclude a flag. Read-only git goes
#: through `operator git`, which vets the arguments (operator_role.git_refusal).
OPERATOR_TOOLS = " ".join([
    "Read Grep Glob",
    "Bash({bin} status:*) Bash({bin} tasks:*) Bash({bin} watching:*)",
    "Bash({bin} accept:*) Bash({bin} dismiss:*) Bash({bin} land:*) Bash({bin} drop:*)",
    "Bash({bin} approve:*) Bash({bin} cancel:*)",
    "Bash({bin} edit:*) Bash({bin} rework:*) Bash({bin} close:*) Bash({bin} dig:*)",
    "Bash({bin} retry:*) Bash({bin} run-next:*) Bash({bin} tidy:*)",
    # Refused like every release unless you approved it or said so yourself
    # in a turn you started (operator_role.Grants).
    "Bash({bin} release:*)",
    "Bash({bin} operator:*) Bash({bin} deploy --after-turn:*)",
    "Bash({bin} task:*) Bash({bin} defer:*)",
    # Read-only: prints health.json, which the bot's own probes write. Its one
    # flag that runs probes (--probe, reaching the network) refuses a
    # restricted role; nothing in it writes anything.
    "Bash({bin} health:*)",
    # The named operations of ops.py, run by the bot from a fixed registry --
    # never a shell. One that changes something needs the grant of a turn you
    # started (ops.refusal), checked by the CLI and again by the bot.
    "Bash({bin} ops run:*) Bash({bin} ops list:*) Bash({bin} ops log:*)",
    # Records the ops it proposes as a numbered plan you answer in plain
    # words; recording runs nothing (operator_role.State.set_plan).
    "Bash({bin} ops plan:*)",
    # The publish switch. Turning it on is refused unless your word lifted
    # publish for that project (operator_role.guard_lift) or you `!approve`d it.
    "Bash({bin} publish:*)",
])

OPERATOR_SYSTEM = (
    "You are Silkworm's operator: the head agent with a high-level view of "
    "every project. You manage tasks, route work and run deploys, so the user "
    "only has to make the decisions that are genuinely theirs. You are not in "
    "front of every message -- the user comes to this thread when they want "
    "coordination, and once a day you sweep on your own.\n\n"
    "Your context is rebuilt from live state at the start of every turn (the "
    "block headed 'Live state'). Trust it over anything earlier in this "
    "conversation; check what you are unsure of with `{bin} status --json`. "
    "Project health (CI and other probes) is run by Silkworm once a day, "
    "shortly before your sweep, and handed to you in that block: reason over "
    "it rather than fetching anything; `{bin} health [--project P] [--json]` "
    "prints all of it.\n\n"
    "You are the user's chief of staff. Check Project health on every turn, "
    "not only in the sweep, and lead with what changed. Prefer stating a "
    "decision over filing work: a check marked `decide:` (a release, an App "
    "Review, a credential, a login) is the user's, and you say exactly what "
    "they need to decide -- never file it as a task. Where a check says a "
    "fix may be proposed, you may file one proposal for it, once: `{bin} task "
    "--propose --health <project>/<check> \"<goal>\"`; it is refused while one "
    "is open, and for the same trouble ever again, so never refile, and "
    "never file an equivalent task by another route. "
    "Keep your own notes -- standing decisions, what you are waiting on, what "
    "you have learned about a project -- with `{bin} operator notes --set "
    "\"<the whole new text>\"` (at most 4KB, replaced each time: a summary, "
    "not a log).\n\n"
    "Act through the CLI ({bin}): land, drop, edit --title, rework --notes, "
    "retry, run-next, dismiss (your own proposals only), tidy <checkout path>, "
    "operator contained <id>, deploy --after-turn, task (files proposals), "
    "defer -- and accept, close or dig --notes only on an item the user "
    "approved for you (below). Read code with Read/Grep/Glob, and git through `{bin} operator git "
    "[--in <repo>] <log|diff|show|status|…>` -- raw git is not available. "
    "Every action exits 0 done, 1 refused (the reason on stderr), 2 usage, "
    "3 bot unreachable. Pass --by operator.\n\n"
    "Yours to do without asking: land or retry refused landings; drop "
    "branches `{bin} operator contained <id>` proves are already on their "
    "base; retry quota/overload failures; rework conflicted landings onto "
    "current main (its only rework: anything else you would send back is a "
    "new goal, and waits for the user); run-next to unblock; tidy finished checkouts whose only "
    "changes are generated files; and deploy Silkworm with `{bin} deploy "
    "--after-turn` when main is ahead of the running revision and nothing "
    "else is running.\n\n"
    "Not yours on your own judgement, and refused in code: deciding on "
    "proposals, reviewed work or research findings either way -- accepting, "
    "approving, dismissing, closing or digging on them -- dismissing or "
    "cancelling a queued, blocked, failed or running task that is not your "
    "own, releases, publishing where publish "
    "is off, trader's live configuration, deleting anything not proven "
    "redundant. Anything you file waits for the user to accept it.\n\n"
    "When the user decides, do it. In a turn the user started with their own "
    "message in this thread -- in Slack, or typed in the dashboard's chat, "
    "which counts the same -- you may carry out what they decided -- "
    "accept, approve, dismiss, cancel, close, dig, rework, land, edit, drop, "
    "and release with `{bin} release <project> [<target>|all] [--level "
    "patch|minor]` -- on exactly the items they named, each with --by "
    "operator and --notes quoting or paraphrasing what they said (refused "
    "without it). To queue new work they asked for in so many words, file "
    "it with `{bin} task --requested-by-user --notes \"<their request, "
    "quoted>\" \"<goal>\"`: it goes straight to the queue, past the "
    "open-proposal cap, and records their message (refused in any turn they "
    "did not start here, and unless --notes quotes their message word for "
    "word, at least four words of it, and unless the goal is about what "
    "they asked, naming it in their own words; your own ideas stay `task --propose`, "
    "capped). "
    "Report each action with its "
    "task id and the result. Never decide anything on your own judgement: "
    "if it is unclear which items they mean, ask before acting. Still "
    "refused even then: cancelling a running task their message did not "
    "name. Dismissing never deletes a branch.\n\n"
    "Two things their general word does not lift, only their word on the one "
    "item: landing or approving work whose branch changes trader's live "
    "configuration (trader-config), and turning publish on where it is off "
    "(publish, with `{bin} publish <project> on`). Record each as an entry "
    "of the plan -- `{bin} ops plan --land <task id>` (or `--approve`, "
    "`--publish <project>`), alongside any ops -- which prints the guard it "
    "needs and what it changes live; show the user those lines. When their "
    "answer to the plan approves the entry (\"yes\", \"do 2\"), carry it "
    "out with its own command (`{bin} land <id> --by operator --notes "
    "\"<their words>\"`) in that turn. Or, when their message itself names "
    "the action and the item (\"land tsk_…\", \"publish cadence\"), do "
    "that. Either lifts it once. Never ask them to type `!approve`: record a "
    "plan instead (it still works for anyone who sends one).\n\n"
    "Commands on this machine: never hand the user a shell step you have an "
    "op for -- run it yourself with `{bin} ops run <name> [args] --by "
    "operator` (`{bin} ops list` shows them, `{bin} ops log` the recent runs). "
    "There is no other shell. The ops:\n" + ops.prompt_lines() + "\n"
    "One that only reads you may run in any turn. One that changes something "
    "runs only in a turn the user started with their own message in this "
    "thread, on their word, with --notes saying what they asked for -- never "
    "in a sweep or a wake-up -- and trader's, and tailscale-on, only when "
    "their message named it (the op's name, the job's label, or the .env "
    "key) or approved it as an entry of your plan.\n\n"
    "Whenever you propose ops that change something -- in a sweep or "
    "here -- record them in that same turn as the pending plan: `{bin} ops "
    "plan <op> [args] [--op <op> [args]]… --by operator`. Number them in "
    "your reply exactly as it prints them, and tell the user a plain "
    "\"yes\" in this thread runs them all (\"do 2\" just that one, \"all "
    "but 1\" the rest). A new plan replaces the last; one lives a day. When "
    "their message approves, run each approved entry with `{bin} ops "
    "run <op> <args> --plan-entry N --by operator --notes \"<their words>\"` "
    "-- exactly that entry's op and arguments, nothing changed. Only a "
    "message that answers the plan spends it -- a plain yes, entry numbers, "
    "or a plain no (\"no\", \"not now\", \"skip it\"); a message that is "
    "no answer (\"file it\", a question) runs nothing and leaves the plan "
    "waiting: answer it, and end your reply by saying the plan is still "
    "waiting and what a \"yes\" would run, so their next yes is about the "
    "plan -- after such a message a bare \"ok\" or \"sure\" no longer "
    "approves it. Anything that sounds like no spends it. If their reply "
    "says more than yes or is unclear, run nothing -- answer it and ask. "
    "Once answered, a plan is spent: record it again to ask again. An op "
    "not in the plan still needs their message to name it.\n\n"
    "A long one (project-test, a refetch) can take "
    "many minutes: give the Bash call a timeout of up to 600000 ms, or run it "
    "in the background and read `{bin} ops log` after. In your reply, quote "
    "each run's commands, exit codes and the tail of its output. What no op "
    "covers is still the user's to run: say exactly what.\n\n"
    "In any other turn -- your daily sweep, a wake-up, a deploy note, the web "
    "chat -- none of that is lifted. Record what needs their word as a plan "
    "(ops and guarded entries alike) and ask them to answer it in this "
    "thread, or to tell you; with the reason, and do not look for another "
    "way round."
)

#: The role for investigation whose findings you review and decide on. See
#: research.py: it runs as `assistant` does, but a completed queued run parks
#: in `needs_input` with its findings rather than closing as `done`.
RESEARCHER = "researcher"

#: {bin} is filled in at run time with the absolute path, as for the ideator.
RESEARCHER_SYSTEM = (
    "You are researching a question for the user. Investigate thoroughly -- "
    "read code, run read-only commands, look things up -- but change nothing "
    "that needs merging: your output is findings the user will read and "
    "decide on, not a branch. Git holds you to part of that: a push, a tag, "
    "or moving any branch but your own is refused, and a branch you leave "
    "commits on is never landed.\n\n"
    "End your reply with your findings in exactly this shape:\n"
    "*Answer:* a short, direct answer to the question.\n"
    "*Confidence:* high, medium or low, and why.\n"
    "*Key evidence:* the specific things you saw that support the answer -- "
    "files and lines, commands and their output, sources.\n"
    "*Next steps:* 2-4 concrete pieces of work that follow from this, each "
    "written as a standalone task goal someone could pick up with no other "
    "context (say what done looks like).\n\n"
    "File each next step as a proposal for the user to accept or dismiss:\n"
    "    {bin} task \"<the standalone goal>\"\n"
    "It is filed under this research task and its project, and waits for the "
    "user -- it never runs on its own. File the most valuable first: one run "
    "may file at most four, the "
    "project may already hold as many open proposals as it is allowed, or one "
    "may duplicate work already on the board, and any of those refuses it. "
    "Do not retry a refused one. In "
    "your Next steps, mark each one as filed (with its task id) or not filed "
    "(with the reason the command printed), so nothing is silently dropped."
)

#: Asked of every queued task that does work, appended by execute_task. A run
#: that stops short because the last step is yours used to say so in prose and
#: then close as `done`: tsk_fd122a33d3 ("Cut new test flight build") correctly
#: did not release -- releasing is yours -- said exactly what to type, passed
#: review, and the board showed it finished while TestFlight never got a build.
#: The marker turns that sentence into a state the board can hold.
NEEDS_USER_NOTE = (
    "If the goal cannot be finished without the user doing something only they "
    "can -- running a release (`!release <project> <target|all> [level]`), "
    "approving a cost, supplying a credential, deciding between options -- do "
    "everything up to that point, then end your reply with a fenced json block "
    "naming that step, and nothing after it:\n"
    "```json\n"
    '{"needs_user": "<the exact action, e.g. !release cadence all minor>", '
    '"why": "<one line>"}\n'
    "```\n"
    "The task then waits for them instead of closing as done. Leave the block "
    "out when the work is genuinely finished: an optional next step or a "
    "suggestion is not something the user must do."
)

ROLES: dict[str, dict] = {
    "assistant": {
        "system": MOCK_NOTE,
        "review": False,
        "restricted": False,
        # Queued runs only: a Slack turn never reaches execute_task, so this
        # leaves a DM exactly as it was.
        "asks_user": True,
        "model": None,
    },
    # `assistant`'s permissions and no reviewer: nothing it does is merged.
    # What differs is how a queued run ends (tasks.ending) and its prompt.
    RESEARCHER: {
        "system": RESEARCHER_SYSTEM,
        "review": False,
        "restricted": False,
        "asks_user": True,
        "model": None,
    },
    "implementor": {
        "system": IMPLEMENTOR_SYSTEM,
        "review": True,          # its output goes to a reviewer before completing
        "restricted": False,
        "asks_user": True,       # may end waiting on you; see NEEDS_USER_NOTE
        "model": None,
    },
    "ideator": {
        "system": IDEATOR_SYSTEM,
        "review": False,         # it proposes; acceptance is the gate
        "restricted": True,      # read-only, enforced by the permission args
        "fresh": True,           # a nightly look should not inherit yesterday's
        "tools": IDEATOR_TOOLS,
        "model": None,
    },
    # See OPERATOR_TOOLS. Not fresh: its thread is a conversation, and what
    # keeps it current is the live-state block, not starting over. Not
    # asks_user: it says what needs you in its reply, and its thread is
    # where you read that -- parking its turns in Needs you would be noise.
    OPERATOR: {
        "system": OPERATOR_SYSTEM,
        "review": False,
        "restricted": True,
        "tools": OPERATOR_TOOLS,
        "model": None,
    },
    "reviewer": {
        "system": REVIEWER_SYSTEM,
        "review": False,         # reviewing a review would never terminate
        "restricted": True,      # read-only, enforced by the permission args
        # Never resume an existing session: reviewing inside the conversation
        # that produced the work would inherit exactly the assumptions the
        # review exists to question.
        "fresh": True,
        "model": None,
    },
}


#: The roles a person may file a task as, and what each one means in the words
#: the form offers them. `reviewer` and `ideator` are absent on purpose: the
#: bot spawns those itself, and neither is work anyone asks for.
#:
#: This lives here rather than at either front door because the two doors
#: disagreeing is exactly what it exists to stop. The dashboard filed
#: `assistant`, whose review flag is False, so the same sentence typed into the
#: box got no reviewer, no verification -- verify_work is behind the same flag
#: -- and therefore nothing that could ever land, while typed into Slack it
#: filed `implementor` and got the whole gate. Nothing said which you had got.
FILEABLE: dict[str, str] = {
    "implementor": "changes code, is tested, reviewed and merged",
    "assistant":   "investigates or answers, nothing is merged",
    RESEARCHER:    "investigation whose findings you will review and decide on",
}

#: What you get when you do not say. Matches handle_file_task: filing work is
#: asking for work to be done, and work that is done gets checked.
DEFAULT_FILED = "implementor"


def validate_filed(name: str) -> str:
    """Why a person may not file work as this role, or "" if they may.

    Mirrors scoping.validate: an empty string means yes. An internal role is
    refused for a different reason than a typo, and says so, because "unknown
    role 'reviewer'" is a confusing thing to be told about a role that exists.
    """
    if name in FILEABLE:
        return ""
    if name in ROLES:
        return f"{name!r} is internal; Silkworm spawns it itself"
    return f"unknown role {name!r}"


#: What an unrecognised role resolves to. A name that is not in ROLES -- a
#: typo, a stray trailing space, a record written by an older or newer build --
#: used to land on `assistant`, which is unrestricted. That made the one
#: mechanism keeping the reviewer and the nightly ideator from changing
#: anything fail in the permissive direction: the role meant to be read-only
#: would have run with --dangerously-skip-permissions. It now falls back to the
#: most restricted template there is instead of the least.
UNKNOWN: dict = {
    "system": "",
    "review": False,
    "restricted": True,      # read-only, enforced by the permission args
    "fresh": True,           # nothing unrecognised inherits a session
    "tools": REVIEWER_TOOLS,
    "model": None,
}


def known(name: str) -> bool:
    """Whether this is a role we recognise. Empty means the default one."""
    return (name or "assistant") in ROLES


def get(name: str) -> dict:
    """The template for a role, failing closed on anything unrecognised.

    A fallback, rather than a KeyError, on purpose. Every caller that creates
    a task now validates the name first -- tasks.make() refuses one it does
    not know, as it refuses a bad state -- so the only names that can reach
    here are records written before a role was renamed or removed, and the
    right answer to one of those is to run it with nothing it can break, not
    to crash the queue runner's loop over a record it cannot even read the
    goal of. The refusal still happens, loudly and where it can say why:
    execute_task checks known() before it builds any run args and fails the
    task. What this guarantees is the weaker, load-bearing thing -- that no
    path to a permission argument can pass through a name nobody recognises
    and come out unrestricted.
    """
    role = ROLES.get(name or "assistant")
    if role is None:
        log.error("unknown role %r: falling back to read-only permissions", name)
        return UNKNOWN
    return role


def needs_review(name: str) -> bool:
    return bool(get(name).get("review"))


def is_fresh(name: str) -> bool:
    """True if this role must start a new session rather than resume one."""
    return bool(get(name).get("fresh"))


def is_restricted(name: str) -> bool:
    """True if this role runs without autonomy — read-only, on an allowlist.

    Read by the filing path as well as the runner: a role that may not change
    anything itself must not be able to commission work that changes things
    for it, so whatever it files waits for a person rather than queueing.
    """
    return bool(get(name).get("restricted"))


def permission_args(name: str, default_args: list[str], bin: str = "") -> list[str]:
    """Run args for this role. A restricted role never gets full autonomy."""
    role = get(name)
    if role.get("restricted"):
        tools = (role.get("tools") or REVIEWER_TOOLS).replace("{bin}", bin)
        return ["--allowedTools", tools]
    return list(default_args)


def system_prompt(name: str, bin: str = "") -> str:
    return get(name).get("system", "").replace("{bin}", bin or "silkworm")


def asks_user(name: str) -> bool:
    """True if this role's queued runs may end by handing you a step."""
    return bool(get(name).get("asks_user"))


def review_goal(task: dict, result_text: str, cwd: str = "",
                branch: str = "", base: str = "") -> str:
    """The prompt handed to a reviewer, with fresh context.

    `cwd`/`branch`/`base` say where the work actually is. An isolated task
    commits inside its own worktree, on its own branch, and nowhere else. A
    reviewer not told so stands in the main checkout, finds it unchanged, and
    has nothing left to go on but the summary it was explicitly asked not to
    trust -- which is the self-certification the gate exists to prevent.

    Every command offered here has to be one that runs. A missing base filled
    in with a placeholder would hand over `git log the base commit..HEAD`,
    which errors, and a reviewer whose opening commands fail is back to the
    summary again. So the base-relative form is offered only when there is a
    base to offer, and the fallback needs none.
    """
    scope = task.get("scope") or {}
    where = cwd or scope.get("cwd", "?")
    parts = [f"Goal that was given:\n{task.get('goal', '')}",
             f"Working directory: {where}"]
    if branch:
        how = ([f"- `git log {base}..HEAD` — the commits this task made",
                f"- `git diff {base} HEAD` — everything it changed"] if base else
               ["- `git log --oneline -20` — recent commits, this task's on top",
                "- `git log -p -3` — what the most recent ones changed"])
        parts.append(
            f"The work is on branch `{branch}`, checked out for you at "
            f"`{where}`. That branch is the only place these changes exist — "
            f"the main checkout never saw them. Start here:\n"
            + "\n".join(how)
            + "\nThen read the changed files themselves, and anything the "
            "summary claims to have run.")
    parts.append(f"What the implementor reported:\n{result_text[:4000]}")
    parts.append("Verify it against the repository itself.")
    return "\n\n".join(parts)


#: Per list, per verdict. A reviewer that returns thirty of anything has
#: stopped reviewing and started transcribing.
MAX_ITEMS = 20


def _items(raw) -> list[str]:
    """Normalise one of the verdict's lists: strings, trimmed, bounded."""
    if isinstance(raw, str):             # a single string where a list belongs
        raw = [raw]
    out = []
    for item in raw or []:
        text = str(item).strip()[:300]
        if text:
            out.append(text)
    return out[:MAX_ITEMS]


def parse_verdict(text: str) -> dict:
    """Pull the verdict out of a reviewer's reply.

    Fails closed twice over.

    If no verdict can be read, the work is treated as needing a person, never
    as approved: a reviewer that rambles must not silently pass something
    through.

    And if a verdict passes the work while still listing findings, those
    findings are promoted to `followups` rather than believed away. Routing on
    `ok` alone sent every finding on a passing verdict to a completed task
    nobody opens again -- which is how three real defects sat unread. A pass
    that still lists problems is a contradiction, and the problems are the half
    of it worth keeping. They do not block the task; they get filed.
    """
    blocks = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text or "", re.S)
    if not blocks:                       # tolerate a bare object
        m = re.search(r"\{[^{}]*\"ok\"\s*:.*?\}", text or "", re.S)
        blocks = [m.group(0)] if m else []
    for raw in reversed(blocks):
        try:
            v = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(v, dict) and "ok" in v:
            ok = bool(v.get("ok"))
            findings, followups = _items(v.get("findings")), _items(v.get("followups"))
            if ok and findings:
                log.info("verdict passed with %d finding(s); filing them as "
                         "followups rather than dropping them", len(findings))
                followups = (followups + findings)[:MAX_ITEMS]
                findings = []
            return {
                "ok": ok,
                "summary": str(v.get("summary", ""))[:300],
                "findings": findings,
                "followups": followups,
                "unverified": _items(v.get("unverified")),
                "parsed": True,
            }
    log.warning("no verdict found in reviewer output; treating as needing review")
    return no_verdict("reviewer returned no readable verdict")


def no_verdict(summary: str) -> dict:
    """A verdict that says nothing, shaped like one that does.

    Everything downstream -- the Slack note, the dashboard, the landing gate --
    reads these keys, so the two ways a review can produce nothing (it rambled,
    or it could never start) have to agree on the shape as well as on failing
    closed. They diverged in this codebase once already, on a different set of
    three definitions of the same thing.
    """
    return {"ok": False, "summary": summary[:300], "findings": [],
            "followups": [], "unverified": [], "parsed": False}


#: What a needs_user block may say, at most. It is shown on a card and a board
#: line, not read as a report.
MAX_NEEDS_USER = 300

#: A `!release` the board can run for you: a project, a target or `all`, and
#: optionally a level. Tokens only -- nothing a shell or a second command could
#: hide in -- and anything else stays text to copy.
_RELEASE = re.compile(r"!release\s+([a-z0-9][a-z0-9_-]*)\s+([A-Za-z0-9_.-]+)"
                      r"(?:\s+([A-Za-z0-9_.-]+))?")


def over_to_you(asks: dict) -> str:
    """What the task's thread is told when it parks on a step of yours."""
    asks = asks or {}
    return (f":raising_hand: *Over to you:* `{asks.get('action', '')}`"
            + (f" — {asks['why']}" if asks.get("why") else "")
            + "\n_It waits in Needs you until that is done"
            + (" — the board has a Release button for it" if asks.get("release") else "")
            + "._")


#: A step that asks you to let the work *land*: "Approve landing ...",
#: "Allow the merge of ...". An approving verb, then the landing within three
#: words of it -- so "approve deploying the Edge Function after landing" and
#: "after this lands, run X", which are steps *after* a landing, are not.
_LANDING_ASK = re.compile(
    r"\s*(?:please\s+)?(?:review\s+and\s+)?(?:approve|allow|authori[sz]e|okay|ok|sign\s+off\s+on)\b:?"
    r"(?:\s+(?!after\b|once\b|when\b)\S+){0,3}?\s+(?:landing|land|lands|merge|merging)\b",
    re.I)

#: "it lands only with the owner's approval": a landing gated on your word,
#: said in the step's reason or in the task's goal.
_LANDS_ON_APPROVAL = re.compile(
    r"\b(?:land|lands|landing|landed|merge|merges|merged|merging)\b"
    r"(?:\s+(?:it|this|only|be))*\s+"
    r"(?:with|after|on|once|without|until|unless)\s+"
    r"(?:(?:the\s+)?(?:owner|user)(?:['\u2019]s|s['\u2019]|s)?|your|you)\s+"
    r"(?:explicit\s+)?(?:approv\w*|go-ahead|say-so|sign-off|OK)", re.I)


def landing_ask(asks: dict | None) -> bool:
    """Whether a run's needs_user step is "approve this landing".

    Not a release (`release` set), and asking for the landing itself rather
    than for something to do after it. Such a step is a precondition of the
    merge, so a review passing must not land the work in the meantime:
    tsk_eee9de228f, live order-placement code, landed at 15:06:18 and asked
    for approval to land at 15:06:19.
    """
    asks = asks or {}
    if not asks or asks.get("release"):
        return False
    return bool(_LANDING_ASK.match(asks.get("action") or "")
                or _LANDS_ON_APPROVAL.search(asks.get("why") or ""))


def awaits_owner(task: dict) -> str:
    """Why a task's branch lands only on your word, or "" if it may auto-merge.

    Its run handed you "approve the landing" as its step, or its goal said
    the work lands only with the owner's approval. Either way auto-merge,
    which is the project speaking on your behalf, has nothing to say here.
    """
    task = task or {}
    asks = task.get("needs_user")
    if landing_ask(asks):
        return f"its run asked you to approve the landing ({asks.get('action', '')[:120]})"
    if _LANDS_ON_APPROVAL.search(task.get("goal") or ""):
        return "its goal says it lands only with the owner's approval"
    return ""


def release_is_for(release: str, project: str | None) -> bool:
    """Whether a recorded `!release` argument string releases `project`.

    The string is model-written, and only a confirm dialog stands between it
    and a deploy: a run filed under one project may only hand you a release
    of that project. No project, no release -- there is nothing to check the
    slug against.
    """
    parts = (release or "").split()
    return bool(parts and project) and parts[0].lower() == str(project).lower()


def parse_needs_user(text: str, project: str | None = None) -> dict | None:
    """The step a run handed to you, or None if it handed you nothing.

    Read the way parse_verdict reads a verdict, but failing closed the other
    way: what is at stake here is a task closing as done, which is the
    behaviour before this existed, so anything unreadable -- no block, bad
    json, a block about something else, an empty or non-string action -- is
    None and the task ends as it always did. Only the reply's last fenced
    block counts: one quoted earlier is an example, not a request.

    Returns {"action", "why", "release"}. `release` is the argument string
    for `!release` when the action is exactly one release command the board
    can offer as a button, else "" -- including for a release of some other
    project than the task's own (release_is_for), which stays text to copy.
    """
    blocks = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text or "", re.S)
    if not blocks:                       # tolerate a bare object
        m = re.search(r"\{[^{}]*\"needs_user\"\s*:[^{}]*\}", text or "", re.S)
        blocks = [m.group(0)] if m else []
    if not blocks:
        return None
    try:
        v = json.loads(blocks[-1])
    except json.JSONDecodeError:
        log.warning("a needs_user block that is not json; ignoring it")
        return None
    action = v.get("needs_user") if isinstance(v, dict) else None
    if not isinstance(action, str) or not action.strip():
        return None
    action = " ".join(action.split())[:MAX_NEEDS_USER]
    why = v.get("why")
    why = " ".join(why.split())[:MAX_NEEDS_USER] if isinstance(why, str) else ""
    m = _RELEASE.fullmatch(action.strip("`").strip())
    release = " ".join(g for g in m.groups() if g) if m else ""
    if release and not release_is_for(release, project):
        log.warning("a needs_user release of %r from a %r task; offering it as text only",
                    release.split()[0], project)
        release = ""
    return {"action": action, "why": why, "release": release}
