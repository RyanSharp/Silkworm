"""Talk mode's mute and hold to talk (visualizer: talkSetMuted,
talkMuteToggle, talkHoldDown/Up/Frame/Finish, talkSetMode, talkSetAutoMute,
talkHaptic, talkDrawBig, talkDrawSettings).

The owner talks to people in the room while waiting for a reply. Muted, the
microphone isn't listened to at all -- its frames never reach the detector,
nothing is kept or sent -- and it stays muted across replies until tapped
again; replies still play. Hold to talk (a setting, kept on the phone) hears
the mic only while the big button is held and sends what was held when it is
let go. Mute after each message sends, then mutes. The page's own javascript
runs under node against tests/test_talk.py's small DOM and fake Web Audio;
a real iPhone's touch and haptics are the owner's to try
(docs/talk-phone-checklist.md)."""

from harness import *  # noqa: F401,F403

import re
import subprocess as _sp

import test_talk as TT


DRIVE = r"""
const tick = async (n) => { for (let i = 0; i < (n || 12); i++) await new Promise(r => setImmediate(r)); };
const wait = ms => new Promise(r => _realSetTimeout(r, ms));
const frame = (level) => new Float32Array(960).fill(level);
function nd(...evs) { return evs.map(e => JSON.stringify(e) + "\n").join(""); }
const talks = () => _fetched.filter(f => f.url === "/api/talk");
const cancels = () => _fetched.filter(f => f.url === "/api/talk-cancel").map(c => JSON.parse(c.opts.body).id);
const haptics = [];
_nav.vibrate = ms => { haptics.push(ms); return true; };
// The bot's answer: a turn named, what it heard, and (if any) one spoken
// sentence -- its clip 1 s long.
let turnN = 0;
function answer(said) {
  const id = "turn" + (++turnN);
  const evs = [{stage: "start", id}, {stage: "stt", text: "heard " + id}];
  if (said) evs.push({stage: "sentence", text: said, audio: "/voice/audio/" + (0x10000000 + turnN).toString(16) + ".wav"});
  evs.push({stage: "done", timings: {total: 100}});
  return () => ({ok: true, status: 200, body: streamBody([nd(...evs)])});
}
// The samples of a sent WAV (16 kHz, 16-bit), from its request body.
function sentSamples(req) {
  const b = Buffer.from(JSON.parse(req.opts.body).audio, "base64");
  const out = [];
  for (let i = 44; i + 1 < b.length; i += 2) out.push(b.readInt16LE(i));
  return out;
}
(async () => {
  const out = {};
  operatorHome = "D1:1.0";
  active = {key: "D1:1.0", title: "Operator", kind: "thread"};
  openTalk();
  out.closedBars = {mute: _el("tkmute").hidden, hold: _el("tkhold").hidden};
  await talkStart();
  let wired = _audio.nodes[_audio.nodes.length - 1].port.onmessage;
  let mic = data => wired({data});
  const say = (level, ms) => { for (let i = 0; i < Math.ceil(ms / 20); i++) mic(frame(level)); };
  // Every frame the detector is given, counted.
  let pushed = 0;
  const spy = () => { const p = talk.vad.push.bind(talk.vad); talk.vad.push = (...a) => { pushed++; return p(...a); }; };
  spy();
  out.inCall = {mute: _el("tkmute").hidden, hold: _el("tkhold").hidden, orbSmall: _el("tkorb").classList.contains("small"),
                muteText: _el("tkmute").innerHTML, state: _el("tkstate").textContent};

  // --- unmuted, speech is heard and sent (the baseline) ---
  _talkAnswer = answer("");
  say(0.05, 400); say(0, 800); await tick();
  out.baseline = {sent: talks().length, pushed};
  _audio.ctx.currentTime = 5;                       // past the floor it left

  // --- Mute: the mic isn't listened to at all ---
  const h0 = haptics.length;
  talkMuteToggle();
  out.muted = {micOff: talk.micOff, cls: _el("tkmute").classList.contains("on"), pressed: _el("tkmute").getAttribute("aria-pressed"),
               text: _el("tkmute").innerHTML, state: _el("tkstate").textContent, haptic: haptics.length - h0};
  const sent0 = talks().length, pushed0 = pushed;
  say(0.2, 2000); say(0, 1500); await tick();
  out.mutedSpeech = {sent: talks().length - sent0, pushed: pushed - pushed0, talking: talk.vad.talking,
                     level: talk.vad.level, lines: talk.lines.length};

  // --- muting mid-sentence drops what was heard so far ---
  talkMuteToggle();
  out.unmuted = {micOff: talk.micOff, text: _el("tkmute").innerHTML, state: _el("tkstate").textContent};
  say(0.05, 300);
  const midTalking = talk.vad.talking;
  talkMuteToggle();
  say(0.05, 300); say(0, 1500); await tick();
  out.midMute = {wasTalking: midTalking, talking: talk.vad.talking, sent: talks().length - sent0};

  // --- a reply still plays while muted, at once, and it stays muted after ---
  talkMuteToggle();                                 // unmute to ask
  _talkAnswer = answer("Two tasks are running.");
  const src0 = _audio.sources.length, sent1 = talks().length;
  say(0.05, 400); say(0, 800);
  talkMuteToggle();                                 // mute while it thinks
  await tick(); await wait(20); await tick();
  const played = _audio.sources.slice(src0);
  out.replyMuted = {sent: talks().length - sent1, played: played.length, stopped: played.some(s => s.stopped),
                    startsAt: played.length ? Math.round((played[0].at - _audio.ctx.currentTime) * 100) / 100 : null,
                    speaking: talkSpeaking(), state: _el("tkstate").textContent, micOff: talk.micOff};
  // ...you talk to someone in the room while it speaks: nothing is sent, nothing stops it
  const sent2 = talks().length, c2 = cancels().length;
  say(0.3, 1500); say(0, 1000); await tick();
  out.replyMuted.roomTalk = {sent: talks().length - sent2, cancels: cancels().length - c2,
                             stopped: played.some(s => s.stopped)};
  // unmuting and muting again mid-reply: the line says which, at once
  // (as a sentence still streaming in leaves it: talkEvent sets the speaking line)
  talkState(talkSpeakingText());
  talkMuteToggle(); const midUnmuted = _el("tkstate").textContent;
  talkMuteToggle(); out.replyMuted.toggled = {unmuted: midUnmuted, muted: _el("tkstate").textContent};
  _audio.ctx.currentTime += 3;                      // the reply has played
  await tick();
  drawTalk();
  out.afterReply = {micOff: talk.micOff, state: _el("tkstate").textContent, text: _el("tkmute").innerHTML};
  // ...and an unmute is needed to be heard again
  talkMuteToggle();
  _talkAnswer = answer("");
  const sent3 = talks().length;
  say(0.05, 400); say(0, 800); await tick();
  out.heardAgain = talks().length - sent3;
  _audio.ctx.currentTime += 5;

  // --- Mute after each message ---
  talkSetAutoMute(true);
  out.autoStored = _store.talkAutoMute;
  _talkAnswer = answer("Done.");
  const sent4 = talks().length, src4 = _audio.sources.length;
  say(0.05, 400); say(0, 800); await tick();
  const autoDuringFloor = talk.micOff;
  _audio.ctx.currentTime += 1.1;                    // the floor after it (holdMs) passes, you quiet
  say(0, 40); await tick(); await wait(20); await tick();
  out.auto = {duringFloor: autoDuringFloor, sent: talks().length - sent4, micOff: talk.micOff, note: talk.lines.some(l => /muted/.test(l.text)),
              played: _audio.sources.length - src4, counts: talk.counts.autoMutes};
  const sent5 = talks().length;
  say(0.2, 1000); say(0, 1000); await tick();
  out.auto.afterwards = talks().length - sent5;
  _audio.ctx.currentTime += 5;
  // ...an utterance cut at the length limit isn't the end of a message: still listening
  talkMuteToggle();
  talk.vad.set({maxMs: 1000});
  _talkAnswer = answer("");
  const sent6 = talks().length;
  say(0.05, 1100); await tick();
  out.autoCap = {sent: talks().length - sent6, micOff: talk.micOff};
  say(0, 800); await tick();
  _audio.ctx.currentTime += 1.1; say(0, 40);
  out.autoCap.end = {sent: talks().length - sent6, micOff: talk.micOff};
  _audio.ctx.currentTime += 5;
  // going on after a breath, within the floor, is still heard: no mute between the halves
  talkMuteToggle();
  talk.vad.set({maxMs: TALK_VAD.maxMs});
  _talkAnswer = () => ({ok: true, status: 200, body: streamBody([nd({stage: "start", id: "turnB"})], {at: 1, p: new Promise(() => {})})});
  const sentB = talks().length;
  say(0.05, 400); say(0, 800);                      // a breath: the first half sent
  const halfMuted = talk.micOff;
  _audio.ctx.currentTime += 0.3;                    // within the floor
  say(0.05, 400);                                   // ...you go on
  _audio.ctx.currentTime += 1.5;                    // the first half's floor would have passed
  say(0.05, 100); say(0, 800);                      // the rest, ended
  const goneOnMuted = talk.micOff;
  _audio.ctx.currentTime += 1.1; say(0, 40); await tick();
  out.autoBreath = {halfMuted, goneOnMuted, sent: talks().length - sentB, cancels: cancels().includes("turnB"),
                    end: talk.micOff};
  talkSetAutoMute(false);
  _audio.ctx.currentTime += 5;
  talkCancel(); await tick();

  // --- a new call starts unmuted ---
  talkEnd("Call ended");
  out.endedBars = {mute: _el("tkmute").hidden, micOff: talk.micOff};
  await talkStart();
  wired = _audio.nodes[_audio.nodes.length - 1].port.onmessage;
  out.newCall = {micOff: talk.micOff, state: _el("tkstate").textContent};

  // --- Hold to talk: chosen in the settings, and kept ---
  talkSettingsToggle(true);
  out.settings = {open: !_el("tkset").hidden, gear: _el("tksetbtn").getAttribute("aria-expanded")};
  talkSetMode("hold");
  out.hold = {stored: _store.talkMode, mode: talkMode(), mute: _el("tkmute").hidden, holdBar: _el("tkhold").hidden,
              voiceChecked: _el("tkmode-voice").getAttribute("aria-checked"), holdChecked: _el("tkmode-hold").getAttribute("aria-checked"),
              autoDisabled: _el("tkautomute").disabled, state: _el("tkstate").textContent};
  pushed = 0; spy();
  // talking while it isn't held: never heard
  const s7 = talks().length;
  say(0.3, 2000); say(0, 1000); await tick();
  out.notHeld = {sent: talks().length - s7, pushed};
  // held: 1 s at 0.1, let go (its tail at 0.1 too), then the room again at 0.5
  _talkAnswer = answer("");
  const ev = {pointerId: 7, currentTarget: {setPointerCapture(id){ ev.captured = id; }}, preventDefault(){}};
  const h1 = haptics.length;
  talkHoldDown(ev);
  out.held = {on: _el("tkhold").classList.contains("on"), text: _el("tkhold").innerHTML, captured: ev.captured,
              state: _el("tkstate").textContent};
  say(0.1, 1000);
  talkHoldUp({preventDefault(){}});
  const tailFrames = Math.ceil(TALK_HOLD.tailMs / 20);
  const sentAtUp = talks().length - s7;
  for (let i = 0; i < tailFrames; i++) mic(frame(0.1));
  say(0.5, 1000); say(0, 1000); await tick();
  const holdReqs = talks().slice(s7);
  const smp = holdReqs.length ? sentSamples(holdReqs[0]) : [];
  out.heldSend = {atUp: sentAtUp, sent: holdReqs.length, samples: smp.length, expect: (50 + tailFrames) * 320,
                  allHeld: smp.every(v => v === Math.round(0.1 * 0x7fff)), haptic: haptics.length - h1, pushed,
                  off: !_el("tkhold").classList.contains("on")};
  _audio.ctx.currentTime += 5;
  talkCancel(); await tick();

  // a stray tap is too short to send
  const s8 = talks().length;
  talkHoldDown(ev); say(0.1, 40); talkHoldUp(); for (let i = 0; i < tailFrames; i++) mic(frame(0.1));
  await tick();
  out.tooShort = {sent: talks().length - s8, note: (talk.lines[talk.lines.length - 1] || {}).text};
  // a 100 ms brush is a stray tap too: the tail kept after it isn't counted
  talkHoldDown(ev); say(0.1, 100); talkHoldUp(); for (let i = 0; i < tailFrames; i++) mic(frame(0.1));
  await tick();
  out.brush = talks().length - s8;
  // another finger lifting doesn't end the hold; the holding finger's does
  _talkAnswer = answer("");
  talkHoldDown(ev); say(0.1, 300);
  talkHoldUp({pointerId: 99, preventDefault(){}});
  const stillHeld = !!talk.held && talk.held.tail < 0;
  // Stop (a second finger) while held changes nothing
  const stopped = talkInterrupt();
  say(0.1, 300);
  talkHoldUp({pointerId: 7, preventDefault(){}});
  // pressed again during the tail: the first is sent now, the second is its own
  talkHoldDown(ev);
  const firstSent = talks().length - s8;
  say(0.2, 400); talkHoldUp(ev); for (let i = 0; i < tailFrames; i++) mic(frame(0.2));
  await tick();
  const twoReqs = talks().slice(s8);
  const second = twoReqs.length > 1 ? sentSamples(twoReqs[1]) : [];
  out.again = {stillHeld, stopped, firstSent, sent: twoReqs.length,
               secondOnly: second.length > 0 && second.every(v => v === Math.round(0.2 * 0x7fff))};
  _audio.ctx.currentTime += 5; talkCancel(); await tick();
  // let go with no more frames coming: the timer sends it
  _talkAnswer = answer("");
  const sT = talks().length;
  talkHoldDown(ev); say(0.1, 600); talkHoldUp();
  const before = talks().length - sT;
  await wait(TALK_HOLD.tailMs + 320); await tick();
  out.timer = {before, after: talks().length - sT, held: talk.held};
  _audio.ctx.currentTime += 5;
  talkCancel(); await tick();

  // a reply plays while nothing is held; holding stops it and cancels its turn
  _talkAnswer = answer("A long answer.");
  const src9 = _audio.sources.length;
  talkHoldDown(ev); say(0.1, 600); talkHoldUp(); for (let i = 0; i < tailFrames; i++) mic(frame(0.1));
  await tick(); await wait(20); await tick();
  const p9 = _audio.sources.slice(src9);
  out.holdReply = {played: p9.length, stopped: p9.some(s => s.stopped), speaking: talkSpeaking(),
                   state: _el("tkstate").textContent};
  const s9 = talks().length;
  say(0.3, 1000); await tick();                     // the room, not held: the reply goes on
  out.holdReply.room = {sent: talks().length - s9, stopped: p9.some(s => s.stopped)};
  talk.turnId = "turnBusy";
  const c9 = cancels().length;
  talkHoldDown(ev);
  out.holdReply.pressed = {stopped: p9.every(s => s.stopped), cancels: cancels().slice(c9), speaking: talkSpeaking()};
  talkHoldUp(); for (let i = 0; i < tailFrames; i++) mic(frame(0)); await tick();

  // mute doesn't apply here, and the choice survives closing Talk
  talkMuteToggle();
  out.muteInHold = talk.micOff;
  closeTalk();
  openTalk();
  out.kept = {mode: talkMode(), holdChecked: _el("tkmode-hold").getAttribute("aria-checked"),
              empty: _el("tklog").innerHTML.includes("hold the big button") || talk.lines.length > 0};
  talkSetMode("voice");
  out.backToVoice = {stored: _store.talkMode, hold: _el("tkhold").hidden};
  // the report says how it listened
  out.report = talkReport().listening;
  console.log(JSON.stringify(out));
})();
"""


