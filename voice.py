"""Talk mode's backend: one spoken question, one spoken answer, streamed.

The bot side of a voice turn, stdlib only. Speech itself -- whisper.cpp for
what you said, Kokoro for what Silkworm says -- runs in a separate local
service (speech_service.py, its own Python with its own packages, managed by
launchd as com.silkworm.voice). This module talks to it over loopback and
does everything else:

  - the vocabulary prompt whisper is given (project titles and the words the
    owner says to Silkworm), which in research cut noisy-audio word errors
    from 9.5% to 3.6%;
  - the instruction a spoken turn carries (VOICE_RULES): short, plain,
    sentences for the ear, a few words before reaching for a tool;
  - cutting the reply, as it streams in, into sentences and long sentences
    into clauses (Chunker), so the first sound comes as soon as the first
    sentence is written rather than when the turn ends;
  - a spoken line when a tool has been running quietly for a while
    (tool_line), so a long check is not silence;
  - the turn itself (VoiceTurn.run): transcribe, acknowledge, hand the text
    to the bot exactly as a dashboard message (the caller's `deliver`), and
    stream NDJSON events -- start, stt, ack, status, sentence, done;
  - its own voice heard back (is_echo, Spoken): a transcript that is what
    Silkworm just said aloud in that thread is dropped, never sent.

Nothing here posts to the thread or touches a store: the bot's ordinary
message path does, so a spoken question lands in the thread as a typed one.
"""

import base64
import difflib
import http.client
import io
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request
import uuid
import wave

log = logging.getLogger("silkworm.voice")

#: Where speech_service.py listens (loopback only).
DEFAULT_PORT = 8946
#: Where its whisper-server child listens (loopback only; the service's own).
WHISPER_PORT = 8947

#: Said by voice: what the turn is asked to do with its answer. Ahead of the
#: question in the turn's prompt only -- the thread, the task and the echo
#: carry what you said, nothing else.
VOICE_RULES = ("[Spoken by voice in Talk mode; your reply is read aloud. Answer for "
               "the ear: two or three short sentences, plain words, no markdown, "
               "lists, task ids or file paths. Lead with the answer. Before you use "
               "a tool, first say in a few words what you are about to check.]")

#: Words the owner says to Silkworm that whisper gets wrong without a hint.
VOCAB_WORDS = ("Silkworm, operator, dashboard, TestFlight, App Review, App Store, "
               "land, deploy, proposal, Needs you, sweep, worktree, Supabase")
#: Whisper's prompt is at most about 224 tokens; past that it is cut anyway.
VOCAB_MAX = 600

#: The audio Talk mode accepts: what the page's recorder makes.
SAMPLE_RATE = 16000
#: Longest question, in seconds: anything longer is a recording left running.
MAX_SECONDS = 60

#: Seconds a tool may run with nothing said before a status line is spoken.
STATUS_AFTER_S = 4.0
#: The most a turn says aloud, in pieces: a longer answer belongs in the
#: thread, where it lands anyway.
MAX_PIECES = 24
#: How often, while nothing else is said, the stream says it is waiting --
#: which is also how a page that has gone away is noticed (a write fails).
HEARTBEAT_S = 2.0
#: Sentences longer than this go to speech a clause at a time.
CLAUSE_AT = 90
#: A clause is cut only once it is at least this long ("Yes," stays whole).
CLAUSE_MIN = 25

#: (pattern, line): the first whose pattern matches "<tool> <command>" is said.
TOOL_SAYS = (
    (r"silkworm (tasks|status|inbox|operator)", "Checking the board."),
    (r"silkworm health", "Checking health."),
    (r"\bgit\b", "Looking at the code history."),
    (r"^Read\b", "Reading a file."),
    (r"^(Grep|Glob)\b", "Searching."),
    (r"^Web", "Looking that up."),
    (r"^(Task|Agent)\b", "Handing that to a helper."),
    (r"^Bash\b", "Running a check."),
)


