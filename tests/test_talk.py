"""Talk mode in the dashboard (visualizer: makeVad, readNdjson, talkStart,
talkFrame, talkSend, talkCancel, talkEnd; /api/talk, /api/talk-cancel,
/api/talk/audio/<id>.wav): a spoken call with a thread, relayed to the bot's
/voice route (bot.handle_voice, voice.VoiceTurn).

The page's own javascript runs under node against a small DOM and a fake
Web Audio; the server routes run for real against a stand-in bot. What
cannot run here -- a real iPhone's microphone, its echo cancellation, the
hop over Tailscale -- is the owner's to try."""

from harness import *  # noqa: F401,F403

import re
import socket
import subprocess as _sp
import threading


PRELUDE = r"""
const _els = {};
function _cls() { const s = new Set(); return {add(...a){a.forEach(x=>s.add(x))}, remove(...a){a.forEach(x=>s.delete(x))},
  toggle(x, on){ if (on === undefined ? !s.has(x) : on) s.add(x); else s.delete(x); return s.has(x); }, contains(x){return s.has(x)}}; }
function _el(id) {
  if (_els[id]) return _els[id];
  const e = {id, _inner: "", value: "", style: {}, dataset: {}, textContent: "", _attrs: {},
    classList: _cls(), appendChild(){}, addEventListener(){}, focus(){}, blur(){},
    setAttribute(k, v){ e._attrs[k] = String(v); }, getAttribute(k){ return e._attrs[k] ?? null; },
    removeAttribute(k){ delete e._attrs[k]; }, scrollTop: 0, scrollHeight: 100,
    clientWidth: 375, clientHeight: 600, querySelector: () => null, querySelectorAll: () => []};
  Object.defineProperty(e, "innerHTML", {get(){ return e._inner; }, set(v){ e._inner = v; }});
  return (_els[id] = e);
}
const _docListeners = [];
globalThis.addEventListener = () => {};
globalThis.document = {getElementById: _el, documentElement: {dataset: {theme: "light"}},
  addEventListener(type, fn, capture){ _docListeners.push({type, fn, capture}); },
  createElement: () => _el("_new"), querySelectorAll: () => [], querySelector: () => null, body: _el("body"),
  activeElement: null, hidden: false};
globalThis.window = globalThis;
globalThis.location = {origin: "http://dash", href: "http://dash/", search: "", pathname: "/"};
globalThis.matchMedia = q => ({matches: false, addEventListener(){}, addListener(){}});
const _nav = {userAgent: "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X)", platform: "iPhone", maxTouchPoints: 5};
Object.defineProperty(globalThis, "navigator", {value: _nav, configurable: true, writable: true});
// --- fetch: the page's polls answer empty; /api/talk answers what a test queues ---
const _fetched = [];
let _talkAnswer = null;          // () => Response
const _clips = {};               // clip url -> {delay, duration}
function streamBody(chunks, gate) {
  // A ReadableStream-like body: each chunk handed over on its own read; a
  // `gate` promise holds the rest back until it resolves.
  const enc = new TextEncoder();
  let i = 0, aborted = false;
  return {_abort(){ aborted = true; }, getReader() { return {async read() {
    if (gate && i === gate.at) await gate.p;
    if (aborted) { const e = new Error("aborted"); e.name = "AbortError"; throw e; }
    if (i >= chunks.length) return {done: true};
    const c = chunks[i++];
    return {done: false, value: typeof c === "string" ? enc.encode(c) : c};
  }}; }};
}
globalThis.fetch = async (url, opts) => {
  url = String(url);
  _fetched.push({url, opts: opts || {}});
  if (url === "/api/talk") {
    const res = _talkAnswer();
    if (opts && opts.signal) opts.signal.addEventListener("abort", () => res.body && res.body._abort && res.body._abort());
    return res;
  }
  if (url.startsWith("/api/talk/audio/")) {
    const c = _clips[url] || {delay: 0, duration: 1};
    if (c.delay) await new Promise(r => setTimeout(r, c.delay));
    return {ok: true, status: 200, arrayBuffer: async () => ({clip: url, duration: c.duration})};
  }
  return {ok: true, status: 200, json: async () => ({sessions: [], tasks: []}), text: async () => "",
          headers: {get: () => null}};
};
const _realSetTimeout = setTimeout;
globalThis.setInterval = () => 0;
const _store = {};
globalThis.localStorage = {getItem: k => (k in _store ? _store[k] : null), setItem(k, v) { _store[k] = String(v); }};
// --- a fake Web Audio: a clock the test moves, sources that record when they play ---
const _audio = {made: 0, sources: [], closed: 0, modules: [], nodes: []};
class FakeCtx {
  constructor() { _audio.made++; this.currentTime = 0; this.sampleRate = 48000; this.destination = {};
    this.state = "running"; this.audioWorklet = {addModule: async u => { _audio.modules.push(u); }}; _audio.ctx = this; }
  resume() { return Promise.resolve(); }
  close() { _audio.closed++; this.state = "closed"; return Promise.resolve(); }
  decodeAudioData(b) { return Promise.resolve({duration: b.duration, clip: b.clip}); }
  createBufferSource() { const s = {stopped: false, connect(){}, start(at){ s.at = at; }, stop(){ s.stopped = true; }};
    _audio.sources.push(s); return s; }
  createMediaStreamSource(st) { return {connect(n){ n.connectedTo = st; }}; }
}
globalThis.AudioContext = FakeCtx;
globalThis.AudioWorkletNode = class { constructor(ctx, name, opts) { this.name = name; this.opts = opts; this.port = {}; _audio.nodes.push(this); }
  disconnect() { this.gone = true; } };
// The mic's settings as granted: what the phone says it turned on.
const _mic = {asked: [], tracks: [], deny: null,
              settings: {echoCancellation: true, noiseSuppression: true, autoGainControl: true}};
_nav.mediaDevices = {getUserMedia: async c => {
  _mic.asked.push(c);
  if (_mic.deny) { const e = new Error("denied"); e.name = _mic.deny; throw e; }
  const t = {stopped: false, stop(){ t.stopped = true; }, getSettings: () => Object.assign({}, _mic.settings)}; _mic.tracks.push(t);
  return {getTracks: () => [t], getAudioTracks: () => [t]};
}};
_nav.audioSession = {type: "auto"};
URL.createObjectURL = () => "blob:worklet";
process.on("unhandledRejection", e => { console.error(e); });
"""