def _run():
    import visualizer as V
    node = shutil.which("node")
    if not node:
        node_missing("Talk mode's mute and hold to talk")
        return None
    js = re.search(r"<script>(.*?)</script>", V.PAGE, re.S).group(1)
    f = Path(tempfile.mkdtemp()) / "talkmute.js"
    f.write_text(TT.PRELUDE + js + DRIVE)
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


def test_mute_hears_nothing():
    print("\nTalk mute: muted, the mic's frames never reach the detector and nothing is sent")
    o = _out()
    if o is None:
        return
    check("no Mute or Hold bar before a call", o["closedBars"]["mute"] in (None, True)
          and o["closedBars"]["hold"] in (None, True), o["closedBars"])
    i = o["inCall"]
    check("in a call (just talk), the big Mute bar shows and End shrinks out of the thumb's way",
          i["mute"] is False and i["hold"] is True and i["orbSmall"] and "Mute" in i["muteText"]
          and i["state"] == "Listening", i)
    check("unmuted, speech is sent (the baseline)", o["baseline"]["sent"] == 1 and o["baseline"]["pushed"] > 0,
          o["baseline"])
    m = o["muted"]
    check("muting shows it: red (on), pressed, 'Muted', and the state says how to unmute",
          m["micOff"] and m["cls"] and m["pressed"] == "true" and "Muted" in m["text"]
          and m["state"] == "Muted — tap Unmute to talk", m)
    check("with a tick of haptic feedback", m["haptic"] == 1, m)
    ms = o["mutedSpeech"]
    check("two seconds of loud speech while muted: not one frame given to the detector, nothing sent",
          ms["sent"] == 0 and ms["pushed"] == 0 and ms["talking"] is False and ms["lines"] >= 0, ms)
    u = o["unmuted"]
    check("unmuting says so and listens", not u["micOff"] and "Mute" in u["text"] and "Muted" not in u["text"]
          and u["state"] == "Listening", u)
    mm = o["midMute"]
    check("muting mid-sentence drops what was heard: nothing is sent", mm["wasTalking"] and not mm["talking"]
          and mm["sent"] == 0, mm)


