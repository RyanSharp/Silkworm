"""Publishing accounts (publishing/accounts.py; docs/publishing.md P1.1): the
account registry, `silkworm social account|connect|status`, and connecting a
YouTube channel through Google's installed-app loopback flow.

Google is a fake HTTP server on 127.0.0.1 playing the consent page (a 302
back to the loopback redirect, as a browser would follow), the token endpoint
(checking the PKCE verifier against the challenge it was shown) and
`channels.list mine=true`. The loopback catcher, the token write and the CLI
are the real ones. Tokens are assembled at runtime, never literal."""

from harness import *  # noqa: F401,F403

import base64
import re
import hashlib
import http.server
import secrets as _secrets
import stat
import textwrap
import threading
import urllib.parse
import urllib.request

from publishing import accounts as A

FAKE_SECRET = "fake" + "-client-" + "secret-" + "0123456789"
CH_A, CH_B = "UCchannelAAAAAAAAAAAAAAAA", "UCchannelBBBBBBBBBBBBBBBB"
CLEAN_ENV = {}            # the owner's own terminal: no turn variables at all


class FakeGoogle:
    """Consent, token and channels endpoints, recording what was asked."""

    def __init__(self):
        self.grant = CH_A               # the channel the next consent picks
        self.deny = False
        self.bad_state = False
        self.echo_token_in_error = False
        self.fail_refresh = False
        self.codes, self.access, self.issued = {}, {}, []
        self.auth_requests, self.token_requests = [], []
        fake = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, code, body):
                raw = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):  # noqa: N802
                u = urllib.parse.urlparse(self.path)
                q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
                if u.path == "/auth":
                    fake.auth_requests.append(q)
                    if fake.deny:
                        back = {"error": "access_denied", "state": q["state"]}
                    else:
                        code = "code-" + _secrets.token_hex(8)
                        fake.codes[code] = {"challenge": q["code_challenge"],
                                            "redirect": q["redirect_uri"], "channel": fake.grant}
                        back = {"code": code,
                                "state": "wrong" if fake.bad_state else q["state"]}
                    self.send_response(302)
                    self.send_header("Location", q["redirect_uri"] + "?" + urllib.parse.urlencode(back))
                    self.end_headers()
                    return
                if u.path == "/youtube/v3/channels":
                    tok = (self.headers.get("Authorization") or "").replace("Bearer ", "")
                    ch = fake.access.get(tok)
                    if not ch or q.get("mine") != "true":
                        return self._json(401, {"error": {"message": "bad token"}})
                    return self._json(200, {"items": [{"id": ch, "snippet": {"title": f"Title {ch[-4:]}"}}]})
                self._json(404, {})

            def do_POST(self):  # noqa: N802
                n = int(self.headers.get("Content-Length") or 0)
                f = {k: v[0] for k, v in urllib.parse.parse_qs(self.rfile.read(n).decode()).items()}
                fake.token_requests.append(f)
                if f.get("client_secret") != FAKE_SECRET:
                    return self._json(401, {"error": "invalid_client"})
                if f.get("grant_type") == "authorization_code":
                    c = fake.codes.pop(f.get("code", ""), None)
                    want = base64.urlsafe_b64encode(hashlib.sha256(
                        f.get("code_verifier", "").encode()).digest()).rstrip(b"=").decode()
                    if not c or c["challenge"] != want or c["redirect"] != f.get("redirect_uri"):
                        return self._json(400, {"error": "invalid_grant"})
                    access = "ya" + "29." + _secrets.token_urlsafe(24)
                    refresh = "1/" + "/" + _secrets.token_urlsafe(30)
                    fake.issued += [access, refresh]
                    if fake.echo_token_in_error:  # a hostile/buggy answer quoting the token
                        return self._json(500, {"error": "server_error",
                                                "error_description": f"oops {access} {refresh}"})
                    fake.access[access] = c["channel"]
                    fake.refresh_for = getattr(fake, "refresh_for", {})
                    fake.refresh_for[refresh] = c["channel"]
                    return self._json(200, {"access_token": access, "refresh_token": refresh,
                                            "expires_in": 3599, "scope": " ".join(A.SCOPES)})
                if f.get("grant_type") == "refresh_token":
                    ch = getattr(fake, "refresh_for", {}).get(f.get("refresh_token"))
                    if fake.fail_refresh or not ch:
                        return self._json(400, {"error": "invalid_grant",
                                                "error_description": "Token has been expired or revoked."})
                    access = "ya" + "29." + _secrets.token_urlsafe(24)
                    fake.issued.append(access)
                    fake.access[access] = ch
                    return self._json(200, {"access_token": access, "expires_in": 3599})
                self._json(400, {"error": "unsupported_grant_type"})

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def browser(self, url):
        """What the owner's browser does: load the consent page, follow the 302."""
        urllib.request.urlopen(url, timeout=10).read()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def _setup():
    home = Path(tempfile.mkdtemp())
    creds = Path(tempfile.mkdtemp()) / "silkworm-publish"
    creds.mkdir(mode=0o755)
    g = FakeGoogle()
    (creds / A.CLIENT_NAME).write_text(json.dumps({"installed": {
        "client_id": "fake-id.apps.googleusercontent.com", "client_secret": FAKE_SECRET,
        "auth_uri": g.base + "/auth", "token_uri": g.base + "/token"}}))
    os.chmod(creds / A.CLIENT_NAME, 0o644)
    env = dict(CLEAN_ENV, SILKWORM_PUBLISH_CREDS=str(creds))
    return home, creds, g, env