#: How long what Silkworm said aloud in a thread is remembered, to know its
#: own voice when the microphone hears it back (is_echo) -- only for a page
#: that doesn't say what was sounding as you spoke (its `spoken`, which
#: knows when each line played and so is used instead whenever sent).
ECHO_WINDOW_S = 30.0
#: Of what was heard, at least this share of the words must be ones it just
#: said, in runs of two or more in order, for it to be its own voice...
ECHO_SHARE = 0.7
#: ...with at least this many in one run: "yes" after "Shall I land it? Yes,
#: ..." is you answering, not an echo.
ECHO_MIN_WORDS = 3
#: What the page may send as said-aloud lines: so many, each so long.
ECHO_PAGE_LINES = 60
ECHO_PAGE_CHARS = 600


def _words(text: str) -> list:
    return re.findall(r"[a-z0-9']+", str(text or "").lower().replace("\u2019", "'"))


def is_echo(heard: str, spoken) -> bool:
    """Whether `heard` (a transcript) is Silkworm's own voice: most of its
    words are, in runs, words of `spoken` (what was sounding as the
    utterance began, in order). Whisper drops and mishears words of a muffled
    echo, so it is a share, not an exact match; a short answer of yours
    ("yes", "stop that") never counts. Words alone can't tell you repeating
    one of its lines from its echo: that is what `spoken`'s timing is for."""
    h = _words(heard)
    if len(h) < ECHO_MIN_WORDS:
        return False
    said = _words(" ".join(str(x) for x in (spoken or []) if x))
    if not said:
        return False
    sm = difflib.SequenceMatcher(None, h, said, autojunk=False)
    runs = [b.size for b in sm.get_matching_blocks() if b.size >= 2]
    return bool(runs) and max(runs) >= ECHO_MIN_WORDS and sum(runs) / len(h) >= ECHO_SHARE


def page_spoken(lines) -> list:
    """What the page says it played lately (/api/talk's `spoken`), kept only
    as a short list of short strings. It can only make a transcript be
    dropped, never make anything be sent."""
    if not isinstance(lines, list):
        return []
    return [str(x)[:ECHO_PAGE_CHARS] for x in lines[-ECHO_PAGE_LINES:] if isinstance(x, str) and x.strip()]


class Spoken:
    """What was said aloud in each thread lately, for is_echo."""

    def __init__(self, window: float = ECHO_WINDOW_S, clock=time.monotonic):
        self.window = window
        self.clock = clock
        self._lock = threading.Lock()
        self._said: dict = {}            # key -> [(when, text)]

    def record(self, key: str, text: str) -> None:
        if not key or not text:
            return
        now = self.clock()
        with self._lock:
            kept = [(t, x) for t, x in self._said.get(key, []) if now - t <= self.window]
            kept.append((now, str(text)))
            self._said[key] = kept[-200:]
            for k in [k for k, v in self._said.items() if not v or now - v[-1][0] > self.window]:
                del self._said[k]

    def recent(self, key: str) -> list:
        now = self.clock()
        with self._lock:
            return [x for t, x in self._said.get(key, []) if now - t <= self.window]


def vocab_prompt(titles) -> str:
    """Whisper's prompt: the fixed words, then each project title once."""
    seen, words = set(), []
    for t in titles:
        t = re.sub(r"\s+", " ", str(t or "")).strip()
        if t and t.lower() not in seen:
            seen.add(t.lower())
            words.append(t)
    out = VOCAB_WORDS
    for w in words:
        if len(out) + len(w) + 2 > VOCAB_MAX - 1:
            break
        out += ", " + w
    return out + "."


def tool_line(name: str, tool_input) -> str:
    """The spoken line for a tool the turn is running."""
    cmd = tool_input.get("command", "") if isinstance(tool_input, dict) else ""
    probe = f"{name} {cmd}"
    for pat, say in TOOL_SAYS:
        if re.search(pat, name if pat.startswith("^") else probe):
            return say
    return "Working on it."


