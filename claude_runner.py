"""Headless Claude Code invocation with stream-json parsing.

Runs `claude -p --output-format stream-json --verbose` as a subprocess and
surfaces events as they arrive: session init (session_id), tool activity
(for progress updates), and the final result (text + cost + duration).
"""

import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("silkworm.runner")


#: The reply for a turn that succeeded and said nothing.
NO_OUTPUT = "(no output)"

#: How long after a result a message written into the run may go untaken
#: before the input is closed regardless (RunHandle.close_input). The CLI
#: takes one at once, as the next turn starts. Closing does not drop it: it
#: is already in the pipe, and the CLI may still read it before the end of
#: input. Only the run ending without its echo does (RunHandle.drop_waiting).
ECHO_GRACE_S = 30.0


class ClaudeError(Exception):
    pass


class ClaudeStopped(ClaudeError):
    """Turn was killed by an explicit !stop."""


class ClaudeTimeout(ClaudeError):
    """Turn exceeded its time budget and was killed.

    Distinct from a plain ClaudeError because it says nothing about whether the
    session is still valid — callers must not discard the session over one.
    """


@dataclass
class TurnResult:
    text: str = ""
    session_id: str | None = None
    cost_usd: float = 0.0
    duration_ms: int = 0
    num_turns: int = 0
    #: Background work (agents, background shells) the turn started that was
    #: still running when the run ended -- and so ended with it: the CLI
    #: stops its own background children when it exits. A wake-up on
    #: 2026-12-22 launched a deploy agent, replied "I'll report when it's
    #: live", and the agent was cut off ten minutes later with nothing
    #: scheduled to notice (followthrough.py). One description each.
    background_left: list = field(default_factory=list)


class Injection:
    """A message written into a running turn (RunHandle.inject).

    `state` is PENDING until the CLI says it took the message (`TAKEN`: its
    --replay-user-messages echo arrived, so the session holds it and the run
    answers it) or the run ended without taking it (`DROPPED`: the caller
    sends it the ordinary way, as a turn of its own). Exactly one of those,
    once; `done` is set when it is decided.

    `answered` says whether the run's reply answers it: a successful result
    followed it, and the run ended with a reply. Per message, not per run: a
    further turn that fails leaves unanswered only what it was answering, not
    the messages earlier results already answered. Final once the run's
    handle has `ended`.
    """
    PENDING, TAKEN, DROPPED = "pending", "taken", "dropped"

    def __init__(self, text: str):
        self.text = text
        self.at = time.time()
        self.state = Injection.PENDING
        self.done = threading.Event()
        self.answered = False

    def _settle(self, state: str) -> None:
        if self.state == Injection.PENDING:
            self.state = state
            self.done.set()

    def wait(self, timeout: float | None = None) -> str:
        self.done.wait(timeout)
        return self.state


