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
import logging
import os
import re
import shlex
import signal
import subprocess
import threading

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


class Busy(Exception):
    """project_lock(wait=False) found the project's suite already running."""


@contextlib.contextmanager
def project_lock(project, wait: bool = True):
    """Hold `project`'s suite for one run, so two runs of it queue, not overlap.

    A suite is not always self-contained. Cadence's pins one named simulator,
    and two runs at once fight over it: one of them fails "preflight checks"
    for a reason that has nothing to do with the code. With a review lane and
    landings started by hand, two runs for one project at once became normal --
    an implementor being verified while another task lands.

    Different projects share nothing and stay concurrent. No project, no lock.

    Always the innermost lock. It is held only around the subprocess, and
    nothing is acquired while it is held, so a landing that takes it inside
    `repo_guard` cannot deadlock against a run waiting on it: that run never
    goes on to want the checkout.
    """
    if not project:
        yield
        return
    with _project_locks_guard:
        lock = _project_locks.setdefault(str(project), threading.Lock())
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
        yield
    finally:
        lock.release()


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
    with project_lock(project):
        result = _run(command, cwd, timeout)
        if retry_launch and launch_failure(result):
            log.warning("tests for %s failed to launch, not on a test; "
                        "running them once more", project or cwd)
            result = _run(command, cwd, timeout)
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


def _run(command: str, cwd, timeout: int) -> dict:
    command = (command or "").strip()
    if not command:
        return {"ran": False, "ok": False, "code": None,
                "output": "no test command is configured for this project"}
    try:
        # Its own process group, so a timeout kills the whole suite -- a
        # runner's children too -- and not only the process we started.
        proc = subprocess.Popen(shlex.split(command), cwd=str(cwd),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                stdin=subprocess.DEVNULL, start_new_session=True)
    except (OSError, ValueError) as e:
        # A missing binary or an unparseable command line is a configuration
        # problem, not a failing test -- say which.
        return {"ran": False, "ok": False, "code": None,
                "output": f"could not run {command!r}: {e}"}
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
