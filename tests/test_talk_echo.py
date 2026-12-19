"""Talk mode not hearing itself (visualizer: talkFrame, talkMuted, makeVad's
hush and bleed, talkInterrupt, talkTapScreen, talkBargeBlocked; the bot's
voice.is_echo, tested in tests/test_voice.py).

The owner's iPhone heard Talk's own replies and took them for the owner
talking. By default a call is now half-duplex: while a reply or the ack
plays, and TALK_VAD.tailMs after, the microphone is measured and dropped,
and you interrupt with Stop or a tap on the conversation. Talking over it is
an opt-in setting, used only when the phone grants echo cancellation, noise
suppression and gain control, and only for sound well above the reply's own
bleed. And a transcript of what it just said is dropped by the bot, never
sent (the page sends what it played as `spoken`).

The bleed is tests/fixtures/talk_bleed: a real Kokoro reply clip through a
modelled speaker-to-mic path and echo-cancellation residue (the mini has no
microphone to record one; make_fixtures.py says how it is made), plus a real
voice (whisper.cpp's jfk.wav) talking over it. A recording from the phone
itself is the owner's to make (docs/talk-phone-checklist.md, step 3)."""

from harness import *  # noqa: F401,F403

import array
import base64
import re
import subprocess as _sp
import wave

import test_talk as TT

FIX = Path(__file__).resolve().parent / "fixtures" / "talk_bleed"


def _pcm_b64(name):
    with wave.open(str(FIX / name), "rb") as w:
        assert w.getframerate() == 8000 and w.getsampwidth() == 2
        return base64.b64encode(w.readframes(w.getnframes())).decode()


