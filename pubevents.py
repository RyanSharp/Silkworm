"""Publishing v2 phase 2: events from what Silkworm already reads, release
campaigns anchored to them, and the calendar of slots and beats.

Design: docs/publishing-v2.md §2.1, §2.2, §2.4. Nothing here sends anything
anywhere. An event becomes stories (one per campaign beat) in local state;
building their media and text, approving them and posting them belong to
later phases (v1's store and poster, v2 phase 1's content types). Until those
exist the stories show on the dashboard's Calendar and nowhere else: no push,
no Needs-you card.

Event sources, each a pure `observe(...)` over a reading plus the last
reading it saw, so a replay of recorded readings is the test:

  * app_store  -- every App Store version's appStoreState, the same GET the
                  `app-store` health probe makes. Emits `submitted`,
                  `approved` (pending developer or Apple release), `version_live`
                  and `rejected` (including a version the developer pulled).
  * testflight -- the newest build's processingState: `build_valid`.
  * releases   -- Silkworm's own `!release` tags (`<target>/v<version>`):
                  `release_shipped`. Recorded, never drafted: an app target is
                  covered by the App Store event, a backend nobody cares about.
  * announce   -- `announce:` lines in commits that landed on the base branch:
                  `announce` talking points, held for the next release's
                  what's-new carousel. Merged is not shipped, so no post.

Trader is never an event source: its project is skipped when sources are
listed and the router drops any event that names it anyway.

Exactly once, across restarts: every source keeps the last state it saw in
publishing/events.json and emits only on a change from it, and the router
records which event ids it has applied beside the stories it made, in
publishing/stories.json, written first. A restart between the two writes
re-emits an event the router has already applied, which it skips; a restart
before either loses nothing that the next poll does not see again. The first
reading of a source is a baseline: it records, it does not emit, so a fresh
install does not announce 1.0 as news.
"""

from __future__ import annotations

import hashlib
import logging
import re
import threading
import time
import tomllib
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import jsonstore

log = logging.getLogger("silkworm.pubevents")

HERE = Path(__file__).resolve().parent
STATE_DIR = HERE / "publishing"
EVENTS = STATE_DIR / "events.json"
STORIES = STATE_DIR / "stories.json"
CAMPAIGNS = STATE_DIR / "campaigns"
CONFIG = HERE / "publishing.toml"

#: Never an event source, whatever the config says (docs/publishing-v2.md:
#: posts about trading performance bring financial-promotion rules).
NEVER = frozenset({"trader"})

#: How many applied event ids stories.json remembers. Only a re-emitted event
#: needs the memory, and a source re-emits only what events.json still holds
#: (Store.EVENTS_KEEP, 500) or what it sees again after a restart between the
#: two saves, so a few times that bound is plenty and the file stops growing.
APPLIED_KEEP = 2000

# App Store states, by what they mean for a campaign. A state not listed
# (PREPARE_FOR_SUBMISSION, READY_FOR_REVIEW, ...) means nothing yet.
IN_REVIEW = ("WAITING_FOR_REVIEW", "IN_REVIEW")
APPROVED = ("ACCEPTED", "PENDING_DEVELOPER_RELEASE", "PENDING_APPLE_RELEASE",
            "PROCESSING_FOR_APP_STORE")
LIVE = ("READY_FOR_SALE", "READY_FOR_DISTRIBUTION")
#: Rejected by Apple, or pulled from review by the developer: both cancel.
REJECTED = ("REJECTED", "METADATA_REJECTED", "INVALID_BINARY", "DEVELOPER_REJECTED")
#: Stage of each state, so an event fires only on moving forward to it (or
#: on a rejection, from anything).
_STAGE = {**{s: 1 for s in IN_REVIEW}, **{s: 2 for s in APPROVED}, **{s: 3 for s in LIVE}}

#: A story still unposted, which a rejection cancels.
UNPUBLISHED = ("held", "draft")
STORY_STATES = ("held", "draft", "cancelled")

#: Poll faster while a version is moving (the doc's "every 15 minutes only
#: while a version is in review").
FAST_S = 15 * 60
SLOW_S = 60 * 60

_lock = threading.RLock()


# --- config ----------------------------------------------------------------------

def load_config(path: Path | None = None) -> dict:
    try:
        with open(path or CONFIG, "rb") as f:
            return tomllib.load(f)
    except FileNotFoundError:
        return {}


_OFFSET = re.compile(r"^event(?:\s*([+-])\s*(\d+(?:\.\d+)?)\s*([dhm]))?$")


