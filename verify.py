"""Run a project's own tests against a task's work, and believe the exit code.

Deliberately not an agent. Running a test command and reading its status needs
no model, and a model in the loop could report a suite as green that was not --
which is the one thing this exists to make impossible. The reviewer stays a
judgement; this is evidence.

It exists because the reviewer cannot run anything. It is read-only by design,
so it verifies code by reading it, and one real review said so outright: "could
not run ./bin/silkworm test here, so the '567 passed' claim is unverified."
Merging on that would be merging on an opinion.

A project with no declared command is never verified and never auto-merged.
Silence is not confidence.
"""

import codecs
import contextlib
import fcntl
import json
import logging
import os
import re
import shlex
import signal
import subprocess
import tempfile
import threading
import time

log = logging.getLogger("silkworm.verify")

#: A suite that has not finished in this long is not going to.
TIMEOUT_S = 1800

#: Enough of the tail to see what failed, in a Slack message.
OUTPUT_CHARS = 2000

#: How a timed-out run's output begins. failed_tests() reads a run that
#: starts with it as naming nothing, whatever its tail goes on to show: a
#: suite that hung has not been shown to fail the same tests as anything.
TIMED_OUT = "tests did not finish within"


#: What a suite says when it never got as far as running a test: the simulator
#: or the app under test could not be brought up. Measured, not imagined -- a
#: Cadence landing was refused and rolled back on exactly the first of these,
#: while a second Cadence run held the one simulator its suite pins.
LAUNCH_FAILURES = re.compile(
    r"failed preflight checks"
    r"|Unable to boot"
    r"|CoreSimulator"
    r"|Failed to install or launch the test runner",
    re.IGNORECASE)

#: ...unless a test actually ran and failed. CoreSimulator in particular is
#: printed beside ordinary failures too, and retrying one of those could land
#: a flaky test on its second roll. Both frameworks: XCTest ("Test Case '-[T t]'
#: failed", "XCTAssertEqual failed"), and Swift Testing, which xcodebuild
#: reports as "Test case 'T/t()' failed" and `swift test` as "Test t() recorded
#: an issue" / "Test t() failed after 0.1 seconds". The run summary ("Test run
#: with 3 tests failed after") is left out: it says nothing about whether any
#: test got as far as running.
TEST_FAILURES = re.compile(
    r"Test Case '[^']*' failed"
    r"|XCTAssert\w* failed"
    r"|\bTest (?!run with )\S.*? (?:recorded an issue|failed after)",
    re.IGNORECASE)

#: The lines that say *what* failed, wherever they sit in the output. The
#: tail kept below is not enough: the output is stdout then stderr, so its end
#: is whatever the suite logged -- a landing refused at tests-after-merge kept
#: exactly that, a deliberate traceback and some fixture chatter, and never
#: named the failing test. A passing check can quote a failure ("✔ ... is not a
#: launch failure: '✘ Test foo() ...'"), so a line marked passing never counts,
#: and Silkworm's markers count only at the start of a line. Silkworm's own
#: runner ("✘ name", "FAILED: name", "N passed, M failed"), pytest ("FAILED
#: t.py::x", "== 1 failed, 2 passed =="), xcodebuild, and TEST_FAILURES.
#: FAILED is upper-case only: "Failed to install or launch the test runner" is
#: a launch failure, not a test.
FAILURE_LINE = re.compile(
    r"^\s*(?:✘|✗|(?-i:FAILED)\b|=+ .*\bfailed\b"
    r"|\d+ passed, \d+ failed"
    r"|\*\* TEST FAILED \*\*"
    r"|Executed \d+ tests?, with [1-9]\d* failures?)"
    r"|" + TEST_FAILURES.pattern,
    re.IGNORECASE)

#: How a line says its check passed, whatever it goes on to quote.
PASSED_MARKS = ("✔", "✓")

#: Enough of them to name the failures without becoming the whole output.
FAILURE_LINES = 20


#: Lines that count failures rather than naming one: Silkworm's and pytest's
#: totals, xcodebuild's, unittest's "FAILED (failures=1)", and Swift
#: Testing's run and suite summaries -- which carry a duration, so a branch and
#: its base would never agree on them even if they did name something.
_TALLY = re.compile(
    r"^\s*(?:[✘✗]\s*)?(?:=+ |\d+ passed, \d+ failed|\*\* TEST FAILED \*\*"
    r"|Executed \d+ tests?|FAILED \(|Test run with |Suite \S.*? failed after )",
    re.IGNORECASE)

