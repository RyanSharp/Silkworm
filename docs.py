"""The Docs tab: design docs and reports from every project, read-only.

One list, across every registered project, of what there is to read:

  <checkout>/docs/**        each (unarchived) project's docs folder: design
                            docs, studies, digests, deploy notes
  <home>/artifacts/<t>/*    files tasks delivered to a thread (bot.py moves a
                            turn's outbox here once it has sent it)
  <home>/outbox/<t>/**      files a turn has put out but not sent yet

Only readable documents are listed -- markdown, plain text and HTML -- and
each is linked to what wrote it: the last commit to touch it (one `git log`
per checkout, through the operator's vetted read-only git command) and, where
a landing's recorded range holds that commit, its task; an artifact to the
task that ran in its thread.

What it will never do, and why it is safe to put behind the dashboard:

  * Nothing outside those roots. A document is asked for by an id the listing
    made (`<root>:<path>`), and is served only if the listing has it now; the
    path is checked again at read time -- no component a symlink, no dot
    component, resolved inside its root -- so a file swapped for a link
    between listing and reading is refused.
  * Nothing that could be a secret: dotfiles (.env and every other), key and
    certificate files, names that say secret/credential/password/private key,
    anything git ignores in a checkout's docs/, and any file whose text holds
    a token or private key (redaction.SECRETS). What is served is scrubbed
    as well.
  * Nothing large: a document over MAX_DOC_BYTES is left out, a picture over
    MAX_ASSET_BYTES is refused, and the walk stops at MAX_FILES per root.
  * Nothing written, nothing run but read-only git.

The listing is rebuilt at most every TTL_S seconds; reads in between are
served from it.
"""
from __future__ import annotations

import os
import re
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

import jsonstore
import operator_role
import redaction

#: What the tab lists, and what each is drawn as.
DOC_TYPES = {".md": "md", ".markdown": "md", ".txt": "txt", ".html": "html", ".htm": "html"}
#: What a document may show of its own folder: pictures (and, for an HTML
#: report in its sandbox, its stylesheet). No SVG outside the sandbox: an SVG
#: is a document that can carry script.
ASSET_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
               ".gif": "image/gif", ".webp": "image/webp"}
RAW_TYPES = {**ASSET_TYPES, ".html": "text/html; charset=utf-8", ".htm": "text/html; charset=utf-8",
             ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml"}
MAX_DOC_BYTES = 2 * 1024 * 1024
MAX_ASSET_BYTES = 8 * 1024 * 1024
MAX_FILES = 3000
MAX_DEPTH = 6
TTL_S = 60
GIT_TIMEOUT_S = 20
#: Roots that are not a project's docs/ folder. A slug never holds "@".
ARTIFACTS, OUTBOX = "@artifacts", "@outbox"
#: The project filter's word for documents no project claims.
UNFILED = "-"

#: Names that are, or may be, a secret -- whatever their extension.
SECRET_NAME = re.compile(
    r"(?i)(^|[._\-\s])(env|secrets?|credentials?|passwords?|passwd|apikeys?|api[_\-]keys?"
    r"|private[_\-]keys?|id_rsa|id_ed25519|id_ecdsa|keystore|serviceaccount|service[_\-]account)([._\-\s]|$)")
SECRET_SUFFIX = {".p8", ".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".der",
                 ".mobileprovision", ".env", ".netrc", ".pgpass", ".kdbx", ".asc", ".gpg"}
#: Folders never walked (beside every dot-folder).
SKIP_DIRS = {"node_modules", "__pycache__", "venv", "build", "DerivedData"}

_TITLE_MD = re.compile(r"^#\s+(.+?)\s*#*\s*$", re.M)
_TITLE_HTML = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_H1_HTML = re.compile(r"<h1[^>]*>(.*?)</h1>", re.I | re.S)
_TAGS = re.compile(r"<[^>]+>")
_TASK_ID = re.compile(r"\btsk_[0-9a-f]{10}\b")
_DELIVERED = re.compile(r"^\d{9,11}-(.+)$")
_IMG_MD = re.compile(r"!\[[^\]]*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
_IMG_HTML = re.compile(r"""<img[^>]+src\s*=\s*["']([^"']+)["']""", re.I)


def secret_name(name: str) -> bool:
    """A file or folder name that is, or may hold, a secret."""
    if not name or name.startswith("."):
        return True
    low = name.lower()
    if any(low.endswith(s) for s in SECRET_SUFFIX):
        return True
    return bool(SECRET_NAME.search(Path(name).stem) or SECRET_NAME.search(name))


#: Beside redaction.SECRETS: other vendors' key shapes a doc must not carry.
EXTRA_SECRETS = [
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),                       # AWS access key id
    re.compile(r"\b[sr]k_live_[A-Za-z0-9]{16,}"),              # Stripe live key
    re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{32,}"),          # OpenAI-style key
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),                  # Google API key
]


