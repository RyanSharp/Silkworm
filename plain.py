"""Plain-English cards for Needs you: what an item is, why it matters, and
what happens if it is left alone -- in the owner's terms, never a review
title or a code path.

A task's goal is written for the agent that does the work: file names,
function names, test counts. The owner deciding on it from a phone needs the
other half: what it is for. So each task waiting on you gets three short
sentences (and, for a step only you can take, the numbered steps), written
once by a cheap model when the item first turns up in Needs you, and again
only when it is reworded -- its title, goal or the step it left for you
change, or it becomes a different kind of item (a proposal accepted and now
waiting for approval). Cached on the task (`plain`, with the `key` of what it
was written from), so a poll never asks a model anything.

Until one is written (or when no model is configured, or it fails), the card
says the same three things from what the kind of item alone tells us
(`fallback`): generic, but still the owner's words; the raw title is one tap
away on every card either way.

Pure but for `generate`, which is handed the function that runs the model.
"""

import hashlib
import json
import re

#: Room for one plain sentence each.
WHAT_MAX = 220
LINE_MAX = 200
STEP_MAX = 160
STEPS_MAX = 6

#: How much of a goal the model is shown. Proposals run to thousands of
#: words of evidence; the opening says what it is for.
GOAL_MAX = 2500

#: Bumped when the prompt changes enough that every cached card should be
#: written again.
VERSION = 1


def key_for(rec: dict, kind: str) -> str:
    """What a card was written from: its kind and its words. A change to
    either writes it again; anything else (a recommendation, a cost, a
    timestamp) does not."""
    needs = rec.get("needs_user") or {}
    parts = [str(VERSION), kind, rec.get("title") or "", rec.get("goal") or "",
             needs.get("action") or "", needs.get("why") or ""]
    return hashlib.sha1("\x1f".join(parts).encode("utf-8", "replace")).hexdigest()[:16]


#: What each kind of item is, in general -- the words a card says before (or
#: without) a model's: {kind: (what, why, ignored)}. `{p}` is the project.
FALLBACK = {
    "proposal": ("A suggested piece of work for {p} is waiting for your go-ahead.",
                 "Nothing in it runs until you accept it.",
                 "It stays here; nothing breaks while it waits."),
    "approval": ("Work on {p} is finished and waiting for you to approve it.",
                 "Approving it lands the change on the main branch.",
                 "The change stays on its branch and never reaches {p}."),
    "findings": ("Research for {p} is finished and its findings are ready to read.",
                 "Its suggested next steps wait on what you make of them.",
                 "The findings stay parked; nothing further runs."),
    "question": ("Work on {p} has stopped to ask you something.",
                 "It can't carry on without your answer or step.",
                 "It stays stopped until you answer or dismiss it."),
    "failed": ("Work on {p} stopped with an error.",
               "Whatever it was doing did not finish.",
               "It stays stopped; nothing retries it."),
    "landing": ("Finished work on {p} could not be merged on its own.",
                "Its change is not on the main branch yet.",
                "The change stays on its branch and never reaches {p}."),
    "stranded": ("A branch of work on {p} was left behind without being merged.",
                 "Nothing will merge it on its own.",
                 "It stays as it is; only the leftover branch remains."),
    "waiting": ("Work on {p} is waiting on something else before it can move.",
                "It moves on its own once that clears.",
                "Nothing; it carries on by itself when it can."),
}


def _clip(text, n: int) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= n else s[:n - 1].rstrip() + "…"


def steps_from(action: str) -> list[str]:
    """A step left for you, split into numbered steps where it is a list
    ("1. … 2. …", or "…; …"): the fallback's steps, before a model's."""
    a = " ".join(str(action or "").split())
    if not a:
        return []
    parts = [p.strip(" ;.") for p in re.split(r"\s*(?:^|\s)\d+[.)]\s+", a) if p.strip(" ;.")]
    if len(parts) < 2:
        parts = [p.strip() for p in a.split(";") if p.strip()]
    return [_clip(p, STEP_MAX) for p in parts[:STEPS_MAX]]


def fallback(kind: str, project: str = "", needs: dict | None = None) -> dict:
    """The card's words from its kind alone: true of every item of that kind,
    so never wrong about this one, and never a raw title."""
    what, why, ignored = FALLBACK.get(kind, FALLBACK["question"])
    p = project or "an unfiled project"
    out = {"what": what.format(p=p), "why": why.format(p=p), "ignored": ignored.format(p=p),
           "steps": [], "pending": True}
    needs = needs or {}
    if needs.get("action"):
        # Its step is the owner's words already (roles.parse_needs_user).
        out["steps"] = steps_from(needs["action"])
        if needs.get("why"):
            out["why"] = _clip(needs["why"], LINE_MAX)
    return out


