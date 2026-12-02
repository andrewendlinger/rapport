"""Browser tests for the reader-feedback layer (dev only).

Needs the `playwright` Python package and a Chromium. Uses RP_CHROME if set, else
Playwright's own browser, else the newest cached headless shell in
~/Library/Caches/ms-playwright (or ~/.cache/ms-playwright).
"""

import glob
import os
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from conftest import GIF  # noqa: E402

playwright_sync = pytest.importorskip("playwright.sync_api")
from rapport_core.build import build  # noqa: E402
from rapport_core.feedback import Store  # noqa: E402
from rapport_core.serve import make_server  # noqa: E402

MOD = "Meta" if sys.platform == "darwin" else "Control"

REPORT = """+++
title = "Browser test"
+++

## Summary

The cache key changed, so every request missed the cache once after the deploy.

A second paragraph with different words entirely.

::: collapse More detail
Hidden sentence inside the collapse.
:::

![A demo gif](assets/demo.gif)
"""


def _cached_shell():
    for base in ("~/Library/Caches/ms-playwright", "~/.cache/ms-playwright"):
        hits = sorted(glob.glob(os.path.expanduser(base) + "/chromium_headless_shell-*/chrome-headless-shell-*/chrome-headless-shell"))
        if hits:
            return hits[-1]
    return None


CHOSEN = {}         # the executable the browser fixture launched (None: Playwright's own)


@pytest.fixture(scope="module")
def browser():
    with playwright_sync.sync_playwright() as p:
        attempts = []
        for a in (os.environ.get("RP_CHROME"), None, _cached_shell()):
            if a not in attempts:
                attempts.append(a)
        b, last = None, None
        for exe in attempts:
            try:
                b = p.chromium.launch(executable_path=exe) if exe else p.chromium.launch()
                break
            except Exception as e:  # noqa: BLE001
                last = e
        if b is None:
            pytest.skip(f"no usable Chromium: {last}")
        CHOSEN["exe"] = exe
        yield b
        b.close()


@pytest.fixture
def served(report):
    servers = []

    def start(text=REPORT, sets=None):
        d = report(text, {"reports/r/assets/demo.gif": GIF})
        httpd, app, url, cfg = make_server(d, sets, port=0, pinned=True)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        threading.Thread(target=app.watch, args=(0.1,), daemon=True).start()
        servers.append(httpd)
        return d, app, url
    yield start
    for h in servers:
        h.shutdown()
        h.server_close()


@pytest.fixture
def page(browser):
    ctx = browser.new_context(viewport={"width": 1280, "height": 900})
    pg = ctx.new_page()
    errors = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    yield pg
    ctx.close()
    assert not errors, errors


FIND = """([text]) => {
  const w = document.createTreeWalker(document.querySelector('.rp-shell'), NodeFilter.SHOW_TEXT);
  let n;
  while ((n = w.nextNode())) {
    const i = n.nodeValue.indexOf(text);
    if (i >= 0) {
      const r = document.createRange(); r.setStart(n, i); r.setEnd(n, i + text.length);
      n.parentElement.scrollIntoView({block: 'center', behavior: 'instant'});
      const rs = r.getClientRects(), a = rs[0], b = rs[rs.length - 1];
      return {x1: a.left + 1, y: a.top + a.height / 2, x2: b.right - 1, y2: b.top + b.height / 2};
    }
  }
  return null;
}"""


def select(page, text):
    page.evaluate(FIND, [text])
    box = page.evaluate(FIND, [text])
    assert box, f"text not found: {text}"
    page.mouse.move(box["x1"], box["y"])
    page.mouse.down()
    page.mouse.move(box["x2"], box["y2"], steps=6)
    page.mouse.up()
    page.wait_for_timeout(150)
    return box


def items(d):
    return Store(d).items()


