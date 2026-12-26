"""The Docs tab: every project's docs/ and what tasks delivered, read-only.

docs.py lists the readable documents under each registered checkout's docs/
and Silkworm's artifacts/ and outbox/, links each to the commit and task that
wrote it, and serves only what it listed: never through a symlink, never out
of its root, never anything that is or holds a secret. The visualizer serves
it behind the same owner gate as every other route, HTML reports only inside
the Playground's sandbox.
"""
import re

from harness import *  # noqa: F401,F403


def _png() -> bytes:
    import struct
    import zlib
    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00")) + chunk(b"IEND", b""))


def _git(repo, *argv):
    return subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.invalid",
                           "-c", "commit.gpgsign=false", *argv], cwd=repo, check=True,
                          capture_output=True, text=True).stdout.strip()


#: A token built at run time, so this file holds nothing secret-shaped.
FAKE_TOKEN = "sk-" + "ant-" + "x" * 24


def _world():
    """A home with two projects (one checkout a git repo), an archived one, a
    second name for the same checkout, a project whose docs/ is a symlink,
    delivered files in artifacts/ and outbox/, and plenty that must never be
    listed beside what must."""
    top = Path(tempfile.mkdtemp())
    home, alpha, beta, outside = top / "home", top / "alpha", top / "beta", top / "outside"
    for d in (home, alpha / "docs" / "notes", alpha / "docs" / "img", beta, outside / "dir"):
        d.mkdir(parents=True)
    (outside / "secret.md").write_text("# Outside\nnot to be read\n")
    (outside / "dir" / "x.md").write_text("# Linked dir\n")
    (outside / "pic.png").write_bytes(_png())
    (outside / "x.css").write_text("body{}")
    d = alpha / "docs"
    (d / "design.md").write_text("# Design\n\nSee [the plan](notes/plan.md), [up](../README.md), "
                                 "[outside](../../outside/secret.md).\n\n![shot](img/s.png)\n"
                                 "![escape](../../outside/pic.png)\n\n| a | b |\n|---|---|\n| 1 | 2 |\n")
    (d / "notes" / "plan.md").write_text("# The plan\n\nback to [design](../design.md); the margin is thin.\n")
    (d / "report.html").write_text("<html><head><title>A report</title></head><body><img src='img/s.png'></body></html>")
    (d / "readme.txt").write_text("Plain notes\nsecond line\n")
    (d / "img" / "s.png").write_bytes(_png())
    (d / "img" / "unnamed.png").write_bytes(_png())
    (d / "style.css").write_text("body{}")
    # Never listed:
    (d / ".env").write_text("A=1\n")
    (d / "secrets.md").write_text("# Secrets\n")
    (d / "deploy-credentials.md").write_text("# creds\n")
    (d / "AuthKey_ABC.p8").write_text("x")
    (d / "api-key.txt").write_text("x")
    (d / "leaked.md").write_text(f"# Leaked\nkey {FAKE_TOKEN}\n")
    (d / "private.md").write_text("# Private\n")          # gitignored
    (d / ".hidden").mkdir()
    (d / ".hidden" / "z.md").write_text("# hidden\n")
    (d / "node_modules").mkdir()
    (d / "node_modules" / "y.md").write_text("# dep\n")
    (d / "link.md").symlink_to(outside / "secret.md")
    (d / "linkdir").symlink_to(outside / "dir")
    (d / "img" / "out.png").symlink_to(outside / "pic.png")
    (alpha / "README.md").write_text("# Alpha\n")
    (alpha / ".gitignore").write_text("docs/private.md\ndocs/.env\n")
    (beta / "docs").symlink_to(outside / "dir")             # a docs/ that leaves its checkout
    _git(alpha, "init", "-q", "-b", "main")
    _git(alpha, "add", ".gitignore", "README.md", "docs/design.md", "docs/img/s.png")
    _git(alpha, "commit", "-q", "-m", "Design doc")
    first = _git(alpha, "rev-parse", "HEAD")
    _git(alpha, "add", "docs/notes/plan.md")
    _git(alpha, "commit", "-q", "-m", "The plan (tsk_2222222222)")
    # Untracked but not ignored: listed, with no commit.
    projects = {
        "alpha": {"slug": "alpha", "title": "Alpha", "scope": {"cwd": str(alpha)}},
        "alias": {"slug": "alias", "title": "Alias", "scope": {"cwd": str(alpha)}},
        "beta": {"slug": "beta", "title": "Beta", "scope": {"cwd": str(beta)}},
        "old": {"slug": "old", "title": "Old", "archived": True, "scope": {"cwd": str(alpha)}},
    }
    (home / "projects.json").write_text(json.dumps(projects))
    tasks = {
        "tsk_1111111111": {"id": "tsk_1111111111", "title": "Write the design", "project": "alpha",
                           "role": "implementor", "commits": 1, "created": 1,
                           "result": {"landing": {"landed": True, "head": first}}},
        "tsk_2222222222": {"id": "tsk_2222222222", "title": "Plan it", "project": "alpha",
                           "role": "implementor", "created": 2, "result": {}},
        "tsk_3333333333": {"id": "tsk_3333333333", "title": "Research run", "project": "alpha",
                           "role": "researcher", "thread": "D1:100.5", "created": 1000, "result": {}},
        "tsk_4444444444": {"id": "tsk_4444444444", "title": "Its review", "project": "alpha",
                           "role": "reviewer", "thread": "D1:100.5", "created": 1001, "result": {}},
    }
    (home / "tasks.json").write_text(json.dumps(tasks))
    (home / "sessions.json").write_text(json.dumps({"D1:100.5": {"project": "alpha", "files": []}}))
    art = home / "artifacts" / "D1__100.5"
    art.mkdir(parents=True)
    old, new = art / "1700000000-findings.md", art / "1700000100-findings.md"
    old.write_text("# Findings v1\n")
    new.write_text("# Findings v2\n\nThe margin is thin; see the plan.\n")
    os.utime(old, (2000, 2000))
    os.utime(new, (3000, 3000))
    (art / "1700000000-.env").write_text("A=1\n")
    (art / "1700000000-shot.png").write_bytes(_png())
    (art / "1700000000-digest.html").write_text("<title>Digest</title><p>hi</p>")
    os.utime(art / "1700000000-digest.html", (3000, 3000))
    ob = home / "outbox" / "D1__100.5"
    ob.mkdir(parents=True)
    (ob / "draft.md").write_text("# Draft\n")
    return {"home": home, "alpha": alpha, "outside": outside, "first": first}


