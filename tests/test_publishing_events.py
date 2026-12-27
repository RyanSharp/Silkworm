"""Publishing v2 phase 2 (pubevents.py): App Store, TestFlight, release and
announce: events, the release campaign anchored to them, and the calendar.

The replay is Fathom 1.0.2's real review, from tests/fixtures/
fathom_1_0_2_history.json: 1.0.1 approved and released, 1.0.2 created,
submitted, approved (manual release) and released."""

import copy

from harness import *  # noqa: F401,F403

import jsonstore
import pubevents

ROOT = Path(__file__).resolve().parent.parent

FIX = Path(__file__).resolve().parent / "fixtures" / "fathom_1_0_2_history.json"
V102 = "eb1442b9-7069-4d3c-902a-98202dff3e90"
V101 = "2f89baf6-3d77-4b7d-bd9e-14024203928e"
CONFIG = {"timezone": "America/Los_Angeles", "min_gap_h": 4, "skip": [],
          "apps": {"fathom": {"release_campaign": "release"}},
          "accounts": {
              "fathom-shorts": {"platform": "youtube", "apps": ["fathom"],
                                "slots": ["Tue 17:00", "Thu 17:00", "Sat 17:00"]},
              "fathom-bluesky": {"platform": "bluesky", "apps": ["fathom"],
                                 "slots": ["Mon 12:00", "Wed 12:00", "Fri 12:00"]}}}
SOURCES = [{"source": "app_store", "project": "fathom", "app_id": "6818993851"}]


def _ts(iso: str) -> float:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def _history():
    return json.loads(FIX.read_text())


class _Fetch:
    """The outside world as one recorded reading."""

    def __init__(self, hist, reading):
        self.reading, self.hist = reading, hist
        self.asked = []

    def versions(self, app_id):
        return copy.deepcopy(self.reading["versions"])

    def whats_new(self, vid):
        self.asked.append(vid)
        return self.hist["whats_new"].get(vid, "")


def _replay(folder, hist, restart=True, store=None):
    """Every reading through pubevents.poll, a fresh Store from disk before
    each when `restart` (the bot restarting between polls)."""
    out = []
    for r in hist["readings"]:
        if restart or store is None:
            store = pubevents.Store(folder)
        out += pubevents.poll(store, SOURCES, CONFIG, _ts(r["at"]), _Fetch(hist, r))
        store.save()
    return out, store


def _camp(store, vid, rnd=1):
    return store.state["campaigns"].get(f"release:fathom:{vid}:{rnd}")


def _stories(store, cid):
    return {s["beat"]: s for s in store.state["stories"].values() if s["campaign"] == cid}


def test_replaying_fathom_1_0_2_drafts_the_campaign_once():
    print("\npubevents: Fathom 1.0.2's real review, replayed, opens one release campaign")
    hist = _history()
    folder = Path(tempfile.mkdtemp()) / "publishing"
    evs, store = _replay(folder, hist)
    kinds = [(e["facts"]["version"], e["kind"]) for e in evs]
    check("the first reading is a baseline: 1.0 and 1.0.1 already there emit nothing",
          not [e for e in evs if e["at"] == _ts(hist["readings"][0]["at"])], kinds)
    check("events: 1.0.1 live, then 1.0.2 submitted, approved, live -- and nothing else",
          kinds == [("1.0.1", "version_live"), ("1.0.2", "submitted"),
                    ("1.0.2", "approved"), ("1.0.2", "version_live")], kinds)
    check("an event is the doc's record: kind, project, at, facts, source_ref",
          all({"kind", "project", "at", "facts", "source_ref"} <= set(e) for e in evs)
          and evs[-1]["source_ref"] == V102 and evs[-1]["project"] == "fathom")
    camp = _camp(store, V102)
    check("one campaign for 1.0.2, live, anchored to its release",
          camp and camp["state"] == "live"
          and camp["anchor_at"] == _ts("2026-12-10T15:56:46Z")
          and [c for c in store.state["campaigns"].values() if c["version_id"] == V102] == [camp],
          camp)
    st = _stories(store, camp["id"])
    check("its four beats: teaser, announcement, what's new, tip",
          sorted(st) == ["announcement", "teaser", "tip", "whats-new"], sorted(st))
    live = _ts("2026-12-10T15:56:46Z")
    check("the teaser was held at submission and freed by the approval, due then",
          [h["state"] for h in st["teaser"]["history"]] == ["held", "draft"]
          and st["teaser"]["due_at"] == _ts("2026-12-09T20:22:16Z")
          and st["teaser"]["state"] == "draft", st["teaser"])
    check("announcement at go-live, what's new two days on, the tip a week on",
          st["announcement"]["due_at"] == live
          and st["whats-new"]["due_at"] == live + 2 * 86400
          and st["tip"]["due_at"] == live + 7 * 86400)
    check("the announcement carries 1.0.2's What's New and the store link",
          st["announcement"]["facts"]["whats_new"].startswith("Watching an ad to double")
          and st["announcement"]["facts"]["store_url"] == "https://apps.apple.com/app/id6818993851")
    old = _camp(store, V101)
    check("1.0.1 went live from an approval read before the baseline: no teaser, three beats",
          old and sorted(_stories(store, old["id"])) == ["announcement", "tip", "whats-new"])
    check("every story is a draft stub: nothing posted, nothing approved",
          {s["state"] for s in store.state["stories"].values()} == {"draft"})

    snap = json.dumps(store.state, sort_keys=True)
    twice = copy.deepcopy(hist)
    twice["readings"] = [r for r in hist["readings"] for _ in (0, 1)]
    folder2 = Path(tempfile.mkdtemp()) / "publishing"
    evs2, store2 = _replay(folder2, twice)
    check("every reading polled twice: the same events, the same stories",
          [e["id"] for e in evs2] == [e["id"] for e in evs]
          and json.dumps(store2.state, sort_keys=True) == snap)
    last = hist["readings"][-1]
    more = []
    for k in range(1, 6):
        s = pubevents.Store(folder)
        more += pubevents.poll(s, SOURCES, CONFIG, _ts(last["at"]) + k * 900, _Fetch(hist, last))
        s.save()
    check("five more polls after go-live, each after a restart, emit nothing and change nothing",
          more == [] and json.dumps(pubevents.Store(folder).state, sort_keys=True) == snap, more)
    check("the event log holds each event once",
          len(pubevents.Store(folder).events) == 4
          and len({e["id"] for e in pubevents.Store(folder).events}) == 4)
    _, store3 = _replay(Path(tempfile.mkdtemp()) / "publishing", hist, restart=False)
    check("...and the same drafts with no restart between polls",
          json.dumps(store3.state, sort_keys=True) == snap)


