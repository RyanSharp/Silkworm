"""What a turn left promised, and whether anything will keep the promise.

A turn is one run of the CLI, and everything it starts in the background --
an agent, a background shell -- stops when that run ends. A reply saying
"I've started the deploy; I'll report when it's live" over such work is a
promise nothing will keep: on 2026-12-22 a Mondays wake-up did exactly that
at 00:23, the CLI stopped its deploy agent at 00:33 ("[Request interrupted
by user for tool use]"), the task closed `done`, and nothing happened until
the owner asked "status?" at 09:28.

Three rules, decided here so they can be tested without the bot:

- A turn that ends with background work still running gets a check
  scheduled automatically, unless it scheduled one itself, and the thread is
  told the work stopped with the turn and when it will be picked up.
- A wake-up that ends having promised a later step, or having said nothing,
  with no later check scheduled and no background work to follow up, did not
  do its job and arranged nothing that will: it parks in needs_input with a
  note in the thread, never a silent `done`.
- A wake-up that defers its job again says so in the thread, with the new
  time, whatever its own reply happened to mention.

Token-free and Slack-free: bot.py does the scheduling and the posting.
"""

import re
import time

#: How soon to look again at background work its turn cut off. Soon: it has
#: already stopped, and the next turn is what resumes it.
FOLLOW_UP_DELAY = "2m"

#: Promises of a later step the turn itself will not take. Deliberately the
#: first-person future forms a reply uses ("I'll report when...", "I will
#: pick it back up at..."), not every mention of the future.
PROMISE = re.compile(
    r"\bI(?:'|’)?ll\s+(?:then\s+|also\s+)?"
    r"(?:report|check|pick\s+(?:it|this)\s+(?:back\s+)?up|follow\s+up|let\s+you\s+know|"
    r"get\s+back|come\s+back|update\s+you|post|tell\s+you|confirm|send|ping|"
    r"keep\s+an\s+eye)\b"
    r"|\b(?:I\s+)?will\s+(?:then\s+|also\s+)?(?:report|check|follow\s+up|"
    r"let\s+you\s+know|get\s+back|come\s+back|update\s+you|tell\s+you|ping)\b",
    re.I)

#: A sentence that offers rather than promises: "If you want, I'll send the
#: notes", "Say the word and I'll post it" -- nothing is owed until you answer.
OFFER = re.compile(r"\b(?:if|unless|once\s+you|when\s+you|after\s+you|say\s+the\s+word|"
                   r"want(?:s|ed)?|would\s+you|should\s+you|let\s+me\s+know)\b", re.I)

_SENTENCE = re.compile(r"[^.!?\n]+[.!?]?")

#: What an empty reply reads as (claude_runner.NO_OUTPUT), repeated here so
#: this module needs nothing from the runner.
NO_OUTPUT = "(no output)"


def promises_later(text: str) -> bool:
    """Whether a reply promises a step it leaves for later -- an offer
    waiting on your answer is not one."""
    return any(PROMISE.search(s) and not OFFER.search(s)
               for s in _SENTENCE.findall(text or ""))


def said_nothing(text: str) -> bool:
    t = (text or "").strip()
    return not t or t == NO_OUTPUT


def decide(*, wakeup: bool, text: str, background_left, pending_at,
           quiet: bool = False, can_schedule: bool = True) -> str:
    """What to do about a turn that has just ended without error.

    `background_left` is what the run left running (TurnResult); `pending_at`
    the time of the thread's next scheduled check, None if there is none.

    "follow_up"  background work stopped with the turn and nothing will look
                 at it: schedule a check.
    "stalled"    a wake-up that promised later or said nothing, with nothing
                 scheduled: needs_input, with a note.
    "stopped"    background work stopped, but this run is not one a check
                 can resume (its own checkout, a fresh session): say so only.
    "ok"         nothing to add.
    """
    if background_left and pending_at is None:
        return "follow_up" if can_schedule else "stopped"
    if wakeup and not quiet and pending_at is None and not background_left:
        if said_nothing(text) or promises_later(text):
            return "stalled"
    return "ok"


def follow_up_goal(goal: str, left) -> str:
    """The note a scheduled follow-up wakes with."""
    names = "; ".join(str(x) for x in left) or "background work"
    return ("Follow-up Silkworm scheduled: your last turn on this thread ended "
            f"while background work it started was still running ({names[:300]}), "
            "and that work stopped when the turn ended. Check what it got done "
            "(its output file, or the state it was changing), resume or finish "
            "it -- running it in the foreground this time, or scheduling your "
            "own check -- and report to the owner. "
            f"The earlier job was: {(goal or '').strip()[:1200]}")


def clock(at: float, now: float | None = None) -> str:
    """"12:22 AM (in 2h 30m)" for a scheduled time."""
    now = time.time() if now is None else now
    when = time.strftime("%-I:%M %p", time.localtime(at))
    left = max(0, int(at - now))
    h, m = divmod(left // 60, 60)
    span = (f"{h}h {m}m" if h else f"{m}m") if left >= 60 else "under a minute"
    day = ""
    if time.localtime(at).tm_yday != time.localtime(now).tm_yday:
        day = time.strftime(" %a", time.localtime(at))
    return f"{when}{day} (in {span})"


def follow_up_note(left, at: float | None, now: float | None = None) -> str:
    names = ", ".join(str(x) for x in left[:3]) or "background work"
    more = f" and {len(left) - 3} more" if len(left) > 3 else ""
    if at is None:
        return (f":warning: _This turn ended while {names}{more} was still running, "
                "and it stopped with the turn. I could not schedule a check "
                "on it — tell me to pick it back up._")
    return (f":alarm_clock: _This turn ended while {names}{more} was still running, "
            "and it stopped with the turn. I'll check on it and pick it up at "
            f"{clock(at, now)}._")


def stopped_note(left) -> str:
    names = ", ".join(str(x) for x in left[:3]) or "background work"
    return (f":warning: _This run ended while {names} was still running, and it "
            "stopped with the run; it did not finish._")


def stalled_note(text: str) -> str:
    if said_nothing(text):
        return (":warning: _This scheduled check ended without doing its job or "
                "saying anything, and nothing is scheduled to do it later. "
                "Tell me to pick it back up._")
    return (":warning: _This scheduled check promised a later step, but nothing "
            "is scheduled to take it — no follow-up check and no work left "
            "running. Tell me to pick it back up._")


def deferred_note(at: float, now: float | None = None) -> str:
    return f":alarm_clock: _Deferred again — next attempt at {clock(at, now)}._"
