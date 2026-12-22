"""Slack switched off (SLACK_ENABLED=0): the dashboard is the whole interface.

The end-to-end check boots bot.py for real, as a process, in a scratch home,
with the switch off and every outbound HTTPS connection sent to a trap proxy
(HTTPS_PROXY) that records which host it was for. It then does what the
owner does from the dashboard -- starts a thread with a message -- and a
stand-in `claude` replies and delivers a file. It passes only when the reply
came, the file is the thread's (archived, recorded, kept as the only copy),
the daily digest posted into a dashboard thread of its own, a push went to
the subscribed push service, and not one connection was for Slack.

The rest are unit checks of the parts: the local client, the notes, the
switch's reading, the CLI's status and the out-of-band alert.
"""

from harness import *  # noqa: F401,F403

import base64
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

#: A `claude` that answers one turn: names its session, writes a file into
#: the outbox its system prompt names, and replies. Stdlib only.
FAKE_CLAUDE = r'''
import json, re, sys
args = sys.argv[1:]
sid = "sid-fake"
if "--session-id" in args:
    sid = args[args.index("--session-id") + 1]
if "--resume" in args:
    sid = args[args.index("--resume") + 1]
system = args[args.index("--append-system-prompt") + 1] if "--append-system-prompt" in args else ""
# As the real CLI reads its input: all of stdin as the prompt, or with
# --input-format stream-json (a conversation's turn) one JSON line per
# message, stdin staying open until the bot closes it after the result.
streaming = "--input-format" in args and args[args.index("--input-format") + 1] == "stream-json"
first = sys.stdin.readline() if streaming else sys.stdin.read()
print(json.dumps({"type": "system", "subtype": "init", "session_id": sid}), flush=True)
m = re.search(r"copy it into (\S+) and", system)
if m:
    import pathlib
    out = pathlib.Path(m.group(1))
    out.mkdir(parents=True, exist_ok=True)
    (out / "result.txt").write_text("the delivered file\n")
print(json.dumps({"type": "result", "result": "the fake reply", "session_id": sid,
                  "total_cost_usd": 0.001, "duration_ms": 5, "num_turns": 1}), flush=True)
if streaming:
    sys.stdin.read()                # until the bot closes the input
'''


class TrapProxy:
    """An HTTP proxy that lets nothing through: it records the host of every
    request (CONNECT host:port, or an absolute URL's host) and refuses it."""

    def __init__(self):
        self.hosts: list[str] = []
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(50)
        self.port = self.sock.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self._stop = False
        threading.Thread(target=self._serve, daemon=True, name="trap-proxy").start()

    def _serve(self):
        while not self._stop:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            try:
                conn.settimeout(5)
                head = conn.recv(4096).decode("latin-1", "replace")
                first = head.split("\r\n", 1)[0].split(" ")
                if len(first) >= 2:
                    target = first[1]
                    host = (target.split("//", 1)[-1].split("/", 1)[0]).split(":")[0]
                    self.hosts.append(host.lower())
                conn.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
            except OSError:
                pass
            finally:
                conn.close()

    def close(self):
        self._stop = True
        self.sock.close()


def _p256dh() -> str:
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives import serialization
    key = ec.generate_private_key(ec.SECP256R1())
    raw = key.public_key().public_bytes(serialization.Encoding.X962,
                                        serialization.PublicFormat.UncompressedPoint)
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _call(port: int, path: str, payload: dict, timeout: float = 20.0) -> dict:
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}",
                                 data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as resp:
        return json.loads(resp.read() or b"{}")


def _until(fn, secs: float = 60.0):
    end = time.time() + secs
    last = None
    while time.time() < end:
        try:
            last = fn()
            if last:
                return last
        except Exception:                       # noqa: BLE001 - not yet
            pass
        time.sleep(0.3)
    return last