DRIVE = r"""
const tick = async (n) => { for (let i = 0; i < (n || 12); i++) await new Promise(r => setImmediate(r)); };
const wait = ms => new Promise(r => _realSetTimeout(r, ms));
// What the worklet posts: 20 ms frames (960 samples at 48 kHz).
const frame = (level) => new Float32Array(960).fill(level);
const FRAME_MS = 20;
function nd(...evs) { return evs.map(e => JSON.stringify(e) + "\n").join(""); }
(async () => {
  const out = {};

  // --- the VAD state machine ---
  {
    const v = makeVad(FRAME_MS);
    const said = [];
    const feed = (level, n, speaking) => { for (let i = 0; i < n; i++) { const r = v.push(frame(level), !!speaking); if (r) said.push(r); } };
    feed(0, 200);
    out.silence = said.slice();
    feed(0.05, 2); feed(0, 1); feed(0.05, 2); feed(0, 1);   // two blips, never three in a row
    out.blips = said.slice();
    feed(0.05, 3);
    out.started = said.slice();
    out.talking = v.talking;
    out.preFrames = Math.ceil(TALK_VAD.preRollMs / FRAME_MS);
    feed(0.05, 50);                                       // talking
    feed(0, Math.floor(600 / FRAME_MS));                  // a 600 ms pause: still the same utterance
    out.afterPause = said.slice();
    feed(0.05, 20);
    feed(0, Math.ceil(700 / FRAME_MS));                   // 700 ms quiet: the end
    out.ended = said.slice();
    const got = v.take();
    out.taken = got.length;
    out.expectTaken = out.preFrames + 50 + Math.floor(600 / FRAME_MS) + 20 + Math.ceil(700 / FRAME_MS);
    out.firstTakenIsPreRoll = got[0][0] === 0;            // quiet pre-roll kept ahead of the first loud frame
    out.takeAgain = v.take().length;
    // Barge-in on, while Silkworm speaks: its voice leaking back (0.03) doesn't
    // start one; you, well above that leak, for 100 ms, do.
    const v2 = makeVad(FRAME_MS), s2 = [];
    for (let i = 0; i < 20; i++) { const r = v2.push(frame(0.03), true); if (r) s2.push(r); }
    out.leak = s2.slice();
    for (let i = 0; i < 20; i++) { const r = v2.push(frame(0.03), false); if (r) s2.push(r); }
    out.leakNotSpeaking = s2.slice();
    const v7 = makeVad(FRAME_MS), s7 = [];
    for (let i = 0; i < 10; i++) { const r = v7.push(frame(0.12), true); if (r) s7.push(r); }
    out.tooSoon = s7;                                     // at once, before any of its bleed is heard
    const v3 = makeVad(FRAME_MS), s3 = [];
    const p3 = (lv, n) => { for (let i = 0; i < n; i++) { const r = v3.push(frame(lv), true); if (r) s3.push(r); } };
    p3(0.03, 20);                                         // its bleed: 0.03, so you need 0.09
    p3(0.12, 4);                                          // 80 ms of you: not yet
    out.fourFrames = s3.slice();
    p3(0.12, 1);
    out.louder = s3.slice();
    const v6 = makeVad(FRAME_MS), s6 = [];
    for (let i = 0; i < 20; i++) v6.push(frame(0.03), true);
    for (let i = 0; i < 10; i++) { const r = v6.push(frame(0.08), true); if (r) s6.push(r); }
    out.underMargin = s6;                                 // 0.08: past the old bar (0.05), not 3x its bleed
    // A recording left running is cut at maxMs.
    const v4 = makeVad(FRAME_MS, {maxMs: 1000}), s4 = [];
    for (let i = 0; i < Math.ceil(1100 / FRAME_MS); i++) { const r = v4.push(frame(0.05), false); if (r) s4.push(r); }
    out.capped = s4;
    // Going on at once after the cut is a continuation; speech after a pause isn't.
    out.cutGoingOn = v4.capped;
    const v5 = makeVad(FRAME_MS, {maxMs: 1000});
    for (let i = 0; i < Math.ceil(1000 / FRAME_MS); i++) v5.push(frame(0.05), false);
    const cutAt = v5.capped;
    for (let i = 0; i < Math.ceil(700 / FRAME_MS) - 1; i++) v5.push(frame(0), false);
    const justBefore = v5.capped;
    v5.push(frame(0), false);
    out.cutThenPause = {cutAt, justBefore, after: v5.capped};
    v4.reset(); out.resetTalking = v4.talking; out.resetTake = v4.take().length;
  }

  // --- the WAV it sends ---
  {
    const w = wav16k([new Float32Array(48000).fill(0.5)], 48000);
    const d = new DataView(w.buffer);
    const tag = (p, n) => String.fromCharCode(...w.subarray(p, p + n));
    out.wav = {riff: tag(0, 4), wave: tag(8, 4), rate: d.getUint32(24, true), ch: d.getUint16(22, true),
               bits: d.getUint16(34, true), dataLen: d.getUint32(40, true), bytes: w.length,
               sample: d.getInt16(44, true)};
    out.b64 = bytesToBase64(new Uint8Array([0, 1, 2, 250, 251, 252]));
  }

  // --- the NDJSON reader ---
  {
    const enc = new TextEncoder();
    const crab = enc.encode(JSON.stringify({stage: "sentence", text: "café ☕ done"}) + "\n");
    const cut = 18;   // inside the multi-byte characters' line
    const got = [];
    await readNdjson(streamBody([
      '{"stage":"start","id":"ab',               // a line split across reads
      'c123"}\n\n',                              // ...and a blank line
      'not json\n',                              // skipped
      '[1,2]\n',                                 // not an object: skipped
      crab.subarray(0, cut), crab.subarray(cut), // UTF-8 split mid-character
      '{"stage":"done","timings":{"total":5}}',  // a last line with no newline
    ]), ev => got.push(ev));
    out.nd = got;
  }

  // --- clip URLs: only the bot's own clip names, served through this page ---
  out.urls = ["/voice/audio/0123abcd.wav", "/voice/audio/../../etc.wav", "https://x/voice/audio/0123abcd.wav",
              "/voice/audio/0123ABCD.wav", ""].map(talkAudioUrl);

  // --- the header buttons ---
  operatorHome = "D1:1.0";
  active = {key: "D1:1.0", title: "Operator", kind: "thread"};
  out.head = chatHead({key: "D1:1.0", title: "Operator"}, null, 0);
  out.headOther = chatHead({key: "D2:2.0", title: "Other"}, null, 0);
  out.deskHead = transcriptHead({key: "D2:2.0", resume_cmd: "claude --resume x", events: []});

  // --- Start: the tap opens the speaker and the mic. Talking over a reply
  // is opt-in (tests/test_talk_echo.py has the default, half-duplex): on
  // here, so every barge-in below still works when chosen. ---
  _store.talkBargeIn = "1";
  openTalk();
  out.opened = {open: talkIsOpen(), key: talk.key, cls: _el("talkview").classList.contains("open"),
                orb: _el("tkorb").textContent, log: _el("tklog").innerHTML};
  const starting = talkStart();
  out.ctxMadeInTap = _audio.made;              // before any await: Safari unlocks audio only in the tap
  await starting;
  out.start = {inCall: talk.inCall, asked: _mic.asked[0], session: _nav.audioSession.type,
               modules: _audio.modules.length, node: _audio.nodes[0] && _audio.nodes[0].name,
               orb: _el("tkorb").textContent, state: _el("tkstate").textContent,
               wired: typeof _audio.nodes[0].port.onmessage,
               frame: _audio.nodes[0].opts && _audio.nodes[0].opts.processorOptions.frame};
  // The worklet itself, run: 128-sample blocks gathered into 20 ms frames.
  {
    const posted = [];
    let Proc = null;
    globalThis.AudioWorkletProcessor = class { constructor() { this.port = {postMessage: d => posted.push(d.length)}; } };
    globalThis.registerProcessor = (n, c) => { Proc = c; };
    new Function(TALK_WORKLET)();
    const w = new Proc({processorOptions: {frame: 960}});
    for (let i = 0; i < 16; i++) w.process([[new Float32Array(128).fill(0.1)]]);
    out.worklet = posted;
  }
  // The handler the call wired; kept, so a frame the worklet sends after the
  // call ended (one already in flight) still reaches the page's code.
  const wired = _audio.nodes[0].port.onmessage;
  const mic = data => wired({data});
  const say = (level, ms) => { for (let i = 0; i < Math.ceil(ms / FRAME_MS); i++) mic(frame(level)); };

  // --- one spoken question: the reply streams, its clips play in order ---
  let release1;
  const gate1 = {at: 3, p: new Promise(r => { release1 = r; })};
  _clips["/api/talk/audio/aaaaaaaa.wav"] = {delay: 30, duration: 0.5};   // the ack arrives last...
  _clips["/api/talk/audio/bbbbbbbb.wav"] = {delay: 0, duration: 1.0};
  _clips["/api/talk/audio/cccccccc.wav"] = {delay: 0, duration: 2.0};
  _talkAnswer = () => ({ok: true, status: 200, body: streamBody([
    nd({stage: "start", id: "turn1"}),
    nd({stage: "stt", text: "Has the Fathom update been approved?"}),
    nd({stage: "ack", text: "On it.", audio: "/voice/audio/aaaaaaaa.wav"}),
    nd({stage: "sentence", text: "Yes, it was approved.", audio: "/voice/audio/bbbbbbbb.wav"}),
    nd({stage: "sentence", text: "It went live on Monday.", audio: "/voice/audio/cccccccc.wav"}),
    nd({stage: "done", timings: {stt_done: 250, first_sentence_audio: 3400, total: 5000}}),
  ], gate1)});
  say(0.05, 400); say(0, 800);
  const sent = _fetched.filter(f => f.url === "/api/talk");
  out.sent = sent.length;
  const body = sent.length ? JSON.parse(sent[0].opts.body) : {};
  out.sentBody = {key: body.key, json: sent.length ? sent[0].opts.headers["Content-Type"] : "",
                  wavHead: body.audio ? Buffer.from(body.audio, "base64").subarray(0, 4).toString() : "",
                  wavRate: body.audio ? Buffer.from(body.audio, "base64").readUInt32LE(24) : 0};
  await tick();
  out.turnId = talk.turnId;
  out.heard = talk.lines.map(l => l.cls + ":" + l.text);
  release1();
  await tick(); await wait(60); await tick();
  out.played = _audio.sources.map(s => ({at: Math.round(s.at * 100) / 100}));
  out.said = talk.lines.map(l => l.cls + ":" + l.text);
  out.log = _el("tklog").innerHTML;
  out.times = talk.times;

  // --- barge-in: talking over the reply stops it and cancels the turn ---
  _audio.ctx.currentTime = 1.0;                // mid-reply: playEnd is ahead
  out.speakingBefore = talkSpeaking();
  let release2;
  const gate2 = {at: 2, p: new Promise(r => { release2 = r; })};
  _talkAnswer = () => ({ok: true, status: 200, body: streamBody([
    nd({stage: "start", id: "turn2"}),
    nd({stage: "stt", text: "Stop, what about Mondays?"}),
    nd({stage: "sentence", text: "Mondays is fine.", audio: "/voice/audio/dddddddd.wav"}),
  ], gate2)});
  // ...a second question whose turn is under way when you talk over it.
  talk.turnId = "turn1";
  const nSources = _audio.sources.length, nFetched = _fetched.length;
  out.bargeOn = talk.barge;
  say(0.004, 400);                               // its own sound, faint, past echo cancellation
  say(0.08, 120);                                // well above it, 120 ms: you
  const cancels = _fetched.slice(nFetched).filter(f => f.url === "/api/talk-cancel");
  out.barge = {cancels: cancels.map(c => JSON.parse(c.opts.body)), keepalive: cancels.length ? cancels[0].opts.keepalive : null,
               stopped: _audio.sources.slice(0, nSources).every(s => s.stopped), speaking: talkSpeaking(),
               note: (talk.lines[talk.lines.length - 1] || {}).text, state: _el("tkstate").textContent, turnId: talk.turnId};
  // A clip still downloading when you talk over it never plays once it arrives.
  say(0, 800);
  _clips["/api/talk/audio/eeeeeeee.wav"] = {delay: 40, duration: 1};
  talk.turnId = "turnX";
  talk.playEnd = _audio.ctx.currentTime + 5;      // a sentence sounding, the next one still on its way
  talkEvent({stage: "sentence", text: "One more thing.", audio: "/voice/audio/eeeeeeee.wav"}, talk.gen);
  const srcLate = _audio.sources.length;
  say(0.004, 400); say(0.08, 120);
  await wait(90); await tick();
  out.lateClip = _audio.sources.length - srcLate;
  say(0, 800); await tick();
  // A turn still streaming when you talk over it: its stream is dropped, and
  // a clip of it that arrives afterwards never plays.
  say(0.05, 200); say(0, 800);
  await tick();
  out.turn2Id = talk.turnId;
  const before3 = _fetched.length, srcBefore = _audio.sources.length;
  say(0.08, 80);
  const c3 = _fetched.slice(before3).filter(f => f.url === "/api/talk-cancel").map(c => JSON.parse(c.opts.body).id);
  release2();
  await tick(); await wait(20); await tick();
  out.streaming = {cancelled: c3, laterClipsPlayed: _audio.sources.length - srcBefore,
                   saidLater: talk.lines.some(l => l.text.includes("Mondays is fine"))};
  say(0, 800); await tick();

  // --- the bot offline or refusing: said, not silent ---
  _talkAnswer = () => ({ok: false, status: 403, body: null});
  // (The utterance just above was answered from the same stand-in stream,
  // whose clip is still playing: let it finish, so this one is asked
  // plainly rather than talked over it.)
  await tick(); _audio.ctx.currentTime = 10;
  say(0.05, 200); say(0, 800);
  await tick();
  out.refused = talk.lines[talk.lines.length - 1] || null;

  // --- the page goes to the background: the call ends, and says why ---
  talk.turnId = "turn9";
  const nF = _fetched.length;
  document.hidden = true;
  for (const l of _docListeners) if (l.type === "visibilitychange") l.fn({});
  out.hidden = {inCall: talk.inCall, tracks: _mic.tracks.map(t => t.stopped), closed: _audio.closed,
                state: _el("tkstate").textContent, cancel: _fetched.slice(nF).filter(f => f.url === "/api/talk-cancel").map(c => JSON.parse(c.opts.body).id),
                orb: _el("tkorb").textContent, last: (talk.lines[talk.lines.length - 1] || {}).text, nodeGone: _audio.nodes[0].gone,
                stillOpen: talkIsOpen()};
  // ...and a frame that comes after does nothing.
  const nF2 = _fetched.length;
  say(0.05, 200); say(0, 800);
  out.afterHidden = _fetched.length - nF2;
  out.unhooked = _audio.nodes[0].port.onmessage === null;
  // Hidden while not in a call: nothing to end.
  const closedBefore = _audio.closed;
  for (const l of _docListeners) if (l.type === "visibilitychange") l.fn({});
  out.hiddenIdle = _audio.closed - closedBefore;
  document.hidden = false;

  // --- a microphone refused ---
  _mic.deny = "NotAllowedError";
  await talkStart();
  out.denied = {inCall: talk.inCall, state: _el("tkstate").textContent, bad: _el("tkstate").classList.contains("bad"),
                closed: _audio.ctx.state};
  _mic.deny = null;

  // --- a click (one 20 ms frame) while it speaks barges in on nothing ---
  await talkStart();
  const wired2 = _audio.nodes[_audio.nodes.length - 1].port.onmessage;
  const mic2 = data => wired2({data});
  _audio.ctx.currentTime = 0; talk.playEnd = 5;
  const nClick = _fetched.length, lines0 = talk.lines.length;
  mic2(frame(0.3)); mic2(frame(0)); mic2(frame(0.3)); mic2(frame(0));
  out.click = {cancels: _fetched.slice(nClick).filter(f => f.url === "/api/talk-cancel").length,
               notes: talk.lines.length - lines0, speaking: talkSpeaking()};
  talk.playEnd = 0;
  for (let i = 0; i < 60; i++) mic2(frame(0));

  // --- a clip still on its way is still the reply: the gap is speaking ---
  _clips["/api/talk/audio/ffffffff.wav"] = {delay: 40, duration: 1};
  _audio.ctx.currentTime = 100;
  talkEvent({stage: "sentence", text: "Gap.", audio: "/voice/audio/ffffffff.wav"}, talk.gen);
  out.gap = {before: talkSpeaking()};
  await wait(80); await tick();
  out.gap.playing = talkSpeaking();
  _audio.ctx.currentTime = 200;
  out.gap.after = talkSpeaking();
  talkCancel();

  // --- talked over before the bot named the turn: it is told when the name comes ---
  let releaseS;
  const gateS = {at: 0, p: new Promise(r => { releaseS = r; })};
  let abortedS = false;
  _talkAnswer = () => { const b = streamBody([nd({stage: "start", id: "turnS"}),
      nd({stage: "stt", text: "half a sentence"})], gateS);
    const ab = b._abort; b._abort = () => { abortedS = true; ab(); }; return {ok: true, status: 200, body: b}; };
  for (let i = 0; i < 15; i++) mic2(frame(0.05)); for (let i = 0; i < 40; i++) mic2(frame(0));
  await tick();
  const nS = _fetched.length;
  for (let i = 0; i < 4; i++) mic2(frame(0.08));        // you go on: barge-in, no id yet
  const before = {cancels: _fetched.slice(nS).filter(f => f.url === "/api/talk-cancel").length, aborted: abortedS};
  releaseS();
  await tick();
  out.noid = {before, cancels: _fetched.slice(nS).filter(f => f.url === "/api/talk-cancel").map(c => JSON.parse(c.opts.body).id),
              aborted: abortedS, heard: talk.lines.some(l => l.text === "half a sentence")};
  for (let i = 0; i < 40; i++) mic2(frame(0));
  await tick();

  // --- one long utterance, cut at the limit: going on isn't talking over it ---
  talkCancel(); await tick();                       // what the last step sent, done with
  let releaseL;
  const gateL = new Promise(r => { releaseL = r; });
  _talkAnswer = () => ({ok: true, status: 200, body: streamBody([nd({stage: "start", id: "turnL"})], {at: 1, p: gateL})});
  const nL = _fetched.length, lL = talk.lines.length;
  for (let i = 0; i < Math.ceil(TALK_VAD.maxMs / 20) + 30; i++) mic2(frame(0.05));
  await tick();
  const talksL = () => _fetched.slice(nL).filter(f => f.url === "/api/talk").length;
  const cancelsL = () => _fetched.slice(nL).filter(f => f.url === "/api/talk-cancel").length;
  out.cap = {sent: talksL(), cancels: cancelsL(), notes: talk.lines.slice(lL).map(l => l.text)};
  // ... and you then stop: the second half is kept until the first half's turn is done
  _talkAnswer = () => ({ok: true, status: 200, body: streamBody([nd({stage: "start", id: "turnL2"})], {at: 1, p: new Promise(() => {})})});
  for (let i = 0; i < 40; i++) mic2(frame(0));
  await tick();
  out.cap.second = {sent: talksL(), cancels: cancelsL(), turn: talk.turnId, waiting: talk.follow.length};
  releaseL();
  await tick(); await tick();
  out.cap.after = {sent: talksL(), cancels: cancelsL(), turn: talk.turnId, waiting: talk.follow.length,
                   notes: talk.lines.slice(lL).map(l => l.text)};
  // --- a cut, then a pause: what you say next replaces the turn as usual ---
  talkCancel(); await tick();
  _talkAnswer = () => ({ok: true, status: 200, body: streamBody([nd({stage: "start", id: "turnP"})], {at: 1, p: new Promise(() => {})})});
  const nP = _fetched.length;
  for (let i = 0; i < Math.ceil(TALK_VAD.maxMs / 20) + 30 && !talk.vad.capped; i++) mic2(frame(0.05));  // stop right at the cut
  await tick();
  out.capPauseCut = talk.vad.capped && !talk.vad.talking;
  for (let i = 0; i < Math.ceil(TALK_VAD.endMs / 20) + 10; i++) mic2(frame(0));
  _audio.ctx.currentTime += 2;                      // a real pause: past the floor it leaves you (holdMs)
  _talkAnswer = () => ({ok: true, status: 200, body: streamBody([nd({stage: "start", id: "turnP2"})], {at: 1, p: new Promise(() => {})})});
  for (let i = 0; i < 15; i++) mic2(frame(0.05)); for (let i = 0; i < 40; i++) mic2(frame(0));
  await tick();
  out.capPause = {sent: _fetched.slice(nP).filter(f => f.url === "/api/talk").length,
                  cancels: _fetched.slice(nP).filter(f => f.url === "/api/talk-cancel").map(c => JSON.parse(c.opts.body).id),
                  waiting: talk.follow.length, turn: talk.turnId};
  // --- a clip is timed against the turn that queued it, not a turn sent after ---
  talkCancel(); await tick();
  const mA = {t0: performance.now(), ev: {}};
  talk.mark = mA;
  _clips["/api/talk/audio/abababab.wav"] = {delay: 30, duration: 0.1};
  talkQueue("/voice/audio/abababab.wav", talk.gen, "sentence");
  const mB = {t0: performance.now(), ev: {}};
  talk.mark = mB;                                   // a held utterance's turn begins
  await wait(70); await tick();
  out.clipMark = {a: mA.reply_audio !== undefined, b: mB.first_audio === undefined && mB.reply_audio === undefined};
  talkEnd("Call ended");
  out.session = _nav.audioSession.type;

  // --- closed while the mic is still opening: no call is left behind ---
  let grant;
  _nav.mediaDevices.getUserMedia = c => new Promise(r => { grant = () => { const t = {stopped: false, stop(){ t.stopped = true; }};
    _mic.tracks.push(t); r({getTracks: () => [t]}); }; });
  const made0 = _audio.made, nodes0 = _audio.nodes.length;
  const opening = talkStart();
  const second = talkStart();                       // a double tap
  out.opening = {orb: _el("tkorb").textContent, made: _audio.made - made0};
  closeTalk();
  grant();
  await opening; await second;
  out.closedOpening = {inCall: talk.inCall, ctx: talk.ctx === null, closed: _audio.ctx.state,
                       track: (_mic.tracks[_mic.tracks.length - 1] || {}).stopped, nodes: _audio.nodes.length - nodes0};
  openTalk();

  // --- the page hidden while the mic is still opening: nothing is left opening ---
  const made1 = _audio.made, nodes1 = _audio.nodes.length;
  const opening2 = talkStart();
  const ctx2 = _audio.ctx;
  document.hidden = true;
  for (const l of _docListeners) if (l.type === "visibilitychange") l.fn({});
  out.hiddenOpening = {made: _audio.made - made1, ctx: talk.ctx === null, closed: ctx2.state, orb: _el("tkorb").textContent,
                       state: _el("tkstate").textContent};
  grant();
  await opening2;
  document.hidden = false;
  out.hiddenOpened = {inCall: talk.inCall, ctx: talk.ctx === null,
                      track: (_mic.tracks[_mic.tracks.length - 1] || {}).stopped, nodes: _audio.nodes.length - nodes1};
  _nav.mediaDevices.getUserMedia = async c => { const t = {stopped: false, stop(){ t.stopped = true; }}; _mic.tracks.push(t);
    return {getTracks: () => [t]}; };

  // --- Escape leaves Talk, and nothing under it sees the key ---
  await talkStart();
  let reached = 0;
  const after = {type: "keydown", fn: () => { reached++; }, capture: false};
  _docListeners.push(after);
  const keyE = {key: "j", target: {}, stopped: false, stopImmediatePropagation(){ this.stopped = true; }, preventDefault(){}};
  for (const l of _docListeners) { if (l.type === "keydown") l.fn(keyE); if (keyE.stopped) break; }
  out.keyJ = {reached, open: talkIsOpen()};
  const esc = {key: "Escape", target: {}, stopped: false, stopImmediatePropagation(){ this.stopped = true; }, preventDefault(){}};
  for (const l of _docListeners) { if (l.type === "keydown") l.fn(esc); if (esc.stopped) break; }
  out.escape = {reached, open: talkIsOpen(), inCall: talk.inCall, cls: _el("talkview").classList.contains("open")};
  console.log(JSON.stringify(out));
})();
"""