def test_a_restart_between_the_two_saves_does_not_redraft():
    print("\npubevents: a restart after stories.json and before events.json re-emits, "
          "and the router skips it")
    hist = _history()
    folder = Path(tempfile.mkdtemp()) / "publishing"
    rs = hist["readings"]
    for r in rs[:-1]:
        st = pubevents.Store(folder)
        pubevents.poll(st, SOURCES, CONFIG, _ts(r["at"]), _Fetch(hist, r))
        st.save()
    st = pubevents.Store(folder)
    evs = pubevents.poll(st, SOURCES, CONFIG, _ts(rs[-1]["at"]), _Fetch(hist, rs[-1]))
    # The crash: stories written, events.json (what the source saw) not.
    jsonstore.save(folder / "stories.json", {"version": 1, **st.state})
    after_crash = json.dumps(st.state, sort_keys=True)
    st2 = pubevents.Store(folder)
    check("the restarted source has not seen 1.0.2 live",
          st2.seen["app_store"]["fathom"]["versions"][V102]["state"] == "PENDING_DEVELOPER_RELEASE")
    again = pubevents.poll(st2, SOURCES, CONFIG, _ts(rs[-1]["at"]) + 900, _Fetch(hist, rs[-1]))
    st2.save()
    check("so it emits version_live again, with the same id",
          [e["id"] for e in again] == [e["id"] for e in evs] and again[0]["kind"] == "version_live")
    check("and the router, which applied it already, makes nothing new",
          json.dumps(st2.state, sort_keys=True) == after_crash)
    third = pubevents.Store(folder)
    check("after the full save it is never emitted again",
          pubevents.poll(third, SOURCES, CONFIG, _ts(rs[-1]["at"]) + 1800, _Fetch(hist, rs[-1])) == [])


def test_save_writes_stories_before_what_the_sources_saw():
    print("\npubevents: Store.save writes stories.json first, so a crash re-emits rather than loses")
    hist = _history()
    folder = Path(tempfile.mkdtemp()) / "publishing"
    _replay(folder, {**hist, "readings": hist["readings"][:-1]})
    st = pubevents.Store(folder)
    pubevents.poll(st, SOURCES, CONFIG, _ts(hist["readings"][-1]["at"]), _Fetch(hist, hist["readings"][-1]))
    real = jsonstore.save
    order = []

    def dying(path, data, **kw):
        order.append(Path(path).name)
        if Path(path).name == "events.json":
            raise OSError("the disk went away")
        return real(path, data, **kw)
    jsonstore.save = dying
    try:
        st.save()
        died = False
    except OSError:
        died = True
    finally:
        jsonstore.save = real
    check("stories.json is written before events.json", died and order == ["stories.json", "events.json"], order)
    back = pubevents.Store(folder)
    check("so after the crash the stories are there and the source will look again",
          any(s["beat"] == "announcement" and s["facts"]["version"] == "1.0.2"
              for s in back.state["stories"].values())
          and back.seen["app_store"]["fathom"]["versions"][V102]["state"] == "PENDING_DEVELOPER_RELEASE")


def _variant(hist, at, state):
    h = copy.deepcopy(hist)
    for r in h["readings"]:
        if r["at"] == at:
            for v in r["versions"]:
                if v["id"] == V102:
                    v["attributes"]["appStoreState"] = state
    return h