@dataclass
class RunHandle:
    """Lets another thread stop a running turn -- and, for a turn started
    `interactive`, hand it another message while it runs (inject)."""
    proc: subprocess.Popen
    stopped: bool = field(default=False)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    #: Whether this run reads more messages from stdin (stream-json input).
    interactive: bool = field(default=False)
    #: Messages written and not yet taken, oldest first.
    _waiting: list = field(default_factory=list)
    #: Input closed: nothing more can be written. Set once, under _lock.
    _closed: bool = field(default=False)
    #: Held for writing to or closing stdin, and for nothing else: a write
    #: blocked on a full pipe must never stop the reader settling messages
    #: (it takes only _lock), or the CLI, blocked writing to a reader that
    #: waits on that lock, never drains its stdin.
    _io: threading.Lock = field(default_factory=threading.Lock)
    #: Set as run_turn returns or raises; `ok` says whether everything the
    #: run took was answered -- a message taken by a run that then failed,
    #: or whose own further turn failed, was not. Each taken message's own
    #: outcome is its Injection.answered (bot.inject_into_turn).
    ended: threading.Event = field(default_factory=threading.Event)
    ok: bool = field(default=False)
    #: Background work the CLI says is still going (its
    #: `background_tasks_changed` events): agents, background shells. While
    #: any is, a turn that has answered is not over -- the CLI stays up and
    #: runs a further turn when each finishes -- so its input stays open and
    #: a message sent meanwhile goes into it.
    background: int = field(default=0)
    #: Why the input was closed, for refusal().
    _closed_why: str = field(default="")
    #: The run's record in the spool (write_run), when its output goes to a
    #: file a restarted bot can read: what makes the run adoptable. None for
    #: a run read from a pipe, which dies with the process reading it.
    spool: dict | None = field(default=None)
    #: Taken over from a previous process (run_turn's `adopt`).
    adopted: bool = field(default=False)

    def inject(self, text: str) -> "Injection | None":
        """Write `text` into the running turn as a new user message. None when
        it cannot take one -- not an interactive run, or its input is already
        closed (the turn is finishing, or over) -- and the caller queues the
        message as before. Under the same lock as close_input, so a message is
        either written before the input closes, and then answered by this
        run, or refused; never written into a run that will not read it."""
        if not self.interactive or not (text or "").strip():
            return None
        with self._lock:
            if self._closed or self.stopped or self._exited():
                return None
            inj = Injection(text)
            # Waiting before it is written: from here a clean close_input
            # refuses, so the input stays open for it.
            self._waiting.append(inj)
        with self._io:
            try:
                if self._closed:        # a forced close got in first
                    raise ValueError("input closed")
                _write_message(self.proc.stdin, text)
            except (OSError, ValueError):
                with self._lock:
                    if inj in self._waiting:
                        self._waiting.remove(inj)
                    gone = inj.state == Injection.PENDING
                    inj._settle(Injection.DROPPED)
                # Never written: the caller sends it the ordinary way.
                return None if gone else inj
        return inj

    def refusal(self) -> str:
        """Why inject would refuse a message now, in words for the person
        whose message it is ("" if it would take one)."""
        if not self.interactive:
            return "the running turn does not take messages sent in"
        if self.stopped:
            return "the running turn is being stopped"
        if self._exited():
            return "the running turn has just ended"
        if self._closed:
            return self._closed_why or "the running turn has answered and is finishing"
        return ""

    def _taken(self, text: str) -> "Injection | None":
        """The CLI echoed a message back: it took it. Settles the oldest
        waiting message with exactly that text, and returns it."""
        with self._lock:
            for inj in self._waiting:
                if inj.text.strip() == (text or "").strip():
                    self._waiting.remove(inj)
                    inj._settle(Injection.TAKEN)
                    return inj
        return None

    def close_input(self, force: bool = False, why: str = "") -> bool:
        """Close stdin -- the run ends once it has answered what it holds.
        Unless `force`, only when nothing written is still waiting to be
        taken: such a message will be answered by a further turn of this run,
        so its input must stay open until then. Returns whether it closed.

        With `force`, it closes all the same, but what is still waiting stays
        waiting: it was written, so it sits in the pipe ahead of the end of
        input and the CLI may yet read it and answer it as a further turn.
        Its echo still settles it TAKEN; only the run ending without one
        drops it (drop_waiting) -- dropping it here would send it again
        while the run also answered it."""
        with self._lock:
            if self._waiting and not force:
                return False
            first = not self._closed
            self._closed = True
            if first:
                self._closed_why = why
        if first:
            with self._io:
                try:
                    self.proc.stdin.close()
                except Exception:
                    pass
        return True

    def drop_waiting(self) -> None:
        """The run is over: whatever was written and never taken goes back
        to its sender, to be sent the ordinary way. Only once the child is
        gone and its output read -- before then it may still take one."""
        with self._lock:
            if not self._closed:
                self._closed_why = "the running turn has just ended"
            self._closed = True
            for inj in self._waiting:
                inj._settle(Injection.DROPPED)
            self._waiting.clear()

    def stop(self, grace: float = 5.0) -> None:
        """Stop the turn, escalating to SIGKILL if SIGTERM is ignored.

        A child that ignores SIGTERM stays alive with the output pipe open, so
        the reader blocks forever and the thread's lock is never released --
        every later message in that thread queues behind it indefinitely. The
        escalation is what guarantees the turn actually ends.
        """
        self.stopped = True             # no lock: a stop must never wait
        if not self._signal(signal.SIGTERM):
            return
        deadline = time.time() + grace
        while time.time() < deadline:
            if self._exited():
                return
            time.sleep(0.2)
        log.warning("pid %s ignored SIGTERM after %.0fs — sending SIGKILL",
                    self.proc.pid, grace)
        self._signal(signal.SIGKILL)

    def _signal(self, sig) -> bool:
        try:
            os.killpg(os.getpgid(self.proc.pid), sig)
            return True
        except (ProcessLookupError, PermissionError, OSError):
            return False

    def _exited(self) -> bool:
        try:
            return self.proc.poll() is not None
        except Exception:
            return False


def _unwritten(handle: "RunHandle", err: OSError) -> None:
    """The prompt could not be written: the child is already gone. Stopped
    before it was (a cancel that landed as the run started) or died at once;
    either way the run's output says which -- ClaudeStopped, or "exited
    without a result" with its stderr -- not a bare BrokenPipeError."""
    if not handle.stopped:
        log.warning("could not write the prompt to pid %s: %s", handle.proc.pid, err)