def test_reply_plays_while_muted():
    print("\nTalk mute: the reply still plays, at once, and it stays muted across it")
    o = _out()
    if o is None:
        return
    r = o["replyMuted"]
    check("what was said before muting is sent", r["sent"] == 1, r)
    check("the reply plays while muted, not stopped", r["played"] == 1 and not r["stopped"] and r["speaking"], r)
    check("...at once: the floor kept for going on is given up when you mute",
          r["startsAt"] is not None and r["startsAt"] <= 0.05, r)
    check("the state says it is speaking and you are muted", r["state"] == "Speaking — you're muted", r)
    check("unmuting and muting mid-reply change that line at once",
          r["toggled"] == {"unmuted": "Speaking — tap Stop to interrupt", "muted": "Speaking — you're muted"},
          r["toggled"])
    check("talking to someone in the room meanwhile sends nothing and doesn't stop it",
          r["roomTalk"] == {"sent": 0, "cancels": 0, "stopped": False}, r["roomTalk"])
    a = o["afterReply"]
    check("after the reply it is still muted, until tapped",
          a["micOff"] and a["state"] == "Muted — tap Unmute to talk" and "Muted" in a["text"], a)
    check("unmuted, it hears you again", o["heardAgain"] == 1, o["heardAgain"])


def test_auto_mute_after_each_message():
    print("\nTalk: mute after each message sends, then mutes; the reply still plays")
    o = _out()
    if o is None:
        return
    check("the setting is kept on the phone", o["autoStored"] == "1", o["autoStored"])
    a = o["auto"]
    check("not muted while the floor after a pause is still yours (going on is heard)",
          a["duringFloor"] is False, a)
    check("the message is sent, then the mic is muted and it says so",
          a["sent"] == 1 and a["micOff"] and a["note"] and a["counts"] == 1, a)
    check("its reply plays", a["played"] == 1, a)
    check("what you say next isn't heard until you unmute", a["afterwards"] == 0, a)
    c = o["autoCap"]
    check("an utterance cut at the length limit is sent but doesn't mute: you are still talking",
          c["sent"] == 1 and c["micOff"] is False, c)
    check("...its end does", c["end"]["sent"] == 2 and c["end"]["micOff"] is True, c["end"])
    b = o["autoBreath"]
    check("going on after a breath isn't cut off by the mute: both halves heard, the first's turn "
          "giving way, then muted at the real end",
          b["halfMuted"] is False and b["goneOnMuted"] is False and b["sent"] == 2 and b["cancels"]
          and b["end"] is True, b)
    check("ending the call hides the bar and unmutes", o["endedBars"] == {"mute": True, "micOff": False},
          o["endedBars"])
    check("a new call starts unmuted, listening",
          o["newCall"] == {"micOff": False, "state": "Listening"}, o["newCall"])


