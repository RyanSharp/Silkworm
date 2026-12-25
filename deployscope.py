"""Which of the two services a change needs restarting.

The bot and the dashboard are two processes (launchd's com.silkworm.bot and
com.silkworm.viz) running one pinned checkout (live.py). A deploy restarted
both, and restarting the bot meant waiting -- for hours, sometimes -- for
every turn to end. Most of what lands is the dashboard's: visualizer.py, the
page inside it, its assets. None of that is anything the bot runs, so none of
it needs the bot restarted. This says, for the files a deploy would change,
whether the bot runs any of them.

"Runs" is read from the code, not from a list someone has to keep: a module
is the dashboard's alone when visualizer.py imports it (directly or through
another) and nothing else in the checkout does. Everything is the bot's
unless shown otherwise -- a file this cannot place is a reason to restart the
bot, never a reason not to:

- the dashboard's: assets/, visualizer.py, and modules only it imports;
- nobody's: tests/, docs/, bin/ (the CLI runs from the main checkout, never
  the pinned one), markdown, .gitignore;
- the bot's: everything else -- a module anything else imports, a script the
  bot runs by path, a config file, a deleted module.

Stdlib only: `silkworm deploy` imports it, and so does the bot, which checks
a dashboard-only deploy's claim for itself before reporting the new revision.
"""

from __future__ import annotations

import ast
import subprocess
from pathlib import Path

VIZ = "viz"
BOT = "bot"
NONE = "none"

#: What neither process runs from the pinned checkout.
NEUTRAL_DIRS = ("tests/", "docs/", "bin/")
NEUTRAL_NAMES = (".gitignore",)
#: The dashboard's own files, whatever their kind.
VIZ_DIRS = ("assets/",)
VIZ_ENTRY = "visualizer.py"


def _imports(source: str) -> set:
    """Top-level module names a source imports anywhere in it (function-level
    imports too: the bot imports lazily all over)."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {"*"}             # cannot read it: assume it imports anything
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out |= {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and not node.level and node.module:
            out.add(node.module.split(".")[0])
    return out


def modules(tree) -> dict:
    """{module name: names it imports} for the top-level .py files of a
    checkout."""
    tree = Path(tree)
    out = {}
    for path in sorted(tree.glob("*.py")):
        try:
            out[path.stem] = _imports(path.read_text(errors="replace"))
        except OSError:
            out[path.stem] = {"*"}
    return out


def _closure(roots, mods: dict) -> set:
    seen, todo = set(), list(roots)
    while todo:
        m = todo.pop()
        if m in seen or m not in mods:
            continue
        seen.add(m)
        deps = mods[m]
        if "*" in deps:
            todo.extend(mods)            # unreadable: it could import any of them
        else:
            todo.extend(deps)
    return seen


def viz_only_modules(mods: dict) -> set:
    """Modules visualizer.py reaches that nothing outside its reach imports."""
    entry = VIZ_ENTRY[:-3]
    if entry not in mods:
        return set()
    # One module that cannot be read could import anything, and be imported
    # by the bot through anything: no module is then known to be the
    # dashboard's alone. (Expanding it inside the dashboard's closure instead
    # would swallow every module into it, bot.py included, and leave the
    # bot's side empty -- everything "dashboard-only".)
    if any("*" in deps for deps in mods.values()):
        return set()
    viz = _closure([entry], mods)
    others = _closure([m for m in mods if m not in viz], mods)
    return viz - others


def classify(paths, tree) -> dict:
    """Which process `paths` (repo-relative, as git names them) need
    restarted, read against the checkout at `tree` (the revision being
    deployed). {"scope": "viz"|"bot"|"none", "bot": [...], "viz": [...]}:
    "bot" when any of them is the bot's, else "viz" when any is the
    dashboard's, else "none"."""
    tree = Path(tree)
    mods = modules(tree)
    viz_mods = viz_only_modules(mods)
    bot, viz = [], []
    for p in paths:
        p = str(p).strip()
        if not p:
            continue
        if p.startswith(NEUTRAL_DIRS) or p.endswith(".md") or p in NEUTRAL_NAMES:
            continue
        if p.startswith(VIZ_DIRS):
            viz.append(p)
        elif "/" not in p and p.endswith(".py") and p[:-3] in viz_mods \
                and (tree / p).exists():
            viz.append(p)
        else:
            bot.append(p)
    scope = BOT if bot else (VIZ if viz else NONE)
    return {"scope": scope, "bot": bot, "viz": viz}


def changed(repo, a: str, b: str) -> list | None:
    """Files that differ between commits `a` and `b`, or None when git
    cannot say (an unknown commit, no repository) -- which callers must take
    as "the bot's", not as "nothing"."""
    if not a or not b:
        return None
    try:
        r = subprocess.run(["git", "-C", str(repo), "diff", "--name-only", "--no-renames",
                            f"{a}..{b}"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    return [line for line in r.stdout.splitlines() if line.strip()]


def between(repo, a: str, b: str, tree=None) -> dict:
    """classify() for what changed from `a` to `b`, read against `tree` (the
    checkout at `b`; `repo` when not given). Unanswerable is the bot's."""
    files = changed(repo, a, b)
    if files is None:
        return {"scope": BOT, "bot": [], "viz": [], "files": None,
                "why": f"could not compare {a[:8] or '?'} with {b[:8] or '?'}"}
    out = classify(files, tree or repo)
    out["files"] = files
    return out
