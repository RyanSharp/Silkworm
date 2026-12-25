# Talk mode on the iPhone: test checklist

About 20 minutes. Do it on the home-screen app, reached over Tailscale, with
the debug overlay open. Each step says what to look at in the overlay. When
you are done, tap **Send report to the mini** and say "done" in the thread.
`silkworm voice report` then gives the medians.

**Before you start (on the mini):** `silkworm deploy`, `silkworm voice
install` (once the models are in `~/.cache/silkworm-voice`), and check that
`silkworm voice status` is all green.

**Open it:** in the home-screen app, open the operator thread, tap 🎙 Talk,
then tap **debug** at the top right. Or open
`…/?thread=<operator thread>&talk=1&talkdebug=1`. The overlay stays open next
time until you tap **debug** again.

## What changed on 2026-12-19: going on after a pause

After the echo fix (619e484) Talk caught only a word or two of what you
said. Pausing for breath ended the utterance, the quick "On it" for that
part played at once, and the mic was deaf while it played and for 400 ms
after: the rest of your sentence was thrown away. Now:

- After you pause, the floor stays yours for **1 s** more (the overlay's
  **Wait for more after you pause (ms)**). Nothing plays then and the mic
  stays live. If you go on, the half before the pause gives way: its "On
  it" is never heard, and if the mini hadn't yet put its words in the
  thread they are sent again with the rest, as one message. Counted as
  **went on after a pause (ack skipped)**. Rarely, if the mini posted the
  first half a moment before the phone heard so, it shows in the thread
  twice (once alone, once with the rest): a duplicate rather than a loss. (After a minute-long utterance cut
  at the limit, going on is sent after it instead, as before.)
- While you are talking nothing plays at all, and you are never cut off.
- The "On it" is heard about 1 s later than before, after you have stopped.
- The lines it sends the mini as "what might be its own voice" are only the
  ones that actually sounded, from this call. A new call used to carry the
  last call's lines, which could get your words dropped as an echo.

The echo protection is unchanged once it does speak: while a reply plays,
and 400 ms after, the mic is deaf (step 3).