DRIVE = r"""
const tick = async (n) => { for (let i = 0; i < (n || 12); i++) await new Promise(r => setImmediate(r)); };
const wait = ms => new Promise(r => _realSetTimeout(r, ms));
const frame = (level) => new Float32Array(960).fill(level);
function nd(...evs) { return evs.map(e => JSON.stringify(e) + "\n").join(""); }
// A fixture as 20 ms frames (160 samples at 8 kHz): only their loudness matters.
function frames(b64) {
  const b = Buffer.from(b64, "base64"), out = [];
  const n = b.length / 2;
  for (let i = 0; i + 160 <= n; i += 160) {
    const f = new Float32Array(160);
    for (let j = 0; j < 160; j++) f[j] = b.readInt16LE((i + j) * 2) / 32768;
    out.push(f);
  }
  return out;
}
const BLEED = frames(FIX_BLEED), OVER = frames(FIX_OVER);
const rmsOf = f => Math.sqrt(f.reduce((a, v) => a + v * v, 0) / f.length);
const talks = () => _fetched.filter(f => f.url === "/api/talk");
const cancels = () => _fetched.filter(f => f.url === "/api/talk-cancel");
(async () => {
  const out = {};
  let mic = null;
  const hook = () => { const n = _audio.nodes[_audio.nodes.length - 1]; mic = d => n.port.onmessage({data: d}); };
  // Feeds frames as the clock moves 20 ms each; returns what happened.
  const feed = (fs) => {
    const t0 = talks().length, c0 = cancels().length;
    let heard = false, firstStartAt = -1;
    fs.forEach((f, i) => {
      _audio.ctx.currentTime += 0.02;
      mic(f);
      if (talk.vad && talk.vad.talking && !heard) { heard = true; firstStartAt = i; }
    });
    return {sent: talks().length - t0, cancels: cancels().length - c0, heard, firstStartAt};
  };
  const say = (level, ms) => { const fs = []; for (let i = 0; i < Math.ceil(ms / 20); i++) fs.push(frame(level)); return feed(fs); };
  // A reply long enough to cover a fixture: the ack, then two sentences.
  const LONG = 8.0;
  // `going`: the turn still under way (its "done" held back), as it is
  // while the bot is still writing the reply.
  const reply = (id, going) => () => ({ok: true, status: 200, body: streamBody([
    nd({stage: "start", id}), nd({stage: "stt", text: "Has the Fathom update been approved?"}),
    nd({stage: "ack", text: "On it.", audio: "/voice/audio/aaaaaaaa.wav"}),
    nd({stage: "sentence", text: "Yes, the Fathom update was approved this morning,", audio: "/voice/audio/bbbbbbbb.wav"}),
    nd({stage: "sentence", text: "and it went live on the App Store at nine.", audio: "/voice/audio/cccccccc.wav"}),
    nd({stage: "done", timings: {stt_done: 250, first_sentence_audio: 3400, total: 5000}}),
  ], going ? {at: 5, p: new Promise(() => {})} : null)});
  _clips["/api/talk/audio/aaaaaaaa.wav"] = {delay: 0, duration: 0.5};
  _clips["/api/talk/audio/bbbbbbbb.wav"] = {delay: 0, duration: LONG / 2};
  _clips["/api/talk/audio/cccccccc.wav"] = {delay: 0, duration: LONG / 2};
  const ask = async (id, going) => {
    _talkAnswer = reply(id, going);
    const r = say(0.05, 400); const q = say(0, 800);
    await tick(); await wait(10); await tick();
    return r.sent + q.sent;
  };

  // --- the fixture: does it false-trigger the old rule? (if not, it proves nothing) ---
  {
    const old = 0.02 * 2.5;                       // the old start bar while it spoke
    let run = 0, best = 0;
    for (const f of BLEED) { run = rmsOf(f) > old ? run + 1 : 0; best = Math.max(best, run); }
    out.oldRun = best;
    out.bleedMax = Math.max(...BLEED.map(rmsOf));
  }

  // --- 1. the default: half-duplex ---
  operatorHome = "D1:1.0";
  openTalk();
  await talkStart();
  hook();
  out.asked = _mic.asked[_mic.asked.length - 1];
  out.bargeDefault = talk.barge;
  out.sentFirst = await ask("turnA");
  out.playing = {speaking: talkSpeaking(), stop: _el("tkstop").hidden, state: _el("tkstate").textContent};
  const srcA = _audio.sources.slice();
  // The reply's own sound in the mic, and you talking over it 2.5 s in: neither starts anything.
  const over = feed(OVER);
  out.overDefault = Object.assign(over, {stopped: srcA.some(s => s.stopped), speaking: talkSpeaking(),
                                         dropped: talk.counts.heardWhileSpeaking});
  // ...nor straight after it ends (the tail).
  _audio.ctx.currentTime = talk.playEnd + 0.1;
  out.inTail = Object.assign(say(0.1, 200), {muted: talkMuted()});
  _audio.ctx.currentTime = talk.playEnd + 0.5;
  out.afterTail = {muted: talkMuted(), stop: _el("tkstop").hidden};
  _talkAnswer = () => ({ok: true, status: 200, body: streamBody([nd({stage: "start", id: "turnB"})], {at: 1, p: new Promise(() => {})})});
  const r = say(0.05, 400); const q = say(0, 800);
  out.afterTail.sent = r.sent + q.sent;
  const body = JSON.parse(talks()[talks().length - 1].opts.body);
  out.spokenSent = body.spoken || null;
  talkCancel(); await tick();
  // You already talking as a reply begins (the second half of an utterance
  // cut at its limit, say): what you said is sent, not thrown away.
  _audio.ctx.currentTime += 5;
  for (let i = 0; i < 20; i++) mic(frame(0));
  _talkAnswer = () => ({ok: true, status: 200, body: streamBody([nd({stage: "start", id: "turnCut"})], {at: 1, p: new Promise(() => {})})});
  const cut0 = talks().length;
  say(0.05, 300);
  const talkingBefore = talk.vad.talking;
  talkEvent({stage: "sentence", text: "Late clip.", audio: "/voice/audio/bbbbbbbb.wav"}, talk.gen);
  await tick(); await wait(5); await tick();
  const cutF = feed([frame(0.05)]);
  out.cutAtReply = {talkingBefore, sent: talks().length - cut0, talkingAfter: talk.vad.talking,
                    wavBytes: talks().length > cut0 ? Buffer.from(JSON.parse(talks()[talks().length - 1].opts.body).audio, "base64").length : 0};
  talkStopPlayback(); talkCancel(); await tick();
  _audio.ctx.currentTime += 1;                   // past the tail of that stop

  // --- 2. tap to interrupt: Stop, or a tap on the conversation ---
  out.sentC = await ask("turnC", true);
  const srcC = _audio.sources.slice(-3);
  out.beforeTap = {speaking: talkSpeaking(), stop: _el("tkstop").hidden};
  out.tapOnLink = talkTapScreen({target: {closest: s => ({})}});   // a link in a bubble: not a stop
  out.tapOnLinkSpeaking = talkSpeaking();
  const c0 = cancels().length;
  talkTapScreen({target: {closest: () => null}});
  out.tap = {stopped: srcC.every(s => s.stopped), speaking: talkSpeaking(), cancels: cancels().slice(c0).map(c => JSON.parse(c.opts.body).id),
             state: _el("tkstate").textContent, stop: _el("tkstop").hidden, note: talk.lines[talk.lines.length - 1].text,
             stops: talk.counts.stops, outcome: talk.recs[talk.recs.length - 1].outcome};
  out.tapIdle = talkInterrupt();                 // nothing to stop now
  _audio.ctx.currentTime += 0.5;
  _talkAnswer = () => ({ok: true, status: 200, body: streamBody([nd({stage: "start", id: "turnD"})], {at: 1, p: new Promise(() => {})})});
  const r2 = say(0.05, 400), q2 = say(0, 800);
  await tick();
  out.afterTap = {sent: r2.sent + q2.sent, stop: _el("tkstop").hidden};
  // The Stop button while it is still thinking (no sound yet) stops the turn too.
  const c1 = cancels().length;
  out.stopThinking = {did: talkInterrupt(), cancels: cancels().slice(c1).map(c => JSON.parse(c.opts.body).id)};
  await tick();

  // --- 3. its own words, heard back and dropped by the bot ---
  _audio.ctx.currentTime += 5;
  const l0 = talk.lines.length;
  _talkAnswer = () => ({ok: true, status: 200, body: streamBody([
    nd({stage: "start", id: "turnE"}),
    nd({stage: "echo", text: "the Fathom update was approved this morning"}),
    nd({stage: "done", error: "heard itself", timings: {}}),
  ])});
  const r3 = say(0.05, 400), q3 = say(0, 800);
  await tick(); await wait(10); await tick();
  out.echo = {sent: r3.sent + q3.sent, lines: talk.lines.slice(l0), echoes: talk.counts.echoes,
              outcome: talk.recs[talk.recs.length - 1].outcome, spoken: JSON.parse(talks()[talks().length - 1].opts.body).spoken};
  talkEnd("Call ended");

  // --- 4. opt-in barge-in, with the recorded bleed ---
  _store.talkBargeIn = "1";
  await talkStart();
  hook();
  out.bargeOn = {barge: talk.barge, why: talk.bargeWhy};
  _audio.ctx.currentTime = 0;
  await ask("turnF");
  out.bleedOnly = feed(BLEED);                  // the reply alone: nothing starts
  out.bleedOnly.stopped = _audio.sources.slice(-3).some(s => s.stopped);
  talkCancel(); talkStopPlayback(); await tick();
  _audio.ctx.currentTime += 1;
  for (let i = 0; i < 40; i++) mic(frame(0));
  await ask("turnG", true);
  const srcG = _audio.sources.slice(-3), b0 = talk.counts.bargeIns;
  const ov = feed(OVER);                          // you, 2.5 s in (frame 125), over it
  out.bargeOver = Object.assign(ov, {stopped: srcG.every(s => s.stopped), bargeIns: talk.counts.bargeIns - b0,
                                     cancelled: cancels().length ? JSON.parse(cancels()[cancels().length - 1].opts.body).id : ""});
  // ...and what you said goes with the lines that were sounding as you began.
  _talkAnswer = () => ({ok: true, status: 200, body: streamBody([nd({stage: "start", id: "turnG2"})], {at: 1, p: new Promise(() => {})})});
  feed(Array.from({length: 50}, () => frame(0)));
  out.bargeSpoken = JSON.parse(talks()[talks().length - 1].opts.body).spoken;
  talkCancel(); await tick();
  // A clip slow to arrive (a gap of silence while it is fetched): the
  // silence doesn't lower the bar, so its bleed after starts nothing.
  _audio.ctx.currentTime += 5;
  for (let i = 0; i < 40; i++) mic(frame(0));
  talk.turnId = "turnGap";
  _clips["/api/talk/audio/dddddddd.wav"] = {delay: 300, duration: LONG};
  talkEvent({stage: "sentence", text: "Slow to come.", audio: "/voice/audio/dddddddd.wav"}, talk.gen);
  const gapSilence = feed(Array.from({length: 30}, () => frame(0)));   // 600 ms of nothing, it still on its way
  await wait(330); await tick();
  out.gap = Object.assign(feed(BLEED), {silence: gapSilence, playing: talkPlaying()});
  // ...nor, after the last clip, its tail.
  _audio.ctx.currentTime = talk.playEnd + 0.1;
  out.bargeTail = say(0.1, 200);
  talkStopPlayback(); talkCancel(); await tick();
  talkEnd("Call ended");

  // --- 5. opted in, but the phone didn't turn echo cancellation on: half-duplex ---
  _mic.settings = {echoCancellation: false, noiseSuppression: true, autoGainControl: true};
  await talkStart();
  hook();
  out.noAec = {barge: talk.barge, why: talk.bargeWhy, note: talk.lines[talk.lines.length - 1].text};
  _audio.ctx.currentTime = 0;
  await ask("turnH");
  out.noAecOver = feed(OVER);
  talkEnd("Call ended");
  _mic.settings = {echoCancellation: true, noiseSuppression: true, autoGainControl: false};
  await talkStart();
  out.noAgc = {barge: talk.barge, why: talk.bargeWhy};
  talkEnd("Call ended");
  console.log(JSON.stringify(out));
})();
"""


