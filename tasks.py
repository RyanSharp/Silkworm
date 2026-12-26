"""Task records: the unit of managed work.

Silkworm is the source of truth for the state of a task, even when the item it
came from lives elsewhere (a GitHub issue); see DESIGN.md. This module owns the
record, the legal state transitions and the store. It deliberately knows nothing
about executing anything -- wiring that up is a separate step, so this can land
without touching a running bot.

Fields are declared here the way session fields are declared in schema.py: with
a default and a meaning, so a reader never has to guess whether a missing value
means "old record" or "nothing happened".
"""

import copy
import logging
import re
import threading
import time
import uuid
from pathlib import Path

import deps
import jsonstore
import roles

log = logging.getLogger("silkworm.tasks")

VERSION = 1

# --- lifecycle ----------------------------------------------------------------

PROPOSED = "proposed"                    # auto-ingested; needs triage
QUEUED = "queued"
RUNNING = "running"
AWAITING_APPROVAL = "awaiting_approval"
NEEDS_INPUT = "needs_input"
BLOCKED = "blocked"                      # waiting on another task
DONE = "done"
FAILED = "failed"
CANCELLED = "cancelled"

STATES = (PROPOSED, QUEUED, RUNNING, AWAITING_APPROVAL, NEEDS_INPUT,
          BLOCKED, DONE, FAILED, CANCELLED)

#: The only states that put a task in front of the user. Everything else is the
#: system's business; see the "what needs me?" rule in DESIGN.md.
NEEDS_ATTENTION = (PROPOSED, AWAITING_APPROVAL, NEEDS_INPUT, FAILED)

TERMINAL = (DONE, CANCELLED)

#: Who may be executing a task. `inline` means a live handler already owns it;
#: `queue` means the runner may claim it. Checked like STATES, and for the same
#: reason: this field decides whether anything ever picks the task up. A value
#: nothing recognises is claimed by the runner (which wants "queue") and owned
#: by no live handler either, so the task simply sits in `queued` for ever,
#: looking filed and never running.
DRIVERS = ("inline", "queue")

#: The keys of `result` a compacted record keeps. Cost is the number the history
#: is read for ("what has this project cost me"), and `review` is the record
#: that the work was checked -- the dashboard shows it on every row, finished
#: ones included, and it is bounded at a 300-char summary and 20 findings by
#: roles.parse_verdict. `landed` is the commit the work reached the base branch
#: as (db2a533); it is forty bytes, it is written nowhere else, and without it a
#: task that landed is indistinguishable from one whose branch was discarded --
#: the same mistake as losing the verdict. `landing` is the same argument for
#: the case that did *not* land -- the stage the merge refused at and why. It is
#: what stops a finished task with unmerged commits reading as plainly done, so
#: throwing it away at fourteen days would only defer that silence rather than
#: end it, and a refusal is worth keeping more than a success is. The reply text
#: is the bulk, and once the work has landed nobody opens that again. The cost_*
#: keys are the figure's provenance (turncost.py): when each run's money went,
#: the session total it was differenced from, and the original a correction
#: replaced -- dropping those would lose exactly what "nothing is lost" kept.
#: `decided_by` and `decided_ts` say a person decided it, and by which message
#: (record_decision): two short strings, and the only record of who.
#: `decided_via` says where that message came from (Slack or the dashboard).
#: `decided_lift`: how that message lifted trader-config or publish for it --
#: the plan id and entry it said yes to, or that it named the task.
RESULT_KEEPS = ("cost", "review", "landed", "landing",
                "cost_runs", "cost_reported_total", "cost_uncorrected",
                "cost_runs_uncorrected", "decided_by", "decided_ts", "decided_via",
                "decided_lift")

#: States a blocker never comes back from on its own. A task waiting on one of
#: these will never be released by it, so the store releases it instead; see
#: TaskStore._release_waiters. `done` belongs here: a reviewer that finishes
#: normally moves its parent on before finishing, so a parent still `blocked`
#: on a finished task was missed, not waiting.
ENDED = TERMINAL + (FAILED,)

#: state -> states it may move to. Anything absent is rejected, so an executor
#: bug shows up as a refused transition rather than a task in a nonsense state.
TRANSITIONS: dict[str, tuple] = {
    PROPOSED:          (QUEUED, CANCELLED),
    QUEUED:            (RUNNING, BLOCKED, CANCELLED),
    # QUEUED because work can be sent back to be redone: it ran, failed the
    # project's own tests, and goes round again with the failure attached.
    # Without it the send-back is refused and swallowed, and the task sits in
    #  for ever -- which is exactly what happened the first time.
    RUNNING:           (DONE, FAILED, AWAITING_APPROVAL, NEEDS_INPUT, BLOCKED,
                        CANCELLED, QUEUED),
    # DONE: you looked and it's fine. QUEUED: send it back to be reworked.
    # Without those two, a task could enter this state and have no way out.
    # NEEDS_INPUT: approved, but the run handed you a step still to take.
    AWAITING_APPROVAL: (RUNNING, QUEUED, DONE, CANCELLED, FAILED, NEEDS_INPUT),
    # DONE: the step a run handed you (`needs_user`) has been taken -- the
    # release its button started went out, or you said you did it.
    NEEDS_INPUT:       (RUNNING, QUEUED, CANCELLED, FAILED, DONE),
    # DONE/AWAITING_APPROVAL: a task blocked on its review is resolved by the
    # reviewer's verdict, not by going round the queue again. NEEDS_INPUT is
    # a passing verdict on work that still ends with a step only you can take.
    BLOCKED:           (QUEUED, DONE, AWAITING_APPROVAL, CANCELLED, FAILED,
                        NEEDS_INPUT),
    # DONE because recovery can arrive after the failure was recorded: a
    # restart marks an in-flight turn failed, and a later sweep finds the
    # child finished and delivers its reply. Refusing that leaves a false
    # failure on the board, which is the noise that stops it being trusted.
    FAILED:            (QUEUED, CANCELLED, DONE),   # retry, or a late rescue
    DONE:              (),
    CANCELLED:         (),
}


#: States a review is closed from when the task it reviews has ended: it has
#: not run, or ran and failed, and either way it is still on offer -- a failed
#: one as a Retry on the board, a queued or blocked one as a run the lane will
#: claim. Neither can review anything once its parent is closed. A running
#: review is left to finish; resolve_review copes with a closed parent.
CLOSABLE_REVIEW = (FAILED, QUEUED, BLOCKED)


def review_wait(review: dict, parent: dict | None, by_id: dict | None = None) -> str:
    """Why `review` has nobody waiting on it, or "" if its parent still is.

    The one rule for whether a review may be retried: bot.handle_tasks refuses
    on it, and home.py and the dashboard leave Retry off on it, so the button
    and the refusal cannot disagree. Not a review, or not one of anything:
    "" -- the rule is about reviews only.

    Waiting means blocked on this review, or parked for approval with this as
    its latest review -- a review that cannot reach the branch releases its
    parent to awaiting_approval (refuse_review), and a retry that passes is
    what lands it from there. Anything else is a parent that has moved on: a
    retry would check out a branch nobody is waiting to hear about, and fail
    or report into a closed task. `by_id` (every task by id) finds a newer
    review of the same parent; without it that check is skipped.
    """
    if review.get("role") != "reviewer" or not review.get("parent"):
        return ""
    pid = review["parent"]
    if parent is None:
        return f"the task it reviews, {pid}, no longer exists"
    state = parent.get("state")
    if state == BLOCKED:
        if review.get("id") in (parent.get("blocked_on") or ()):
            return ""
        return f"{pid} is waiting on a different review, not this one"
    if state == AWAITING_APPROVAL:
        newer = [r.get("id") for r in (by_id or {}).values()
                 if r.get("role") == "reviewer" and r.get("parent") == pid
                 and r.get("id") != review.get("id")
                 and (r.get("created") or 0) > (review.get("created") or 0)]
        if newer:
            return f"{pid} has been reviewed again since ({newer[0]})"
        return ""
    return f"{pid} is {state}, not waiting on this review"


def no_retry(task: dict, by_id: dict) -> str:
    """Why a board should not offer Retry on `task`, or "". Only a failed
    review is asked: Retry is offered on failed tasks, and review_wait is the
    rule the route refuses on."""
    if task.get("state") != FAILED or task.get("role") != "reviewer":
        return ""
    return review_wait(task, by_id.get(task.get("parent") or ""), by_id)


def mark_no_retry(items: list) -> list:
    """`items` (whole task dicts, each with its id) with `no_retry` set on
    each, judged against the rest of them."""
    by_id = {t.get("id"): t for t in items}
    return [dict(t, no_retry=no_retry(t, by_id)) for t in items]


class InvalidTransition(Exception):
    pass


class NotEditable(Exception):
    """An edit or a reorder refused because of where the task is."""


#: Why a person's send-back is refused while the task runs. `running` may move
#: to `queued` -- the runner sends its own work back when the tests fail -- so
#: the lifecycle alone let the dashboard requeue tsk_3172171f8b a minute after
#: the runner claimed it, and the run in flight never saw the notes.
RUNNING_REFUSAL = "it is running; send it back when it finishes, or cancel it"

#: The same, for a person's other moves (accept, retry, approve).
RUNNING_BUSY = "it is running; wait for it to finish, or cancel it"