- [ ] Say a long sentence with a breath in the middle ("Check the trader
      health, … and then tell me whether Fathom is live"). The whole of it
      should show as what you said, and the answer should cover both halves.
- [ ] If it still cuts you off, raise **Wait for more after you pause** a
      little (1500) and note it in the report.

## 1. Microphone permission

- [ ] Tap **Start**. Did iOS ask for the microphone? Allow it.
- [ ] Tap **End**, then **Start** again in the same launch. Did it ask again?
- [ ] Swipe the app away, reopen it, then tap **Start**. Did it ask again?

The overlay's **mic asked this launch** counts these. **permission** shows
what Safari reports, if it reports anything.

## 2. Quiet room: does it hear you, and only you?

- [ ] Stay silent for 10 seconds. The meter's bar should stay left of the
      black mark (start loudness). **heard nothing (false starts)** should
      stay at 0.
- [ ] Ask "What's running right now?" at a normal voice. The bar should go
      past the black mark, and the reply should come back.
- [ ] Note **level** while you are quiet and while you speak, from the line
      under the meter.

## 3. Echo: does Silkworm hear itself?

A call is **half-duplex** by default: while a reply (or the quick "On it")
plays, and for 400 ms after, Talk doesn't listen. What the mic hears then is
measured for the overlay and thrown away, so Silkworm's own voice can't be
taken for yours. **interrupt by** reads `Stop (voice off)`.

With the speaker loud and you saying nothing while it answers:

- [ ] The reply plays to the end. Nothing new appears as something you said,
      and **utterances sent** doesn't go up.
- [ ] While it speaks the meter's line says "not listening: it's speaking",
      then "not listening: just after it spoke", then "start above …" again.
- [ ] Note **mic level while it spoke** (median / p90 / max): that is how
      much of the reply gets back into the mic. It goes into the report.
- [ ] Check that **echo cancellation given** reads `true`.
- [ ] If a line ever shows "(that was its own voice — ignored)", the mini
      caught a transcript of its own words and sent nothing. Note how often
      (**its own voice, dropped by the mini**).

## 4. Interrupting it

**By tapping (the default).** While it speaks or is still working, a big red
**Stop** shows above the call button.

- [ ] Ask something with a long answer ("Summarise what happened today").
      Tap **Stop**. It should go quiet at once, show "(stopped — go ahead)"
      and say **Listening**; **stopped by tap** goes up by one.
- [ ] Ask again and, this time, tap anywhere on the conversation instead.
      Same result.
- [ ] Right after it stops, ask a new question. It should be heard (it waits
      only 400 ms after the sound stops).
- [ ] Talk over a reply without tapping. Nothing should happen: it plays on
      (**heard while it spoke (dropped)** goes up).

**By voice (opt-in).** In the overlay's thresholds, tick **Interrupt by
talking over it**, then **End** and **Start** again. It only turns on if the
phone granted echo cancellation, noise suppression and gain control; if not,
the conversation says why and you keep tapping Stop. **interrupt by** reads
`voice or Stop` when it's on.

- [ ] With it on, say nothing during a long reply. It should play to the end
      (**talked over it** stays 0).
- [ ] Talk over it at a normal voice. It needs you about three times louder
      than what the mic hears of the reply (**Talk-over: × its own bleed**),
      for 100 ms, and never in the reply's first 300 ms. It should stop
      within about half a second; **talked over it** goes up by one.
- [ ] Interrupt it once more, speaking quietly. Note whether it stops.
- [ ] If it stops on its own voice, raise **Talk-over: × its own bleed**; if
      it won't hear you, lower it. Note the value, or just turn the setting
      off again.

## 5. Noise

Repeat steps 2 to 4 with noise: a TV or music at normal volume, or a fan.

- [ ] Note any false starts (**heard nothing** going up with no one talking).
- [ ] If it cuts off the start of what you say right after a reply, lower
      **Deaf after it speaks (ms)**; if it ever takes the reply's tail for
      you, raise it.
- [ ] If it starts on its own, drag **Start loudness** right until it
      doesn't. Check that a normal voice still starts it, and note the value.
- [ ] If it cuts you off mid-sentence, drag **Quiet that ends it** up (for
      example to 900 ms).

## 6. Speaker or earpiece

The route box sets how the call asks iOS to play sound, from the next
**Start**.

- [ ] `play-and-record` (the default): note whether the reply comes from the
      speaker at the bottom or the earpiece at the top, and how loud it is.
- [ ] `playback`: the same notes. Does the mic still work?
- [ ] `auto`, then `none`: the same notes.
- [ ] Note which route you'd keep. Echo (step 3) may differ between routes.

## 7. Latency

- [ ] Ask five short questions that need no tools ("What day is it?", "Say
      hello"). After each one, note **you heard the reply** in **Last turn**:
      that's the latency to note (**you heard the ack** is only the quick
      acknowledgement).
- [ ] Do the same five on Wi-Fi at home and on mobile data, if you can.
- [ ] Note **round trip to the mini**.

## 8. Mute, and hold to talk

For talking to people near you without it being sent or stopping a reply.
In a call, the big bar at the bottom is **Mute** (just talk) or **Hold to
talk**; **⚙** at the top right chooses which, and the choice is kept on
this phone. Each press should give a small tick of haptic feedback (iOS 18
or later; earlier iPhones have none).

**Mute (just talk).**

- [ ] Tap **Mute**. The bar turns red and reads **Muted**; the line above
      says "Muted — tap Unmute to talk". With debug open, the meter line says
      "muted by you: not listening".
- [ ] Talk normally for a few seconds, to someone in the room. Nothing shows
      as said, and **utterances sent** doesn't go up.
- [ ] Unmute, ask a question with a long answer, and tap **Mute** while it
      is thinking. The answer should still play, and play at once. Talk over
      it: it should play on, and nothing is sent.
- [ ] When it has finished it should still read **Muted** until you tap the
      bar again. Then ask something: it should be heard.
- [ ] Start talking, and tap **Mute** halfway through a sentence. Nothing of
      that sentence should be sent.

**Mute after each message.** In **⚙**, tick **Mute after each message is
sent**.

- [ ] Ask a question. When you pause it is sent, the conversation says
      "(sent — muted; tap Unmute when you're ready)", and the bar turns red.
      The reply still plays. Tap the bar when you're ready to talk again.
- [ ] Untick it when you're done (or keep it; note which you prefer).

**Hold to talk.** In **⚙**, choose **Hold to talk**.

- [ ] Talk without touching anything: nothing is heard or sent.
- [ ] Hold the big bar, ask a question, let go. The bar lights up while held
      ("Listening… Let go to send"); letting go sends what you said, and the
      reply plays. Note whether the last word is ever cut off (it keeps
      150 ms after you let go).
- [ ] While a reply plays, talk to someone without holding: it plays on.
      Then hold the bar: the reply stops at once, and what you say replaces
      it.
- [ ] Tap the bar quickly: "(too short — hold the button while you talk)",
      nothing sent.
- [ ] Hold the bar and slide your thumb off it before letting go. It should
      still send (or, if iOS cancels the touch, send what was held). Note
      which.
- [ ] Close Talk and open it again: still **Hold to talk**.

**Held to talk (too short)** and **muted by you / after a message** in the
overlay count these, and the report says which mode you used.

## Then

Tap **Send report to the mini**. Tell me in the thread:

- whether it asked for the mic on every launch;
- any thresholds you changed, and their values;
- which route you'd keep, and whether that was speaker or earpiece;
- whether it ever started on its own, and in which step;
- whether you kept talking over it by voice on, and if so the margin you set;
- whether you'd rather Mute or Hold to talk, and whether a last word was ever cut off.

If it started on its own when no one was talking, and raising **Start
loudness** didn't fix it without missing your voice, the next step is to
swap the loudness detector for Silero VAD (a small speech model in the page).
That isn't built yet, on purpose: the plan is to build it only if this test
shows it's needed.