def parse_offset(text: str) -> float:
    """"event", "event+2d", "event-3d", "event+6h" -> seconds from the event."""
    m = _OFFSET.match(str(text or "").strip())
    if not m:
        raise ValueError(f"not a beat time: {text!r} (want event, event+2d, event-3d…)")
    if not m.group(1):
        return 0.0
    n = float(m.group(2)) * {"d": 86400, "h": 3600, "m": 60}[m.group(3)]
    return n if m.group(1) == "+" else -n


def load_campaign(name: str, folder: Path | None = None) -> dict:
    """A campaign template, publishing/campaigns/<name>.toml, checked."""
    path = (folder or CAMPAIGNS) / f"{name}.toml"
    with open(path, "rb") as f:
        raw = tomllib.load(f)
    beats, seen = [], set()
    for i, b in enumerate(raw.get("beat") or []):
        bname = str(b.get("name") or f"beat{i + 1}")
        if bname in seen:
            raise ValueError(f"{path.name}: two beats named {bname!r}")
        seen.add(bname)
        beats.append({"name": bname, "at": str(b.get("at") or "event"),
                      "offset": parse_offset(b.get("at") or "event"),
                      "type": str(b.get("type") or "text"), "note": str(b.get("note") or "")})
    if not beats:
        raise ValueError(f"{path.name} has no beats")
    return {"name": str(raw.get("name") or name), "about": str(raw.get("about") or ""),
            "beats": beats}


# --- events ----------------------------------------------------------------------

def event(kind: str, project: str, at: float, facts: dict, source: str, source_ref: str,
          seq: int = 0) -> dict:
    """{kind, project, at, facts, source_ref} (the doc's record), plus a stable id."""
    key = f"{source}|{project}|{source_ref}|{seq}|{kind}"
    return {"id": "ev_" + hashlib.sha1(key.encode()).hexdigest()[:12], "kind": kind,
            "project": project, "at": float(at), "facts": dict(facts), "source": source,
            "source_ref": source_ref}


def _version_rows(versions) -> list[tuple[str, dict]]:
    rows = []
    for v in versions or ():
        if isinstance(v, dict) and v.get("id"):
            a = v.get("attributes") or {}
            rows.append((str(v["id"]), a))
    return rows


def observe_app_store(seen: dict | None, project: str, app_id: str, versions, now: float,
                      whats_new=None) -> tuple[list[dict], dict]:
    """Events from one reading of an app's App Store versions.

    `seen` is what the last reading left: {"versions": {id: {"state", "n",
    "top", "version"}}}, or None for the first reading (a baseline: recorded,
    nothing emitted). `top` is the furthest stage the version has reached
    since it was last rejected, so a version pulled from sale and restored
    does not go live twice. `whats_new(version_id)` is asked only for a
    version going live. Returns (events, the new seen).
    """
    first = seen is None
    old = dict((seen or {}).get("versions") or {})
    # A version missing from this reading (the list is the newest ten) is
    # kept, not forgotten, so its coming back is not news.
    new: dict = dict(old)
    out: list[dict] = []
    for vid, a in _version_rows(versions):
        state = str(a.get("appStoreState") or "")
        vs = str(a.get("versionString") or "?")
        prev = old.get(vid) or {}
        pstate, n = str(prev.get("state") or ""), int(prev.get("n") or 0)
        top = int(prev.get("top") if prev.get("top") is not None else _STAGE.get(pstate, 0))
        if first:
            top = _STAGE.get(state, 0)
        rec = {"state": state, "n": n, "top": top, "version": vs}
        if not first and state and state != pstate:
            facts = {"version": vs, "version_id": vid, "state": state, "prev_state": pstate,
                     "app_id": app_id,
                     "store_url": f"https://apps.apple.com/app/id{app_id}" if app_id else ""}
            kinds = []
            stage = _STAGE.get(state, 0)
            if state in REJECTED:
                kinds.append("rejected")
                rec["top"] = 0
            elif stage > top:
                # A jump (a poll missed a state) emits only where it landed:
                # going live straight from review is `version_live` alone.
                kinds.append({1: "submitted", 2: "approved", 3: "version_live"}.get(stage))
                rec["top"] = stage
            kinds = [k for k in kinds if k]
            if kinds:
                rec["n"] = n = n + 1
            for k in kinds:
                if k == "version_live" and whats_new is not None:
                    try:
                        facts["whats_new"] = str(whats_new(vid) or "")
                    except Exception as e:        # noqa: BLE001 - the event matters more
                        log.warning("pubevents: What's New for %s %s: %s", project, vs, e)
                        facts["whats_new"] = ""
                out.append(event(k, project, now, facts, "app_store", vid, n))
        new[vid] = rec
    if len(new) > 50:
        new = dict(list(new.items())[-50:])
    return out, {"versions": new, "read_at": now}


