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
// The voice is sent, so its length matters too: each 8 kHz frame held at
// the call's 48 kHz (every sample six times), a true 20 ms of it.
const VOICE = frames(FIX_VOICE).map(f => { const g = new Float32Array(960); for (let i = 0; i < 960; i++) g[i] = f[Math.floor(i / 6)]; return g; });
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
    // The first clip waits out the floor you hold after pausing (holdMs):
    // the room is silent until then, so the clock goes straight there.
    if (talk.playStart > _audio.ctx.currentTime) _audio.ctx.currentTime = talk.playStart;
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
  // You already talking as a clip comes due (the second half of an
  // utterance cut at its limit, say): the clip doesn't sound over you, and
  // you aren't cut -- what you say is sent whole when you pause.
  _audio.ctx.currentTime += 5;
  for (let i = 0; i < 20; i++) mic(frame(0));
  _talkAnswer = () => ({ok: true, status: 200, body: streamBody([nd({stage: "start", id: "turnCut"})], {at: 1, p: new Promise(() => {})})});
  const cut0 = talks().length, n0 = _audio.sources.length;
  say(0.05, 300);
  const talkingBefore = talk.vad.talking;
  talkEvent({stage: "sentence", text: "Late clip.", audio: "/voice/audio/bbbbbbbb.wav"}, talk.gen);
  await tick(); await wait(5); await tick();
  feed([frame(0.05)]);
  const clip = _audio.sources[n0];
  out.cutAtReply = {talkingBefore, sentWhileTalking: talks().length - cut0, talkingAfter: talk.vad.talking,
                    clipNeverStarted: !clip, speaking: talkSpeaking()};
  say(0.05, 1000); say(0, 800);
  out.cutAtReply.sent = talks().length - cut0;
  out.cutAtReply.wavMs = talks().length > cut0
    ? (Buffer.from(JSON.parse(talks()[talks().length - 1].opts.body).audio, "base64").length - 44) / 32 : 0;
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

  // --- 6. the regression: a normal-length utterance, its own pauses, after a reply ---
  // A real voice (11 s, two pauses of about 1.1 s between phrases), fed
  // frame by frame in its own time, the bot answering each utterance as it
  // does (an ack at once, then the reply). Before the fix, the ack for what
  // came before a pause played as you went on, and the mic was deaf for it
  // and 400 ms after: the owner's speech came through as single words.
  delete _store.talkBargeIn;
  _mic.settings = {echoCancellation: true, noiseSuppression: true, autoGainControl: true};
  await talkStart();
  hook();
  await ask("turnOld");                            // a call that spoke, ended mid-reply...
  _audio.ctx.currentTime += 2;
  talkEnd("Call ended");
  await talkStart();                               // ...and the next: a new clock, from 0
  hook();
  // Nothing the last call said reads as sounding now.
  out.freshSpoken = talkSpoken(0.5);
  await ask("turnPrev");                           // a reply first: it plays, and ends
  _audio.ctx.currentTime = talk.playEnd + 1;       // past its tail
  for (let i = 0; i < 10; i++) { _audio.ctx.currentTime += 0.02; mic(frame(0)); }
  let n = 0, finish = null;
  const answer = () => { const id = "turnW" + (++n); return {ok: true, status: 200, body: streamBody([
    nd({stage: "start", id}), nd({stage: "stt", text: "part " + n}),
    nd({stage: "ack", text: "On it.", audio: "/voice/audio/aaaaaaaa.wav"}),
    nd({stage: "sentence", text: "Yes, the Fathom update was approved this morning,", audio: "/voice/audio/bbbbbbbb.wav"}),
    nd({stage: "sentence", text: "and it went live on the App Store at nine.", audio: "/voice/audio/cccccccc.wav"}),
    nd({stage: "done", timings: {}})], {at: 4, p: new Promise(r => { finish = r; })})}; };
  _talkAnswer = answer;
  const w0 = talks().length, c0w = cancels().length, s0 = _audio.sources.length, d0 = talk.counts.heardWhileSpeaking;
  const on = talk.vad.opts.on, run = [];
  let missed = 0, pend = 0, loud = 0, mutedWhileTalking = 0, soundedOverYou = 0;
  const step = async f => {
    _audio.ctx.currentTime += 0.02;
    mic(f);
    if (talk.vad.talking && talkPlaying()) soundedOverYou++;
    if (talk.vad.talking && talkMuted()) mutedWhileTalking++;
    // A loud frame is caught if an utterance holds it, or it is one of the
    // run that starts one (the pre-roll keeps those).
    const isLoud = rmsOf(f) > on;
    if (isLoud) loud++;
    if (talk.vad.talking) pend = 0;                 // the loud run that started it: in the pre-roll
    else if (isLoud) pend++;
    else { missed += pend; pend = 0; }
    await tick(2);                                   // the bot's lines and clips arrive in their own time
  };
  for (const f of VOICE) await step(f);
  for (let i = 0; i < 100; i++) await step(frame(0));   // then 2 s of quiet: it answers
  missed += pend;
  if (finish) finish();
  await wait(10); await tick();
  // Each utterance's length, in ms (16 kHz, 16-bit).
  const sentW = talks().slice(w0).map(t => Math.round((Buffer.from(JSON.parse(t.opts.body).audio, "base64").length - 44) / 32));
  const played = _audio.sources.slice(s0);
  out.whole = {sent: sentW.length, wavMs: sentW, totalMs: sentW.reduce((a, b) => a + b, 0), fixtureMs: VOICE.length * 20,
               loud, missed, mutedWhileTalking, soundedOverYou, dropped: talk.counts.heardWhileSpeaking - d0,
               wentOn: talk.counts.wentOn, cancels: cancels().slice(c0w).map(c => JSON.parse(c.opts.body).id),
               spoken: talks().slice(w0).map(t => JSON.parse(t.opts.body).spoken),
               lastPlays: played.filter(p => !p.stopped).length, speakingAfter: talkSpeaking()};
  // ...and its reply, heard back in the mic, still starts nothing (half-duplex).
  _audio.ctx.currentTime = Math.max(_audio.ctx.currentTime, talk.playStart);
  const echoW = feed(BLEED);
  _audio.ctx.currentTime = talk.playEnd + 0.1;
  const tailW = say(0.1, 200);
  out.wholeEcho = Object.assign(echoW, {tail: tailW, muted: talkMuted()});
  talkCancel(); talkStopPlayback(); await tick();

  // --- 7. going on after the first half reached the thread: only the rest is sent ---
  _audio.ctx.currentTime = talk.playEnd + 2;
  for (let i = 0; i < 10; i++) { _audio.ctx.currentTime += 0.02; mic(frame(0)); }
  _talkAnswer = () => ({ok: true, status: 200, body: streamBody([
    nd({stage: "start", id: "turnS1"}), nd({stage: "stt", text: "check the build"}),
    nd({stage: "ack", text: "On it.", audio: "/voice/audio/aaaaaaaa.wav"}),
    nd({stage: "sent", key: "D1:1.0", ref: "1.1"})], {at: 4, p: new Promise(() => {})})});
  const s7 = talks().length;
  say(0.05, 400); say(0, 760);                     // ended, and inside the floor
  await tick(); await wait(5); await tick();
  _talkAnswer = () => ({ok: true, status: 200, body: streamBody([nd({stage: "start", id: "turnS2"})], {at: 1, p: new Promise(() => {})})});
  say(0.05, 400); say(0, 800);
  const ms7 = talks().slice(s7).map(t => Math.round((Buffer.from(JSON.parse(t.opts.body).audio, "base64").length - 44) / 2
                                                    * _audio.ctx.sampleRate / 16000 / 960) * 20);
  out.delivered = {sent: ms7.length, ms: ms7, cancels: cancels().slice(-1).map(c => JSON.parse(c.opts.body).id)};
  // ...nor one the mini took for its own voice (an "echo", its stream still open).
  talkCancel(); await tick();
  _audio.ctx.currentTime += 3;
  for (let i = 0; i < 10; i++) { _audio.ctx.currentTime += 0.02; mic(frame(0)); }
  _talkAnswer = () => ({ok: true, status: 200, body: streamBody([
    nd({stage: "start", id: "turnE1"}), nd({stage: "echo", text: "approved this morning"})], {at: 2, p: new Promise(() => {})})});
  const s8 = talks().length;
  say(0.05, 400); say(0, 760);
  await tick(); await wait(5); await tick();
  _talkAnswer = () => ({ok: true, status: 200, body: streamBody([nd({stage: "start", id: "turnE2"})], {at: 1, p: new Promise(() => {})})});
  say(0.05, 400); say(0, 800);
  out.echoCarry = talks().slice(s8).map(t => Math.round((Buffer.from(JSON.parse(t.opts.body).audio, "base64").length - 44) / 2
                                                         * _audio.ctx.sampleRate / 16000 / 960) * 20);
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
    fix = (f"const FIX_BLEED = {json.dumps(_pcm_b64('bleed.wav'))}, FIX_OVER = {json.dumps(_pcm_b64('over.wav'))}, "
           f"FIX_VOICE = {json.dumps(_pcm_b64('voice.wav'))};\n")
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
    check("you already talking as a clip comes due: it doesn't sound over you, and you aren't cut",
          c["talkingBefore"] and c["talkingAfter"] and c["clipNeverStarted"] and not c["speaking"]
          and c["sentWhileTalking"] == 0, c)
    check("what you said is sent whole when you pause (300 ms, the clip, then 1 s more)",
          c["sent"] == 1 and c["wavMs"] >= 1300, c)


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
    # 2.5 s in, the first sentence (0.5-4.5 s) is sounding; the second never
    # did (stopped before its turn), so it isn't something the mic heard.
    check("what you said goes with the line that was sounding as you began, not one that never sounded",
          o["bargeSpoken"] and o["bargeSpoken"][-1] == "Yes, the Fathom update was approved this morning,"
          and "and it went live on the App Store at nine." not in o["bargeSpoken"], o["bargeSpoken"])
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