EXPECTED = {"alpha:design.md", "alpha:notes/plan.md", "alpha:report.html", "alpha:readme.txt",
            "@artifacts:D1__100.5/1700000100-findings.md", "@artifacts:D1__100.5/1700000000-digest.html",
            "@outbox:D1__100.5/draft.md"}


def test_docs_listing_confinement_and_secrets():
    import docs as D
    print("\nthe Docs index lists every project's readable docs and nothing secret or outside")
    w = _world()
    idx = D.Docs(w["home"])
    a = idx.listing()
    ids = {d["id"] for d in a["docs"]}
    check("exactly the readable docs are listed", ids == EXPECTED, sorted(ids ^ EXPECTED))
    check("no dotfile, key, credentials or secrets file, ignored file or token-holding doc",
          not any(x in i for i in ids for x in (".env", ".p8", "secrets", "credentials", "api-key",
                                                "private", "leaked", "hidden", "node_modules")))
    check("no symlinked file or folder, and not a docs/ that is itself a link",
          not any(x in i for i in ids for x in ("link", "beta:", "Linked")))
    check("an archived project and a second name for the same checkout add nothing",
          not any(i.startswith(("alias:", "old:")) for i in ids))
    check("the token-holding doc is said to be left out, without the token",
          any("leaked.md" in e for e in a["errors"]) and not any(FAKE_TOKEN in e for e in a["errors"]))
    by = {d["id"]: d for d in a["docs"]}
    check("titles come from the doc", by["alpha:design.md"]["title"] == "Design"
          and by["alpha:report.html"]["title"] == "A report" and by["alpha:readme.txt"]["title"] == "Plain notes")
    check("newest first", [d["id"] for d in a["docs"]] == sorted(ids, key=lambda i: (-by[i]["mtime"], i)))
    check("the last commit to touch a doc is on it",
          by["alpha:design.md"]["commit"]["sha"] == w["first"] and by["alpha:design.md"]["commit"]["subject"] == "Design doc"
          and by["alpha:readme.txt"]["commit"] is None)
    check("...and the task whose landed range holds it",
          by["alpha:design.md"]["task"] == "tsk_1111111111" and by["alpha:design.md"]["task_title"] == "Write the design")
    check("...or the task its commit names", by["alpha:notes/plan.md"]["task"] == "tsk_2222222222")
    f = by["@artifacts:D1__100.5/1700000100-findings.md"]
    check("a delivered file: the newest of one name per thread, its thread's project and task (not the review)",
          f["project"] == "alpha" and f["thread"] == "D1:100.5" and f["task"] == "tsk_3333333333"
          and f["label"] == "findings.md")
    check("no private field reaches an answer", not any(k.startswith("_") for d in a["docs"] for k in d))
    check("filter by project", {d["id"] for d in idx.listing(project="alpha")["docs"]} == EXPECTED)
    check("...and the unfiled lane ('-', not the empty 'all')", idx.listing(project="-")["docs"] == []
          and len(idx.listing(project="")["docs"]) == len(EXPECTED))
    check("a task's docs", {d["id"] for d in idx.listing(task="tsk_3333333333")["docs"]}
          == {"@artifacts:D1__100.5/1700000100-findings.md", "@artifacts:D1__100.5/1700000000-digest.html",
              "@outbox:D1__100.5/draft.md"})
    s = idx.listing(q="margin thin")
    check("search by text: both words, title matches first, with a snippet",
          {d["id"] for d in s["docs"]} == {"alpha:notes/plan.md", "@artifacts:D1__100.5/1700000100-findings.md"}
          and all("margin" in d["snippet"] for d in s["docs"]), s["docs"])
    check("search by title", [d["id"] for d in idx.listing(q="design")["docs"]][0] == "alpha:design.md")

    print("\nreading: only a listed doc, through no link and inside its root")
    r = idx.read("alpha:design.md")
    check("a listed markdown doc comes whole", r["ok"] and r["text"].startswith("# Design") and "_path" not in r)
    check("an HTML doc comes without its text (it opens in the sandbox)", idx.read("alpha:report.html")["ok"]
          and "text" not in idx.read("alpha:report.html"))
    for bad in ("alpha:../README.md", "alpha:link.md", "alpha:linkdir/x.md", "alpha:.env", "alpha:secrets.md",
                "alpha:leaked.md", "alpha:private.md", "beta:x.md", "alias:design.md", "alpha:nope.md",
                "alpha:/etc/passwd", "@artifacts:D1__100.5/1700000000-.env", "@artifacts:../projects.json",
                "nope", "", None):
        if idx.read(bad).get("ok"):
            check(f"{bad!r} is refused", False)
            break
    else:
        check("traversal, links, dotfiles, secrets, ignored, unlisted and malformed ids are all refused", True)
    plan = w["alpha"] / "docs" / "notes" / "plan.md"
    plan.unlink()
    plan.symlink_to(w["outside"] / "secret.md")
    check("a doc swapped for a symlink after it was listed is refused", not idx.read("alpha:notes/plan.md")["ok"])
    (w["alpha"] / "docs" / "design.md").write_text((w["alpha"] / "docs" / "design.md").read_text() + FAKE_TOKEN)
    rr = idx.read("alpha:design.md")
    check("a doc that has since come to hold a token is not shown", not rr["ok"] and FAKE_TOKEN not in json.dumps(rr))

    print("\npictures: only one the doc names, inside its root, of a picture type")
    w = _world()
    idx = D.Docs(w["home"])
    got = idx.asset("alpha:design.md", "img/s.png")
    check("a picture the doc names", got == (_png(), "image/png"))
    check("not one it names outside its root", idx.asset("alpha:design.md", "../../outside/pic.png") is None)
    check("not one it does not name", idx.asset("alpha:design.md", "img/unnamed.png") is None)
    check("not a symlinked picture", idx.asset("alpha:design.md", "img/out.png") is None)
    check("not for an unlisted doc", idx.asset("alpha:link.md", "img/s.png") is None)
    check("the HTML report's own pictures too", idx.asset("alpha:report.html", "img/s.png") is not None)

    print("\nthe sandbox's raw files: a listed report, and pictures or styles beside it")
    check("a listed HTML report", idx.raw("alpha", "report.html") is not None)
    check("a stylesheet in its root", idx.raw("alpha", "style.css") is not None)
    check("not an HTML file it did not list",
          idx.raw("alpha", "leaked.md") is None and idx.raw("alpha", "linkdir/x.md") is None)
    check("not out of the root, through a link, or a secret",
          idx.raw("alpha", "../outside/x.css") is None and idx.raw("alpha", "img/out.png") is None
          and idx.raw("alpha", ".env") is None and idx.raw("beta", "x.md") is None
          and idx.raw("@artifacts", "../projects.json") is None)
    check("not a type it does not serve", idx.raw("alpha", "readme.txt") is None)

    print("\nconfined() and join(), directly")
    base = w["alpha"] / "docs"
    check("confined: a plain file", D.confined(base, "notes/plan.md") is not None)
    check("confined: refuses .., absolute, backslash, dot and secret parts, and links",
          all(D.confined(base, r) is None for r in ("../README.md", "/etc/passwd", "notes\\plan.md", "./design.md",
                                                     ".env", "secrets.md", "link.md", "linkdir/x.md", "notes/../design.md")))
    check("join resolves a relative link inside the root, and gives up outside it",
          D.join("notes/plan.md", "../design.md") == "design.md" and D.join("design.md", "img/s.png") == "img/s.png"
          and D.join("design.md", "../x.md") == "" and D.join("a.md", "https://x/y") == "")
    check("secret names", all(D.secret_name(n) for n in (".env", "prod.env", "AuthKey_X.p8", "id_rsa", "secrets.md",
                                                         "my-credentials.txt", "server.pem", "api_key.md", "private-key.txt"))
          and not any(D.secret_name(n) for n in ("design.md", "environment-notes.md", "publishing-v2.md")))