def observe_testflight(seen: dict | None, project: str, builds, now: float,
                       included=()) -> tuple[list[dict], dict]:
    """`build_valid` when a build's processingState first reads VALID."""
    first = seen is None
    old = dict((seen or {}).get("builds") or {})
    pre = {i.get("id"): (i.get("attributes") or {}).get("version")
           for i in included or () if isinstance(i, dict) and i.get("type") == "preReleaseVersions"}
    new, out = dict(old), []
    for b in builds or ():
        if not isinstance(b, dict) or not b.get("id"):
            continue
        a = b.get("attributes") or {}
        bid, state = str(b["id"]), str(a.get("processingState") or "")
        rel = ((b.get("relationships") or {}).get("preReleaseVersion") or {}).get("data") or {}
        version = pre.get(rel.get("id")) or (next(iter(pre.values())) if len(pre) == 1 else "")
        if not first and state == "VALID" and old.get(bid) != "VALID":
            out.append(event("build_valid", project, now,
                             {"build": str(a.get("version") or ""), "build_id": bid,
                              "version": version or ""}, "testflight", bid))
        new[bid] = state
    # Keep the last twenty: enough that a reordering never re-reads one as new.
    keep = dict(list(new.items())[-20:])
    return out, {"builds": keep, "read_at": now}


_TAG = re.compile(r"^(?P<target>[\w.-]+)/v(?P<version>\d+\.\d+\.\d+)$")


def observe_releases(seen: dict | None, project: str, tags, now: float) -> tuple[list[dict], dict]:
    """`release_shipped` for each new `<target>/v<version>` tag."""
    first = seen is None
    old = set((seen or {}).get("tags") or ())
    cur = sorted({str(t) for t in tags or () if _TAG.match(str(t))})
    out = []
    if not first:
        for t in cur:
            if t not in old:
                m = _TAG.match(t)
                out.append(event("release_shipped", project, now,
                                 {"target": m["target"], "version": m["version"], "tag": t},
                                 "releases", t))
    return out, {"tags": cur, "read_at": now}


_ANNOUNCE = re.compile(r"^\s*announce:\s*(.+?)\s*$", re.I | re.M)


def observe_announce(seen: dict | None, project: str, head: str, commits,
                     now: float) -> tuple[list[dict], dict]:
    """`announce` talking points from commits since the last head seen.

    `commits` is [(sha, message)] on the base branch since `seen["head"]`
    (the caller asks git for exactly that range); the first reading only
    records the head.
    """
    first = seen is None or not (seen or {}).get("head")
    out = []
    if not first:
        for sha, msg in commits or ():
            points = [p for p in _ANNOUNCE.findall(str(msg or "")) if p]
            if points:
                out.append(event("announce", project, now, {"points": points, "sha": sha},
                                 "announce", sha))
    return out, {"head": head or (seen or {}).get("head") or "", "read_at": now}


# --- the router: events -> campaigns -> stories ---------------------------------

def _story(sid, project, campaign, beat, state, due, ev, facts, now, reason="") -> dict:
    return {"id": sid, "app": project, "kind": "campaign_beat", "campaign": campaign,
            "beat": beat["name"], "type": beat["type"], "note": beat["note"],
            "at": beat["at"], "event": ev["id"], "facts": dict(facts), "state": state,
            "due_at": due, "created": now, "updated": now, "reason": reason, "history": [
                {"at": now, "state": state, "why": reason or ev["kind"]}]}


def _move(story: dict, state: str, now: float, why: str, due=None) -> None:
    story["state"] = state
    story["updated"] = now
    if due is not None:
        story["due_at"] = due
    story["reason"] = why
    story.setdefault("history", []).append({"at": now, "state": state, "why": why})