def _run():
    import visualizer as V
    node = shutil.which("node")
    if not node:
        node_missing("Talk mode's page code")
        return None
    js = re.search(r"<script>(.*?)</script>", V.PAGE, re.S).group(1)
    f = Path(tempfile.mkdtemp()) / "talk.js"
    f.write_text(PRELUDE + js + DRIVE)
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


def test_talk_vad_state_machine():
    print("\nTalk: the energy detector starts after three loud frames, keeps 300 ms "
          "before, ends after 700 ms quiet, and wants more while Silkworm speaks")
    o = _out()
    if o is None:
        return
    check("silence starts nothing", o["silence"] == [], o["silence"])
    check("blips of two loud frames start nothing", o["blips"] == [], o["blips"])
    check("three loud frames in a row start an utterance",
          o["started"] == ["start"] and o["talking"] is True, o["started"])
    check("a 600 ms pause doesn't end it", o["afterPause"] == ["start"], o["afterPause"])
    check("700 ms of quiet ends it", o["ended"] == ["start", "end"], o["ended"])
    check("the utterance handed over is the pre-roll (300 ms) plus everything after",
          o["taken"] == o["expectTaken"] and o["firstTakenIsPreRoll"], (o["taken"], o["expectTaken"]))
    check("and only once", o["takeAgain"] == 0)
    check("while Silkworm speaks, its own voice leaking back starts nothing",
          o["leak"] == [], o["leak"])
    check("the same level when it isn't speaking does", o["leakNotSpeaking"] == ["start"],
          o["leakNotSpeaking"])
    check("barge-in: nothing starts before 300 ms of its own sound has been heard",
          o["tooSoon"] == [], o["tooSoon"])
    check("barge-in: under 3x its own sound's level starts nothing", o["underMargin"] == [], o["underMargin"])
    check("barge-in: 80 ms above it isn't enough", o["fourFrames"] == [], o["fourFrames"])
    check("barge-in: you, 3x louder than its leak for 100 ms: you start one", o["louder"] == ["start"],
          o["louder"])
    check("a recording left running is cut at its limit (and the next begins)",
          o["capped"][:2] == ["start", "end"], o["capped"])
    check("speech straight after the cut is the same speaker going on", o["cutGoingOn"] is True,
          o["cutGoingOn"])
    check("a pause as long as endMs after the cut makes the next speech a new utterance",
          o["cutThenPause"] == {"cutAt": True, "justBefore": True, "after": False}, o["cutThenPause"])
    check("reset forgets it", o["resetTalking"] is False and o["resetTake"] == 0)