#: unittest names a failure on a line FAILURE_LINE does not match at all:
#: "FAIL: test_x (pkg.mod.Class.test_x)", and ERROR: for one that raised.
_UNITTEST = re.compile(r"^(?:FAIL|ERROR): (\S+) \(([^)]*)\)")


def _test_name(line: str) -> str:
    """The test a failure line names, in a form two runs of one suite agree on.

    The details after the name -- an assertion message, a duration, a file and
    line -- differ between a branch and its base for the same broken test, so
    they are dropped: comparing whole lines would call every failure new.
    """
    s = line.strip()
    m = re.search(r"Test Case '([^']*)' failed", s, re.IGNORECASE)
    if m:
        return m.group(1)
    m = re.search(r"\bTest (?!run with )(\S.*?) (?:recorded an issue|failed after)",
                  s, re.IGNORECASE)
    if m:
        return m.group(1)
    m = re.search(r"-\[[^\]]+\]", s)               # XCTAssert… failed, by method
    if m and re.search(r"XCTAssert\w* failed", s, re.IGNORECASE):
        return m.group(0)
    s = s.lstrip("✘✗ ").strip()
    if s.startswith("FAILED:"):                     # Silkworm's closing list
        s = s[len("FAILED:"):].strip()
    elif s.startswith("FAILED "):                   # pytest: FAILED t.py::x - why
        s = s[len("FAILED "):].split(" - ", 1)[0].strip()
    return s.split(" — ", 1)[0].strip()             # Silkworm: ✘ name — detail


def failed_tests(output: str) -> list[str]:
    """Every failing test `output` names, by name alone, in order, once each.

    Unlike failures() this is not trimmed for a message: it is what a task's
    run is compared with its base's (basered.only_failing_on_base), and a
    failure cut off the list would make a real one look like the base's. An
    empty list means the run named nothing -- a crash, a timeout, a launch
    failure -- which nothing may read as "the same failures as the base".
    """
    if (output or "").lstrip().startswith(TIMED_OUT):
        return []   # a hang, whatever its tail shows: see _run
    names: list[str] = []
    for line in (output or "").splitlines():
        m = _UNITTEST.match(line)
        if m:
            name = m.group(2) if m.group(2).endswith(m.group(1)) else \
                f"{m.group(2)}.{m.group(1)}"
            if name not in names:
                names.append(name)
            continue
        if (line.lstrip().startswith(PASSED_MARKS) or not FAILURE_LINE.search(line)
                or _TALLY.match(line)):
            continue
        name = _test_name(line)
        if name and name not in names:
            names.append(name)
    return names


def failures(output: str) -> str:
    """The failing checks and the pass/fail summary in `output`, in order, or
    "" when it names none (a launch failure, a timeout, a crash)."""
    found = [line.rstrip() for line in (output or "").splitlines()
             if not line.lstrip().startswith(PASSED_MARKS)
             and FAILURE_LINE.search(line)]
    if len(found) > FAILURE_LINES:
        found = found[:FAILURE_LINES] + [f"  … and {len(found) - FAILURE_LINES} more"]
    return "\n".join(found)


#: One lock per project, around every run of that project's suite.
_project_locks: dict[str, threading.Lock] = {}
_project_locks_guard = threading.Lock()

#: Where each project's lock file lives. None: a directory in the system temp
#: directory, which a bot restart keeps (a reboot does not, and nor does it
#: keep a suite) and a test run's own TMPDIR keeps apart from the live one.
LOCK_DIR = None

#: How often a run waiting on another process's run of the suite looks again.
POLL_S = 1.0


class Busy(Exception):
    """project_lock(wait=False) found the project's suite already running."""


def _lock_dir() -> str:
    d = LOCK_DIR or os.path.join(tempfile.gettempdir(), "silkworm-suite-locks")
    os.makedirs(d, mode=0o700, exist_ok=True)
    return d


def _lock_key(project) -> str:
    """The one name a project's thread lock and lock file share. A file name,
    so nothing in it may climb out -- and folded to lower case, as the disk
    folds it: two spellings that share a file must share the thread lock."""
    return (re.sub(r"[^A-Za-z0-9._-]", "_", str(project)).lstrip(".")
            or "_").lower()


def _lock_path(project) -> str:
    return os.path.join(_lock_dir(), _lock_key(project) + ".lock")