def _run():
    import visualizer as V
    node = shutil.which("node")
    if not node:
        node_missing("Talk mode's half-duplex and echo checks")
        return None
    js = re.search(r"<script>(.*?)</script>", V.PAGE, re.S).group(1)
    f = Path(tempfile.mkdtemp()) / "talkecho.js"
    fix = f"const FIX_BLEED = {json.dumps(_pcm_b64('bleed.wav'))}, FIX_OVER = {json.dumps(_pcm_b64('over.wav'))};\n"
    f.write_text(TT.PRELUDE + fix + js + DRIVE)
    r = _sp.run([node, str(f)], capture_output=True, text=True, timeout=120)
    if r.returncode != 0 or not r.stdout.strip():
        check("the page's code runs", False, (r.stderr or r.stdout)[-1500:])
        return None
    return json.loads(r.stdout.strip().splitlines()[-1])


_OUT = {}


def _out():
    if "o" not in _OUT:
        _OUT["o"] = _run()
    return _OUT["o"]


def test_the_bleed_fixture_is_the_bug():
    print("\nTalk: the recorded bleed false-triggers the old talk-over rule (else it would prove nothing)")
    o = _out()
    if o is None:
        return
    check("its own sound crosses the old bar (0.05) for 3+ frames in a row", o["oldRun"] >= 3, o["oldRun"])
    check("and is no louder than a speaker at the phone leaves it", 0.05 < o["bleedMax"] < 0.3, o["bleedMax"])


