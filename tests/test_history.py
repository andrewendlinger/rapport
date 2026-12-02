"""The report's history: a git repository in .rapport/history/ with the report folder as its
work tree, one snapshot per event, and `rapport history`."""

import json
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from conftest import GIF, write
from rapport_core import history
from rapport_core.build import build
from rapport_core.cli import main
from rapport_core.feedback import Store, make_item
from rapport_core.history import Repo
from rapport_core.serve import make_server
from rapport_core.util import read_state, state_dir

ROOT = Path(__file__).resolve().parent.parent
pytestmark = pytest.mark.skipif(not shutil.which("git"), reason="git not installed")
SRC = "## Summary\n\nAlpha stays.\n\nBeta is far too long and wordy for what it says.\n"


@pytest.fixture(autouse=True)
def fresh(monkeypatch):
    """Each test finds git anew (one of them hides it) and gets its own warnings."""
    history.git_available.cache_clear()
    monkeypatch.setattr(history, "_warned", set())
    yield
    history.wait()
    history.git_available.cache_clear()


def run(capsys, *argv):
    code = main(list(argv))
    history.wait()
    out = capsys.readouterr()
    return code, out.out + out.err


def kinds(d):
    return [e["kind"] for e in Repo(d).log()]


def tracked(d, rev="HEAD"):
    return Repo(d).git("ls-tree", "-r", "--name-only", rev).split()


def git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, capture_output=True,
                          text=True, check=True, timeout=30).stdout


def comment(d, start, text):
    """A reader's comment on the block starting with `start`, as the server's route makes it."""
    res = build(d)
    bid = next(k for k, v in res.blocks.items() if v["src"].startswith(start))
    item = make_item({"target": {"kind": "text", "blocks": [bid], "quote": start}, "comment": text},
                     res.config, res.blocks, 1)
    added = Store(d).add(item, res.blocks)
    history.wait()
    return added


# ── where it lives ─────────────────────────────────────────────────────────── #
def test_a_report_gets_a_history_and_never_a_dot_git(capsys, isolated_home):
    d = isolated_home / "proj" / "reports" / "r"
    run(capsys, "init", str(d), "--title", "Cache")
    write(d / "report.md", SRC)
    run(capsys, "build", str(d))
    run(capsys, "build", str(d))                    # unchanged: no second edit snapshot
    assert kinds(d) == ["edit", "create"]
    assert not any(p.name == ".git" for p in isolated_home.rglob(".git"))
    config = (state_dir(d) / "history" / "config").read_text()
    assert "bare = true" in config and "worktree" not in config     # nothing absolute: the folder may move


def test_the_outer_repo_still_tracks_the_report_and_never_sees_the_history(report, capsys):
    d = report(SRC, {"reports/r/assets/a.gif": GIF})
    proj = d.parent.parent
    git(proj, "init", "-q")
    run(capsys, "build", str(d), "--set", "history.enabled=false")
    git(proj, "add", "-A")
    git(proj, "commit", "-qm", "report")
    before = git(proj, "status", "--porcelain")
    run(capsys, "history", "save", "-m", "checkpoint", "-C", str(d))
    run(capsys, "feedback", "add", "say more", "--quote", "Alpha stays", "-C", str(d))
    run(capsys, "feedback", "resolve", "FB-1", "--note", "said more", "-C", str(d))
    assert kinds(d) == ["resolve", "round", "save", "start"]
    assert git(proj, "status", "--porcelain") == before == ""
    write(d / "report.md", SRC + "\nMore.\n")
    assert git(proj, "status", "--porcelain") == " M reports/r/report.md\n"     # not an embedded repo
    assert "reports/r/report.md" in git(proj, "ls-files")


def test_a_report_at_a_project_root_tracks_its_sources_only(report, capsys):
    files = {"reports/r/figures/plot.gif": GIF, "reports/r/assets/logo.gif": GIF,
             "reports/r/assets/huge.bin": b"x" * 4096, "reports/r/assets/.DS_Store": b"x",
             "reports/r/src/main.py": "print()\n", "reports/r/README.md": "# project\n",
             "reports/r/data/table.csv": "a,b\n", "reports/r/rapport.toml": "[report]\nmax_inline_mb = 0.002\n"}
    d = report(SRC + "\n![plot](figures/plot.gif)\n", files)
    (d / ".git").mkdir()
    run(capsys, "build", str(d))
    assert tracked(d) == ["assets/logo.gif", "figures/plot.gif", "rapport.toml", "report.md"]


