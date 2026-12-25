"""Talk mode's debug overlay, for tuning on the owner's phone (voice phase 3):
the thresholds kept on the phone (talkTuned, talkVadOpts, makeVad.set), the
sound route asked of iOS (talkRoute), each turn's record of when its lines
arrived (talkFinish), the counts of false starts and barge-ins, the report
it sends (/api/talk-report), and the mini's summary of those reports
(voice.summarize_talk_reports, `silkworm voice report`).

The page's own javascript runs under node with tests/test_talk.py's small DOM
and fake Web Audio. What the overlay is for -- the phone's own microphone,
echo cancellation and the tailnet -- is still the owner's to try
(docs/talk-phone-checklist.md)."""

from harness import *  # noqa: F401,F403

import re
import subprocess as _sp

import test_talk as TT


#: A fresh localStorage (the shared prelude's _store, emptied), and a mic
#: that says what it granted.
EXTRA = r"""
for (const k of Object.keys(_store)) delete _store[k];
_nav.mediaDevices.getUserMedia = async c => {
  _mic.asked.push(c);
  const t = {stopped: false, stop(){ t.stopped = true; },
             getSettings: () => ({echoCancellation: true, noiseSuppression: false, sampleRate: 48000, deviceId: "abcdefabcdefabcdef"})};
  _mic.tracks.push(t);
  return {getTracks: () => [t], getAudioTracks: () => [t]};
};
_nav.standalone = true;
"""