def check_wav(data: bytes) -> float:
    """Seconds of audio in a 16 kHz mono 16-bit WAV; ValueError, in words for
    the page, for anything else."""
    try:
        with wave.open(io.BytesIO(data)) as w:
            rate, chans, width, frames = (w.getframerate(), w.getnchannels(),
                                          w.getsampwidth(), w.getnframes())
    except (wave.Error, EOFError) as e:
        raise ValueError(f"not a WAV file ({e})")
    if (rate, chans, width) != (SAMPLE_RATE, 1, 2):
        raise ValueError(f"send 16 kHz mono 16-bit WAV, not {rate} Hz, "
                         f"{chans} channel(s), {width * 8}-bit")
    seconds = frames / rate
    if seconds <= 0:
        raise ValueError("the recording is empty")
    if seconds > MAX_SECONDS:
        raise ValueError(f"the recording is {seconds:.0f}s; the most is {MAX_SECONDS}s")
    return seconds


#: Where a sentence may be cut: after a comma, semicolon, colon or dash --
#: and after a closing quote or bracket that follows one (`"Talk Mode," since`)
#: -- or before a spaced dash.
_CLAUSE_CUT = re.compile(r"(?<=[,;:—])\s+|(?<=[,;:—][\"'”’)\]])\s+|\s+(?=[–—-]\s)")


def clauses(sentence: str, longest: int = CLAUSE_AT, shortest: int = CLAUSE_MIN) -> list:
    """A long sentence, cut at commas, semicolons, colons and dashes into
    pieces up to about `longest` characters. Synthesis takes about a fifth
    of the audio's length, so a six-second sentence holds its first sound
    back over a second; its first clause, a third of that. A piece shorter
    than `shortest` takes the next clause too, and a clause with nowhere to
    cut stays whole however long."""
    sentence = sentence.strip()
    if len(sentence) <= longest:
        return [sentence] if sentence else []
    out, cur = [], ""
    for part in _CLAUSE_CUT.split(sentence):
        part = part.strip()
        if not part:
            continue
        if cur and len(cur) >= shortest and len(cur) + 1 + len(part) > longest:
            out.append(cur)
            cur = part
        else:
            cur = f"{cur} {part}".strip()
    if cur:
        out.append(cur)
    return out


#: A sentence: up to an end mark (and any closing quote or bracket) that is
#: followed by space, or a paragraph break. A decimal point ("2.5") and an
#: abbreviation stuck to the next word are not ends.
_SENT_END = re.compile(r"[.!?]+[\"')\]]*(?=\s)|\n\s*\n")
#: What ends before a "sentence end" that is not one: a list marker ("1.").
_NOT_A_SENTENCE = re.compile(r"\s*(?:\d+|[A-Za-z])[.)]")
#: Markup and tool-call text that is never to be read aloud (a turn that
#: writes a tool call as text, or quotes HTML), and file paths, said as
#: "a file" (the rules ask for none).
_TAG = re.compile(r"</?[A-Za-z][\w:-]*(?:\s[^<>]*)?/?>")
_PATH = re.compile(r"(?<![\w/])(?:~|\.{1,2})?(?:/[\w.@+-]+){2,}/?")
#: Longest piece handed to speech in one go (the service takes 600 chars).
PIECE_MAX = 300


def _outside_markup(text: str, depth: int) -> tuple:
    """`text` without whatever sits inside tags -- `<invoke ...>cat x</invoke>`
    says nothing -- given `depth` tags already open from earlier text; and
    the depth after it, for the next piece (a block can span sentences)."""
    kept, at = [], 0
    for m in _TAG.finditer(text):
        if depth == 0:
            kept.append(text[at:m.start()])
        tag = m.group()
        if tag.startswith("</"):
            depth = max(0, depth - 1)
        elif not tag.endswith("/>"):
            depth += 1
        at = m.end()
    if depth == 0:
        kept.append(text[at:])
    return " ".join(kept), depth