def apply_events(state: dict, events, config: dict, now: float, campaigns=None) -> list[str]:
    """Route `events` into `state` (stories.json's contents), in place.

    Returns the ids of stories created or changed. An event already applied
    is skipped, so feeding the same events twice changes nothing.
    """
    applied = state.setdefault("applied", [])
    done = set(applied)
    stories = state.setdefault("stories", {})
    camps = state.setdefault("campaigns", {})
    points = state.setdefault("points", {})
    touched: list[str] = []
    get = campaigns or load_campaign
    for ev in events:
        if ev["id"] in done:
            continue
        project = ev.get("project") or ""
        done.add(ev["id"])
        applied.append(ev["id"])
        if len(applied) > APPLIED_KEEP:
            del applied[:-APPLIED_KEEP]
        if project in NEVER:
            log.warning("pubevents: dropped a %s event naming %s", ev.get("kind"), project)
            continue
        app_cfg = ((config.get("apps") or {}).get(project) or {})
        kind = ev["kind"]
        f = ev.get("facts") or {}
        if kind == "announce":
            pool = points.setdefault(project, [])
            for p in f.get("points") or ():
                if p not in [x["text"] for x in pool]:
                    pool.append({"text": p, "sha": f.get("sha", ""), "at": ev["at"]})
            continue
        if kind == "build_valid":
            link = str(app_cfg.get("testflight_link") or "")
            if link:
                sid = f"tf:{project}:{f.get('build_id')}"
                if sid not in stories:
                    beat = {"name": "testflight", "type": "text", "at": "event",
                            "note": "a new TestFlight build, with the public link"}
                    stories[sid] = _story(sid, project, "", beat, "draft", ev["at"], ev,
                                          {**f, "testflight_link": link}, now)
                    touched.append(sid)
            continue
        if kind == "release_shipped":
            continue                      # recorded in events.json only (§2.4)
        if kind not in ("submitted", "approved", "version_live", "rejected"):
            continue
        if app_cfg.get("campaigns") is False:
            continue
        vid = f.get("version_id") or ""
        rounds = camps
        cur = _open_campaign(rounds, project, vid)
        if kind == "rejected":
            if cur:
                cur["state"] = "cancelled"
                cur["closed"] = now
                cur["note"] = (f"{f.get('version')} was "
                               f"{'withdrawn' if f.get('state') == 'DEVELOPER_REJECTED' else 'rejected'}"
                               f" ({f.get('state')}); its unpublished beats are cancelled")
                for sid in cur["stories"]:
                    s = stories.get(sid)
                    if s and s["state"] in UNPUBLISHED:
                        _move(s, "cancelled", now, cur["note"])
                        touched.append(sid)
            continue
        tname = str(app_cfg.get("release_campaign") or "release")
        try:
            tmpl = get(tname)
        except (OSError, ValueError) as e:
            log.warning("pubevents: no campaign %r for %s: %s", tname, project, e)
            continue
        if not cur:
            n = 1 + sum(1 for c in rounds.values() if c["project"] == project
                        and c["version_id"] == vid)
            cid = f"{tmpl['name']}:{project}:{vid}:{n}"
            cur = rounds[cid] = {"id": cid, "template": tmpl["name"], "project": project,
                                 "version": f.get("version"), "version_id": vid,
                                 "round": n, "state": "open", "opened": now,
                                 "anchor_at": None, "stories": [], "note": ""}
        cid = cur["id"]
        cur["version"] = f.get("version") or cur.get("version")
        before = [b for b in tmpl["beats"] if b["offset"] < 0]
        after = [b for b in tmpl["beats"] if b["offset"] >= 0]
        if kind in ("submitted", "approved"):
            for b in before:
                sid = f"{cid}:{b['name']}"
                if sid not in stories:
                    stories[sid] = _story(
                        sid, project, cid, b, "held", None, ev, f, now,
                        f"held until Apple approves {f.get('version')}")
                    cur["stories"].append(sid)
                    touched.append(sid)
                s = stories[sid]
                if kind == "approved" and s["state"] == "held":
                    # Approved, not yet live: the anchor is still unknown, so
                    # the teaser goes in the next slot rather than event-3d.
                    _move(s, "draft", now, f"{f.get('version')} approved; the teaser can go",
                          due=ev["at"])
                    touched.append(sid)
            continue
        # version_live: the anchor -- once. A campaign already live (the
        # version pulled from sale and restored) keeps its anchor and its
        # talking points stay queued for the next release.
        if cur.get("anchor_at") is not None:
            continue
        anchor = ev["at"]
        cur["anchor_at"] = anchor
        cur["state"] = "live"
        for b in before:
            sid = f"{cid}:{b['name']}"
            s = stories.get(sid)
            if s and s["state"] == "held":
                _move(s, "cancelled", now, f"{f.get('version')} went live before an approval "
                      "was seen; the announcement covers it")
                touched.append(sid)
        talk = [p["text"] for p in points.get(project) or ()]
        if talk:
            points[project] = []
        for b in after:
            sid = f"{cid}:{b['name']}"
            if sid in stories:
                continue
            facts = dict(f)
            if b["type"] == "carousel" or "what" in b["name"]:
                facts["talking_points"] = talk
            stories[sid] = _story(sid, project, cid, b, "draft", anchor + b["offset"], ev,
                                  facts, now)
            cur["stories"].append(sid)
            touched.append(sid)
    return touched