#: How a step handed to you is said in the event that parks the task, so the
#: digest can tell it from a task held for a reason of the system's own.
NEEDS_USER_PREFIX = "yours to do: "


#: The front of a title or goal that `silkworm task` filed with the caller's
#: "--by <name>" still on it (see TaskStore.strip_leaked_flags): at the very
#: start, after a review's "Review: " or "Goal that was given:\n", inside a
#: follow-up's "A review of tsk_… (", or both (a review of a follow-up). One
#: filing (tsk_57bb9d4968) also carried "--notes " straight after it, its
#: note's words run into the goal. Group 1 is what stays.
_LEAKED_BY = re.compile(r"^((?:Review: |Goal that was given:\n)?"
                        r"(?:A review of tsk_[0-9a-f]+ \()?)--by \S+ (?:--notes )?")


#: Where a task's goal, project and role can still change: it has not run.
EDITABLE = (PROPOSED, QUEUED)


def not_editable(state: str) -> str:
    """Why a task in `state` cannot be edited, or "" if it can."""
    if state in EDITABLE:
        return ""
    return (f"it is {state}; only proposed or queued work can be edited"
            + ("" if state in TERMINAL else
               " -- for work that already ran, send it back with notes"))


def claim_order(rec: dict) -> tuple:
    """The queue's order: run-next pins first, then oldest first. One key
    for claim() and for the board, so the order shown is the order run."""
    return (-(rec.get("priority") or 0), rec.get("created") or 0)


#: The `source` handle_defer stamps on a scheduled wake-up when it creates it.
#: What the wake lane claims by: not role (a wake-up is an ordinary assistant
#: turn) and not title (the model writes that), but the field set at defer time.
WAKE_SOURCE = "defer"

#: How long a due wake-up may sit unclaimed before it is reported late. The
#: scheduler requeues on a ten-second beat and the wake lane polls on the same
#: one, so anything past this is waiting on something it should not be.
LATE_WAKE_S = 120


def is_wakeup(rec: dict) -> bool:
    """Whether a task is a scheduled wake-up (see defer.py)."""
    return (rec or {}).get("source") == WAKE_SOURCE


#: Sources a conversation turn is filed under: a Slack message ("slack"), a
#: message typed into the dashboard's chat ("ui", see TURN_NEEDS_REF), and a
#: scheduled wake-up or the operator's daily sweep (WAKE_SOURCE).
TURN_SOURCES = ("slack", "ui", WAKE_SOURCE)

#: Sources that are a turn only when they name the message they answer. Work
#: filed from the dashboard's task form was stamped "ui" before it was
#: "dashboard", and never carried a message ts; every chat message does
#: (handle_prompt files it with source_ref=msg_ts).
TURN_NEEDS_REF = ("ui",)

#: Roles that are scoped work whatever started them: never a conversation turn.
WORK_ROLES = ("implementor", "reviewer", roles.RESEARCHER, "ideator")

#: The states a conversation turn is still shown on the board in: it is
#: waiting on you (a needs_user step, or a turn that failed).
TURN_NEEDS_YOU = (NEEDS_INPUT, FAILED)


def quick_lane(rec: dict) -> bool:
    """What the wake lane claims: a scheduled wake-up, and a conversation turn
    the usage limit cut off coming back for its retry. You are waiting on
    either; in the task lane a resumed reply waited out every implementor
    queued ahead of it -- two hours, on 2026-12-04, past the reset."""
    rec = rec or {}
    return is_wakeup(rec) or bool(rec.get("limit_wait") and is_turn(rec))


def is_turn(rec: dict) -> bool:
    """Whether a task is a conversation turn rather than a piece of work.

    Every message a thread takes is recorded as a task -- restart recovery,
    cost and the turn lock all need it -- but it is the conversation, not
    work on the board. The one place that says which is which; the board,
    the overview, the Slack board, the digest and `silkworm tasks` all ask it.

    Read from `source`, `source_ref` and `role`, never the title (the model
    writes that) and never `driver`: a turn orphaned by a restart is handed
    to the queue runner (close_out_orphans) and stays a turn.
    """
    rec = rec or {}
    if (rec.get("role") or "") in WORK_ROLES:
        return False
    source = rec.get("source") or ""
    if source not in TURN_SOURCES:
        return False
    return source not in TURN_NEEDS_REF or bool(rec.get("source_ref"))


def on_board(rec: dict, turns: bool = False) -> bool:
    """Whether a task is listed and counted: all work, and a conversation turn
    only when `turns` is asked for or it is waiting on you."""
    return turns or not is_turn(rec) or (rec or {}).get("state") in TURN_NEEDS_YOU


def wake_overdue(rec: dict, now: float) -> float | None:
    """Seconds a wake-up has been due without being claimed, or None.

    Due is either still `blocked` past its retry time (the scheduler has not
    requeued it yet) or `queued` (requeued, and no worker has taken it). For
    the queued case the retry time is already spent -- leaving `blocked` clears
    it -- so the moment it was queued is read from its events.
    """
    if not is_wakeup(rec):
        return None
    state = rec.get("state")
    if state == BLOCKED:
        at = rec.get("retry_at")
        return max(0.0, now - at) if at and at <= now else None
    if state == QUEUED:
        at = next((e.get("at") for e in reversed(rec.get("events") or [])
                   if e.get("kind") == QUEUED and e.get("at")), None)
        at = at or rec.get("updated") or rec.get("created") or now
        return max(0.0, now - at)
    return None


# --- record -------------------------------------------------------------------