def _connect(home, g, env, acct, **kw):
    return A.connect_youtube(home, acct, browser=g.browser, say=lambda s: None, env=env,
                             auth_url=g.base + "/auth", api=g.base + "/youtube/v3",
                             wait_s=10, **kw)


def _refused(fn):
    try:
        fn()
    except A.Refused as e:
        return str(e)
    return ""


def test_registry_add_edit_disable_list():
    print("\npublishing accounts: a new account starts disabled, in dry run, not connected")
    home, creds, g, env = _setup()
    try:
        rec = A.add(home, "yt-fathom", owner="fathom", handle="@fathom", env=env)
        check("platform comes from the id prefix", rec["platform"] == "youtube")
        check("disabled, dry run, no channel yet",
              rec["enabled"] is False and rec["dry_run"] is True and rec["platform_account_id"] == "")
        check("its credential file is named after it, in the credential folder",
              rec["credentials"] == str(creds / "yt-fathom.json"))
        check("the record holds no secret field",
              not set(rec) & {"refresh_token", "access_token", "app_password", "client_secret"})
        check("saved under publishing/accounts.json",
              json.loads(A.accounts_path(home).read_text())["yt-fathom"]["owner"] == "fathom")
        check("a second add of the same id is refused",
              "already exists" in _refused(lambda: A.add(home, "yt-fathom", owner="fathom", env=env)))
        check("an id without a platform prefix is refused",
              _refused(lambda: A.add(home, "fathom", owner="fathom", env=env)))
        check("an unknown owner shape is refused",
              _refused(lambda: A.add(home, "yt-x", owner="Not A Slug", env=env)))
        check("a daily cap above 3 is refused",
              _refused(lambda: A.edit(home, "yt-fathom", env=env, daily_cap=4)))
        check("a gap under 4 h is refused",
              _refused(lambda: A.edit(home, "yt-fathom", env=env, min_gap_h=1)))
        check("bad slots are refused",
              _refused(lambda: A.edit(home, "yt-fathom", env=env, slots=["5pm"])))
        rec = A.edit(home, "yt-fathom", env=env, enabled=True, dry_run=False, slots=["19:00", "17:00"])
        check("edit switches enabled and dry run, and sorts slots",
              rec["enabled"] and not rec["dry_run"] and rec["slots"] == ["17:00", "19:00"])
        check("disable turns it off", A.disable(home, "yt-fathom", env=env)["enabled"] is False)
        check("editing a missing account is refused",
              _refused(lambda: A.edit(home, "yt-nope", env=env, enabled=True)))
        A.add(home, "bsky-stryin", owner="studio", env=env)
        check("a bluesky id is a bluesky account", A.load(home)["bsky-stryin"]["platform"] == "bluesky")
    finally:
        g.close()