def _started(pid: int):
    """When process `pid` started, as ps says it, or None. With the pid it
    names one process: a pid alone can have been reused since."""
    try:
        r = subprocess.run(["ps", "-o", "lstart=", "-p", str(int(pid))],
                           capture_output=True, text=True, timeout=10,
                           stdin=subprocess.DEVNULL)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    return r.stdout.strip() or None


_me = None


def _owner() -> dict:
    global _me
    if _me is None or _me["pid"] != os.getpid() or not _me["started"]:
        # Not kept when ps could not answer: a record without it could not
        # tell this bot from a later process given the same pid.
        _me = {"pid": os.getpid(), "started": _started(os.getpid())}
    return dict(_me)


def _is_me(rec: dict):
    """Whether the lock record names this process: True, False, or None when
    it cannot be told. A pid alone is not enough -- a restarted bot can be
    given the pid of the one that died, whose suite may still be running --
    so the recorded start time must match ours too."""
    try:
        if int(rec["pid"]) != os.getpid():
            return False
    except (KeyError, TypeError, ValueError):
        return False
    want, me = rec.get("started"), _owner()["started"]
    if not want or not me:
        return None
    return want == me


def _owner_alive(rec: dict):
    """True, False, or None (no owner written yet: a lock just taken, or one
    whose owner cannot be told apart from this process)."""
    try:
        pid = int(rec["pid"])
    except (KeyError, TypeError, ValueError):
        return None
    if pid == os.getpid():
        # Our pid, but a dead bot may have had it first: False when the start
        # times differ (its run is abandoned), None when they cannot be read.
        return _is_me(rec)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    want = rec.get("started")
    if not want:
        return True
    now = _started(pid)
    # ps that cannot answer is not evidence the owner has gone.
    return now is None or now == want


def _read(fd) -> dict:
    try:
        raw = os.pread(fd, 65536, 0)
        rec = json.loads(raw.decode("utf-8", "replace") or "{}")
        return rec if isinstance(rec, dict) else {}
    except (OSError, ValueError):
        return {}


#: Every record is written as one block this size, in one write: a bot killed
#: mid-write cannot leave half a record (truncate-then-write could leave none).
RECORD_BYTES = 1024


def _write(fd, rec: dict):
    data = json.dumps(rec).encode()[:RECORD_BYTES]
    os.pwrite(fd, data.ljust(RECORD_BYTES), 0)