def test_docs_review_findings():
    import docs as D
    print("\nwhat review found: a checkout below its repo's root, hidden pictures, the cap, links swapped in, more secrets")
    top = Path(tempfile.mkdtemp())
    repo, home = top / "repo", top / "home"
    sub = repo / "app"
    (sub / "docs" / "priv").mkdir(parents=True)
    home.mkdir()
    (sub / "docs" / "plan.md").write_text("# Plan\n![s](priv/shot.png) ![v](v%20pic.png?v=2)\n")
    (sub / "docs" / "page.html").write_text("<title>Page</title>")
    (sub / "docs" / "priv" / "plan.md").write_text("# Ignored plan\n")
    (sub / "docs" / "priv" / "shot.png").write_bytes(_png())
    (sub / "docs" / "v pic.png").write_bytes(_png())
    (repo / ".gitignore").write_text("app/docs/priv/\n")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "Plan (tsk_5555555555)")
    (home / "projects.json").write_text(json.dumps({"b": {"title": "B", "scope": {"cwd": str(sub)}}}))
    (home / "tasks.json").write_text(json.dumps({"tsk_5555555555": {"id": "tsk_5555555555", "project": "b", "title": "x"}}))
    idx = D.Docs(home)
    ids = {d["id"] for d in idx.listing()["docs"]}
    check("a checkout that is a folder of its repo still has git's ignores applied", ids == {"b:plan.md", "b:page.html"}, ids)
    check("...and its commits and tasks read (paths relative to the checkout)",
          idx.listing()["docs"][0]["commit"] is not None and {d["task"] for d in idx.listing()["docs"]} == {"tsk_5555555555"})
    check("a picture git ignores is not served, though a listed doc names it",
          idx.asset("b:plan.md", "priv/shot.png") is None)
    check("...nor through the sandbox's raw files", idx.raw("b", "priv/shot.png") is None and idx.raw("b", "page.html") is not None)
    check("a picture named with a query or %-escapes is found", idx.asset("b:plan.md", "v%20pic.png?v=2") == (_png(), "image/png"))
    check("a filtered list still says every id it has (for links between docs)",
          set(idx.listing(q="zzz-none")["ids"]) == ids)

    print("\nthe cap counts documents, and says when it stops")
    d = top / "many" / "docs"
    d.mkdir(parents=True)
    for i in range(30):
        (d / f"img{i:02}.png").write_bytes(b"x")
    for i in range(6):
        (d / f"z{i}.md").write_text(f"# {i}\n")
    (home / "projects.json").write_text(json.dumps({"m": {"title": "M", "scope": {"cwd": str(d.parent)}}}))
    saved = D.MAX_FILES
    try:
        D.MAX_FILES = 10
        a = D.Docs(home).listing()
        check("other files do not use the cap up", len(a["docs"]) == 6)
        D.MAX_FILES = 4
        a = D.Docs(home).listing()
        check("past it, the list says it stopped", len(a["docs"]) == 4 and any("stopped at 4" in e for e in a["errors"]), a["errors"])
    finally:
        D.MAX_FILES = saved

    print("\nread_confined: opened without following a link")
    base = top / "rc"
    base.mkdir()
    (base / "a.md").write_text("ok")
    (top / "secret.md").write_text("no")
    (base / "l.md").symlink_to(top / "secret.md")
    os.link(top / "secret.md", base / "h.md")
    check("a plain file reads", D.read_confined(base, "a.md", 100) == b"ok")
    check("a symlink does not, nor a hard link to a file elsewhere, nor one over the cap",
          D.read_confined(base, "l.md", 100) is None and D.read_confined(base, "h.md", 100) is None
          and D.read_confined(base, "a.md", 1) is None)
    real_confined = D.confined
    D.confined = lambda b, r: b / r          # as if it was a file when checked, and a link by the open
    try:
        check("a file swapped for a link between the check and the open is refused",
              D.read_confined(base, "l.md", 100) is None)
    finally:
        D.confined = real_confined
    for tok in ("AKIA" + "ABCDEFGHIJKLMNOP", "sk_" + "live_" + "a" * 24, "sk-" + "proj-" + "b" * 40, "AIza" + "c" * 35):
        if not D.secret_text("key " + tok):
            check(f"{tok[:6]}... is a secret", False)
            break
    else:
        check("other vendors' keys count as secrets", True)


