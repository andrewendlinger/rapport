"""A report's history: a git repository whose git dir is .rapport/history/ and whose work tree
is the report folder, with one commit (a snapshot) per event worth going back to, and
`rapport history` to list, show, diff and restore them.

Events, each a commit's Rapport-Kind: create (`rapport init`), start (the first snapshot of a
report that had none), edit (serve start, an explicit build: only when the sources changed),
round (a feedback round begins), resolve (`rapport feedback resolve`), restore, publish
(`rapport confluence record`) and save (`rapport history save`). Every message ends in git
trailers a tool can read without guessing; references/state.md documents them as stable.

What is tracked is the report's sources, never the whole folder, since report.md may sit at a
project's root: the source, rapport.toml and rapport-learned.toml, assets/, rapport-modules/
and rapport-presets/ in the folder, and the files the last build read inside it (the "files"
list in blocks.json). Files over report.max_inline_mb are left out.

There is no .git in the report folder: inside a project repo a nested one turns the folder into
an embedded repository, and the project stops tracking report.md. So every call names both
--git-dir and --work-tree, nothing absolute is stored (a moved folder keeps working), and the
repo is bare to anyone running git there by hand.

Isolated from the user's git: no system or global config, the repo's own config rewritten to a
few known keys (a cloned project could ship a .rapport/history/config whose filter runs code),
no hooks, no signing, author "rapport", and plumbing (commit-tree, update-ref) instead of
`git commit`. Snapshots never fail the command they ride on: without git, or when git fails,
they warn once and the command carries on.
"""

from __future__ import annotations

import functools
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from dataclasses import dataclass
from pathlib import Path

from .store import StateFile, module_store
from .util import BLOCKS_FILE, STATE_DIR, RapportError, atomic_write, bump_version, collapse_ws, read_state, state_dir

HISTORY_DIR = "history"
LOCK_FILE = "history.lock"
BRANCH = "refs/heads/main"
SOURCE_FILES = ("rapport.toml", "rapport-learned.toml")
SOURCE_DIRS = ("assets", "rapport-modules", "rapport-presets")
SKIP_DIRS = {"__pycache__", "node_modules"}
TIMEOUT = 60
QUOTE_MAX = 160         # characters of a quote in a resolve message
TEXT_MAX = 2000         # characters of a comment or thread message
SUBJECT_MAX = 120
IDENTITY = {"GIT_AUTHOR_NAME": "rapport", "GIT_AUTHOR_EMAIL": "rapport@localhost",
            "GIT_COMMITTER_NAME": "rapport", "GIT_COMMITTER_EMAIL": "rapport@localhost"}
# on every call, over whatever config there is: no hooks, no signing, no pager or colour
FLAGS = ("--no-pager", "--literal-pathspecs", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
         "-c", "core.untrackedCache=false", "-c", "commit.gpgSign=false", "-c", "log.showSignature=false",
         "-c", "color.ui=false", "-c", "core.quotePath=false", "-c", "core.autocrlf=false", "-c", "gc.auto=0")
PROBED = ("filemode", "ignorecase", "precomposeunicode", "symlinks")   # what git init found out about the disk
VERSION_RE = re.compile(r"[vV](\d+)")
TRAILER_RE = re.compile(r"^(Rapport-[A-Za-z-]+): ?(.*)$")
CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")

_warned: set[str] = set()
_threads: list[threading.Thread] = []
_threads_guard = threading.Lock()


class GitError(RapportError):
    """git failed, or isn't there: a snapshot warns, `rapport history` reports it."""


class NoGit(GitError):
    pass


def warn(message: str, key: str | None = None) -> None:
    """Once per process and kind of problem: a long-running server must not repeat it on every event."""
    key = key or message
    if key not in _warned:
        _warned.add(key)
        print(f"warning: history: {message}", file=sys.stderr, flush=True)


@functools.cache
def git_available() -> bool:
    path = shutil.which("git")
    if not path:
        return False
    if sys.platform == "darwin" and path == "/usr/bin/git":
        # Apple's stub: without the command line tools, every call opens an install dialog
        try:
            return subprocess.run(["xcode-select", "-p"], capture_output=True, timeout=5).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False
    return True