def test_hold_to_talk():
    print("\nTalk hold to talk: only what is held is heard, and letting go sends it")
    o = _out()
    if o is None:
        return
    check("Talk's settings open from the gear", o["settings"] == {"open": True, "gear": "true"}, o["settings"])
    h = o["hold"]
    check("Hold to talk is chosen and kept on the phone", h["stored"] == "hold" and h["mode"] == "hold"
          and h["holdChecked"] == "true" and h["voiceChecked"] == "false", h)
    check("the Hold bar replaces Mute; mute-after-each doesn't apply", h["holdBar"] is False
          and h["mute"] is True and h["autoDisabled"] is True, h)
    check("it says to hold the button", h["state"] == "Hold the button to talk", h)
    check("loud talk while nothing is held: nothing given to the detector, nothing sent",
          o["notHeld"] == {"sent": 0, "pushed": 0}, o["notHeld"])
    d = o["held"]
    check("held, the bar lights up and says to let go; the pointer is captured",
          d["on"] and "Let go" in d["text"] and d["captured"] == 7 and "let go to send" in d["state"], d)
    s = o["heldSend"]
    check("nothing is sent until the end of your last word (the short tail)", s["atUp"] == 0, s)
    check("letting go sends one utterance", s["sent"] == 1, s)
    check("exactly what was held (and the tail): every sample is the held sound, none of the room "
          "before or after", s["allHeld"] and s["samples"] == s["expect"], {k: s[k] for k in ("samples", "expect", "allHeld")})
    check("the detector is never used in hold mode", s["pushed"] == 0, s)
    check("a tick of haptic feedback on press and on release", s["haptic"] == 2, s)
    check("the bar goes dark once sent", s["off"], s)
    check("a stray tap is too short to send, and it says so",
          o["tooShort"]["sent"] == 0 and "too short" in (o["tooShort"]["note"] or ""), o["tooShort"])
    check("a 100 ms brush isn't sent either (the tail after it isn't counted)", o["brush"] == 0, o["brush"])
    g = o["again"]
    check("another finger lifting doesn't end the hold, and Stop does nothing while held",
          g["stillHeld"] and g["stopped"] is False, g)
    check("pressed again during the last one's tail: that one is sent at once, this one on its own",
          g["firstSent"] == 1 and g["sent"] == 2 and g["secondOnly"], g)
    t = o["timer"]
    check("let go with no more of the mic coming, a timer sends it", t["before"] == 0 and t["after"] == 1
          and t["held"] is None, t)