def test_every_change_is_refused_inside_a_turn():
    print("\npublishing accounts: add, edit, disable, connect and a live status refuse inside any turn")
    home, creds, g, env = _setup()
    try:
        A.add(home, "yt-fathom", owner="fathom", env=env)
        before = A.accounts_path(home).read_bytes()
        for var in ("SILKWORM_THREAD", "SILKWORM_ROLE", "SILKWORM_TASK_ID", "SILKWORM_BOT", "CLAUDECODE"):
            turn = dict(env, **{var: "1"})
            why = {
                "add": _refused(lambda: A.add(home, "yt-stryin", owner="studio", env=turn)),
                "edit": _refused(lambda: A.edit(home, "yt-fathom", env=turn, enabled=True)),
                "disable": _refused(lambda: A.disable(home, "yt-fathom", env=turn)),
                "connect": _refused(lambda: _connect(home, g, turn, "yt-fathom")),
                "status --live": _refused(lambda: A.status(home, live=True, env=turn)),
            }
            check(f"each refuses with {var} set, naming it",
                  all(var in w for w in why.values()), why)
        check("nothing was written to the registry", A.accounts_path(home).read_bytes() == before)
        check("no consent page was ever opened", g.auth_requests == [])
        check("and no credential file appeared", not (creds / "yt-fathom.json").exists())
        check("a plain status still reads inside a turn",
              A.status(home, env=dict(env, SILKWORM_THREAD="D1:1.0"))[0]["id"] == "yt-fathom")

        # The CLI, as a turn runs it: a real subprocess with the bot's turn env.
        cenv = {k: v for k, v in os.environ.items() if k not in A.TURN_VARS}
        cenv.update(SILKWORM_HOME=str(home), SILKWORM_PUBLISH_CREDS=str(creds),
                    SILKWORM_THREAD="D1:1.0", SILKWORM_ROLE="operator")
        for argv in (["account", "add", "yt-stryin", "--owner", "studio"],
                     ["account", "edit", "yt-fathom", "--enable"],
                     ["account", "disable", "yt-fathom"],
                     ["connect", "youtube", "yt-fathom", "--no-browser"]):
            r = subprocess.run([sys.executable, str(BASE / "bin" / "silkworm"), "social", *argv],
                               env=cenv, capture_output=True, text=True, timeout=60)
            check(f"`silkworm social {' '.join(argv[:2])}` exits 1, refused, from a turn",
                  r.returncode == 1 and "refused" in r.stdout, (r.returncode, r.stdout, r.stderr))
        check("still nothing written", A.accounts_path(home).read_bytes() == before)
    finally:
        g.close()


def test_connect_writes_the_token_and_records_the_channel():
    print("\npublishing accounts: connect youtube writes the refresh token mode 600 and records the channel")
    home, creds, g, env = _setup()
    try:
        A.add(home, "yt-stryin", owner="studio", env=env)
        said = []
        res = A.connect_youtube(home, "yt-stryin", browser=g.browser, say=said.append, env=env,
                                auth_url=g.base + "/auth", api=g.base + "/youtube/v3", wait_s=10,
                                now=lambda: 1_798_300_000.0)
        check("the channel Google granted is returned", res["channel_id"] == CH_A)
        ask = g.auth_requests[-1]
        check("consent asked for offline access, with PKCE S256 and a loopback redirect",
              ask["access_type"] == "offline" and ask["code_challenge_method"] == "S256"
              and ask["redirect_uri"].startswith("http://127.0.0.1:"))
        check("and for upload, comments and analytics scopes at once",
              set(ask["scope"].split()) == set(A.SCOPES))
        check("the token request carried the verifier the fake checked",
              any(t.get("grant_type") == "authorization_code" and t.get("code_verifier")
                  for t in g.token_requests))
        path = creds / "yt-stryin.json"
        mode = stat.S_IMODE(path.stat().st_mode)
        check("the credential file is mode 600", mode == 0o600, oct(mode))
        check("its folder is mode 700", stat.S_IMODE(creds.stat().st_mode) == 0o700)
        check("the OAuth client file was tightened to 600, and that was said",
              stat.S_IMODE((creds / A.CLIENT_NAME).stat().st_mode) == 0o600
              and any("mode 600 now" in s for s in said))
        data = json.loads(path.read_text())
        check("it holds the refresh token Google issued and the channel",
              data["refresh_token"] in g.issued and data["channel_id"] == CH_A
              and data["obtained_at"] == 1_798_300_000.0)
        check("no access token is stored", not any(v in g.issued for k, v in data.items()
                                                   if k != "refresh_token"))
        check("no temp file is left beside it", sorted(p.name for p in creds.iterdir())
              == [A.CLIENT_NAME, "yt-stryin.json"])
        rec = A.load(home)["yt-stryin"]
        check("the record has the channel id, title and a refresh time, but no token",
              rec["platform_account_id"] == CH_A and rec["channel_title"] == "Title AAAA"
              and rec["last_refresh_ok"] == 1_798_300_000.0
              and not any(t in json.dumps(rec) for t in g.issued))
        check("connect did not enable the account or leave dry run",
              rec["enabled"] is False and rec["dry_run"] is True)

        # The write itself: atomic, mode 600 from the start, over an old file.
        target = Path(tempfile.mkdtemp()) / "x.json"
        target.write_text("old")
        os.chmod(target, 0o644)
        A.write_cred(target, {"refresh_token": "r"})
        check("write_cred replaces an existing file and leaves it 600",
              json.loads(target.read_text()) == {"refresh_token": "r"}
              and stat.S_IMODE(target.stat().st_mode) == 0o600)
        src = (BASE / "publishing" / "accounts.py").read_text()
        check("write_cred creates its temp file 0o600 and moves it with os.replace",
              "os.O_CREAT | os.O_TRUNC, 0o600" in src and "os.replace(tmp, path)" in src)

        for flag, label in (("deny", "a denied consent"), ("bad_state", "a redirect with the wrong state")):
            A.add(home, f"yt-{flag.replace('_', '')}", owner="studio", env=env)
            setattr(g, flag, True)
            why = _refused(lambda: _connect(home, g, env, f"yt-{flag.replace('_', '')}"))
            setattr(g, flag, False)
            check(f"{label} is refused and writes nothing",
                  "nothing was written" in why
                  and not (creds / f"yt-{flag.replace('_', '')}.json").exists()
                  and not A.load(home)[f"yt-{flag.replace('_', '')}"]["platform_account_id"], why)
        check("a bluesky account can't be connected as youtube",
              "not YouTube" in _refused(lambda: (A.add(home, "bsky-x", owner="studio", env=env),
                                                 _connect(home, g, env, "bsky-x"))))
        os.remove(creds / A.CLIENT_NAME)
        check("without the OAuth client file it says where to put it",
              "owner step 3" in _refused(lambda: _connect(home, g, env, "yt-stryin")))
    finally:
        g.close()


