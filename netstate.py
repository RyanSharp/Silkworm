"""Is this machine on the internet -- and if not, which part is missing?

On 2026-12-18 the router's internet went away three times (15:59, 16:37,
17:46 PT; the last for about 20 minutes, the router's UPnP reporting an
external address of 0.0.0.0). Every part of Silkworm read that as its own
failure:

  * the Slack-link watchdog (slack_health.py) exited the bot "so launchd
    starts us clean" -- and the fresh bot could not even boot, because building
    the Slack App asks Slack who it is, so it crash-looped 129 times;
  * the out-of-band watchdog (watchdog.py) saw the bot not answering and
    rolled the checkout back from good code to the revision before it;
  * after the internet came back (Tailscale reconnected at 18:04:48), the
    mini's DNS kept failing for another ten minutes, until the owner
    restarted the machine at 18:15.

None of that was a Silkworm bug that a restart or a rollback could fix, and
all of it is told apart by three cheap questions, asked here:

  1. a default route  -- the Wi-Fi / Ethernet link and its DHCP address;
  2. the internet by address -- a TCP connect to well-known IPs, no DNS;
  3. names -- the system resolver answering for names Silkworm needs.

`look()` answers them; `Watch` turns successive looks into outages (when one
began, when it ended) and says when the rest of Silkworm should hold off:
during an outage, and for a short grace after it while everything reconnects.

Stdlib only, Python 3.9-safe: watchdog.py imports it.
"""

from __future__ import annotations

import socket
import subprocess
import threading
import time

ONLINE = "online"
#: No default route: the Wi-Fi or Ethernet link is down, or has no address.
LINK_DOWN = "link-down"
#: A route, but nothing on the internet answers by address: the router's
#: internet (or the router) is down.
OFFLINE = "offline"
#: The internet answers by address, but names do not resolve.
DNS_DOWN = "dns-down"
STATES = (ONLINE, LINK_DOWN, OFFLINE, DNS_DOWN)

#: Reached by address, never by name: three operators, port 443.
IP_TARGETS = (("1.1.1.1", 443), ("8.8.8.8", 443), ("9.9.9.9", 443))
#: Names whose resolution Silkworm depends on (Slack, Tailscale's control
#: plane, Apple's push service).
NAMES = ("slack.com", "controlplane.tailscale.com", "web.push.apple.com")
CONNECT_TIMEOUT_S = 3.0
RESOLVE_TIMEOUT_S = 4.0

#: After an outage ends, hold off this long more: Slack, Tailscale and the
#: trader's Gateway take a minute or two to reconnect, and a probe in that
#: minute is not evidence of anything.
GRACE_S = 5 * 60
#: Consecutive down looks before an outage begins: one bad look is a blip.
DOWN_LOOKS = 2
#: An outage held longer than this stops holding: a look that reads "down"
#: for hours while everything else works (a firewall dropping the probe
#: addresses, a broken route command) must not silence every alert for ever.
HOLD_MAX_S = 2 * 3600

#: What the owner sees, per state.
SAID = {ONLINE: "online",
        LINK_DOWN: "no network link (Wi-Fi/Ethernet down or no DHCP address)",
        OFFLINE: "no internet (the router's connection is down)",
        DNS_DOWN: "the internet answers but names do not resolve (DNS)"}


class System:
    """The outside world `look` asks. Tests replace it."""

    def default_gateway(self) -> str:
        """The default route's gateway address, "" when the system says there
        is none ("not in table"), or "?" when it could not be asked -- which
        is not evidence the link is down."""
        try:
            r = subprocess.run(["/sbin/route", "-n", "get", "default"], capture_output=True,
                               text=True, timeout=5, stdin=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired):
            return "?"
        if r.returncode != 0:
            return "" if "not in table" in (r.stderr or "") + (r.stdout or "") else "?"
        for line in (r.stdout or "").splitlines():
            k, _, v = line.strip().partition(":")
            if k.strip() == "gateway":
                return v.strip()
        # A default route through an interface with no gateway line (a
        # point-to-point link): still a route.
        return "interface" if "interface:" in (r.stdout or "") else ""

    def connect(self, host: str, port: int, timeout: float) -> bool:
        try:
            with socket.create_connection((host, int(port)), timeout=timeout):
                return True
        except OSError:
            return False

    def resolve(self, name: str, timeout: float) -> bool:
        """getaddrinfo has no timeout of its own: ask it on a thread and stop
        waiting after `timeout` (the thread finishes, or not, on its own)."""
        got = []

        def ask():
            try:
                got.append(bool(socket.getaddrinfo(name, 443, 0, socket.SOCK_STREAM)))
            except OSError:
                got.append(False)
        t = threading.Thread(target=ask, name="netstate-resolve", daemon=True)
        t.start()
        t.join(timeout)
        return bool(got and got[0])


SYSTEM = System()