def _env() -> dict:
    """The caller's environment without its GIT_* (a GIT_DIR from a hook, a GIT_INDEX_FILE) and
    without any config but the repo's own; C locale, so output parses the same everywhere."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(IDENTITY, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0",
               HOME=os.devnull, XDG_CONFIG_HOME=os.devnull, LC_ALL="C", LANGUAGE="C", PAGER="cat")
    return env


# ── settings ────────────────────────────────────────────────────────────────── #
@dataclass
class Settings:
    enabled: bool = True
    source: str = "report.md"
    output: str = "report.html"
    limit: int = 8 * 1024 * 1024        # bytes: larger files are left out


def settings(report_dir: Path, cfg=None) -> Settings:
    """What a snapshot needs from the config. Without one at hand (a hook deep in the feedback
    store), it loads it; a report whose config doesn't load still gets snapshots."""
    if cfg is None:
        from . import config as config_mod
        try:
            cfg, _ = config_mod.load_for_report(report_dir)
        except Exception:  # noqa: BLE001 - broken front matter: the report's sources still count
            try:
                cfg = config_mod.load(report_dir)
            except Exception:  # noqa: BLE001
                return Settings()
    try:
        limit = int(float(cfg.get("report.max_inline_mb", 8)) * 1024 * 1024)
    except (TypeError, ValueError):
        limit = Settings.limit
    return Settings(enabled=cfg.get("history.enabled", True) is not False,
                    source=Path(str(cfg.get("report.source", "report.md"))).as_posix(),
                    output=Path(str(cfg.get("report.output", "report.html"))).as_posix(), limit=limit)


# ── what is tracked ─────────────────────────────────────────────────────────── #
def build_files(work: Path) -> list[str]:
    """The files the last written build read inside the report folder (blocks.json "files")."""
    try:
        files = json.loads((state_dir(work) / BLOCKS_FILE).read_text(encoding="utf-8")).get("files")
    except (OSError, ValueError, AttributeError):
        return []
    return [f for f in files if isinstance(f, str)] if isinstance(files, list) else []


def sources(work: Path, s: Settings) -> list[str]:
    """The report's sources as paths relative to its folder: never .rapport/, the built page or a
    file over the size limit (the source itself always counts), never anything else in a folder
    that is also a project's root."""
    candidates = [s.source, *SOURCE_FILES]
    for d in SOURCE_DIRS:
        root = work / d
        if root.is_symlink():
            candidates.append(d)
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(x for x in dirnames if not x.startswith(".") and x not in SKIP_DIRS)
            candidates += [Path(dirpath, f).relative_to(work).as_posix() for f in filenames if not f.startswith(".")]
    candidates += build_files(work)
    out = set()
    for rel in candidates:
        path = Path(rel)
        if path.is_absolute() or not path.parts or ".." in path.parts or path.parts[0] in (STATE_DIR, ".git"):
            continue
        rel = path.as_posix()
        if rel == s.output or any((work / p).is_symlink() for p in list(path.parents)[:-1]):
            continue            # git won't add a path through a symlinked folder
        full = work / path
        try:
            if full.is_symlink():
                out.add(rel)
            elif full.is_file() and (rel == s.source or full.stat().st_size <= s.limit):
                out.add(rel)
        except OSError:
            continue
    return sorted(out)


# ── the repository ──────────────────────────────────────────────────────────── #
@dataclass
class Head:
    commit: str
    tree: str