# --- the spool: runs a restarted bot can take over ------------------------------
#
# A run spooled to disk is three files in the spool directory, named by the
# run's id: `<id>.json`, its record (written once the child exists, removed
# once its output has been read to the end), and `<id>.out` / `<id>.err`, the
# child's stdout and stderr. A record still there at startup is a run the
# previous process never finished reading: the child may still be working, or
# may have finished while nobody was there -- either way its whole output is
# in the file, and reading it from the start gives exactly what the previous
# process would have had (adopt).

#: How often a tail looks for more output once it has caught up.
TAIL_POLL_S = 0.1
#: How often an adopted child is checked to still be the run's own process
#: (its pid could otherwise be handed to something else once it has exited).
ADOPT_CHECK_S = 10.0


def write_run(spool_dir, rec: dict) -> dict:
    """Write a run's record, readable by this user only: it can carry what
    the run needs to be taken over, the turn's grant included."""
    rec = dict(rec)
    path = Path(spool_dir) / f"{rec['id']}.json"
    rec["path"] = str(path)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(rec, f)
    os.replace(tmp, path)
    return rec


def remove_run(rec: dict) -> None:
    """Forget a run: its record first, so nothing finds a record whose output
    has gone, then its output."""
    for key in ("path", "out", "err"):
        try:
            if rec.get(key):
                os.unlink(rec[key])
        except FileNotFoundError:
            pass
        except OSError:
            log.warning("could not remove %s", rec.get(key))


def sweep_strays(spool_dir, keep=()) -> int:
    """Remove output files no record names (a bot that died between starting
    a child and recording it, or a record that was dropped by hand). Only
    when nothing in this process can be writing them -- at startup, before
    any turn -- with `keep` any outputs to spare besides those a record names.
    Returns how many files went."""
    keep = {str(k) for k in keep}
    gone = 0
    try:
        # A record that cannot be read is left for a person, with its output.
        named = {p.stem for p in Path(spool_dir).glob("*.json")}
        paths = list(Path(spool_dir).glob("*.out")) + list(Path(spool_dir).glob("*.err"))
    except OSError:
        return 0
    for path in paths:
        if str(path) in keep or path.stem in named:
            continue
        try:
            path.unlink()
            gone += 1
        except OSError:
            pass
    return gone


def list_runs(spool_dir) -> list[dict]:
    """Every run record in the spool, oldest first. An unreadable one is
    skipped (and left for a person), never a reason to adopt nothing."""
    out = []
    try:
        paths = sorted(Path(spool_dir).glob("*.json"))
    except OSError:
        return []
    for path in paths:
        try:
            rec = json.loads(path.read_text())
        except (OSError, ValueError):
            log.warning("unreadable run record %s", path)
            continue
        if isinstance(rec, dict) and rec.get("id") and rec.get("out"):
            rec["path"] = str(path)
            out.append(rec)
    return sorted(out, key=lambda r: r.get("started") or 0)


def _command(pid: int) -> str | None:
    """The command line of `pid`; "" when it has none (gone), None when ps
    could not be asked."""
    try:
        r = subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(pid)],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.strip()


def run_alive(rec: dict) -> bool:
    """Whether the run's child is still going: its pid is alive and is still
    the run's own process -- its session id on its command line -- not a
    later process the OS gave the number to."""
    pid = int(rec.get("pid") or 0)
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except OSError:
        return False
    cmd = _command(pid)
    if cmd is None:
        return True             # cannot tell: a live pid is taken at its word
    return bool(cmd) and (not rec.get("session") or rec["session"] in cmd)


class AdoptedProc:
    """Popen's surface, for a child some earlier process started: it can be
    watched and signalled, never waited on (it is not ours), and its exit
    status is not known."""

    def __init__(self, rec: dict, clock=time.monotonic):
        self.rec = rec
        self.pid = int(rec.get("pid") or 0)
        self.returncode = None
        self.stdin = self.stdout = self.stderr = None
        self._gone = not run_alive(rec)
        self._clock = clock
        self._checked = clock()

    def poll(self):
        if self._gone:
            return -1
        try:
            os.kill(self.pid, 0)
        except ProcessLookupError:
            self._gone = True
        except PermissionError:
            pass
        except OSError:
            self._gone = True
        if not self._gone and self._clock() - self._checked >= ADOPT_CHECK_S:
            self._checked = self._clock()
            self._gone = not run_alive(self.rec)
        return -1 if self._gone else None

    def wait(self, timeout=None):
        deadline = None if timeout is None else time.monotonic() + timeout
        while self.poll() is None:
            if deadline is not None and time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired("claude", timeout)
            time.sleep(TAIL_POLL_S)
        return -1