# ── events ─────────────────────────────────────────────────────────────────── #
def test_rounds_and_resolves_are_snapshots_with_trailers(report, capsys):
    d = report(SRC)
    run(capsys, "build", str(d))
    comment(d, "Beta", "Shorter, please.\n--- and keep the point")
    comment(d, "Alpha", "fine")                         # the same round: no second round snapshot
    write(d / "report.md", SRC.replace("far too long and wordy for what it says", "short"))
    code, out = run(capsys, "feedback", "resolve", "FB-1", "FB-2", "--note", "Cut Beta to two words", "-C", str(d))
    assert code == 0, out
    resolve, rnd, start = Repo(d).log()
    assert (rnd["kind"], rnd["round"], rnd["version"], rnd["files"]) == ("round", 1, 1, [])
    assert resolve["subject"] == "v2 · FB-1, FB-2: Cut Beta to two words" and resolve["files"] == ["report.md"]
    assert resolve["trailers"] == {"Rapport-Kind": "resolve", "Rapport-Version": "2", "Rapport-Round": "1",
                                   "Rapport-Items": "FB-1, FB-2"}
    assert 'FB-1 · Comment\n  quote: "Beta"\n  comment: Shorter, please.\n    --- and keep the point' in resolve["body"]
    # git's own parser finds the trailers too: no line of a comment ends the message for it
    kinds_by_git = Repo(d).git("log", "--format=%(trailers:key=Rapport-Kind,valueonly)").split()
    assert kinds_by_git == ["resolve", "round", "start"]


def test_the_thread_goes_into_the_resolve_message(report):
    d = report(SRC)
    item = {"id": "FB-3", "actions": ["verbose"], "action_labels": {"verbose": {"label": "Too verbose"}},
            "comment": "trim", "target": {"kind": "text", "quote": "Beta is far too long"}, "round": 2,
            "thread": [{"by": "agent", "text": "All of it?", "at": "2026-12-01T10:00:00+00:00"},
                       {"by": "reader", "text": "Just the end.", "at": "2026-12-01T10:05:00+00:00"}]}
    history.resolved(d, None, [item], 4, "Trimmed the end")
    assert Repo(d).log()[0]["body"] == ('FB-3 · Too verbose\n  quote: "Beta is far too long"\n  comment: trim\n'
                                        "  thread:\n    agent: All of it?\n    reader: Just the end.")


def test_serve_start_snapshots_edits_but_its_rebuilds_dont(report):
    d = report(SRC)
    httpd, app, url, cfg = make_server(d, port=0, pinned=True)
    httpd.server_close()
    write(d / "report.md", SRC + "\nEdited while serving.\n")
    app.rebuild()
    assert kinds(d) == ["start"]
    httpd, app, url, cfg = make_server(d, port=0, pinned=True)
    httpd.server_close()
    assert kinds(d) == ["edit", "start"] and Repo(d).log()[0]["subject"] == "Edits found at serve start"


def test_publish_records_the_page(report, capsys, tmp_path):
    d = report(SRC)
    page = write(tmp_path / "page.json", json.dumps({"id": "123", "title": "Cache", "version": {"number": 7},
                                                     "body": "<p>Alpha stays.</p>"}))
    run(capsys, "confluence", "record", str(page), "-C", str(d))
    e = Repo(d).log()[0]
    assert (e["kind"], e["trailers"]["Rapport-Page"], e["trailers"]["Rapport-Page-Version"]) == ("publish", "123", "7")


def test_init_force_keeps_the_report_it_replaces(capsys, isolated_home):
    d = isolated_home / "r"
    run(capsys, "init", str(d))
    write(d / "report.md", "My long draft.\n")
    run(capsys, "init", str(d), "--force")
    assert kinds(d) == ["create", "edit", "create"]
    assert Repo(d).git("show", "HEAD~1:report.md") == "My long draft.\n"