class Repo:
    def __init__(self, report_dir: Path):
        self.work = Path(report_dir).resolve()
        self.dir = state_dir(self.work) / HISTORY_DIR

    def exists(self) -> bool:
        return (self.dir / "HEAD").is_file()

    def guard(self) -> None:
        """Never through a symlink: a committed `.rapport/history -> ../.git` (or a linked .rapport)
        would make another repository the history, the project's own included: its config
        rewritten, a commit on its branch. The work tree is resolved, so any link below it shows."""
        if self.dir.resolve() != self.dir:
            raise GitError(f"{self.dir} leads elsewhere through a symlink, so no history is kept there")

    def locked(self):
        """One snapshot at a time across threads (the server's) and processes (the CLI resolving
        while the server starts a round): store.py's lock, on .rapport/history.lock."""
        self.guard()
        return StateFile(self.work, HISTORY_DIR, LOCK_FILE).locked()

    def run(self, *args: str, input: str | None = None, check: bool = True) -> subprocess.CompletedProcess:
        if not git_available():
            raise NoGit("git not found")
        self.guard()
        cmd = ["git", f"--git-dir={self.dir}", f"--work-tree={self.work}", *FLAGS, *args]
        try:
            res = subprocess.run(cmd, input=input, capture_output=True, encoding="utf-8", errors="replace",
                                 env=_env(), cwd=self.work, timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            raise GitError(f"git {args[0]} took longer than {TIMEOUT} s") from None
        except OSError as e:
            raise GitError(f"git {args[0]}: {e}") from None
        if check and res.returncode:
            raise GitError(f"git {args[0]}: {(res.stderr or res.stdout).strip()[:400]}")
        return res

    def git(self, *args: str, input: str | None = None) -> str:
        return self.run(*args, input=input).stdout

    # -- setting up (callers hold the lock) --------------------------------------- #
    def init(self) -> None:
        if not git_available():
            raise NoGit("git not found")
        self.guard()
        res = subprocess.run(["git", "init", "-q", "--bare", "--template=", str(self.dir)], capture_output=True,
                             encoding="utf-8", errors="replace", env=_env(), cwd=self.work, timeout=TIMEOUT)
        if res.returncode:
            raise GitError(f"git init: {(res.stderr or res.stdout).strip()[:400]}")
        self.git("symbolic-ref", "HEAD", BRANCH)

    def sanitize(self) -> None:
        """The repo's config holds only what rapport wrote, whatever was put there since: a config
        is code (filters, aliases, a pager), and a project could ship one in its .rapport/."""
        if (self.dir / "commondir").exists():
            raise GitError(f"{self.dir} has a commondir file, so it isn't a history rapport made; move it away")
        path = self.dir / "config"
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, ValueError):
            text = ""
        if text.strip() and not re.search(r"(?mi)^\s*bare\s*=\s*true\s*$", text):
            raise GitError(f"{path} isn't a config rapport wrote (it isn't bare), so it is left alone; "
                           f"move {self.dir} away to start a new history")
        probed = dict(re.findall(rf"(?mi)^\s*({'|'.join(PROBED)})\s*=\s*(true|false)\s*$", text))
        probed = {k.lower(): v.lower() for k, v in probed.items()}
        want = ("[core]\n\trepositoryformatversion = 0\n\tbare = true\n\tlogallrefupdates = true\n"
                + "".join(f"\t{k} = {probed[k]}\n" for k in PROBED if k in probed))
        if text != want:
            atomic_write(path, want)
        # a git killed mid-way (a timeout) leaves its lock files; under our lock no other one runs
        for stale in [self.dir / "index.lock", self.dir / "HEAD.lock", *self.dir.glob("refs/heads/*.lock")]:
            stale.unlink(missing_ok=True)

    def head(self) -> Head | None:
        res = self.run("log", "-1", "--format=%H %T", "HEAD", check=False)
        if res.returncode or len(res.stdout.split()) != 2:      # no commit yet
            return None
        return Head(*res.stdout.split())

    def stage(self, files: list[str], follow=()) -> str:
        """Make the index exactly these files, as they are now; the tree it makes. A path in
        `follow` that is a symlink is kept as the text it leads to (report.md linked from
        elsewhere: a link alone would make a history without the report's text)."""
        tracked = {f for f in self.git("ls-files", "-z").split("\0") if f}
        gone = sorted(tracked - set(files))
        if gone:
            self.git("rm", "--cached", "-q", "--ignore-unmatch", "--pathspec-from-file=-", "--pathspec-file-nul",
                     input="\0".join(gone))
        linked = [f for f in files if f in follow and (self.work / f).is_symlink() and (self.work / f).is_file()]
        plain = [f for f in files if f not in linked]
        if plain:
            self.git("add", "-f", "--pathspec-from-file=-", "--pathspec-file-nul", input="\0".join(plain))
        for f in linked:
            blob = self.git("hash-object", "-w", "--stdin", input=(self.work / f).read_text(encoding="utf-8")).strip()
            self.git("update-index", "--add", "--cacheinfo", f"100644,{blob},{f}")
        missing = sorted(set(files) - {f for f in self.git("ls-files", "-z").split("\0") if f})
        if missing:     # git passes over a file in a nested repository without a word
            warn(f"git wouldn't add {', '.join(missing)} (inside another git repository?), so the history "
                 "doesn't hold them", "missing")
        return self.git("write-tree").strip()

    def stage_sources(self, s: Settings) -> str:
        return self.stage(sources(self.work, s), follow=(s.source,))

    def commit(self, tree: str, parent: str | None, message: str) -> str:
        sha = self.git("commit-tree", "--no-gpg-sign", tree, *(["-p", parent] if parent else []),
                       input=message).strip()
        self.git("update-ref", "HEAD", sha, parent or "")       # fails if HEAD moved meanwhile
        return sha

    def ready(self, s: Settings, kind: str) -> Head | None:
        """The repo, made if missing, and its newest snapshot. A report that had no history
        gets a `start` snapshot of how it is now, unless this event is its creation."""
        if not self.exists():
            self.init()
        self.sanitize()
        head = self.head()
        if head is None and kind != "create":
            tree = self.stage_sources(s)
            version = read_state(self.work).get("version", 1)
            msg = message(f"History starts here, at v{version}", "", trailers(self.work, "start"))
            head = Head(self.commit(tree, None, msg), tree)
        return head

    def snapshot(self, s: Settings, kind: str, subject: str, body: str = "", tags: dict | None = None,
                 if_changed: bool = False) -> str | None:
        """Commit the sources as they are now (the lock held). None: unchanged and if_changed."""
        head = self.ready(s, kind)
        tree = self.stage_sources(s)
        if if_changed and head and tree == head.tree:
            return None
        return self.commit(tree, head.commit if head else None, message(subject, body, tags or trailers(self.work, kind)))

    # -- reading -------------------------------------------------------------------- #
    def log(self, n: int = 0, stats: bool = True) -> list[dict]:
        """Snapshots, newest first."""
        if not self.exists() or self.head() is None:
            return []
        fmt = "--format=%x1e%H%x1f%h%x1f%aI%x1f%B%x1f"
        out = self.git("log", fmt, *(["--numstat", "--no-renames"] if stats else []),
                       *(["-n", str(n)] if n > 0 else []), "HEAD")
        return [parse_record(r) for r in out.split("\x1e")[1:]]

    def count(self) -> int:
        return int(self.git("rev-list", "--count", "HEAD").strip() or 0) if self.exists() and self.head() else 0

    def resolve(self, ref: str) -> str:
        """vN: the newest snapshot at version N, the end of the agent's pass that made it (or the
        round that followed: the report as the reader got it). Anything else: a git rev (a hash
        from the list, HEAD~2…)."""
        m = VERSION_RE.fullmatch(ref.strip())
        if m:
            n = int(m.group(1))
            at = [e for e in self.log(stats=False) if e["version"] == n]
            pick = at[0] if at else None
            if pick is None:
                raise RapportError(f"no snapshot at v{n}; `rapport history` lists them")
            return pick["rev"]
        if not ref or ref.startswith("-"):
            raise RapportError(f"not a snapshot: {ref!r}")
        res = self.run("rev-parse", "-q", "--verify", f"{ref}^{{commit}}", check=False)
        if res.returncode:
            raise RapportError(f"no snapshot {ref!r}: give vN or a rev from `rapport history`")
        return res.stdout.strip()


