"""Silkworm's local speech service: speech to text and text to speech, on the mini.

    ~/.cache/silkworm-voice/venv/bin/python speech_service.py [--port 8946]

Run by launchd as com.silkworm.voice (`silkworm voice install`), under its
own Python (a 3.12 venv with kokoro-onnx, soundfile and numpy) because those
are not the bot's packages. Loopback only: nothing leaves the mini.

  - Speech to text: whisper.cpp's whisper-server, started and kept alive as a
    child on WHISPER_PORT with ggml-small.en, warmed at start so the first
    question is as quick as any (~0.25 s for a 3-5 s phrase on the M4).
  - Text to speech: Kokoro-82M through kokoro-onnx (Apache-2.0), ~0.25-0.4 s
    per short sentence, kept loaded; and three acknowledgements rendered at
    start, so "On it." plays the instant the question is understood.

Routes (JSON unless said):
  GET  /health        {ok, whisper, kokoro, model}
  POST /stt           {audio: base64 WAV, prompt}  -> {text, ms}
  POST /tts           {text}                       -> {id, seconds, ms}
  GET  /acks          {acks: [{id, text, seconds}]}
  GET  /a/<id>.wav    the clip (audio/wav), kept for the last AUDIO_KEEP clips

Models live in ~/.cache/silkworm-voice/models (SILKWORM_VOICE_CACHE).
The bot's side is voice.py.
"""

import argparse
import base64
import collections
import io
import json
import logging
import os
import re
import signal
import struct
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

log = logging.getLogger("silkworm.speech")

CACHE = os.path.expanduser(os.environ.get("SILKWORM_VOICE_CACHE", "~/.cache/silkworm-voice"))
DEFAULT_PORT = 8946
WHISPER_PORT = 8947
ACKS = ("On it.", "Let me check.", "One moment.")
VOICE = "af_heart"
SPEED = 1.1
#: Clips kept for the page to fetch; older ones are forgotten.
AUDIO_KEEP = 400
#: Longest text one /tts call will speak.
TTS_MAX = 600


class AudioStore:
    """The last `keep` clips, by id, and the pinned ones (acknowledgements)
    for good."""

    def __init__(self, keep: int = AUDIO_KEEP):
        self.keep = keep
        self._clips = collections.OrderedDict()
        self._pinned = {}
        self._lock = threading.Lock()

    def put(self, wav: bytes) -> str:
        aid = uuid.uuid4().hex[:16]
        with self._lock:
            self._clips[aid] = wav
            while len(self._clips) > self.keep:
                self._clips.popitem(last=False)
        return aid

    def pin(self, aid: str, wav: bytes) -> None:
        with self._lock:
            self._pinned[aid] = wav

    def get(self, aid: str):
        with self._lock:
            if aid in self._pinned:
                return self._pinned[aid]
            wav = self._clips.get(aid)
            if wav is not None:
                self._clips.move_to_end(aid)
            return wav


def multipart(fields: list) -> tuple:
    """(body, content type) for whisper-server's /inference: fields are
    (name, value bytes, filename or None)."""
    b = uuid.uuid4().hex
    body = b""
    for name, val, fn in fields:
        body += f"--{b}\r\n".encode()
        disp = f'Content-Disposition: form-data; name="{name}"'
        if fn:
            disp += f'; filename="{fn}"\r\nContent-Type: audio/wav'
        body += (disp + "\r\n\r\n").encode() + val + b"\r\n"
    body += f"--{b}--\r\n".encode()
    return body, f"multipart/form-data; boundary={b}"


def silent_wav(seconds: float = 1.0, rate: int = 16000) -> bytes:
    """A WAV of silence, to warm whisper up."""
    n = int(seconds * rate)
    data = b"\x00\x00" * n
    return (b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVEfmt "
            + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16)
            + b"data" + struct.pack("<I", len(data)) + data)


