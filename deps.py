"""Work that waits for another task's work to land, instead of building on it.

On 2026-12-12 three trader tasks were stranded. Phase 1 (tsk_232a7bed61)
copied commits off a research task's branch, which can never land because a
research task is never reviewed; Phases 2+4 (tsk_d75546e006) and 3
(tsk_bf49d14096) each copied Phase 1's commits onto their own branches. Every
landing was then refused as "stacked" (bot.stacked_refusal) and every Approve
failed. The refusal is right -- landing a branch lands what it carries -- but
it came after the work, not before it.

So a task that needs another's unlanded code does not start until that code is
on the base. Its branch is then cut from the base like any other
(worktrees.create), with the code it needed already there. The record holds
the ids in `waits_for`; the queue does not claim a task while any of them is
`outstanding`.

Pure functions over task records, so they can be tested without a store.
"""

from __future__ import annotations

import re

import roles

TASK_ID = re.compile(r"\btsk_[0-9a-f]{10}\b")

#: A dependency's own landing record saying its work is already on the base,
#: so there is nothing of it left to wait for.
_NOTHING = ("nothing-to-land",)


def landed(rec: dict) -> bool:
    """Whether a task's work is on its base: landed, or nothing to land."""
    result = rec.get("result") or {}
    if result.get("landed"):
        return True
    return ((result.get("landing") or {}).get("stage") or "") in _NOTHING


def can_land(rec: dict) -> bool:
    """Whether waiting for this task could ever end in its work landing.

    Only a role that goes through review has work a landing is built for
    (bot.unreviewed_role); a research or assistant branch never lands, and
    waiting on it would be waiting for ever. Nor a task that was cancelled:
    its work was thrown away.
    """
    return (roles.needs_review(rec.get("role") or "assistant")
            and rec.get("state") != "cancelled")


def current(dep: dict | None, get) -> dict | None:
    """The task that holds `dep`'s work now: itself, or the catch-up rework
    its landing handed the branch to (bot.rework_finished, `reworked_by`),
    followed to the end. A conflicting landing leaves the original task
    unlanded for good; it is the catch-up whose landing brings the work in."""
    seen = set()
    while dep is not None and dep.get("id") not in seen:
        seen.add(dep.get("id"))
        nxt = ((dep.get("result") or {}).get("landing") or {}).get("reworked_by")
        if not nxt or get(nxt) is None:
            return dep
        dep = get(nxt)
    return dep


def outstanding(rec: dict, get) -> list[str]:
    """The ids in `rec`'s waits_for whose work has not landed yet.

    `get(id)` returns a task record or None. A dependency that no longer
    exists, or that can no longer land, is not waited for: the wait would
    never end, and the task is better run from the base without it -- its
    run is told what it waited for (wait_note) and that it did not come.
    """
    left = []
    for tid in rec.get("waits_for") or []:
        dep = current(get(tid), get)
        if dep is None or landed(dep) or not can_land(dep):
            continue
        left.append(tid)
    return left


def cycle(self_id: str, wanted: list, get) -> str:
    """A task in `wanted` that already waits, directly or not, on `self_id`;
    "" if none. Waiting on it would leave both queued for ever."""
    if not self_id:
        return ""
    for start in wanted:
        stack, seen = [start], set()
        while stack:
            tid = stack.pop()
            if tid in seen:
                continue
            seen.add(tid)
            if tid == self_id:
                return start
            stack += list((get(tid) or {}).get("waits_for") or [])
    return ""


def refusal(tid: str, dep: dict | None, project: str, self_id: str = "") -> str:
    """Why a task may not wait for `tid`, or "" if it may."""
    if not TASK_ID.fullmatch(tid or ""):
        return f"{tid!r} is not a task id"
    if tid == self_id:
        return "a task cannot wait for itself"
    if dep is None:
        return f"no task {tid}"
    if project and (dep.get("project") or "") != project:
        return f"{tid} is in {dep.get('project') or 'no project'}, not {project}"
    if not roles.needs_review(dep.get("role") or "assistant"):
        return (f"{tid} is a {dep.get('role') or 'assistant'} task, whose branch is "
                "never reviewed and so never lands; copy what you need from it "
                "into your own commits (git show <branch>:<path>), or refile its "
                "change as an implementor task and wait for that")
    if dep.get("state") == "cancelled":
        return f"{tid} was cancelled; its work will not land"
    return ""


def mentioned(goal: str, get, project: str, self_id: str = "") -> list[str]:
    """Task ids a goal names whose work has not landed and still can.

    A goal that says "builds on tsk_x" needs tsk_x's code. Only tasks in the
    same project, of a role that lands, and not landed yet: naming a research
    task that informed it, or work already merged, is no reason to wait.
    """
    out = []
    for tid in TASK_ID.findall(goal or ""):
        if tid in out or tid == self_id:
            continue
        dep = get(tid)
        if (dep is None or refusal(tid, dep, project, self_id)
                or landed(current(dep, get))):
            continue
        out.append(tid)
    return out


def wait_note(rec: dict, get) -> str:
    """What a run that waited is told about it, or "" if it waited for nothing."""
    ids = rec.get("waits_for") or []
    if not ids:
        return ""
    came = [t for t in ids if get(t) is not None and landed(current(get(t), get))]
    gone = [t for t in ids if t not in came]
    lines = [f"This task waited for {', '.join(ids)} to land before starting."]
    if came:
        lines.append(f"{', '.join(came)} landed, so its code is on the base your "
                     "branch was cut from.")
    if gone:
        lines.append(f"{', '.join(gone)} did not land and will not (cancelled, "
                     "gone, or a role that never lands): build without it, and "
                     "do not copy its commits.")
    return " ".join(lines)