def test_an_existing_report_starts_its_history_lazily(report, capsys):
    d = report(SRC, {"reports/r/.rapport/state.json": json.dumps({"version": 4})})
    assert not (state_dir(d) / "history").exists()
    run(capsys, "build", str(d))
    (e,) = Repo(d).log()
    assert (e["kind"], e["version"], e["subject"]) == ("start", 4, "History starts here, at v4")


# ── `rapport history` ─────────────────────────────────────────────────────────── #
def test_restore_round_trip(report, capsys):
    d = report(SRC, {"reports/r/assets/old.gif": GIF})
    run(capsys, "build", str(d))
    comment(d, "Beta", "shorter")
    write(d / "report.md", SRC.replace("far too long and wordy for what it says", "short"))
    (d / "assets/old.gif").unlink()
    write(d / "assets/new.gif", "GIF89a new")
    run(capsys, "feedback", "resolve", "FB-1", "--note", "cut", "-C", str(d))
    write(d / "report.md", (d / "report.md").read_text() + "\nUnsaved line.\n")     # not snapshotted yet

    code, out = run(capsys, "history", "restore", "v1", str(d))
    assert code == 0, out
    assert (d / "report.md").read_text() == SRC and (d / "assets/old.gif").read_bytes() == GIF
    assert not (d / "assets/new.gif").exists()
    assert kinds(d) == ["restore", "edit", "resolve", "round", "start"]       # nothing rewritten, nothing lost
    assert Repo(d).log()[1]["subject"] == "Edits before restoring v1"
    restore = Repo(d).log()[0]
    # a restore is a new version, like a resolve: vN names it, and the page shows it
    assert (restore["subject"], restore["version"]) == ("v3: restored v1", 3)
    assert restore["trailers"]["Rapport-Restored"] == Repo(d).log()[3]["rev"]        # the round: v1 as reviewed
    assert read_state(d)["version"] == 3 and read_state(d)["history"][-1] == {"version": 3, "note": "restored v1"}
    assert Repo(d).resolve("v3") == restore["rev"]

    back = Repo(d).log()[1]["rev"]
    code, out = run(capsys, "history", "restore", "HEAD~1", "-C", str(d))      # and back again
    assert "Unsaved line." in (d / "report.md").read_text() and (d / "assets/new.gif").exists()
    assert Repo(d).log()[0]["subject"] == f"v4: restored {back[:7]}" and read_state(d)["version"] == 4
    assert "nothing to restore" in run(capsys, "history", "restore", "HEAD", "-C", str(d))[1]
    assert read_state(d)["version"] == 4


def test_parallel_resolves_share_a_version_and_a_restore_gets_its_own(report, capsys):
    d = report(SRC)
    run(capsys, "history", "save", "-m", "first", "-C", str(d))
    write(d / "report.md", SRC + "\nLater.\n")
    run(capsys, "history", "save", "-m", "later", "-C", str(d))
    s = Store(d)
    ids = [s.add({"target": {"kind": "report"}, "actions": [], "comment": f"c{i}"})["id"] for i in range(7)]

    def resolve(i):             # what `rapport feedback resolve` does
        items, version = s.resolve([i], f"fixed {i}")
        history.resolved(d, None, items, version, f"fixed {i}")
    threads = [threading.Thread(target=resolve, args=(i,)) for i in ids[:6]]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert [h["version"] for h in read_state(d)["history"]] == [2] * 6           # one pass, one version
    assert [e["version"] for e in Repo(d).log()[:6]] == [2] * 6                  # a snapshot per resolve
    assert Repo(d).resolve("v2") == Repo(d).log()[0]["rev"]                       # vN: the end of the pass
    assert run(capsys, "history", "restore", "HEAD~7", "-C", str(d))[0] == 0      # "first"
    assert (d / "report.md").read_text() == SRC
    assert read_state(d)["version"] == 3 and Repo(d).log()[0]["subject"].startswith("v3: restored ")
    assert s.resolve([ids[6]], "after the restore")[1] == 4                        # the restore ended the pass
    # the restore's version waits for the feedback store's lock, as a resolve's does
    with s.locked():
        t = threading.Thread(target=history._restore, args=(Repo(d), history.settings(d), "HEAD~1"))
        t.start()
        t.join(1.0)
        assert t.is_alive() and read_state(d)["version"] == 4
    t.join()
    assert read_state(d)["version"] == 5