def test_talk_wav_is_16k_mono():
    print("\nTalk: what is sent is 16 kHz mono 16-bit WAV, as the bot's /voice takes it")
    o = _out()
    if o is None:
        return
    w = o["wav"]
    check("a RIFF/WAVE header", w["riff"] == "RIFF" and w["wave"] == "WAVE", w)
    check("16 kHz, mono, 16-bit", w["rate"] == 16000 and w["ch"] == 1 and w["bits"] == 16, w)
    check("one second at 48 kHz is one second at 16 kHz",
          w["dataLen"] == 32000 and w["bytes"] == 32044, w)
    check("samples scaled to 16-bit", abs(w["sample"] - 16384) <= 1, w["sample"])
    check("base64 as the bot decodes it", o["b64"] == "AAEC+vv8", o["b64"])


def test_talk_ndjson_reader():
    print("\nTalk: the reply's NDJSON lines are read as they arrive")
    o = _out()
    if o is None:
        return
    got = o["nd"]
    check("a line split across reads is one event",
          got and got[0] == {"stage": "start", "id": "abc123"}, got[:1])
    check("blank lines, non-JSON and non-objects are skipped", len(got) == 3,
          [g.get("stage") for g in got])
    check("UTF-8 split mid-character arrives whole",
          len(got) > 1 and got[1].get("text") == "café ☕ done", got[1:2])
    check("a last line with no newline still counts",
          got and got[-1] == {"stage": "done", "timings": {"total": 5}}, got[-1:])
    check("clips come only as the bot names them, through this page",
          o["urls"] == ["/api/talk/audio/0123abcd.wav", "", "", "", ""], o["urls"])