# ── messages ────────────────────────────────────────────────────────────────── #
def _line(text) -> str:
    return collapse_ws(CONTROL_RE.sub(" ", str(text)))


def _clip(text: str, n: int) -> str:
    return text if len(text) <= n else text[:n].rstrip() + "…"


def _block(label: str, text: str, indent: str = "  ") -> list[str]:
    """A labelled piece of reader or agent text, every line indented: no line of it can start
    with "---", which ends a message for git's trailer parser."""
    lines = CONTROL_RE.sub("", _clip(str(text).strip(), TEXT_MAX)).splitlines() or [""]
    return [f"{indent}{label}: {lines[0]}"] + [f"{indent}  {x}".rstrip() for x in lines[1:]]


def message(subject: str, body: str, tags: dict) -> str:
    subject = _clip(_line(subject).lstrip("-# ").strip(), SUBJECT_MAX) or "Snapshot"
    parts = [subject]
    if body.strip():
        parts.append(CONTROL_RE.sub("", body).strip("\n"))
    parts.append("\n".join(f"{k}: {_line(v)}" for k, v in tags.items() if v not in (None, "", [])))
    return "\n\n".join(parts) + "\n"


def open_round(work: Path) -> int | None:
    """The feedback round in progress: the newest round of an item that isn't resolved."""
    try:
        items = module_store(work, "feedback").read().get("items", [])
    except Exception:  # noqa: BLE001 - a broken feedback.json only costs the trailer
        return None
    rounds = [i["round"] for i in items if isinstance(i, dict) and i.get("status") != "resolved"
              and isinstance(i.get("round"), int) and not isinstance(i.get("round"), bool)]
    return max(rounds) if rounds else None