def test_a_rejected_version_cancels_its_unpublished_beats():
    print("\npubevents: 1.0.2 rejected instead of approved cancels its campaign; a resubmission "
          "opens a new round")
    hist = _history()
    rej = copy.deepcopy(hist)
    rej["readings"] = rej["readings"][:4] + [copy.deepcopy(rej["readings"][4])]
    for v in rej["readings"][-1]["versions"]:
        if v["id"] == V102:
            v["attributes"]["appStoreState"] = "REJECTED"
    folder = Path(tempfile.mkdtemp()) / "publishing"
    evs, store = _replay(folder, rej)
    camp = _camp(store, V102)
    st = _stories(store, camp["id"])
    check("a rejected event", [e["kind"] for e in evs if e["facts"]["version"] == "1.0.2"]
          == ["submitted", "rejected"])
    check("the held teaser is cancelled, with the reason on it",
          st["teaser"]["state"] == "cancelled" and "1.0.2 was rejected" in st["teaser"]["reason"],
          st["teaser"])
    check("the campaign is cancelled, with one line for the card",
          camp["state"] == "cancelled" and camp["note"].startswith("1.0.2 was rejected"), camp)
    check("no announcement was ever drafted", "announcement" not in st)

    # A draft already freed (the approval happened) is cancelled as well.
    h2 = copy.deepcopy(hist)
    pull = copy.deepcopy(h2["readings"][4])
    pull["at"] = "2026-12-10T09:00:00Z"
    for v in pull["versions"]:
        if v["id"] == V102:
            v["attributes"]["appStoreState"] = "DEVELOPER_REJECTED"
    h2["readings"] = h2["readings"][:5] + [pull]
    folder2 = Path(tempfile.mkdtemp()) / "publishing"
    _, s2 = _replay(folder2, h2)
    c2 = _camp(s2, V102)
    t2 = _stories(s2, c2["id"])["teaser"]
    check("pulled after approval: the freed teaser is cancelled; the note says withdrawn",
          t2["state"] == "cancelled" and "withdrawn" in c2["note"], (t2, c2["note"]))

    # Resubmitted, approved, released: round two, round one untouched.
    resub = copy.deepcopy(rej)
    tail = copy.deepcopy(hist["readings"][3:])
    for i, r in enumerate(tail):
        r["at"] = f"2026-12-1{2 + i}T18:00:00Z"
    resub["readings"] += tail
    folder3 = Path(tempfile.mkdtemp()) / "publishing"
    _, s3 = _replay(folder3, resub)
    r1, r2 = _camp(s3, V102, 1), _camp(s3, V102, 2)
    check("the resubmission opens round 2 of the campaign; round 1 stays cancelled",
          r1["state"] == "cancelled" and bool(r2) and r2["state"] == "live", (r1, r2))
    check("round 2 has its own four beats; round 1's teaser is still cancelled",
          bool(r2) and sorted(_stories(s3, r2["id"])) == ["announcement", "teaser", "tip", "whats-new"]
          and _stories(s3, r1["id"])["teaser"]["state"] == "cancelled")
    check("round 2 opened at the resubmission, its teaser held until approved again",
          bool(r2) and r2["opened"] == _ts(tail[0]["at"])
          and [h["state"] for h in _stories(s3, r2["id"])["teaser"]["history"]] == ["held", "draft"])

    # Rejected twice: the second rejection cancels round 2 as the first did round 1.
    twice = copy.deepcopy(rej)
    again = copy.deepcopy(rej["readings"][3:])
    for i, r in enumerate(again):
        r["at"] = f"2026-12-2{i}T18:00:00Z"
    twice["readings"] += again
    _, s4 = _replay(Path(tempfile.mkdtemp()) / "publishing", twice)
    q1, q2 = _camp(s4, V102, 1), _camp(s4, V102, 2)
    check("a second rejection cancels round 2 too",
          bool(q1 and q2) and q1["state"] == q2["state"] == "cancelled"
          and _stories(s4, q2["id"]).get("teaser", {}).get("state") == "cancelled", (q1, q2))
    check("each transition is its own event: submitted, rejected, submitted, rejected",
          [e["kind"] for e in pubevents.Store(s4.folder).events if e["facts"]["version"] == "1.0.2"]
          == ["submitted", "rejected", "submitted", "rejected"])


def test_going_live_with_no_approval_seen_cancels_a_held_teaser():
    print("\npubevents: straight from review to live (an approval no poll caught)")
    hist = _history()
    h = copy.deepcopy(hist)
    h["readings"] = h["readings"][:4] + h["readings"][-1:]
    folder = Path(tempfile.mkdtemp()) / "publishing"
    evs, store = _replay(folder, h)
    st = _stories(store, _camp(store, V102)["id"])
    check("only version_live is emitted for the jump",
          [e["kind"] for e in evs if e["facts"]["version"] == "1.0.2"] == ["submitted", "version_live"])
    check("the held teaser is cancelled as overtaken; the after-beats are drafted",
          st["teaser"]["state"] == "cancelled" and "went live before" in st["teaser"]["reason"]
          and st["announcement"]["state"] == "draft")