def test_talk_reachable_from_every_thread():
    print("\nTalk: a button in the thread's header, the operator's home and any thread")
    o = _out()
    if o is None:
        return
    check("the phone header of the operator's home has it, marked out",
          'class="ctalk op"' in o["head"] and "openTalk()" in o["head"], o["head"][-400:])
    check("any other thread's has it", 'class="ctalk"' in o["headOther"]
          and "openTalk()" in o["headOther"])
    check("so does a laptop's toolbar", "openTalk()" in o["deskHead"])
    op = o["opened"]
    check("opening it shows Talk on the open thread, with Start",
          op["open"] and op["cls"] and op["key"] == "D1:1.0" and op["orb"] == "Start", op)
    check("and says how it works before anything is said", "Tap Start" in op["log"], op["log"])


def test_talk_start_opens_mic_in_the_tap():
    print("\nTalk: Start is the gesture that opens the speaker and the microphone")
    o = _out()
    if o is None:
        return
    s = o["start"]
    check("the AudioContext is made in the tap, before any await", o["ctxMadeInTap"] == 1,
          o["ctxMadeInTap"])
    check("the mic is asked for with echo cancellation and noise suppression",
          s["asked"] and s["asked"]["audio"]["echoCancellation"] is True
          and s["asked"]["audio"]["noiseSuppression"] is True, s["asked"])
    check("iOS's audio session is set to play and record", s["session"] == "play-and-record", s)
    check("the detector runs in an AudioWorklet", s["modules"] == 1
          and s["node"] == "silkworm-tap" and s["wired"] == "function", s)
    check("the button becomes End, and it listens", s["inCall"] and s["orb"] == "End"
          and s["state"] == "Listening", s)
    check("the worklet is asked for 20 ms frames (960 samples at 48 kHz)", s["frame"] == 960, s)
    check("and gathers the mic's 128-sample blocks into them",
          o["worklet"] == [960, 960], o["worklet"])
    check("so three loud frames are 60 ms of sound, not 8 ms: a click while it speaks "
          "stops nothing", o["click"] == {"cancels": 0, "notes": 0, "speaking": True}, o["click"])
    op = o["opening"]
    check("while the mic opens the button cancels, and a second tap makes no second call",
          op["orb"] == "Cancel" and op["made"] == 1, op)
    c = o["closedOpening"]
    check("closing Talk while the mic opens leaves no call: its mic stopped, audio closed",
          not c["inCall"] and c["ctx"] and c["closed"] == "closed" and c["track"]
          and c["nodes"] == 0, c)
    ho, hd = o["hiddenOpening"], o["hiddenOpened"]
    check("hiding the page while the mic opens ends the opening: audio closed, the screen says why",
          ho["made"] == 1 and ho["ctx"] and ho["closed"] == "closed" and ho["orb"] == "Start"
          and "stops the microphone" in ho["state"], ho)
    check("...and the mic granted afterwards is stopped, with no call left behind",
          not hd["inCall"] and hd["ctx"] and hd["track"] and hd["nodes"] == 0, hd)
    check("ending a call gives iOS back the audio session it had", o["session"] == "auto",
          o["session"])
    d = o["denied"]
    check("a refused microphone says what to do, and isn't a call",
          not d["inCall"] and d["bad"] and "Settings" in d["state"] and d["closed"] == "closed", d)