def _open_campaign(camps: dict, project: str, vid: str) -> dict | None:
    """The newest campaign for this version that a rejection has not closed."""
    mine = [c for c in camps.values() if c["project"] == project and c["version_id"] == vid]
    mine.sort(key=lambda c: c["round"])
    return mine[-1] if mine and mine[-1]["state"] != "cancelled" else None


# --- the store -------------------------------------------------------------------

class Store:
    """publishing/events.json (what each source last saw, and the events it
    emitted) and publishing/stories.json (campaigns, stories, talking points,
    applied event ids). `readonly` is the dashboard's: it loads without
    repairing and never saves."""

    EVENTS_KEEP = 500

    def __init__(self, folder: Path | None = None, readonly: bool = False):
        self.folder = Path(folder or STATE_DIR)
        self.readonly = readonly
        ev = jsonstore.load(self.folder / "events.json", default={}, strict=False,
                            repair=not readonly) or {}
        st = jsonstore.load(self.folder / "stories.json", default={}, strict=False,
                            repair=not readonly) or {}
        self.seen: dict = dict(ev.get("seen") or {}) if isinstance(ev, dict) else {}
        self.events: list = list(ev.get("events") or []) if isinstance(ev, dict) else []
        self.state: dict = dict(st) if isinstance(st, dict) else {}
        self.state.pop("version", None)

    def save(self) -> None:
        if self.readonly:
            raise RuntimeError("a read-only publishing store does not save")
        self.folder.mkdir(parents=True, exist_ok=True)
        # Stories first: a restart between the two re-emits events the
        # router has already applied (and skips), never the other way round.
        jsonstore.save(self.folder / "stories.json", {"version": 1, **self.state})
        jsonstore.save(self.folder / "events.json",
                       {"version": 1, "seen": self.seen,
                        "events": self.events[-self.EVENTS_KEEP:]})

    def take(self, source: str, project: str, observed: tuple[list, dict], config: dict,
             now: float, campaigns=None) -> list[dict]:
        """Record one observation (events, new seen) and route its events."""
        evs, seen = observed
        self.seen.setdefault(source, {})[project] = seen
        known = {e["id"] for e in self.events}
        fresh = [e for e in evs if e["id"] not in known]
        self.events.extend(fresh)
        apply_events(self.state, evs, config, now, campaigns)
        return fresh


# --- polling (the bot's loop) ----------------------------------------------------

def enabled(value: str | None) -> bool:
    return str(value or "on").strip().lower() not in ("off", "0", "no", "false", "none")


def sources_for(project_recs, health_cfg: dict, config: dict) -> list[dict]:
    """Which projects each source looks at. Trader is never one of them."""
    apps = {k: str(v) for k, v in (health_cfg.get("apps") or {}).items()}
    trader = str((health_cfg.get("trader") or {}).get("project") or "trader")
    never = set(NEVER) | {trader}
    want = set((config.get("apps") or {}).keys())
    out = []
    for slug, app in apps.items():
        if slug in never or (want and slug not in want):
            continue
        out.append({"source": "app_store", "project": slug, "app_id": app})
        out.append({"source": "testflight", "project": slug, "app_id": app})
    for rec in project_recs or ():
        slug = str(rec.get("slug") or "")
        if not slug or slug in never or (want and slug not in want):
            continue
        cwd = str(((rec.get("scope") or {}).get("cwd")) or "").strip()
        if cwd:
            out.append({"source": "releases", "project": slug, "repo": cwd,
                        "base": str((rec.get("scope") or {}).get("branch") or "")})
            out.append({"source": "announce", "project": slug, "repo": cwd,
                        "base": str((rec.get("scope") or {}).get("branch") or "")})
    return out


def busy(store: Store) -> bool:
    """A version is in review or approved: poll every FAST_S."""
    for project, seen in (store.seen.get("app_store") or {}).items():
        for v in (seen.get("versions") or {}).values():
            if v.get("state") in IN_REVIEW or v.get("state") in APPROVED:
                return True
    return False