def test_hold_to_talk_and_replies():
    print("\nTalk hold to talk: a reply plays while nothing is held; holding stops it")
    o = _out()
    if o is None:
        return
    r = o["holdReply"]
    check("the reply plays", r["played"] == 1 and not r["stopped"] and r["speaking"], r)
    check("and says how to interrupt", r["state"] == "Speaking — tap Stop, or hold to talk", r)
    check("the room talking while it speaks, unheld, sends nothing and doesn't stop it",
          r["room"] == {"sent": 0, "stopped": False}, r["room"])
    check("holding the button stops the reply and cancels its turn",
          r["pressed"]["stopped"] and r["pressed"]["cancels"] == ["turnBusy"] and not r["pressed"]["speaking"],
          r["pressed"])
    check("mute doesn't apply in hold mode", o["muteInHold"] is False, o["muteInHold"])
    check("the mode survives closing and opening Talk", o["kept"]["mode"] == "hold"
          and o["kept"]["holdChecked"] == "true", o["kept"])
    check("back to just talk", o["backToVoice"] == {"stored": "voice", "hold": True}, o["backToVoice"])
    check("the report says how it listened", o["report"] == {"mode": "voice", "autoMute": False}, o["report"])


def test_mute_markup():
    import visualizer as V
    print("\nTalk mute and hold: the buttons, the settings, the styles")
    P = V.PAGE
    check("a big Mute button and a Hold to talk button, after the call button",
          'id="tkmute" class="tkbig tkmute"' in P and 'id="tkhold" class="tkbig tkhold"' in P
          and P.index('id="tkorb"') < P.index('id="tkmute"') < P.index('id="tkhold"'))
    check("hold works by pointer (down, up, cancelled) and by keyboard",
          'onpointerdown="talkHoldDown(event)"' in P and 'onpointerup="talkHoldUp(event)"' in P
          and 'onpointercancel="talkHoldUp(event)"' in P and "talkHoldKey(event, true)" in P)
    check("a settings gear with the two modes and mute-after-each",
          'id="tksetbtn"' in P and "talkSetMode('hold')" in P and "talkSetMode('voice')" in P
          and 'id="tkautomute"' in P)
    check("muted is red", "#talkview .tkmute.on { background: var(--bad)" in P)
    check("the hold bar can't select text or scroll the page while held",
          "#talkview .tkhold { min-height: calc(var(--tap, 36px) * 3); touch-action: none; }" in P
          and "-webkit-touch-callout: none" in P)
    check("iOS's haptic switch is there, out of the way", 'id="tkhaptic"' in P and "<input type=\"checkbox\" switch" in P)
    check("&talkset=1 opens the settings (for bin/dashshots)", 'if (q.get("talkset")) talkSettingsToggle(true);' in P)