def _speakable(text: str) -> str:
    """Markdown and code marks the turn was told not to use, dropped if it
    used them anyway: no one wants to hear "asterisk asterisk"."""
    text = _TAG.sub(" ", text)
    text = _PATH.sub("a file", text)
    text = re.sub(r"`+", "", text)
    text = re.sub(r"\*\*|__|(?<!\w)[*_](?=\w)|(?<=\w)[*_](?!\w)", "", text)
    text = re.sub(r"^\s*(?:#+|[-*•]|\d+[.)])\s+", "", text, flags=re.M)
    text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    return re.sub(r"\s+", " ", text).strip()


class Chunker:
    """The reply's text as it streams in, out as pieces to speak.

    feed(delta) returns the pieces the new text completes: whole sentences,
    a long one a clause at a time. flush() returns what is left -- at the
    end of the turn, or as a tool starts (the turn said what it is about to
    check and stopped there; that is to be heard now, not after the tool)."""

    def __init__(self, longest: int = CLAUSE_AT):
        self.buf = ""
        self.longest = longest
        self.depth = 0              # markup tags open (_outside_markup)

    def feed(self, delta: str) -> list:
        self.buf += delta or ""
        out, start = [], 0
        for m in _SENT_END.finditer(self.buf):
            piece = self.buf[start:m.end()]
            if _NOT_A_SENTENCE.fullmatch(piece.strip()) and m.group().strip():
                continue                      # "1." opens a list item
            out += self._pieces(piece)
            start = m.end()
        self.buf = self.buf[start:]
        return out

    def flush(self) -> list:
        rest, self.buf = self.buf, ""
        return self._pieces(rest)

    def _pieces(self, text: str) -> list:
        text, self.depth = _outside_markup(text, self.depth)
        said = _speakable(text)
        if not re.search(r"[A-Za-z0-9]", said):
            return []
        out = []
        for piece in clauses(said, self.longest):
            # A clause with nowhere to cut, past what speech takes at once:
            # cut between words rather than lose it.
            while len(piece) > PIECE_MAX:
                cut = piece.rfind(" ", 0, PIECE_MAX)
                cut = cut if cut > 0 else PIECE_MAX
                out.append(piece[:cut].strip())
                piece = piece[cut:].strip()
            if piece:
                out.append(piece)
        return out


class SpeechError(Exception):
    """The speech service is not there, or refused."""