def _tail(path, alive, sleep: float = TAIL_POLL_S):
    """The lines of a file still being written, as they are written, until
    the writer has exited and everything it wrote has been read. A line is
    handed on only once its newline is there; what the writer left without
    one at the end is handed on as it stands."""
    buf = ""
    with open(path, "r", errors="replace") as f:
        while True:
            chunk = f.readline()
            if chunk:
                buf += chunk
                if buf.endswith("\n"):
                    yield buf
                    buf = ""
                continue
            if not alive():
                buf += f.read()     # all the writer wrote before it went
                for line in buf.splitlines(True):
                    yield line
                return
            time.sleep(sleep)


def _read_text(path) -> str:
    try:
        return Path(path).read_text(errors="replace")
    except OSError:
        return ""


def _read_run(prompt: str, *, adopt: dict, timeout: int, idle_timeout: int, on_init,
              on_activity, on_start, on_text, clock, poll) -> TurnResult:
    """Take over a run a previous process started (run_turn's `adopt`).

    Its output is read from the start of its file, so everything the old
    reader saw is seen again -- the session's init, every tool call, every
    result -- and the result is the run's whole answer, exactly once. It
    takes no message sent in (its input was the old process's pipe, gone
    with it, so the CLI finishes the turn it is on and ends), and a stop
    signals its process group as for any run.
    """
    proc = AdoptedProc(adopt, clock=clock)
    handle = RunHandle(proc, interactive=False)
    handle.spool = adopt
    handle.adopted = True
    if not Path(adopt.get("out") or "").exists():
        remove_run(adopt)
        handle.ended.set()
        raise ClaudeError("the run's output file is gone, so it could not be taken over")
    if on_start:
        on_start(handle)
    return _drive(handle, prompt, interactive=False, timeout=timeout,
                  idle_timeout=idle_timeout, on_init=on_init, on_activity=on_activity,
                  on_text=on_text, clock=clock, poll=poll, write_prompt=False,
                  out_path=adopt["out"], err_path=adopt.get("err"))


def _write_message(stream, text: str) -> None:
    """One user message, as --input-format stream-json reads it."""
    stream.write(json.dumps({"type": "user",
                             "message": {"role": "user", "content": text}}) + "\n")
    stream.flush()


def _replay_text(event: dict) -> str | None:
    """The text of a user message the CLI echoed back (--replay-user-messages)
    as it took it; None for anything else, a tool result included."""
    if event.get("type") != "user" or not event.get("isReplay"):
        return None
    content = (event.get("message") or {}).get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(b.get("text", "") for b in content
                       if isinstance(b, dict) and b.get("type") == "text")
    return None


#: What on_text is handed when a block of the reply's text is complete: a
#: paragraph break, so a listener cutting sentences need not wait for more
#: text (or the turn's end) to know the last one has ended.
BLOCK_END = "\n\n"


def text_delta(event: dict) -> str | None:
    """The text a stream_event adds to the reply as it is written
    (--include-partial-messages): a content_block_delta's text_delta. None
    for everything else -- tool input being written, thinking, the start and
    stop of blocks, and the full `assistant` message the CLI sends once a
    message is complete, which repeats what the deltas already said."""
    if event.get("type") != "stream_event":
        return None
    ev = event.get("event") or {}
    if ev.get("type") != "content_block_delta":
        return None
    delta = ev.get("delta") or {}
    if delta.get("type") != "text_delta":
        return None
    text = delta.get("text")
    return text if isinstance(text, str) and text else None


class TextStream:
    """The reply's text, from stream_event lines, as on_text hears it: each
    delta, and BLOCK_END when a text block that said something stops."""

    def __init__(self):
        self._open = set()       # indices of text blocks with text so far

    def read(self, event: dict) -> str | None:
        if event.get("parent_tool_use_id"):
            return None          # a subagent's own writing, not the reply
        said = text_delta(event)
        ev = event.get("event") or {} if event.get("type") == "stream_event" else {}
        if said:
            self._open.add(ev.get("index"))
            return said
        if ev.get("type") == "content_block_stop" and ev.get("index") in self._open:
            self._open.discard(ev.get("index"))
            return BLOCK_END
        return None