def wait_for(fn, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        v = fn()
        if v:
            return v
        time.sleep(0.05)
    return fn()


def open_page(page, url):
    page.goto(url)
    page.wait_for_selector(".rp-fb-chipbtn")


def test_select_type_enter(served, page):
    d, app, url = served()
    open_page(page, url)
    select(page, "every request missed the cache once")
    assert page.is_visible(".rp-fb-win")
    # the cursor is already in the box; the passage stays marked
    assert page.evaluate("document.activeElement.tagName") == "TEXTAREA"
    assert page.evaluate("CSS.highlights.has('rp-fb-pending')")
    page.keyboard.type("Which deploy?")
    assert page.input_value(".rp-fb-win textarea") == "Which deploy?"
    page.keyboard.press("Enter")
    it = wait_for(lambda: items(d))
    assert it[0]["comment"] == "Which deploy?" and it[0]["actions"] == []
    t = it[0]["target"]
    assert t["kind"] == "text" and t["quote"] == "every request missed the cache once" and t["lines"] == [7, 7]
    page.wait_for_selector(".rp-fb-win", state="hidden")     # the file is written before the reply lands


def test_quick_action_one_click_then_undo(served, page):
    d, app, url = served()
    open_page(page, url)
    select(page, "different words entirely")
    page.click(".rp-fb-win .rp-fb-chip[data-a=delete]")
    it = wait_for(lambda: items(d))
    assert it and it[0]["actions"] == ["delete"]
    page.wait_for_selector(".rp-fb-toast.rp-show")
    assert "Delete saved" in page.text_content(".rp-fb-toast")
    page.wait_for_function("CSS.highlights.has('rp-fb-strike')")
    page.click(".rp-fb-toast button")
    assert wait_for(lambda: not items(d))


def test_alt_shortcut_saves_action(served, page):
    d, app, url = served()
    open_page(page, url)
    select(page, "A second paragraph")
    page.keyboard.press("Alt+KeyQ")
    it = wait_for(lambda: items(d))
    assert it and it[0]["actions"] == ["discuss"]


def test_action_plus_comment_combine(served, page):
    d, app, url = served()
    open_page(page, url)
    select(page, "A second paragraph")
    page.keyboard.type("cut")
    page.click(".rp-fb-win .rp-fb-chip[data-a=discuss]")       # with text typed, it's a tag
    assert page.get_attribute(".rp-fb-win .rp-fb-chip[data-a=discuss]", "aria-pressed") == "true"
    assert not items(d)
    page.click(".rp-fb-win .rp-primary")
    it = wait_for(lambda: items(d))
    assert it[0]["actions"] == ["discuss"] and it[0]["comment"] == "cut"


def test_block_comment_on_gif(served, page):
    d, app, url = served()
    open_page(page, url)
    img = page.locator(".rp-m-image img")
    img.scroll_into_view_if_needed()
    img.hover()
    page.wait_for_selector(".rp-fb-handle.rp-show")
    page.click(".rp-fb-handle")
    assert page.is_visible(".rp-fb-win") and "Whole image" in page.text_content(".rp-fb-what")
    page.keyboard.type("Too fast; slow the animation down")
    page.keyboard.press("Enter")
    it = wait_for(lambda: items(d))
    assert it[0]["target"]["kind"] == "block" and it[0]["target"]["module"] == "image"


def test_click_highlight_opens_item_and_edit(served, page):
    d, app, url = served()
    open_page(page, url)
    select(page, "different words entirely")
    page.click(".rp-fb-win .rp-fb-chip[data-a=discuss]")
    wait_for(lambda: items(d))
    page.reload()
    page.wait_for_function("CSS.highlights.has('rp-fb-violet')")
    box = page.evaluate(FIND, ["words entirely"])
    page.mouse.click((box["x1"] + box["x2"]) / 2, box["y"])
    page.wait_for_selector(".rp-fb-win:not([hidden])")
    assert page.text_content(".rp-fb-id") == "FB-1"
    page.fill(".rp-fb-win textarea", "half the length")
    page.click(".rp-fb-win .rp-primary")
    assert wait_for(lambda: items(d)[0]["comment"] == "half the length")
    assert page.text_content(".rp-fb-marker") == "1"


def test_reload_waits_while_composing_and_keeps_draft(served, page):
    d, app, url = served()
    open_page(page, url)
    select(page, "A second paragraph")
    page.keyboard.type("draft in progress")
    (d / "report.md").write_text(REPORT.replace("## Summary", "## Summary\n\nA new line from the agent."),
                                 encoding="utf-8")
    page.wait_for_selector(".rp-lr-pill", timeout=8000)
    assert page.input_value(".rp-fb-win textarea") == "draft in progress"
    page.click(".rp-lr-pill button")
    page.wait_for_selector("text=A new line from the agent.")
    page.wait_for_selector(".rp-fb-win:not([hidden])")
    assert page.input_value(".rp-fb-win textarea") == "draft in progress"


def test_idle_page_reloads_on_rebuild(served, page):
    d, app, url = served()
    open_page(page, url)
    (d / "report.md").write_text(REPORT.replace("A second paragraph", "An edited paragraph"), encoding="utf-8")
    page.wait_for_selector("text=An edited paragraph", timeout=8000)


def test_kernel_reload_emits_first_and_keeps_scroll(served, page):
    filler = "\n\n".join("Filler paragraph number %d with enough words to take up a line." % i for i in range(60))
    d, app, url = served(f"## Part one\n\n{filler}\n\n## Part two\n\n{filler}\n")
    open_page(page, url)
    page.evaluate("""history.scrollRestoration = 'manual';       // so only the kernel can put the scroll back
      Rapport.on('before-reload', () => sessionStorage.setItem('rp-test-before', String(window.scrollY)));
      window.__old = true; window.scrollTo(0, 1200)""")
    page.wait_for_function("window.scrollY === 1200")             # the page may scroll smoothly
    page.evaluate("Rapport.reload()")
    page.wait_for_function("window.__old === undefined && window.scrollY === 1200")
    assert page.evaluate("sessionStorage.getItem('rp-test-before')") == "1200"


def test_bar_mode(served, page):
    d, app, url = served(sets=['modules.feedback.on_select="bar"'])
    open_page(page, url)
    select(page, "A second paragraph")
    assert page.is_visible(".rp-fb-bar") and page.is_hidden(".rp-fb-win")
    page.keyboard.press("q")
    it = wait_for(lambda: items(d))
    assert it and it[0]["actions"] == ["discuss"]
    select(page, "different words")
    page.keyboard.press("c")
    assert page.is_visible(".rp-fb-win")


def test_panel_reveals_collapsed_item_and_shows_resolution(served, page):
    d, app, url = served()
    block = next(k for k, v in app.blocks.items() if v["src"].startswith("Hidden sentence"))
    s = Store(d)
    a = s.add({"target": {"kind": "text", "blocks": [block], "quote": "Hidden sentence", "lines": [12, 12]},
               "actions": ["discuss"], "comment": ""})
    b = s.add({"target": {"kind": "report"}, "actions": [], "comment": "Add a timeline"})
    first = app.build_id
    s.resolve([b["id"]], "Added a timeline section")
    deadline = time.time() + 5
    while app.build_id == first and time.time() < deadline:     # the version bump rebuilds the page
        time.sleep(0.05)
    open_page(page, url)
    assert page.text_content(".rp-fb-chipbtn .rp-n") == "1"
    page.click(".rp-fb-chipbtn")
    page.click(f".rp-fb-item:has-text('{a['id']}')")
    page.wait_for_function("document.querySelector('.rp-collapse').open")
    page.click(".rp-fb-filters >> text=Resolved")
    assert "Added a timeline section" in page.text_content(".rp-fb-list")


def test_general_comment_from_panel(served, page):
    d, app, url = served()
    open_page(page, url)
    page.click(".rp-fb-chipbtn")
    page.fill(".rp-fb-general textarea", "Overall: lead with the fix")
    page.click(".rp-fb-general button")
    it = wait_for(lambda: items(d))
    assert it[0]["target"]["kind"] == "report"


def test_static_file_is_a_clean_report(report, page):
    d = report(REPORT, {"reports/r/assets/demo.gif": GIF})
    build(d)
    page.goto((d / "report.html").as_uri())
    page.wait_for_selector(".rp-content")
    assert page.query_selector("[data-rp-ui].rp-fb, .rp-hint, .rp-fb-change") is None


def test_static_hint_when_switched_on(report, page):
    d = report(REPORT, {"reports/r/assets/demo.gif": GIF})
    build(d, ["modules.static-hint.enabled=true"])
    page.goto((d / "report.html").as_uri())
    page.wait_for_selector(".rp-hint")
    hint = page.text_content(".rp-hint")
    assert "rapport serve '" in hint and d.name in hint          # folder from the page's own location
    assert page.query_selector(".rp-fb-chipbtn") is None


def test_theme_css_wins_over_theme_and_module_rules(report, page):
    css = ("h2{color:rgb(1, 2, 3)}\np{font-size:21px}\n"
           ".rp-m-callout{--rp-accent:light-dark(rgb(10, 20, 30), rgb(200, 210, 220))}\n")
    d = report('+++\n[theme]\ncss = ["brand.css"]\n+++\n\n## Head\n\n::: callout Note\nBody.\n:::\n',
               {"reports/r/brand.css": css})
    assert build(d).ok
    page.goto((d / "report.html").as_uri())

    def get(sel, prop):
        return page.eval_on_selector(sel, f"e => getComputedStyle(e).{prop}")
    assert get(".rp-content h2", "color") == "rgb(1, 2, 3)"            # theme: .rp-content h2
    assert get(".rp-callout-title", "fontSize") == "21px"              # module: .rp-callout-title
    assert get(".rp-content h2", "fontSize") != "21px"
    # a token re-scoped to one module, with a dark value: follows the OS and the toggle
    assert get(".rp-callout", "borderLeftColor") == "rgb(10, 20, 30)"
    assert page.evaluate("getComputedStyle(document.documentElement).getPropertyValue('--rp-accent')") == "#2563EB"
    page.emulate_media(color_scheme="dark")
    assert get(".rp-callout", "borderLeftColor") == "rgb(200, 210, 220)"
    page.evaluate("document.documentElement.dataset.theme = 'light'")
    assert get(".rp-callout", "borderLeftColor") == "rgb(10, 20, 30)"


SIZED = ("h2", ".rp-title", ".rp-pre", ".rp-callout-title", ".rp-toc a", ".rp-content>p")


def test_sizes_scale_with_body_size(report, page):
    d = report('## One\n\n::: callout Note\nBody.\n:::\n\n## Two\n\n```py\nx = 1\n```\n\n## Three\n\nText.\n')

    def sizes(*sets):
        assert build(d, list(sets)).ok
        page.goto((d / "report.html").as_uri())
        return {s: float(page.eval_on_selector(s, "e => getComputedStyle(e).fontSize")[:-2]) for s in SIZED}
    assert sizes()[".rp-content>p"] == 16                           # the default theme's body size
    base = sizes("theme.tokens.body-size=17px")
    assert base["h2"] == 22 and base[".rp-title"] == 36 and base[".rp-pre"] == 13.5 and base[".rp-content>p"] == 17
    big = sizes("theme.tokens.body-size=20px")
    for s in SIZED:
        assert abs(big[s] - base[s] * 20 / 17) <= .5, (s, base[s], big[s])
    assert sizes("theme.name=paper")["h2"] == 24                    # a theme's own sizes keep their pixels
    assert sizes('theme.tokens.body-size="1.1rem"')[".rp-content>p"] == 17.6     # 1.1 × 16, not 1.1²


def test_feedback_ui_keeps_its_size_at_a_larger_body_size(served, page):
    d, app, url = served(sets=["theme.tokens.body-size=20px"])
    open_page(page, url)
    select(page, "every request missed the cache once")

    def size(sel):
        return page.eval_on_selector(sel, "e => getComputedStyle(e).fontSize")
    assert size(".rp-content h2") != "22px"
    assert (size(".rp-fb-win textarea"), size(".rp-fb-head"), size(".rp-fb-chipbtn")) == ("14.5px", "12px", "12.5px")


def test_stale_token_reloads(served, page):
    d, app, url = served()
    open_page(page, url)
    app.token = "rotated"
    select(page, "A second paragraph")
    with page.expect_navigation(timeout=5000):
        page.click(".rp-fb-win .rp-fb-chip[data-a=discuss]")
        page.wait_for_selector(".rp-fb-toast:has-text('Session changed — reloading…')")   # said before it reloads


def test_feedback_from_elsewhere_shows_up_once(served, page):
    d, app, url = served()
    open_page(page, url)
    page.evaluate("window.__changed = 0; Rapport.on('feedback:changed', function () { window.__changed++; })")
    Store(d).add({"target": {"kind": "report"}, "actions": [], "comment": "from the CLI"})
    page.wait_for_function("document.querySelector('.rp-fb-chipbtn .rp-n').textContent === '1'", timeout=5000)
    page.wait_for_timeout(1500)                                     # another poll or so: no second event
    assert page.evaluate("window.__changed") == 1


def test_a_thread_the_agent_answers_live(served, page):
    """Discuss: the agent's reply (from the CLI) arrives on the open page, the reader answers it,
    and then resolves the thread without the report changing."""
    from rapport_core.cli import main
    from rapport_core.util import read_state
    d, app, url = served()
    open_page(page, url)
    select(page, "every request missed the cache once")
    page.keyboard.type("Why only once?")
    page.click(".rp-fb-win .rp-fb-chip[data-a=discuss]")
    page.click(".rp-fb-win .rp-primary")
    assert wait_for(lambda: items(d) and items(d)[0]["actions"] == ["discuss"])
    page.wait_for_selector(".rp-fb-win", state="hidden")
    assert page.query_selector(".rp-fb-replydot") is None

    assert main(["feedback", "reply", "FB-1", "After the deploy the new keys are cached.", "-C", str(d)]) == 0
    page.wait_for_selector(".rp-fb-replydot", timeout=5000)                 # live, no reload
    assert "rp-reply" in page.get_attribute(".rp-fb-chipbtn", "class")
    assert "rp-reply" in page.get_attribute(".rp-fb-marker", "class")
    page.click(".rp-fb-chipbtn")
    assert page.text_content(".rp-fb-replies") == "1 reply"
    first = page.locator(".rp-fb-list .rp-fb-item").first
    assert "FB-1" in first.text_content() and "new keys are cached" in first.locator(".rp-fb-msg.rp-agent").text_content()
    page.click(".rp-fb-ph .rp-x")

    page.click(".rp-fb-replydot")
    page.wait_for_selector(".rp-fb-win:not([hidden])")
    assert page.locator(".rp-fb-win .rp-fb-msg").all_text_contents() == [
        "YouWhy only once?", "AgentAfter the deploy the new keys are cached."]
    assert page.is_hidden(".rp-fb-win .rp-fb-chips") and page.text_content(".rp-fb-win .rp-primary") == "Reply"
    page.keyboard.type("Say that in the text.")                             # the box has the focus
    page.keyboard.press("Enter")
    assert wait_for(lambda: items(d)[0]["status"] == "open")
    assert items(d)[0]["thread"][-1]["text"] == "Say that in the text."
    page.wait_for_selector(".rp-fb-replydot", state="detached")             # the agent's turn: no dot

    assert main(["feedback", "reply", "FB-1", "On second thought it's in the next line.", "-C", str(d)]) == 0
    page.wait_for_selector(".rp-fb-replydot", timeout=5000)
    page.click(".rp-fb-replydot")
    page.wait_for_selector(".rp-fb-win:not([hidden])")
    page.click(".rp-fb-win .rp-ok")                                         # Resolve
    assert wait_for(lambda: items(d)[0]["status"] == "resolved")
    assert items(d)[0]["resolution"]["by"] == "reader" and read_state(d).get("version", 1) == 1
    page.wait_for_selector(".rp-fb-replydot", state="detached")
    assert page.text_content(".rp-fb-chipbtn .rp-n") == "0" and page.query_selector(".rp-fb-change") is None
    page.click(".rp-fb-chipbtn")
    page.click(".rp-fb-filters >> text=Resolved")
    assert "Resolved by you" in page.text_content(".rp-fb-list")


def test_an_item_whose_action_is_no_longer_configured(served, page):
    """A feedback.json from before AI slop left the defaults: it shows, opens and edits without errors."""
    d, app, url = served()
    block = next(k for k, v in app.blocks.items() if v["src"].startswith("A second paragraph"))
    Store(d).add({"target": {"kind": "text", "blocks": [block], "quote": "different words entirely"},
                  "actions": ["slop"], "action_labels": {"slop": {"label": "AI slop"}}, "comment": ""})
    open_page(page, url)
    page.wait_for_function("CSS.highlights.has('rp-fb-neutral')")
    page.click(".rp-fb-chipbtn")
    assert "AI slop" in page.text_content(".rp-fb-list .rp-fb-tag")
    page.click(".rp-fb-list .rp-fb-item")
    page.wait_for_selector(".rp-fb-win:not([hidden])")
    page.fill(".rp-fb-win textarea", "plainer")
    page.click(".rp-fb-win .rp-primary")
    assert wait_for(lambda: items(d)[0]["comment"] == "plainer") and items(d)[0]["actions"] == ["slop"]


def test_a_page_open_across_a_restart_reloads(report, page):
    """The new server may run another rapport, with other routes: the page must reload,
    though nothing in the report changed."""
    d = report(REPORT, {"reports/r/assets/demo.gif": GIF})
    httpd, app, url, cfg = make_server(d, port=0, pinned=True)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    port = httpd.server_address[1]
    try:
        open_page(page, url)
        page.evaluate("window.__before = true")
    finally:
        httpd.shutdown()
        httpd.server_close()
    page.wait_for_selector(".rp-fb-banner:not([hidden])")          # the page saw the server go
    try:
        with page.expect_navigation(timeout=8000):
            httpd, app, url, cfg = make_server(d, port=port, pinned=True)
            threading.Thread(target=httpd.serve_forever, daemon=True).start()
        page.wait_for_selector(".rp-fb-chipbtn")
        assert page.evaluate("window.__before") is None
    finally:
        httpd.shutdown()
        httpd.server_close()


# ── regressions from the review ────────────────────────────────────────────── #
def test_general_comment_survives_a_rebuild(served, page):
    d, app, url = served()
    open_page(page, url)
    page.click(".rp-fb-chipbtn")
    page.fill(".rp-fb-general textarea", "half-written overall note")
    (d / "report.md").write_text(REPORT.replace("A second paragraph", "An edited paragraph"), encoding="utf-8")
    page.wait_for_selector(".rp-lr-pill", timeout=8000)          # deferred, not reloaded
    assert page.input_value(".rp-fb-general textarea") == "half-written overall note"
    page.click(".rp-lr-pill button")
    page.wait_for_selector("text=An edited paragraph")
    page.wait_for_selector(".rp-fb-panel:not([hidden])")
    assert page.input_value(".rp-fb-general textarea") == "half-written overall note"


def test_esc_discards_with_undo_and_never_reopens(served, page):
    d, app, url = served()
    open_page(page, url)
    select(page, "A second paragraph")
    page.keyboard.type("half-written thought")
    page.keyboard.press("Escape")
    assert page.is_hidden(".rp-fb-win")
    page.wait_for_selector(".rp-fb-toast.rp-show >> text=Draft discarded")
    page.click(".rp-fb-toast button")                              # Undo
    assert page.input_value(".rp-fb-win textarea") == "half-written thought"
    page.keyboard.press("Escape")
    page.reload()
    page.wait_for_selector(".rp-fb-chipbtn")
    page.wait_for_timeout(300)
    assert page.is_hidden(".rp-fb-win")


def test_option_letters_type_in_the_comment_box(served, page):
    d, app, url = served()
    open_page(page, url)
    select(page, "A second paragraph")
    page.keyboard.type("Gr")
    page.keyboard.press("Alt+KeyQ")
    page.keyboard.press("Alt+KeyD")
    assert page.get_attribute(".rp-fb-win .rp-fb-chip[data-a=discuss]", "aria-pressed") == "false"
    assert page.get_attribute(".rp-fb-win .rp-fb-chip[data-a=delete]", "aria-pressed") == "false"
    assert page.input_value(".rp-fb-win textarea").startswith("Gr")


def test_items_in_a_closed_section_mark_its_summary(served, page):
    d, app, url = served()
    block = next(k for k, v in app.blocks.items() if v["src"].startswith("Hidden sentence"))
    Store(d).add({"target": {"kind": "text", "blocks": [block], "quote": "Hidden sentence", "lines": [12, 12]},
                  "actions": ["discuss"], "comment": ""})
    open_page(page, url)
    page.wait_for_selector(".rp-fb-marker")
    marker = page.locator(".rp-fb-marker").bounding_box()
    summary = page.locator(".rp-collapse > summary").bounding_box()
    assert abs(marker["y"] - summary["y"]) < 4                    # counted on the summary line
    # clicking where the hidden text would be does not open it
    page.mouse.click(summary["x"] + 40, summary["y"] + summary["height"] + 12)
    page.wait_for_timeout(200)
    assert page.is_hidden(".rp-fb-win")
    page.click(".rp-fb-marker")                                    # one item: reveal and open it
    page.wait_for_function("document.querySelector('.rp-collapse').open")
    page.wait_for_selector(".rp-fb-win:not([hidden])")


def test_pane_labels_stay_out_of_quotes(served, page):
    text = REPORT + '\n::: compare {labels = ["Before", "After"]}\n```python\nold_value = 1\n```\n' \
                    '```python\nnew_value = 2\n```\n:::\n'
    d, app, url = served(text)
    open_page(page, url)
    a = page.evaluate(FIND, ["Before"])
    b = page.evaluate(FIND, ["old_value"])
    page.mouse.move(a["x1"], a["y"])
    page.mouse.down()
    page.mouse.move(b["x2"], b["y2"], steps=6)
    page.mouse.up()
    page.wait_for_timeout(150)
    page.keyboard.type("rename it")
    page.keyboard.press("Enter")
    it = wait_for(lambda: items(d))
    t = it[0]["target"]
    assert "Before" not in t["quote"] and t["quote"].startswith("old_value") and t["region"] == "Before"


def test_copy_still_works_with_the_window_open(served, browser):
    d, app, url = served()
    ctx = browser.new_context(permissions=["clipboard-read", "clipboard-write"])
    pg = ctx.new_page()
    try:
        open_page(pg, url)
        select(pg, "every request missed the cache once")
        assert pg.is_visible(".rp-fb-win")
        pg.keyboard.press(f"{MOD}+KeyC")
        clip = pg.evaluate("navigator.clipboard.readText()")
        assert clip == "every request missed the cache once"
        assert pg.input_value(".rp-fb-win textarea") == ""
    finally:
        ctx.close()


def test_shift_or_cmd_enter_is_a_new_line(served, page):
    d, app, url = served()
    open_page(page, url)
    select(page, "A second paragraph")
    page.keyboard.type("one")
    page.keyboard.press("Shift+Enter")
    page.keyboard.type("two")
    page.keyboard.press(f"{MOD}+Enter")
    page.keyboard.type("three")
    assert page.input_value(".rp-fb-win textarea") == "one\ntwo\nthree"
    assert not items(d)
    page.keyboard.press("Enter")
    it = wait_for(lambda: items(d))
    assert it[0]["comment"] == "one\ntwo\nthree"


def test_double_click_a_word_then_type(served, page):
    d, app, url = served()
    open_page(page, url)
    box = page.evaluate(FIND, ["entirely"])
    page.mouse.dblclick((box["x1"] + box["x2"]) / 2, box["y"])
    page.wait_for_selector(".rp-fb-win:not([hidden])")
    page.keyboard.type("drop this word")
    page.keyboard.press("Enter")
    it = wait_for(lambda: items(d))
    assert it[0]["target"]["quote"] == "entirely" and it[0]["comment"] == "drop this word"


def test_focus_and_enter_behaviour_can_be_switched_off(served, page):
    d, app, url = served(sets=["modules.feedback.autofocus=false", "modules.feedback.enter_saves=false"])
    open_page(page, url)
    select(page, "A second paragraph")
    assert page.evaluate("document.activeElement.tagName") != "TEXTAREA"
    assert page.evaluate("getSelection().toString()") == "A second paragraph"
    page.keyboard.type("x")                                   # the first key moves into the box
    page.keyboard.press("Enter")
    assert page.input_value(".rp-fb-win textarea") == "x\n" and not items(d)
    page.keyboard.press(f"{MOD}+Enter")
    it = wait_for(lambda: items(d))
    assert it[0]["comment"] == "x"


def test_logo_follows_the_theme_and_tinted_icons_take_the_text_colour(report, page):
    svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 8 8"><path fill="{}" d="M0 0h8v8H0z"/></svg>'
    d = report('+++\n[modules.header]\nlogo = "light.svg"\nlogo_dark = "dark.svg"\n'
               '[[modules.footer.entries]]\nicon = "mono.svg"\ntext = "mono"\n+++\n\nBody.\n',
               {"reports/r/light.svg": svg.format("#000"), "reports/r/dark.svg": svg.format("#fff"),
                "reports/r/mono.svg": svg.format("currentColor")})
    assert build(d).ok
    page.goto((d / "report.html").as_uri())

    def shown():
        return [c for c in ("rp-light-only", "rp-dark-only")
                if page.eval_on_selector(f".rp-header .{c}", "e => getComputedStyle(e).display") != "none"]
    assert shown() == ["rp-light-only"]
    page.emulate_media(color_scheme="dark")
    assert shown() == ["rp-dark-only"]
    page.evaluate("document.documentElement.dataset.theme = 'light'")      # the toggle beats the OS
    assert shown() == ["rp-light-only"]
    page.emulate_media(color_scheme="light")
    page.evaluate("document.documentElement.dataset.theme = 'dark'")
    assert shown() == ["rp-dark-only"]
    icon = page.eval_on_selector(".rp-footer .rp-icon-tint", """e => {const s = getComputedStyle(e);
      return [s.backgroundColor, getComputedStyle(e.parentElement).color, s.maskImage || s.webkitMaskImage]}""")
    assert icon[0] == icon[1] and icon[2].startswith('url("data:image/svg+xml;base64,')


def test_toc_marks_the_section_in_view(served, page):
    filler = "\n\n".join("Filler paragraph number %d with enough words to take up a line." % i for i in range(40))
    d, app, url = served("".join(f"## Part {n}\n\n{filler}\n\n" for n in ("one", "two", "three")))
    open_page(page, url)
    active = "document.querySelector('.rp-toc a.rp-active')?.textContent"
    assert page.evaluate(active) == "Part one"
    page.evaluate("document.getElementById('part-three').scrollIntoView({block: 'start', behavior: 'instant'})")
    page.wait_for_function(f"{active} === 'Part three'")


def test_a_broken_feedback_file_is_shown_not_taken_for_no_feedback(served, page):
    d, app, url = served()
    (d / ".rapport" / "feedback.json").write_text("{not json", encoding="utf-8")
    open_page(page, url)
    page.wait_for_selector(".rp-fb-toast.rp-show")
    assert "is not valid JSON" in page.text_content(".rp-fb-toast")
    assert page.is_hidden(".rp-fb-banner")              # the server is up: not the offline banner


def _round(d, app, edit, comments):
    """Comment on the served report, apply `edit` to report.md, resolve: one feedback round."""
    from rapport_core.feedback import make_item
    s, blocks = Store(d), dict(app.blocks)
    made = []
    for start, payload in comments:
        block = next(k for k, v in blocks.items() if v["src"].startswith(start))
        made.append(s.add(make_item({"target": {"kind": "text", "blocks": [block], "quote": start}, **payload},
                                    app.cfg, blocks, 1), blocks))
    first = app.build_id
    (d / "report.md").write_text(edit((d / "report.md").read_text()))
    assert wait_for(lambda: app.build_id > first)
    first = app.build_id
    for it in made:
        s.resolve([it["id"]], "fixed " + it["id"])
    assert wait_for(lambda: app.build_id > first)          # the version bump rebuilds the page
    return made


def test_change_bars_after_a_round(served, page):
    d, app, url = served()
    a, b = _round(d, app, lambda t: t.replace("so every request missed the cache once after the deploy",
                                              "so each request missed once").replace(
                                  "A second paragraph with different words entirely.\n\n", ""),
                  [("The cache key", {"actions": ["discuss"], "comment": "say it shorter"}),
                   ("A second paragraph", {"actions": ["delete"]})])
    open_page(page, url)
    page.wait_for_selector(".rp-fb-change")
    bar, cut = page.query_selector(".rp-fb-change.rp-bar"), page.query_selector(".rp-fb-change.rp-cut")
    assert len(page.query_selector_all(".rp-fb-change")) == 2 and bar and cut
    content = page.evaluate("document.querySelector('.rp-content').getBoundingClientRect().right")
    para = page.evaluate("""[...document.querySelectorAll('[data-rp-id]')]
        .find(e => e.textContent.includes('each request missed once')).getBoundingClientRect().toJSON()""")
    box = bar.bounding_box()
    assert box["x"] > content - 1                                   # in the right margin
    assert abs(box["y"] - para["top"]) < 2 and abs(box["height"] - para["height"]) < 2

    assert "rp-edited" in bar.get_attribute("class") and "rp-removed" in cut.get_attribute("class")
    assert page.evaluate("!CSS.highlights.has('rp-fb-added')")      # only while hovering

    bar.hover()
    page.wait_for_selector(".rp-fb-card", state="visible")
    text = page.text_content(".rp-fb-card")
    assert f"fixed {a['id']}" in text and "say it shorter" in text and "Discuss" in text
    assert page.evaluate("[...CSS.highlights.get('rp-fb-added')].map(r => r.toString())") == ["each", "once."]
    assert "every" in page.text_content(".rp-fb-card-del del")      # removed words, struck through
    cut.hover()
    page.wait_for_function("document.querySelector('.rp-fb-card').textContent.includes('Removed')")
    assert f"fixed {b['id']}" in page.text_content(".rp-fb-card")
    assert page.text_content(".rp-fb-card-del") == "A second paragraph with different words entirely."
    assert page.evaluate("!CSS.highlights.has('rp-fb-added')")      # nothing left on the page to mark

    cut.click()                                                     # lists its items in the panel
    page.wait_for_selector(".rp-fb-panel", state="visible")
    assert "These changes" in page.text_content(".rp-fb-filters")
    assert b["id"] in page.text_content(".rp-fb-list") and a["id"] not in page.text_content(".rp-fb-list")

    page.click(".rp-fb-chgbtn")                                     # off, and it stays off on reload
    assert page.get_attribute(".rp-fb-chgbtn", "aria-pressed") == "false"
    assert page.query_selector(".rp-fb-change") is None
    open_page(page, url)
    page.wait_for_selector(".rp-fb-chgbtn", state="visible")
    assert page.query_selector(".rp-fb-change") is None
    page.click(".rp-fb-chgbtn")
    page.wait_for_selector(".rp-fb-change")


def test_an_added_block_is_green_and_lights_up_whole(served, page):
    d, app, url = served()
    _round(d, app, lambda t: t.replace("A second paragraph", "A new example, as asked.\n\nA second paragraph"),
           [("The cache key", {"comment": "add an example"})])
    open_page(page, url)
    page.wait_for_selector(".rp-fb-change")
    bar = page.query_selector(".rp-fb-change.rp-bar")
    assert "rp-added" in bar.get_attribute("class")
    bar.hover()
    page.wait_for_selector(".rp-fb-card", state="visible")
    assert page.text_content(".rp-fb-card-what") == "Added since v1"
    assert page.evaluate("[...CSS.highlights.get('rp-fb-added')].map(r => r.toString()).join('')") == \
        "A new example, as asked."
    page.mouse.move(5, 5)
    page.wait_for_function("!CSS.highlights.has('rp-fb-added')")


def test_change_bars_follow_config_and_a_closed_section(served, page):
    d, app, url = served(sets=["modules.feedback.changes=false"])
    _round(d, app, lambda t: t.replace("Hidden sentence inside", "Clearer sentence inside"),
           [("Hidden sentence", {"actions": ["discuss"]})])
    open_page(page, url)
    page.wait_for_selector(".rp-fb-chgbtn", state="visible")
    assert page.query_selector(".rp-fb-change") is None             # off by config until switched on
    page.click(".rp-fb-chgbtn")
    page.wait_for_selector(".rp-fb-change")
    summary = page.evaluate("document.querySelector('.rp-collapse summary').getBoundingClientRect().toJSON()")
    box = page.query_selector(".rp-fb-change").bounding_box()       # the block is hidden: its summary carries it
    assert abs(box["y"] - summary["top"]) < 2 and abs(box["height"] - summary["height"]) < 2



TABS = "## Tabs\n\nBefore the tabs.\n\n::::tabs\n:::tab One\nFirst panel text here.\n:::\n" \
       ":::tab Two\nSecond panel text here.\n:::\n::::\n"


def test_marks_for_a_hidden_tab_sit_on_the_tab_list_and_follow_a_switch(served, page):
    from rapport_core.feedback import make_item
    d, app, url = served(TABS)
    _round(d, app, lambda t: t.replace("Second panel text here.", "Second panel text, edited."),
           [("Second panel", {"comment": "edit it"})])
    block = next(k for k, v in app.blocks.items() if v["src"].startswith("Second panel"))
    Store(d).add(make_item({"target": {"kind": "text", "blocks": [block], "quote": "Second panel"},
                            "comment": "still open"}, app.cfg, dict(app.blocks), 2), dict(app.blocks))
    open_page(page, url)
    page.wait_for_selector(".rp-fb-change")
    tabs = page.evaluate("document.querySelector('.rp-tabs-bar').getBoundingClientRect().toJSON()")
    bar, marker = page.query_selector(".rp-fb-change.rp-bar"), page.wait_for_selector(".rp-fb-marker")
    assert len(page.query_selector_all(".rp-fb-change")) == 1
    assert abs(bar.bounding_box()["y"] - tabs["top"]) < 2 and abs(marker.bounding_box()["y"] - tabs["top"]) < 2
    assert marker.get_attribute("title").startswith("In a tab not shown · ")
    bar.hover()
    page.wait_for_selector(".rp-fb-card", state="visible")
    assert "in a tab not shown" in page.text_content(".rp-fb-card")
    page.mouse.move(5, 5)
    page.get_by_role("tab", name="Two").click()                     # the marks move onto the paragraph
    page.wait_for_function("""() => {
        const p = [...document.querySelectorAll('[data-rp-id]')].find(e => e.textContent.includes('edited.'));
        const top = p.getBoundingClientRect().top;
        return [...document.querySelectorAll('.rp-fb-change, .rp-fb-marker')]
            .every(m => Math.abs(m.getBoundingClientRect().top - top) < 2);
    }""", timeout=3000)
    page.get_by_role("tab", name="One").click()                     # and back
    page.wait_for_function("""() => Math.abs(document.querySelector('.rp-fb-change').getBoundingClientRect().top
        - document.querySelector('.rp-tabs-bar').getBoundingClientRect().top) < 2""", timeout=3000)


def test_a_page_never_turns_into_another_report_at_its_address(report, page):
    """A's server stopped (idle) and B took its port: A's tab says so, refuses to save into B,
    and doesn't reload into B (whose build id differs)."""
    a, b = report("## A\n\nReport A text.\n", name="a"), report("## B\n\nReport B text.\n", name="b")
    h1, _, url, _ = make_server(a, port=0, pinned=True)
    threading.Thread(target=h1.serve_forever, daemon=True).start()
    h2 = None
    try:
        open_page(page, url)
        page.wait_for_selector("text=Report A text.")
        h1.shutdown()
        h1.server_close()
        h2, _, _, _ = make_server(b, port=h1.server_address[1], pinned=True)
        threading.Thread(target=h2.serve_forever, daemon=True).start()
        page.wait_for_selector(".rp-fb-banner", state="visible")
        assert f"rapport serve '{a.resolve()}'" in page.text_content(".rp-fb-banner")
        msg = page.evaluate("Rapport.api('feedback', '/', {body: {target: {kind: 'report'}, comment: 'for A'}})"
                            ".then(function () { return 'saved'; }, function (e) { return e.message + ' / ' + e.status; })")
        assert "another report" in msg and msg.endswith(" / 0")
        time.sleep(1.5)                                             # several polls: still A, nothing filed in B
        assert "Report A text." in page.text_content(".rp-content") and not Store(b).items()
    finally:
        for h in (h1, h2):
            if h:
                h.shutdown()
                h.server_close()

# ── modules with a server.py ───────────────────────────────────────────────── #
def test_a_module_calls_its_routes_and_follows_its_state(served, page):
    """The `modules new --server` scaffold in a real page: Rapport.api, the server's
    messages, <module>:changed for a write made outside the page, a stale token."""
    from rapport_core.cli import main
    from rapport_core.store import module_store
    assert main(["modules", "new", "signoff", "--server", "--scope", "user"]) == 0
    d, app, url = served()
    open_page(page, url)
    line = ".rp-signoff p"
    page.wait_for_selector(f"{line}:has-text('Nobody has signed off yet.')")
    page.click(".rp-signoff button")                                    # no name: the server refuses
    page.wait_for_selector(f"{line}:has-text('type your name first')")
    page.fill(".rp-signoff input", "Ada")
    page.click(".rp-signoff button")
    page.wait_for_selector(f"{line}:has-text('Signed off: Ada (v1)')")
    assert [s["name"] for s in module_store(d, "signoff").read()["signed"]] == ["Ada"]
    page.evaluate("Rapport.on('signoff:changed', function (m) { window.__meta = m; })")
    with module_store(d, "signoff").edit() as state:                     # as another process would
        state["signed"].append({"name": "Bob", "version": 1, "at": "now"})
    page.wait_for_selector(f"{line}:has-text('Signed off: Ada (v1), Bob (v1)')", timeout=5000)
    assert page.evaluate("window.__meta.revs.signoff") == str(module_store(d, "signoff").rev())
    app.token = "rotated"
    with page.expect_navigation(timeout=5000):
        page.click(".rp-signoff button")


def test_rapport_api_on_a_static_page_rejects_at_once(report, page):
    d = report(REPORT, {"reports/r/assets/demo.gif": GIF})
    build(d)
    page.goto((d / "report.html").as_uri())
    page.wait_for_selector(".rp-content")
    msg = page.evaluate("Rapport.api('signoff', '/').then(function () { return 'resolved'; }, "
                        "function (e) { return e.message + ' / ' + e.status; })")
    assert msg == "Rapport.api needs the review server; this page is a static file (run rapport serve) / 0"


def test_tabs_switch_reveal_and_print(report, page):
    d = report("::::tabs\n:::tab One\nFirst panel text.\n:::\n:::tab Two\nSecond panel text.\n:::\n::::\n")
    res = build(d)
    assert res.ok, res.messages()
    page.goto(res.config.output_path.as_uri())
    second = page.get_by_text("Second panel text.")
    assert page.get_by_text("First panel text.").is_visible() and not second.is_visible()
    page.get_by_role("tab", name="Two").click()
    assert second.is_visible() and not page.get_by_text("First panel text.").is_visible()
    page.get_by_role("tab", name="One").click()
    page.evaluate("Rapport.reveal([...document.querySelectorAll('p')].find(p => p.textContent.includes('Second')))")
    assert second.is_visible()
    page.emulate_media(media="print")
    assert page.get_by_text("First panel text.").is_visible() and second.is_visible()


def test_reports_hub_filters_serves_and_stops(report, isolated_home, page):
    """The reports module on a served page: tag filter, Serve opens the report in a new tab,
    and the page reloads into the new state; Stop brings it back."""
    from rapport_core.serve import running, stop
    for name, front in (("one", 'title = "Belt run"\ntags = ["sms"]'), ("two", 'title = "Disk usage"')):
        d = isolated_home / "work" / "proj" / "reports" / name
        d.mkdir(parents=True)
        (d / "report.md").write_text(f"+++\n{front}\n+++\nText.\n", encoding="utf-8")
        (d / ".rapport").mkdir()
    one = isolated_home / "work" / "proj" / "reports" / "one"
    (isolated_home / ".config" / "rapport").mkdir(parents=True, exist_ok=True)
    (isolated_home / ".config" / "rapport" / "config.toml").write_text(
        '[hub]\nroots = ["~/work"]\n\n[serve]\nport = 0\n', encoding="utf-8")
    hub = report("+++\n[modules.feedback]\nenabled = false\n[modules.reports]\nenabled = true\n+++\n"
                 "::: reports\n:::\n", name="hub")
    httpd, app, url, cfg = make_server(hub, port=0, pinned=True)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    threading.Thread(target=app.watch, args=(0.1,), daemon=True).start()
    try:
        page.goto(url)
        rows = page.locator(".rp-reports-row:visible")
        assert rows.count() == 2
        page.locator(".rp-reports-tag", has_text="#sms").click()
        assert rows.count() == 1 and page.locator(".rp-reports-count").inner_text() == "1 of 2 reports"
        rows.first.hover()                      # the buttons show on hover
        with page.context.expect_page() as tab:
            rows.first.locator("[data-act=serve]").click()
        tab.value.wait_for_url("http://127.0.0.1:*/", timeout=20000)
        assert running(one)["url"] == tab.value.url
        page.wait_for_selector(".rp-reports-row.is-serving", timeout=10000)      # rebuilt and reloaded
        assert page.locator(".rp-reports-filter").input_value() == "sms"         # the filter survives it
        # open already: its title brings that tab back, unreloaded, instead of opening another
        report_tab = tab.value
        report_tab.wait_for_selector(".rp-content")
        report_tab.evaluate("window.marker = 1")
        tabs = len(page.context.pages)
        page.locator(".rp-reports-row.is-serving .rp-reports-title").click()
        page.wait_for_timeout(800)
        assert len(page.context.pages) == tabs and report_tab.evaluate("window.marker") == 1
        page.locator(".rp-reports-row.is-serving .rp-reports-thumb").click()
        page.wait_for_timeout(800)
        assert len(page.context.pages) == tabs and report_tab.evaluate("window.marker") == 1
        page.locator(".rp-reports-row.is-serving").hover()
        page.locator(".rp-reports-row.is-serving [data-act=stop]").click()
        page.wait_for_selector(".rp-reports-row.is-serving", state="detached", timeout=10000)
        assert running(one) is None
        # served again: its old tab takes it back, no new one
        page.locator(".rp-reports-row").filter(has_text="Belt run").hover()
        page.locator(".rp-reports-row").filter(has_text="Belt run").locator("[data-act=serve]").click()
        page.wait_for_selector(".rp-reports-row.is-serving", timeout=20000)
        assert running(one) and len(page.context.pages) == tabs
    finally:
        stop(one)
        httpd.shutdown()
        httpd.server_close()


def test_reports_hub_fetches_closed_groups_thumbnails_when_opened(report, isolated_home, page):
    """An old report's figure isn't in the served page until its group opens; a report without
    figures shows a miniature of its headings."""
    import base64
    work = isolated_home / "work" / "proj" / "reports"
    old, plain = work / "old", work / "plain"
    for d, body in ((old, "Text.\n"), (plain, "## Setup\n\n## Results\n")):
        d.mkdir(parents=True)
        (d / "report.md").write_text(f'+++\ntitle = "{d.name}"\n+++\n{body}', encoding="utf-8")
        (d / ".rapport").mkdir()
    (old / "report.html").write_text('<main id="rp-content"><img src="data:image/gif;base64,'
                                     + base64.b64encode(GIF * 40).decode() + '"></main>', encoding="utf-8")
    then = time.time() - 60 * 86400
    os.utime(old / "report.md", (then, then))
    (isolated_home / ".config" / "rapport").mkdir(parents=True, exist_ok=True)
    (isolated_home / ".config" / "rapport" / "config.toml").write_text(
        '[hub]\nroots = ["~/work"]\n\n[serve]\nport = 0\n', encoding="utf-8")
    hub = report("+++\n[modules.feedback]\nenabled = false\n[modules.reports]\nenabled = true\n+++\n"
                 "::: reports\n:::\n", name="hub")
    httpd, app, url, cfg = make_server(hub, port=0, pinned=True)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        page.goto(url)
        assert page.locator(".rp-reports-mini .is-l1", has_text="Results").count() == 1
        img = page.locator(".rp-reports-group.is-older img")
        assert img.get_attribute("src") is None and img.get_attribute("data-later") == ""
        page.locator(".rp-reports-group.is-older > summary").click()
        page.wait_for_function("!document.querySelector('.rp-reports-group.is-older img').hasAttribute('data-later')")
        assert img.get_attribute("src").startswith("data:image/gif;base64,") and img.is_visible()
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_hub_says_how_to_keep_it_in_a_tab_not_in_its_app(report, isolated_home, page, browser, tmp_path):
    """The hint on the hub's page: shown in a browser tab until dismissed, never in an app
    window (Chrome's --app, display-mode: standalone, as an installed web app)."""
    (isolated_home / ".config" / "rapport").mkdir(parents=True, exist_ok=True)
    (isolated_home / ".config" / "rapport" / "config.toml").write_text(
        '[hub]\nroots = ["~/work"]\ndir = "~/proj/reports/hub"\n', encoding="utf-8")
    hub = report("+++\n[modules.feedback]\nenabled = false\n[modules.reports]\nenabled = true\n+++\n"
                 "::: reports\n:::\n", name="hub")
    httpd, app, url, cfg = make_server(hub, port=0, pinned=True)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        page.goto(url)
        hint = page.locator(".rp-reports-keep")
        assert hint.is_visible() and "Add to Dock" in hint.inner_text()
        hint.locator("button", has_text="Got it").click()
        assert not hint.is_visible()
        page.reload()
        page.wait_for_selector(".rp-reports-filter")
        assert not hint.is_visible()                        # dismissed stays dismissed
        try:
            ctx = browser.browser_type.launch_persistent_context(
                str(tmp_path / "profile"), executable_path=CHOSEN.get("exe"), args=[f"--app={url}"])
        except Exception as e:  # noqa: BLE001 - a headless shell has no app windows
            pytest.skip(f"no app windows in this browser: {e}")
        try:
            app_page = ctx.pages[0] if ctx.pages else ctx.wait_for_event("page")
            app_page.wait_for_selector(".rp-reports-filter")
            assert app_page.evaluate("matchMedia('(display-mode: standalone)').matches")
            assert not app_page.locator(".rp-reports-keep").is_visible()
        finally:
            ctx.close()
    finally:
        httpd.shutdown()
        httpd.server_close()


def hub_world(report, home, reports):
    """A hub page over built reports: {name: front matter [, feedback items]} → (hub dir, {name: dir})."""
    import json
    dirs = {}
    for name, (front, items) in reports.items():
        d = home / "work" / "proj" / "reports" / name
        d.mkdir(parents=True)
        (d / "report.md").write_text(f"+++\n{front}\n+++\n\n## Part\n\nText of {name}.\n", encoding="utf-8")
        assert build(d).ok
        if items:
            (d / ".rapport" / "feedback.json").write_text(json.dumps({"items": items}), encoding="utf-8")
        dirs[name] = d
    (home / ".config" / "rapport").mkdir(parents=True, exist_ok=True)
    (home / ".config" / "rapport" / "config.toml").write_text(
        '[hub]\nroots = ["~/work"]\ndir = "~/proj/reports/hub"\n\n[serve]\nport = 0\n', encoding="utf-8")
    hub = report("+++\n[modules.feedback]\nenabled = false\n[modules.reports]\nenabled = true\n+++\n"
                 "::: reports\n:::\n", name="hub")
    return hub, dirs


def test_reports_hub_opens_an_unserved_report_read_only_and_serve_takes_over_its_tab(report, isolated_home, page):
    """A click on an unserved report's title or picture opens its last build in the report's own tab,
    through the hub, without a server and without reach into the hub; Serve then turns that tab into the
    served page, and after Stop a click shows the static copy in it again; modifier-clicks keep the browser's
    own behaviour."""
    from rapport_core.serve import running, stop
    hub, dirs = hub_world(report, isolated_home, {"one": ('title = "Belt run"', None), "two": ('title = "Disk usage"', None)})
    one = dirs["one"]
    httpd, app, url, cfg = make_server(hub, port=0, pinned=True)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    threading.Thread(target=app.watch, args=(0.1,), daemon=True).start()
    try:
        page.goto(url)
        row = page.locator(".rp-reports-row").filter(has_text="Belt run")
        assert row.locator("a.rp-reports-title").get_attribute("href").startswith("/api/m/reports/static?dir=")
        with page.context.expect_page() as tab:
            row.locator("a.rp-reports-title").click()
        static = tab.value
        static.wait_for_url("**/api/m/reports/static?dir=*")
        static.wait_for_selector(".rp-static-note")
        assert running(one) is None                                     # nothing was started
        assert "Read-only copy" in static.inner_text(".rp-static-note") and "Serve" in static.inner_text(".rp-static-note")
        assert "Text of one." in static.inner_text("body")
        # a sandbox: the copy can't call the hub, and can't read its token
        assert "blocked" in static.evaluate("fetch('/api/meta').then(r => r.status, e => 'blocked')")
        static.locator(".rp-static-note button").click()
        assert static.locator(".rp-static-note").count() == 0
        # the same tab again: no second one; a click on the picture refreshes the copy in it
        tabs = len(page.context.pages)
        static.evaluate("window.marker = 1")
        row.locator("a.rp-reports-thumb").click()
        page.wait_for_selector(".rp-reports-row")
        static.wait_for_selector(".rp-static-note")                     # reloaded: the chip is back
        assert len(page.context.pages) == tabs and static.evaluate("window.marker") is None
        # Ctrl/Cmd-click is the browser's own: a new tab, the named one untouched
        with page.context.expect_page() as extra:
            row.locator("a.rp-reports-title").click(modifiers=[MOD])
        assert len(page.context.pages) == tabs + 1
        extra.value.close()
        # Serve: the static tab turns into the served page, and no tab is added
        row.hover()
        row.locator("[data-act=serve]").click()
        static.wait_for_url("http://127.0.0.1:*/", timeout=30000)
        assert running(one)["url"] == static.url and len(page.context.pages) == tabs
        page.wait_for_selector(".rp-reports-row.is-serving", timeout=10000)
        assert page.locator(".rp-reports-row.is-serving a.rp-reports-title").get_attribute("href") == static.url
        # serving: its title only brings that tab forward, unreloaded
        static.wait_for_selector(".rp-content")
        static.evaluate("window.marker = 1")
        page.locator(".rp-reports-row.is-serving a.rp-reports-title").click()
        page.wait_for_timeout(600)
        assert len(page.context.pages) == tabs and static.evaluate("window.marker") == 1
        # stopped: its tab still holds the old served page (the server is gone), and a click on the
        # report, which now isn't serving, shows its static copy in that tab instead of only focusing it
        page.locator(".rp-reports-row.is-serving").hover()
        page.locator(".rp-reports-row.is-serving [data-act=stop]").click()
        page.wait_for_selector(".rp-reports-row.is-serving", state="detached", timeout=10000)
        assert running(one) is None and static.url.startswith("http://127.0.0.1:")
        row.locator("a.rp-reports-title").click()
        static.wait_for_url("**/api/m/reports/static?dir=*")
        static.wait_for_selector(".rp-static-note")
        assert len(page.context.pages) == tabs
        # a report with no copy yet says so
        two = page.locator(".rp-reports-row").filter(has_text="Disk usage")
        (dirs["two"] / "report.html").unlink()
        with page.context.expect_page() as missing:
            two.locator("a.rp-reports-title").click()
        missing.value.wait_for_selector("text=No built copy yet")
    finally:
        stop(one)
        httpd.shutdown()
        httpd.server_close()


def opacity_is(loc, wanted):
    """Wait out the buttons' fade: a hidden-until-hover button is at 0, a shown one at 1."""
    loc.page.wait_for_function("([el, o]) => getComputedStyle(el).opacity === o", arg=[loc.element_handle(), wanted],
                               timeout=3000)


def test_reports_hub_stars_replies_and_buttons(report, isolated_home, page):
    """Star at once, and the card moves to the top group on the rebuild; the Starred group stays open;
    the buttons are reachable and visible by keyboard and calm under reduced motion; replies get a label."""
    import json
    items = [{"id": "FB-1", "status": "open"}, {"id": "FB-2", "status": "waiting"}, {"id": "FB-3", "status": "waiting"}]
    hub, dirs = hub_world(report, isolated_home, {"one": ('title = "Belt run"', items), "two": ('title = "Disk usage"', None)})
    httpd, app, url, cfg = make_server(hub, port=0, pinned=True)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    threading.Thread(target=app.watch, args=(0.1,), daemon=True).start()
    store = hub / ".rapport" / "modules" / "reports.json"
    try:
        page.goto(url)
        belt = page.locator(".rp-reports-row").filter(has_text="Belt run")
        assert belt.locator(".rp-reports-label.is-open").inner_text() == "1 open"
        reply = belt.locator(".rp-reports-label.is-reply")
        assert reply.inner_text() == "2 replies" and "agent replied" in reply.get_attribute("title")
        star = belt.locator(".rp-reports-star")
        assert star.get_attribute("aria-pressed") == "false"
        opacity_is(star, "0")                                                    # hidden until hover or focus
        belt.hover()
        opacity_is(star, "1")
        star.click()
        assert star.get_attribute("aria-pressed") == "true"                     # at once, before any rebuild
        assert belt.evaluate("li => li.classList.contains('is-starred')")
        page.wait_for_selector(".rp-reports-group.is-starred", timeout=10000)   # the rebuild moved it
        assert page.locator(".rp-reports-group").first.get_attribute("data-group") == "starred"
        card = page.locator(".rp-reports-group.is-starred .rp-reports-row").filter(has_text="Belt run")
        assert card.count() == 1 and page.locator(".rp-reports-row").filter(has_text="Belt run").count() == 1
        assert "is-card" in card.get_attribute("class") and card.locator(".rp-reports-star").get_attribute("aria-pressed") == "true"
        page.mouse.move(0, 0)
        opacity_is(card.locator(".rp-reports-star"), "1")                       # visible unhovered
        opacity_is(card.locator("[data-act=reveal]"), "0")                      # the other buttons aren't
        assert list(json.loads(store.read_text())["starred"]) == [str(dirs["one"])]
        assert not any("starred" in p.read_text() for p in (dirs["one"] / ".rapport").rglob("*.json"))
        # the Starred group can't be closed
        page.locator(".rp-reports-group.is-starred > summary").click()
        assert page.locator(".rp-reports-group.is-starred").evaluate("d => d.open")
        # a reload (a second tab, say) shows the same
        page.reload()
        assert page.locator(".rp-reports-group.is-starred .rp-reports-row").count() == 1
        # keyboard: Tab reaches Serve of a hidden-until-hover row and shows it, with a focus ring
        page.mouse.move(0, 0)
        two = page.locator(".rp-reports-row").filter(has_text="Disk usage")
        two.locator("a.rp-reports-title").focus()
        for _ in range(6):                                  # past the project and tag buttons
            page.keyboard.press("Tab")
            if page.evaluate("document.activeElement.dataset.act") == "serve":
                break
        focused = page.evaluate_handle("document.activeElement")
        assert focused.evaluate("e => e.dataset.act") == "serve"
        opacity_is(two.locator("[data-act=serve]"), "1")
        assert focused.evaluate("e => getComputedStyle(e).outlineStyle") == "solid"
        assert focused.evaluate("e => e.getBoundingClientRect().height") >= 28            # a button you can hit
        # reduced motion: no transition on the buttons
        page.emulate_media(reduced_motion="reduce")
        assert focused.evaluate("e => getComputedStyle(e).transitionDuration") in ("0s", "")
        # unstar from the card: it goes back to its own group
        card = page.locator(".rp-reports-group.is-starred .rp-reports-row").first
        card.hover()
        card.locator(".rp-reports-star").click()
        page.wait_for_selector(".rp-reports-group.is-starred", state="detached", timeout=10000)
        assert json.loads(store.read_text())["starred"] == {}
    finally:
        httpd.shutdown()
        httpd.server_close()