def test_trader_is_never_an_event_source():
    print("\npubevents: trader stays out, wherever it is named")
    recs = [{"slug": "trader", "scope": {"cwd": "/tmp/trader"}},
            {"slug": "fathom", "scope": {"cwd": "/tmp/fathom", "branch": "main"}}]
    hcfg = {"apps": {"fathom": "1", "trader": "2"}, "trader": {"project": "trader"}}
    srcs = pubevents.sources_for(recs, hcfg, {"apps": {"fathom": {}, "trader": {}}})
    check("no source of any kind for trader, though health.toml and publishing.toml name it",
          {s["project"] for s in srcs} == {"fathom"}
          and {s["source"] for s in srcs} == {"app_store", "testflight", "releases", "announce"},
          srcs)
    hcfg2 = {"apps": {"fathom": "1", "quant": "3"}, "trader": {"project": "quant"}}
    check("whatever health.toml calls the trader project",
          "quant" not in {s["project"] for s in pubevents.sources_for([], hcfg2, {})})
    state = {}
    ev = pubevents.event("version_live", "trader", 1.0, {"version": "9", "version_id": "x"},
                         "app_store", "x", 1)
    touched = pubevents.apply_events(state, [ev], CONFIG, 1.0)
    check("an event naming trader is dropped by the router", touched == []
          and not state["stories"] and not state["campaigns"])
    acc = pubevents.accounts({"accounts": {"a": {"apps": ["trader", "fathom"]}}})
    check("an account never carries trader beats", acc[0]["apps"] == ["fathom"])
    folder = Path(tempfile.mkdtemp())
    store = pubevents.Store(folder)
    asked = []

    class F:
        def versions(self, app):
            asked.append(app)
            return []
    pubevents.poll(store, [{"source": "app_store", "project": "trader", "app_id": "2"}],
                   CONFIG, 1.0, F())
    check("poll refuses a trader source even if one is handed to it", asked == [])


def test_announce_points_feed_the_next_whats_new():
    print("\npubevents: announce: lines are talking points, never posts")
    seen = None
    evs, seen = pubevents.observe_announce(seen, "fathom", "aaa", [], 1.0)
    check("the first reading records the head only", evs == [] and seen["head"] == "aaa")
    commits = [("bbb", "Daily puzzle\n\nannounce: a daily puzzle, the same for everyone\n"),
               ("ccc", "fix a typo"),
               ("ddd", "Streaks\nANNOUNCE: streaks, with freezes")]
    evs, seen = pubevents.observe_announce(seen, "fathom", "ddd", commits, 2.0)
    check("one announce event per commit carrying the line",
          [(e["source_ref"], e["facts"]["points"]) for e in evs]
          == [("bbb", ["a daily puzzle, the same for everyone"]),
              ("ddd", ["streaks, with freezes"])] and seen["head"] == "ddd")
    state = {}
    pubevents.apply_events(state, evs, CONFIG, 2.0)
    check("held as talking points; no story", not state["stories"]
          and [p["text"] for p in state["points"]["fathom"]]
          == ["a daily puzzle, the same for everyone", "streaks, with freezes"])
    live = pubevents.event("version_live", "fathom", 10.0,
                           {"version": "1.1.0", "version_id": "v11", "whats_new": "x",
                            "store_url": "u"}, "app_store", "v11", 1)
    pubevents.apply_events(state, [live], CONFIG, 10.0)
    wn = state["stories"]["release:fathom:v11:1:whats-new"]
    check("the next release's what's-new carousel takes them; the pool empties",
          wn["facts"]["talking_points"] == ["a daily puzzle, the same for everyone",
                                            "streaks, with freezes"]
          and state["points"]["fathom"] == []
          and "talking_points" not in state["stories"]["release:fathom:v11:1:announcement"]["facts"])


def test_applied_event_ids_are_capped():
    print("\npubevents: stories.json remembers a bounded number of applied ids")
    check("the cap covers everything events.json can hold",
          pubevents.APPLIED_KEEP >= pubevents.Store.EVENTS_KEEP)
    n = pubevents.APPLIED_KEEP + 50
    evs = [pubevents.event("announce", "fathom", float(i), {"sha": f"s{i}", "points": []},
                           "announce", f"s{i}") for i in range(n)]
    state = {}
    pubevents.apply_events(state, evs[:10], CONFIG, 1.0)
    keep = state["applied"]
    pubevents.apply_events(state, evs, CONFIG, 2.0)
    check("only the newest ids are kept, oldest dropped first",
          state["applied"] == [e["id"] for e in evs[-pubevents.APPLIED_KEEP:]])
    check("trimmed in place, so the state dict's list stays the one saved",
          state["applied"] is keep)
    before = copy.deepcopy(state)
    pubevents.apply_events(state, evs[-pubevents.Store.EVENTS_KEEP:], CONFIG, 3.0)
    check("re-emitting what events.json still holds changes nothing", state == before)


