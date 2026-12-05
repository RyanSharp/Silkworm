"""The dashboard's home screen: one list of everything waiting on you.

The task panel's "Needs you" tab, the board's column, the operator's plan in
its thread and a health check's "decide:" line each held part of the answer
to "what is mine to do?", in four places. This puts them in one list: every
proposal, approval, question, failure and refused landing, the operator's
recorded ops plan, and each health check that names a decision of yours --
grouped by project, the most urgent group and item first, newest first
among equals.

Each item says, in plain words, what it is (`title`), the one line of why or
what the step is (`line`), the operator's recommendation if it made one for
the item as it stands (tasks.recommendation_for), and which actions it
allows (`actions`): the page draws exactly those, each through the same
/tasks action (and the same checks) the task panel and the board use.
Decided here, so the page names no role or state rule of its own.

Pure over what it is handed: the bot's /tasks `inbox` route supplies the
records, the cached branch survey, the live plan and the health rows.
"""

import hashlib
import time

import health
import merge
import plain
import research
import slacklinks
import tasks

#: Lower is more urgent. Something stopped (a failure), then a decision only
#: you can unblock (approve, run the plan), then questions and refused
#: landings, then the owner's health decisions, and last the proposals --
#: nothing runs until you accept one, and nothing breaks while it waits.
URGENCY = {"failed": 0, "approval": 1, "plan": 1, "question": 2, "findings": 2,
           "landing": 2, "stranded": 2, "decision": 3, "proposal": 4}

#: The plain-words label each kind's card is headed with.
KIND_LABEL = {"failed": "Failed", "approval": "Waiting for approval", "plan": "Ops plan",
              "question": "Your step", "findings": "Findings to read",
              "landing": "Not landed", "stranded": "Unlanded branch",
              "decision": "Decide", "proposal": "Proposal"}

#: The three sections Needs you is drawn in, in order: what only you can
#: decide (a yes or a no), what only you can do (a step in the real world:
#: a form, a sign-up, a credential), and what is waiting on something else
#: (kept branches, work held behind another task or a failing base).
SECTIONS = ("decide", "do", "fyi")
SECTION_TITLE = {"decide": "Decide", "do": "Do", "fyi": "FYI"}
SECTION_SAYS = {"decide": "Yes or no calls only you make",
                "do": "Steps in the real world only you can take",
                "fyi": "Waiting on something else — nothing to do yet"}
#: What the badge and `count` add up: the sections waiting on you. FYI is
#: shown, with its own count, but nothing in it is yours to move yet.
COUNTED = ("decide", "do")

#: How long Later puts a card away for; "change" is until the item itself
#: changes (snooze_fp), however long that is.
SNOOZE_S = {"day": 86400, "week": 7 * 86400}
SNOOZE_FOR = ("day", "week", "change")

#: The group for items filed under no project, and the operator's own (its plan).
UNFILED = "__unfiled__"
OPERATOR = "__operator__"

LINE_MAX = 200


def _clip(text, n: int = LINE_MAX) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= n else s[:n - 1].rstrip() + "…"


def _goal_line(rec: dict) -> str:
    """The goal's first line that says more than the title does."""
    title = (rec.get("title") or "").strip()
    for ln in (rec.get("goal") or "").splitlines():
        ln = ln.strip()
        if ln and ln != title and not title.startswith(ln):
            return ln
    return ""


def _event_why(rec: dict) -> str:
    ev = [x for x in rec.get("events") or [] if isinstance(x, dict)]
    e = ([x for x in ev if x.get("kind") == rec.get("state")][-1:] or ev[-1:] or [{}])[0]
    return str((e or {}).get("detail") or "")


def _open_blockers(rec: dict, by_id: dict) -> list[str]:
    """The tasks this one waits on that have not finished."""
    return [b for b in rec.get("blocked_on") or []
            if b in by_id and by_id[b].get("state") not in tasks.TERMINAL]


def section_of(kind: str, rec: dict | None, by_id: dict, row: dict | None = None) -> tuple[str, str]:
    """(section, why it is FYI or "") for an item.

    FYI is what moves without you: work approved and held while its base (or
    its checkout) fails tests, work waiting on another task, and a branch
    copy kept on a remote after its local one was dropped. Do is a step left
    for you in the real world (needs_user's action that is not a release,
    which is a yes or a no). Everything else is a decision."""
    rec = rec or {}
    held = rec.get("held_base") or rec.get("held_checkout")
    if held and (held.get("approved") or kind != "approval"):
        return "fyi", ("waiting for its base to pass its tests" if rec.get("held_base")
                       else "waiting for its checkout to pass its tests")
    blockers = _open_blockers(rec, by_id)
    if blockers:
        return "fyi", "waiting on " + ", ".join(blockers[:3])
    if kind == "stranded" and (row or {}).get("reason") == "dropped":
        return "fyi", "a copy kept on the remote after the branch was dropped"
    needs = rec.get("needs_user") or {}
    if needs.get("action") and not needs.get("release") and kind in ("question", "approval", "findings"):
        return "do", ""
    return "decide", ""