class Speech:
    """Client of speech_service.py on loopback."""

    def __init__(self, port: int = DEFAULT_PORT, timeout: float = 30.0):
        self.base = f"http://127.0.0.1:{port}"
        self.timeout = timeout

    def _call(self, path: str, payload=None, timeout=None):
        data = None if payload is None else json.dumps(payload).encode()
        req = urllib.request.Request(self.base + path, data=data,
                                     headers={"Content-Type": "application/json"},
                                     method="GET" if payload is None else "POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as r:
                body = r.read()
                return body if path.startswith("/a/") else json.loads(body)
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")[:300]
            raise SpeechError(f"speech service refused {path}: {e.code} {detail}")
        except (OSError, ValueError, http.client.HTTPException) as e:
            raise SpeechError(f"speech service unreachable on {self.base} ({e}) -- "
                              "is com.silkworm.voice running? silkworm voice status")

    def health(self) -> dict:
        return self._call("/health", timeout=3)

    def stt(self, wav: bytes, prompt: str = "") -> str:
        out = self._call("/stt", {"audio": base64.b64encode(wav).decode(), "prompt": prompt})
        return str(out.get("text") or "").strip()

    def tts(self, text: str) -> dict:
        """{id, seconds}: the clip, kept by the service for a while."""
        out = self._call("/tts", {"text": text})
        if not isinstance(out, dict) or not re.fullmatch(r"[0-9a-f]{8,32}", str(out.get("id"))):
            raise SpeechError(f"speech service answered /tts with no clip: {str(out)[:200]}")
        return out

    def acks(self) -> list:
        """[{id, text, seconds}]: the pre-rendered acknowledgements."""
        return list(self._call("/acks", timeout=5).get("acks") or [])

    def audio(self, aid: str) -> bytes:
        if not re.fullmatch(r"[0-9a-f]{8,32}", aid or ""):
            raise SpeechError("no such clip")
        return self._call(f"/a/{aid}.wav", timeout=10)


def audio_url(aid: str) -> str:
    """Where the page fetches a clip: the bot's own route, which asks the
    speech service (bot.handle_voice_audio)."""
    return f"/voice/audio/{aid}.wav"


class VoiceTurn:
    """One spoken round trip. Built per request; `stop` (the cancel route,
    or the page hanging up) ends it within about a second."""

    #: grace before SIGKILL when a turn is stopped: a cancel says "now".
    STOP_GRACE_S = 0.8

    def __init__(self, speech, emit, clock=time.monotonic, on_spoken=None):
        self.id = uuid.uuid4().hex[:12]
        # Called with each line's text as it goes to the page to be played
        # (the bot's Spoken memory, for is_echo on the next turn).
        self.on_spoken = on_spoken
        self.speech = speech
        self._emit = emit
        self.clock = clock
        self.t0 = clock()
        self.cancelled = threading.Event()
        self.handle = None              # the claude run's RunHandle, once started
        self._hlock = threading.Lock()
        self.timings: dict = {}
        self._said_at = None            # when something was last given to speak
        self._tool = None               # (name, input) of the latest tool, unsaid
        self._lines: list = []          # (kind, text), in order, to synthesise
        self._cv = threading.Condition()
        self._closed = False
        self.spoken = 0                 # sentences given to speak
        self.reply_text = ""

    # -- clock and events -------------------------------------------------
    def ms(self) -> int:
        return int((self.clock() - self.t0) * 1000)

    def mark(self, name: str) -> None:
        self.timings.setdefault(name, self.ms())

    def emit(self, obj: dict) -> None:
        obj.setdefault("ms", self.ms())
        if obj.get("audio") and obj.get("text") and self.on_spoken:
            try:
                self.on_spoken(obj["text"])
            except Exception:             # remembering it must never cost the turn
                log.exception("voice %s: on_spoken failed", self.id)
        try:
            ok = self._emit(obj)
        except (OSError, ValueError):     # the connection, closed under it
            ok = False
        if ok is False and not self.cancelled.is_set():
            # The page hung up: barge-in, or the tab closed. Stop the turn.
            log.info("voice %s: the page hung up; stopping", self.id)
            self.stop()

    # -- stopping ---------------------------------------------------------
    def attach(self, handle) -> None:
        """The run started (handle_prompt's on_start). A cancel that came
        before it stops it at once."""
        with self._hlock:
            self.handle = handle
        self.mark("turn_started")
        if self.cancelled.is_set():
            threading.Thread(target=handle.stop, kwargs={"grace": self.STOP_GRACE_S},
                             daemon=True, name="voice-stop").start()

    def stop(self) -> None:
        """Cancel: no more speech, and the run stopped (SIGTERM, SIGKILL
        after STOP_GRACE_S). Returns at once; the run dies within a second."""
        self.cancelled.set()
        with self._hlock:
            h = self.handle
        if h is not None:
            threading.Thread(target=h.stop, kwargs={"grace": self.STOP_GRACE_S},
                             daemon=True, name="voice-stop").start()
        with self._cv:
            self._lines.clear()
            self._cv.notify_all()

    # -- what the turn says -------------------------------------------------
    def _say(self, kind: str, text: str) -> None:
        if self.cancelled.is_set() or not text:
            return
        with self._cv:
            if self.spoken > MAX_PIECES:
                return
            if kind == "sentence" and self.spoken == MAX_PIECES:
                kind, text = "status", "There's more in the thread."
            self._said_at = self.clock()
            self._lines.append((kind, text))
            self.spoken += 1 if kind == "sentence" or self.spoken == MAX_PIECES else 0
            self._cv.notify_all()

    def on_text(self, delta: str) -> None:
        self.mark("first_text")
        self.reply_text += delta
        for piece in self.chunker.feed(delta):
            self.mark("first_sentence_text")
            self._say("sentence", piece)

    def on_activity(self, name: str, tool_input) -> None:
        self.mark("first_tool")
        # What it said it would check is heard before the tool runs.
        for piece in self.chunker.flush():
            self._say("sentence", piece)
        with self._cv:
            self._tool = (name, tool_input)
            # Four seconds of the tool's silence, not of the thinking before it.
            self._said_at = max(self._said_at or 0.0, self.clock())

    def _status_tick(self) -> None:
        """A tool has run STATUS_AFTER_S with nothing said: say what it is."""
        with self._cv:
            if (self._tool is None or self._said_at is None
                    or self.clock() - self._said_at < STATUS_AFTER_S):
                return
            name, inp = self._tool
            self._tool = None
        self._say("status", tool_line(name, inp))

    def _synth(self) -> None:
        while True:
            with self._cv:
                while not self._lines and not self._closed and not self.cancelled.is_set():
                    self._cv.wait(0.25)
                if self.cancelled.is_set() or (self._closed and not self._lines):
                    return
                kind, text = self._lines.pop(0)
            started = self.clock()
            try:
                clip = self.speech.tts(text)
            except Exception as e:        # one line lost, never the rest
                log.warning("voice %s: tts failed: %s", self.id, e)
                self.emit({"stage": "error", "error": str(e)[:300]})
                continue
            self.timings.setdefault("first_tts_ms", int((self.clock() - started) * 1000))
            if self.cancelled.is_set():
                return
            self.emit({"stage": kind, "text": text, "audio": audio_url(clip["id"]),
                       "seconds": clip.get("seconds")})
            if kind == "sentence":
                self.mark("first_sentence_audio")

    # -- the round trip -------------------------------------------------
    def run(self, wav: bytes, *, vocab: str, deliver, acks=None, spoken=None) -> dict:
        """Transcribe `wav`, acknowledge, and run the text as a message:
        deliver(text, hooks) sends it the ordinary way (the bot's
        deliver_web_message) and returns {ok, key, ref} or {ok: False,
        error}; `hooks` are what handle_prompt calls as the turn runs, and
        hooks["done"] is set when it is over. Returns the timings.

        `spoken`: what was said aloud in this thread lately. A transcript
        that is that (is_echo) is Silkworm hearing itself: it is answered
        with an "echo" line instead of "stt", and nothing is sent."""
        self.chunker = Chunker()
        self.emit({"stage": "start", "id": self.id})
        try:
            text = self.speech.stt(wav, vocab)
        except SpeechError as e:
            return self._finish(error=str(e))
        self.mark("stt_done")
        if text and is_echo(text, spoken):
            log.info("voice %s: heard its own voice back; dropped: %r", self.id, text[:200])
            self.emit({"stage": "echo", "text": text})
            return self._finish(error="heard itself")
        self.emit({"stage": "stt", "text": text})
        if not text or not re.search(r"\w", text) or self.cancelled.is_set():
            return self._finish(error="" if self.cancelled.is_set() else "heard nothing")
        if acks:
            ack = acks[sum(map(ord, text)) % len(acks)]
            self.emit({"stage": "ack", "text": ack.get("text", ""),
                       "audio": audio_url(ack["id"]), "seconds": ack.get("seconds")})
            self.mark("ack_sent")
        self._said_at = self.clock()     # the ack counts as having said something

        synth = threading.Thread(target=self._synth, daemon=True, name="voice-tts")
        synth.start()
        done = threading.Event()
        hooks = {"prefix": VOICE_RULES, "on_text": self.on_text,
                 "on_activity": self.on_activity, "on_start": self.attach,
                 "done": done, "voice": self.id}
        if self.cancelled.is_set():
            # Hung up as the ack went: nothing is sent, nothing runs.
            self._close(synth)
            return self._finish()
        try:
            answer = deliver(text, hooks) or {}
        except Exception as e:
            log.exception("voice %s: sending the message failed", self.id)
            answer = {"ok": False, "error": f"the bot failed sending it ({e})"}
        if not answer.get("ok"):
            done.set()
            self._close(synth)
            return self._finish(error=str(answer.get("error") or "could not send it"))
        self.emit({"stage": "sent", "key": answer.get("key"), "ref": answer.get("ref")})
        beat = self.clock()
        while not done.wait(0.25):
            if self.cancelled.is_set():
                # Stopped: the run ends within a second; don't wait on its
                # wrapping up (the thread's reply, the summary).
                break
            self._status_tick()
            if self.clock() - beat >= HEARTBEAT_S:
                # Queued behind another turn, or a long quiet tool: the page
                # hears it is still going, and a page gone is noticed here.
                beat = self.clock()
                self.emit({"stage": "wait"})
        self.mark("turn_done")
        if not self.cancelled.is_set():
            for piece in self.chunker.flush():
                self._say("sentence", piece)
            if not self.spoken:
                self._say("sentence", "I didn't get a spoken answer. The thread has what happened.")
        self._close(synth)
        return self._finish()

    def _close(self, synth) -> None:
        with self._cv:
            self._closed = True
            self._cv.notify_all()
        synth.join(60)
        self.mark("all_audio_ready")

    def _finish(self, error: str = "") -> dict:
        self.timings["cancelled"] = self.cancelled.is_set()
        self.timings["total"] = self.ms()
        done = {"stage": "done", "timings": dict(self.timings)}
        if error:
            done["error"] = error
        self.emit(done)
        log.info("voice %s timings %s%s", self.id, json.dumps(self.timings),
                 f" error={error}" if error else "")
        return self.timings


class Turns:
    """Voice turns under way, by id, for the cancel route."""

    def __init__(self):
        self._lock = threading.Lock()
        self._turns: dict = {}

    def add(self, turn: VoiceTurn) -> None:
        with self._lock:
            self._turns[turn.id] = turn

    def remove(self, turn: VoiceTurn) -> None:
        with self._lock:
            self._turns.pop(turn.id, None)

    def cancel(self, tid: str) -> bool:
        with self._lock:
            turn = self._turns.get(tid)
        if turn is None:
            return False
        turn.stop()
        return True


# --- Talk reports: what the phone's debug overlay sends back ---------------
#
# The dashboard's Talk view (visualizer.py, talkReport) keeps, per turn, when
# each line reached the phone (ms after the utterance was sent) and the bot's
# own timings; /api/talk-report appends each report as a line of
# logs/talk-reports.jsonl. `silkworm voice report` reads them back.

#: The largest report kept (a report holds at most 50 turns).
TALK_REPORT_MAX = 200_000


def clean_talk_report(report) -> dict:
    """A report as /api/talk-report keeps it, or {} if it isn't one: a JSON
    object of at most TALK_REPORT_MAX bytes with a list of turns."""
    if not isinstance(report, dict) or not isinstance(report.get("turns", []), list):
        return {}
    try:
        size = len(json.dumps(report))
    except (TypeError, ValueError):
        return {}
    if size > TALK_REPORT_MAX:
        return {}
    return report


def _num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _median(xs: list):
    xs = sorted(x for x in xs if _num(x))
    if not xs:
        return None
    m = len(xs) // 2
    return xs[m] if len(xs) % 2 else (xs[m - 1] + xs[m]) / 2


def summarize_talk_reports(reports: list) -> dict:
    """Medians across the answered turns of `reports`, each from when the
    utterance was sent: when the first clip (the ack) and the reply's first
    sentence were heard on the phone, how much of each the mini took (its
    ack_sent and first_sentence_audio) and the rest -- the tailnet, upload and
    playback; and the reply heard after you stopped talking (plus the quiet
    the detector waits). Counts of false starts, starts while it spoke,
    barge-ins, Stop taps, its own voice dropped, sound dropped while it
    spoke; the mic's level while it spoke (the median report's 90th
    percentile, and the loudest), and whether talking over it was on. Each
    report holds only the turns since the last one sent."""
    reports = [r for r in reports if isinstance(r, dict)]
    turns, rtt = [], []
    counts = {"utterances": 0, "heardNothing": 0, "startsWhileSpeaking": 0, "bargeIns": 0,
              "stops": 0, "echoes": 0, "heardWhileSpeaking": 0, "wentOn": 0}
    routes, phones = set(), set()
    bleed_p90, bleed_max, barge = [], [], {"on": 0, "blocked": []}
    for r in reports:
        c = r.get("counts") if isinstance(r.get("counts"), dict) else {}
        for k in counts:
            if isinstance(c.get(k), int) and not isinstance(c.get(k), bool):
                counts[k] += c[k]
        rtt += [x for x in (r.get("rtt") if isinstance(r.get("rtt"), list) else []) if _num(x)]
        if r.get("route"):
            routes.add(str(r["route"]))
        # How loud the reply was in the mic while it spoke (talkBleedStats),
        # and whether talking over it was on (and if not, why not).
        b = r.get("bleed") if isinstance(r.get("bleed"), dict) else {}
        if _num(b.get("p90")):
            bleed_p90.append(b["p90"])
        if _num(b.get("max")):
            bleed_max.append(b["max"])
        bi = r.get("bargeIn") if isinstance(r.get("bargeIn"), dict) else {}
        if bi.get("on") is True:
            barge["on"] += 1
        if bi.get("blocked") and str(bi["blocked"]) not in barge["blocked"]:
            barge["blocked"].append(str(bi["blocked"])[:100])
        env = r.get("env") if isinstance(r.get("env"), dict) else {}
        phones.add("home-screen app" if env.get("standalone") else "Safari" if env else "?")
        turns += [t for t in (r.get("turns") if isinstance(r.get("turns"), list) else []) if isinstance(t, dict)]
    answered = [t for t in turns if t.get("outcome") == "answered"]
    ack, ack_net, reply, mini, net, after = [], [], [], [], [], []
    for t in answered:
        sv = t.get("server") if isinstance(t.get("server"), dict) else {}
        h, rp = t.get("heardAfterMs"), t.get("replyHeardMs")
        if _num(h):
            ack.append(h)
            if _num(sv.get("ack_sent")):
                ack_net.append(h - sv["ack_sent"])
        if _num(rp):
            reply.append(rp)
            if _num(t.get("endMs")):
                after.append(rp + t["endMs"])
            if _num(sv.get("first_sentence_audio")):
                mini.append(sv["first_sentence_audio"])
                net.append(rp - sv["first_sentence_audio"])
    return {"reports": len(reports), "turns": len(turns), "answered": len(answered),
            "routes": sorted(routes), "where": sorted(phones), "counts": counts,
            "rtt_ms": _median(rtt), "ack_heard_ms": _median(ack), "ack_network_ms": _median(ack_net),
            "reply_heard_ms": _median(reply), "reply_heard_after_you_stopped_ms": _median(after),
            "mini_first_audio_ms": _median(mini), "network_and_playback_ms": _median(net),
            "bleed_p90": _median(bleed_p90), "bleed_max": max(bleed_max) if bleed_max else None,
            "barge_in": barge,
            "outcomes": {o: sum(1 for t in turns if t.get("outcome") == o)
                         for o in sorted({str(t.get("outcome")) for t in turns})}}