def run_turn(
    prompt: str,
    *,
    binary: str,
    cwd,
    permission_args: list[str],
    session_id: str | None = None,
    new_session_id: str | None = None,  # what to name a fresh session; None = any
    model: str | None = None,
    append_system_prompt: str | None = None,
    extra_args: list[str] = (),
    env: dict | None = None,
    timeout: int = 0,          # absolute cap; 0 = none, let it run
    idle_timeout: int = 1800,  # kill only after this long with no output at all
    on_init=None,      # fn(session_id)
    on_activity=None,  # fn(tool_name, tool_input)
    on_start=None,     # fn(RunHandle)
    on_text=None,      # fn(delta): the reply's text as it is written
    clock=time.monotonic,  # what "now" is to the deadlines; tests drive it
    poll: float | None = None,  # seconds between watchdog checks; None = derive
    interactive: bool = False,  # keep stdin open: RunHandle.inject works
    spool_dir=None,     # write the child's output here, adoptable (see below)
    spool_meta: dict | None = None,  # what the caller needs to take the run over
    adopt: dict | None = None,  # a spool record: read that run, start nothing
) -> TurnResult:
    if adopt is not None:
        return _read_run(prompt, adopt=adopt, timeout=timeout, idle_timeout=idle_timeout,
                         on_init=on_init, on_activity=on_activity, on_start=on_start,
                         on_text=on_text, clock=clock, poll=poll)
    cmd = [binary, "-p", "--output-format", "stream-json", "--verbose"]
    if interactive:
        # Messages arrive on stdin as JSON lines for as long as it is open,
        # and the CLI echoes each one back as it takes it: that echo is how a
        # message injected mid-turn is known to be in the session.
        cmd += ["--input-format", "stream-json", "--replay-user-messages"]
    if on_text:
        # The reply as it is written, token by token, as stream_event lines
        # (text_delta): what Talk mode speaks a sentence at a time, before
        # the turn has finished. Only when asked for: it multiplies the
        # output every other turn would read and drop.
        cmd += ["--include-partial-messages"]
    cmd += permission_args
    if model:
        cmd += ["--model", model]
    if session_id:
        cmd += ["--resume", session_id]
    else:
        # Name a fresh session ourselves rather than letting the CLI pick one.
        # A child outlives a restart (it runs in its own session), and the
        # only way to find it afterwards is its id on the command line
        # (procs.session_alive). With --resume that is there already; without
        # this, a first run's survivor is invisible, and the restarted task
        # would put a second claude on the same session and checkout.
        # The caller may have chosen the name already, to record it before
        # the run starts (recovery.mark_pending).
        new_session_id = new_session_id or str(uuid.uuid4())
        cmd += ["--session-id", new_session_id]
    if append_system_prompt:
        cmd += ["--append-system-prompt", append_system_prompt]
    cmd += list(extra_args)

    # Spooled: stdout and stderr are files, not pipes. A pipe belongs to the
    # process reading it, so a restart of the bot left its children writing
    # into a pipe nobody would ever read again. A file outlives the reader:
    # the restarted bot finds the run's record (write_run) and reads the same
    # file on from the start (adopt), and the child never notices.
    out_path = err_path = None
    if spool_dir is not None:
        run_id = uuid.uuid4().hex
        Path(spool_dir).mkdir(parents=True, exist_ok=True)
        out_path = Path(spool_dir) / f"{run_id}.out"
        err_path = Path(spool_dir) / f"{run_id}.err"
    try:
        if out_path is not None:
            with open(out_path, "wb") as fo, open(err_path, "wb") as fe:
                proc = subprocess.Popen(
                    cmd, stdin=subprocess.PIPE, stdout=fo, stderr=fe,
                    text=True, cwd=cwd, env=env, start_new_session=True)
        else:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, cwd=cwd, env=env,
                start_new_session=True,  # own process group so stop/timeout kills children too
            )
    except FileNotFoundError:
        if out_path is not None:            # nothing will ever read these
            remove_run({"out": str(out_path), "err": str(err_path)})
        # Popen raises the same error whether the binary or the cwd is missing.
        # Blaming the binary unconditionally sends you looking for a PATH
        # problem when the real cause is a working directory that no longer
        # exists -- which is the likelier one for a task filed days ago.
        if cwd and not Path(cwd).is_dir():
            raise ClaudeError(f"working directory no longer exists: {cwd}")
        raise ClaudeError(f"`{binary}` not found — is Claude Code installed and on PATH?")

    handle = RunHandle(proc, interactive=interactive)
    if out_path is not None:
        try:
            handle.spool = write_run(spool_dir, {
                "id": run_id, "pid": proc.pid, "session": session_id or new_session_id,
                "out": str(out_path), "err": str(err_path), "started": time.time(),
                "prompt": prompt, "meta": dict(spool_meta or {})})
        except OSError as e:
            # No record (a full disk): the run is no worse off than an
            # unspooled one -- read here, recovered from its transcript if
            # this bot dies -- so it goes on without being adoptable.
            log.warning("could not record run %s (%s); it cannot be taken over", run_id, e)
    if interactive:
        # The turn's own prompt goes first: held from before anyone has the
        # handle until it is written, a message injected meanwhile waits for
        # it rather than landing ahead of it or inside its JSON line.
        # (So on_start must not inject: it runs holding this.)
        handle._io.acquire()
    try:
        if on_start:
            on_start(handle)
    except BaseException:
        if interactive:
            handle._io.release()
        raise

    return _drive(handle, prompt, interactive=interactive, timeout=timeout,
                  idle_timeout=idle_timeout, on_init=on_init, on_activity=on_activity,
                  on_text=on_text, clock=clock, poll=poll, write_prompt=True,
                  out_path=out_path, err_path=err_path)