def test_whole_utterance_after_a_reply():
    print("\nTalk: a normal-length utterance after a reply, pausing for breath, is captured whole "
          "(the regression after 619e484); its reply heard back still starts nothing")
    o = _out()
    if o is None:
        return
    w = o["whole"]
    check("every loud frame of it was heard: none fell in a deaf spell", w["missed"] == 0 and w["loud"] > 200, w)
    check("the mic was never muted while you talked, nor anything sounding over you",
          w["mutedWhileTalking"] == 0 and w["soundedOverYou"] == 0 and w["dropped"] == 0, w)
    check("going on after each pause: the turn before it gave way, its ack unheard",
          w["wentOn"] == 2 and w["cancels"] == ["turnW1", "turnW2"], w)
    check("and as the bot hadn't sent the words before the pause (a turn cancelled then sends "
          "nothing), they went again with the rest: the last utterance holds all of it",
          w["sent"] == 3 and w["wavMs"][-1] >= w["fixtureMs"] - 1500, w)
    d = o["delivered"]
    check("once the bot has sent the first half into the thread, going on sends only the rest",
          d["sent"] == 2 and d["cancels"] == ["turnS1"] and d["ms"][1] < 1200, d)
    check("nor does it carry what the mini took for its own voice into what you say next",
          len(o["echoCarry"]) == 2 and o["echoCarry"][1] < 1200, o["echoCarry"])
    check("nothing was sounding as you spoke, so the bot can't take you for its own voice",
          all(sp == [] for sp in w["spoken"]), w["spoken"])
    check("and a new call doesn't carry the last call's lines (its clock starts again at 0)",
          o["freshSpoken"] == [], o["freshSpoken"])
    check("the last part's ack and reply play, once you have stopped", w["lastPlays"] >= 2 and w["speakingAfter"], w)
    e = o["wholeEcho"]
    check("that reply in the mic (its recorded bleed): no utterance starts, nothing is sent",
          not e["heard"] and e["sent"] == 0 and e["cancels"] == 0, e)
    check("nor just after it ends (the tail)", e["muted"] and not e["tail"]["heard"] and e["tail"]["sent"] == 0, e)