def test_testflight_and_release_tags():
    print("\npubevents: TestFlight builds and !release tags")
    b = lambda bid, st: {"id": bid, "attributes": {"version": bid[-3:], "processingState": st}}  # noqa: E731
    evs, seen = pubevents.observe_testflight(None, "fathom", [b("b-100", "VALID")], 1.0)
    check("baseline: a build already valid is not news", evs == [])
    evs, seen = pubevents.observe_testflight(seen, "fathom", [b("b-101", "PROCESSING"), b("b-100", "VALID")], 2.0)
    check("processing is not valid yet", evs == [])
    inc = [{"type": "preReleaseVersions", "id": "p", "attributes": {"version": "1.1.0"}}]
    evs, seen = pubevents.observe_testflight(seen, "fathom", [b("b-101", "VALID")], 3.0, inc)
    check("build_valid once it reads VALID, with its version",
          [(e["kind"], e["facts"]["build"], e["facts"]["version"]) for e in evs]
          == [("build_valid", "101", "1.1.0")])
    evs2, _ = pubevents.observe_testflight(seen, "fathom", [b("b-101", "VALID")], 4.0)
    check("and never again", evs2 == [])
    state = {}
    pubevents.apply_events(state, evs, CONFIG, 3.0)
    check("with no public TestFlight link configured, no draft", not state["stories"])
    cfg = copy.deepcopy(CONFIG)
    cfg["apps"]["fathom"]["testflight_link"] = "https://testflight.apple.com/join/x"
    state = {}
    pubevents.apply_events(state, evs, cfg, 3.0)
    check("with one, a single draft", list(state["stories"]) == ["tf:fathom:b-101"])

    evs, seen = pubevents.observe_releases(None, "mondays", ["backend/v1.0.0", "ios/v1.4.0", "v2"], 1.0)
    check("tags: the first reading is a baseline", evs == [] and seen["tags"] == ["backend/v1.0.0", "ios/v1.4.0"])
    evs, seen = pubevents.observe_releases(seen, "mondays",
                                           ["backend/v1.0.0", "ios/v1.4.0", "ios/v1.5.0"], 2.0)
    check("release_shipped for a new <target>/v<version> tag",
          [(e["kind"], e["facts"]["target"], e["facts"]["version"]) for e in evs]
          == [("release_shipped", "ios", "1.5.0")])
    state = {}
    pubevents.apply_events(state, evs, CONFIG, 2.0)
    check("recorded, never drafted", not state["stories"] and not state["campaigns"])


def test_the_campaign_template_and_offsets():
    print("\npubevents: publishing/campaigns/release.toml")
    t = pubevents.load_campaign("release")
    check("the shipped release campaign: teaser before, three after",
          [(b["name"], b["offset"]) for b in t["beats"]]
          == [("teaser", -3 * 86400), ("announcement", 0), ("whats-new", 2 * 86400),
              ("tip", 7 * 86400)], t)
    check("offsets parse", pubevents.parse_offset("event+6h") == 6 * 3600
          and pubevents.parse_offset(" event ") == 0)
    try:
        pubevents.parse_offset("tomorrow")
        bad = False
    except ValueError:
        bad = True
    check("a beat time that isn't one is refused", bad)
    cfg = pubevents.load_config()
    check("publishing.toml names no trader app or account",
          "trader" not in (cfg.get("apps") or {})
          and not any("trader" in (a.get("apps") or []) for a in (cfg.get("accounts") or {}).values()))
    check("every configured slot parses", all(pubevents._slot_times(s) is not None
          for a in (cfg.get("accounts") or {}).values() for s in a.get("slots") or ()))


def test_the_calendar_places_beats_in_slots():
    print("\npubevents: the calendar, from the replay's end state")
    hist = _history()
    folder = Path(tempfile.mkdtemp()) / "publishing"
    _, store = _replay(folder, hist)
    from datetime import date
    now = _ts("2026-12-10T16:00:00Z")
    cal = pubevents.calendar(store.state, CONFIG, date(2026, 12, 7), 7, now)
    rows = {r["id"]: r for r in cal["accounts"]}
    def placed(acct):
        return [(c["local"], c["story"]["beat"], c["story"]["version"])
                for c in rows[acct]["slot_cells"] if c["story"]]
    shorts = placed("fathom-shorts")
    check("Shorts (Tue/Thu/Sat 17:00): 1.0.1's announcement Tue, 1.0.2's teaser Thu,"
          " its announcement Sat", shorts[:1] == [("Tue 08 Dec 17:00", "announcement", "1.0.1")]
          and ("Thu 10 Dec 17:00", "teaser", "1.0.2") in shorts
          and ("Sat 12 Dec 17:00", "announcement", "1.0.2") in shorts, shorts)
    sky = placed("fathom-bluesky")
    check("Bluesky (Mon/Wed/Fri 12:00): each beat in the first free slot at or after its time",
          ("Fri 11 Dec 12:00", "teaser", "1.0.2") in sky, sky)
    check("every slot of the week is listed, full or empty",
          len(rows["fathom-shorts"]["slot_cells"]) == 3 and len(rows["fathom-bluesky"]["slot_cells"]) == 3)
    check("a beat never shares a slot", all(len({c["story"]["id"] for c in r["slot_cells"] if c["story"]})
          == len([c for c in r["slot_cells"] if c["story"]]) for r in cal["accounts"]))
    cfg = copy.deepcopy(CONFIG)
    cfg["skip"] = ["12-10"]
    cal2 = pubevents.calendar(store.state, cfg, date(2026, 12, 7), 7, now)
    r2 = {r["id"]: r for r in cal2["accounts"]}
    check("a skip day has no slots", not any("10 Dec" in c["local"] for c in r2["fathom-shorts"]["slot_cells"]))
    cfg["min_gap_h"] = 24 * 3
    cal3 = pubevents.calendar(store.state, cfg, date(2026, 12, 7), 7, now)
    times = [c["at"] for c in {r["id"]: r for r in cal3["accounts"]}["fathom-shorts"]["slot_cells"] if c["story"]]
    check("the minimum gap spaces an account's beats",
          all(b - a >= 72 * 3600 for a, b in zip(times, times[1:])), times)