def test_docs_routes_gate_and_sandbox():
    import threading as _th
    import urllib.error as _ue
    import urllib.request as _u
    from urllib.parse import quote
    sys.argv = ["x"]
    import docs as D
    import visualizer as V
    print("\n/api/docs, /api/doc, /api/doc/asset and /docs/raw/ only read, behind the owner gate")
    w = _world()
    saved, saved_env = V.DOCS, os.environ.get("VIZ_TAILSCALE_LOGIN")
    V.DOCS = D.Docs(w["home"])
    os.environ["VIZ_TAILSCALE_LOGIN"] = "owner@example.com"
    srv = V.make_server("127.0.0.1", 0)
    _th.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def get(path, headers=None, method="GET"):
        req = _u.Request(base + path, headers=headers or {}, method=method,
                         data=b"{}" if method == "POST" else None)
        try:
            with _u.urlopen(req, timeout=10) as r:
                return r.status, dict(r.headers), r.read()
        except _ue.HTTPError as e:
            return e.code, dict(e.headers), e.read()
    try:
        st, h, body = get("/api/docs")
        a = json.loads(body)
        check("GET /api/docs is the listing, with an ETag", st == 200 and {d["id"] for d in a["docs"]} == EXPECTED
              and h.get("ETag"))
        st, _, body = get("/api/doc?id=" + quote("alpha:design.md"))
        check("/api/doc is one doc", st == 200 and json.loads(body)["text"].startswith("# Design"))
        st, _, body = get("/api/doc?id=" + quote("alpha:../README.md"))
        check("...and only a listed one", st == 200 and not json.loads(body)["ok"])
        st, h, body = get("/api/doc/asset?id=" + quote("alpha:design.md") + "&path=img%2Fs.png")
        check("/api/doc/asset is the picture, inline, nosniff", st == 200 and body == _png()
              and h.get("Content-Type") == "image/png" and h.get("X-Content-Type-Options") == "nosniff")
        st, _, _ = get("/api/doc/asset?id=" + quote("alpha:design.md") + "&path=..%2F..%2Foutside%2Fpic.png")
        check("...and 404s one outside its root", st == 404, st)
        st, _, body = get("/api/doc?id=" + quote("alpha:report.html"))
        rep = json.loads(body)
        raw = rep.get("raw") or ""
        check("an HTML report comes with its sandbox URL", rep["ok"] and raw.startswith("/docs/raw/") and raw.endswith("/alpha/report.html"))
        st, h, body = get(raw)
        csp = h.get("Content-Security-Policy", "")
        check("/docs/raw/ serves it under the mock's policy: sandboxed, no connections, its own folder only",
              st == 200 and b"A report" in body and csp.startswith("sandbox allow-scripts")
              and "connect-src 'none'" in csp and "allow-same-origin" not in csp
              and raw.rsplit("/", 1)[0] + "/" in csp and h.get("X-Content-Type-Options") == "nosniff", csp)
        cap = raw.split("/")[3]
        st, _, _ = get(raw.rsplit("/", 1)[0] + "/img/s.png")
        check("...and a picture beside it", st == 200)
        st, _, _ = get(raw.replace(cap, "0" * 32))
        check("a wrong cap is a 404", st == 404, st)
        st, _, _ = get(f"/docs/raw/{cap}/alpha/link.md")
        check("a cap does not reach a link, or a file it does not serve", st == 404, st)
        st, _, _ = get(f"/docs/raw/{V.doc_cap('alpha', '')}/alpha/..%2F..%2Foutside%2Fx.css")
        check("...nor out of the root", st == 404, st)
        serve = {"X-Forwarded-For": "100.64.0.2", "X-Forwarded-Host": "mini.tail1.ts.net"}
        for path in ("/api/docs", "/api/doc?id=" + quote("alpha:design.md"), raw,
                     "/api/doc/asset?id=" + quote("alpha:design.md") + "&path=img%2Fs.png"):
            st1, _, _ = get(path, dict(serve, **{"Tailscale-User-Login": "intruder@example.com"}))
            st2, _, _ = get(path, serve)
            st3, _, b3 = get(path, dict(serve, **{"Tailscale-User-Login": "owner@example.com"}))
            if not (st1 == 403 and st2 == 403 and st3 == 200):
                check(f"{path}: the owner only, through serve", False, (st1, st2, st3))
                break
        else:
            check("through tailscale serve: another login and no login are refused, the owner is served", True)
        st, _, _ = get("/api/docs", {"Origin": "null", "Sec-Fetch-Site": "cross-site", "Sec-Fetch-Dest": "empty"})
        check("a sandboxed page (a report's own script) cannot read /api/docs", st == 403, st)
        for path in ("/api/docs", "/api/doc", "/api/doc/asset"):
            st, _, _ = get(path, {"Content-Type": "application/json"}, "POST")
            if st != 404:
                check(f"there is no POST {path}", False, st)
                break
        else:
            check("none of them takes a POST", True)
    finally:
        srv.shutdown()
        V.DOCS = saved
        if saved_env is None:
            os.environ.pop("VIZ_TAILSCALE_LOGIN", None)
        else:
            os.environ["VIZ_TAILSCALE_LOGIN"] = saved_env
    src_ = ast.unparse(next(n for n in ast.walk(ast.parse((BASE / "visualizer.py").read_text()))
                            if isinstance(n, ast.FunctionDef) and n.name == "do_POST"))
    check("do_POST names no docs route", "/api/doc" not in src_ and "/docs/raw" not in src_)