def secret_text(text: str) -> bool:
    """Text that carries a token or a private key (redaction.SECRETS and
    EXTRA_SECRETS), the bearer pattern aside -- prose says 'Bearer <token>'
    about how auth works, and what is served is scrubbed of it anyway."""
    return (any(p.search(text) for p in redaction.SECRETS if "bearer" not in p.pattern)
            or any(p.search(text) for p in EXTRA_SECRETS))


def scrub(text: str) -> str:
    out = redaction.scrub(text)
    for p in EXTRA_SECRETS:
        out = p.sub("[redacted]", out)
    return out


def _safe_rel(rel: str) -> bool:
    if not isinstance(rel, str) or not rel or len(rel) > 1024:
        return False
    if rel.startswith("/") or "\\" in rel or "\x00" in rel or "\n" in rel:
        return False
    parts = rel.split("/")
    return all(p and p not in (".", "..") and not p.startswith(".") for p in parts)


def confined(base: Path, rel: str) -> Path | None:
    """<base>/<rel> if it is a regular file inside base, reached through no
    symlink and no dot or secret component; else None."""
    if not _safe_rel(rel):
        return None
    try:
        if base.is_symlink() or not base.is_dir():
            return None
        cur = base
        for part in rel.split("/"):
            if secret_name(part):
                return None
            cur = cur / part
            if cur.is_symlink():
                return None
        real, root = cur.resolve(strict=True), base.resolve(strict=True)
        real.relative_to(root)
        return cur if cur.is_file() else None
    except (OSError, ValueError, RuntimeError):
        return None