def test_a_dashboard_turn_end_to_end_with_slack_off():
    import smoke
    import threadnotes
    print("\nSLACK_ENABLED=0: bot.py boots, and a dashboard turn runs end to end with no Slack")
    home = Path(tempfile.mkdtemp(prefix="silkworm-slackoff-"))
    trap = TrapProxy()
    port, viz = smoke.spare_port(), smoke.spare_port()
    fake = home / "fake-claude"
    fake.write_text(f"#!{sys.executable}\n" + FAKE_CLAUDE)
    fake.chmod(0o755)
    (home / "workspace").mkdir()
    env = smoke.boot_env(home, "http://127.0.0.1:9/api/", port, viz)
    env.pop("SILKWORM_OFFLINE")                   # not the stand-in: the switch
    env.pop("SILKWORM_SLACK_API")
    env.update({
        "SLACK_ENABLED": "0",
        # Still in .env, untouched, as the owner's would be: Slack off uses none.
        "SLACK_BOT_TOKEN": "xoxb-still-here-not-used",
        "SLACK_APP_TOKEN": "xapp-still-here-not-used",
        "CLAUDE_BIN": str(fake), "CLAUDE_CWD": str(home / "workspace"),
        # Due at once, a few seconds after boot: after the push subscription
        # below is in, so its notification has somewhere to go.
        "DIGEST_AT": "00:00", "DIGEST_SETTLE_S": "8",
        # Every connection out goes to the trap, which names its host.
        "HTTPS_PROXY": trap.url, "https_proxy": trap.url,
        "HTTP_PROXY": trap.url, "http_proxy": trap.url,
        "NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost",
    })
    (home / ".env").write_text(f"APPROVAL_PORT={port}\nSLACK_ENABLED=0\n")
    err = home / "bot.err.log"
    bot = None
    try:
        with open(home / "bot.log", "wb") as so, open(err, "wb") as se:
            bot = subprocess.Popen([sys.executable, str(BASE / "bot.py")], cwd=str(home),
                                   env=env, stdin=subprocess.DEVNULL, stdout=so, stderr=se,
                                   start_new_session=True)
        st, why = smoke._wait(bot, lambda: (lambda s: s if s.get("online") else None)(
            _call(port, "/status", {}, 2.0)), smoke.BOOT_TIMEOUT_S)
        check("bot.py boots with SLACK_ENABLED=0", bool(st), why + "\n" + smoke.tail(err))
        if not st:
            return
        check("/status reports Slack as off, not down",
              (st.get("slack") or {}).get("enabled") is False
              and (st.get("slack") or {}).get("off") is True, st.get("slack"))
        # A push subscription, as the dashboard's Enable notifications makes.
        sub = {"endpoint": "https://web.push.apple.com/QSLACKOFF",
               "keys": {"p256dh": _p256dh(),
                        "auth": base64.urlsafe_b64encode(os.urandom(16)).rstrip(b"=").decode()}}
        r = _call(port, "/push", {"action": "subscribe", "subscription": sub})
        check("a push subscription is taken", r.get("ok"), r)

        # The owner starts a thread from the dashboard.
        sent = _call(port, "/web-message", {"new": True, "text": "hello from the dashboard"})
        check("the dashboard's message starts a thread with no Slack", sent.get("ok")
              and str(sent.get("key", "")).count(":") == 1, sent)
        key = sent.get("key") or ""

        def finished():
            s = _call(port, "/thread-state", {"key": key}, 5.0)
            return s if any(t.get("state") == "done" for t in s.get("turns") or []) else None
        state = _until(finished, 60)
        check("its turn ran and finished", bool(state), state)
        sessions = json.loads((home / "sessions.json").read_text())
        entry = sessions.get(key) or {}
        tasks = json.loads((home / "tasks.json").read_text())
        recs = tasks.get("tasks", tasks) if isinstance(tasks, dict) else {}
        turn = [t for t in (recs.values() if isinstance(recs, dict) else recs)
                if isinstance(t, dict) and t.get("thread") == key]
        check("the reply is the turn's", any((t.get("result") or {}).get("text") == "the fake reply"
                                             for t in turn), turn)
        out = [f for f in entry.get("files") or [] if f.get("direction") == "out"]
        check("the delivered file is the thread's: archived, recorded, on disk",
              len(out) == 1 and Path(out[0]["path"]).is_file()
              and out[0]["name"] == "result.txt", out)
        check("and recorded as never sent to Slack, so retention keeps the only copy",
              bool(out) and out[0].get("uploaded") is False
              and "-unsent-" in Path(out[0]["path"]).name, out)

        # The digest (DIGEST_AT=00:00, 8s after boot): a dashboard thread of its own.
        def digest_thread():
            ss = json.loads((home / "sessions.json").read_text())
            return next((k for k, v in ss.items() if (v.get("title") or "").startswith("Daily digest")), None)
        dkey = _until(digest_thread, 30)
        check("the daily digest posted into a dashboard thread of its own", bool(dkey),
              smoke.tail(err))
        notes = threadnotes.read(home, dkey or "x:1")
        check("its text is that thread's note, which the dashboard draws",
              len(notes) == 1 and len(notes[0]["text"]) > 20, notes)

        # Pushes: the reply's and the digest's, to the push service.
        pushes = _until(lambda: [h for h in trap.hosts if h.endswith("push.apple.com")]
                        if len([h for h in trap.hosts if h.endswith("push.apple.com")]) >= 2
                        else None, 30)
        check("a push went out for the reply and the digest", bool(pushes) and len(pushes) >= 2,
              trap.hosts)
        log = (home / "bot.err.log").read_text(errors="replace") + \
            (home / "bot.log").read_text(errors="replace")
        check("the bot says Slack is off", "Slack is off (SLACK_ENABLED=0)" in log, log[-2000:])
    finally:
        smoke._stop(bot)
        trap.close()
        slack = [h for h in trap.hosts if "slack" in h]
        check("not one connection was for Slack", not slack, trap.hosts)
        import shutil
        shutil.rmtree(home, ignore_errors=True)


