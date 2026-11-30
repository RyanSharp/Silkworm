"""Finding the `claude` process backing a session.

`pgrep -f` is the obvious tool and it does not work here: Silkworm passes a
large --append-system-prompt, and pgrep silently fails to match these processes
at all (on macOS it cannot even find them by name). Scanning `ps` output finds
them reliably, so that is what we use.

A substring match alone is not enough: a shell that merely mentions the session
id (and whose environment mentions ~/.claude) looks identical to the real
thing. So we require the executable itself to be `claude`, not just any command
line containing the word.
"""

import os
import subprocess


def session_pids(session_id: str) -> list[int]:
    """PIDs of `claude` processes running the given session."""
    if not session_id:
        return []
    try:
        out = subprocess.run(["ps", "-eww", "-o", "pid=,command="],
                             capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return []
    me, pids = os.getpid(), []
    for line in out.splitlines():
        pid_s, _, cmd = line.strip().partition(" ")
        if not pid_s.isdigit() or int(pid_s) == me or session_id not in cmd:
            continue
        exe = cmd.split(" ", 1)[0]
        if os.path.basename(exe) != "claude":  # not a shell that merely mentions it
            continue
        pids.append(int(pid_s))
    return pids


def session_alive(session_id: str) -> bool:
    return bool(session_pids(session_id))


def alive_sessions(session_ids) -> set[str]:
    """Which of these sessions have a live `claude` process — one ps call.

    The dashboard asks about every thread on every poll; doing that one
    session at a time would fork ps per thread per poll.
    """
    wanted = {s for s in session_ids if s}
    if not wanted:
        return set()
    try:
        out = subprocess.run(["ps", "-eww", "-o", "pid=,command="],
                             capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return set()
    me, live = os.getpid(), set()
    for line in out.splitlines():
        pid_s, _, cmd = line.strip().partition(" ")
        if not pid_s.isdigit() or int(pid_s) == me:
            continue
        if os.path.basename(cmd.split(" ", 1)[0]) != "claude":
            continue
        for sid in wanted - live:
            if sid in cmd:
                live.add(sid)
    return live


LSOF = "/usr/sbin/lsof"


def claude_pids() -> list[int] | None:
    """Every live `claude` process's pid, or None if ps could not be run."""
    try:
        out = subprocess.run(["ps", "-eww", "-o", "pid=,command="],
                             capture_output=True, text=True, timeout=10)
    except Exception:
        return None
    if out.returncode != 0:
        return None
    me, pids = os.getpid(), []
    for line in out.stdout.splitlines():
        pid_s, _, cmd = line.strip().partition(" ")
        if not pid_s.isdigit() or int(pid_s) == me:
            continue
        if os.path.basename(cmd.split(" ", 1)[0]) == "claude":
            pids.append(int(pid_s))
    return pids


def claude_cwds() -> dict[int, str] | None:
    """{pid: working directory} of every live `claude` process.

    None when that cannot be told, which a caller deciding whether a checkout
    is free must read as "maybe not". By pid, from ps, rather than `lsof -c
    claude`: on macOS the process's name is its version ("2.1.325"), so
    lsof's name filter finds none of them -- the same trap as pgrep above.
    """
    pids = claude_pids()
    if pids is None:
        return None
    if not pids:
        return {}
    try:
        out = subprocess.run([LSOF, "-a", "-p", ",".join(map(str, pids)),
                              "-d", "cwd", "-Fpn"],
                             capture_output=True, text=True, timeout=20)
    except Exception:
        return None
    # lsof exits 1 when one of the pids has gone since ps: still a good answer
    # for the rest. Nothing at all on stdout with a failure is not one.
    if out.returncode != 0 and not out.stdout.strip():
        return None
    cwds, pid = {}, None
    for line in out.stdout.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            pid = int(line[1:])
        elif line.startswith("n") and pid is not None:
            cwds[pid] = line[1:]
    return cwds