DRIVE = r"""
const tick = async (n) => { for (let i = 0; i < (n || 12); i++) await new Promise(r => setImmediate(r)); };
const wait = ms => new Promise(r => _realSetTimeout(r, ms));
const frame = (level) => new Float32Array(960).fill(level);
function nd(...evs) { return evs.map(e => JSON.stringify(e) + "\n").join(""); }
(async () => {
  const out = {};

  // --- the thresholds a phone keeps: bounded, junk ignored ---
  out.tuned = {
    junk: talkTuned("not json"), arr: talkTuned("[1]"), nul: talkTuned(null),
    clamp: talkTuned({on: 5, off: -1, startFrames: 2.6, endMs: 10, speakingBoost: 99, preRollMs: "300", bogus: 1}),
    offAboveOn: talkTuned({on: 0.01, off: 0.05}),
    offAboveDefault: talkTuned({off: 0.05}),
    blank: talkTuned({on: "", endMs: null}),
  };
  out.optsDefault = talkVadOpts();
  _store.talkVad = JSON.stringify({on: 0.05, endMs: 900});
  out.optsStored = talkVadOpts();
  _store.talkVad = JSON.stringify({on: 0.005});
  out.optsLowStart = talkVadOpts();
  _store.talkVad = "{}";
  out.routeDefault = talkRoute();
  _store.talkRoute = "speakerphone!";
  out.routeBad = talkRoute();
  _store.talkRoute = "playback";
  out.routeSet = talkRoute();

  // --- the meter's scale ---
  out.meter = [talkMeterPct(0), talkMeterPct(0.001), talkMeterPct(0.3), talkMeterPct(1), talkMeterPct(0.02)];

  // --- the detector: its level, live retuning, and starts while it speaks ---
  {
    const v = makeVad(20);
    v.push(frame(0.03), false);
    out.level = Math.round(v.level * 1000) / 1000;
    v.set({on: 0.05});                              // raised mid-stream
    let r = null;
    for (let i = 0; i < 5; i++) r = v.push(frame(0.03), false) || r;
    out.raisedQuiet = r;
    v.set({on: 0.01, startFrames: 2});
    r = null;
    for (let i = 0; i < 2; i++) r = v.push(frame(0.03), false) || r;
    out.loweredStarts = r;
    out.startedSpeakingFalse = v.startedSpeaking;
    const v2 = makeVad(20);
    for (let i = 0; i < 20; i++) v2.push(frame(0.01), true);   // barge-in: its own sound first
    for (let i = 0; i < 5; i++) v2.push(frame(0.2), true);
    out.startedSpeakingTrue = v2.startedSpeaking;
    out.optsCopy = (() => { const o = v.opts; o.on = 9; return v.opts.on; })();
  }

  // --- the overlay opens from storage, and the call uses the stored route ---
  operatorHome = "D1:1.0";
  active = {key: "D1:1.0", title: "Operator", kind: "thread"};
  _store.talkDebug = "1";
  _store.talkVad = JSON.stringify({on: 0.03});
  openTalk("D1:1.0");
  out.debugOpen = {debug: talk.debug, hidden: _el("tkdebug").hidden, pressed: _el("tkdbg").getAttribute("aria-pressed"),
                   built: /tks-on/.test(_el("tkdebug").innerHTML) && /tkmeter/.test(_el("tkdebug").innerHTML),
                   routeSelected: /value="playback" selected/.test(_el("tkdebug").innerHTML)};
  await talkStart();
  await tick();
  out.started = {session: _nav.audioSession.type, micAsks: talk.micAsks, env: talk.env,
                 vadOn: talk.vad.opts.on, rttPings: _fetched.filter(f => f.url.startsWith("/api/build?talkping=")).length,
                 rtt: talk.rtt.length};
  out.envDrawn = _el("tkdbinfo").innerHTML;
  // Tuned mid-call: the call's detector changes now, and storage keeps it.
  talkTune("on", "0.08");
  out.tunedMid = {vad: talk.vad.opts.on, stored: JSON.parse(_store.talkVad).on};
  talkTune("on", "0.03");
  const mic = data => _audio.nodes[_audio.nodes.length - 1].port.onmessage({data});
  const say = (level, ms) => { for (let i = 0; i < Math.ceil(ms / 20); i++) mic(frame(level)); };

  // --- one turn: when each line arrived, and the bot's timings ---
  _clips["/api/talk/audio/aaaaaaaa.wav"] = {delay: 40, duration: 0.5};
  _clips["/api/talk/audio/bbbbbbbb.wav"] = {delay: 0, duration: 1.0};
  _talkAnswer = () => ({ok: true, status: 200, body: streamBody([
    nd({stage: "start", id: "t1"}),
    nd({stage: "stt", text: "What's <b>running</b>?"}),
    nd({stage: "ack", text: "On it.", audio: "/voice/audio/aaaaaaaa.wav"}),
    nd({stage: "sentence", text: "Two tasks.", audio: "/voice/audio/bbbbbbbb.wav"}),
    nd({stage: "done", timings: {stt_done: 260, ack_sent: 310, first_sentence_audio: 2500, total: 4000}}),
  ])});
  say(0.1, 400); say(0, 800);
  await tick();
  // "done" is in; the ack clip (40 ms to fetch) is not, nor the sentence behind it.
  out.atDone = talk.recs[0] ? {outcome: talk.recs[0].outcome, heard: talk.recs[0].heardAfterMs,
                                reply: talk.recs[0].replyHeardMs} : null;
  await wait(80); await tick();
  out.rec = talk.recs[0];
  out.counts1 = Object.assign({}, talk.counts);
  out.lastDrawn = _el("tkdbinfo").innerHTML;

  // --- you, while its reply still plays (its first clip waited out the
  // floor you held after pausing, TALK_VAD.holdMs; the clock is put inside
  // it): half-duplex drops it, counted, and sends nothing ---
  _audio.ctx.currentTime = talk.playStart + 0.1;
  const talks0 = _fetched.filter(f => f.url === "/api/talk").length;
  say(0.1, 200); say(0, 800);
  await tick();
  out.duringReply = {sent: _fetched.filter(f => f.url === "/api/talk").length - talks0,
                     counts: Object.assign({}, talk.counts)};
  _audio.ctx.currentTime = 100;                   // the reply over, and its tail

  // --- nothing heard: a false start, counted ---
  _talkAnswer = () => ({ok: true, status: 200, body: streamBody([
    nd({stage: "start", id: "t2"}), nd({stage: "done", error: "heard nothing", timings: {}}),
  ])});
  say(0.1, 200); say(0, 800);
  await tick(); await wait(20); await tick();
  out.counts2 = Object.assign({}, talk.counts);
  out.rec2 = talk.recs[1] && talk.recs[1].outcome;

  // --- talked over while it streams: recorded as such ---
  let release;
  const gate = {at: 1, p: new Promise(r => { release = r; })};
  _talkAnswer = () => ({ok: true, status: 200, body: streamBody([nd({stage: "start", id: "t3"}),
    nd({stage: "sentence", text: "late", audio: "/voice/audio/bbbbbbbb.wav"})], gate)});
  say(0.1, 200); say(0, 800);
  await tick();
  _audio.ctx.currentTime += 1.1;                  // past the floor after your pause: not "going on"
  say(0.2, 100);                                  // you again, over it
  release(); await tick(); await wait(10); await tick();
  out.counts3 = Object.assign({}, talk.counts);
  out.rec3 = talk.recs[2] && talk.recs[2].outcome;

  // --- the report, and sending it ---
  const rep = talkReport();
  out.report = {keys: Object.keys(rep).sort(), turns: rep.turns.length, thread: rep.thread, route: rep.route,
                thresholdsOn: rep.thresholds.on};
  {
    const base = globalThis.fetch;
    globalThis.fetch = async (u, o) => { const r = await base(u, o);
      return String(u) === "/api/talk-report" ? Object.assign({}, r, {json: async () => ({ok: true})}) : r; };
    await talkReportSend();
    globalThis.fetch = base;
  }
  const sentRep = _fetched.filter(f => f.url === "/api/talk-report");
  out.reportSent = sentRep.length ? {json: sentRep[0].opts.headers["Content-Type"],
    turns: JSON.parse(sentRep[0].opts.body).report.turns.length} : null;
  out.afterSend = {recs: talk.recs.length, utterances: talk.counts.utterances};
  // A refused send keeps everything for the next try.
  talk.recs = [{outcome: "answered"}]; talk.counts.utterances = 1;
  const realFetch = globalThis.fetch;
  globalThis.fetch = async (u, o) => (String(u) === "/api/talk-report"
    ? {ok: true, status: 200, json: async () => ({ok: false, error: "full"})} : realFetch(u, o));
  await talkReportSend();
  globalThis.fetch = realFetch;
  out.afterRefused = {recs: talk.recs.length, utterances: talk.counts.utterances};

  // --- the route "none" leaves the page's audio session alone ---
  talkEnd("Call ended");
  _nav.audioSession.type = "auto";
  _store.talkRoute = "none";
  await talkStart();
  out.noneSession = _nav.audioSession.type;
  talkEnd("Call ended");
  // --- and the overlay closes, remembered ---
  talkDebugToggle();
  out.closed = {debug: talk.debug, hidden: _el("tkdebug").hidden, stored: _store.talkDebug};
  console.log(JSON.stringify(out));
})();
"""