FIELDS: dict[str, tuple] = {
    "id":          (None,  "tsk_… identifier"),
    # Who is responsible for running this. "inline" means a live handler (a
    # Slack turn) already owns it and the queue runner must keep its hands off;
    # "queue" means nobody is driving it and the runner may claim it. Defaults
    # to inline so a task never starts executing merely by existing.
    "driver":      ("inline", "inline | queue — who executes this"),
    # Whether this work belongs in its own checkout. Decided when the record is
    # made, and deliberately *not* derived from `driver`: a restart hands an
    # orphaned conversational turn to the runner (close_out_orphans), and if
    # isolation followed the driver, "fix what I'm working on" would come back
    # in a worktree where your uncommitted edits do not exist.
    "isolate":     (False, "run in its own checkout, away from your working tree"),
    "v":           (0,     "schema version of this record"),
    "title":       ("",    "short human label"),
    "goal":        ("",    "what the task should achieve; the prompt"),
    "state":       (QUEUED, "lifecycle state; see STATES"),
    "role":        ("assistant", "role template this runs as"),
    "source":      ("ui",  "where it came from: ui | dashboard | slack | github | email | …"),
    # What body of work this belongs to. Distinct from scope: scope is where it
    # may act, project is what it is part of. Plenty of projects have no repo.
    "project":     ("",    "project slug, or empty for unfiled"),
    "source_ref":  ("",    "identifier in the originating system, if any"),
    # The role of the run that filed it, "" for a person. What lets the
    # operator dismiss a proposal of its own and nobody else's
    # (operator_role.tasks_guard): `source` says what the work is, not who.
    "filed_by":    ("",    "role of the run that filed it; empty for a person"),
    # Each outside report of the same thing, the first included: a social bug
    # comment (pubinbound.file_bug) counted on the task it repeats rather than
    # filed again. Their words with personal details removed, and a link.
    "reports":     (list,  "[{ref, at, text, url}] outside reports of this (social bug comments)"),
    "scope":       (dict,  "{repo, cwd, branch, worktree, paths} — where it may act"),
    "thread":      ("",    "Slack thread key for narration, if any"),
    "session_id":  (None,  "Claude Code session executing it"),
    # Written the moment a queued turn's session exists (on_init) and cleared
    # when the turn ends, so one still here after a restart is a turn that was
    # killed part-way -- and names the session to resume rather than redo.
    "checkpoint":  (None,  "{session_id, at} of the turn in flight, if any"),
    # Set when a turn died after the CLI had already written its prompt into
    # the session (delivery.py): the prompt is there, unanswered, and the next
    # request on that session carries it. A retry must not send it again.
    "delivered":   (None,  "{session_id, uuid, at}: the session already holds this prompt"),
    # Where a parked turn's failure shows in Slack -- the owner's message and
    # the progress line with the error -- so both can be put right once a later
    # turn answers it (bot.settle_marks).
    "slack_marks": (None,  "{channel, msg, progress: [ts]}: a parked turn's failure in Slack"),
    # The turn whose request carried this one's delivered prompt -- the one
    # that answered it -- or "a later turn" when only the transcript says so.
    "carried_into": ("",   "task id of the turn that answered this one's prompt, or \"a later turn\""),
    # A message sent while a turn ran in its thread (bot.inject_into_turn):
    # written into that turn, or -- when it could not be -- why not, which the
    # dashboard shows beside it instead of a bare "queued".
    "injected":     (None, "{into, session_id, at, prompt}: written into the turn running then"),
    "not_injected": (None, "{why, at}: why it was not sent into the turn running then"),
    "absorbed":     (list, "[{task, at}] messages this turn took while it ran"),
    # Parked because the Claude usage limit (5-hour or weekly) cut its turn
    # off: when it comes back, and whether that is the reset the CLI stated
    # (`known`) or only the next probe. Kept through the retry, so the
    # dashboard says "waiting", then "resuming", and the resume is announced.
    "limit_wait":   (None, "{until, known, since}: parked on the usage limit until then"),
    "parent":      (None,  "task that spawned this one"),
    "root":        (None,  "top-level task this belongs to"),
    "blocked_on":  (list,  "task ids that must finish first"),
    # Not blocked_on: that one is the review gate, and a blocker ending moves
    # the waiter to awaiting_approval. These are tasks whose *code* this one
    # needs; it stays queued, unclaimed, until each has landed (deps.py), and
    # then starts from the base with that code already on it.
    "waits_for":   (list,  "task ids whose work must land before this one starts"),
    "result":      (None,  "{text, artifacts, cost} once finished"),
    # What the task left behind in git. The worktree is released when the turn
    # ends and took the only trace of it with it -- the branch outlives the
    # checkout, but nothing except one line in a Slack reply ever said so, and
    # eight finished tasks went unmerged without the board knowing. Note this
    # `branch` is the task's own; `scope["branch"]` is the base it builds on.
    # Merge state is deliberately not stored: you can land a branch by hand,
    # and a stale flag is worse than asking git. See branches.py.
    "branch":      ("",    "branch this task's commits are on, if it made any"),
    "base":        ("",    "the base it was cut from, as resolved at the time"),
    "commits":     (0,     "commits it made, counted as its checkout closed"),
    "events":      (list,  "state changes and notable occurrences, capped at 50"),
    "attempts":    (0,     "how many times execution has been tried"),
    # Runs that died of something global (quota, overload) before doing any
    # work. Their `attempts` increment is refunded -- that counter decides
    # between "retry later" and "a person must look", and an outage that never
    # let the task start says nothing about the task -- and counted here
    # instead, so they are still bounded and still visible.
    "false_starts": (0,    "runs refunded because they never reached real work"),
    # Set once the record has been through compact_older_than: the work landed
    # long enough ago that the reply text and event log were dropped. The
    # record itself stays, so a missing result never has to be guessed at.
    "compacted":   (False, "bulky detail dropped; summary fields kept"),
    # Set when a turn died on something transient (quota, overload). The task
    # waits in `blocked` until this passes, rather than asking for help.
    "retry_at":    (None,  "unix time to requeue this automatically"),
    # How many times this chain of scheduled wake-ups has already fired.
    # Capped, so a model that keeps misjudging "is it done yet" cannot
    # poll at your expense forever.
    "defers":      (0,     "depth of the scheduled wake-up chain"),
    # Evidence from the project's own tests, kept so the record says whether
    # work was proven rather than merely believed.
    # Next steps a research task tried to file and was refused (the proposal
    # cap, or a duplicate), so the board can say so rather than drop them.
    # The ones that were filed are its children: `parent` names it.
    "next_steps_held": (list, "research next steps refused at filing, and why"),
    # Filed by the operator on your explicit request, in a turn you started in
    # its thread: past the open-proposal cap, maybe straight to the queue. Its
    # own field, as `result` is rewritten by every run.
    "requested_by_user": (None, "{by, ts, notes, at, open_proposals}: filed on your word, past the cap"),
    "verified":        (None,  "True/False from the test command, None = not run"),
    # Set while this task's tests fail only where its project's base fails
    # them too (basered.py): held rather than sent back, failed or refused,
    # and verified or landed again once the base passes. {kind: verify |
    # landing, sha, approved, at} or None.
    "held_base":       (None,  "held while the base fails the same tests: {kind, sha, approved, at}"),
    # Set while this task's landing waits on its project's own checkout,
    # which fails tests the identical tree passes elsewhere (basered.py,
    # checkout section). Landed again once the checkout passes.
    "held_checkout":   (None,  "landing held while the checkout fails tests its base passes: {sha, approved, at}"),
    # A landing refused only because the branch carries a task still queued,
    # running or under review: kept, approval and all, and tried again once
    # that task lands (bot.release_held_stacked). Not a failure.
    "held_stacked":    (None,  "landing held until a carried task lands: {on, approved, at}"),
    "verify_attempts": (0,     "times it was sent back for failing tests"),
    "commit_attempts": (0,     "times it was sent back for leaving its work uncommitted"),
    # Each once at most, and only on projects that take unsupervised work:
    # see bot.MAX_REVIEW_REWORKS. A person's Send back with findings counts too.
    "review_reworks":   (0,    "times it was sent back for a review's findings"),
    "conflict_reworks": (0,    "times it was sent back to catch up with a moved base"),
    # Kept apart from `result`, which each run's turn rewrites whole, so a
    # second flagged review can still show what the first one asked for.
    "reworked_findings": (list, "review findings it was already sent back for"),
    # Written by every run of a role that may ask (roles.asks_user), cleared
    # when it asks nothing, so a rerun never inherits the last run's request.
    # Its own field rather than inside `result`, which the reviewer's verdict
    # and compaction both rewrite. See roles.parse_needs_user.
    "needs_user":  (None,  "{action, why, release} a step the run left for you"),
    # The operator's suggestion for what you do with this item -- shown on its
    # card in the dashboard's Needs you inbox, beside the buttons, and nothing
    # more: it decides nothing, so the operator sets it without an approval
    # (`silkworm edit <id> --recommend <action> --why <text>`). Stamped with
    # the state it was written for: once the task moves on, it no longer
    # speaks to what the card shows (recommendation_for).
    "recommendation": (None, "{action, why, by, at, state} the operator's suggestion; decides nothing"),
    # Its Needs-you card in plain words (plain.py): {what, why, ignored,
    # steps, key, at}, written once by a cheap model when it turns up there,
    # and again only when `key` -- its kind and its words -- changes.
    "plain":       (None,  "{what, why, ignored, steps, key, at} the plain-English Needs-you card"),
    # The nightly review's lens (ideation.py): features, quality or
    # correctness, on the ideation task and on each proposal it filed, so the
    # acceptance rate per lens can be read off the board. "" for everything else.
    "lens":        ("",    "nightly review lens: features | quality | correctness, or empty"),
    # "Run next" from the dashboard. claim() takes the highest first and the
    # oldest among equals, so zero -- every task nobody pinned -- is the plain
    # oldest-first queue it always was. Spent by the claim it asked for: it
    # means "the next run", not "always jump the queue", so a task sent back
    # after running does not go round again ahead of everything.
    "priority":    (0,     "run-next order: higher is claimed first; 0 = oldest-first"),
    "created":     (0.0,   "unix time"),
    "updated":     (0.0,   "unix time of the last write"),
}


#: What a recommendation may suggest: the inbox's own buttons, by the
#: /tasks action each one sends ("rework" is Send back).
RECOMMEND_ACTIONS = ("accept", "dismiss", "approve", "land", "drop", "refile", "close",
                     "dig", "rework", "retry", "resolve", "release")

#: Room for one plain sentence on a card.
RECOMMEND_WHY_MAX = 300


def entered(rec: dict | None) -> float:
    """When the task last moved into the state it is in: its latest event of
    that kind (transition() writes one per move), else when it was made."""
    rec = rec or {}
    state = rec.get("state")
    for e in reversed(rec.get("events") or []):
        if (e or {}).get("kind") == state and (e or {}).get("at"):
            return float(e["at"])
    return float(rec.get("created") or 0)


def make_recommendation(action: str, why: str, by: str, state: str,
                        now: float | None = None, since: float = 0.0) -> tuple[dict | None, str]:
    """(record, "") for a recommendation, or (None, why not). `since` is when
    the task entered `state` (entered()): a recommendation is for that stay."""
    action = (action or "").strip().lower()
    if action not in RECOMMEND_ACTIONS:
        return None, (f"unknown recommendation {action!r}: one of "
                      + ", ".join(RECOMMEND_ACTIONS) + " (or clear)")
    why = " ".join(str(why or "").split())
    if not why:
        return None, "a recommendation needs --why: one line saying why"
    if len(why) > RECOMMEND_WHY_MAX:
        return None, f"--why is {len(why)} characters; keep it under {RECOMMEND_WHY_MAX}"
    return {"action": action, "why": why, "by": (by or "operator")[:60], "state": state,
            "since": since, "at": time.time() if now is None else now}, ""


def recommendation_for(rec: dict | None) -> dict | None:
    """The task's recommendation while it still speaks to its state, else None.

    Not the state alone: research dug deeper parks in needs_input again with
    new findings, and work sent back comes to awaiting_approval again -- the
    same state, a different thing to decide. So it holds for the stay in that
    state it was written during (`since`, entered()), and no later one."""
    r = (rec or {}).get("recommendation")
    if not isinstance(r, dict) or not r.get("action"):
        return None
    if r.get("state") and r.get("state") != (rec or {}).get("state"):
        return None
    if r.get("since") and abs(float(r["since"]) - entered(rec)) > 1e-6:
        return None
    return {"action": r["action"], "why": r.get("why") or "", "by": r.get("by") or ""}


def default(name: str):
    if name not in FIELDS:
        return None
    d = FIELDS[name][0]
    return d() if callable(d) else d


def new_id() -> str:
    return "tsk_" + uuid.uuid4().hex[:10]