def test_talk_reply_plays_in_order():
    print("\nTalk: one question to /api/talk; what was heard and said shows, "
          "and the clips play in the order said")
    o = _out()
    if o is None:
        return
    check("pausing sends what you said once", o["sent"] == 1, o["sent"])
    b = o["sentBody"]
    check("as JSON (the dashboard's POST rule) with the thread and a 16 kHz WAV",
          b["key"] == "D1:1.0" and b["json"] == "application/json"
          and b["wavHead"] == "RIFF" and b["wavRate"] == 16000, b)
    check("the turn's id is kept for a cancel", o["turnId"] == "turn1", o["turnId"])
    check("what was heard shows as soon as it is",
          "tku:Has the Fathom update been approved?" in o["heard"], o["heard"])
    played = o["played"]
    # The first waits out the floor you hold after pausing (TALK_VAD.holdMs,
    # 1 s; the fake clock stands at 0), then each follows the last.
    check("ack, then each sentence: in order, each after the last, though the ack's "
          "clip arrived last", [p["at"] for p in played] == [1.0, 1.5, 2.5], played)
    check("the reply's sentences read as one bubble",
          "tks:Yes, it was approved. It went live on Monday." in o["said"], o["said"])
    check("bubbles are drawn escaped", "Has the Fathom update been approved?" in o["log"]
          and "<script" not in o["log"])
    check("timings shown", "heard 0.3s" in o["times"] and "all 5.0s" in o["times"], o["times"])


def test_talk_barge_in_cancels():
    print("\nTalk (barge-in opted into): talking over the reply stops the audio and cancels the turn")
    o = _out()
    if o is None:
        return
    check("talking over it is on: opted into, and the mic grants echo cancellation", o["bargeOn"] is True)
    check("it was speaking", o["speakingBefore"] is True)
    b = o["barge"]
    check("the bot is told to stop that turn, by id, even as the page moves on",
          b["cancels"] == [{"id": "turn1"}] and b["keepalive"] is True, b)
    check("every clip scheduled is stopped", b["stopped"] and not b["speaking"], b)
    check("it says it stopped, and listens to you", "talked over it" in (b["note"] or "")
          and b["state"] == "Hearing you…" and b["turnId"] == "", b)
    check("a clip still downloading when you talk over it never plays",
          o["lateClip"] == 0, o["lateClip"])
    s = o["streaming"]
    check("a turn still streaming is cancelled by its own id",
          o["turn2Id"] == "turn2" and s["cancelled"] == ["turn2"], (o["turn2Id"], s))
    check("and what it streams afterwards neither plays nor shows",
          s["laterClipsPlayed"] == 0 and not s["saidLater"], s)
    n = o["noid"]
    check("talked over before the bot named the turn: the stream is kept until it does",
          n["before"] == {"cancels": 0, "aborted": False}, n["before"])
    check("then the bot is told to stop that turn, and the stream dropped",
          n["cancels"] == ["turnS"] and n["aborted"], n)
    check("and what it heard doesn't show as said", not n["heard"], n)
    g = o["gap"]
    check("a clip still on its way counts as speaking (talking into the gap is barging in)",
          g == {"before": True, "playing": True, "after": False}, g)
    cp = o["cap"]
    check("an utterance cut at the limit is sent, and going on isn't taken as talking over it",
          cp["sent"] == 1 and cp["cancels"] == 0 and not any("talked over" in x for x in cp["notes"]), cp)
    check("its second half, ended by a pause, waits for the first half's turn and cancels nothing",
          cp["second"] == {"sent": 1, "cancels": 0, "turn": "turnL", "waiting": 1}, cp["second"])
    check("then it is sent as its own turn once the first half's is done, still cancelling nothing",
          cp["after"]["sent"] == 2 and cp["after"]["cancels"] == 0 and cp["after"]["turn"] == "turnL2"
          and cp["after"]["waiting"] == 0 and not any("talked over" in x for x in cp["after"]["notes"]), cp["after"])
    pp = o["capPause"]
    check("after a cut and then a pause, the next utterance replaces the first turn, held nowhere",
          o["capPauseCut"] and pp == {"sent": 2, "cancels": ["turnP"], "waiting": 0, "turn": "turnP2"}, (o["capPauseCut"], pp))
    check("a clip still coming when a held utterance's turn starts is timed against its own turn",
          o["clipMark"] == {"a": True, "b": True}, o["clipMark"])
    r = o["refused"]
    check("a refusal from the dashboard is said on screen",
          r and r["cls"] == "tkn bad" and "403" in r["text"], r)


