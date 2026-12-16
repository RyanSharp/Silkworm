# Talk mode on the iPhone: test checklist

About 15 minutes. Do it on the home-screen app, reached over Tailscale, with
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

With the speaker loud and you saying nothing while it answers:

- [ ] Does the reply play to the end, or stop with "(you talked over it — it
      stopped)"? It should play to the end.
- [ ] **starts while it spoke** should stay at 0. Watch the meter during the
      reply: it should stay left of the **red** mark (the raised threshold
      while it speaks).
- [ ] Check that **echo cancellation given** reads `true`.

## 4. Barge-in: can you interrupt it?

- [ ] Ask something with a long answer ("Summarise what happened today").
      Talk over it at a normal voice. It should stop within about half a
      second, and **talked over it** should go up by one.
- [ ] Interrupt it once more, speaking quietly. Note whether it stops.

## 5. Noise

Repeat steps 2 to 4 with noise: a TV or music at normal volume, or a fan.

- [ ] Note any false starts (**heard nothing** going up with no one talking).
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

## Then

Tap **Send report to the mini**. Tell me in the thread:

- whether it asked for the mic on every launch;
- any thresholds you changed, and their values;
- which route you'd keep, and whether that was speaker or earpiece;
- whether it ever started on its own, and in which step.

If it started on its own when no one was talking, and raising **Start
loudness** didn't fix it without missing your voice, the next step is to
swap the loudness detector for Silero VAD (a small speech model in the page).
That isn't built yet, on purpose: the plan is to build it only if this test
shows it's needed.