def look(sys: System | None = None) -> dict:
    """One look: {"state", "gateway", "said", "detail"}. Never raises; a few
    seconds at most when online, ~10s when everything times out."""
    sys = sys or SYSTEM
    try:
        gw = sys.default_gateway()
    except Exception:                       # noqa: BLE001 - cannot look is not down
        gw = "?"
    if not gw:
        return _out(LINK_DOWN, "", "no default route")
    reached = ""
    for host, port in IP_TARGETS:
        try:
            if sys.connect(host, port, CONNECT_TIMEOUT_S):
                reached = f"{host}:{port}"
                break
        except Exception:                   # noqa: BLE001
            continue
    if not reached:
        # Before calling the router down: the probe addresses may be what is
        # blocked (a filtering router), while names and their hosts answer.
        name = NAMES[0]
        try:
            if sys.resolve(name, RESOLVE_TIMEOUT_S) and sys.connect(name, 443, CONNECT_TIMEOUT_S):
                return _out(ONLINE, gw, f"via {gw}; the probe addresses did not answer, "
                                        f"but {name}:443 did")
        except Exception:                   # noqa: BLE001
            pass
        return _out(OFFLINE, gw, f"via {gw}; none of {', '.join(h for h, _ in IP_TARGETS)} "
                                 "answered by address")
    failed = []
    for name in NAMES:
        try:
            ok = sys.resolve(name, RESOLVE_TIMEOUT_S)
        except Exception:                   # noqa: BLE001
            ok = False
        if ok:
            return _out(ONLINE, gw, f"via {gw}; {reached} answered; {name} resolved")
        failed.append(name)
    return _out(DNS_DOWN, gw, f"via {gw}; {reached} answered, but {', '.join(failed)} "
                              "did not resolve")


def _out(state: str, gw: str, detail: str) -> dict:
    return {"state": state, "gateway": gw, "said": SAID[state], "detail": detail}


def down(state: str) -> bool:
    return state in (LINK_DOWN, OFFLINE, DNS_DOWN)


class Watch:
    """Successive looks, as outages. Pure: fed (look, now); returns what
    changed. Safe to share between threads.

    `observe` returns "down" when an outage begins, "up" when it ends (with
    `last` holding it: start, end, the worst state seen), else None. `quiet`
    is whether other checks should hold their failures: during an outage, and
    for GRACE_S after it."""

    WORST = {LINK_DOWN: 3, OFFLINE: 2, DNS_DOWN: 1, ONLINE: 0}

    def __init__(self, grace: float = GRACE_S, looks: int = DOWN_LOOKS,
                 hold_max: float = HOLD_MAX_S):
        self.grace, self.looks, self.hold_max = grace, looks, hold_max
        self.streak = 0
        self.state = ONLINE
        self.seen: dict = {}
        self.down_since: float | None = None
        self.worst = ONLINE
        self.up_at: float | None = None
        self.last: dict | None = None
        self._lock = threading.Lock()

    def observe(self, seen: dict, now: float) -> str | None:
        st = (seen or {}).get("state") or ONLINE
        with self._lock:
            self.seen = dict(seen or {})
            was, self.state = self.state, st
            if down(st):
                self.streak += 1
                if self.down_since is None:
                    if self.streak < self.looks:
                        return None
                    self.down_since, self.worst = now, st
                    return "down"
                if self.WORST.get(st, 0) > self.WORST.get(self.worst, 0):
                    self.worst = st
                return None
            self.streak = 0
            if self.down_since is not None:
                self.last = {"start": self.down_since, "end": now, "worst": self.worst,
                             "minutes": round((now - self.down_since) / 60, 1)}
                self.down_since, self.up_at = None, now
                return "up"
            return None

    def quiet(self, now: float) -> bool:
        with self._lock:
            return self._quiet(now)

    def _quiet(self, now: float) -> bool:
        if self.down_since is not None:
            return now - self.down_since < self.hold_max
        return self.up_at is not None and now - self.up_at < self.grace

    def status(self, now: float) -> dict:
        with self._lock:
            return {"state": self.state, "said": SAID.get(self.state, self.state),
                    "down_since": self.down_since,
                    "quiet": self._quiet(now),
                    "last": self.last, "detail": self.seen.get("detail", "")}


def describe(outage: dict | None) -> str:
    """One line for an outage that ended: "17:46–18:05 (19 min): no internet"."""
    if not outage:
        return ""
    fmt = lambda ts: time.strftime("%H:%M", time.localtime(ts))  # noqa: E731
    return (f"{fmt(outage['start'])}–{fmt(outage['end'])} ({outage['minutes']:g} min): "
            f"{SAID.get(outage.get('worst'), outage.get('worst'))}")


# --- booting and the out-of-band watchdog ------------------------------------------

#: The bot's boot: between attempts to reach Slack while the network is down.
BOOT_RETRY_S = 15.0
#: ...and, with the network looking fine, how long Slack alone may be
#: unreachable before the boot gives up and raises as it always did.
BOOT_WAIT_ONLINE_S = 5 * 60

#: Lines in the bot's stderr that mean it could not reach the network.
NETWORK_MARKERS = ("nodename nor servname", "Name or service not known",
                   "Temporary failure in name resolution", "Network is unreachable",
                   "No route to host", "cannot reach Slack to start",
                   "but so is the network")


def boot_should_wait(err: BaseException) -> bool:
    """Whether a failure to start talking to Slack is the network's: an
    OSError (URLError, gaierror, a refused or timed-out connect) anywhere in
    the chain -- never an HTTP answer (a bad token is a real failure)."""
    import urllib.error
    seen, e = set(), err
    while e is not None and id(e) not in seen:
        seen.add(id(e))
        if isinstance(e, urllib.error.HTTPError):
            return False
        if isinstance(e, (OSError, TimeoutError)):
            return True
        e = e.__cause__ or e.__context__
    return False


def network_cause(stderr_tail: str, lines: int = 20) -> bool:
    """The bot's own last words blame the network."""
    tail = (stderr_tail or "").splitlines()[-lines:]
    return any(m in line for line in tail for m in NETWORK_MARKERS)