def make(goal: str, **fields) -> dict:
    """Build a record with every field present, so readers never guess."""
    task = {name: default(name) for name in FIELDS}
    task.update(id=new_id(), v=VERSION, goal=goal,
                created=time.time(), updated=time.time())
    task.update({k: v for k, v in fields.items() if k in FIELDS})
    if not task.get("title"):
        task["title"] = (goal or "").strip().splitlines()[0][:60] if goal else "(untitled)"
    stray = [k for k in fields if k not in FIELDS]
    if stray:
        log.warning("ignoring undeclared task field(s): %s", ", ".join(stray))
    if task["state"] not in STATES:
        raise ValueError(f"unknown state {task['state']!r}")
    if task["driver"] not in DRIVERS:
        raise ValueError(f"unknown driver {task['driver']!r}")
    # The role decides what the task is allowed to do when it runs, so an
    # unrecognised one is refused here rather than persisted and discovered at
    # execution time. Validated in the same place as the state, and for the
    # same reason: a field that changes behaviour should never reach the store
    # holding a value nothing understands.
    if not task["role"]:
        task["role"] = default("role")
    if not roles.known(task["role"]):
        raise ValueError(f"unknown role {task['role']!r}")
    return task


#: What a turn killed by a restart is resumed with, in place of its goal. The
#: session already holds the goal and everything done towards it; restating the
#: goal reads as "start again", which is the cost this exists to avoid.
RESUME_PROMPT = (
    "Your previous turn on this task was interrupted (by a Silkworm restart "
    "or an outage) before it finished. Carry on from where you were. Check the actual state "
    "first (git status, git log, files you were editing) -- some of the work "
    "may already be done or committed -- then finish the task and report the "
    "outcome as you would have.")


#: Sources whose work is a conversation with you, or a continuation of one.
#: These run where you are working, never in a checkout of their own.
CONVERSATIONAL = ("slack", "defer")


def isolated(rec: dict) -> bool:
    """Whether this task runs in its own checkout rather than yours.

    Ask the record, never the driver. Who executes a task changes -- a Slack
    turn orphaned by a restart is handed to the queue runner so its message is
    not lost -- but what kind of work it is does not, and only that decides
    where it may run.
    """
    return bool(rec.get("isolate"))


def needs_user_detail(asks: dict) -> str:
    """The event detail a task parks with when its run handed you a step."""
    return f"{NEEDS_USER_PREFIX}{(asks or {}).get('action', '')}"[:200]


#: The event detail a completed research task parks with (see research.py).
FINDINGS_DETAIL = "findings to review: Close, Dig deeper, or Discuss"


#: A click on a wait in needs_input that has since been replaced by another
#: (parked_round): findings a Dig deeper produced after you looked.
STALE_ROUND = ("these are newer findings than the ones you were looking at "
               "(it was dug into and parked again since); nothing was done -- "
               "read them first")


def parked_round(rec: dict | None) -> str:
    """Which wait in `needs_input` this is: the time of its latest move there.

    The state alone cannot tell one wait from the next. A Dig deeper sends
    research back and it parks in needs_input again, so a Close drawn before
    the dig still saw "needs_input" -- and closed the new findings unread.
    Every move appends an event (transition), so the latest needs_input one is
    there for as long as the task waits; "" if there is none to read.
    """
    for ev in reversed((rec or {}).get("events") or []):
        if ev.get("kind") == NEEDS_INPUT:
            return f"{float(ev.get('at') or 0):.6f}"
    return ""


def ending(rec: dict | None) -> tuple[str, str]:
    """(state, detail) for a task whose work completed: `done`, or
    `needs_input` if its last run said the rest is yours (`needs_user`, see
    roles.parse_needs_user). A run that asked nothing ends as it always did.

    Research is the exception: its findings are the deliverable, and `done` is
    off the board, so a completed research run waits for you to decide on
    them. Asked of the role, which nothing rewrites, and never of a wake-up --
    a scheduled check is the conversation resuming, whatever filed it.
    """
    rec = rec or {}
    asks = rec.get("needs_user")
    if isinstance(asks, dict) and asks.get("action"):
        return NEEDS_INPUT, needs_user_detail(asks)
    if rec.get("role") == roles.RESEARCHER and rec.get("source") not in CONVERSATIONAL:
        return NEEDS_INPUT, FINDINGS_DETAIL
    return DONE, ""


def can(from_state: str, to_state: str) -> bool:
    return to_state in TRANSITIONS.get(from_state, ())


# --- store --------------------------------------------------------------------

