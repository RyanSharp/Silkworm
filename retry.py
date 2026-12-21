"""Telling a transient failure from a real one.

A turn that died because the quota was exhausted or the API was overloaded has
not failed in any sense the user can act on -- there is nothing to fix, only a
time to wait. Filing those under "needs you" is what turns a board people trust
into one they learn to ignore.

So they are classified, parked in `blocked` with a time to come back, and
requeued automatically. Real failures -- a bad command, a tool error, a broken
session -- still stop and ask, because those genuinely need a person.
"""

import logging
import re
import threading
import time
from datetime import datetime, timedelta

log = logging.getLogger("silkworm.retry")

QUOTA = "quota"
OVERLOADED = "overloaded"
NETWORK = "network"

#: Matched against the error text a turn died with. Order matters only in that
#: the first match wins; the kinds differ mainly in how long to wait.
PATTERNS = (
    # The separator varies: "session limit" in prose, "rate_limit_error" from
    # the API. Matching only the spaced form would miss half of them.
    # The CLI's own wording, from logs/bot.err.log: "You've hit your session
    # limit · resets 1pm", "...your 5-hour limit · resets 5pm", "...your weekly
    # limit · resets Nov 25 at 6am (America/Los_Angeles)", "...your limit…".
    # The weekly one matched nothing before, and failed every turn it hit.
    (re.compile(r"(session|usage|rate|weekly|5-hour|daily)[ _-]?limit"
                r"|hit your [\w -]{0,20}limit|quota|resets\s+\d", re.I), QUOTA),
    (re.compile(r"\b529\b|overloaded|service unavailable|\b503\b", re.I), OVERLOADED),
    (re.compile(r"connection (closed|reset|error)|temporarily unavailable"
                r"|\b502\b|\b504\b", re.I), NETWORK),
)

#: Give up eventually. A task that has been requeued this many times is not
#: hitting a blip, and silently retrying forever would hide a real problem.
MAX_AUTO_RETRIES = 5

#: Runs that died before doing any work do not count against MAX_AUTO_RETRIES
#: -- a quota outage says nothing about the task -- but they are still bounded,
#: so a task that can never get started does eventually ask. Generous, because
#: each one is a whole outage window (hours, for a quota) and the runner holds
#: off between them rather than burning them back to back.
MAX_FALSE_STARTS = 24

#: A usage limit that says nothing about when it resets is probed this often:
#: one turn tried (and refunded) per interval, the rest held behind it.
QUOTA_FALLBACK_S = 15 * 60
#: Past a stated reset before trying: the clock reading is to the minute, and
#: a turn sent on the minute can still meet the old limit.
RESET_GRACE_S = 60
#: A reset time this far in the past when read is taken as already passed
#: (the turn hit the limit just before it lifted), not as tomorrow's.
RESET_LATE_S = 15 * 60
BACKOFF_BASE_S = 60
BACKOFF_CAP_S = 30 * 60

#: The longest the runner holds off on one failure's say-so. A reset time is
#: parsed from prose, and one read a minute late ("resets 6pm" seen at 6:01)
#: rolls to tomorrow: the whole queue would idle a day on a typo. Past this it
#: sends one probe, which costs a refunded false start if the wait was real.
HOLD_CAP_S = 5 * 60 * 60
#: A weekly limit is a reset days away, stated with its date: trusted up to
#: this, so the queue sits out the whole wait rather than probing it hourly.
WEEKLY_CAP_S = 8 * 24 * 60 * 60


#: The CLI's own words for its usage limit -- the 5-hour (session) one and the
#: weekly one -- as distinct from an API rate limit or anything else that says
#: "quota" ("Disk quota exceeded"). Only these always lift by themselves, so
#: only these wait without spending a retry budget, for as long as it takes.
USAGE_LIMIT = re.compile(r"hit your [\w -]{0,20}limit|(session|weekly|5-hour|usage)[ _-]limit\b"
                         r"(?![ _-]?error)", re.I)


def is_usage_limit(text: str) -> bool:
    """Whether a turn died of the Claude usage limit itself (USAGE_LIMIT)."""
    return bool(text) and classify(text) == QUOTA and bool(USAGE_LIMIT.search(text))


def clock() -> float:
    """Now. Its own name so the bot's lifted functions read the clock through
    the module they already import."""
    return time.time()


def classify(text: str) -> str | None:
    """The kind of transient failure this is, or None if it's a real one."""
    if not text:
        return None
    for pattern, kind in PATTERNS:
        if pattern.search(text):
            return kind
    return None


_MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}
_RESET = re.compile(
    r"resets?\s+(?:on\s+)?(?:at\s+)?"
    r"(?:(?P<mon>jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+"
    r"(?P<day>\d{1,2})(?:st|nd|rd|th)?,?\s*(?:at\s+)?)?"
    r"(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ampm>am|pm)?"
    r"(?:\s*\((?P<tz>[A-Za-z_]+(?:/[A-Za-z0-9_+-]+)+)\))?", re.I)


def _zone(name: str | None):
    if not name:
        return None
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:
        return None


def reset_at(text: str, now: float | None = None) -> float | None:
    """Parse the reset time out of a limit message, as a unix time.

    The CLI says it three ways: "resets 7pm", "resets 7:40pm" and, for the
    weekly limit, "resets Nov 25 at 6am" -- each with its zone after it,
    "(America/Los_Angeles)", which is honoured when given. A clock reading
    with no date is its next occurrence, so 11pm's "resets 7am" is the
    morning -- unless it passed only just now (RESET_LATE_S), which means
    the limit lifted while the turn was failing: that is now, not tomorrow.
    """
    m = _RESET.search(text or "")
    if not m:
        return None
    hour = int(m.group("h"))
    minute = int(m.group("m") or 0)
    ampm = (m.group("ampm") or "").lower()
    if ampm == "pm" and hour < 12:
        hour += 12
    elif ampm == "am" and hour == 12:
        hour = 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    now = now if now is not None else time.time()
    zone = _zone(m.group("tz"))
    base = datetime.fromtimestamp(now, zone) if zone else datetime.fromtimestamp(now)
    try:
        if m.group("mon"):
            target = base.replace(month=_MONTHS[m.group("mon").lower()[:3]],
                                  day=int(m.group("day")), hour=hour, minute=minute,
                                  second=0, microsecond=0)
            if target.timestamp() < now - 180 * 86400:     # "Jan 2" read in December
                target = target.replace(year=target.year + 1)
            return target.timestamp()
        target = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
    except ValueError:                       # Feb 30, say
        return None
    when = target.timestamp()
    if when <= now - RESET_LATE_S:      # already passed today -> tomorrow
        when = (target + timedelta(days=1)).timestamp()
    return when


def limit_wait(text: str, now: float | None = None) -> tuple[float, bool]:
    """(when to try again, whether that is the stated reset) for a usage
    limit: just past the reset it names, or the next probe if it names none
    (or one already passed)."""
    now = now if now is not None else time.time()
    when = reset_at(text, now)
    # Not stated, implausibly far, or already past -- the limit outlasted the
    # time it gave, or the message was read late: probe it, never hammer it.
    if when is None or when > now + WEEKLY_CAP_S or when <= now:
        return now + QUOTA_FALLBACK_S, False
    return when + RESET_GRACE_S, True


def hold_cap(text: str) -> float:
    """How far ahead a limit message may hold the queue: a weekly limit's
    dated reset is trusted for days; anything else is capped at HOLD_CAP_S."""
    m = _RESET.search(text or "")
    if (m and m.group("mon")) or re.search(r"weekly", text or "", re.I):
        return WEEKLY_CAP_S
    return HOLD_CAP_S


def when_text(when: float, now: float | None = None) -> str:
    """A time as the board says it: "17:00" today, "Tue 06:00" within the
    week, "Nov 25 06:00" further off."""
    now = now if now is not None else time.time()
    at = datetime.fromtimestamp(when)
    today = datetime.fromtimestamp(now).date()
    if at.date() == today:
        return at.strftime("%H:%M")
    if 0 < (at.date() - today).days < 7:
        return at.strftime("%a %H:%M")
    return f"{at:%b} {at.day} {at:%H:%M}"


def limit_detail(when: float, known: bool = True, now: float | None = None) -> str:
    """What a turn parked on a usage limit says it is doing."""
    if known:
        return f"waiting for the usage limit to reset at {when_text(when - RESET_GRACE_S, now)}"
    return f"waiting for the usage limit to reset (checking again at {when_text(when, now)})"


