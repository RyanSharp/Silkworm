"""Tiny localhost HTTP server shared by Silkworm's local integrations:
tool-approval requests (approval_hook.py) and session lifecycle events
(session_hook.py). JSON in/out, 127.0.0.1 only. Two exceptions: a `stream`
route answers newline-delimited JSON as it goes (Talk mode's voice turn),
and a GET route (`get`) serves bytes under a path prefix (its audio).
"""

import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

log = logging.getLogger("silkworm.server")


class LocalServer:
    def __init__(self, port: int):
        self.port = port
        self._routes = {}
        self._gets = {}

    def route(self, path: str, fn, peer: bool = False, stream: bool = False) -> None:
        """fn(payload: dict) -> dict; runs on the request thread and may block.
        With `peer`, fn(payload, client, server): the connection's two ends as
        (host, port), from the socket -- never from anything the caller sent
        -- for a route that must ask who is on the other end.

        With `stream`, fn(payload, emit[, client, server]) answers as it
        goes: emit(obj) writes obj as one line of JSON at once, and returns
        False once the caller has hung up (so fn can stop what it is doing).
        The body ends when fn returns (HTTP/1.0: no length, the connection
        closes)."""
        self._routes[path] = (fn, peer, stream)

    def get(self, prefix: str, fn) -> None:
        """GET under `prefix`: fn(path) -> (status, content type, bytes)."""
        self._gets[prefix] = fn

    def start(self) -> None:
        routes = self._routes
        gets = self._gets

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                fn = next((f for p, f in gets.items() if self.path.startswith(p)), None)
                try:
                    code, ctype, body = fn(self.path) if fn else (404, "text/plain", b"not found")
                except Exception:
                    log.exception("GET %s failed", self.path)
                    code, ctype, body = 500, "text/plain", b"failed"
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _stream(self, fn, peer, payload):
                self.send_response(200)
                self.send_header("Content-Type", "application/x-ndjson")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                lock = threading.Lock()
                gone = [False]

                def emit(obj) -> bool:
                    line = (json.dumps(obj) + "\n").encode()
                    with lock:
                        if gone[0]:
                            return False
                        try:
                            self.wfile.write(line)
                            self.wfile.flush()
                        except (OSError, ValueError):   # ValueError: closed
                            gone[0] = True
                            return False
                    return True
                try:
                    if peer:
                        fn(payload, emit, tuple(self.client_address[:2]),
                           tuple(self.connection.getsockname()[:2]))
                    else:
                        fn(payload, emit)
                except Exception:
                    log.exception("stream handler for %s failed", self.path)
                    emit({"stage": "error", "error": "the bot failed handling it"})

            def do_POST(self):
                fn, peer, stream = routes.get(self.path) or (None, False, False)
                if fn is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                try:
                    length = int(self.headers.get("Content-Length", 0))
                    payload = json.loads(self.rfile.read(length)) if length else {}
                except Exception:
                    payload = {}
                if stream:
                    return self._stream(fn, peer, payload)
                try:
                    if peer:
                        answer = fn(payload, tuple(self.client_address[:2]),
                                    tuple(self.connection.getsockname()[:2])) or {}
                    else:
                        answer = fn(payload) or {}
                except Exception:
                    log.exception("handler for %s failed", self.path)
                    answer = {}
                body = json.dumps(answer).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        threading.Thread(target=server.serve_forever, daemon=True,
                         name="silkworm-http").start()
        log.info("local server listening on 127.0.0.1:%d (%s)",
                 self.port, ", ".join(self._routes) or "no routes")