def clean_transcript(text: str) -> str:
    """whisper's text, minus the markers it writes for non-speech."""
    text = re.sub(r"\[(?:BLANK_AUDIO|MUSIC|NOISE|SILENCE|INAUDIBLE)[^\]]*\]|\((?:[^)]*)\)",
                  " ", text or "", flags=re.I)
    return re.sub(r"\s+", " ", text).strip()


class Whisper:
    """whisper-server as a child, restarted if it dies."""

    def __init__(self, model_path: str, port: int = WHISPER_PORT, binary: str = "whisper-server"):
        self.model_path = model_path
        self.port = port
        self.binary = binary
        self.proc = None
        self._lock = threading.Lock()
        self.stopping = False

    def start(self) -> None:
        with self._lock:
            if self.proc and self.proc.poll() is None:
                return
            log.info("starting whisper-server on :%d with %s", self.port, self.model_path)
            self.proc = subprocess.Popen(
                [self.binary, "-m", self.model_path, "--host", "127.0.0.1",
                 "--port", str(self.port), "-nt", "-l", "en"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.time() + 60
        while time.time() < deadline:
            try:
                self.transcribe(silent_wav(), "", timeout=30)   # loaded, and warm
                return
            except OSError:
                time.sleep(0.3)
        raise RuntimeError("whisper-server did not come up in 60s")

    def alive(self) -> bool:
        return bool(self.proc and self.proc.poll() is None)

    def supervise(self) -> None:
        while not self.stopping:
            time.sleep(2)
            if not self.stopping and not self.alive():
                log.warning("whisper-server exited (%s); restarting",
                            self.proc.returncode if self.proc else "?")
                try:
                    self.start()
                except Exception:
                    log.exception("whisper-server restart failed")

    def stop(self) -> None:
        self.stopping = True
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    def transcribe(self, wav: bytes, prompt: str, timeout: float = 60) -> str:
        fields = [("file", wav, "q.wav"), ("response_format", b"json", None),
                  ("language", b"en", None), ("temperature", b"0.0", None)]
        if prompt:
            fields.append(("prompt", prompt.encode(), None))
        body, ctype = multipart(fields)
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/inference", data=body,
                                     headers={"Content-Type": ctype})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return clean_transcript(json.loads(r.read()).get("text", ""))


class Speaker:
    """Kokoro, loaded once, synthesising on one long-lived thread.

    One at a time (it uses every core), and always on the same thread:
    onnxruntime's first run on any new thread costs about half a second
    more (measured: "On it." 0.25 s warm, 0.74 s on a fresh thread), and the
    HTTP server gives every request a fresh one."""

    def __init__(self, model: str, voices: str):
        from kokoro_onnx import Kokoro          # the voice venv's, not the bot's
        import soundfile
        import queue
        self._sf = soundfile
        self.kokoro = Kokoro(model, voices)
        self._jobs = queue.Queue()
        threading.Thread(target=self._work, daemon=True, name="kokoro").start()
        self.wav("Warming up.")

    def _work(self) -> None:
        while True:
            text, box, ready = self._jobs.get()
            try:
                box.append(self.kokoro.create(text, voice=VOICE, speed=SPEED, lang="en-us"))
            except Exception as e:      # handed back to the caller
                box.append(e)
            ready.set()

    def wav(self, text: str) -> tuple:
        box, ready = [], threading.Event()
        self._jobs.put((text, box, ready))
        if not ready.wait(60):
            raise RuntimeError("speech synthesis timed out")
        if isinstance(box[0], Exception):
            raise box[0]
        samples, rate = box[0]
        buf = io.BytesIO()
        self._sf.write(buf, samples, rate, format="WAV", subtype="PCM_16")
        return buf.getvalue(), len(samples) / rate


class Service:
    def __init__(self, whisper, speaker, store=None):
        self.whisper = whisper
        self.speaker = speaker
        self.store = store or AudioStore()
        self.acks = []

    def render_acks(self) -> None:
        for text in ACKS:
            wav, secs = self.speaker.wav(text)
            aid = uuid.uuid5(uuid.NAMESPACE_URL, f"silkworm-ack:{text}").hex[:16]
            self.store.pin(aid, wav)
            self.acks.append({"id": aid, "text": text, "seconds": round(secs, 2)})

    def stt(self, payload: dict) -> dict:
        t = time.time()
        wav = base64.b64decode(payload.get("audio") or "", validate=True)
        if wav[:4] != b"RIFF":
            raise ValueError("audio is not a WAV file")
        text = self.whisper.transcribe(wav, str(payload.get("prompt") or "")[:1000])
        return {"text": text, "ms": int((time.time() - t) * 1000)}

    def tts(self, payload: dict) -> dict:
        text = re.sub(r"\s+", " ", str(payload.get("text") or "")).strip()
        if not text:
            raise ValueError("nothing to say")
        if len(text) > TTS_MAX:
            raise ValueError(f"at most {TTS_MAX} characters at a time")
        t = time.time()
        wav, secs = self.speaker.wav(text)
        return {"id": self.store.put(wav), "seconds": round(secs, 2),
                "ms": int((time.time() - t) * 1000)}

    def handler(self):
        svc = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, code, obj):
                body = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/health":
                    return self._json(200, {"ok": svc.whisper.alive(), "whisper": svc.whisper.alive(),
                                            "kokoro": svc.speaker is not None,
                                            "model": os.path.basename(svc.whisper.model_path),
                                            "acks": len(svc.acks)})
                if self.path == "/acks":
                    return self._json(200, {"acks": svc.acks})
                m = re.fullmatch(r"/a/([0-9a-f]{8,32})\.wav", self.path)
                wav = svc.store.get(m.group(1)) if m else None
                if wav is None:
                    return self._json(404, {"error": "no such clip"})
                self.send_response(200)
                self.send_header("Content-Type", "audio/wav")
                self.send_header("Content-Length", str(len(wav)))
                self.send_header("Cache-Control", "private, max-age=3600")
                self.end_headers()
                self.wfile.write(wav)

            def do_POST(self):
                route = {"/stt": svc.stt, "/tts": svc.tts}.get(self.path)
                if route is None:
                    return self._json(404, {"error": "no such route"})
                try:
                    n = int(self.headers.get("Content-Length", 0))
                    if n > 8_000_000:
                        return self._json(413, {"error": "too large"})
                    out = route(json.loads(self.rfile.read(n) or b"{}"))
                except (ValueError, TypeError) as e:
                    return self._json(400, {"error": str(e)})
                except Exception as e:      # whisper down, Kokoro failed
                    log.exception("%s failed", self.path)
                    return self._json(503, {"error": str(e)})
                return self._json(200, out)
        return H


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--port", type=int, default=int(os.environ.get("SILKWORM_VOICE_PORT", DEFAULT_PORT)))
    ap.add_argument("--whisper-port", type=int, default=WHISPER_PORT)
    ap.add_argument("--model", default="small.en", help="whisper model: ggml-<model>.bin")
    ap.add_argument("--whisper-bin", default="whisper-server")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    models = os.path.join(CACHE, "models")
    started = time.time()
    whisper = Whisper(os.path.join(models, f"ggml-{a.model}.bin"), a.whisper_port, a.whisper_bin)
    whisper.start()
    speaker = Speaker(os.path.join(models, "kokoro-v1.0.onnx"),
                      os.path.join(models, "voices-v1.0.bin"))
    svc = Service(whisper, speaker)
    svc.render_acks()
    threading.Thread(target=whisper.supervise, daemon=True, name="whisper-supervisor").start()

    def bye(*_):
        whisper.stop()
        sys.exit(0)
    signal.signal(signal.SIGTERM, bye)
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), svc.handler())
    log.info("speech service on 127.0.0.1:%d (whisper %s, ready in %.1fs)",
             a.port, a.model, time.time() - started)
    try:
        srv.serve_forever()
    finally:
        whisper.stop()


if __name__ == "__main__":
    main()