def retry_at(text: str, attempts: int, now: float | None = None,
             false_starts: int = 0) -> tuple[str, float] | None:
    """When to try this again, or None if it should not be retried at all.

    `attempts` counts runs that reached real work and is what the retry budget
    is spent from. `false_starts` -- runs that died before doing anything --
    does not spend it, but does lengthen the backoff: otherwise a task whose
    false starts are refunded would retry an overloaded API every minute.
    """
    kind = classify(text)
    if kind is None:
        return None
    if is_usage_limit(text):
        # The usage limit is not a property of the task, and it always lifts:
        # it never spends the budget that decides when a person looks.
        return kind, wait_until(kind, text, 1, now)
    if attempts >= MAX_AUTO_RETRIES:
        log.warning("not auto-retrying after %d attempts: %s", attempts, (text or "")[:80])
        return None
    if false_starts >= MAX_FALSE_STARTS:
        log.warning("not auto-retrying after %d runs that never started: %s",
                    false_starts, (text or "")[:80])
        return None
    return kind, wait_until(kind, text, attempts + false_starts, now)


def wait_until(kind: str, text: str, tries: int = 1, now: float | None = None) -> float:
    """When a transient condition of this kind is plausibly over."""
    now = now if now is not None else time.time()
    if kind == QUOTA:
        # A limit message usually says when it resets; if not, probe it
        # every QUOTA_FALLBACK_S rather than hammering it.
        return limit_wait(text, now)[0]
    # Overload and network blips clear on their own; back off progressively.
    return now + min(BACKOFF_BASE_S * (2 ** max(0, tries - 1)), BACKOFF_CAP_S)


class Hold:
    """Tells the queue runner to stop claiming while a global condition lasts.

    Quota, overload and a dead network are not properties of a task: when one
    kills a turn it will kill the next one too, in seconds. Without this the
    runner claimed the next task regardless, and walked the whole queue in one
    burst -- 15 tasks in 39 seconds on 2026-09-26, some 260 on 2026-09-22 --
    each given a worktree and parked unrun. Parked retries then share one reset
    time, so the next window repeated the burst exactly.

    With it, the first casualty closes the hold until the condition is
    plausibly over; everything behind it stays queued, untouched, and the
    reconverged retries cost one probe rather than one pass each. Any turn that
    succeeds opens it again early -- it is evidence the condition has passed,
    and a guessed reset time is not worth idling on once it is contradicted.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._until = 0.0
        self._why = ""
        self._kind = ""
        #: Since a usage limit closed the hold and no turn has got through:
        #: {"since", "until", "known"} -- what the dashboard's banner shows,
        #: and what lets the first success after it announce, once, that
        #: work has resumed.
        self._limit: dict | None = None

    def close(self, until: float, why: str, cap: float = HOLD_CAP_S,
              kind: str = "", known: bool = True) -> bool:
        """Hold off until `until`, at most `cap` from now. Only ever extends.

        `kind` QUOTA marks it a usage limit: the dashboard says so, with the
        reset time (`known`) or the next probe."""
        until = min(until, time.time() + cap)
        with self._lock:
            if kind == QUOTA:
                lim = self._limit or {"since": time.time()}
                if until >= (lim.get("until") or 0):
                    lim.update(until=until, known=known)
                self._limit = lim
            if until <= self._until:
                return False
            self._until, self._why, self._kind = until, why, kind
        log.warning("queue runner holding until %s: %s",
                    datetime.fromtimestamp(until).strftime("%H:%M:%S"), why[:120])
        return True

    def open(self) -> dict | None:
        """A turn got through: lift the hold. Returns the usage-limit spell
        this ends, once -- {"since", "until", "known"} -- or None."""
        with self._lock:
            was = self._until > time.time()
            self._until, self._why, self._kind = 0.0, "", ""
            ended, self._limit = self._limit, None
        if was:
            log.info("queue runner hold lifted: a turn got through")
        return ended

    def remaining(self, now: float | None = None) -> float:
        """Seconds left to hold off; 0 when the runner may claim."""
        with self._lock:
            return max(0.0, self._until - (now if now is not None else time.time()))

    def reason(self) -> str:
        with self._lock:
            return self._why if self._until > time.time() else ""

    def limit(self) -> dict | None:
        """The usage-limit spell under way, or None: {"since", "until",
        "known"}. Outlives the hold itself until a turn gets through, so the
        board still says "waiting" while the first probe after it runs."""
        with self._lock:
            return dict(self._limit) if self._limit else None


def describe(kind: str, when: float) -> str:
    """The detail a parked task's event carries. (A usage limit says what it
    waits for instead: limit_detail.)"""
    return (f"{kind}: retrying at "
            f"{datetime.fromtimestamp(when).strftime('%H:%M')}")