DOCS_DRIVER = r"""
const fs = require("fs");
const src = fs.readFileSync(process.argv[2], "utf8");
process.on("unhandledRejection", e => { console.error(e); process.exit(1); });
function el(id) {
  return {id, textContent: "", value: "", innerHTML: "", style: {}, dataset: {}, children: [], className: "",
    attrs: {}, setAttribute(k, v) { this.attrs[k] = v; }, getAttribute(k) { return this.attrs[k]; },
    classList: {add() {}, remove() {}, toggle() {}, contains() { return false; }},
    appendChild(c) { return c; }, addEventListener(k, f) { (this.on = this.on || {})[k] = f; },
    querySelector() { return null; }, querySelectorAll() { return []; }, focus() {}};
}
const els = {};
const byId = id => els[id] || (els[id] = el(id));
globalThis.document = {getElementById: byId, createElement: () => el("new"), hidden: false,
  querySelector: () => null, querySelectorAll: () => [], addEventListener() {}, body: el("body")};
globalThis.window = {addEventListener() {}, location: {search: ""}, innerWidth: 375};
globalThis.setInterval = () => 0;
globalThis.setTimeout = () => 0;
const asked = [];
const listing = JSON.parse(process.argv[3]);
const docs = JSON.parse(process.argv[4]);
globalThis.fetch = async (url, opts) => {
  asked.push({url, method: (opts && opts.method) || "GET"});
  let out = {ok: true};
  if (url.startsWith("/api/docs")) out = listing;
  else if (url.startsWith("/api/doc?id=")) out = docs[decodeURIComponent(url.split("=")[1])] || {ok: false, error: "not a document the Docs tab lists"};
  else if (url.startsWith("/api/sessions")) out = {sessions: [], slack: {}};
  else if (url.startsWith("/api/stats")) out = {total_cost: 0, cache_rate: null, threads: 0, days: [], models: []};
  return {status: 200, headers: {get: () => null}, json: async () => out};
};
(0, eval)(src + `;globalThis.__t = {md, rsMd, dcListHtml, dcReader, mdBlocks, dcLinks, openLink, deskQuery, docIsOpen, rsReportsPage, rsClick, tpDocs};
  globalThis.__set = o => { if ("answer" in o) dcAnswer = o.answer; if ("docs" in o) Object.assign(dcDocs, o.docs);
    if ("rs" in o) rsAnswer = o.rs; };
  globalThis.__get = () => ({open: dcOpen, project: dcProject, q: dcQ});`);
const T = globalThis.__t, set = globalThis.__set, tick = () => new Promise(r => setImmediate(r));
(async () => {
  const out = {};
  set({answer: listing, docs});
  out.list = T.dcListHtml(listing);
  out.empty = T.dcListHtml({ok: true, docs: [], projects: []});
  out.failed = T.dcListHtml(Object.assign({}, listing, {ok: false, error: "disk gone"}));
  out.design = T.dcReader("alpha:design.md");
  out.plan = T.dcReader("alpha:notes/plan.md");
  out.html = T.dcReader("alpha:report.html");
  out.txt = T.dcReader("alpha:readme.txt");
  out.missing = T.dcReader("alpha:nope.md");      // read, and refused
  const evil = '<img src=x onerror=alert(1)>"';
  out.evil = T.mdBlocks("# " + evil + "\n\n" + evil + " [x](javascript:alert(1)) [y](" + evil + ") ![p](../../../etc/x.png)\n",
                        T.dcLinks({id: "alpha:design.md", root: "alpha", path: "design.md", source: "docs"}));
  const smug = "[a](https://x/onmouseover=onerror=alert;throw[document.domain]//) [b](https://y/\x00K0\x00)\n";
  out.smuggle = T.mdBlocks(smug, T.dcLinks({id: "alpha:design.md", root: "alpha", path: "design.md", source: "docs"}))
    + T.rsMd(smug, "x.md") + T.md("```\nx\n```\n\x00F0\x00 [c](https://z/\x00F0\x00)");
  set({rs: {ok: true, reports: [{name: "a_2026-01-01.md", title: "A", date: "2026-01-01", kind: "study"}]}});
  out.reports = T.rsReportsPage();
  out.tpDocs = T.tpDocs(listing.docs.filter(d => d.task === "tsk_3333333333"));
  await T.openLink(new URLSearchParams("view=docs&project=alpha&dq=margin&doc=" + encodeURIComponent("alpha:design.md")));
  for (let i = 0; i < 6; i++) await tick();
  out.link = {open: T.docIsOpen(), state: globalThis.__get(), query: T.deskQuery().toString(), html: byId("dclist").innerHTML.slice(0, 3000)};
  out.asked = asked.map(a => a.url);
  out.methods = [...new Set(asked.filter(a => a.url.startsWith("/api/doc")).map(a => a.method))];
  console.log(JSON.stringify(out));
})();
"""


