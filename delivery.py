"""Whether a session already holds a turn's prompt -- so it is never sent twice.

The Claude CLI writes a turn's prompt into the session transcript before it
asks the API anything. A turn that then dies -- a usage limit three seconds
in, an overload, a timeout -- leaves that prompt in the session with no reply
after it. The next request on the session carries it: the API takes
consecutive user messages as one, so whatever turn runs next (a scheduled
wake-up, typically) is handed the stranded message ahead of its own prompt
and answers both.

The failed turn, meanwhile, was parked to be retried. Retrying it by sending
its prompt again is the duplicate: the owner's "it's an A1 something i think"
reached the operator once glued to a wake-up's check-in and again, three hours
later, as a turn of its own. So a parked turn records that its prompt is
already in the session (`delivered`), and when it comes round again it is
either closed -- a later request already carried it -- or nudged, never resent.

Pure: reads one transcript, imports nothing of the bot's, so the logic is
tested against transcript fixtures directly.
"""

import json
from datetime import datetime
from pathlib import Path

#: What cut a turn off, by retry.py's kind, as a nudge and the dashboard say
#: it. A parked turn is only ever parked for one of these -- a restart resumes
#: a turn with tasks.RESUME_PROMPT instead, and is never a nudge.
CAUSES = {"quota": "a usage limit", "overloaded": "an API overload",
          "network": "a network error"}
#: For a cause not on record (a turn parked before causes were recorded).
SOME_CAUSE = "a usage limit or an outage"
_LEAD = "Your previous turn on this task was interrupted by "
_REST = (" before you replied. The message it was answering is already above "
         "and is not being sent again: answer it now.")


def nudge(cause: str = "") -> str:
    """Sent instead of the prompt when a parked turn is retried and nothing
    has carried its prompt yet: the session holds it, unanswered. Names what
    cut the turn off (`cause`, a retry.py kind), so the dashboard labels it by
    that and not as a restart. Starts with tasks.RESUME_PROMPT's lead, so the
    dashboard draws it as a resume note and not as something the owner said."""
    return _LEAD + CAUSES.get(cause or "", SOME_CAUSE) + _REST


#: A task's own run cut off by a usage limit part-way through its work, resumed
#: in its own session (bot.execute_task keeps the checkpoint): carry on, not
#: start again -- the session holds the goal and what was done towards it.
_LIMIT_REST = (" before it finished. Carry on from where you were. Check the "
               "actual state first (git status, git log, files you were "
               "editing) -- some of the work may already be done or committed "
               "-- then finish the task and report the outcome as you would have.")
LIMIT_RESUME = _LEAD + CAUSES["quota"] + _LIMIT_REST


def nudge_cause(text: str) -> str:
    """What a nudge says cut its turn off ("a usage limit", ...); "" if the
    text is not one of nudge()'s (or LIMIT_RESUME)."""
    if not isinstance(text, str) or not text.startswith(_LEAD):
        return ""
    rest = text[len(_LEAD):]
    for said in (*CAUSES.values(), SOME_CAUSE):
        if rest.startswith(said + " before you replied") or rest.startswith(said + _LIMIT_REST):
            return said
    return ""


#: The nudge for a turn whose cause is not on record.
NUDGE = nudge()

class Carried(Exception):
    """Raised by a retried turn whose prompt a later request already carried:
    nothing to send, and the turn that carried it has replied."""


#: How far before a turn's start an entry may be stamped and still be its own
#: prompt: the CLI's clock and ours are the same machine's, but not the same
#: instant.
SKEW_S = 5.0


def _when(entry: dict) -> float | None:
    ts = entry.get("timestamp")
    if not isinstance(ts, str) or not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def midturn_text(entry: dict) -> str | None:
    """The text of a message the owner sent into a running turn, which the CLI
    stores not as a user entry but as an attachment (a `queued_command` whose
    commandMode is "prompt"); None for any other entry -- a background job's
    notification travels the same way, with commandMode "task-notification",
    and is not the owner's."""
    if entry.get("type") != "attachment" or entry.get("isSidechain"):
        return None
    att = entry.get("attachment")
    if not isinstance(att, dict) or att.get("type") != "queued_command":
        return None
    if att.get("commandMode") != "prompt":
        return None
    said = att.get("prompt")
    if isinstance(said, list):
        said = "\n".join(c.get("text", "") for c in said
                         if isinstance(c, dict) and c.get("type") == "text")
    return said if isinstance(said, str) else None