def test_a_channel_already_recorded_for_another_account_is_refused():
    print("\npublishing accounts: one channel, one account -- a duplicate consent writes nothing")
    home, creds, g, env = _setup()
    try:
        A.add(home, "yt-stryin", owner="studio", env=env)
        A.add(home, "yt-fathom", owner="fathom", env=env)
        _connect(home, g, env, "yt-stryin")                  # channel A
        stryin_before = (creds / "yt-stryin.json").read_bytes()
        reg_before = A.accounts_path(home).read_bytes()
        why = _refused(lambda: _connect(home, g, env, "yt-fathom"))   # picks A again
        check("refused, naming the channel and the account that has it",
              CH_A in why and "yt-stryin" in why and "nothing was written" in why, why)
        check("no token file for the refused account",
              not (creds / "yt-fathom.json").exists())
        check("the other account's token is untouched",
              (creds / "yt-stryin.json").read_bytes() == stryin_before)
        check("and the registry is untouched", A.accounts_path(home).read_bytes() == reg_before)
        g.grant = CH_B
        _connect(home, g, env, "yt-fathom")
        acc = A.load(home)
        check("picking the other channel connects it: two accounts, two channel ids",
              acc["yt-fathom"]["platform_account_id"] == CH_B
              and acc["yt-stryin"]["platform_account_id"] == CH_A)
        # The same account consented for a different channel needs --replace.
        g.grant = "UCchannelCCCCCCCCCCCCCCCC"
        why = _refused(lambda: _connect(home, g, env, "yt-fathom"))
        check("re-connecting an account to another channel is refused without --replace",
              "--replace" in why and json.loads((creds / "yt-fathom.json").read_text())["channel_id"] == CH_B)
        _connect(home, g, env, "yt-fathom", replace=True)
        check("and switches with it",
              A.load(home)["yt-fathom"]["platform_account_id"] == "UCchannelCCCCCCCCCCCCCCCC")
        g.grant = CH_B
        _connect(home, g, env, "yt-stryin", replace=True)
        g.grant = "UCchannelCCCCCCCCCCCCCCCC"
        check("--replace never takes a channel another account holds",
              "yt-fathom" in _refused(lambda: _connect(home, g, env, "yt-stryin", replace=True)))
    finally:
        g.close()