def test_restore_never_overwrites_a_file_the_history_lacks(report, capsys):
    d = report(SRC, {"reports/r/assets/a.gif": GIF})
    run(capsys, "build", str(d))
    (d / "assets/a.gif").unlink()
    run(capsys, "history", "save", "-m", "no gif", "-C", str(d))
    write(d / "assets/a.gif", "x" * 9_000_000)        # over max_inline_mb: not a source
    code, out = run(capsys, "history", "restore", "HEAD~1", "-C", str(d))
    assert code == 2 and "restore stopped" in out and (d / "assets/a.gif").stat().st_size == 9_000_000
    assert read_state(d).get("version", 1) == 1


def test_list_show_diff_and_refs(report, capsys):
    d = report(SRC)
    run(capsys, "build", str(d))
    comment(d, "Beta", "shorter")
    write(d / "report.md", SRC.replace("far too long and wordy for what it says", "short"))
    run(capsys, "feedback", "resolve", "FB-1", "--note", "Cut Beta", "-C", str(d))
    write(d / "report.md", SRC + "\nNew.\n")

    code, out = run(capsys, "history", "-C", str(d))
    lines = out.splitlines()
    assert lines[0].endswith("3 snapshots, newest first")
    assert "resolve  v2   v2 · FB-1: Cut Beta  +1 -1" in lines[1] and "round    v1   Round 1 begins at v1  (no change)" in lines[2]
    data = json.loads(run(capsys, "history", "--json", "-n", "1", str(d))[1])
    assert data["total"] == 3 and [s["kind"] for s in data["snapshots"]] == ["resolve"]
    assert set(data["snapshots"][0]) == {"rev", "short", "date", "kind", "version", "round", "items", "subject",
                                         "body", "added", "removed", "files", "trailers"}

    out = run(capsys, "history", "show", "v2", str(d))[1]
    assert "v2 · FB-1: Cut Beta" in out and "-Beta is far too long" in out and "+Beta is short." in out
    assert "(no change to the sources" in run(capsys, "history", "show", "v1", "-C", str(d))[1]    # v1: the round
    out = run(capsys, "history", "diff", "v2", "-C", str(d))[1]
    assert out.startswith("v2 → now") and "+New." in out
    out = run(capsys, "history", "diff", "v1", "v2", "-C", str(d))[1]
    assert "+Beta is short." in out and "New." not in out
    assert "no snapshot at v9" in run(capsys, "history", "show", "v9", "-C", str(d))[1]
    code, out = run(capsys, "history", "save", "-m", "Before the rewrite", str(d))
    assert code == 0 and Repo(d).log()[0]["subject"] == "Before the rewrite"


def test_switched_off(report, capsys):
    d = report("+++\n[history]\nenabled = false\n+++\n" + SRC)
    run(capsys, "build", str(d))
    run(capsys, "feedback", "add", "c", "-C", str(d))
    assert not (state_dir(d) / "history").exists()
    code, out = run(capsys, "history", "save", "-m", "x", "-C", str(d))
    assert code == 2 and "history is off" in out