# --- the parts ---------------------------------------------------------------------

def test_switch_reading():
    import localslack
    print("\nSLACK_ENABLED: on unless it says off")
    check("unset is on", localslack.enabled(None) and localslack.enabled(""))
    check("1 / true / anything else is on", localslack.enabled("1") and localslack.enabled("yes"))
    check("0 / false / no / off are off",
          not any(localslack.enabled(v) for v in ("0", "false", "No", " OFF ")))


def test_local_client_answers_locally_and_notes():
    import localslack
    import threadnotes
    print("\nthe local client: Slack's shapes, no network, and the dashboard's notes")
    with tempfile.TemporaryDirectory() as d:
        c = localslack.Client(notes_root=d, live=False)
        check("auth.test answers as the local bot", c.auth_test()["user_id"] == localslack.LOCAL_USER)
        top = c.chat_postMessage(channel="D0LOCAL", text="*Digest* <https://x.invalid|link> :rocket:")
        key = f"D0LOCAL:{top['ts']}"
        r = c.chat_postMessage(channel="D0LOCAL", thread_ts=top["ts"], text="second")
        check("each post gets a fresh, increasing ts", float(r["ts"]) > float(top["ts"]))
        c.chat_update(channel="D0LOCAL", ts=r["ts"], text="second, edited")
        with localslack.quiet():
            c.chat_postMessage(channel="D0LOCAL", thread_ts=top["ts"], text="a turn's reply")
        notes = threadnotes.read(d, key)
        check("posts are the thread's notes; an edit folds in; quiet posts are not",
              [n["text"] for n in notes] == ["*Digest* <https://x.invalid|link> :rocket:",
                                             "second, edited"], notes)
        page = threadnotes.for_page(d, key)
        check("the page gets them as Markdown", page[0]["text"] == "**Digest** [link](https://x.invalid) 🚀",
              page[0]["text"])
        c.chat_delete(channel="D0LOCAL", ts=r["ts"])
        check("a removal removes it", len(threadnotes.read(d, key)) == 1)
        check("history reads are empty: no Slack-history recovery",
              c.conversations_replies(channel="D0LOCAL", ts=top["ts"])["messages"] == [])
        up = c.files_upload_v2(channel="D0LOCAL", thread_ts=top["ts"], file=__file__, title="x")
        check("an upload is answered without the network", up.get("ok") is True)
        check("every call went to the local stand-in",
              {"auth.test", "chat.postMessage", "chat.update", "chat.delete",
               "conversations.replies", "files.upload"} <= set(c.local_calls), c.local_calls)


def test_notes_files_are_confined_and_tolerant():
    import threadnotes
    print("\nthread notes: one file per real key, a bad line costs only itself")
    with tempfile.TemporaryDirectory() as d:
        check("no file for a non-key", threadnotes.path_for(d, "../../etc:1") is None
              and threadnotes.add(d, "../x", "hi") == "")
        threadnotes.add(d, "C1:1.0", "one")
        p = threadnotes.path_for(d, "C1:1.0")
        with open(p, "a") as f:
            f.write("{not json\n")
        threadnotes.add(d, "C1:1.0", "two")
        check("a torn line is skipped", [n["text"] for n in threadnotes.read(d, "C1:1.0")] == ["one", "two"])