def test_half_duplex_by_default():
    print("\nTalk (default): while it speaks, and just after, nothing it hears starts an utterance")
    o = _out()
    if o is None:
        return
    a = o["asked"]["audio"]
    check("the mic is asked for echo cancellation, noise suppression and gain control",
          a["echoCancellation"] is True and a["noiseSuppression"] is True and a["autoGainControl"] is True, a)
    check("talking over it is off unless chosen", o["bargeDefault"] is False)
    check("a question was sent and its reply plays", o["sentFirst"] == 1 and o["playing"]["speaking"], o["playing"])
    check("it says to tap Stop, and Stop is up", o["playing"]["stop"] is False
          and "tap Stop" in o["playing"]["state"], o["playing"])
    d = o["overDefault"]
    check("its own sound in the mic, and even you over it: no utterance is started",
          d["heard"] is False and d["sent"] == 0 and d["cancels"] == 0, d)
    check("so the reply plays on", not d["stopped"] and d["speaking"], d)
    check("what it dropped is counted for the overlay", d["dropped"] >= 1, d)
    t = o["inTail"]
    check("nor in the 400 ms after the last sound", t["muted"] and not t["heard"] and t["sent"] == 0, t)
    at = o["afterTail"]
    check("then it listens again: you are heard and sent, and Stop is down",
          not at["muted"] and at["sent"] == 1 and at["stop"] is True, at)
    check("a reply that ended before you began isn't sent as what the mic may have heard "
          "(you repeating its words is you)", o.get("spokenSent") == [], o.get("spokenSent"))
    c = o["cutAtReply"]
    check("you already talking as a reply begins: what you said is sent, not thrown away",
          c["talkingBefore"] and c["sent"] == 1 and not c["talkingAfter"] and c["wavBytes"] > 44, c)