# ── robustness ──────────────────────────────────────────────────────────────── #
def test_without_git_nothing_fails(report, capsys, monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    history.git_available.cache_clear()
    d = report(SRC)
    out = ""
    for argv in (["init", str(tmp_path / "new")], ["build", str(d)], ["feedback", "add", "c", "-C", str(d)],
                 ["feedback", "resolve", "FB-1", "--note", "n", "-C", str(d)]):
        code, text = run(capsys, *argv)
        assert code == 0, text
        out += text
    httpd, *_ = make_server(d, port=0, pinned=True)
    httpd.server_close()
    out += capsys.readouterr().err
    assert out.count("warning: history: git not found") == 1 and not (state_dir(d) / "history").exists()
    code, text = run(capsys, "history", "-C", str(d))
    assert code == 2 and "needs git" in text


def test_a_failing_git_warns_once_and_carries_on(report, capsys):
    d = report(SRC)
    write(state_dir(d) / "history" / "HEAD", "garbage\n")         # a broken repository
    out = ""
    for argv in (["build", str(d)], ["feedback", "add", "c", "-C", str(d)]):
        code, text = run(capsys, *argv)
        assert code == 0, text
        out += text
    history.edited(d, None, "build")
    out += capsys.readouterr().err
    assert out.count("warning: history: no snapshot taken") == 1


def test_the_users_git_setup_doesnt_leak_in(report, capsys, monkeypatch, tmp_path, isolated_home):
    d = report(SRC)
    run(capsys, "build", str(d))
    marker = tmp_path / "ran"
    hooks = tmp_path / "hooks"
    for hook in ("pre-commit", "post-commit", "reference-transaction"):
        write(hooks / hook, f"#!/bin/sh\ntouch {marker}\nexit 1\n").chmod(0o755)
    write(isolated_home / ".gitconfig", f"[core]\n\thooksPath = {hooks}\n[commit]\n\tgpgSign = true\n"
                                        "[user]\n\tname = Someone\n")
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "elsewhere"))           # as from inside another repo's hook
    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "index"))
    # a project could ship a history config whose filter runs code
    config = state_dir(d) / "history" / "config"
    write(config, config.read_text() + f"[filter \"x\"]\n\tclean = touch {marker}\n")
    write(d / ".gitattributes", "* filter=x\n")
    write(d / "report.md", SRC + "\nMore.\n")
    run(capsys, "build", str(d))
    assert kinds(d) == ["edit", "start"] and not marker.exists() and not (tmp_path / "index").exists()
    assert Repo(d).git("log", "--format=%an %ae %G?").split("\n")[:2] == ["rapport rapport@localhost N"] * 2
    assert "filter" not in config.read_text()


def test_the_folder_can_move(report, capsys, isolated_home):
    d = report(SRC)
    run(capsys, "build", str(d))
    moved = isolated_home / "elsewhere"
    shutil.move(str(d), str(moved))
    write(moved / "report.md", SRC + "\nMoved.\n")
    run(capsys, "build", str(moved))
    assert kinds(moved) == ["edit", "start"] and "Moved." in Repo(moved).git("show", "HEAD:report.md")