def _flock(fd) -> bool:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def _holders(path) -> list[int]:
    """Processes with `path` open: lsof, which is slow, so only when an
    abandoned run has to be found."""
    try:
        # By path: /usr/sbin is not on every PATH (not on a task's).
        lsof = "/usr/sbin/lsof" if os.path.exists("/usr/sbin/lsof") else "lsof"
        r = subprocess.run([lsof, "-t", "--", path], capture_output=True,
                           text=True, timeout=30, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    # lsof exits 1 both when nothing has the file open and when it failed:
    # only "nothing" prints nothing on stderr.
    if r.returncode != 0 and r.stderr.strip():
        return None
    return [int(x) for x in r.stdout.split() if x.strip().isdigit()]


def _pgid(pid):
    try:
        return os.getpgid(pid)
    except OSError:
        return None


def _end_abandoned(project, path, rec: dict):
    """End a run of `project`'s suite whose owner has gone. True when there
    was a run to signal, False when there was none, None when it cannot be
    told (lsof failed, or the run's group was never written down) -- and then
    the run is waited on, never run beside.

    A suite runs in its own session (see _run), so the bot restarting does not
    end it -- and nothing is left to read its result, or to stop it at its
    timeout. It holds the project's lock through the lock file it inherited,
    so until it ends every new run would wait on it, or, with an in-memory
    lock, overlap it. Only the run's own process group is signalled, and only
    while a member of it holds the lock file: never a group merely numbered
    as that run once was.
    """
    pgid = rec.get("pgid")
    holders = _holders(path)
    if not isinstance(pgid, int) or holders is None:
        # The owner went between starting the suite and saying which group
        # it is, or lsof could not say who holds the file.
        log.warning("tests for %s: a run left by a restart (owner %s) may "
                    "still be going, and cannot be identified to stop; "
                    "waiting on it", project, rec.get("pid"))
        return None
    killed = []
    if pgid != os.getpgid(0) and any(
            _pgid(p) == pgid for p in holders if p != os.getpid()):
        with contextlib.suppress(OSError):
            os.killpg(pgid, signal.SIGKILL)
            killed.append(pgid)
    log.warning("tests for %s: a run left by a restart (owner %s) was still "
                "going; stopped it (%s)", project, rec.get("pid"),
                f"process group {killed[0]}" if killed else "nothing left to stop")
    return bool(killed)


class _Hold:
    """A held project lock: the lock file a suite inherits, so the lock lasts
    as long as the suite does -- across a bot restart too."""

    def __init__(self, project, fd, path):
        self.project, self.fd, self.path = project, fd, path

    def started(self, pgid):
        """The suite is running as process group `pgid`."""
        with contextlib.suppress(OSError):
            _write(self.fd, {**_owner(), "pgid": pgid, "at": time.time()})


#: A held lock whose owner cannot be told apart, and whose run cannot be
#: found to stop, is waited on no longer than a run could last.
STALE_S = TIMEOUT_S + 60

#: How often an abandoned run that could not be identified is looked for again.
RETRY_S = 30


def _age(fd, rec: dict) -> float:
    at = rec.get("at")
    if not isinstance(at, (int, float)):
        try:
            at = os.fstat(fd).st_mtime
        except OSError:
            return 0.0
    return time.time() - at


def _replace(fd, path, project, why: str) -> int:
    """Give up on the lock file `fd` -- something nothing will read the result
    of still holds it -- and open a fresh one in its place."""
    log.warning("tests for %s: %s; replacing the lock file", project, why)
    try:
        if os.path.samestat(os.fstat(fd), os.stat(path)):
            # Only the file we judged: not one another process put there since.
            os.unlink(path)
    except OSError:
        pass
    os.close(fd)
    return os.open(path, os.O_RDWR | os.O_CREAT, 0o600)


def _take_file(project, wait: bool):
    """The project's lock file, flock'd. Waits on a live run elsewhere (or
    raises Busy, without `wait`); ends a run whose owner has gone."""
    path = _lock_path(project)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        said = False
        ended = None          # when an abandoned run was signalled
        looked = None         # when one was last looked for, and not found
        while True:
            if _flock(fd):
                # The file we locked may have been replaced under us by a
                # run that gave up on an unkillable holder: lock the new one.
                try:
                    same = os.path.samestat(os.fstat(fd), os.stat(path))
                except OSError:
                    same = False
                if same:
                    _write(fd, {**_owner(), "pgid": None, "at": time.time()})
                    return fd, path
                os.close(fd)
                fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
                continue
            rec = _read(fd)
            if _is_me(rec) is True:
                # Ours, while we hold this project's thread lock: no run of
                # ours is going, so what holds the file is something a
                # finished run started outside its process group.
                fd = _replace(fd, path, project, "a finished run's lock is still held")
                continue
            alive = _owner_alive(rec)
            if alive is False:
                now = time.monotonic()
                if ended is not None:
                    if now - ended > DRAIN_S:
                        # What was stopped still holds the file: something it
                        # started outside its group. Its result has no reader.
                        fd = _replace(fd, path, project,
                                      "the stopped run's lock is still held")
                        ended = None
                        continue
                elif looked is None or now - looked > RETRY_S:
                    got = _end_abandoned(project, path, rec)
                    if got is True:
                        ended = now
                    elif got is False:
                        fd = _replace(fd, path, project, "an abandoned run's lock "
                                      "is held by nothing of that run")
                        continue
                    else:
                        looked = now
                if ended is None:
                    # Could not be found to stop: wait on it as on a live run,
                    # no longer than it could last.
                    alive = None
            if alive is not False:
                if _age(fd, rec) > STALE_S and alive is None:
                    # Older than any run could be, and no owner to ask.
                    fd = _replace(fd, path, project, "a lock nobody can account "
                                  f"for is {int(_age(fd, rec))}s old")
                    looked = None
                    continue
                if not wait:
                    raise Busy(f"{project}'s tests are already running")
                if not said:
                    log.info("tests for %s waiting on another run of the same suite",
                             project)
                    said = True
            time.sleep(0.2 if ended is not None else POLL_S)
    except BaseException:
        os.close(fd)
        raise


@contextlib.contextmanager
def project_lock(project, wait: bool = True):
    """Hold `project`'s suite for one run, so two runs of it queue, not overlap.

    A suite is not always self-contained. Cadence's pins one named simulator,
    and two runs at once fight over it: one of them fails "preflight checks"
    for a reason that has nothing to do with the code. With a review lane and
    landings started by hand, two runs for one project at once became normal --
    an implementor being verified while another task lands.

    Different projects share nothing and stay concurrent. No project, no lock.

    Two layers. A thread lock, for runs in this process. And a lock file the
    suite itself inherits: a suite runs in its own session, so a bot restart
    leaves it running, and an in-memory lock alone would let the restarted bot
    start a second run beside it. The file stays locked while the suite (or
    anything it started) holds it, and a run whose owner has gone -- nothing
    will read its result, nor stop it at its timeout -- is ended rather than
    waited on.

    Yields a _Hold (None without a project) for run() to hand the suite.

    Always the innermost lock. It is held only around the subprocess, and
    nothing is acquired while it is held, so a landing that takes it inside
    `repo_guard` cannot deadlock against a run waiting on it: that run never
    goes on to want the checkout.
    """
    if not project:
        yield None
        return
    with _project_locks_guard:
        lock = _project_locks.setdefault(_lock_key(project), threading.Lock())
    if not lock.acquire(blocking=False):
        if not wait:
            # A caller with someone waiting on its answer (a named op) says
            # so now rather than waiting out another run's half hour.
            raise Busy(f"{project}'s tests are already running")
        # Visible, because a run waiting thirty minutes on another is
        # otherwise indistinguishable from a wedged one.
        log.info("tests for %s waiting on another run of the same suite", project)
        lock.acquire()
        log.info("tests for %s no longer waiting", project)
    try:
        fd, path = _take_file(project, wait)
        try:
            yield _Hold(project, fd, path)
        finally:
            # Our copy only: a suite still holding its inherited one (a
            # grandchild that outlived it) keeps the lock until it goes.
            with contextlib.suppress(OSError):
                os.close(fd)
    finally:
        lock.release()


def end_abandoned() -> list[str]:
    """At startup: end every suite a previous run of the bot left running.

    Nothing will read their results, and nothing will stop them at their
    timeout; left alone they hold their project's lock (and its simulator)
    until they finish, if they ever do. Returns the projects whose run ended.
    """
    try:
        names = sorted(os.listdir(_lock_dir()))
    except OSError:
        return []
    done = []
    for name in names:
        if not name.endswith(".lock"):
            continue
        path = os.path.join(_lock_dir(), name)
        try:
            fd = os.open(path, os.O_RDWR)
        except OSError:
            continue
        try:
            if _flock(fd):
                continue     # nobody holds it
            rec = _read(fd)
            if (_owner_alive(rec) is False
                    and _end_abandoned(name[:-len(".lock")], path, rec)):
                done.append(name[:-len(".lock")])
        finally:
            os.close(fd)
    return done


def launch_failure(result: dict) -> bool:
    """True when a failed run never got as far as testing anything."""
    return (bool(result.get("ran")) and not result.get("ok")
            and bool(result.get("launch_failure")))


def run(command: str, cwd, timeout: int = TIMEOUT_S, project=None,
        retry_launch: bool = False) -> dict:
    """Run `command` in `cwd`. Returns {ran, ok, code, output, launch_failure}.

    `ran` is False when there was nothing to run -- which is different from
    failing, and callers must not treat the two the same.

    `project` serialises this run with every other run for the same project;
    see project_lock. `retry_launch` runs it once more, still holding the lock,
    when it failed to *launch* rather than failed a test -- for a landing,
    where a refusal rolls work back.
    """
    with project_lock(project) as hold:
        result = _run(command, cwd, timeout, hold)
        if retry_launch and launch_failure(result):
            log.warning("tests for %s failed to launch, not on a test; "
                        "running them once more", project or cwd)
            result = _run(command, cwd, timeout, hold)
    return result


#: After killing a timed-out suite, how long its output readers get to drain.
#: A grandchild that escaped the process group can hold a pipe open for ever.
DRAIN_S = 5

class _Reader(threading.Thread):
    """Drains one pipe into a buffer, so neither pipe can fill and block.

    Reads whatever has arrived (os.read), not a fixed amount: a buffered
    read(n) waits for n characters, so a suite that printed a line and then
    hung would keep that line from us until it was killed -- or for ever, if
    something outside its process group still holds the pipe.
    """

    def __init__(self, pipe):
        super().__init__(daemon=True)
        self.pipe = pipe
        # All of it, as subprocess.run kept: failures and launch errors are
        # read off the whole output, and one cut from the top would be lost.
        self.parts: list[str] = []
        self._decode = codecs.getincrementaldecoder("utf-8")("replace")

    def run(self):
        fd = self.pipe.fileno()
        try:
            while True:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                self._add(self._decode.decode(chunk))
            self._add(self._decode.decode(b"", final=True))
        except (OSError, ValueError):
            pass   # the pipe was closed under us

    def _add(self, text: str):
        if not text:
            return
        self.parts.append(text)

    def text(self) -> str:
        return "".join(list(self.parts))


def _kill_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, ProcessLookupError):
        with contextlib.suppress(OSError):
            proc.kill()