class TaskStore:
    """tasks.json: id -> record. Same shape as SessionStore, on purpose."""

    def __init__(self, path: Path):
        self._path = path
        self._lock = threading.Lock()
        self._data: dict[str, dict] = {}
        #: Told of every move once it is saved: on_move(record, from_state,
        #: settled). push.Notifier.task_moved, in the bot. `settled` is False
        #: for a move that is not a real ending (see requeue_interrupted).
        #: Whatever it does or raises, the move has happened.
        self.on_move = None
        for tid, rec in (jsonstore.load(path, default={}) or {}).items():
            # Isolation used to be inferred from `driver`. Records written
            # before it became a field of its own keep the answer that rule
            # gave them -- read here, at load, before restart recovery
            # rewrites any driver it would have been inferred from.
            #
            # Except where that rule was the bug: a conversation, or a
            # conversation's scheduled wake-up, already handed to the
            # runner by an earlier restart reads as driver="queue" and
            # must not inherit an isolation it was never meant to have.
            # `source` says what the work is, and nothing rewrites it.
            rec.setdefault("isolate", rec.get("driver") == "queue"
                           and rec.get("source") not in CONVERSATIONAL)
            # Fill in anything a newer field list added, without clobbering.
            for name in FIELDS:
                rec.setdefault(name, default(name))
            self._data[tid] = rec

    def _save(self) -> None:
        jsonstore.save(self._path, self._data)

    def _save_or_restore(self, tid: str, prior: dict) -> None:
        """Save, or put `prior` (a deep copy taken before the edit) back.

        Held under the lock. The caller is told the write failed, so the edit
        must not survive in memory: left there, it would steer the runner and
        be written to disk by the next unrelated save, as if it had worked.
        """
        try:
            self._save()
        except BaseException:
            self._data[tid] = prior
            raise

    def _retry_refusal(self, rec: dict) -> str:
        """Caller holds the lock."""
        if rec.get("role") != "reviewer":
            return ""
        return review_wait(rec, self._data.get(rec.get("parent") or ""), self._data)

    def _close_reviews(self, parent_id: str, parent_state: str) -> list[str]:
        """Cancel the reviews of a task that has ended and that will never run
        or be retried to any purpose. Returns their ids.

        Each is its own transition -- the lock and the save-or-restore that
        every move takes, and the on_move hook the board redraws on. Nothing
        raised reaches the caller, whose move has already happened: a review
        left open here is found by close_orphaned_reviews on the next start.
        """
        with self._lock:
            ids = [(tid, r.get("state")) for tid, r in self._data.items()
                   if r.get("role") == "reviewer" and r.get("parent") == parent_id
                   and r.get("state") in CLOSABLE_REVIEW]
        closed = []
        for tid, seen in ids:
            try:
                # Held to the state it was listed in: a review the runner claims
                # in between is running, and cancelling that would label it
                # cancelled while its agent carried on (bot.handle_tasks stops
                # a running task before cancelling it; this cannot).
                self.transition(tid, CANCELLED,
                                f"the task it reviews, {parent_id}, is {parent_state}",
                                expect=seen)
                closed.append(tid)
            except InvalidTransition:
                pass                          # moved on since; not ours to close
            except Exception:
                log.exception("could not close review %s of %s", tid, parent_id)
        if closed:
            log.info("closed review(s) %s: %s is %s", ", ".join(closed),
                     parent_id, parent_state)
        return closed

    def close_orphaned_reviews(self) -> list[str]:
        """Close reviews already left open by a parent that ended.

        _close_reviews fires as a parent ends, which does nothing for one that
        ended before the rule existed, or across a crash in between: such a
        review sat failed -- in Needs you, offering Retry -- for three weeks
        after its parent was cancelled. Nor for a review filed in the moment
        after its parent ended (resolve_review creates it, then blocks the
        parent on it). Run at startup and on the scheduler's beat.
        """
        with self._lock:
            ended = {r.get("parent"): (self._data.get(r.get("parent")) or {}).get("state")
                     for r in self._data.values()
                     if r.get("role") == "reviewer" and r.get("parent")
                     and r.get("state") in CLOSABLE_REVIEW
                     and (self._data.get(r.get("parent")) or {}).get("state") in TERMINAL}
        closed = []
        for pid, state in ended.items():
            closed += self._close_reviews(pid, state)
        if closed:
            log.warning("closed %d review(s) whose task had already ended: %s",
                        len(closed), ", ".join(closed))
        return closed

    def create(self, goal: str, **fields) -> dict:
        task = make(goal, **fields)
        with self._lock:
            prior = self._data.get(task["id"])
            self._data[task["id"]] = task
            try:
                self._save()
            except BaseException:
                # The caller is told it failed, so it must not half-exist: left
                # in memory it would be claimed by the queue runner and written
                # to disk by the next unrelated save. rework_finished renames
                # its branch back on this error -- a surviving task would then
                # run against a branch that is no longer there.
                if prior is None:
                    del self._data[task["id"]]
                else:
                    self._data[task["id"]] = prior
                raise
        log.info("task %s created in %s: %s", task["id"], task["state"], task["title"])
        return dict(task)

    def get(self, tid: str) -> dict | None:
        with self._lock:
            rec = self._data.get(tid)
            return dict(rec) if rec else None

    def update(self, tid: str, **fields) -> dict | None:
        stray = [f for f in fields if f not in FIELDS]
        if stray:
            log.warning("writing undeclared field(s) %s on %s", ", ".join(stray), tid)
        if "state" in fields:
            raise ValueError("use transition() to change state")
        with self._lock:
            rec = self._data.get(tid)
            if rec is None:
                return None
            prior = copy.deepcopy(rec)
            rec.update(fields)
            rec["updated"] = time.time()
            self._save_or_restore(tid, prior)
            return dict(rec)

    def set_plain(self, tid: str, card: dict | None) -> dict | None:
        """Store a task's plain-English card (plain.py). `updated` is left
        alone, as file_under leaves it: writing a card is not something
        happening to the task, and stamping it would keep finished work
        looking fresh to compaction."""
        with self._lock:
            rec = self._data.get(tid)
            if rec is None:
                return None
            prior = copy.deepcopy(rec)
            rec["plain"] = card
            self._save_or_restore(tid, prior)
            return dict(rec)

    def transition(self, tid: str, to_state: str, detail: str = "",
                   _release: bool = True, _seen: set | None = None,
                   _unblock: tuple = (), refuse_running: str = "",
                   fields: dict | None = None, expect: str = "",
                   expect_round: str = "", refuse_unwaited: bool = False) -> dict:
        """Move a task's state, refusing anything the lifecycle disallows.

        Ending a task also releases whatever was waiting on it. That happens
        here, not in the executor, because a blocker can end in half a dozen
        places -- an error, a stop, a dismissal from the dashboard -- and only
        one of them ever remembered to look. `_release=False` is for the one
        case where the ending is not real: a task marked failed by a restart
        and requeued in the same breath has not lost anybody their blocker.

        `refuse_running` is for moves a person makes: if the task is running
        it raises NotEditable with that text, under the same lock the runner's
        claim takes, so there is no window between asking and moving. `fields`
        are written in the same save as the move, and only if it happens;
        with them a move to the state it is already in is refused rather than
        treated as idempotent, since it would drop them unsaid. `expect`
        refuses the move (InvalidTransition) unless the task is in that state
        when the lock is held -- for an action decided on what it was a moment
        ago, which may since have moved on to somewhere the move is also legal.
        `expect_round` goes further for a task back where it was seen: refused
        unless it is still the same wait (parked_round) -- a click on findings
        drawn before a Dig deeper must not close the next round's.
        `refuse_unwaited` is for Retry: a review nobody waits on any more
        (review_wait) raises NotEditable, under the lock, rather than going
        back in the queue.

        Ending a task closes its reviews that have not run or have failed
        (_close_reviews): with nothing to review, they are not work left.
        """
        if to_state not in STATES:
            raise ValueError(f"unknown state {to_state!r}")
        with self._lock:
            rec = self._data.get(tid)
            if rec is None:
                raise KeyError(tid)
            current = rec["state"]
            if refuse_running and current == RUNNING:
                raise NotEditable(refuse_running)
            if expect and current != expect:
                raise InvalidTransition(f"{tid}: {current} -> {to_state} "
                                        f"(only from {expect})")
            if expect_round and parked_round(rec) != expect_round:
                raise InvalidTransition(f"{tid}: {current} -> {to_state} "
                                        f"(it has parked again since)")
            if refuse_unwaited:
                why = self._retry_refusal(rec)
                if why:
                    raise NotEditable(f"not retried: {why}")
            if current == to_state and not fields:
                return dict(rec)                     # idempotent
            if not can(current, to_state):
                raise InvalidTransition(f"{tid}: {current} -> {to_state}")
            prior = copy.deepcopy(rec)
            if fields:
                stray = [f for f in fields if f not in FIELDS or f == "state"]
                if stray:
                    raise ValueError(f"cannot write {', '.join(stray)} with a move")
                rec.update(copy.deepcopy(fields))
            rec["state"] = to_state
            if current == QUEUED:
                # A run-next pin is for the queue it was set in; leaving the
                # queue any other way than a claim spends it too.
                rec["priority"] = 0
            if _unblock:
                # Forgetting an ended blocker happens in the same write as the
                # state change, never before it. Persisting the strip first and
                # then dying would leave a task `blocked` with an empty
                # `blocked_on` -- invisible to the board and to the audit that
                # exists to find it, which is the exact strand this prevents.
                rec["blocked_on"] = [b for b in (rec.get("blocked_on") or [])
                                     if b not in _unblock]
            rec["updated"] = time.time()
            # A retry time is a reason to be blocked, and leaving `blocked`
            # spends it. Kept, it outlived the wait it was set for: a task that
            # once hit a quota limit and later parked for its reviewer was
            # requeued within the minute, ran again, and closed with its review
            # and landing skipped.
            if current == BLOCKED:
                rec["retry_at"] = None
            # Waiting on the usage limit is one run's outcome: the run after
            # it ends some other way (done, failed, parked for its review),
            # and saying "waiting for the limit" then would be false. Kept
            # only when the move itself parks it on the limit again. Ended
            # straight from the wait (carried, cancelled), it waits for nothing.
            if ((current == RUNNING or to_state in ENDED)
                    and "limit_wait" not in (fields or {})):
                rec["limit_wait"] = None
            events = rec.setdefault("events", [])
            events.append({"at": time.time(), "kind": to_state, "detail": detail[:200]})
            del events[:-50]
            if to_state == RUNNING:
                rec["attempts"] = (rec.get("attempts") or 0) + 1
            self._save_or_restore(tid, prior)
            log.info("task %s %s -> %s%s", tid, current, to_state,
                     f" ({detail})" if detail else "")
            moved = dict(rec)
        hook = self.on_move
        if hook is not None:
            try:
                hook(dict(moved), current, _release)
            except Exception:
                log.exception("task %s: on_move failed (the move stands)", tid)
        if _release and to_state in ENDED:
            self._release_waiters(tid, to_state, detail, _seen or {tid})
        if to_state in TERMINAL:
            self._close_reviews(tid, to_state)
        return moved

    # --- nothing waits on a task that has stopped ----------------------------
    #
    # `blocked` is the one state that is neither running, finished, nor asking
    # for anything: it is not in NEEDS_ATTENTION, so a task sitting in it is
    # invisible. That is correct while its blocker is still going, and a trap
    # the moment the blocker stops. A reviewer that finishes normally moves its
    # parent on itself; one that errored, was stopped, or was dismissed used to
    # move nothing, and the implementor's finished work sat on a branch that
    # nobody would ever be told about again. DESIGN.md says the board is the
    # source of truth for the state of work, and it cannot be if work can fall
    # off it.

    def _ended(self, tid: str) -> bool:
        """Whether a blocker (held under the lock) will never resolve anything."""
        rec = self._data.get(tid)
        return rec is None or rec.get("state") in ENDED

    def _plan_release(self, blocker_id: str, ended_state: str | None,
                      detail: str) -> list[tuple[str, str | None, str, tuple]]:
        """Say what should become of each task waiting on an ended blocker.

        Reads under the lock and writes nothing: the strip is handed to the
        caller so it can be made in the same write as the state change. An
        earlier version saved the strip here, which meant a crash in the gap
        left a task `blocked` with an empty `blocked_on` -- the one shape the
        audit below cannot find.
        """
        what = {DONE: "finished", FAILED: "failed",
                CANCELLED: "was cancelled"}.get(ended_state, "no longer exists")
        plan = []
        with self._lock:
            blocker = self._data.get(blocker_id) or {}
            label = "review" if blocker.get("role") == "reviewer" else "blocker"
            for wid, rec in self._data.items():
                waiting = rec.get("blocked_on") or []
                if blocker_id not in waiting or rec.get("state") != BLOCKED:
                    # A waiter that has already moved on keeps its blocked_on:
                    # that is what stops a reviewed task being reviewed twice.
                    continue
                # Every blocker that has ended goes, not only the one that just
                # did. A leftover id makes a later rerun skip both verification
                # and the review gate, which is the hazard blocked_on guards.
                dead = tuple(b for b in waiting if self._ended(b))
                if len(dead) < len(waiting):
                    plan.append((wid, None, "", dead))   # still waiting on something live
                    continue
                why = f"{label} {blocker_id} {what}"
                if detail:
                    why += f": {detail}"
                # Work that exists is work someone should look at. A task with
                # nothing to show has not earned an approval prompt, and saying
                # so on the board beats silence.
                plan.append((wid, AWAITING_APPROVAL if rec.get("result") else FAILED,
                             why, dead))
        return plan

    def _drop_blockers(self, tid: str, dead: tuple) -> None:
        """Forget ended blockers for a task that is still waiting on others."""
        if not dead:
            return
        with self._lock:
            rec = self._data.get(tid)
            if rec is None:
                return
            rest = [b for b in (rec.get("blocked_on") or []) if b not in dead]
            if rest != (rec.get("blocked_on") or []):
                prior = copy.deepcopy(rec)
                rec["blocked_on"] = rest
                self._save_or_restore(tid, prior)

    def _release_waiters(self, blocker_id: str, ended_state: str | None,
                         detail: str, seen: set) -> list[str]:
        """Move every task stranded by `blocker_id` ending. Returns their ids.

        Nothing raised here may reach the caller: this is bookkeeping around
        somebody else's transition, which has already happened, and turning it
        into an error would report a state change that did occur as a failure.
        A release that does not happen leaves the waiter exactly as it was, so
        the audit finds it on the next beat.
        """
        freed = []
        for wid, to_state, why, dead in self._plan_release(blocker_id, ended_state, detail):
            if to_state is None:
                try:
                    self._drop_blockers(wid, dead)
                except Exception:
                    log.exception("could not drop ended blockers from %s", wid)
                continue
            if wid in seen:
                continue                        # a cycle, or already handled
            seen.add(wid)
            try:
                self.transition(wid, to_state, why[:200], _seen=seen, _unblock=dead)
                freed.append(wid)
                log.warning("task %s released from %s: %s", wid, blocker_id, why)
            except Exception:
                log.exception("could not release %s waiting on %s", wid, blocker_id)
        return freed

    def release_stranded(self) -> list[str]:
        """Free tasks already waiting on a blocker that has ended.

        The release above only fires as a blocker ends, which does nothing for
        a task stranded before the rule existed, or by a crash in between. Run
        at startup and on the scheduler's beat so `blocked` always means
        "waiting on something that is still going".
        """
        with self._lock:
            ended: dict[str, str | None] = {}
            for rec in self._data.values():
                if rec.get("state") != BLOCKED:
                    continue
                for b in rec.get("blocked_on") or []:
                    if self._ended(b):
                        ended[b] = (self._data.get(b) or {}).get("state")
        freed = []
        for bid, state in ended.items():
            freed += self._release_waiters(
                bid, state, "found by the stranded-task audit", set())
        if freed:
            log.warning("released %d task(s) stranded on an ended blocker: %s",
                        len(freed), ", ".join(freed))
        return freed

    def all(self) -> dict[str, dict]:
        with self._lock:
            return {k: dict(v) for k, v in self._data.items()}

    def by_state(self, *states: str) -> list[dict]:
        with self._lock:
            out = [dict(v) for v in self._data.values() if v.get("state") in states]
        return sorted(out, key=lambda t: t.get("created", 0))

    def file_under(self, mapping: dict) -> list[str]:
        """File tasks under projects: {task id: slug}. Returns the ids filed.

        Only a task with no project is touched, so it is idempotent and never
        moves work from one project to another. One save for the whole batch
        -- tasks.json is rewritten whole on every save -- and `updated` is
        left alone: filing is not something happening to the task, and
        stamping it would make weeks-old work look fresh to compaction.
        """
        with self._lock:
            prior = {}
            for tid, slug in mapping.items():
                rec = self._data.get(tid)
                if rec is None or not slug or rec.get("project"):
                    continue
                prior[tid] = copy.deepcopy(rec)
                rec["project"] = slug
            if prior:
                try:
                    self._save()
                except BaseException:
                    self._data.update(prior)
                    raise
            return list(prior)

    def by_project(self, slug: str) -> list[dict]:
        with self._lock:
            out = [dict(v) for v in self._data.values() if (v.get("project") or "") == slug]
        return sorted(out, key=lambda t: -t.get("created", 0))

    def by_thread(self, key: str) -> list[dict]:
        """A thread's tasks, oldest first: what the dashboard's open thread
        polls for, so one scan under the lock rather than a copy of them all."""
        if not key:
            return []
        with self._lock:
            out = [dict(v) for v in self._data.values() if v.get("thread") == key]
        return sorted(out, key=lambda t: t.get("created", 0))

    def needs_attention(self) -> list[dict]:
        """The default view: only what the user has to act on."""
        return self.by_state(*NEEDS_ATTENTION)

    def next_queued(self) -> dict | None:
        pending = sorted(self.by_state(QUEUED), key=claim_order)
        return pending[0] if pending else None

    def run_next(self, tid: str, on: bool = True, by: str = "") -> dict:
        """Pin a queued task to be claimed before the rest, or unpin it.

        Pinned above every task already pinned, so the one you asked for most
        recently is the one that runs next. Queued tasks only: a proposal is
        not in the queue until you accept it, and anything else is already
        running or finished. Reviews are refused because they have a lane of
        their own, which this must not reorder. Raises NotEditable.
        """
        with self._lock:
            rec = self._data.get(tid)
            if rec is None:
                raise KeyError(tid)
            if rec.get("state") != QUEUED:
                raise NotEditable(f"only a queued task can be run next; "
                                  f"this one is {rec.get('state')}")
            if rec.get("role") == "reviewer":
                raise NotEditable("reviews run in their own lane, in their own order")
            top = max((r.get("priority") or 0 for r in self._data.values()
                       if r.get("state") == QUEUED and r is not rec), default=0)
            prior = copy.deepcopy(rec)
            rec["priority"] = top + 1 if on else 0
            rec["updated"] = time.time()
            events = rec.setdefault("events", [])
            events.append({"at": time.time(), "kind": "priority",
                           "detail": (f"{'run next' if on else 'back in turn'}"
                                      f"{f' via {by}' if by else ''}")[:200]})
            del events[:-50]
            self._save_or_restore(tid, prior)
            return dict(rec)

    def link_fix(self, tid: str, parent: str, detail: str) -> dict | None:
        """Put queued task `tid` under `parent` (a failing base's item), with
        an event saying so, in one save under the store's lock -- so a claim
        between a caller's read and this write cannot be lost or relinked.
        Its `root`, if it has one, stays. Raises ValueError if it is no longer
        queued or already has a parent; None if there is no such task."""
        with self._lock:
            rec = self._data.get(tid)
            if rec is None:
                return None
            if rec.get("state") != QUEUED:
                raise ValueError(f"it is {rec.get('state')}")
            if rec.get("parent") and rec.get("parent") != parent:
                raise ValueError(f"it is already under {rec['parent']}")
            prior = copy.deepcopy(rec)
            rec["parent"] = parent
            rec["root"] = rec.get("root") or parent
            rec["updated"] = time.time()
            events = rec.setdefault("events", [])
            events.append({"at": time.time(), "kind": "linked", "detail": detail})
            del events[:-50]
            self._save_or_restore(tid, prior)
            return copy.deepcopy(rec)

    def record_decision(self, tid: str, detail: str, decided_by: str, ts: str,
                        via: str = "", lift: dict | None = None) -> dict | None:
        """Note on a task that a person decided what was just done to it:
        an event naming their message, and `result.decided_by` / `decided_ts`
        (and `decided_via`, where the message came from: "Slack message <ts>"
        or "dashboard message <ts> (<login> on <device>)"), in one save --
        and `decided_lift` when that message lifted trader-config or publish
        for it (a plan entry, or naming it). None if there is no such task."""
        with self._lock:
            rec = self._data.get(tid)
            if rec is None:
                return None
            prior = copy.deepcopy(rec)
            rec["result"] = {**(rec.get("result") or {}),
                             "decided_by": decided_by, "decided_ts": ts,
                             **({"decided_via": via[:200]} if via else {}),
                             **({"decided_lift": {k: lift.get(k) for k in (
                                 "guard", "how", "plan_id", "entry", "ts", "via")
                                 if lift.get(k) not in (None, "")}} if lift else {})}
            if not lift:
                # A later decision's record is that decision's, not a stale lift.
                rec["result"].pop("decided_lift", None)
            rec["updated"] = time.time()
            events = rec.setdefault("events", [])
            events.append({"at": time.time(), "kind": "decided", "detail": detail[:200],
                           **({"via": via[:200]} if via else {})})
            del events[:-50]
            self._save_or_restore(tid, prior)
            return dict(rec)

    def edit(self, tid: str, changes: dict, by: str = "") -> dict:
        """Change what a task that has not run yet is: title, goal, project,
        role, and the scope that follows its project. Raises NotEditable.

        Only while it is proposed or queued, checked under the lock the claim
        takes, so an edit can never land on a task the runner picked up a
        moment earlier. Work that already ran is edited by sending it back
        with notes, which keeps what it did; rewriting its goal in place
        would leave the record describing work nobody did.

        Two queued shapes are refused too. One with a checkpoint resumes an
        interrupted session that already holds the old goal, and would carry
        on regardless of what this says. One that already has a branch keeps
        it in its project's repository, so moving it to another project, or
        handing it to another role, would separate the task from its work.

        The change is recorded as an event naming who made it and what moved.
        Returns the record; an edit that changes nothing writes nothing.
        """
        allowed = ("title", "goal", "project", "role", "scope")
        stray = [k for k in changes if k not in allowed]
        if stray:
            raise ValueError(f"cannot edit {', '.join(stray)}")
        with self._lock:
            rec = self._data.get(tid)
            if rec is None:
                raise KeyError(tid)
            why = not_editable(rec.get("state"))
            if why:
                raise NotEditable(why)
            # A review is the board's own machinery, generated for one branch
            # and awaited by its parent: edited, it would never return the
            # verdict the parent is blocked on.
            if rec.get("role") == "reviewer":
                raise NotEditable("reviews are generated and awaited by the task they "
                                  "review; they are not edited")
            diff = {k: v for k, v in changes.items() if rec.get(k) != v}
            if not diff:
                return dict(rec)
            if rec.get("checkpoint") and ("goal" in diff or "project" in diff
                                          or "role" in diff):
                raise NotEditable("it is waiting to resume an interrupted run, "
                                  "which already holds the old goal")
            moves = [k for k in ("project", "role") if k in diff]
            if moves and (rec.get("branch") or rec.get("commits")
                          or (rec.get("scope") or {}).get("worktree")):
                raise NotEditable(
                    f"it already has work on its branch {rec.get('branch') or ''}".rstrip()
                    + "; "
                    f"changing its {' and '.join(moves)} would separate it from that")
            if "role" in diff and not roles.known(diff["role"]):
                raise ValueError(f"unknown role {diff['role']!r}")
            what = []
            for k in ("title", "goal"):
                if k in diff:
                    what.append(k)
            for k in moves:
                what.append(f"{k} {rec.get(k) or '(none)'} → {diff[k] or '(none)'}")
            prior = copy.deepcopy(rec)
            rec.update(diff)
            rec["updated"] = time.time()
            events = rec.setdefault("events", [])
            events.append({"at": time.time(), "kind": "edited",
                           "detail": f"by {by or 'someone'}: {', '.join(what)}"[:200]})
            del events[:-50]
            self._save_or_restore(tid, prior)
            log.info("task %s edited by %s: %s", tid, by or "?", ", ".join(what))
            return dict(rec)

    def claim(self, *, only_roles=None, except_roles=None, wakeups=None,
              skip_threads=(), hold_implementors=(), fixes_from=()) -> dict | None:
        """Take the next queued task the runner is allowed to execute: the
        highest `priority` (see run_next), the oldest among equals.

        The claim (queued -> running) happens under the same lock that selects
        it, so two runners -- or a runner and a restart -- can never both pick
        up the same task. Tasks with driver="inline" are owned by a live Slack
        turn and are never claimed here.

        `only_roles` / `except_roles` split the queue into lanes: reviews have one
        of their own, so a read-only review is not stuck behind an implementor
        that may run for hours, while implementors stay strictly one at a time.
        The filter is applied in the same select, under the same lock -- a
        lane picking a task and then checking its role would be a second step
        another lane could slip between.

        `wakeups` splits it the same way for scheduled wake-ups (is_wakeup):
        True claims only those, False never them, None either. A wake-up is a
        short check-in somebody is waiting on, and in the task lane it waited
        out every implementor and accepted proposal ahead of it.

        `skip_threads` names threads with a turn running that this store
        cannot see -- a live Slack turn holds the thread's lock but is no
        queue task -- so a claim does not take work only to sit on that lock.

        Nor is a task claimed while another queue task is running on its thread
        or is its parent or child. Their turns share the thread's lock, so the
        claim would only park a worker waiting on it -- and a review claimed
        while its reworked implementor runs would check out the branch before
        that implementor finished moving it. Queue tasks only: those are put
        back on every restart, so a stale `running` cannot wedge a thread.

        `hold_implementors` names projects whose base fails its own tests
        (basered.py). Their implementor tasks stay queued: every one would
        fail verification on the base's failures, and be held for them, at
        the price of a whole session each. Other roles still run -- an
        assistant or a researcher may be the very thing fixing the base. So
        does an implementor whose parent has a `source` in `fixes_from`
        (basered.SOURCE), or a rework of one (by `source_ref`, however many
        times redone): one filed from the failing base's own item, to fix it,
        which held would wait on the failure it exists to end.
        """
        with self._lock:
            busy = [r for r in self._data.values()
                    if r.get("state") == RUNNING and r.get("driver") == "queue"]
            threads = {r.get("thread") for r in busy if r.get("thread")}
            ids = {r.get("id") for r in busy}
            parents = {r.get("parent") for r in busy if r.get("parent")}

            def fixes_base(r) -> bool:
                # The item's own child, or that child redone after a landing
                # conflict -- a rework has no parent, so it is followed back
                # through `source_ref` (reworks of reworks too) to the task it
                # redoes. Not the root: a review's follow-up on the fix shares
                # it, and so does that follow-up's own catch-up rework, and
                # both are new work like any other.
                if not fixes_from:
                    return False
                seen = set()
                while (r.get("source") == "rework" and not r.get("parent")
                       and r.get("id") not in seen):
                    seen.add(r.get("id"))
                    r = self._data.get(r.get("source_ref") or "")
                    if r is None:
                        return False
                # And only while the item is open: once its base passes the
                # item closes, and a fix still queued from that spell is no
                # exemption from the next one, which a new item tracks.
                item = self._data.get(r.get("parent") or "") or {}
                return item.get("source") in fixes_from and item.get("state") not in ENDED

            def fits(r) -> bool:
                role = r.get("role") or "assistant"
                if only_roles is not None and role not in only_roles:
                    return False
                if except_roles is not None and role in except_roles:
                    return False
                if wakeups is not None and quick_lane(r) != wakeups:
                    return False
                if (role == "implementor" and hold_implementors
                        and (r.get("project") or "") in hold_implementors
                        and not fixes_base(r)):
                    return False
                if r.get("thread") and r.get("thread") in skip_threads:
                    return False
                if r.get("thread") and r.get("thread") in threads:
                    return False
                # Waiting for another task's work to land: started now, it
                # would build without that code, or copy it and be refused
                # at landing as stacked (deps.py).
                if r.get("waits_for") and deps.outstanding(r, self._data.get):
                    return False
                return r.get("parent") not in ids and r.get("id") not in parents

            candidates = [r for r in self._data.values()
                          if r.get("state") == QUEUED and r.get("driver") == "queue"
                          and fits(r)]
            if not candidates:
                return None
            rec = min(candidates, key=claim_order)
            prior = copy.deepcopy(rec)
            rec["state"] = RUNNING
            rec["priority"] = 0                  # spent: it asked for this run
            rec["attempts"] = (rec.get("attempts") or 0) + 1
            rec["updated"] = time.time()
            events = rec.setdefault("events", [])
            events.append({"at": time.time(), "kind": RUNNING, "detail": "claimed by the runner"})
            del events[:-50]
            # Left `running` in memory after a failed save, the task would be
            # run by nobody -- the worker logs the raise and moves on -- and
            # skipped by every later claim until a restart requeued it.
            self._save_or_restore(rec["id"], prior)
            log.info("task %s claimed by the runner", rec["id"])
            return dict(rec)

    def refund_attempt(self, tid: str, false_start: bool = True) -> dict | None:
        """Take back the `attempts` a run cost when it never reached real work.

        Every claim spends an attempt, and the retry budget is counted in
        them. A run killed by a quota outage before its first tool call spent
        one each for nothing, so a few outages failed tasks that had never
        started. Counted in `false_starts` instead, in the same write --
        unless `false_start` is False: a usage limit, which counts against
        nothing at all, however far the run got.
        """
        with self._lock:
            rec = self._data.get(tid)
            if rec is None:
                return None
            prior = copy.deepcopy(rec)
            rec["attempts"] = max(0, (rec.get("attempts") or 0) - 1)
            if false_start:
                rec["false_starts"] = (rec.get("false_starts") or 0) + 1
            rec["updated"] = time.time()
            self._save_or_restore(tid, prior)
            return dict(rec)

    def strip_leaked_flags(self) -> list[str]:
        """Take a leaked `--by <name>` off the front of stored titles and goals.

        Until `silkworm task` took --by, the operator's "--by operator" fell
        through into the goal it filed, and from there into the title, the
        review's "Review: …" title and "Goal that was given:" text, and a
        follow-up's "A review of tsk_… (…)". It is the filer's flag, not the
        work, so taking it off changes nothing anyone was asked to do; unlike
        an edit, this is allowed on work that already ran. Only the exact
        shapes the leak produced are touched, each recorded as an event.
        Idempotent: a second pass finds nothing. Returns the ids it changed.
        """
        changed = []
        with self._lock:
            priors = {}
            for tid, rec in self._data.items():
                diff = {}
                for k in ("title", "goal"):
                    v = rec.get(k)
                    if isinstance(v, str):
                        clean = _LEAKED_BY.sub(r"\1", v, count=1)
                        if clean != v:
                            diff[k] = clean
                if not diff:
                    continue
                priors[tid] = copy.deepcopy(rec)
                rec.update(diff)
                events = rec.setdefault("events", [])
                events.append({"at": time.time(), "kind": "edited",
                               "detail": "cleaned: a leaked '--by' option taken off the "
                                         f"{' and '.join(diff)}"})
                del events[:-50]
                changed.append(tid)
            if changed:
                try:
                    self._save()
                except BaseException:
                    self._data.update(priors)
                    raise
        return changed

    def requeue_interrupted(self, skip=()) -> int:
        """Return tasks left mid-run by a restart to the queue.

        A queue task in `running` with nobody running it cannot make progress,
        so it is recorded as interrupted and put back. Inline tasks are left
        alone: recovery.py already rescues their reply from the transcript.
        `skip`: tasks whose run the restarted bot took over (bot.adopt_runs):
        still running, by the new process now, and not interrupted at all.

        Put back to be *resumed*, not redone. Its checkpoint -- the session the
        killed turn was running, recorded when that session began -- and its
        worktree are both left exactly where they are: the runner resumes the
        session in the same checkout when it next claims the task. Clearing
        either here would start the work again from nothing, which is what
        every restart used to cost.
        """
        moved = 0
        for tid, rec in list(self._data.items()):
            if rec.get("state") != RUNNING or rec.get("driver") != "queue":
                continue
            if tid in skip:
                continue        # its run was taken over: still running (bot.adopt_runs)
            sid = (rec.get("checkpoint") or {}).get("session_id") or ""
            # _release=False: it is going straight back in the queue, so
            # anything blocked on it has not actually lost its blocker.
            self.transition(tid, FAILED, "interrupted by a restart", _release=False)
            self.transition(tid, QUEUED,
                            f"requeued after a restart; will resume session {sid[:8]}"
                            if sid else "requeued after a restart")
            moved += 1
        return moved

    def carry_delivered(self, thread: str, session_id: str, into: str) -> list[str]:
        """Close the parked turns whose prompt the turn `into` has answered.

        Called once `into` has replied on `session_id`: every prompt a dead
        turn left in that session unanswered went to the API with its own
        (delivery.py), so those turns are recorded against it rather than
        retried into a second delivery. Only turns parked for a retry
        (blocked, on no review): `expect` refuses one the runner claimed in
        between, and that one finds the reply in the transcript itself. A
        queued one cannot move straight to done; it is closed the same way,
        when it runs.
        """
        if not (thread and session_id and into):
            return []
        with self._lock:
            waiting = [tid for tid, rec in self._data.items()
                       if tid != into and rec.get("thread") == thread
                       and (rec.get("delivered") or {}).get("session_id") == session_id
                       and rec.get("state") == BLOCKED and not rec.get("blocked_on")]
        carried = []
        for tid in waiting:
            try:
                self.transition(tid, DONE, f"answered in the turn of {into}",
                                expect=BLOCKED, fields={"carried_into": into})
                carried.append(tid)
            except (InvalidTransition, KeyError):
                continue
        return carried

    def waiting_delivered(self, thread: str, session_id: str) -> list[str]:
        """The parked turns whose prompt sits unanswered in `session_id` --
        what a turn starting on it is about to carry (see carry_delivered)."""
        if not (thread and session_id):
            return []
        with self._lock:
            return [tid for tid, rec in self._data.items()
                    if rec.get("thread") == thread
                    and (rec.get("delivered") or {}).get("session_id") == session_id
                    and rec.get("state") in (BLOCKED, QUEUED)
                    and not rec.get("blocked_on")]

    def supersede_failed(self, thread: str, before: float) -> list[str]:
        """Cancel failed conversational turns on `thread` older than `before`.

        A Slack thread is a conversation. If it carried on and produced
        answers, an earlier failed turn is history -- you either re-asked or
        moved on -- so it is not an open action item, and leaving it on the
        board is how the board stops being read.

        Restricted to conversational (inline) tasks on purpose. A queued task
        that failed is real work that did not happen, and an unrelated success
        somewhere else says nothing about whether it still needs doing.
        """
        if not thread:
            return []
        superseded = []
        with self._lock:
            for tid, rec in self._data.items():
                if (rec.get("state") == FAILED and rec.get("thread") == thread
                        and rec.get("driver") == "inline"
                        and (rec.get("created") or 0) < before):
                    superseded.append(tid)
        for tid in superseded:
            try:
                self.transition(tid, CANCELLED,
                                "superseded by a later successful turn on this thread")
            except InvalidTransition:
                superseded.remove(tid)
        if superseded:
            log.info("superseded %d stale failure(s) on %s", len(superseded), thread)
        return superseded

    def compact_older_than(self, days: float) -> list[str]:
        """Strip the freight from finished records untouched for `days`.

        tasks.json is rewritten whole on every create, update, transition and
        claim, and every Slack turn adds a record, so it only ever grows. What
        grows it is not the records themselves -- it is the reply text and the
        event log hanging off work that landed weeks ago and is never opened
        again.

        Same decision as hiding threads rather than deleting them (cdbe005):
        keep the record, lose the weight. Title, state, timestamps and cost
        survive, so "what has this project had done to it" still reads back;
        `result.text` and the events go.

        Nothing in NEEDS_ATTENTION is compacted, however old. That is the list
        the user actually works from, and a task that has been waiting on them
        for a month is the last one whose detail should be thrown away.
        """
        cutoff = time.time() - days * 86400
        with self._lock:
            ids = []
            for tid, rec in self._data.items():
                if rec.get("state") in NEEDS_ATTENTION or rec.get("state") not in TERMINAL:
                    continue
                if rec.get("compacted") or (rec.get("updated") or 0) >= cutoff:
                    continue
                result = rec.get("result")
                result = result if isinstance(result, dict) else {}
                if not rec.get("events") and not result.get("text"):
                    continue                      # nothing to drop; leave it be
                ids.append(tid)
            for tid in ids:
                rec = self._data[tid]
                result = rec.get("result")
                if isinstance(result, dict):
                    kept = {k: v for k, v in result.items() if k in RESULT_KEEPS}
                    rec["result"] = kept or None
                rec["events"] = []
                rec["compacted"] = True
                # `updated` is deliberately left alone: compacting is tidying,
                # not activity, and a compacted task must not look freshly
                # worked on -- nor drift back inside the retention window.
            if ids:
                self._save()
        if ids:
            log.info("compacted %d finished task(s) older than %sd", len(ids), days)
        return ids

    def correct_costs(self, fields_by_id: dict) -> int:
        """Merge recorded-cost corrections into tasks' `result`s. Returns how
        many records changed.

        For turncost.correct, once, at startup. `updated` is left alone: a
        corrected figure is not activity, and cost windows date a record's
        spend by it when nothing better is recorded.
        """
        with self._lock:
            changed = []
            for tid, fields in fields_by_id.items():
                rec = self._data.get(tid)
                result = rec.get("result") if rec else None
                if not isinstance(result, dict):
                    continue
                if all(result.get(k) == v for k, v in fields.items()):
                    continue
                changed.append((tid, copy.deepcopy(result)))
                result.update(copy.deepcopy(fields))
            if changed:
                try:
                    self._save()
                except BaseException:
                    for tid, prior in changed:
                        self._data[tid]["result"] = prior
                    raise
            return len(changed)

    def due_retries(self, now: float) -> list[str]:
        """Ids of blocked tasks whose retry time has arrived.

        Not a task blocked on another task: that one is waiting for the other
        to finish, not for a clock, and requeueing it runs it again while its
        reviewer is still reading the first attempt. Checked here as well as
        cleared on the way out of `blocked`, because records written before
        that carry a spent time into their next wait.
        """
        with self._lock:
            return [tid for tid, r in self._data.items()
                    if r.get("state") == BLOCKED and r.get("retry_at")
                    and r["retry_at"] <= now and not self._waiting_on_open(r)]

    def _waiting_on_open(self, rec: dict) -> bool:
        """Whether a task is waiting on another that has not finished.

        `blocked_on` alone is not enough: it outlives the review it named --
        retrying a failed task does not clear it -- so treating any entry as a
        live wait would strand that task's next quota retry for good. Caller
        holds the lock."""
        return any((self._data.get(t) or {}).get("state") not in TERMINAL
                   and t in self._data for t in rec.get("blocked_on") or ())

    def has_pending_wakeup(self, thread: str) -> bool:
        """Whether a scheduled wake-up is still waiting on this thread."""
        with self._lock:
            return any(r.get("state") == BLOCKED and is_wakeup(r)
                       and r.get("thread") == thread and r.get("retry_at")
                       for r in self._data.values())

    def pending_wakeups(self, thread: str) -> list[dict]:
        """The thread's scheduled wake-ups still waiting, soonest first."""
        with self._lock:
            waiting = [dict(r) for r in self._data.values()
                       if r.get("state") == BLOCKED and is_wakeup(r)
                       and r.get("thread") == thread and r.get("retry_at")]
        return sorted(waiting, key=lambda r: r["retry_at"])

    def next_wakeup(self, thread: str) -> dict | None:
        """The thread's soonest scheduled wake-up still waiting, or None."""
        waiting = self.pending_wakeups(thread)
        return waiting[0] if waiting else None

    def late_wakeups(self, now: float, after: float = LATE_WAKE_S) -> list[dict]:
        """Wake-ups due for longer than `after` that nobody has claimed."""
        with self._lock:
            out = []
            for tid, r in self._data.items():
                late = wake_overdue(r, now)
                if late is not None and late > after:
                    out.append({"id": tid, "thread": r.get("thread", ""),
                                "goal": r.get("goal", ""), "state": r.get("state"),
                                "late_s": round(late)})
        return sorted(out, key=lambda w: -w["late_s"])

    def counts(self, turns: bool = False, skip_projects=()) -> dict[str, int]:
        """{state: n} over what the board lists (on_board): conversation
        turns only when `turns`, or while they wait on you. `skip_projects`
        are archived projects' slugs, left out as the lists leave them out
        (projects.unshelved): a running or queued task still counts."""
        skip = set(skip_projects or ())
        with self._lock:
            out: dict[str, int] = {}
            for rec in self._data.values():
                if not on_board(rec, turns):
                    continue
                if skip and rec.get("state") not in (RUNNING, QUEUED):
                    slug = rec.get("project") or (
                        (self._data.get(rec.get("parent") or "") or {}).get("project")
                        if rec.get("role") == "reviewer" else "") or ""
                    if slug in skip:
                        continue
                out[rec.get("state", "?")] = out.get(rec.get("state", "?"), 0) + 1
        return out