def test_concurrent_snapshots_queue_up(report, capsys):
    """The server commits a round while the CLI commits a resolve: threads and processes alike."""
    d = report(SRC)
    run(capsys, "history", "save", "-m", "first", "-C", str(d))
    procs = [subprocess.Popen([sys.executable, str(ROOT / "scripts" / "rapport.py"), "history", "save", "-m",
                               f"process {i}", "-C", str(d)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
             for i in range(3)]
    threads = [threading.Thread(target=history.snapshot, args=(d, "save", f"thread {i}")) for i in range(5)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    outs = [p.communicate(timeout=60)[0].decode() for p in procs]
    assert all(p.returncode == 0 for p in procs), outs
    subjects = [e["subject"] for e in Repo(d).log()]
    assert len(subjects) == 10 and sorted(subjects[:8]) == sorted([f"process {i}" for i in range(3)]
                                                                 + [f"thread {i}" for i in range(5)])
    assert Repo(d).git("rev-list", "--merges", "HEAD") == ""      # one line of history


# ── review fixes ───────────────────────────────────────────────────────────── #
def test_restore_touches_only_what_the_report_owns(report, capsys):
    """Files the build read elsewhere in the folder (a project's docs/) and the approved
    writing rules are in the history, but a restore never writes or deletes them."""
    d = report(SRC, {"reports/r/docs/fig.gif": GIF, "reports/r/assets/old.gif": GIF})
    run(capsys, "build", str(d))
    first = Repo(d).log()[0]["rev"]
    write(d / "report.md", SRC + "\n![fig](docs/fig.gif)\n")
    write(d / "rapport-learned.toml", '[[learned]]\nrule = "Say we"\n')
    write(d / "assets/new.gif", "GIF89a new")
    run(capsys, "build", str(d))
    assert {"docs/fig.gif", "rapport-learned.toml", "assets/new.gif"} <= set(tracked(d))
    code, out = run(capsys, "history", "restore", first, "-C", str(d))
    assert code == 0, out
    assert (d / "report.md").read_text() == SRC and not (d / "assets/new.gif").exists()
    assert (d / "assets/old.gif").exists()
    assert (d / "docs/fig.gif").read_bytes() == GIF and (d / "rapport-learned.toml").exists()
    assert "left as they are: docs/fig.gif, rapport-learned.toml" in out


def test_a_symlinked_history_is_refused(report, capsys, tmp_path):
    """A committed .rapport/history -> ../.git must not turn the project's repo into a history."""
    d = report(SRC)
    proj = d.parent.parent
    git(proj, "init", "-q")
    git(proj, "remote", "add", "origin", "https://example.com/x.git")
    git(proj, "add", "-A")
    git(proj, "commit", "-qm", "project")
    before = [(proj / ".git" / f).read_bytes() for f in ("config", "index")] + [git(proj, "rev-parse", "HEAD")]
    state_dir(d).mkdir()
    (state_dir(d) / "history").symlink_to(Path("../../../.git"))
    code, out = run(capsys, "build", str(d))
    assert code == 0 and "warning: history:" in out
    assert [(proj / ".git" / f).read_bytes() for f in ("config", "index")] + [git(proj, "rev-parse", "HEAD")] == before
    # the state folder itself a symlink: nothing made through it
    other = report(SRC, name="s")
    (tmp_path / "elsewhere").mkdir()
    (other / ".rapport").symlink_to(tmp_path / "elsewhere")
    assert run(capsys, "build", str(other))[0] == 0
    assert not (tmp_path / "elsewhere" / "history").exists()


def test_a_config_that_isnt_ours_is_left_alone(report, capsys):
    d = report(SRC)
    config = state_dir(d) / "history" / "config"
    git(d, "init", "-q", "--bare", str(config.parent))
    theirs = "[core]\n\tbare = false\n[remote \"origin\"]\n\turl = https://example.com/x.git\n"
    write(config, theirs)
    code, out = run(capsys, "build", str(d))
    assert code == 0 and "warning: history:" in out and config.read_text() == theirs


def test_history_works_when_the_config_doesnt_load(report, capsys):
    d = report(SRC)
    run(capsys, "build", str(d))
    good = Repo(d).log()[0]["rev"]
    write(d / "report.md", "+++\ntitle = \n+++\n" + SRC)           # broken front matter
    code, out = run(capsys, "history", "-C", str(d))
    assert code == 0 and "start" in out
    code, out = run(capsys, "history", "restore", good, "-C", str(d))
    assert code == 0 and (d / "report.md").read_text() == SRC


def test_a_source_git_wont_add_is_named(report, capsys):
    d = report(SRC + "\n![logo](vendor/lib/logo.gif)\n", {"reports/r/vendor/lib/logo.gif": GIF})
    git(d / "vendor" / "lib", "init", "-q")                         # a nested repository
    code, out = run(capsys, "build", str(d))
    assert code == 0 and "vendor/lib/logo.gif" in out and "warning: history:" in out


def test_a_symlinked_report_md_keeps_its_text(report, capsys, isolated_home):
    """report.md linked to a file elsewhere: the history holds the text, and a restore writes
    the text through the link."""
    real = write(isolated_home / "notes" / "q3.md", SRC)
    d = report("x\n")
    (d / "report.md").unlink()
    (d / "report.md").symlink_to(real)
    run(capsys, "build", str(d))
    first = Repo(d).log()[0]["rev"]
    assert Repo(d).git("show", "HEAD:report.md") == SRC
    write(real, SRC + "\nMore.\n")
    run(capsys, "build", str(d))
    assert "+More." in Repo(d).git("show", "HEAD")
    assert run(capsys, "history", "restore", first, "-C", str(d))[0] == 0
    assert (d / "report.md").is_symlink() and real.read_text() == SRC