def poll(store: Store, sources, config: dict, now: float, fetch) -> list[dict]:
    """One pass over every source. `fetch` reads the outside world:

      fetch.versions(app_id) -> list            (ASC appStoreVersions data)
      fetch.whats_new(version_id) -> str
      fetch.builds(app_id) -> (data, included)
      fetch.tags(repo) -> list[str]
      fetch.commits(repo, base, since_sha) -> (head, [(sha, message)])

    A source that cannot be read is skipped this pass, its seen untouched.
    """
    fresh: list[dict] = []
    for s in sources:
        src, project = s["source"], s["project"]
        if project in NEVER:
            continue
        seen = (store.seen.get(src) or {}).get(project)
        try:
            if src == "app_store":
                obs = observe_app_store(seen, project, s["app_id"], fetch.versions(s["app_id"]),
                                        now, fetch.whats_new)
            elif src == "testflight":
                data, inc = fetch.builds(s["app_id"])
                obs = observe_testflight(seen, project, data, now, inc)
            elif src == "releases":
                obs = observe_releases(seen, project, fetch.tags(s["repo"]), now)
            elif src == "announce":
                head, commits = fetch.commits(s["repo"], s.get("base") or "",
                                              (seen or {}).get("head") or "")
                obs = observe_announce(seen, project, head, commits, now)
            else:
                continue
        except Exception as e:            # noqa: BLE001 - one source, not the pass
            log.warning("pubevents: %s for %s could not be read: %s", src, project, e)
            continue
        fresh.extend(store.take(src, project, obs, config, now))
    return fresh


class LiveFetch:
    """The outside world, through the health probes' App Store Connect client
    and git. Read-only."""

    def __init__(self, sys=None, health_cfg: dict | None = None):
        import health_probes as hp
        self.hp = hp
        self.sys = sys or hp.SYSTEM
        self.cfg = health_cfg if health_cfg is not None else hp.load_config()

    def _get(self, path, query):
        hp = self.hp
        return hp.asc_get(self.sys, hp.asc_client(self.sys, self.cfg), path, query,
                          hp.Budget(self.sys))

    def versions(self, app_id):
        return self._get(f"/v1/apps/{app_id}/appStoreVersions",
                         "?limit=10&filter[platform]=IOS&fields[appStoreVersions]=versionString,"
                         "appStoreState,appVersionState,createdDate,platform").get("data") or []

    def whats_new(self, version_id):
        got = self._get(f"/v1/appStoreVersions/{version_id}/appStoreVersionLocalizations",
                        "?fields[appStoreVersionLocalizations]=locale,whatsNew").get("data") or []
        rows = [(d.get("attributes") or {}) for d in got if isinstance(d, dict)]
        pick = next((r for r in rows if r.get("locale") == "en-US"), rows[0] if rows else {})
        return pick.get("whatsNew") or ""

    def builds(self, app_id):
        got = self._get("/v1/builds", f"?filter[app]={app_id}&sort=-uploadedDate&limit=3"
                        "&fields[builds]=version,processingState,uploadedDate"
                        "&include=preReleaseVersion&fields[preReleaseVersions]=version")
        return got.get("data") or [], got.get("included") or []

    def _git(self, repo, *args) -> str:
        rc, out, err = self.sys.run(["git", "-C", repo, *args], timeout=30)
        if rc != 0:
            raise self.hp.Unavailable(f"git {args[0]} failed: {(err or out).strip()[:120]}")
        return out

    def tags(self, repo):
        return [t for t in self._git(repo, "tag", "--list", "*/v*").split() if t]

    def commits(self, repo, base, since):
        ref = f"refs/heads/{base}" if base else "HEAD"
        head = self._git(repo, "rev-parse", ref).strip()
        if not since or since == head:
            return head, []
        rc, _, _ = self.sys.run(["git", "-C", repo, "merge-base", "--is-ancestor", since, head],
                                timeout=30)
        if rc != 0:
            # The commit last seen is gone or no longer behind the base (a
            # force-push, a re-clone): start again from here rather than
            # failing every poll.
            log.warning("pubevents: %s's last-seen commit %s is not behind %s; announce: "
                        "starts again from there", repo, since[:12], head[:12])
            return head, []
        out = self._git(repo, "log", "--format=%H%x00%B%x01", f"{since}..{head}")
        pairs = []
        for chunk in out.split("\x01"):
            if "\x00" in chunk:
                sha, msg = chunk.split("\x00", 1)
                pairs.append((sha.strip(), msg))
        return head, pairs[::-1]