def fingerprint(item: dict) -> str:
    """What "until something changes" watches: the item's kind, state, when it
    came to need you, its line and its recommendation. A new review, a new
    step, a new failure -- any of those wakes a card snoozed until it changes."""
    rec = item.get("recommendation") or {}
    # Not a stranded branch's line: it is the survey's wording of the branch
    # (its commit count, "unmeasured" when git could not say, its remote), which
    # moves when nothing about the item has.
    line = "" if item.get("kind") == "stranded" else item.get("line") or ""
    parts = [item.get("kind") or "", item.get("state") or "", str(item.get("at") or ""),
             line, item.get("section") or "", rec.get("action") or "",
             str(item.get("round") or "")]
    return hashlib.sha1("\x1f".join(parts).encode("utf-8", "replace")).hexdigest()[:16]


def snoozed(item: dict, snoozes: dict, now: float) -> dict | None:
    """The snooze putting this item away now, or None.

    `snoozes` is {item id: {for, until, fp, at}}: for a day or a week until
    `until`; until it changes while the item's fingerprint is still `fp`."""
    sz = (snoozes or {}).get(item.get("id") or "")
    if not isinstance(sz, dict):
        return None
    if sz.get("for") == "change":
        return sz if sz.get("fp") and sz.get("fp") == item.get("fp") else None
    return sz if float(sz.get("until") or 0) > now else None


def make_snooze(item: dict, how: str, now: float) -> tuple[dict | None, str]:
    """(the snooze record for `item`, "") or (None, why not)."""
    if how not in SNOOZE_FOR:
        return None, f"snooze for one of {', '.join(SNOOZE_FOR)}, not {how!r}"
    out = {"for": how, "at": now, "fp": item.get("fp") or fingerprint(item)}
    if how in SNOOZE_S:
        out["until"] = now + SNOOZE_S[how]
    return out, ""