def test_a_concurrent_connect_of_the_same_channel_is_refused():
    print("\npublishing accounts: the duplicate check and the record are one step under the registry lock")
    home, creds, g, env = _setup()
    real = A.my_channel
    try:
        A.add(home, "yt-stryin", owner="studio", env=env)
        A.add(home, "yt-fathom", owner="fathom", env=env)
        ready = Path(tempfile.mkdtemp()) / "holding"
        # Another process -- a second `silkworm social connect` -- takes the
        # registry lock, then records channel A for yt-stryin a moment later.
        other = textwrap.dedent(f"""
            import fcntl, json, os, sys, time
            sys.path.insert(0, {str(BASE)!r})
            fd = os.open({str(A.lock_path(home))!r}, os.O_RDWR | os.O_CREAT, 0o600)
            fcntl.flock(fd, fcntl.LOCK_EX)
            open({str(ready)!r}, "w").close()
            time.sleep(0.6)
            import jsonstore
            from pathlib import Path
            p = Path({str(A.accounts_path(home))!r})
            acc = jsonstore.load(p)
            acc["yt-stryin"]["platform_account_id"] = {CH_A!r}
            jsonstore.save(p, acc)
            os.close(fd)
        """)
        procs = []

        def racing_channel(token, http, api):
            got = real(token, http, api)
            procs.append(subprocess.Popen([sys.executable, "-c", other]))
            deadline = time.time() + 10
            while not ready.exists() and time.time() < deadline:
                time.sleep(0.01)
            return got

        A.my_channel = racing_channel
        why = _refused(lambda: _connect(home, g, env, "yt-fathom"))
        procs[0].wait(timeout=30)
        check("the lock holder finished cleanly", procs[0].returncode == 0)
        check("connect waited for it, saw channel A taken, and refused",
              CH_A in why and "yt-stryin" in why and "nothing was written" in why, why)
        acc = A.load(home)
        check("only one account records channel A",
              [a for a, r in acc.items() if r.get("platform_account_id") == CH_A] == ["yt-stryin"], acc)
        check("and no token file was written for the refused account",
              not (creds / "yt-fathom.json").exists())
        check("the lock file is ignored by git",
              subprocess.run(["git", "-C", str(BASE), "check-ignore", "-q", "--no-index",
                              "publishing/accounts.json.lock"]).returncode == 0)
    finally:
        A.my_channel = real
        g.close()


def test_status_reports_set_channel_and_refresh():
    print("\npublishing accounts: status per account -- set, channel matches, last refresh")
    home, creds, g, env = _setup()
    try:
        A.add(home, "yt-stryin", owner="studio", env=env)
        A.add(home, "yt-fathom", owner="fathom", env=env)
        A.add(home, "bsky-fathom", owner="fathom", env=env)
        _connect(home, g, env, "yt-stryin", now=lambda: time.time() - 7200)
        rows = {r["id"]: r for r in A.status(home, env=env)}
        check("a connected account: set, channel matches, refreshed 2 h ago",
              rows["yt-stryin"]["set"] and rows["yt-stryin"]["channel_match"] == "matches"
              and rows["yt-stryin"]["last_refresh"] == "2 h ago", rows["yt-stryin"])
        check("an unconnected one: not set, not connected, never refreshed",
              not rows["yt-fathom"]["set"] and rows["yt-fathom"]["channel_match"] == "not connected"
              and rows["yt-fathom"]["last_refresh"] == "never")
        check("a bluesky account with no password file is not set",
              not rows["bsky-fathom"]["set"])
        cred = json.loads((creds / "yt-stryin.json").read_text())
        A.write_cred(creds / "yt-stryin.json", dict(cred, channel_id=CH_B))
        check("a token file naming another channel shows DIFFERS",
              A.status(home, env=env)[2]["channel_match"].startswith("DIFFERS"))
        A.write_cred(creds / "yt-stryin.json", cred)
        live = {r["id"]: r for r in A.status(home, live=True, env=env, api=g.base + "/youtube/v3")}
        check("--live refreshes, asks channels.list, and says it matches",
              live["yt-stryin"]["channel_match"] == "matches (live)"
              and live["yt-stryin"]["last_refresh"] == "0 min ago", live["yt-stryin"])
        g.fail_refresh = True
        live = {r["id"]: r for r in A.status(home, live=True, env=env, api=g.base + "/youtube/v3")}
        check("a failed refresh is recorded on the account with Google's reason",
              "expired or revoked" in A.load(home)["yt-stryin"]["last_refresh_error"]
              and "expired or revoked" in live["yt-stryin"]["last_refresh_error"])
        lines = A.render_status(A.status(home, env=env))
        check("the rendered status has one line per account", len(lines) == 3, lines)
    finally:
        g.close()