PROMPT = """You write the cards on a busy person's to-do screen. Each card is
one item an automated assistant is waiting on them for. They are not reading
code: say what the item is FOR, in everyday words, as you would tell a friend.

The item:
- kind: {kind} ({kind_says})
- project: {project}
- title: {title}
{extra}
<goal>
{goal}
</goal>

Write JSON only, no markdown, with these keys:
- "what": one sentence, under 25 words: what this item is, in plain words.
- "why": one sentence, under 25 words: why it matters to them.
- "ignored": one sentence, under 20 words: what happens if they leave it.
- "steps": {steps_rule}

Never name files, functions, variables, commands, branches, task ids or test
names; never use backticks; never copy the title. If the goal is too technical
to say more, say what it is for in general terms."""

KIND_SAYS = {
    "proposal": "a suggested piece of work; nothing runs until they accept it",
    "approval": "finished work waiting for their approval to merge",
    "findings": "finished research whose findings they are to read",
    "question": "work that stopped to ask them something, or to hand them a step",
    "failed": "work that stopped with an error",
    "landing": "finished work whose merge was refused",
    "stranded": "a leftover branch nothing will merge on its own",
    "waiting": "work waiting on something else before it moves",
}


def prompt_for(rec: dict, kind: str, project: str = "", extra: str = "", steps: bool = True) -> str:
    needs = rec.get("needs_user") or {}
    lines = []
    if needs.get("action"):
        lines.append(f"- the step left for them: {needs['action']}")
        if needs.get("why"):
            lines.append(f"- why that step: {needs['why']}")
    if extra:
        lines.append(f"- also: {extra}")
    steps_rule = ("a list of 1-6 short numbered steps they take in the real world to "
                  "do the step left for them, each under 20 words, no numbering in the text"
                  if steps and needs.get("action") else "an empty list")
    return PROMPT.format(kind=kind, kind_says=KIND_SAYS.get(kind, kind),
                         project=project or "(none)", title=_clip(rec.get("title"), 200),
                         extra="\n".join(lines), goal=str(rec.get("goal") or "")[:GOAL_MAX],
                         steps_rule=steps_rule)


#: What a card must never say: a raw code path or name.
_CODEY = re.compile(r"`|\b\w+\.(?:py|js|ts|swift|json|toml|sql|md|sh)\b|\btsk_[0-9a-f]{4,}|\w+\(\)|/[\w.-]+/")


def clean(text: str) -> str:
    """One sentence, its code-shaped words taken out rather than shown."""
    s = _CODEY.sub("", " ".join(str(text or "").split()))
    return " ".join(s.replace(" ,", ",").replace(" .", ".").split())


def parse(text: str) -> dict | None:
    """The model's JSON as a card, or None if it is not one."""
    s = str(text or "").strip()
    m = re.search(r"\{.*\}", s, re.S)
    if not m:
        return None
    try:
        d = json.loads(m.group(0))
    except ValueError:
        return None
    if not isinstance(d, dict):
        return None
    out = {}
    for k, n in (("what", WHAT_MAX), ("why", LINE_MAX), ("ignored", LINE_MAX)):
        v = clean(d.get(k)) if isinstance(d.get(k), str) else ""
        if not v:
            return None
        out[k] = _clip(v, n)
    steps = d.get("steps") or []
    if not isinstance(steps, list):
        return None
    out["steps"] = [_clip(clean(x), STEP_MAX) for x in steps if isinstance(x, str) and clean(x)][:STEPS_MAX]
    return out


def generate(rec: dict, kind: str, run, project: str = "", now: float = 0.0,
             steps: bool = True) -> dict | None:
    """Write one card with `run(prompt) -> text`: the record to store as the
    task's `plain`, or None if the model gave nothing usable. `steps`: only a
    Do item's card lists steps (a decision's step is the agent's, not yours)."""
    card = parse(run(prompt_for(rec, kind, project, steps=steps)))
    if not card:
        return None
    if not steps:
        card["steps"] = []
    return {**card, "key": key_for(rec, kind), "at": now}


def for_item(rec: dict, kind: str, project: str = "") -> dict:
    """The card's words for a task item: its cached card while it was written
    from what the task says now, else the kind's own (pending)."""
    p = rec.get("plain")
    if isinstance(p, dict) and p.get("key") == key_for(rec, kind) and p.get("what"):
        return {"what": p["what"], "why": p.get("why") or "", "ignored": p.get("ignored") or "",
                "steps": list(p.get("steps") or []), "pending": False}
    return fallback(kind, project, rec.get("needs_user"))


def stale(rec: dict, kind: str) -> bool:
    """Whether the task's card is missing or was written from other words."""
    p = rec.get("plain")
    return not (isinstance(p, dict) and p.get("key") == key_for(rec, kind))