def _task_item(rec: dict, by_id: dict, unmerged: dict) -> dict | None:
    """The item a task is in the inbox, or None if it is not waiting on you."""
    state = rec.get("state")
    tid = rec.get("id") or ""
    needs = rec.get("needs_user") or {}
    acts: list = []
    if state == tasks.PROPOSED:
        kind = "proposal"
        acts = ["accept", "dismiss"]
        line = _goal_line(rec) or (f"proposed by {rec.get('source')}" if rec.get("source")
                                   else "proposed; nothing runs until you accept it")
    elif state == tasks.AWAITING_APPROVAL:
        kind = "approval"
        rv = (rec.get("result") or {}).get("review") or {}
        if needs.get("action"):
            line = f"yours to do: {needs['action']}" + (f" — {needs['why']}" if needs.get("why") else "")
        elif rv:
            line = ("review passed" if rv.get("ok") else "review flagged") + (
                f": {rv.get('summary')}" if rv.get("summary") else "")
        else:
            line = "finished; approving lands it"
        acts = ["approve", "rework", "dismiss"]
    elif state == tasks.NEEDS_INPUT and research.has_findings(rec):
        kind = "findings"
        line = (f"yours to do: {needs['action']}" if needs.get("action") else
                _goal_line(rec) or "research finished; read its findings")
        acts = (["release"] if needs.get("release") else []) + ["close", "dig", "dismiss"]
    elif state == tasks.NEEDS_INPUT:
        kind = "question"
        if needs.get("action"):
            line = f"yours to do: {needs['action']}" + (f" — {needs['why']}" if needs.get("why") else "")
        else:
            line = _event_why(rec) or "waiting for your answer"
        acts = ((["release"] if needs.get("release") else [])
                + (["resolve"] if needs.get("action") else []) + ["rework", "dismiss"])
    elif state == tasks.FAILED:
        kind = "failed"
        line = _event_why(rec) or "stopped with no reason recorded"
        no_retry = tasks.no_retry(rec, by_id)
        acts = ([] if no_retry else ["retry"]) + ["dismiss"]
    elif state in (tasks.DONE, tasks.CANCELLED):
        landing = (rec.get("result") or {}).get("landing") or {}
        row = unmerged.get(tid)
        # Only with a branch the survey still counts, and not one handed on to
        # a task that took it over (that task answers for it now). A branch
        # living only on a remote counts: Land restores the local branch from
        # it (branches.restore_from_remote), and Drop marks it discarded.
        if not row or landing.get("reworked_by"):
            return None
        if row.get("stranded"):
            # Nothing lands this on its own -- an unreviewed role's work, or a
            # dismissed or superseded task's -- so it is a decision: throw it
            # away, or hand it to an implementor whose work is reviewed.
            kind = "stranded"
            n = row.get("commits")
            size = ("unmeasured commits" if n is None
                    else f"{n} commit{'' if n == 1 else 's'}")
            where = (f"{row.get('remote')}/" if row.get("local") is False
                     and row.get("remote") else "")
            line = f"{row.get('why') or 'not landed'} — {size} on {where}{row.get('branch')}"
            acts = ["refile", "drop"]
        elif state == tasks.DONE and merge.needs_a_person(landing):
            # A landing git refused, on a branch still here to land.
            kind = "landing"
            line = f"not landed ({landing.get('stage') or '?'})" + (
                f" — {landing.get('detail')}" if landing.get("detail") else "")
            acts = ["land", "drop"]
        else:
            return None
    else:
        return None
    if not tasks.on_board(rec):
        return None
    # A reviewer is filed under no project; it belongs to its parent's.
    project = rec.get("project") or (by_id.get(rec.get("parent") or "", {}).get("project")
                                     if rec.get("role") == "reviewer" else "") or ""
    rec_ = tasks.recommendation_for(rec)
    if rec_ and rec_["action"] not in acts:
        rec_ = None                           # for a button this card does not have
    section, waits = section_of(kind, rec, by_id, unmerged.get(tid))
    card = plain.for_item(rec, kind, project)
    if section != "do":
        # A step left on a decision (a branch's git recipe, a release) is the
        # agent's wording, not a step of yours: no steps, and before a card
        # is written, the kind's own words only.
        card = plain.fallback(kind, project) if card["pending"] else {**card, "steps": []}
    if section == "fyi" and card["pending"]:
        card = {**plain.fallback("waiting", project), "why": waits[:1].upper() + waits[1:] + "."}
    return {
        "kind": kind, "label": KIND_LABEL[kind], "id": tid, "state": state,
        "role": rec.get("role") or "", "project": project,
        "title": _clip(rec.get("title") or rec.get("goal") or tid, 120),
        "line": _clip(line), "actions": acts, "recommendation": rec_,
        "round": research.round_of(rec),
        "needs_user": needs or None,
        "thread": rec.get("thread") or "",
        "thread_link": slacklinks.for_key(rec.get("thread") or ""),
        # When it came to need you: not its last write, which a
        # recommendation (or any note on it) would bump to the top.
        "at": tasks.entered(rec),
        "section": section, "waits": waits,
        # The card's three plain sentences (plain.py): cached on the task,
        # or the kind's own until one is written (`pending`).
        "plain": card,
    }


def plan_item(plan: dict | None) -> dict | None:
    """The operator's live ops plan, as one item: the dashboard draws it as
    the plan's card (its entries ticked or not, Run all, Run selected, Not
    now), whose buttons answer it as your typed reply would (bot.handle_plan)."""
    if not plan or plan.get("answered"):
        # Answered (yes, no, or some of it): no later message answers it
        # (OperatorState.answer_plan), so its buttons would answer nothing.
        return None
    left = [e for e in plan.get("entries") or [] if not e.get("used")]
    if not left:
        return None
    steps = [" ".join([e.get("name") or "?", *map(str, e.get("args") or [])]) for e in left]
    return {"kind": "plan", "label": KIND_LABEL["plan"], "id": str(plan.get("id") or ""),
            "state": "", "role": "", "project": OPERATOR,
            "title": f"The operator's plan: {len(left)} step{'' if len(left) == 1 else 's'}",
            "line": _clip("; ".join(f"{e.get('n')}. {s}" for e, s in zip(left, steps))),
            "steps": steps, "entries": [{"n": e.get("n"), "command": s} for e, s in zip(left, steps)],
            "actions": ["run-all", "run-selected", "not-now"], "recommendation": None,
            "round": "", "needs_user": None, "thread": plan.get("thread") or "",
            "thread_link": slacklinks.for_key(plan.get("thread") or ""),
            "at": plan.get("at") or 0, "section": "decide", "waits": "",
            "plain": {"what": f"The operator wants to run {len(left)} maintenance "
                              f"step{'' if len(left) == 1 else 's'} on the mini.",
                      "why": "Each step changes something live, so it waits for your yes.",
                      "ignored": "Nothing in it runs; the plan expires after a day.",
                      "steps": [], "pending": False}}