def test_the_dashboard_read_writes_nothing():
    print("\npubevents: calendar_payload is a reader")
    empty = Path(tempfile.mkdtemp()) / "publishing"
    got = pubevents.calendar_payload(0, _ts("2026-12-26T18:00:00Z"), empty, CONFIG)
    check("with no state yet it answers, empty", got["ok"] and got["events"] == []
          and all(not c["story"] for r in got["accounts"] for c in r["slot_cells"]), got)
    check("and creates nothing", not empty.exists())
    folder = Path(tempfile.mkdtemp()) / "publishing"
    _replay(folder, _history())
    before = {p.name: p.read_bytes() for p in folder.iterdir()}
    got = pubevents.calendar_payload(-2, _ts("2026-12-26T18:00:00Z"), folder, CONFIG)
    check("two weeks back is the week of 1.0.2's release",
          got["start"] == "2026-12-07"
          and any(c["story"] for r in got["accounts"] for c in r["slot_cells"]))
    check("the latest events, newest first", got["events"][0]["version"] == "1.0.2"
          and got["events"][0]["kind"] == "version_live")
    check("the files are byte-for-byte as they were",
          {p.name: p.read_bytes() for p in folder.iterdir()} == before)


def test_state_files_are_ignored_and_templates_are_not():
    print("\npubevents: git-ignored state, tracked templates")
    out = subprocess.run(["git", "check-ignore", "publishing/events.json", "publishing/stories.json",
                          "publishing/events.json.prev"], capture_output=True, text=True, cwd=ROOT)
    check("events.json, stories.json and their sidecars are ignored",
          out.stdout.split() == ["publishing/events.json", "publishing/stories.json",
                                 "publishing/events.json.prev"], out.stdout)
    out = subprocess.run(["git", "check-ignore", "publishing/campaigns/release.toml",
                          "publishing.toml"], capture_output=True, text=True, cwd=ROOT)
    check("the templates and publishing.toml are tracked", out.stdout.strip() == "")
    check("the store writes only those two names",
          {pubevents.EVENTS.name, pubevents.STORIES.name} == {"events.json", "stories.json"})


CAL_DRIVER = r"""
// The Calendar panel drawn by the page's own functions, from a payload the
// server would send, against a stub DOM; records every request.
const fs = require("fs");
const src = fs.readFileSync(process.argv[2], "utf8");
const payload = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
process.on("unhandledRejection", e => { console.error(e); process.exit(1); });
function el(id) {
  return {id, textContent: "", value: "", innerHTML: "", style: {}, dataset: {}, children: [], className: "",
    attrs: {}, setAttribute(k, v) { this.attrs[k] = v; }, getAttribute(k) { return this.attrs[k]; },
    classList: {add() {}, remove() {}, toggle() {}, contains() { return false; }},
    appendChild(c) { return c; }, addEventListener(k, f) { (this.on = this.on || {})[k] = f; },
    querySelector() { return null; }, querySelectorAll() { return []; }, focus() {}};
}
const els = {};
const byId = id => els[id] || (els[id] = el(id));
globalThis.document = {getElementById: byId, createElement: () => el("new"), hidden: false,
  querySelector: () => null, querySelectorAll: () => [], addEventListener() {}, body: el("body")};
globalThis.window = {addEventListener() {}, location: {search: ""}, innerWidth: 1280};
globalThis.setInterval = () => 0;
globalThis.setTimeout = () => 0;
const asked = [];
globalThis.fetch = async (url, opts) => {
  asked.push({url, method: (opts && opts.method) || "GET"});
  let out = {ok: true};
  if (url.startsWith("/api/calendar")) out = payload;
  else if (url.startsWith("/api/sessions")) out = {sessions: [], slack: {}};
  else if (url.startsWith("/api/stats")) out = {total_cost: 0, cache_rate: null, threads: 0, days: [], models: []};
  return {status: 200, headers: {get: () => null}, json: async () => out};
};
(0, eval)(src + `;globalThis.__t = {calHtml, deskNav, deskQuery, calStep, calIsOpen, refreshCal};
  globalThis.__w = () => calWeek;`);
const T = globalThis.__t, tick = () => new Promise(r => setImmediate(r));
(async () => {
  const html = T.calHtml(payload);
  T.deskNav("calendar");
  await tick(); await tick();
  const open = T.calIsOpen(), q1 = T.deskQuery().toString();
  await T.calStep(-2); await tick();
  const q2 = T.deskQuery().toString();
  const drawn = byId("callist").innerHTML;
  const failed = T.calHtml({ok: false, error: "the publishing state could not be read: <b>x</b>"});
  console.log(JSON.stringify({html, open, q1, q2, drawn, failed, week: globalThis.__w(),
    asked: asked.filter(a => a.url.startsWith("/api/calendar"))}));
})();
"""