def trailers(work: Path, kind: str, version=None, rounds=None, items=(), extra: dict | None = None) -> dict:
    """Rapport-Kind and Rapport-Version always; Rapport-Round when a round is known (several,
    comma-separated); Rapport-Items when there are items; then the event's own."""
    if rounds is None:
        rounds = open_round(work)
    rounds = sorted(set(rounds)) if isinstance(rounds, (list, set, tuple)) else ([rounds] if rounds else [])
    out = {"Rapport-Kind": kind,
           "Rapport-Version": version if version is not None else read_state(work).get("version", 1),
           "Rapport-Round": ", ".join(map(str, rounds)),
           "Rapport-Items": ", ".join(items)}
    return {**out, **(extra or {})}


def parse_trailers(text: str) -> dict:
    paras = text.strip("\n").split("\n\n")
    if len(paras) < 2:
        return {}
    return {m.group(1): m.group(2).strip() for line in paras[-1].splitlines() if (m := TRAILER_RE.match(line))}


def _int(value) -> int | None:
    try:
        return int(str(value).split(",")[-1])
    except (TypeError, ValueError):
        return None


def parse_record(record: str) -> dict:
    rev, short, date, text, stat = (record.split("\x1f", 4) + [""] * 5)[:5]
    tags = parse_trailers(text)
    subject, _, rest = text.strip("\n").partition("\n")
    body = rest.strip("\n")
    if tags:
        body = body.rpartition("\n\n")[0] if "\n\n" in body else ""
    added = removed = 0
    files = []
    for line in stat.strip("\n").splitlines():
        cols = line.split("\t", 2)
        if len(cols) == 3:
            added += int(cols[0]) if cols[0].isdigit() else 0
            removed += int(cols[1]) if cols[1].isdigit() else 0
            files.append(cols[2])
    rounds = [r for r in (_int(x) for x in tags.get("Rapport-Round", "").split(",") if x.strip()) if r is not None]
    return {"rev": rev, "short": short, "date": date, "kind": tags.get("Rapport-Kind"),
            "version": _int(tags.get("Rapport-Version")), "round": max(rounds) if rounds else None,
            "items": [x.strip() for x in tags.get("Rapport-Items", "").split(",") if x.strip()],
            "subject": subject, "body": body, "added": added, "removed": removed, "files": files,
            "trailers": tags}


def resolve_body(items: list[dict]) -> str:
    """Per item: id and actions, a quote excerpt (or what it was about), the comment, the thread."""
    out = []
    for it in items:
        labels = it.get("action_labels") or {}
        acts = [(labels.get(a) or {}).get("label", a) for a in it.get("actions") or []] or ["Comment"]
        out.append(f"{it.get('id')} · {', '.join(map(str, acts))}")
        t = it.get("target") or {}
        if t.get("quote"):
            out.append(f"  quote: \"{_clip(_line(t['quote']), QUOTE_MAX)}\"")
        elif t.get("kind") == "report":
            out.append("  about: the whole report")
        elif t.get("kind") == "block":
            out.append(f"  about: the whole {t.get('module') or 'block'}")
        if it.get("comment"):
            out += _block("comment", it["comment"])
        thread = [m for m in it.get("thread") or [] if isinstance(m, dict) and m.get("text")]
        if thread:
            out.append("  thread:")
            for m in thread:
                out += _block(str(m.get("by") or "?"), m["text"], "    ")
    return "\n".join(out)