def test_talk_ends_when_hidden():
    print("\nTalk: the page going to the background ends the call, and says so")
    o = _out()
    if o is None:
        return
    h = o["hidden"]
    check("the call ends: mic tracks stopped, audio closed, the worklet unhooked",
          not h["inCall"] and all(h["tracks"]) and h["closed"] >= 1 and h["nodeGone"], h)
    check("the turn under way is cancelled", h["cancel"] == ["turn9"], h["cancel"])
    check("the screen says why, and how to call again",
          "stops the microphone" in h["state"] and "Tap Start" in h["state"]
          and h["orb"] == "Start" and "left the screen" in (h["last"] or ""), h)
    check("Talk stays open to read", h["stillOpen"])
    check("a frame arriving afterwards sends nothing", o["afterHidden"] == 0 and o["unhooked"],
          (o["afterHidden"], o["unhooked"]))
    check("hidden with no call: nothing to end", o["hiddenIdle"] == 0)
    k = o["keyJ"]
    check("while Talk is open, no shortcut under it acts", k["reached"] == 0 and k["open"], k)
    e = o["escape"]
    check("Escape leaves Talk and ends its call",
          not e["open"] and not e["inCall"] and not e["cls"] and e["reached"] == 0, e)


def test_talk_page_markup():
    import visualizer as V
    print("\nTalk: the view's markup, its deep link, and back leaving it")
    check("the view is in the page", '<div id="talkview" role="dialog"' in V.PAGE
          and 'id="tkorb"' in V.PAGE and 'onclick="talkToggle()"' in V.PAGE)
    check("it says speech stays on the mini and the reply lands in the thread",
          "land in the thread" in V.PAGE)
    check("&talk=1 opens it (for a bookmark and for bin/dashshots)",
          'if (thread && q.get("talk"))' in V.PAGE)
    check("the back gesture leaves it", "if (talkIsOpen()) closeTalk();" in V.PAGE)


# --- the server side: /api/talk, /api/talk-cancel, /api/talk/audio ----------

OWNER = "Owner@Example.com"
PHONE, MINI = "100.64.0.7", "100.64.0.1"


class _Probe:
    """The machine as dashowner.verify reads it (tests/test_dashboard_chat's)."""

    def __init__(self):
        self.mine = frozenset((MINI,))

    def cli_beside(self, path):
        return path.rsplit("/", 1)[0] + "/tailscale" if path.startswith("/opt/") else ""

    def self_ips(self, ts):
        return self.mine

    def connector(self, client, server):
        return {"pid": 321, "uid": 0, "name": "tailscaled", "path": "/opt/tailscale/bin/tailscaled"}

    def whois(self, ip, ts):
        return dict({PHONE: {"login": "owner@example.com", "node": "phone1"}}.get(ip) or {})


def _serve_headers(**extra):
    h = {"X-Forwarded-For": PHONE, "X-Forwarded-Host": "mini.tail1234.ts.net",
         "X-Forwarded-Proto": "https", "Content-Type": "application/json",
         "Origin": "https://mini.tail1234.ts.net", "Sec-Fetch-Site": "same-origin",
         "Tailscale-User-Login": OWNER}
    h.update(extra)
    return {k: v for k, v in h.items() if v is not None}


class _Viz:
    """The visualizer, serving, with the bot's port pointed at `bot_port`."""

    def __init__(self, bot_port=None, **patch):
        import visualizer as V
        self.V = V
        self.saved = {k: getattr(V, k) for k in
                      ("LOOPBACK", "TOKEN", "bot_call", "bot_get", "bot_stream", "OWNER_PROBE", "BOT_PORT")}
        self.env = os.environ.get("VIZ_TAILSCALE_LOGIN")

    def __enter__(self):
        V = self.V
        os.environ["VIZ_TAILSCALE_LOGIN"] = OWNER
        V.LOOPBACK, V.TOKEN = True, ""
        try:
            V.OWNER_PROBE = _Probe()
            self.srv = V.make_server("127.0.0.1", 0)
        except Exception:
            self.__exit__()
            raise
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.port = self.srv.server_address[1]
        return self

    def __exit__(self, *a):
        for k, v in self.saved.items():
            setattr(self.V, k, v)
        if getattr(self, "srv", None) is not None:
            self.srv.shutdown(); self.srv.server_close()
        if self.env is None:
            os.environ.pop("VIZ_TAILSCALE_LOGIN", None)
        else:
            os.environ["VIZ_TAILSCALE_LOGIN"] = self.env

    def post(self, path, body, headers=None, read=True):
        import urllib.error
        import urllib.request
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", method="POST",
                                     headers=headers or {"Content-Type": "application/json"},
                                     data=json.dumps(body).encode())
        try:
            r = urllib.request.urlopen(req, timeout=10)
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()
        if not read:
            return r.status, r.headers, r
        with r:
            return r.status, r.headers, r.read()

    def get(self, path):
        import urllib.error
        import urllib.request
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=10) as r:
                return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()


def _lines(raw: bytes):
    return [json.loads(x) for x in raw.decode().splitlines() if x.strip()]