def test_the_calendar_view_draws_the_replay():
    sys.argv = ["x"]
    import re
    import visualizer as V
    print("\nthe dashboard's Calendar: a read-only panel over GET /api/calendar")
    js = re.search(r"<script>(.*?)</script>", V.PAGE, re.S).group(1)
    block = js[js.index("// --- the Calendar ---"):js.index("// --- the Playground ---")]
    check("the panel's script posts nothing and reads only /api/calendar",
          "POST" not in block and "fetch(" not in block and "taskCall" not in block
          and set(re.findall(r'readJSON\("([^"?]+)', block)) == {"/api/calendar"})
    check("the sidebar and the phone's More both open it",
          """id="sn-calendar" onclick="deskNav('calendar')\"""" in V.PAGE
          and """id="mr-calendar" onclick="moreGo('calendar')\"""" in V.PAGE)
    folder = Path(tempfile.mkdtemp()) / "publishing"
    _replay(folder, _history())
    payload = pubevents.calendar_payload(-2, _ts("2026-12-26T18:00:00Z"), folder, CONFIG)
    # Planted markup in what the page shows: it must arrive as text.
    payload["accounts"][0]["name"] = "<img src=x onerror=alert(1)>"
    payload["accounts"][0]["slot_cells"][1]["story"]["note"] = '"><script>alert(2)</script>'
    node = shutil.which("node")
    if not node:
        node_missing("the Calendar's own code is run here")
        return
    d = Path(tempfile.mkdtemp())
    (d / "dash.js").write_text(js)
    (d / "drive.js").write_text(CAL_DRIVER)
    (d / "payload.json").write_text(json.dumps(payload))
    p = subprocess.run([node, str(d / "drive.js"), str(d / "dash.js"), str(d / "payload.json")],
                       capture_output=True, text=True, timeout=120,
                       env=dict(os.environ, TZ="America/Los_Angeles"))
    if p.returncode != 0:
        check("the Calendar's javascript runs", False, p.stderr.strip()[-1500:])
        return
    o = json.loads(p.stdout)
    text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", o["html"]))
    check("each account's week of slots, with 1.0.2's beats where they land",
          o["html"].count('class="cal-acct"') == 2 and "Thu 10 Dec 17:00" in text
          and "fathom 1.0.2 · Teaser" in text and "fathom 1.0.2 · Announcement" in text, text[:800])
    check("empty slots say so; unconnected accounts say so",
          "empty" in text and "not connected yet" in text)
    check("the campaigns and the latest events are listed",
          "fathom 1.0.2 · release" in text and "version_live" in text)
    check("planted markup arrives escaped, never as tags",
          "<img src=x" not in o["html"] and "<script>" not in o["html"]
          and "&lt;img src=x onerror=alert(1)&gt;" in o["html"], o["html"][:400])
    check("an unreadable state says why, escaped", "&lt;b&gt;x&lt;/b&gt;" in o["failed"])
    check("the sidebar opens it and the address names it",
          o["open"] and o["q1"] == "view=calendar" and o["q2"] == "view=calendar&week=-2"
          and o["week"] == -2, o)
    check("it asked for this week, then two weeks back, and nothing else",
          [a["url"] for a in o["asked"]] == ["/api/calendar?week=0", "/api/calendar?week=-2"]
          and {a["method"] for a in o["asked"]} == {"GET"}, o["asked"])
    check("the drawn panel is the same rendering", "fathom 1.0.2" in o["drawn"])


def _draft(sid, app, due, beat="announcement"):
    return {"id": sid, "app": app, "kind": "campaign_beat", "campaign": sid.rsplit(":", 1)[0],
            "beat": beat, "type": beat, "note": "", "at": "event", "event": "e", "facts": {"version": sid},
            "state": "draft", "due_at": due, "created": due, "updated": due, "reason": "", "history": []}


