"""Make Talk mode's playback-bleed fixtures (tests/test_talk_echo.py).

    python3 tests/fixtures/talk_bleed/make_fixtures.py <reply.wav> <voice.wav>
    python3 tests/fixtures/talk_bleed/make_fixtures.py <voice.wav>   (voice.wav only)

<reply.wav>: a real reply clip from the speech service (Kokoro; any rate,
mono 16-bit) -- what Silkworm says aloud. <voice.wav>: a real person
speaking (whisper.cpp's samples/jfk.wav, public domain, 16 kHz), standing in
for the owner talking over it.

The mini has no microphone, so the bleed is the reply passed through a
modelled speaker-to-mic path rather than recorded on the phone: played at a
loud speaker level, a direct path and three early reflections, an
exponential room tail, then what echo cancellation leaves -- only 12 dB
gone for the first half second while it converges, 24 dB from 1.5 s -- and
a faint noise floor. Its loud end is set to cross the old talk-over bar
(0.02 x 2.5 = 0.05 RMS) for several 20 ms frames in a row, which is what the
owner's phone did. Deterministic (fixed seed), stdlib only.

Writes, at 8 kHz mono 16-bit (all the energy detector needs, half the size):
  bleed.wav  the reply as the mic hears it, alone;
  over.wav   the same, with the voice coming in 2.5 s in at a normal
             close-to-the-phone level (you talking over it);
  voice.wav  the whole voice (11 s, its own natural pauses between
             phrases) at half that level (see voice_only) over the same noise floor, nothing else:
             a normal-length utterance, for the regression where pausing
             for breath let the ack cut the rest off.
"""

import array
import math
import random
import sys
import wave
from pathlib import Path

OUT = Path(__file__).resolve().parent
RATE = 8000


def read(path):
    with wave.open(str(path), "rb") as w:
        assert w.getsampwidth() == 2 and w.getnchannels() == 1, path
        rate = w.getframerate()
        a = array.array("h", w.readframes(w.getnframes()))
    return [x / 32768 for x in a], rate


def resample(x, src, dst):
    # Averaged into each output sample (a crude low-pass), as the page does.
    ratio = src / dst
    out = []
    for i in range(int(len(x) / ratio)):
        a, b = int(i * ratio), max(int(i * ratio) + 1, int((i + 1) * ratio))
        seg = x[a:b]
        out.append(sum(seg) / len(seg))
    return out


def rms_active(x, frame=160):
    # RMS over the frames that are speech (above a tenth of the loudest).
    fr = [math.sqrt(sum(v * v for v in x[i:i + frame]) / frame) for i in range(0, len(x) - frame, frame)]
    top = max(fr)
    act = [f for f in fr if f > top / 10]
    return math.sqrt(sum(f * f for f in act) / len(act))


def scale(x, target):
    g = target / rms_active(x)
    return [v * g for v in x]


def room(x):
    taps = [(0, 1.0), (int(0.007 * RATE), 0.5), (int(0.013 * RATE), 0.3), (int(0.023 * RATE), 0.2)]
    tail_n = int(0.12 * RATE)
    tail = [0.15 * math.exp(-5 * i / tail_n) for i in range(tail_n)]
    y = [0.0] * (len(x) + tail_n + taps[-1][0])
    for d, g in taps:
        for i, v in enumerate(x):
            y[i + d] += g * v
    # A sparse exponential tail: every 8th sample of it, for speed.
    for k in range(0, tail_n, 8):
        g = tail[k]
        for i, v in enumerate(x):
            y[i + k + taps[-1][0]] += g * v / 4
    return y


def aec(y):
    out = []
    for i, v in enumerate(y):
        t = i / RATE
        db = -12 if t < 0.5 else -24 if t >= 1.5 else -12 - 12 * (t - 0.5)
        out.append(v * 10 ** (db / 20))
    return out


def write(name, x):
    a = array.array("h", (max(-32768, min(32767, round(v * 32767))) for v in x))
    with wave.open(str(OUT / name), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(a.tobytes())


def main(reply_path, voice_path):
    rnd = random.Random(7)
    reply, r1 = read(reply_path)
    reply = scale(resample(reply, r1, RATE), 0.35)          # a loud speaker, at the phone
    bleed = aec(room(reply))
    bleed = [v + rnd.gauss(0, 0.002) for v in bleed]
    voice, r2 = read(voice_path)
    voice = scale(resample(voice, r2, RATE)[int(0.3 * RATE):int(3.3 * RATE)], 0.25)
    at = int(2.5 * RATE)
    over = list(bleed)
    for i, v in enumerate(voice):
        if at + i < len(over):
            over[at + i] += v
    write("bleed.wav", bleed)
    write("over.wav", over)
    voice_only(voice_path)


def voice_only(voice_path):
    rnd = random.Random(11)
    voice, r2 = read(voice_path)
    # Half over.wav's level: the recording's own hiss, at 0.25, sits right
    # on the pause threshold (0.012), where a phone's noise suppression
    # would have taken it well under.
    voice = scale(resample(voice, r2, RATE), 0.12)
    write("voice.wav", [v + rnd.gauss(0, 0.002) for v in voice])


if __name__ == "__main__":
    if len(sys.argv) == 2:
        voice_only(sys.argv[1])
    elif len(sys.argv) == 3:
        main(sys.argv[1], sys.argv[2])
    else:
        sys.exit(__doc__)