def test_bot_wiring_is_switched():
    import ast
    print("\nbot.py: the switch stops Socket Mode, the board, backfill; turn output stays quiet")
    src = (BASE / "bot.py").read_text()
    tree = ast.parse(src)
    main = next(n for n in tree.body if isinstance(n, ast.If)
                and "__main__" in ast.unparse(n.test))
    body = ast.unparse(main)
    off = body.index("if not SLACK_ENABLED:\n        log.warning('Slack is off")
    check("with Slack off the main thread waits before Socket Mode starts",
          off < body.index("SocketModeHandler("), body[off:off + 200])
    check("the board loop and backfill start only with Slack on",
          "if SLACK_ENABLED:\n        daemons.start(_board_loop" in body
          and "if SLACK_ENABLED:\n        daemons.start(_backfiller" in body)
    fn = {n.name: ast.unparse(n) for n in tree.body if isinstance(n, ast.FunctionDef)}
    check("backfill reads no Slack history when off",
          "if not SLACK_ENABLED:\n        return" in fn["run_backfill"])
    check("an outbox file is uploaded to Slack only when on",
          "if SLACK_ENABLED:\n                client.files_upload_v2" in fn["upload_outbox"])
    hp = fn["handle_prompt"]
    check("a turn's reply parts are quiet (the transcript has them)",
          "with localslack.quiet():\n            for part in parts[1:]:" in hp)
    check("the app's client is localslack.Client, live only with Slack on",
          "localslack.Client(notes_root=BASE_DIR, live=False)" in src
          and src.count("App(client=localslack.Client(") == 3)
    for name in ("announce_red", "announce_checkout", "announce_health", "release_thread"):
        check(f"{name} starts a dashboard thread (post_home)", "post_home(" in fn[name])


def test_post_home_lists_and_pushes():
    print("\npost_home: an announcement is a listed dashboard thread, with its push")
    import localslack
    import threadnotes
    with tempfile.TemporaryDirectory() as d:
        st = tmp_store()
        pushed = []
        client = localslack.Client(notes_root=d, live=False)
        ns = lift("post_home", app=types.SimpleNamespace(client=client), store=st,
                  home_channel=lambda: "D0LOCAL",
                  PUSH=types.SimpleNamespace(event=pushed.append))
        key = ns["post_home"](":red_circle: *trader main failing*", "trader: base failing",
                              push_msg={"title": "x", "body": "y", "kind": "health"})
        rec = st.get(key) or {}
        check("on record, titled, kind notice", rec.get("title") == "trader: base failing"
              and rec.get("kind") == "notice", rec)
        check("its text is the thread's note", threadnotes.read(d, key)[0]["text"].endswith("failing*"))
        check("the push opens that thread", pushed and pushed[0]["url"] == f"/?thread={key}", pushed)


def test_digest_message_and_post_key():
    import digest
    import push
    print("\nthe digest: its own thread's key, and a push opening it")
    calls = []

    class C:
        def chat_postMessage(self, **kw):
            calls.append(kw)
            return {"ok": True, "ts": "5.000001"}
    r = digest.post(C(), "D1", "*Silkworm digest*\nline")
    check("post names the thread it started", r.get("key") == "D1:5.000001", r)
    m = push.digest_message("*Silkworm digest*\nline", "D1:5.000001")
    check("the push opens it", m["url"] == "/?thread=D1:5.000001" and m["body"] == "Silkworm digest", m)


def test_alerts_with_slack_off_note_and_push():
    import alerts
    import threadnotes
    print("\nalerts.owner with Slack off: a note in the thread and a push; nothing to Slack")
    with tempfile.TemporaryDirectory() as d:
        Path(d, ".env").write_text("SLACK_ENABLED=0\nSLACK_BOT_TOKEN=xoxb-x\n")
        posted = []
        r = alerts.owner(d, "deploy went fine", thread="D1:1.5",
                         post=lambda *a: posted.append(a) or (True, ""),
                         push=lambda *a: (True, "sent"))
        check("Slack is not called", not posted and r["slack"] is False, r)
        check("the thread gets a note", r["noted"] and
              threadnotes.read(d, "D1:1.5")[0]["text"] == "deploy went fine", r)
        check("and the push still goes", r["push"] is True)
        Path(d, ".env").write_text("SLACK_BOT_TOKEN=xoxb-x\n")
        r = alerts.owner(d, "on", thread="D1:1.5", post=lambda *a: posted.append(a) or (True, ""),
                         push=lambda *a: (True, ""))
        check("with it on (unset), Slack is used as before", posted and r["slack"] is True)


def test_cli_reports_slack_off_not_broken():
    print("\nsilkworm status / deploy: Slack switched off reads as off, not down")
    cli = _load_cli()
    check("slack_off reads enabled: False", cli.slack_off({"enabled": False})
          and not cli.slack_off({"connected": False}) and not cli.slack_off(None))
    src = (BASE / "bin" / "silkworm").read_text()
    check("confirm_deploy does not wait on a link that is switched off",
          "linked = slack_off(link) or bool(link.get(\"connected\"))" in src)