def _run():
    import visualizer as V
    node = shutil.which("node")
    if not node:
        node_missing("Talk's debug overlay")
        return None
    js = re.search(r"<script>(.*?)</script>", V.PAGE, re.S).group(1)
    f = Path(tempfile.mkdtemp()) / "talkdebug.js"
    f.write_text(TT.PRELUDE + EXTRA + js + DRIVE)
    r = _sp.run([node, str(f)], capture_output=True, text=True, timeout=60)
    if r.returncode != 0 or not r.stdout.strip():
        check("the page's code runs", False, (r.stderr or r.stdout)[-1500:])
        return None
    return json.loads(r.stdout.strip().splitlines()[-1])


_OUT = {}


def _out():
    if "o" not in _OUT:
        _OUT["o"] = _run()
    return _OUT["o"]


def test_talk_thresholds_kept_on_the_phone():
    print("\nTalk debug: thresholds tuned on the phone are kept within bounds, and junk is ignored")
    o = _out()
    if o is None:
        return
    t = o["tuned"]
    check("unreadable or non-object storage tunes nothing", t["junk"] == {} and t["arr"] == {} and t["nul"] == {}, t)
    check("each value is held to its bounds, frames rounded, unknown keys dropped",
          t["clamp"] == {"on": 0.2, "off": 0.001, "startFrames": 3, "endMs": 300, "speakingBoost": 6,
                         "preRollMs": 300}, t["clamp"])
    check("a pause is never louder than a start", t["offAboveOn"] == {"on": 0.01, "off": 0.01}, t["offAboveOn"])
    check("...including against the default start", t["offAboveDefault"] == {"off": 0.02}, t["offAboveDefault"])
    check("blank values are left at the default", t["blank"] == {}, t["blank"])
    check("a start set below the default pause takes the pause down with it",
          o["optsLowStart"]["on"] == 0.005 and o["optsLowStart"]["off"] == 0.005, o["optsLowStart"])
    check("with nothing stored the defaults hold",
          o["optsDefault"]["on"] == 0.02 and o["optsDefault"]["endMs"] == 700, o["optsDefault"])
    check("what is stored is used", o["optsStored"]["on"] == 0.05 and o["optsStored"]["endMs"] == 900
          and o["optsStored"]["off"] == 0.012, o["optsStored"])
    check("the sound route defaults to play-and-record, refuses anything unknown, keeps a choice",
          (o["routeDefault"], o["routeBad"], o["routeSet"]) == ("play-and-record", "play-and-record", "playback"))
    check("the meter runs 0.001 (left) to 0.3 (right), logarithmic",
          o["meter"][:4] == [0, 0, 100, 100] and 50 < o["meter"][4] < 60, o["meter"])