def test_no_output_ever_contains_a_token():
    print("\npublishing accounts: nothing the CLI prints carries a token, secret or code")
    home, creds, g, env = _setup()
    cli = _load_cli()
    out = []
    saved = (A.GOOGLE_AUTH_URL, A.YT_API)
    A.GOOGLE_AUTH_URL, A.YT_API = g.base + "/auth", g.base + "/youtube/v3"
    try:
        def run(*argv):
            return cli.do_social(list(argv), home=home, env=env, browser=g.browser, out=out.append)
        codes = [
            run("account", "add", "yt-stryin", "--owner", "studio", "--handle", "@stryin"),
            run("account", "add", "yt-fathom", "--owner", "fathom"),
            run("connect", "youtube", "yt-stryin"),
        ]
        g_codes = dict(g.codes)
        codes.append(run("connect", "youtube", "yt-fathom"))          # duplicate channel: refused
        g.grant = CH_B
        codes += [run("connect", "youtube", "yt-fathom"),
                  run("status"), run("status", "--json"), run("status", "--live"),
                  run("account", "list"), run("account", "edit", "yt-fathom", "--enable")]
        check("the CLI ran each command as expected",
              codes == [0, 0, 0, 1, 0, 0, 0, 0, 0, 0], codes)
        g.fail_refresh = True
        codes.append(run("status", "--live"))
        g.fail_refresh = False
        # A token endpoint that quotes the tokens back in its error.
        A.edit(home, "yt-fathom", env=env, clear_channel=True)
        g.grant, g.echo_token_in_error = "UCchannelDDDDDDDDDDDDDDDD", True
        codes.append(run("connect", "youtube", "yt-fathom", "--replace"))
        g.echo_token_in_error = False
        text = "\n".join(out)
        check("the connect lines name the channels", CH_A in text and CH_B in text)
        check("the hostile error was reported", "server_error" in text)
        stored = [json.loads((creds / n).read_text())["refresh_token"]
                  for n in ("yt-stryin.json", "yt-fathom.json")]
        leaked = [t for t in g.issued + stored + [FAKE_SECRET] if t in text]
        leaked += [c for c in list(g_codes) + [r.get("code", "") for r in g.token_requests] if c and c in text]
        leaked += [r.get("code_verifier") for r in g.token_requests
                   if r.get("code_verifier") and r["code_verifier"] in text]
        check("no access token, refresh token, client secret, code or verifier in any output",
              not leaked, leaked)
        check("and nothing token-shaped either", not re.search(r"ya29\.|1//", text))
        check("the registry holds no token", not any(t in A.accounts_path(home).read_text()
                                                     for t in g.issued + [FAKE_SECRET]))
    finally:
        A.GOOGLE_AUTH_URL, A.YT_API = saved
        g.close()


def test_social_is_wired_and_its_state_is_ignored():
    print("\npublishing accounts: `silkworm social` is dispatched, and accounts.json is git-ignored")
    src = (BASE / "bin" / "silkworm").read_text()
    tree = ast.parse(src)
    main = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "main")
    check("main dispatches `social` to do_social",
          'cmd == "social"' in ast.get_source_segment(src, main)
          and "do_social(" in ast.get_source_segment(src, main))
    check("the usage text lists it", "silkworm social connect youtube" in src.split('"""')[1])

    def ignored(path):
        return subprocess.run(["git", "-C", str(BASE), "check-ignore", "-q", "--no-index", path]).returncode == 0
    names = ["publishing/accounts.json", "publishing/accounts.json.prev",
             "publishing/accounts.json.corrupt"]
    check("accounts.json and its jsonstore sidecars are ignored", all(ignored(n) for n in names),
          [n for n in names if not ignored(n)])
    check("the module itself is tracked, not ignored", not ignored("publishing/accounts.py"))
    check("the store path is publishing/accounts.json under the home",
          A.accounts_path(Path("/h")) == Path("/h/publishing/accounts.json"))
    import pubinbound
    check("pubinbound reads the same file",
          pubinbound.paths(Path("/h"))[1] == A.accounts_path(Path("/h")))
    check("Google token shapes are scrubbed by redaction",
          redaction_scrubs("ya" + "29.abcdefghijkl") and redaction_scrubs("1/" + "/abcdefghijkl")
          and redaction_scrubs("GOC" + "SPX-abcdefghijkl"))


def redaction_scrubs(s):
    import redaction
    return s not in redaction.scrub(f"x {s} y")