def run_once(project_recs, now: float | None = None, fetch=None, folder: Path | None = None,
             config: dict | None = None, health_cfg: dict | None = None) -> dict:
    """One poll, saved. What the bot's loop calls."""
    import health_probes as hp
    now = time.time() if now is None else now
    config = load_config() if config is None else config
    health_cfg = hp.load_config() if health_cfg is None else health_cfg
    with _lock:
        store = Store(folder)
        fresh = poll(store, sources_for(project_recs, health_cfg, config), config, now,
                     fetch or LiveFetch(health_cfg=health_cfg))
        store.save()
        for e in fresh:
            log.info("pubevents: %s %s %s", e["project"], e["kind"],
                     (e.get("facts") or {}).get("version") or (e.get("facts") or {}).get("tag") or "")
        return {"events": fresh, "busy": busy(store)}


# --- the calendar ----------------------------------------------------------------

_DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def _slot_times(spec: str) -> tuple[int, int, int]:
    """"Tue 17:00" -> (weekday, hour, minute)."""
    m = re.match(r"^\s*([A-Za-z]{3})\w*\s+(\d{1,2}):(\d{2})\s*$", str(spec))
    if not m or m.group(1).lower() not in _DAYS:
        raise ValueError(f"not a slot: {spec!r} (want e.g. 'Tue 17:00')")
    return _DAYS.index(m.group(1).lower()), int(m.group(2)), int(m.group(3))


def _skipped(day: date, skips) -> bool:
    md = day.strftime("%m-%d")
    return md in skips or day.isoformat() in skips


def account_slots(acct: dict, start: datetime, end: datetime, skips) -> list[float]:
    """The account's weekly slots between start and end (aware datetimes)."""
    tz = start.tzinfo
    pattern = [_slot_times(s) for s in acct.get("slots") or ()]
    out = []
    d = start.date()
    while datetime(d.year, d.month, d.day, tzinfo=tz) <= end:
        if not _skipped(d, skips):
            for wd, h, mi in pattern:
                if d.weekday() == wd:
                    t = datetime(d.year, d.month, d.day, h, mi, tzinfo=tz)
                    if start <= t < end:
                        out.append(t.timestamp())
        d += timedelta(days=1)
    return sorted(out)


def accounts(config: dict) -> list[dict]:
    out = []
    for key, a in (config.get("accounts") or {}).items():
        apps = a.get("apps") or []
        if any(x in NEVER for x in apps):
            apps = [x for x in apps if x not in NEVER]
        out.append({"id": key, "name": str(a.get("name") or key),
                    "platform": str(a.get("platform") or ""), "apps": list(apps),
                    "slots": list(a.get("slots") or []), "connected": bool(a.get("connected"))})
    return out


#: How long after its time a beat may still take a slot. One that finds none
#: in that window is "missed": listed, never pushed into a later week, so
#: drafts nothing posted (nothing posts yet) cannot fill the calendar forever.
DEFAULT_SLIP_D = 7
#: How far back placement starts: older drafts can no longer reach a slot.
PLACE_BACK_D = 120


def place(stories, acct: dict, config: dict, tz, until: float) -> tuple[dict, list]:
    """The account's drafts in its slots: ({slot time: story}, [missed]).

    The same answer whichever week is looked at: placement starts from the
    oldest draft still within reach, never from the week on screen. Each
    draft, oldest first, takes the first free slot at or after its time, no
    later than DEFAULT_SLIP_D (config `slip_days`) after it, and at least
    `min_gap_h` from every slot already taken.
    """
    skips = set(str(x) for x in config.get("skip") or ())
    gap = float(config.get("min_gap_h") or 0) * 3600
    slip = float(config.get("slip_days") if config.get("slip_days") is not None
                 else DEFAULT_SLIP_D) * 86400
    floor = until - (PLACE_BACK_D + 28) * 86400
    mine = sorted((s for s in stories if s.get("app") in acct["apps"]
                   and s.get("state") == "draft" and s.get("due_at") is not None
                   and s["due_at"] + slip >= floor),
                  key=lambda s: (s["due_at"], s["id"]))
    if not mine:
        return {}, []
    start = datetime.fromtimestamp(mine[0]["due_at"], tz)
    start = start.replace(hour=0, minute=0, second=0, microsecond=0)
    end = datetime.fromtimestamp(max(until, mine[-1]["due_at"]) + slip + 86400, tz)
    slots = account_slots(acct, start, end, skips)
    taken: dict[float, dict] = {}
    missed = []
    for s in mine:
        for t in slots:
            if t < s["due_at"] or t in taken:
                continue
            if t > s["due_at"] + slip:
                missed.append(s)
                break
            if gap and any(abs(t - u) < gap for u in taken):
                continue
            taken[t] = s
            break
        else:
            missed.append(s)
    return taken, missed