def test_talk_vad_retunes_mid_call():
    print("\nTalk debug: the detector reports its level, retunes from the next frame, "
          "and says when a start came while Silkworm spoke")
    o = _out()
    if o is None:
        return
    check("its level is the frame's RMS", o["level"] == 0.03, o["level"])
    check("raised above what it hears: nothing starts", o["raisedQuiet"] is None, o["raisedQuiet"])
    check("lowered, with fewer frames: it starts", o["loweredStarts"] == "start", o["loweredStarts"])
    check("a start in silence isn't marked as while it spoke", o["startedSpeakingFalse"] is False)
    check("a start while it spoke (barge-in) is", o["startedSpeakingTrue"] is True)
    check("its opts are a copy, not a handle", o["optsCopy"] == 0.01, o["optsCopy"])


def test_talk_debug_overlay_and_call_setup():
    print("\nTalk debug: the overlay opens as left, and the call records the phone's audio setup")
    o = _out()
    if o is None:
        return
    d = o["debugOpen"]
    check("left open, it opens with Talk: sliders, meter, the route chosen",
          d == {"debug": True, "hidden": False, "pressed": "true", "built": True, "routeSelected": True}, d)
    s = o["started"]
    check("the call asks iOS for the stored route", s["session"] == "playback", s)
    check("the mic asks are counted (iOS may prompt each launch)", s["micAsks"] == 1, s)
    check("what the mic granted is recorded, the device id cut short",
          s["env"]["mic"] == {"echoCancellation": True, "noiseSuppression": False, "sampleRate": 48000,
                              "deviceId": "abcdefabcdef"} and s["env"]["standalone"] is True, s["env"])
    check("the call uses the stored thresholds", s["vadOn"] == 0.03, s)
    check("three pings time the round trip to the mini", s["rttPings"] == 3 and s["rtt"] == 3, s)
    check("the overlay shows it", "home-screen app" in o["envDrawn"] and "echo cancellation given" in o["envDrawn"]
          and ">true<" in o["envDrawn"], o["envDrawn"][:300])
    check("tuned mid-call: the call's detector and storage both change",
          o["tunedMid"] == {"vad": 0.08, "stored": 0.08}, o["tunedMid"])
    check("route 'none' leaves the page's audio session as it was", o["noneSession"] == "auto", o["noneSession"])
    check("closed, it stays closed next time", o["closed"] == {"debug": False, "hidden": True, "stored": "0"},
          o["closed"])