def test_old_drafts_never_fill_later_weeks():
    print("\npubevents: a draft nothing posted is missed after its window, not pushed into next month")
    from datetime import date
    old = {f"release:fathom:v{m}:1:{b}": _draft(f"release:fathom:v{m}:1:{b}", "fathom",
                                               _ts(f"2026-{m:02d}-03T17:00:00Z") + k * 86400, b)
           for m in (6, 8, 10) for k, b in enumerate(("announcement", "whats-new", "tip"))}
    new = _draft("release:fathom:v12:1:teaser", "fathom", _ts("2027-01-05T18:00:00Z"), "teaser")
    state = {"stories": {**old, new["id"]: new}}
    cfg = {**CONFIG, "accounts": {"fathom-shorts": CONFIG["accounts"]["fathom-shorts"]}}
    now = _ts("2027-01-04T18:00:00Z")
    week = pubevents.calendar(state, cfg, date(2027, 1, 4), 7, now)
    got = [c["story"]["id"] for c in week["accounts"][0]["slot_cells"] if c["story"]]
    check("the week of 2027-01-04 holds only the new teaser", got == [new["id"]], got)
    seen_in = {}
    for wk in range(-30, 2):
        d = date(2027, 1, 4) + timedelta(weeks=wk)
        cal = pubevents.calendar(state, cfg, d, 7, now)
        for c in cal["accounts"][0]["slot_cells"]:
            if c["story"]:
                seen_in.setdefault(c["story"]["id"], set()).add(c["at"])
    check("whichever week is looked at, each beat is in exactly one slot",
          all(len(v) == 1 for v in seen_in.values()), {k: len(v) for k, v in seen_in.items() if len(v) != 1})
    cfg2 = {**cfg, "slip_days": 1}
    tight = pubevents.calendar(state, cfg2, date(2026, 6, 1), 7, now)
    check("a beat with no slot inside its window is listed as missed, with the account it missed",
          any(m["id"].startswith("release:fathom:v6:1:") and m["account_id"] == "fathom-shorts"
              for m in tight["missed"]), tight["missed"])
    clash = {"a": _draft("c:a", "fathom", _ts("2026-12-15T00:30:00Z")),       # Mon 16:30 PT
             "b": _draft("c:b", "fathom", _ts("2026-12-15T00:00:00Z"))}       # Mon 16:00 PT
    cfg3 = {**CONFIG, "min_gap_h": 30,
            "accounts": {"x": {"apps": ["fathom"], "slots": ["Tue 17:00", "Wed 08:00", "Wed 23:30"]}}}
    taken, _ = pubevents.place(list(clash.values()), pubevents.accounts(cfg3)[0], cfg3,
                               pubevents.ZoneInfo("America/Los_Angeles"), _ts("2026-12-20T00:00:00Z"))
    ts = sorted(taken)
    check("the minimum gap holds against every taken slot, not just the last",
          all(b - a >= 30 * 3600 for a, b in zip(ts, ts[1:])) and len(ts) == 2,
          [datetime.fromtimestamp(t).isoformat() for t in ts])


def test_a_version_restored_to_sale_does_not_go_live_twice():
    print("\npubevents: pulled from sale and restored, or out of the list and back")
    hist = _history()
    folder = Path(tempfile.mkdtemp()) / "publishing"
    _, store = _replay(folder, hist)
    camp = _camp(store, V102)
    anchor = camp["anchor_at"]
    store.state.setdefault("points", {})["fathom"] = [{"text": "queued", "sha": "s", "at": 1.0}]
    store.save()
    last = hist["readings"][-1]
    pulled = copy.deepcopy(last)
    for v in pulled["versions"]:
        if v["id"] == V102:
            v["attributes"]["appStoreState"] = "DEVELOPER_REMOVED_FROM_SALE"
    gone = copy.deepcopy(last)
    gone["versions"] = [v for v in gone["versions"] if v["id"] != V102]
    evs = []
    for k, r in enumerate((pulled, last, gone, last), 1):
        st = pubevents.Store(folder)
        evs += pubevents.poll(st, SOURCES, CONFIG, _ts(last["at"]) + k * 3600, _Fetch(hist, r))
        st.save()
    st = pubevents.Store(folder)
    check("no second version_live, from sale and back or out of the list and back", evs == [], evs)
    check("the anchor stays and the queued talking point waits for the next release",
          _camp(st, V102)["anchor_at"] == anchor
          and [p["text"] for p in st.state["points"]["fathom"]] == ["queued"])
    ev = pubevents.event("version_live", "fathom", anchor + 86400,
                         {"version": "1.0.2", "version_id": V102}, "app_store", V102, 99)
    pubevents.apply_events(st.state, [ev], CONFIG, anchor + 86400)
    check("and the router itself ignores a second go-live of a live campaign",
          _camp(st, V102)["anchor_at"] == anchor
          and [p["text"] for p in st.state["points"]["fathom"]] == ["queued"])


def test_announce_starts_again_when_its_commit_is_gone():
    print("\npubevents: announce: after a force-push or re-clone")
    repo = Path(tempfile.mkdtemp()) / "r"
    repo.mkdir()
    g = lambda *a: subprocess.run(["git", "-C", str(repo), *a], capture_output=True, text=True, check=True).stdout.strip()  # noqa: E731
    g("init", "-q", "-b", "main")
    g("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "one")
    head1 = g("rev-parse", "HEAD")
    g("-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m",
      "two\n\nannounce: the second thing")
    f = pubevents.LiveFetch(health_cfg={})
    head, commits = f.commits(str(repo), "main", head1)
    check("the range since the last head is read", [m.strip().splitlines()[0] for _, m in commits] == ["two"])
    head, commits = f.commits(str(repo), "main", "0" * 40)
    check("a last-seen commit that is gone re-baselines at the head, rather than failing every poll",
          head == g("rev-parse", "HEAD") and commits == [])


def test_a_malformed_config_says_why():
    print("\npubevents: /api/calendar with a bad publishing.toml")
    got = pubevents.calendar_payload(0, 1.0, Path(tempfile.mkdtemp()), {"timezone": "Mars/Olympus"})
    check("ok false, with the reason", got["ok"] is False and "Mars/Olympus" in got["error"], got)
    bad = {**CONFIG, "accounts": {"x": {"apps": ["fathom"], "slots": ["Someday 99:00"]}}}
    got = pubevents.calendar_payload(0, 1.0, Path(tempfile.mkdtemp()), bad)
    check("a bad slot is that account's error, the rest still drawn",
          got["ok"] and "not a slot" in got["accounts"][0]["error"])