def test_dashboard_draws_notes_among_the_messages():
    import re
    import shutil
    print("\nthe dashboard: a thread's notes are served with it and drawn in time order")
    src = (BASE / "visualizer.py").read_text()
    lt = src[src.index("def load_thread"):src.index("_usage_lock = threading.Lock()")]
    check("the thread read carries its notes", 'data["notes"] = threadnotes.for_page(BASE_DIR, key)' in lt)
    check("a change in the notes redraws the thread",
          "notesChanged" in src and "drawChat(msgs, want.msgs, data.session_id, want.files, want.notes, want.start)" in src)
    node = shutil.which("node")
    if not node:
        check("node is here to run the page's placeNotes", False, "node not found")
        return
    fn = re.search(r"function placeNotes\(items, notes\) \{.*?\n\}\n", src, re.S).group(0)
    js = fn + r'''
const items = [{kind: "bubble", id: "0.0", role: "user", ts: "2026-12-06T10:00:00.000Z"},
               {kind: "tools", id: "1.0"},
               {kind: "bubble", id: "2.0", role: "assistant", ts: "2026-12-06T10:05:00.000Z"}];
placeNotes(items, [{id: "a", text: "between", at: Date.parse("2026-12-06T10:02:00Z") / 1000},
                   {id: "b", text: "after", at: Date.parse("2026-12-06T11:00:00Z") / 1000},
                   {id: "c", text: "", at: 1}]);
console.log(JSON.stringify(items.map(i => i.id + ":" + (i.role || ""))));
const empty = []; placeNotes(empty, [{id: "d", text: "digest", at: 5}]);
console.log(JSON.stringify(empty.map(i => i.kind + ":" + i.role + ":" + i.text)));
'''
    r = subprocess.run([node, "-e", js], capture_output=True, text=True, timeout=30)
    lines = r.stdout.strip().splitlines()
    check("a note goes after what was said before it, before what came after; an empty one is skipped",
          lines and json.loads(lines[0]) == ["0.0:user", "1.0:", "n.a:note", "2.0:assistant", "n.b:note"],
          r.stdout + r.stderr)
    check("a thread of notes alone (a digest) still has something to draw",
          len(lines) > 1 and json.loads(lines[1]) == ["bubble:note:digest"], r.stdout + r.stderr)


def test_review_fixes():
    import localslack
    import threadnotes
    print("\nreview fixes: placeholders that say something, the home channel, Slack-born replies")
    with tempfile.TemporaryDirectory() as d:
        c = localslack.Client(notes_root=d, live=False)
        top = c.chat_postMessage(channel="D1", text="thread")
        with localslack.quiet():
            ph = c.chat_postMessage(channel="D1", thread_ts=top["ts"], text="Starting Claude…")
            c.chat_update(channel="D1", ts=ph["ts"], text="still working")
        key = f"D1:{top['ts']}"
        check("a quiet placeholder and its quiet edits are not notes",
              [n["text"] for n in threadnotes.read(d, key)] == ["thread"])
        c.chat_update(channel="D1", ts=ph["ts"], text=":warning: Turn released")
        c.chat_update(channel="D1", ts=ph["ts"], text=":warning: Turn released, again")
        check("an edit that makes it say something of its own is a note, then edited",
              [n["text"] for n in threadnotes.read(d, key)]
              == ["thread", ":warning: Turn released, again"], threadnotes.read(d, key))
    entries = {"D0LOCAL:9.0": {"updated": 99}, "D5:1.0": {"updated": 1}}
    ns = lift("home_channel", store=types.SimpleNamespace(all=lambda: entries),
              SILKWORM_HOME_CHANNEL="", SLACK_ENABLED=True, LOCAL_HOME="D0LOCAL")
    check("with Slack back on, the stand-in channel is never the home", ns["home_channel"]() == "D5")
    ns["SLACK_ENABLED"] = False
    entries.pop("D5:1.0")
    check("with Slack off and no DM known, it is the stand-in", ns["home_channel"]() == "D0LOCAL")
    src = (BASE / "bot.py").read_text()
    check("Slack-born messages are answered through app.client (noted), not Bolt's own client",
          src.count("handle_prompt(event, *_noted(event))") == 2)
    hp = src[src.index("def handle_prompt"):src.index("def _noted")]
    check("a !command is the thread's note, as yours, before its answers",
          'threadnotes.add(BASE_DIR, key, text, by="you")' in hp
          and hp.index('by="you"') < hp.index("handle_command(text, key, say, thread_ts)"))
    check("the operator's sweep: its reply quiet, its brief a note",
          "with localslack.quiet():\n                posted = operator_role.post_sweep(" in src
          and 'threadnotes.add(BASE_DIR, f"{channel}:{thread_ts}", brief)' in src)