def test_talk_turn_records():
    print("\nTalk debug: each turn is recorded with when each line arrived, and false starts "
          "and barge-ins are counted")
    o = _out()
    if o is None:
        return
    r = o["rec"]
    check("an answered turn is recorded", r and r["outcome"] == "answered", r)
    if not r:
        return
    a = r["arrived"]
    check("with when each stage reached the phone, in order",
          all(isinstance(a.get(k), int) for k in ("start", "stt", "ack", "sentence", "done"))
          and a["start"] <= a["stt"] <= a["ack"] <= a["sentence"] <= a["done"], a)
    check("the upload, the utterance's length and the quiet that ended it",
          isinstance(r["sendMs"], int) and 1000 <= r["utterMs"] <= 1500 and r["endMs"] == 700, r)
    check("'done' came before the clips were fetched (so the record is filled in late)",
          o["atDone"] and o["atDone"]["outcome"] == "answered" and "heard" not in o["atDone"]
          and "reply" not in o["atDone"], o["atDone"])
    check("then when the ack, and the reply's first sentence, were scheduled to be heard",
          isinstance(r.get("heardAfterMs"), int) and isinstance(r.get("replyHeardMs"), int)
          and r["replyHeardMs"] >= r["heardAfterMs"] + 400, r)
    check("and the bot's own timings", r["server"] == {"stt_done": 260, "ack_sent": 310,
                                                       "first_sentence_audio": 2500, "total": 4000}, r["server"])
    check("what was heard and said", r["heard"] == "What's <b>running</b>?" and r["said"] == "Two tasks.", r)
    check("the overlay shows the last turn, its words escaped",
          "mini: first reply audio" in o["lastDrawn"] and "2500 ms" in o["lastDrawn"]
          and "&lt;b&gt;running" in o["lastDrawn"] and "<b>running" not in o["lastDrawn"], o["lastDrawn"][-600:])
    check("counted", o["counts1"] == {"utterances": 1, "heardNothing": 0, "bargeIns": 0, "startsWhileSpeaking": 0,
                                      "stops": 0, "echoes": 0, "heardWhileSpeaking": 0, "wentOn": 0,
                                      "mutes": 0, "autoMutes": 0, "holds": 0, "holdsTooShort": 0}, o["counts1"])
    d = o["duringReply"]
    check("speech while the reply still plays is dropped, not sent, and counted (half-duplex)",
          d["sent"] == 0 and d["counts"]["heardWhileSpeaking"] >= 1 and d["counts"]["utterances"] == 1, d)
    check("nothing heard counts as a false start", o["counts2"]["heardNothing"] == 1
          and o["rec2"] == "heard nothing", (o["counts2"], o["rec2"]))
    check("talking over a turn still streaming is counted and recorded",
          o["counts3"]["bargeIns"] - o["counts2"]["bargeIns"] == 1 and o["rec3"] == "talked over",
          (o["counts2"], o["counts3"], o["rec3"]))


def test_talk_report_sent():
    print("\nTalk debug: the report holds everything the overlay knows, and goes to /api/talk-report")
    o = _out()
    if o is None:
        return
    r = o["report"]
    check("its parts", r["keys"] == sorted(["v", "at", "build", "thread", "thresholds", "route", "env", "rtt",
                                             "bargeIn", "listening", "bleed", "counts", "turns"]), r["keys"])
    check("every turn, its thread, route and thresholds",
          r["turns"] == 3 and r["thread"] == "D1:1.0" and r["route"] == "playback" and r["thresholdsOn"] == 0.03, r)
    check("sent as JSON", o["reportSent"] == {"json": "application/json", "turns": 3}, o["reportSent"])
    check("once saved, the turns and counts start again (no turn is sent twice)",
          o["afterSend"] == {"recs": 0, "utterances": 0}, o["afterSend"])
    check("a refused send keeps them", o["afterRefused"] == {"recs": 1, "utterances": 1}, o["afterRefused"])


def test_talk_debug_markup_and_link():
    import visualizer as V
    print("\nTalk debug: the button, the overlay and the &talkdebug=1 link")
    check("a debug button in Talk's header", 'id="tkdbg"' in V.PAGE and 'onclick="talkDebugToggle()"' in V.PAGE)
    check("the overlay, hidden until asked", '<div id="tkdebug" hidden></div>' in V.PAGE)
    check("&talkdebug=1 opens it", 'if (q.get("talkdebug")) talkStore("talkDebug", "1");' in V.PAGE)
    check("its CSS uses the page's tokens (no raw colours)",
          not re.search(r"#tkdebug[^{]*\{[^}]*#[0-9a-fA-F]{3,6}", V.PAGE))


# --- the mini's side --------------------------------------------------------

def _report(**kw):
    r = {"v": 1, "route": "play-and-record", "env": {"standalone": True}, "rtt": [40, 60, 50],
         "counts": {"utterances": 3, "heardNothing": 1, "bargeIns": 1, "startsWhileSpeaking": 0},
         "turns": [
             {"outcome": "answered", "heardAfterMs": 500, "replyHeardMs": 3000, "endMs": 700,
              "server": {"ack_sent": 300, "first_sentence_audio": 2600}},
             {"outcome": "answered", "heardAfterMs": 600, "replyHeardMs": 3400, "endMs": 700,
              "server": {"ack_sent": 320, "first_sentence_audio": 2800}},
             {"outcome": "heard nothing", "server": {}},
         ]}
    r.update(kw)
    return r