def _drive(handle: "RunHandle", prompt: str, *, interactive: bool, timeout: int,
           idle_timeout: int, on_init, on_activity, on_text, clock, poll,
           write_prompt: bool, out_path=None, err_path=None) -> TurnResult:
    """Read a run to its end: the one implementation, for a run this process
    started (from its pipe, or its spool file) and for one it adopted (from
    the spool file a previous process left, with nothing to write)."""
    proc = handle.proc

    # A wall-clock cap cannot tell work from a wedge: it kills a legitimate
    # two-hour refactor exactly as readily as a hung process. What distinguishes
    # them is whether anything is still coming out. So the deadline is on
    # *silence*, and the absolute cap is optional and off by default.
    timed_out = threading.Event()
    idle_killed = threading.Event()
    finished = threading.Event()
    last_seen = [clock()]

    def _watch():
        started = clock()
        # Check often enough that a short idle limit is honoured promptly, but
        # never faster than is useful for a half-hour one.
        tick = poll or max(1.0, min(15.0, (idle_timeout or 60) / 4))
        while not finished.wait(tick):
            now = clock()
            if idle_timeout and now - last_seen[0] > idle_timeout:
                idle_killed.set()
                timed_out.set()
                handle.stop()
                return
            if timeout and now - started > timeout:
                timed_out.set()
                handle.stop()
                return

    watchdog = threading.Thread(target=_watch, daemon=True, name="turn-watchdog")
    watchdog.start()

    result = TurnResult()
    stream = TextStream()
    saw_result = False
    texts: list[str] = []
    first_echoed = False
    failed_after = ""       # a further turn's error, after an answer was had
    unanswered: list = []   # taken since the last result
    answered: list = []     # taken, then followed by a successful result
    # Between a result and whatever the CLI does next: the turn has answered.
    # Read by the finishing timer off the reader thread; a bool is enough.
    between = [False]
    # Background work, for TurnResult.background_left: what the CLI last said
    # is still going, once it has said anything (`bg_seen`); before that,
    # every background launch the turn made, as the conservative answer --
    # less those followed by a further turn's result: the CLI runs a further
    # turn when background work ends, so a second result after a launch
    # means it finished inside the run -- and those whose call was refused.
    # Each entry is [name, results since, tool_use id].
    bg_listed: list = []
    bg_seen = [False]
    bg_launched: list = []
    # Work the CLI itself stopped unfinished. A run that is not interactive
    # waits a while (~10 minutes) for background work after its answer, then
    # stops what is still going -- and says so as each task's
    # task_notification (status "stopped") and then an emptied list, before
    # it exits. That empty list is the CLI clearing up, not the work being
    # done, so what it stopped is still work the run left unfinished. Those
    # the turn stopped itself (TaskStop) are not. Names come from the
    # listed tasks, by id.
    bg_names: dict = {}
    bg_stopped: list = []
    bg_self_stopped: set = set()

    def finish_input(why: str) -> None:
        """The turn has answered and nothing more is coming of its own
        accord: close its input so the CLI ends -- unless a message written
        meanwhile has not been taken yet: the run answers it as a further
        turn, and another result follows. The closing and the writing share
        a lock, so nothing slips in after this. The CLI takes such a message
        at once; one it never says it took must not hold the input open
        until the idle limit kills a turn that has finished."""
        if not handle.close_input(why=why):
            t = threading.Timer(ECHO_GRACE_S, handle.close_input,
                                kwargs={"force": True, "why": why})
            t.daemon = True
            t.start()

    def finish_if_idle() -> None:
        # Background work ended and the CLI started no further turn for it
        # (it always has, live; this is the backstop).
        if between[0] and not handle.background:
            finish_input("the running turn has answered and is finishing")
    try:
        if not write_prompt:
            pass                # adopted: the prompt went in long ago
        elif interactive:
            # The turn's own prompt. stdin stays open: a message written
            # while the run works goes into this turn (claude folds it in at
            # its next step) or, arriving as the answer is being written, a
            # further turn of the same run, with its own result.
            try:
                _write_message(proc.stdin, prompt)
            except OSError as e:
                _unwritten(handle, e)
            finally:
                handle._io.release()
        else:
            try:
                proc.stdin.write(prompt)
                proc.stdin.close()
            except OSError as e:
                _unwritten(handle, e)

        lines = (proc.stdout if out_path is None
                 else _tail(out_path, lambda: proc.poll() is None))
        for line in lines:
            # Any output at all counts as being alive -- including lines we do
            # not parse. The question is whether the process is doing anything,
            # not whether it said something we understand.
            last_seen[0] = clock()
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            etype = event.get("type")

            if etype == "stream_event":
                # Only the deltas are read; the complete `assistant` message
                # that follows repeats them and is never handed to on_text.
                said = stream.read(event)
                if said and on_text:
                    try:
                        on_text(said)
                    except Exception:
                        # The listener's trouble, never the turn's.
                        log.exception("on_text failed")
                continue

            if interactive and etype == "user" and event.get("isReplay"):
                said = _replay_text(event)
                if said is not None:
                    if not first_echoed and said.strip() == prompt.strip():
                        first_echoed = True
                    else:
                        inj = handle._taken(said)
                        if inj is not None:
                            unanswered.append(inj)
                continue

            if etype == "user" and bg_launched:
                # A background call refused or failed never started: it is
                # not work left running (a denied `run_in_background`).
                content = (event.get("message") or {}).get("content")
                for block in content if isinstance(content, list) else ():
                    if (isinstance(block, dict) and block.get("type") == "tool_result"
                            and block.get("is_error")):
                        bg_launched[:] = [b for b in bg_launched
                                          if b[2] != block.get("tool_use_id")]

            if etype == "system" and event.get("subtype") == "background_tasks_changed":
                # The whole list each time: what is still going.
                handle.background = len(event.get("tasks") or [])
                bg_seen[0] = True
                bg_listed[:] = [_bg_name(t) for t in event.get("tasks") or []]
                for t in event.get("tasks") or []:
                    if isinstance(t, dict) and t.get("task_id"):
                        bg_names[t["task_id"]] = _bg_name(t)
                if interactive and between[0] and not handle.background:
                    # The last of it ended with the turn already answered:
                    # the CLI runs a further turn for its result, whose own
                    # result then closes the input. Should none come, close
                    # it all the same, once it plainly is not coming.
                    t = threading.Timer(ECHO_GRACE_S, finish_if_idle)
                    t.daemon = True
                    t.start()
                continue

            if (etype == "system" and event.get("subtype") == "task_notification"
                    and event.get("status") in ("stopped", "killed")
                    and not event.get("owned_by_subagent")):
                # One of the run's own background tasks ended unfinished
                # (a subagent's own shell calls are its business, not ours).
                tid = event.get("task_id")
                if tid not in bg_self_stopped:
                    name = bg_names.get(tid) or _bg_name(event)
                    if name not in bg_stopped:
                        bg_stopped.append(name)
                continue

            if etype == "assistant" or (etype == "system"
                                        and event.get("subtype") == "init"):
                between[0] = False      # the CLI is at work on a turn

            if etype == "system" and event.get("subtype") == "init":
                result.session_id = event.get("session_id")
                if on_init and result.session_id:
                    on_init(result.session_id)

            elif etype == "assistant":
                for block in event.get("message", {}).get("content", []):
                    if block.get("type") != "tool_use":
                        continue
                    tin = block.get("input") or {}
                    if (block.get("name") in ("TaskStop", "KillShell", "KillBash")
                            and isinstance(tin, dict)):
                        for k in ("task_id", "shell_id", "id"):
                            if isinstance(tin.get(k), str):
                                bg_self_stopped.add(tin[k])
                    if isinstance(tin, dict) and tin.get("run_in_background"):
                        bg_launched.append([_bg_name(tin, block.get("name", "")), 0,
                                            block.get("id")])
                    if on_activity:
                        on_activity(block.get("name", "tool"), tin)

            elif etype == "result":
                saw_result = True
                for b in bg_launched:
                    b[1] += 1
                bg_launched[:] = [b for b in bg_launched if b[1] < 2]
                said = event.get("result") or ""
                if said.strip() and not event.get("is_error"):
                    texts.append(said)
                result.text = "\n\n".join(texts)
                result.session_id = event.get("session_id") or result.session_id
                # The session's running total (turncost.py): the last one.
                result.cost_usd = event.get("total_cost_usd") or result.cost_usd
                result.duration_ms += event.get("duration_ms") or 0
                result.num_turns += event.get("num_turns") or 0
                if event.get("is_error"):
                    if not (interactive and texts):
                        raise ClaudeError(said or "Claude reported an error.")
                    # A further turn -- for a message sent in -- failed, after
                    # the turn's own answer: that answer stands, and the
                    # message it failed on goes back to be sent again.
                    failed_after = said or "Claude reported an error."
                    # What this result was answering stays unanswered; what
                    # earlier results answered stays answered.
                    unanswered.clear()
                    result.text = "\n\n".join(texts)
                    handle.close_input(force=True, why="the running turn failed "
                                       "after answering, and is ending")
                    continue
                if unanswered and not said.strip():
                    # It answered messages sent in, with nothing to say. Still
                    # their answer -- sending one again could redo whatever
                    # the turn did for it -- but say so, as a turn that says
                    # nothing does, or the message closes with no reply.
                    texts.append(NO_OUTPUT)
                    result.text = "\n\n".join(texts)
                answered.extend(unanswered)
                unanswered.clear()
                between[0] = True
                if interactive and not handle.background:
                    finish_input("the running turn has answered and is finishing")
                # Background work still going (an agent, a background
                # shell): the CLI stays up for it, and runs a further turn
                # when it ends, so this turn is not over -- the thread stays
                # busy as long -- and its input stays open: a message you
                # send meanwhile goes into it instead of waiting behind it
                # (2026-12-14: one sat queued ten minutes behind an agent).
                # The further turn's own result closes it.

        stderr = proc.stderr.read() if err_path is None else _read_text(err_path)
        proc.wait()
    finally:
        finished.set()
        # Stopping the watchdog removes the child's only deadline, so if we are
        # leaving while it is still alive (any error path out of the read loop)
        # it would run forever with nobody reading it. Never abandon a child.
        # Stopped before the input closes: a write blocked on a full stdin
        # holds the input's lock until the child is gone.
        if proc.poll() is None:
            log.warning("child %s still alive as the turn unwinds — stopping it", proc.pid)
            handle.stop()
        handle.close_input(force=True, why="the running turn has just ended")
        # Whatever was written and never taken goes back to its sender, to
        # be sent the ordinary way -- now the child can take nothing more.
        # A no-op for a run that took everything.
        handle.drop_waiting()
        if sys.exc_info()[0] is not None:
            handle.ended.set()          # leaving on an error: nothing answered
        try:
            proc.stdout.close()
            proc.stderr.close()
        except Exception:
            pass
        # Read to its end (or abandoned, its child stopped above): nobody
        # will adopt it now. Only once the child is gone -- a record removed
        # under a live child would leave a restart nothing to take over.
        if handle.spool and proc.poll() is not None:
            remove_run(handle.spool)

    # Every way out from here: `ok` first, then `ended`, so whoever waits on
    # `ended` reads the outcome (bot.inject_into_turn).
    # Read once: a stop landing between deciding the outcome and raising
    # would count answers the bot then never posts.
    stopped = handle.stopped
    replied = bool(saw_result and not stopped)
    for inj in answered:
        inj.answered = replied
    handle.ok = bool(replied and not failed_after)
    handle.ended.set()

    if stopped:
        if idle_killed.is_set():
            raise ClaudeTimeout(
                f"Claude produced no output for {idle_timeout}s and was stopped. "
                "A turn may run as long as it likes while it is still working; "
                "this one had gone quiet.")
        if timed_out.is_set():
            raise ClaudeTimeout(f"Claude timed out after {timeout}s.")
        raise ClaudeStopped("Stopped by user.")

    if not saw_result:
        detail = (stderr or "").strip()[-1500:]
        raise ClaudeError(
            f"claude exited (code {proc.returncode}) without a result."
            + (f"\n```{detail}```" if detail else "")
        )

    result.background_left = (list(bg_listed) if bg_seen[0]
                              else [b[0] for b in bg_launched])
    result.background_left += [n for n in bg_stopped
                               if n not in result.background_left]
    if not result.text:
        result.text = NO_OUTPUT
    return result


def _bg_name(item, tool: str = "") -> str:
    """A short description of one piece of background work: a listed task
    or a background tool call's input."""
    if not isinstance(item, dict):
        return str(item)[:80]
    for k in ("description", "summary", "name", "command", "id", "task_id"):
        v = item.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()[:80]
    return tool or "background work"