def test_tap_to_interrupt():
    print("\nTalk: a tap on the conversation (or Stop) stops the reply and listens")
    o = _out()
    if o is None:
        return
    check("Stop is up while it speaks", o["beforeTap"] == {"speaking": True, "stop": False}, o["beforeTap"])
    check("a tap on a link or button in the conversation isn't a stop",
          o["tapOnLinkSpeaking"] is True, o["tapOnLinkSpeaking"])
    t = o["tap"]
    check("a tap on the conversation stops every clip", t["stopped"] and not t["speaking"], t)
    check("and tells the bot to stop that turn", t["cancels"] == ["turnC"], t["cancels"])
    check("it says so, and listens", t["state"] == "Listening" and "stopped" in t["note"]
          and t["stop"] is True, t)
    check("counted and recorded", t["stops"] == 1 and t["outcome"] == "stopped", t)
    check("with nothing playing or under way, Stop does nothing", o["tapIdle"] is False)
    check("what you say next is heard and sent; Stop is up for its turn",
          o["afterTap"] == {"sent": 1, "stop": False}, o["afterTap"])
    check("Stop while it is still thinking stops that turn too",
          o["stopThinking"] == {"did": True, "cancels": ["turnD"]}, o["stopThinking"])


def test_self_echo_transcript_dropped():
    print("\nTalk: a transcript of its own words comes back as 'echo' and is shown as nothing you said")
    o = _out()
    if o is None:
        return
    e = o["echo"]
    check("the utterance went, with a `spoken` list", e["sent"] == 1 and isinstance(e["spoken"], list), e["spoken"])
    check("its words never show as yours", not any(x["cls"] == "tku" for x in e["lines"]), e["lines"])
    check("a quiet note instead, no error", any("its own voice" in x["text"] and x["cls"] == "tkn" for x in e["lines"])
          and not any("bad" in x["cls"] for x in e["lines"]), e["lines"])
    check("counted and recorded as an echo", e["echoes"] == 1 and e["outcome"] == "echo", e)


def test_opt_in_barge_in_with_recorded_bleed():
    print("\nTalk (talking over it opted into): its recorded bleed starts nothing; you, over it, do")
    o = _out()
    if o is None:
        return
    check("on: chosen, and the phone granted all three", o["bargeOn"] == {"barge": True, "why": ""}, o["bargeOn"])
    b = o["bleedOnly"]
    check("the reply's own sound in the mic, alone: nothing starts, nothing stops",
          not b["heard"] and b["sent"] == 0 and b["cancels"] == 0 and not b["stopped"], b)
    v = o["bargeOver"]
    check("you talking over it, 2.5 s in: it stops and cancels the turn",
          v["heard"] and v["stopped"] and v["bargeIns"] == 1 and v["cancelled"] == "turnG", v)
    check("and only once you speak, not on its own sound before", v["firstStartAt"] >= 125, v["firstStartAt"])
    check("what you said goes with the line that was sounding as you began",
          o["bargeSpoken"] and o["bargeSpoken"][-1] == "and it went live on the App Store at nine.", o["bargeSpoken"])
    g = o["gap"]
    check("a clip slow to arrive: the silence before it starts nothing, nor does its bleed after",
          not g["silence"]["heard"] and not g["heard"] and g["cancels"] == 0 and g["silence"]["cancels"] == 0, g)
    check("nor, with talking over it on, does the 400 ms after its last sound",
          not o["bargeTail"]["heard"] and o["bargeTail"]["sent"] == 0, o["bargeTail"])
    n = o["noAec"]
    check("chosen, but echo cancellation not granted: off, and it says why",
          n["barge"] is False and "echo cancellation" in n["why"] and "tap Stop" in n["note"], n)
    nv = o["noAecOver"]
    check("so it stays half-duplex: you over it start nothing",
          not nv["heard"] and nv["sent"] == 0 and nv["cancels"] == 0, nv)
    check("gain control off is enough to keep it off", o["noAgc"]["barge"] is False
          and "gain control" in o["noAgc"]["why"], o["noAgc"])


def test_stop_markup():
    import visualizer as V
    print("\nTalk: a big Stop button above the call button, and the conversation tappable")
    check("Stop, hidden until there is a reply to stop",
          '<button id="tkstop" class="tkstop" onclick="talkInterrupt()" hidden' in V.PAGE)
    check("a tap on the conversation", '<div id="tklog" aria-live="polite" onclick="talkTapScreen(event)">' in V.PAGE)
    check("the talk-over setting in the overlay", 'id="tkbarge"' in V.PAGE and "talkSetBarge(this.checked)" in V.PAGE)
    check("its CSS uses the page's tokens (no raw colours)",
          not re.search(r"\.tkstop[^{]*\{[^}]*#[0-9a-fA-F]{3,6}", V.PAGE))