def test_docs_tab_draws():
    sys.argv = ["x"]
    import docs as D
    import visualizer as V
    print("\nthe Docs tab draws the list and each kind of doc with the page's own functions")
    js = re.search(r"<script>(.*?)</script>", V.PAGE, re.S).group(1)
    for name in ("toggleDocs", "openDoc", "refreshDocs", "dcReader", "dcListHtml", "dcLinks", "mdBlocks", "mdInline", "tpDocs"):
        check(f"{name}() is defined", re.search(rf"function\s+{name}\b", js) is not None)
    check("the sidebar and More both open it", "deskNav('docs')" in V.PAGE and "moreGo('docs')" in V.PAGE)
    block = js[js.index("// --- the Docs tab ---"):js.index("// --- Conversations ---")]
    check("its script posts nothing and calls no action",
          "POST" not in block and "fetch(" not in block and "taskCall" not in block and "bot_call" not in block
          and set(re.findall(r'readJSON\("([^"?]+)', block)) == {"/api/docs", "/api/doc"}, re.findall(r'readJSON\("([^"]+)', block))
    check("an HTML report's frame is the Playground's sandbox, scripts alone",
          'iframe sandbox="${MOCK_SANDBOX}"' in block and V.MOCK_SANDBOX == "allow-scripts")
    tp = js[js.index("async function loadTaskPage()"):js.index("// Open its thread in the dashboard")]
    check("a task's page asks Docs for what it wrote or delivered, and lists each, opening it in Docs",
          'readJSON("/api/docs?task=" + encodeURIComponent(id))' in tp and '"docs"' in js[js.index("const TP_SECTIONS"):][:200]
          and 'pgSection("docs", "Docs", pg.docs.length, tpDocs(pg.docs))' in js
          and 'onclick="openDoc(this.dataset.doc)"' in js[js.index("function tpDocs"):][:400])
    shots = (BASE / "bin" / "dashshots").read_text()
    check("bin/dashshots photographs it", '("docs", "/?view=docs")' in shots and "DOCS_FIXTURE" in shots)
    node = shutil.which("node")
    if not node:
        node_missing("cannot run the page's own javascript")
        return
    w = _world()
    idx = D.Docs(w["home"])
    listing = idx.listing()
    docs = {i: idx.read(i) for i in EXPECTED | {"alpha:nope.md"}}
    for i in ("alpha:report.html",):
        docs[i]["raw"] = V.doc_raw_url("alpha", "report.html")
    d = Path(tempfile.mkdtemp())
    (d / "dash.js").write_text(js)
    (d / "drive.js").write_text(DOCS_DRIVER)
    p = subprocess.run([node, str(d / "drive.js"), str(d / "dash.js"), json.dumps(listing), json.dumps(docs)],
                       capture_output=True, text=True, timeout=120)
    if p.returncode != 0:
        check("the Docs tab's javascript runs", False, p.stderr.strip()[-1500:])
        return
    o = json.loads(p.stdout.strip().splitlines()[-1])
    check("the list: a row per doc, each opening it", o["list"].count('data-dc="open"') == len(EXPECTED)
          and "7 documents" in o["list"])
    check("an empty list says so, and a failed read says why beside what it had",
          "No documents yet" in o["empty"] and "disk gone" in o["failed"] and o["failed"].count('data-dc="open"') == len(EXPECTED))
    ds = o["design"]
    check("markdown: tables render, and its own title heading is not drawn twice",
          "<table>" in ds and '<h3 class="dc-h">Design</h3>' in ds and "<h2>Design</h2>" not in ds)
    check("a relative link to a listed doc opens it here",
          'data-dc="open" data-doc="alpha:notes/plan.md">the plan</button>' in ds)
    check("...one back up a folder too", 'data-doc="alpha:design.md">design</button>' in o["plan"], o["plan"][-600:])
    check("a link out of the docs, or to nothing listed, is text with its address",
          "up <span" in ds and "../README.md" in ds and "outside <span" in ds)
    check("its picture comes from /api/doc/asset, for this doc",
          'src="/api/doc/asset?id=alpha%3Adesign.md&amp;path=img%2Fs.png"' in ds)
    check("its commit and task are linked from it", "Design doc" in ds and 'data-dc="task" data-task="tsk_1111111111"' in ds)
    check("an HTML report opens in the sandboxed frame from /docs/raw/, and nothing of it is drawn here",
          re.search(r'<iframe sandbox="allow-scripts" referrerpolicy="no-referrer" title="A report" src="/docs/raw/[0-9a-f]{32}/alpha/report.html">', o["html"])
          is not None and "<img src='img" not in o["html"], o["html"][-700:])
    check("plain text is preformatted", '<pre class="dc-pre">Plain notes\nsecond line\n</pre>' in o["txt"])
    check("a doc it cannot read says why", "not a document the Docs tab lists" in o["missing"])
    ev = o["evil"]
    check("doc text is escaped, never markup, and no script link or traversal picture is made",
          "<img src=x" not in ev and "&lt;img src=x onerror=alert(1)&gt;" in ev and 'href="javascript' not in ev
          and "<img" not in ev, ev)
    sm = o["smuggle"]
    check("a placeholder smuggled into a doc expands to nothing: no markup inside an attribute",
          not re.search(r'href="[^"]*<', sm) and "onmouseover=" not in re.sub(r'href="[^"]*"', "", sm), sm)
    check("the Research tab's Reports list opens each in Docs",
          'data-rs="docs" data-doc="a_2026-01-01.md"' in o["reports"] and "opens in Docs" in o["reports"])
    check("the task page's list: each doc it delivered, opening in Docs",
          o["tpDocs"].count('onclick="openDoc(this.dataset.doc)"') == 3 and "Findings v2" in o["tpDocs"])
    lk = o["link"]
    check("?view=docs&project=&dq=&doc= opens that doc, and the address keeps it",
          lk["open"] and lk["state"] == {"open": "alpha:design.md", "project": "alpha", "q": "margin"}
          and "view=docs" in lk["query"] and "doc=alpha%3Adesign.md" in lk["query"] and "dq=margin" in lk["query"]
          and '<h3 class="dc-h">Design</h3>' in lk["html"], lk)
    check("it only GETs its own routes", o["methods"] == ["GET"], o["methods"])