# ── events: what the rest of rapport calls ──────────────────────────────────── #
def snapshot(report_dir: Path, kind: str, subject: str, *, cfg=None, body: str = "", version=None, rounds=None,
             items=(), extra: dict | None = None, if_changed: bool = False) -> str | None:
    """Commit the report's sources as one event; raises GitError. None: history is off, or
    nothing changed and if_changed."""
    repo = Repo(report_dir)
    s = settings(repo.work, cfg)
    if not s.enabled:
        return None
    if not git_available():
        raise NoGit("git not found")
    with repo.locked():
        tags = trailers(repo.work, kind, version, rounds, items, extra)
        return repo.snapshot(s, kind, subject, body, tags, if_changed)


def _safely(fn, *args, **kw):
    """Snapshots ride on other commands: a missing git or a failing one never fails them."""
    try:
        return fn(*args, **kw)
    except NoGit:
        warn("git not found, so no history is kept (install git, or set [history] enabled = false)", "nogit")
    except Exception as e:  # noqa: BLE001 - history must never fail build, serve, resolve, init or record
        warn(f"no snapshot taken ({e}); if this keeps happening, move .rapport/history/ away to start "
             "a new history", "failed")
    return None


def created(report_dir: Path) -> None:
    """`rapport init`."""
    _safely(snapshot, report_dir, "create", "Report created")


EDIT_SUBJECTS = {"serve": "Edits found at serve start", "build": "Edits found at build",
                 "init": "The report before init --force replaced it"}


def edited(report_dir: Path, cfg=None, why: str = "build") -> None:
    """Serve start, an explicit build, init --force: the sources as they are, if they changed."""
    _safely(snapshot, report_dir, "edit", EDIT_SUBJECTS.get(why, "Edits"), cfg=cfg, if_changed=True)


def round_began(report_dir: Path, n: int, version) -> None:
    """A feedback round begins (changes.round_for, under the feedback store's lock). The snapshot
    runs on a thread of its own, so the reader's comment doesn't wait for git and the store's
    lock is never held across a commit. Not a daemon: `rapport feedback add` waits for it."""
    if version is None:
        version = read_state(report_dir).get("version", 1)
    t = threading.Thread(target=_safely, args=(snapshot, report_dir, "round", f"Round {n} begins at v{version}"),
                         kwargs={"version": version, "rounds": n}, name="rapport-history", daemon=False)
    with _threads_guard:
        _threads[:] = [x for x in _threads if x.is_alive()] + [t]
    t.start()


def wait(timeout: float | None = None) -> None:
    """Until the snapshots running on threads are done."""
    with _threads_guard:
        pending = list(_threads)
    for t in pending:
        t.join(timeout)


def resolved(report_dir: Path, cfg, items: list[dict], version: int, note: str) -> None:
    """`rapport feedback resolve`: one snapshot per resolve, though a pass's resolves share their
    version. Subject "vN · FB-3: <note>"."""
    ids = [str(i.get("id")) for i in items]
    subject = f"v{version} · {', '.join(ids)}: {_line(note) or 'resolved'}"
    rounds = [r for i in items if isinstance(r := i.get("round"), int) and not isinstance(r, bool)]
    _safely(snapshot, report_dir, "resolve", subject, cfg=cfg, body=resolve_body(items), version=version,
            rounds=rounds or None, items=ids)


def published(report_dir: Path, page: dict) -> None:
    """`rapport confluence record`."""
    page_id, number = page.get("id") or "", page.get("version")
    body = f"  title: {_line(page.get('title'))}" if page.get("title") else ""
    _safely(snapshot, report_dir, "publish", f"Published to Confluence: page {page_id}, version {number}",
            body=body, extra={"Rapport-Page": page_id, "Rapport-Page-Version": number})