def decision_items(rows, operator_thread: str = "", registry: dict | None = None) -> list[dict]:
    """A health check that names a decision of yours ("decide: …"): yours to
    make, so on the list -- with nothing to press but Discuss, since what is
    decided is said to the operator, not done by a button."""
    out = []
    for r in rows or ():
        owner = health.decision(r, registry)
        if not owner:
            continue
        slug, check = r.get("project") or "", r.get("check") or ""
        out.append({"kind": "decision", "label": KIND_LABEL["decision"],
                    "id": f"health:{slug}:{check}", "state": r.get("status") or "",
                    "role": "", "project": slug,
                    "title": _clip(f"{check}: {r.get('summary') or r.get('status') or ''}", 120),
                    "line": _clip(f"decide: {owner}"),
                    "actions": ["discuss"] if operator_thread else [],
                    "recommendation": None, "round": "", "needs_user": None,
                    "thread": operator_thread,
                    "thread_link": slacklinks.for_key(operator_thread) if operator_thread else "",
                    "at": r.get("last_changed") or r.get("checked_at") or 0,
                    "section": "decide", "waits": "",
                    "plain": {"what": _clip(f"A health check on {slug or 'the mini'} needs a "
                                            f"decision from you: {owner}".replace("`", ""), plain.WHAT_MAX),
                              "why": _clip(f"It reads: {r.get('summary') or r.get('status') or 'not passing'}"
                                           .replace("`", "")),
                              "ignored": "The check keeps reporting it every day until it is decided.",
                              "steps": [], "pending": False}})
    return out


def _order(item: dict) -> tuple:
    return (URGENCY.get(item["kind"], 9), -(item.get("at") or 0), item.get("id") or "")


def build(records, *, unmerged_rows=(), plan: dict | None = None, health_rows=(),
          operator_thread: str = "", project_titles: dict | None = None,
          registry: dict | None = None, shelved=(), snoozes: dict | None = None,
          now: float | None = None) -> dict:
    """What waits on you: {sections, groups, count, fyi, snoozed, shelved,
    operator_thread}.

    `sections` is Decide, Do and FYI in that order (section_of), each
    {name, title, says, count, items}, the most urgent item first, newest
    first among equals; `groups` is the same items by project (a project's
    page lists its own). `count` -- the badge -- is Decide and Do: FYI is
    shown with its own count (`fyi`) but is not yours to move yet. Snoozed
    items (`snoozes`, Later) are left out of all of those and listed in
    `snoozed`, each with its snooze. `project_titles` is {slug: title}.
    `shelved` is the archived projects' slugs: their items are left out --
    archiving is how you say a project no longer needs you -- and only
    counted, so the page can say how many it is not showing."""
    now = time.time() if now is None else now
    records = list(records)
    by_id = {r.get("id"): r for r in records}
    unmerged = {u.get("id"): u for u in unmerged_rows or ()}
    items = [i for i in (_task_item(r, by_id, unmerged) for r in records) if i]
    p = plan_item(plan)
    if p:
        items.append(p)
    items += decision_items(health_rows, operator_thread, registry)
    shelved = set(shelved or ())
    hidden = [i for i in items if i["project"] in shelved]
    items = [i for i in items if i["project"] not in shelved]
    titles = dict(project_titles or {})
    for it in items:
        slug = it["project"] or UNFILED
        it["project_title"] = ("Operator" if slug == OPERATOR else "Unfiled" if slug == UNFILED
                               else titles.get(slug) or slug)
        it["counted"] = it["section"] in COUNTED
        it["fp"] = fingerprint(it)
    away = []
    for it in items:
        sz = snoozed(it, snoozes or {}, now)
        if sz:
            away.append({**it, "snooze": {k: sz.get(k) for k in ("for", "until", "at")}})
    gone = {a["id"] for a in away}
    items = [i for i in items if i["id"] not in gone]
    items.sort(key=_order)
    groups: dict = {}
    for it in items:
        groups.setdefault(it["project"] or UNFILED, []).append(it)
    out = [{"project": slug, "title": its[0]["project_title"], "items": its}
           for slug, its in groups.items()]
    out.sort(key=lambda g: (min(URGENCY.get(i["kind"], 9) for i in g["items"]),
                            -max(i.get("at") or 0 for i in g["items"]), g["title"].lower()))
    sections = []
    for name in SECTIONS:
        its = [i for i in items if i["section"] == name]
        sections.append({"name": name, "title": SECTION_TITLE[name], "says": SECTION_SAYS[name],
                         "count": len(its), "items": its})
    away.sort(key=_order)
    return {"sections": sections, "groups": out,
            "count": sum(1 for i in items if i["counted"]),
            "fyi": sum(1 for i in items if not i["counted"]),
            "snoozed": away, "shelved": len(hidden), "operator_thread": operator_thread}