def read_confined(base: Path, rel: str, cap: int) -> bytes | None:
    """The bytes of confined(base, rel), opened without following a link
    (O_NOFOLLOW) and checked again on the open file -- still a regular file
    with one link, still inside base (by its own path, F_GETPATH) -- so a file
    swapped for a symlink after the check is refused, not followed. None if
    it is larger than cap."""
    p = confined(base, rel)
    if p is None:
        return None
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(p, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_size > cap:
            return None
        where = _fd_path(fd)
        if where is not None:
            try:
                Path(where).relative_to(base.resolve(strict=True))
            except (OSError, ValueError):
                return None
        chunks, left = [], cap + 1
        while left > 0:
            b = os.read(fd, min(left, 1 << 20))
            if not b:
                break
            chunks.append(b)
            left -= len(b)
        data = b"".join(chunks)
        return None if len(data) > cap else data
    except OSError:
        return None
    finally:
        os.close(fd)


def _fd_path(fd: int) -> str | None:
    """What path an open file has now (macOS F_GETPATH), or None elsewhere."""
    if sys.platform != "darwin":
        return None
    try:
        import fcntl
        raw = fcntl.fcntl(fd, 50, b"\0" * 1024)            # F_GETPATH
        return raw.split(b"\0", 1)[0].decode("utf-8", "replace") or None
    except (OSError, ImportError, ValueError):
        return None


def _walk(base: Path, rel_prefix: str = "", depth: int = 0, out=None, state=None):
    """(rel, DirEntry) for every document under base (DOC_TYPES): no symlinks,
    no dot or secret names, no skipped folders, at most MAX_FILES. A walk
    that stops at the cap sets state["capped"]."""
    out = [] if out is None else out
    state = {} if state is None else state
    if depth > MAX_DEPTH or len(out) >= MAX_FILES:
        state["capped"] = state.get("capped") or len(out) >= MAX_FILES
        return out
    try:
        entries = sorted(os.scandir(base), key=lambda e: e.name)
    except OSError:
        return out
    for e in entries:
        if len(out) >= MAX_FILES:
            state["capped"] = True
            break
        if e.name.startswith(".") or secret_name(e.name):
            continue
        try:
            if e.is_symlink():
                continue
            rel = f"{rel_prefix}{e.name}"
            if e.is_dir(follow_symlinks=False):
                if e.name not in SKIP_DIRS:
                    _walk(Path(e.path), rel + "/", depth + 1, out, state)
            elif e.is_file(follow_symlinks=False) and Path(e.name).suffix.lower() in DOC_TYPES:
                out.append((rel, e))
        except OSError:
            continue
    return out


def _git(repo: Path, argv: list, run=subprocess.run) -> tuple[int, str]:
    if operator_role.git_refusal(argv):
        return -1, ""
    try:
        r = run(operator_role.git_command(argv), cwd=str(repo), capture_output=True,
                text=True, errors="replace", timeout=GIT_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""
    return r.returncode, r.stdout or ""


def _title(path: Path, kind: str, fallback: str) -> tuple[str, str]:
    """(title, the text read for it -- the whole doc, up to MAX_DOC_BYTES)."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return fallback, ""
    t = ""
    if kind == "md":
        m = _TITLE_MD.search(text[:8192])
        t = m.group(1) if m else ""
    elif kind == "html":
        m = _TITLE_HTML.search(text[:16384]) or _H1_HTML.search(text[:65536])
        t = _TAGS.sub("", m.group(1)) if m else ""
    else:
        t = next((ln.strip() for ln in text[:4096].splitlines() if ln.strip()), "")
    t = re.sub(r"\s+", " ", t).strip().strip("*_`").strip()
    return (t[:160] or fallback), text


def _thread_key(dirname: str) -> str:
    return dirname.replace("__", ":")


class Docs:
    """The index. `home` is Silkworm's home (projects.json, sessions.json,
    tasks.json, artifacts/, outbox/); `clock` and `run` are for tests."""

    def __init__(self, home, clock=time.time, run=subprocess.run, ttl: float = TTL_S):
        self.home = Path(home)
        self.clock, self.run, self.ttl = clock, run, ttl
        self.lock = threading.Lock()
        self.built_at = None
        self.docs: dict = {}            # id -> record (with private "_path", "_text")
        self.roots: dict = {}           # root name -> base dir
        self.errors: list = []
        self.projects: list = []
        self._git: dict = {}            # repo -> (HEAD, {path: commit}, {sha: first-parent index})
        self._read: dict = {}           # path -> ((mtime_ns, size), title, text): unchanged, not reread
        self._fresh: dict = {}
        self.hidden: dict = {}          # project root -> (ignored, tracked or None)
        self._landings: dict = {}       # project -> [(landed head, commits, task)]

    # --- inputs, read-only -------------------------------------------------
    def _load(self, name: str) -> dict:
        try:
            got = jsonstore.load(self.home / name, default={}, repair=False)
            return got if isinstance(got, dict) else {}
        except Exception:
            return {}

    def _projects(self) -> list:
        """[(slug, title, cwd)], unarchived, one per checkout (the first named)."""
        out, seen = [], set()
        for slug, rec in self._load("projects.json").items():
            if not isinstance(rec, dict) or rec.get("archived") or "@" in str(slug):
                continue
            scope = rec.get("scope") if isinstance(rec.get("scope"), dict) else {}
            cwd = scope.get("cwd")
            if not isinstance(cwd, str) or not cwd:
                continue
            try:
                real = str(Path(cwd).resolve())
            except OSError:
                continue
            if real in seen:
                continue
            seen.add(real)
            out.append((str(slug), str(rec.get("title") or slug), Path(cwd)))
        return out

    # --- git: the last commit to touch each doc, and whose it was -----------
    def _git_info(self, repo: Path):
        code, head = _git(repo, ["rev-parse", "HEAD"], self.run)
        if code:
            return {}, {}
        key = head.strip()
        held = self._git.get(str(repo))
        if held and held[0] == key:
            return held[1], held[2]
        code, out = _git(repo, ["log", "--no-color", "--no-renames", "--relative", "-n", "3000",
                                "--format=%x1e%H%x1f%ct%x1f%s", "--name-only", "--", "docs"], self.run)
        last: dict = {}
        if not code:
            for block in out.split("\x1e"):
                head_line, _, names = block.partition("\n")
                sha, _, rest = head_line.partition("\x1f")
                at, _, subject = rest.partition("\x1f")
                if not sha.strip():
                    continue
                for n in names.splitlines():
                    n = n.strip()
                    if n and n not in last:
                        last[n] = {"sha": sha.strip(), "at": int(at or 0), "subject": subject[:200]}
        code, out = _git(repo, ["rev-list", "--first-parent", "-n", "20000", "HEAD"], self.run)
        line = {sha: i for i, sha in enumerate(out.split())} if not code else {}
        self._git[str(repo)] = (key, last, line)
        return last, line

    def _ignored(self, repo: Path) -> set:
        code, out = _git(repo, ["ls-files", "-z", "--others", "--ignored", "--exclude-standard",
                                "--", "docs"], self.run)
        # Git could not say: nothing is known not to be ignored, so nothing
        # untracked is listed (tracked files are, from the walk below).
        if code:
            return {None}
        return {p for p in out.split("\x00") if p}

    def _tracked(self, repo: Path) -> set | None:
        code, out = _git(repo, ["ls-files", "-z", "--", "docs"], self.run)
        return None if code else {p for p in out.split("\x00") if p}

    def _task_for_commit(self, slug: str, sha: str, subject: str, line: dict, tasks: dict) -> str:
        m = _TASK_ID.search(subject or "")
        if m and m.group(0) in tasks:
            return m.group(0)
        at = line.get(sha)
        if at is None:
            return ""
        for head, n, tid in self._landings.get(slug, ()):
            h = line.get(head)
            if h is not None and h <= at < h + n:
                return tid
        return ""

    def _is_hidden(self, root: str, rel: str) -> bool:
        """A path git ignores, or (git could not say) does not track, in a
        project's docs/ -- never served, picture or not."""
        ignored, tracked = self.hidden.get(root, (set(), None))
        full = f"docs/{rel}"
        return full in ignored or (tracked is not None and full not in tracked)

    # --- building the listing ----------------------------------------------
    def _add(self, rid: str, rel: str, entry, *, project: str, title_of: str, source: str,
             extra: dict) -> None:
        kind = DOC_TYPES.get(Path(entry.name).suffix.lower())
        if not kind:
            return
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            return
        if st.st_size > MAX_DOC_BYTES:
            return
        path = Path(entry.path)
        stamp = (st.st_mtime_ns, st.st_size)
        held = self._read.get(entry.path)
        if held and held[0] == stamp:
            title, text = held[1], held[2]
        else:
            title, text = _title(path, kind, entry.name)
        self._fresh[entry.path] = (stamp, title, text)
        if secret_text(text):
            self.errors.append(f"left out {rid}:{rel}: it holds what looks like a token or key")
            return
        did = f"{rid}:{rel}"
        self.docs[did] = {"id": did, "root": rid, "path": rel, "name": entry.name, "kind": kind,
                          "source": source, "project": project, "project_title": title_of,
                          "title": title, "bytes": st.st_size, "mtime": st.st_mtime,
                          "commit": None, "task": "", "thread": "",
                          **extra, "_path": str(path), "_text": text}

    def _build(self) -> None:
        self.docs, self.roots, self.errors, self._fresh, self.hidden = {}, {}, [], {}, {}
        tasks = self._load("tasks.json")
        # Each project's landings, once: (head, how many commits, task).
        self._landings = {}
        for tid, rec in tasks.items():
            landing = ((rec or {}).get("result") or {}).get("landing") or {} if isinstance(rec, dict) else {}
            if landing.get("landed") and landing.get("head"):
                try:
                    n = max(1, int(rec.get("commits") or 1))
                except (TypeError, ValueError):
                    n = 1
                self._landings.setdefault(rec.get("project"), []).append((str(landing["head"]), n, tid))
        sessions = self._load("sessions.json")
        projects = self._projects()
        titles = {s: t for s, t, _ in projects}
        counts: dict = {}
        for slug, title, cwd in projects:
            base = cwd / "docs"
            try:
                if base.is_symlink() or not base.is_dir():
                    continue
            except OSError:
                continue
            walked: dict = {}
            files = _walk(base, state=walked)
            if walked.get("capped"):
                self.errors.append(f"{slug}: stopped at {MAX_FILES} documents in docs/; the rest are not listed")
            if not files:
                continue
            self.roots[slug] = base
            code, inside = _git(cwd, ["rev-parse", "--is-inside-work-tree"], self.run)
            repo = cwd if not code and inside.strip() == "true" else None
            last, line, ignored, tracked = {}, {}, set(), None
            if repo is not None:
                ignored = self._ignored(repo)
                if None in ignored:
                    tracked = self._tracked(repo) or set()
                last, line = self._git_info(repo)
            self.hidden[slug] = (ignored, tracked)
            for rel, e in files:
                full = f"docs/{rel}"
                if full in ignored or (tracked is not None and full not in tracked):
                    continue
                c = last.get(full)
                extra = {}
                if c:
                    extra["commit"] = {k: c[k] for k in ("sha", "at", "subject")}
                    extra["task"] = self._task_for_commit(slug, c["sha"], c["subject"], line, tasks)
                self._add(slug, rel, e, project=slug, title_of=title, source="docs", extra=extra)
        # Delivered files: one per name per thread (a report sent again is the
        # same report, newest kept), linked to the task that ran there.
        by_thread: dict = {}
        for tid, rec in tasks.items():
            if isinstance(rec, dict) and rec.get("thread") and rec.get("role") != "reviewer":
                by_thread.setdefault(rec["thread"], []).append((rec.get("created") or 0, tid))
        for rid, base in ((ARTIFACTS, self.home / "artifacts"), (OUTBOX, self.home / "outbox")):
            try:
                if base.is_symlink() or not base.is_dir():
                    continue
            except OSError:
                continue
            self.roots[rid] = base
            newest: dict = {}
            walked = {}
            found = _walk(base, state=walked)
            if walked.get("capped"):
                self.errors.append(f"{rid[1:]}: stopped at {MAX_FILES} documents; the rest are not listed")
            for rel, e in found:
                if "/" not in rel or not DOC_TYPES.get(Path(e.name).suffix.lower()):
                    continue
                thread_dir = rel.split("/", 1)[0]
                m = _DELIVERED.match(e.name)
                label = m.group(1) if m else e.name
                try:
                    mt = e.stat(follow_symlinks=False).st_mtime
                except OSError:
                    continue
                k = (thread_dir, rel.rsplit("/", 1)[0], label)
                if k not in newest or mt > newest[k][2]:
                    newest[k] = (rel, e, mt, label)
            for (thread_dir, _d, _l), (rel, e, mt, label) in newest.items():
                key = _thread_key(thread_dir)
                s = sessions.get(key) if isinstance(sessions.get(key), dict) else {}
                proj = str(s.get("project") or "")
                ran = sorted(t for t in by_thread.get(key, []) if t[0] <= mt + 60)
                task = ran[-1][1] if ran else ""
                if not proj and task:
                    proj = str((tasks.get(task) or {}).get("project") or "")
                self._add(rid, rel, e, project=proj, title_of=titles.get(proj, proj),
                          source="delivered" if rid == ARTIFACTS else "outbox",
                          extra={"thread": key, "task": task, "label": label})
        for d in self.docs.values():
            if d["task"]:
                t = tasks.get(d["task"]) or {}
                d["task_title"] = str(t.get("title") or "")[:160]
            counts[d["project"]] = counts.get(d["project"], 0) + 1
        self.projects = [{"slug": s, "title": titles.get(s, s or "unfiled"), "count": n}
                         for s, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))]
        self._read = self._fresh            # only what is still listed is kept
        self.built_at = self.clock()

    def refresh(self, force: bool = False) -> None:
        if force or self.built_at is None or self.clock() - self.built_at >= self.ttl:
            self._build()

    # --- answers --------------------------------------------------------------
    @staticmethod
    def public(d: dict) -> dict:
        out = {k: v for k, v in d.items() if not k.startswith("_")}
        out["title"] = scrub(out.get("title") or "")
        if out.get("task_title"):
            out["task_title"] = scrub(out["task_title"])
        if out.get("commit"):
            out["commit"] = dict(out["commit"], subject=scrub(out["commit"].get("subject") or ""))
        return out

    def listing(self, *, task: str = "", q: str = "", project: str = "") -> dict:
        with self.lock:
            self.refresh()
            rows = list(self.docs.values())
            if task:
                rows = [d for d in rows if d["task"] == task]
            if project:
                want = "" if project == UNFILED else project
                rows = [d for d in rows if d["project"] == want]
            words = [w for w in re.split(r"\s+", (q or "").lower().strip()) if w][:8]
            hits = {}
            if words:
                kept = []
                for d in rows:
                    title = (d["title"] + " " + d["path"]).lower()
                    text = d["_text"].lower()
                    if all(w in title or w in text for w in words):
                        in_title = all(w in title for w in words)
                        at = min((text.find(w) for w in words if w in text), default=-1)
                        snip = ""
                        if at >= 0:
                            raw = d["_text"][max(0, at - 60):at + 140]
                            snip = re.sub(r"\s+", " ", re.sub(r"[*#`|>]+|\]\([^)]*\)|!?\[", " ", scrub(raw))).strip()
                        hits[d["id"]] = (0 if in_title else 1, snip)
                        kept.append(d)
                rows = kept
            rows.sort(key=lambda d: (hits.get(d["id"], (0, ""))[0], -d["mtime"], d["id"]))
            out = []
            for d in rows:
                r = self.public(d)
                if d["id"] in hits and hits[d["id"]][1]:
                    r["snippet"] = hits[d["id"]][1]
                out.append(r)
            return {"ok": True, "docs": out, "projects": self.projects,
                    "ids": sorted(self.docs) if (task or project or words) else [],
                    "built_at": self.built_at, "errors": self.errors[:20],
                    **({"q": q} if words else {})}

    def find(self, did: str):
        """(record, base) for a listed doc; its path is checked at read time."""
        if not isinstance(did, str) or ":" not in did:
            return None, None
        with self.lock:
            self.refresh()
            d = self.docs.get(did)
            base = self.roots.get(d["root"]) if d else None
        if not d or base is None:
            return None, None
        return d, base

    def _text(self, d: dict, base: Path) -> str | None:
        data = read_confined(base, d["path"], MAX_DOC_BYTES)
        return None if data is None else data.decode("utf-8", errors="replace")

    def read(self, did: str) -> dict:
        """/api/doc: one doc. Markdown and text whole (scrubbed); HTML is
        opened in the sandboxed viewer from raw(), so only its facts come."""
        d, base = self.find(did)
        if d is None:
            return {"ok": False, "error": "not a document the Docs tab lists"}
        text = self._text(d, base)
        if text is None:
            return {"ok": False, "error": "it cannot be read where it was listed (moved, linked, or over "
                                          f"{MAX_DOC_BYTES >> 20} MB)"}
        if secret_text(text):
            return {"ok": False, "error": "it now holds what looks like a token or key, so it is not shown"}
        out = dict(self.public(d), ok=True)
        if d["kind"] != "html":
            out["text"] = scrub(text)
        return out

    def asset(self, did: str, rel: str):
        """(bytes, type) of a picture doc `did` itself names, from inside its
        own root and not hidden from git; or None."""
        d, base = self.find(did)
        if d is None or not isinstance(rel, str):
            return None
        want = _bare(rel)
        ctype = ASSET_TYPES.get(Path(want).suffix.lower())
        if not ctype:
            return None
        text = self._text(d, base)
        if text is None:
            return None
        named = {_bare(x) for x in set(_IMG_MD.findall(text)) | set(_IMG_HTML.findall(text))}
        if want not in named:
            return None
        target = join(d["path"], want)
        if not target or self._is_hidden(d["root"], target):
            return None
        data = read_confined(base, target, MAX_ASSET_BYTES)
        return (data, ctype) if data is not None else None

    def raw(self, root: str, rel: str):
        """(bytes, type) of a file the sandboxed HTML viewer may load: a listed
        HTML doc, or a picture / stylesheet beside one inside its root, never
        one git ignores; text of any kind refused if it holds a secret."""
        if not isinstance(root, str) or not _safe_rel(rel):
            return None
        ext = Path(rel).suffix.lower()
        ctype = RAW_TYPES.get(ext)
        if not ctype:
            return None
        with self.lock:
            self.refresh()
            base = self.roots.get(root)
            if ext in (".html", ".htm") and f"{root}:{rel}" not in self.docs:
                return None
            if base is None or self._is_hidden(root, rel):
                return None
        textual = ext in (".html", ".htm", ".css", ".svg")
        data = read_confined(base, rel, MAX_DOC_BYTES if textual else MAX_ASSET_BYTES)
        if data is None:
            return None
        if textual:
            text = data.decode("utf-8", errors="replace")
            if secret_text(text):
                return None
            data = scrub(text).encode("utf-8")
        return data, ctype


def _bare(ref: str) -> str:
    """A picture reference as a path: no query or fragment, %-escapes decoded."""
    from urllib.parse import unquote
    return unquote(ref.split("#")[0].split("?")[0])


def join(doc_rel: str, link: str) -> str:
    """A link written in the doc at `doc_rel` (relative to its root), as a
    path relative to that same root -- or "" when it leaves the root."""
    if not isinstance(link, str) or not link or link.startswith("/") or "://" in link or "\\" in link:
        return ""
    parts = doc_rel.split("/")[:-1]
    for p in link.split("/"):
        if p in ("", "."):
            continue
        if p == "..":
            if not parts:
                return ""
            parts.pop()
        else:
            parts.append(p)
    out = "/".join(parts)
    return out if _safe_rel(out) else ""
