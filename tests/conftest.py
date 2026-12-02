import os
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from rapport_core import config as config_mod  # noqa: E402
from rapport_core import history, serve  # noqa: E402


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Every test gets its own $HOME and XDG config dir: no real user config leaks
    in. os.environ is restored afterwards (main() re-exports RAPPORT_CONFIG*)."""
    saved = dict(os.environ)
    home = tmp_path / "home"
    (home / ".config").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.delenv("RAPPORT_CONFIG", raising=False)
    monkeypatch.delenv("RAPPORT_CONFIG_DIR", raising=False)
    # no external renderers (draw.io, mmdc/Chrome, Node): with this fake $HOME they'd ask macOS
    # for a keychain, and they're slow. Tests that want them opt back in (test_diagrams.real_cache).
    monkeypatch.setenv("RAPPORT_TOOLS", "off")
    config_mod.start_cwd.cache_clear()          # tests chdir: each one starts afresh
    apps, init = [], serve.App.__init__

    def tracked(self, *args, **kwargs):
        init(self, *args, **kwargs)
        apps.append(self)
    monkeypatch.setattr(serve.App, "__init__", tracked)
    yield home
    # a review server's watcher thread outlives its test unless stopped: in a later test it would
    # rebuild against a restored environment and print into that test's captured output
    for app in apps:
        app.stopped.set()
    # a feedback round's snapshot runs on a thread of its own (history.round_began): let it finish
    # in this test, not while the environment is being restored or during the next test
    history.wait()
    os.environ.clear()
    os.environ.update(saved)


@pytest.fixture
def report(isolated_home):
    """Factory: report(text, **files) → report dir under $HOME/proj/reports/r."""
    def make(text: str, files: dict | None = None, name: str = "r") -> Path:
        d = isolated_home / "proj" / "reports" / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "report.md").write_text(text, encoding="utf-8")
        for rel, content in (files or {}).items():
            p = isolated_home / "proj" / rel if not rel.startswith("/") else Path(rel)
            p.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, bytes):
                p.write_bytes(content)
            else:
                p.write_text(content, encoding="utf-8")
        return d
    return make


def old_actions() -> str:
    """The quick actions rapport had before Discuss (slop, verbose, unclear), as TOML: their
    recipe in references/config.md, so the tests also prove it works as printed."""
    text = (ROOT / "references" / "config.md").read_text(encoding="utf-8")
    m = re.search(r"AI slop, Too verbose and Unclear.*?```toml\n(.*?)```", text, re.S)
    assert m, "references/config.md lost the recipe for the old quick actions"
    return m.group(1)


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


# a 1×1 animated-gif header is enough to prove gifs are inlined with the right type
GIF = (b"GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\xff\xff\xff!\xf9\x04\x00\x00\x00\x00\x00"
       b",\x00\x00\x00\x00\x01\x00\x01\x00\x00\x02\x02D\x01\x00;")