def _drain(readers):
    """Let the readers finish, then close the pipes they are done with.

    A pipe whose reader is still blocked is left open, not closed: closing it
    would wait on the reader's lock, and the reader waits on whatever still
    holds the pipe's other end -- a grandchild that left the process group.
    Its thread is a daemon and goes when that process does.
    """
    for r in readers:
        r.join(DRAIN_S)
    held = False
    for r in readers:
        if r.is_alive():
            held = True
        else:
            with contextlib.suppress(OSError):
                r.pipe.close()
    if held:
        log.warning("a test run's output is still held open by a process "
                    "outside it; using what it printed so far")


def _run(command: str, cwd, timeout: int, hold=None) -> dict:
    command = (command or "").strip()
    if not command:
        return {"ran": False, "ok": False, "code": None,
                "output": "no test command is configured for this project"}
    try:
        # Its own process group, so a timeout kills the whole suite -- a
        # runner's children too -- and not only the process we started. It
        # also outlives a bot restart, so it holds the project's lock file
        # itself: see project_lock.
        proc = subprocess.Popen(shlex.split(command), cwd=str(cwd),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                stdin=subprocess.DEVNULL, start_new_session=True,
                                pass_fds=(hold.fd,) if hold else ())
    except (OSError, ValueError) as e:
        # A missing binary or an unparseable command line is a configuration
        # problem, not a failing test -- say which.
        return {"ran": False, "ok": False, "code": None,
                "output": f"could not run {command!r}: {e}"}
    if hold:
        hold.started(proc.pid)
    readers = [_Reader(proc.stdout), _Reader(proc.stderr)]
    for r in readers:
        r.start()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=DRAIN_S)
        _drain(readers)
        # Interleaved where it can be: stdout then stderr, as a finished run.
        # The tail is the point -- it shows the test that was running when
        # the suite hung, which "did not finish" alone never could.
        tail = (readers[0].text() + readers[1].text()).strip()[-OUTPUT_CHARS:]
        head = f"{TIMED_OUT} {timeout}s"
        out = (f"{head}; the last of its output:\n{tail}" if tail
               else f"{head}, and printed nothing before it was stopped")
        # Names no failures and no launch failure: what it shows is where it
        # hung, and a hang is not the base's failures nor a retryable launch.
        return {"ran": True, "ok": False, "code": None, "output": out,
                "failures": failures(tail), "failed": [],
                "launch_failure": False, "timed_out": True}
    _drain(readers)
    out = (readers[0].text() + readers[1].text()).strip()
    # Read off the whole output, not the tail kept below: the launch error can
    # sit above a long summary.
    return {"ran": True, "ok": proc.returncode == 0, "code": proc.returncode,
            "output": out[-OUTPUT_CHARS:],
            "failures": failures(out) if proc.returncode != 0 else "",
            "failed": failed_tests(out) if proc.returncode != 0 else [],
            "launch_failure": (proc.returncode != 0
                               and bool(LAUNCH_FAILURES.search(out))
                               and not TEST_FAILURES.search(out))}


def summary(result: dict) -> str:
    """One line for a Slack reply."""
    if not result.get("ran"):
        return f":grey_question: _Not verified — {result.get('output', '')}._"
    if result.get("ok"):
        return ":test_tube: _Tests pass._"
    return f":x: _Tests fail (exit {result.get('code')})._"


def rework_note(result: dict) -> str:
    """What to hand back to the implementor, with the actual failure in it."""
    return ("Your change does not pass this project's tests. Fix it rather than "
            "adjusting the tests to suit it, unless a test is genuinely wrong -- "
            "and say so explicitly if you conclude that.\n\n"
            f"Exit status {result.get('code')}."
            + (f" What failed:\n\n```\n{result['failures']}\n```\n\n"
               if result.get("failures") else " ")
            + "Output tail:\n\n"
            f"```\n{result.get('output', '')}\n```")