def test_api_talk_relays_and_vouches():
    print("\n/api/talk: the audio and thread go to the bot's /voice, vouched for as "
          "/api/send vouches, and its lines come back as they are")
    with _Viz() as viz:
        V = viz.V
        calls = []

        def stream(path, payload, timeout=30):
            calls.append((path, payload))
            yield b'{"stage": "start", "id": "abc"}\n'
            yield b'{"stage": "stt", "text": "hi"}\n'
            yield b'{"stage": "done", "timings": {"total": 1}}\n'
        V.bot_stream = stream
        code, h, raw = viz.post("/api/talk", {"key": "D1:1.0", "audio": "UklGRg==",
                                              "dashboard_owner": {"login": "forged"},
                                              "spoken": ["On it.", 5, "x" * 900] + ["y"] * 80,
                                              "extra": "x"}, _serve_headers())
        check("streamed back as NDJSON", code == 200
              and h.get("Content-Type") == "application/x-ndjson"
              and h.get("Cache-Control") == "no-store", (code, dict(h)))
        check("every line, in order, and nothing added after the bot's done",
              [x["stage"] for x in _lines(raw)] == ["start", "stt", "done"], raw)
        path, payload = calls[-1]
        check("to the bot's /voice, with the audio, the thread and what it played only",
              path == "/voice" and payload["audio"] == "UklGRg==" and payload["key"] == "D1:1.0"
              and "extra" not in payload, payload)
        check("what it played: the last 60 strings, each cut to 600 characters",
              len(payload["spoken"]) == 60 and all(isinstance(x, str) and len(x) <= 600 for x in payload["spoken"])
              and payload["spoken"][-1] == "y", payload["spoken"][:3])
        check("from your phone through serve: who sent it, as this server says",
              payload.get("dashboard_owner") == {"login": OWNER, "peer": PHONE, "node": "phone1"},
              payload.get("dashboard_owner"))
        calls.clear()
        code, h, raw = viz.post("/api/talk", {"key": "D1:1.0", "audio": "x",
                                              "dashboard_owner": {"login": OWNER}})
        check("a loopback request claiming the owner: the claim is dropped",
              calls and "dashboard_owner" not in calls[-1][1], calls)
        calls.clear()
        code, h, raw = viz.post("/api/talk", {"key": "D1:1.0", "audio": "x"},
                                _serve_headers(**{"Sec-Fetch-Site": "cross-site"}))
        check("a cross-site POST never reaches the bot", code == 403 and not calls, (code, calls))
        code, h, raw = viz.post("/api/talk", {"key": "D1:1.0", "audio": "x"},
                                _serve_headers(**{"Content-Type": "text/plain"}))
        check("nor one that isn't JSON", code == 403 and not calls, (code, calls))
        code, h, raw = viz.post("/api/talk", {"key": "D1:1.0", "audio": "x"},
                                _serve_headers(**{"Tailscale-User-Login": "someone@else.com"}))
        check("nor one from another tailnet login", code == 403 and not calls, (code, calls))

        def offline(path, payload, timeout=30):
            raise ConnectionRefusedError("refused")
            yield b""
        V.bot_stream = offline
        code, h, raw = viz.post("/api/talk", {"key": "D1:1.0", "audio": "x"})
        check("the bot offline: one done line that says so",
              _lines(raw) == [{"stage": "done", "error": "bot is offline", "timings": {}}], raw)

        def cut(path, payload, timeout=30):
            yield b'{"stage": "start", "id": "abc"}\n'
        V.bot_stream = cut
        code, h, raw = viz.post("/api/talk", {"key": "D1:1.0", "audio": "x"})
        got = _lines(raw)
        check("the bot stopping mid-answer: the page still gets a done",
              [x["stage"] for x in got] == ["start", "done"] and got[-1].get("error"), got)


def test_api_talk_cancel_and_audio():
    print("\n/api/talk-cancel and /api/talk/audio: the bot's cancel and its clips, "
          "behind the same gate")
    with _Viz() as viz:
        V = viz.V
        sent, got = [], []
        V.bot_call = lambda path, payload, timeout=1.0: sent.append((path, payload)) or {"ok": True}
        code, h, raw = viz.post("/api/talk-cancel", {"id": "abc123"}, _serve_headers())
        check("cancel goes to the bot's /voice-cancel with the id",
              code == 200 and sent == [("/voice-cancel", {"id": "abc123"})]
              and json.loads(raw) == {"ok": True}, (code, sent, raw))
        code, h, raw = viz.post("/api/talk-cancel", {"id": "abc"},
                                _serve_headers(**{"Sec-Fetch-Site": "cross-site"}))
        check("a cross-site cancel is refused", code == 403 and len(sent) == 1)
        V.bot_get = lambda path, timeout=10: got.append(path) or (200, b"RIFFdata")
        code, h, raw = viz.get("/api/talk/audio/0123abcd.wav")
        check("a clip is fetched from the bot and served as audio/wav",
              code == 200 and raw == b"RIFFdata" and h.get("Content-Type") == "audio/wav"
              and got == ["/voice/audio/0123abcd.wav"], (code, got, dict(h)))
        for bad in ("/api/talk/audio/../x.wav", "/api/talk/audio/ABCDEF12.wav",
                    "/api/talk/audio/0123abcd.mp3"):
            code, h, raw = viz.get(bad)
            check(f"{bad}: not a clip, never asked of the bot", code == 404 and len(got) == 1,
                  (code, got))
        V.bot_get = lambda path, timeout=10: (404, b"")
        code, h, raw = viz.get("/api/talk/audio/0123abcd.wav")
        check("a clip the bot doesn't have: 404", code == 404, code)
        V.LOOPBACK, V.TOKEN = False, "sekrit"
        code, h, raw = viz.get("/api/talk/audio/0123abcd.wav")
        check("off loopback, no token: refused", code == 401, code)


def test_api_talk_through_a_real_bot_route():
    print("\n/api/talk against a real LocalServer stream route: lines arrive as the bot "
          "writes them, and the page hanging up reaches the bot")
    import localserver
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    gone = threading.Event()
    first_sent = threading.Event()
    release = threading.Event()
    seen = []

    def voice(payload, emit, client=None, server=None):
        seen.append(payload)
        emit({"stage": "start", "id": "t1"})
        first_sent.set()
        release.wait(5)
        for _ in range(100):           # as the turn's heartbeat does, until the page goes
            if emit({"stage": "wait"}) is False:
                gone.set()
                return
            time.sleep(0.05)
    srv = localserver.LocalServer(port)
    srv.route("/voice", voice, peer=True, stream=True)
    srv.start()
    with _Viz() as viz:
        viz.V.BOT_PORT = str(port)
        code, h, resp = viz.post("/api/talk", {"key": "D1:1.0", "audio": "QUJD"}, read=False)
        first = resp.readline()
        check("the bot's first line reaches the page before the bot is done",
              code == 200 and json.loads(first) == {"stage": "start", "id": "t1"}
              and first_sent.is_set() and not release.is_set(), first)
        check("the bot was given the audio and thread", seen and seen[0]["audio"] == "QUJD"
              and seen[0]["key"] == "D1:1.0", seen)
        resp.close()                    # barge-in: the page drops the stream
        release.set()
        check("the page hanging up reaches the bot (its turn stops)", gone.wait(8))


def test_talk_bubble_classes_are_its_own():
    import visualizer as V
    print("\nTalk: its bubbles' classes are styled only inside its log (the page's "
          "own .sw, a chart swatch 3 px tall, once flattened a reply to a line)")
    css = re.sub(r"/\*.*?\*/", "", V.PAGE[V.PAGE.index("<style>"):V.PAGE.index("</style>")], flags=re.S)
    # Every selector naming one of the bubble classes, rule by rule.
    sels = [sel.strip() for rule in re.findall(r"([^{}]+)\{", css) for sel in rule.split(",")]
    for cls in ("tk", "tku", "tks", "tkn"):
        named = [s for s in sels if re.search(rf"\.{cls}(?![\w-])", s)]
        check(f".{cls} is styled only under #tklog", named and all(s.startswith("#tklog") for s in named),
              named)
    js = V.PAGE[V.PAGE.index("// --- Talk mode ---"):V.PAGE.index("// A line the harness wrote")]
    used = set(re.findall(r'talkSay\("([\w ]+)"', js))
    check("and the log draws only those", used and all(u.split()[0] in ("tku", "tks", "tkn") for u in used),
          used)