def test_talk_report_summary():
    import voice
    print("\nvoice.summarize_talk_reports: medians of the ack and the reply, each split into "
          "the mini's share and the tailnet's")
    s = voice.summarize_talk_reports([_report(), _report(rtt=[70], turns=[
        {"outcome": "answered", "heardAfterMs": 900, "replyHeardMs": 4000, "endMs": 900,
         "server": {"ack_sent": 400, "first_sentence_audio": 3000}},
        {"outcome": "talked over"}], counts={"utterances": 2, "bargeIns": 1})])
    # ack heard: 500, 600, 900 -> 600; its hop: 200, 280, 500 -> 280
    # reply heard: 3000, 3400, 4000 -> 3400; after stop: 3700, 4100, 4900 -> 4100
    # mini: 2600, 2800, 3000 -> 2800; the rest: 400, 600, 1000 -> 600; rtt 40,50,60,70 -> 55
    check("medians, hand-computed",
          (s["ack_heard_ms"], s["ack_network_ms"], s["reply_heard_ms"], s["reply_heard_after_you_stopped_ms"],
           s["mini_first_audio_ms"], s["network_and_playback_ms"], s["rtt_ms"])
          == (600, 280, 3400, 4100, 2800, 600, 55), s)
    check("turns and outcomes", s["turns"] == 5 and s["answered"] == 3
          and s["outcomes"] == {"answered": 3, "heard nothing": 1, "talked over": 1}, s)
    check("counts summed", s["counts"] == {"utterances": 5, "heardNothing": 1, "startsWhileSpeaking": 0,
                                           "bargeIns": 2, "stops": 0, "echoes": 0, "heardWhileSpeaking": 0, "wentOn": 0},
          s["counts"])
    b = voice.summarize_talk_reports([_report(bleed={"p90": 0.02, "max": 0.1}, bargeIn={"on": False, "blocked": ""}),
                                      _report(bleed={"p90": 0.04, "max": 0.3}, bargeIn={"on": True, "blocked": ""},
                                              counts={"utterances": 1, "stops": 2, "echoes": 1, "heardWhileSpeaking": 3}),
                                      _report(bleed={"p90": 0.06, "max": "x"},
                                              bargeIn={"on": False, "blocked": "echo cancellation isn't on"})])
    check("the reply's level in the mic: the median p90, the loudest; talking over it, and why not",
          b["bleed_p90"] == 0.04 and b["bleed_max"] == 0.3
          and b["barge_in"] == {"on": 1, "blocked": ["echo cancellation isn't on"]}, b)
    check("Stop taps, its own voice dropped, sound dropped while it spoke: summed",
          (b["counts"]["stops"], b["counts"]["echoes"], b["counts"]["heardWhileSpeaking"]) == (2, 1, 3), b["counts"])
    check("where and how", s["where"] == ["home-screen app"] and s["routes"] == ["play-and-record"], s)
    e = voice.summarize_talk_reports([])
    check("no bleed reported: none made up", e["bleed_p90"] is None and e["bleed_max"] is None
          and e["barge_in"] == {"on": 0, "blocked": []}, e)
    check("no reports: nothing made up", e["reply_heard_ms"] is None and e["answered"] == 0
          and e["rtt_ms"] is None, e)
    junk = voice.summarize_talk_reports(["x", {"turns": "no", "counts": {"utterances": True}},
                                         {"turns": [{"outcome": "answered", "heardAfterMs": "3",
                                                     "replyHeardMs": True, "server": "x"}]}])
    check("junk is skipped, not crashed on", junk["answered"] == 1 and junk["reply_heard_ms"] is None
          and junk["ack_heard_ms"] is None and junk["counts"]["utterances"] == 0 and junk["reports"] == 2, junk)
    check("a report is kept only as an object with a list of turns, and not too big",
          voice.clean_talk_report(_report()) == _report() and voice.clean_talk_report([1]) == {}
          and voice.clean_talk_report({"turns": "x"}) == {}
          and voice.clean_talk_report({"turns": [], "pad": "x" * (voice.TALK_REPORT_MAX + 1)}) == {})