def calendar(state: dict, config: dict, start_day: date, days: int = 7,
             now: float | None = None) -> dict:
    """Slots per account for `days` days from `start_day`, with the beats that
    fall in them (see place). A held beat has no time yet and is listed
    apart, as are missed and cancelled ones."""
    now = time.time() if now is None else now
    tz = ZoneInfo(str(config.get("timezone") or "America/Los_Angeles"))
    skips = set(str(x) for x in config.get("skip") or ())
    start = datetime(start_day.year, start_day.month, start_day.day, tzinfo=tz)
    end = start + timedelta(days=days)
    lo, hi = start.timestamp(), end.timestamp()
    stories = list((state.get("stories") or {}).values())
    rows, missed_all = [], []
    for acct in accounts(config):
        try:
            week_slots = account_slots(acct, start, end, skips)
            taken, missed = place(stories, acct, config, tz, hi)
        except ValueError as e:
            rows.append({**acct, "error": str(e), "slot_cells": [], "beats": []})
            continue
        missed_all += [{**_brief(s), "account": acct["name"], "account_id": acct["id"]}
                       for s in missed]
        cells = [{"at": t, "local": datetime.fromtimestamp(t, tz).strftime("%a %d %b %H:%M"),
                  "story": _brief(taken[t]) if t in taken else None, "past": t < now}
                 for t in week_slots]
        week_beats = [_brief(s) for t, s in sorted(taken.items()) if lo <= t < hi]
        rows.append({**acct, "slot_cells": cells, "beats": week_beats})
    held = [_brief(s) for s in stories if s.get("state") == "held"]
    cancelled = sorted((_brief(s) for s in stories if s.get("state") == "cancelled"),
                       key=lambda s: -s["updated"])[:12]
    missed = sorted(missed_all, key=lambda s: -(s["due_at"] or 0))[:12]
    camps = sorted((dict(c) for c in (state.get("campaigns") or {}).values()),
                   key=lambda c: -(c.get("opened") or 0))[:12]
    return {"start": start.date().isoformat(), "days": days, "tz": str(tz),
            "accounts": rows, "held": held, "cancelled": cancelled, "missed": missed,
            "campaigns": camps,
            "points": {k: v for k, v in (state.get("points") or {}).items() if v}}


def _brief(s: dict) -> dict:
    f = s.get("facts") or {}
    return {"id": s["id"], "app": s.get("app"), "beat": s.get("beat"), "type": s.get("type"),
            "note": s.get("note"), "state": s.get("state"), "due_at": s.get("due_at"),
            "version": f.get("version") or "", "reason": s.get("reason") or "",
            "updated": s.get("updated") or 0, "campaign": s.get("campaign") or "",
            "talking_points": list(f.get("talking_points") or [])}


def calendar_payload(week: int = 0, now: float | None = None, folder: Path | None = None,
                     config: dict | None = None) -> dict:
    """The dashboard's read: never writes, works with the bot down, and says
    why when it cannot (an unreadable state file, a malformed publishing.toml)."""
    now = time.time() if now is None else now
    try:
        config = load_config() if config is None else config
        store = Store(folder, readonly=True)
        tz = ZoneInfo(str(config.get("timezone") or "America/Los_Angeles"))
        today = datetime.fromtimestamp(now, tz).date()
        monday = today - timedelta(days=today.weekday()) + timedelta(weeks=int(week))
        cal = calendar(store.state, config, monday, 7, now)
    except Exception as e:                # noqa: BLE001 - the page says so
        return {"ok": False, "error": f"the publishing calendar could not be read: "
                                      f"{type(e).__name__}: {e}"[:300]}
    last = max((e.get("at") or 0 for e in store.events), default=0)
    read = max((x.get("read_at") or 0 for src in store.seen.values()
                if isinstance(src, dict) for x in src.values() if isinstance(x, dict)),
               default=0)
    return {"ok": True, "week": int(week), **cal,
            "events": [{k: e.get(k) for k in ("id", "kind", "project", "at")}
                       | {"version": (e.get("facts") or {}).get("version")
                          or (e.get("facts") or {}).get("tag") or ""}
                       for e in store.events[-15:][::-1]],
            "last_event_at": last, "read_at": read,
            "configured": bool(config.get("accounts"))}