# ── `rapport history` ───────────────────────────────────────────────────────── #
def cli(args, report_dir: Path) -> int:
    from . import config as config_mod
    refs = list(getattr(args, "refs", None) or [])
    if refs and Path(refs[-1]).expanduser().is_dir():       # `history show v3 ./reports/q3`
        report_dir = Path(refs.pop()).expanduser().resolve()
    repo = Repo(report_dir)
    try:
        cfg, _ = config_mod.load_for_report(report_dir, getattr(args, "set", None))
    except RapportError:
        if not repo.exists():
            raise
        cfg = None          # broken front matter, say: just when a restore is wanted most
    s = settings(report_dir, cfg)
    action = args.action or "list"
    takes = {"list": (0, 0), "show": (1, 1), "diff": (0, 2), "restore": (1, 1), "save": (0, 0)}[action]
    if not takes[0] <= len(refs) <= takes[1]:
        usage = {"list": "[-n N] [--json]", "show": "<ref>", "diff": "[<ref> [<ref>]]", "restore": "<ref>",
                 "save": '-m "<message>"'}[action]
        raise RapportError(f"usage: rapport history {action} {usage}  (ref: vN or a rev from `rapport history`)")
    if action in ("restore", "save") and not s.enabled:
        raise RapportError("history is off for this report ([history] enabled = false)")
    if not git_available():
        raise RapportError("rapport history needs git, and it isn't installed")
    if action == "list":
        return _list(repo, args.n, args.json)
    if action == "save":
        msg = _line(args.message or "")
        if not msg:
            raise RapportError('usage: rapport history save -m "<what this checkpoint is>"')
        with repo.locked():
            sha = repo.snapshot(s, "save", msg, tags=trailers(repo.work, "save"))
        print(f"saved {sha[:7]}: {msg}")
        return 0
    if not repo.exists() or repo.head() is None:
        raise RapportError(f"no history yet for {report_dir}: the first serve, build, resolve or "
                           "`rapport history save` starts it")
    if action == "show":
        return _show(repo, refs[0])
    if action == "diff":
        return _diff(repo, s, refs)
    return _restore(repo, s, refs[0])


def _when(date: str) -> str:
    return date[:16].replace("T", " ")


def _list(repo: Repo, n: int, as_json: bool) -> int:
    entries = repo.log(n=max(0, n or 0))
    total = repo.count()
    if as_json:
        print(json.dumps({"report": str(repo.work), "total": total, "snapshots": entries}, indent=2, ensure_ascii=False))
        return 0
    if not entries:
        print(f"no history yet for {repo.work}: the first serve, build, resolve or `rapport history save` starts it")
        return 0
    print(f"history of {repo.work}: {total} snapshot{'s' if total != 1 else ''}, newest first")
    for e in entries:
        version = f"v{e['version']}" if e["version"] is not None else "–"
        change = f"+{e['added']} -{e['removed']}" if e["files"] else "(no change)"
        print(f"{e['short']}  {_when(e['date'])}  {e['kind'] or '?':<8} {version:<4} {e['subject']}  {change}")
    if total > len(entries):
        print(f"… {total - len(entries)} older (-n 0 shows all)")
    print("rapport history show <rev> (one change) · diff <rev> (against now) · restore <rev>")
    return 0


DIFF = ("--no-color", "--no-ext-diff", "--no-textconv", "--stat", "--patch")


def _show(repo: Repo, ref: str) -> int:
    rev = repo.resolve(ref)
    e = parse_record(repo.git("log", "-1", "--format=%H%x1f%h%x1f%aI%x1f%B%x1f", rev))
    version = f"v{e['version']}" if e["version"] is not None else "–"
    print(f"{e['short']} · {_when(e['date'])} · {e['kind'] or '?'} · {version}\n")
    print(repo.git("log", "-1", "--format=%B", rev).rstrip("\n"))
    patch = repo.git("show", "--format=", *DIFF, rev).strip("\n")
    print("\n" + (patch or "(no change to the sources: an event marker)"))
    return 0