def test_api_talk_report_saves_for_the_owner():
    print("\n/api/talk-report: the owner's phone's report is kept on the mini; nobody else's")
    with TT._Viz() as viz:
        V = viz.V
        path = Path(tempfile.mkdtemp()) / "logs" / "talk-reports.jsonl"
        saved = V.TALK_REPORTS
        V.TALK_REPORTS = path
        try:
            code, _, raw = viz.post("/api/talk-report", {"report": _report()}, TT._serve_headers())
            ans = json.loads(raw)
            lines = path.read_text().splitlines() if path.exists() else []
            check("saved, one line", code == 200 and ans == {"ok": True} and len(lines) == 1, (code, ans))
            check("as it was sent, stamped", lines and json.loads(lines[0])["report"] == _report()
                  and json.loads(lines[0])["saved"], lines[:1])
            code, _, raw = viz.post("/api/talk-report", {"report": _report()},
                                    TT._serve_headers(**{"Tailscale-User-Login": "someone@else.com"}))
            refused = code != 200 or not json.loads(raw)["ok"]
            check("another tailnet login's is refused, nothing written",
                  refused and len(path.read_text().splitlines()) == 1, (code, raw))
            # The right login header, from a device tailscale doesn't vouch for
            # as the owner's: past the page's gate, stopped by this route's own.
            code, _, raw = viz.post("/api/talk-report", {"report": _report()},
                                    TT._serve_headers(**{"X-Forwarded-For": "100.64.0.9"}))
            check("a request this server can't vouch for as the owner's is refused, nothing written",
                  code == 200 and json.loads(raw) == {"ok": False, "error": "only the owner's phone can save a report"}
                  and len(path.read_text().splitlines()) == 1, (code, raw))
            code, _, raw = viz.post("/api/talk-report", {"report": "x"}, TT._serve_headers())
            check("not a report: refused", json.loads(raw) == {"ok": False, "error": "not a Talk report"}, raw)
            saved_max = V.TALK_REPORTS_MAX
            V.TALK_REPORTS_MAX = 10
            try:
                code, _, raw = viz.post("/api/talk-report", {"report": _report()}, TT._serve_headers())
            finally:
                V.TALK_REPORTS_MAX = saved_max
            check("a full log refuses more", "full" in json.loads(raw)["error"]
                  and len(path.read_text().splitlines()) == 1, raw)
        finally:
            V.TALK_REPORTS = saved


def test_voice_report_cli():
    print("\nsilkworm voice report: reads the saved reports and says the medians")
    import os as _os
    root = Path(__file__).resolve().parent.parent
    tmp = Path(tempfile.mkdtemp())
    # A copy of the CLI beside the code it imports, logging under the copy.
    for f in root.glob("*.py"):
        shutil.copy2(f, tmp / f.name)
    (tmp / "bin").mkdir()
    shutil.copy2(root / "bin" / "silkworm", tmp / "bin" / "silkworm")
    (tmp / "logs").mkdir()
    env = dict(_os.environ)
    r = _sp.run([sys.executable, str(tmp / "bin" / "silkworm"), "voice", "report"], capture_output=True,
                text=True, timeout=60, env=env, cwd=str(tmp))
    check("with none saved it says how to make one", r.returncode == 0 and "no reports yet" in r.stdout,
          (r.returncode, r.stdout[-300:], r.stderr[-300:]))
    (tmp / "logs" / "talk-reports.jsonl").write_text(
        json.dumps({"saved": "x", "report": _report()}) + "\nnot json\n")
    r = _sp.run([sys.executable, str(tmp / "bin" / "silkworm"), "voice", "report"], capture_output=True,
                text=True, timeout=60, env=env, cwd=str(tmp))
    check("the medians, in seconds", r.returncode == 0 and "3.90 s" in r.stdout and "2.70 s" in r.stdout
          and "0.55 s" in r.stdout
          and "heard nothing 1" in r.stdout, (r.stdout[-600:], r.stderr[-300:]))
    r = _sp.run([sys.executable, str(tmp / "bin" / "silkworm"), "voice", "report", "--json"],
                capture_output=True, text=True, timeout=60, env=env, cwd=str(tmp))
    j = json.loads(r.stdout) if r.returncode == 0 else {}
    check("and as JSON", j.get("mini_first_audio_ms") == 2700 and j.get("answered") == 2, r.stdout[-300:])