def _text(entry: dict) -> str | None:
    """A user entry's prompt text, or None if it is not a prompt at all (a
    tool result, a meta note, a sidechain). A message sent into a running
    turn is a prompt too (midturn_text)."""
    if entry.get("type") == "attachment":
        return midturn_text(entry)
    if entry.get("type") != "user" or entry.get("isMeta") or entry.get("isSidechain"):
        return None
    content = (entry.get("message") or {}).get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        if any(isinstance(c, dict) and c.get("type") == "tool_result" for c in content):
            return None
        texts = [c.get("text", "") for c in content
                 if isinstance(c, dict) and c.get("type") == "text"]
        return "\n".join(texts) if texts else None
    return None


def _replied(entry: dict) -> bool:
    """Whether an entry is the model actually answering -- not the CLI's own
    synthetic stand-in for a request that never went (a usage limit)."""
    if entry.get("type") != "assistant" or entry.get("isSidechain"):
        return False
    return (entry.get("message") or {}).get("model") != "<synthetic>"


def _entries(path) -> list[dict]:
    """The transcript's prompts and replies, in order: {uuid, text, at} for a
    prompt, {reply: True} for a real reply."""
    out = []
    try:
        lines = Path(path).read_text(errors="replace").splitlines()
    except OSError:
        return out
    for line in lines:
        try:
            entry = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(entry, dict):
            continue
        if _replied(entry):
            out.append({"reply": True})
            continue
        text = _text(entry)
        if text is None:
            continue
        out.append({"uuid": entry.get("uuid") or "", "text": text, "at": _when(entry),
                    "midturn": entry.get("type") == "attachment"})
    return out


def _prompts(path) -> list[dict]:
    """Every prompt in the transcript, in order: {uuid, text, at}."""
    return [e for e in _entries(path) if not e.get("reply")]


def find(path, prompt: str, since: float) -> dict | None:
    """The entry that put `prompt` into the session at or after `since`, as
    {uuid, at}; None if the CLI never wrote it (died before, or no transcript).

    The last match, should the same words have been sent twice: the newest is
    the one this turn wrote."""
    want = (prompt or "").strip()
    if not want or not path:
        return None
    hit = None
    for p in _prompts(path):
        if p["text"].strip() == want and (p["at"] is None or p["at"] >= since - SKEW_S):
            hit = p
    return {"uuid": hit["uuid"], "at": hit["at"]} if hit else None


def carried(path, uuid: str) -> bool | None:
    """Whether the prompt `uuid` names has been answered: the model replied
    after it, in a later request that carried it along (a wake-up, a newer
    message) -- every prompt since the last reply goes to the API together.

    A later prompt alone is not enough: that turn may have died too (another
    usage limit, a stop), and then nothing has answered it yet. None when the
    entry is not in the transcript at all (gone, rewritten) -- the caller
    cannot tell, and should not guess either way.

    Nor is a reply alone, for a prompt that began a request: its own turn's
    work comes after it -- tool calls are replies -- and a turn the usage
    limit cut off mid-work has replied that much and answered nothing. Only
    a reply to a later request counts, so a later prompt must come first. A
    message written into a running turn (`midturn`) is the exception: the
    turn that took it answers it, in the replies that follow."""
    if not path or not uuid:
        return None
    entries = _entries(path)
    for i, e in enumerate(entries):
        if e.get("uuid") == uuid and not e.get("reply"):
            if e.get("midturn"):
                return any(later.get("reply") for later in entries[i + 1:])
            asked = False
            for later in entries[i + 1:]:
                if later.get("reply"):
                    if asked:
                        return True
                elif not later.get("midturn"):
                    asked = True
            return False
    return None