def _diff(repo: Repo, s: Settings, refs: list[str]) -> int:
    a = repo.resolve(refs[0] if refs else "HEAD")
    if len(refs) == 2:
        b = repo.resolve(refs[1])
        out = repo.git("diff", *DIFF, a, b)
        what = f"{refs[0]} → {refs[1]}"
    else:
        with repo.locked():         # the sources as they are now, staged like a snapshot (not committed)
            repo.sanitize()
            repo.stage_sources(s)
            out = repo.git("diff", "--cached", *DIFF, a)
        what = f"{refs[0] if refs else 'the last snapshot'} → now"
    print(f"{what}\n\n{out.strip(chr(10))}" if out.strip() else f"{what}: no difference")
    return 0


def owned(path: str, s: Settings) -> bool:
    """What a restore may write or delete: the report's own files. The history also holds the
    approved writing rules (rapport-learned.toml) and files the build read elsewhere in the
    folder (a project's docs/ beside report.md), but a restore leaves those as they are."""
    return path in (s.source, "rapport.toml") or path.split("/", 1)[0] in SOURCE_DIRS


def _restore(repo: Repo, s: Settings, ref: str) -> int:
    with repo.locked():
        head = repo.ready(s, "restore")
        target = repo.resolve(ref)
        tree = repo.stage_sources(s)
        saved = None
        if tree != head.tree:       # never lose work: what's there now becomes a snapshot first
            saved = repo.commit(tree, head.commit, message(f"Edits before restoring {ref}", "",
                                                           trailers(repo.work, "edit")))
            head = Head(saved, tree)
        status = repo.git("diff", "--name-status", "--no-renames", "-z", head.commit, target).split("\0")
        changes = list(zip(status[0::2], status[1::2]))
        others = [p for _, p in changes if not owned(p, s)]
        writes = [p for st, p in changes if owned(p, s) and st != "D"]
        deletes = [p for st, p in changes if owned(p, s) and st == "D" and p != s.source]
        left = f"; left as they are: {', '.join(others)}" if others else ""
        if not writes and not deletes:
            print(f"nothing to restore: the report's files are as in {ref} ({target[:7]}) already{left}")
            return 0
        held = set(repo.git("ls-files", "-z").split("\0"))
        clash = [p for p in writes if p not in held and ((repo.work / p).exists() or (repo.work / p).is_symlink())]
        if clash:       # never overwrite a file the history doesn't hold
            raise RapportError(f"restore stopped, nothing changed: {', '.join(clash)} isn't in the history (too "
                               "large, or not a source); move it away and restore again")
        through = []    # report.md linked from elsewhere, held as text: written through the link
        if s.source in writes and (repo.work / s.source).is_symlink() \
                and repo.git("ls-tree", target, "--", s.source).startswith("100"):
            through = [s.source]
        if deletes:
            repo.git("rm", "-q", "--pathspec-from-file=-", "--pathspec-file-nul", input="\0".join(deletes))
        plain = [p for p in writes if p not in through]
        if plain:
            repo.git("checkout", target, "--pathspec-from-file=-", "--pathspec-file-nul", input="\0".join(plain))
        for p in through:
            (repo.work / p).write_text(repo.git("cat-file", "blob", f"{target}:{p}"), encoding="utf-8")
            repo.git("update-index", "--cacheinfo", f"100644,{repo.git('rev-parse', f'{target}:{p}').strip()},{p}")
        new_tree = repo.git("write-tree").strip()
        m = VERSION_RE.fullmatch(ref.strip())
        what = f"restored v{m.group(1)}" if m else f"restored {target[:7]}"
        # a version of its own: the page's version matches its content, and it ends the agent's
        # pass (feedback.Store.resolve), so the next resolve starts a new one. Under the feedback
        # store's lock, as a resolve's version, so the two can't race
        fb = module_store(repo.work, "feedback")
        with fb.locked():
            version = bump_version(repo.work, what)
            data = fb.read()
            if "pass" in data:
                data.pop("pass")
                fb.save(data)
        sha = repo.commit(new_tree, head.commit, message(
            f"v{version}: {what}", "", trailers(repo.work, "restore", version, extra={"Rapport-Restored": target})))
    print(f"{what} ({target[:7]}) → v{version}: {', '.join(writes + deletes)}{left}")
    print(f"snapshot {sha[:7]}; the state before it is {head.commit[:7]}"
          f"{' (your edits, saved first)' if saved else ''}: `rapport history restore {head.commit[:7]}` "
          "brings it back")
    return 0
