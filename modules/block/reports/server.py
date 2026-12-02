"""reports: act on a listed report from the page. Only folders the page lists (under
[hub] roots) are accepted, so the token-guarded page can't be turned on anything else.
Serving and stopping write that report's server.json, which the page watches: it
rebuilds and reloads with the new state. The thumbnails the page leaves out wait in the
server's memory (reports.HELD). The only state kept in this module's store is the stars:
{"starred": {report folder: when}}, which `rapport list` reads too (reports.stars).

/static hands out a report's last build (report.html) without serving the report: a click
on an unserved report opens it read-only. A browser won't follow a link from an http page to
a file: URL, so the page's own server delivers it."""
import html
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from rapport_core import ROOT, reports, serve


def routes(r):
    r.post("/serve", serve_report)      # body: {"dir": "/abs/report"} → {"url": …}
    r.post("/stop", stop_report)        # body: {"dir": …}
    r.post("/reveal", reveal)           # body: {"dir": …}: open the folder in the file manager
    r.post("/star", star_report)        # body: {"dir": …, "starred": true|false}
    r.post("/refresh", refresh)         # look for new reports: rebuild the page
    r.get("/thumbs", thumbs)            # → {dir: data: URI}: the thumbnails the page left out
    r.get("/static", static_copy)       # ?dir=/abs/report → its last build, as a page


def _listed(req, d: str) -> Path:
    known = {str(p) for p in reports.listed(req.full_config, req.report_dir)}
    if d not in known:
        raise req.Refused(f"not a report this page lists: {d or '(none given)'}")
    return Path(d)


def _report(req) -> Path:
    return _listed(req, str(req.body.get("dir") or ""))


def serve_report(req):
    """Through the CLI rather than serve.detach(): the server must not be this process's child,
    or once stopped it would linger as a zombie that looks alive."""
    d = _report(req)
    cmd = [sys.executable, str(ROOT / "scripts" / "rapport.py"), "serve", str(d), "--detach", "--no-open"]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL, cwd=d, timeout=60)
    except subprocess.TimeoutExpired:
        raise req.Refused(f"the server for {d} took over a minute to start; see {d / '.rapport' / 'server.log'}") \
            from None
    if out.returncode != 0:
        raise req.Refused((out.stderr or out.stdout).strip().removeprefix("rapport: ") or "serve failed")
    info = serve.running(d)
    if not info:
        raise req.Refused(f"the server for {d} did not come up; see {d / '.rapport' / 'server.log'}")
    return {"url": info["url"]}


def stop_report(req):
    d = _report(req)
    if serve.stop(d) != 0:
        raise req.Refused(f"the server for {d} is still running; try again, or stop it with "
                          f"`rapport serve --stop {d}`")
    return {"stopped": True}


def reveal(req):
    d = _report(req)
    if sys.platform == "darwin":
        cmd = ["open", "-R", str(d)]        # show it in Finder: plain `open` would launch a folder named X.app
    elif sys.platform.startswith("win"):
        os.startfile(str(d))        # noqa: S606 - a folder the page lists
        return {"ok": True}
    else:
        cmd = ["xdg-open", str(d)]
    try:
        subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    except OSError as e:
        raise req.Refused(f"could not open {d}: {e}") from None
    return {"ok": True}


def star_report(req):
    """Star or unstar a report. The wanted state is sent, not a toggle, so a repeat or a second
    tab can't flip it back. Stars of folders that are gone are dropped on the way. The page's own
    source is touched afterwards, as `refresh` does, so the page rebuilds with the report moved
    (the module's state file lies in the state folder, which the watcher leaves alone)."""
    d = _report(req)
    want = req.body.get("starred")
    if not isinstance(want, bool):
        raise req.Refused('send "starred": true or false')
    with req.store.edit() as state:
        stars = state.get(reports.STARS_KEY)
        stars = {k: v for k, v in stars.items() if Path(k).is_dir()} if isinstance(stars, dict) else {}
        if want:
            stars.setdefault(str(d), datetime.now().isoformat(timespec="seconds"))
        else:
            stars.pop(str(d), None)
        state[reports.STARS_KEY] = stars
    os.utime(req.full_config.source_path)
    return {"starred": want}


def describe(state, config):
    """What `rapport modules state reports` prints."""
    return "\n".join(f"★ {d}" for d in state.get(reports.STARS_KEY) or {}) or "no starred reports"


def refresh(req):
    """Touch the page's own source: the server sees a change, rebuilds (scanning again) and reloads."""
    os.utime(req.full_config.source_path)
    return {"ok": True}


def thumbs(req):
    """The thumbnails of the groups that start closed, which the last build of this page left out
    (prepare.py's hold_closed). The script asks once, when the first of those groups opens."""
    return reports.HELD.get(str(Path(req.report_dir).resolve()), {})


# ── the last build, read-only ──────────────────────────────────────────────── #
# The copy is a report's own HTML, with its scripts, at this server's address. A sandbox without
# allow-same-origin gives it an opaque origin, like a file opened from disk: it can't read this
# page's session token or call its routes. What a static report still does (print, download,
# links that open new tabs, alerts) stays allowed. Its storage is blocked, as the kernel and
# the theme toggle expect (they try and carry on).
SANDBOX = "sandbox allow-scripts allow-popups allow-popups-to-escape-sandbox allow-downloads allow-modals"
# Added to the page when it is handed out, not built into report.html: the file stays clean. The
# chip is the hub's counterpart of the `static-hint` feature, which only speaks on a file: page.
NOTE = """<div class="rp-static-note" data-rp-ui role="note">
<span>Read-only copy, built %(when)s. To comment, press <b>Serve</b> on the hub.</span>
<button type="button" aria-label="Dismiss">\u2715</button></div>
<style>
.rp-static-note{position:fixed;right:16px;bottom:16px;z-index:60;display:flex;align-items:center;gap:10px;
  box-sizing:border-box;max-width:min(560px,calc(100vw - 32px));padding:8px 8px 8px 12px;
  border:1px solid var(--rp-line);border-left:3px solid var(--rp-accent);border-radius:var(--rp-radius);
  background:var(--rp-surface);color:var(--rp-ink-soft);box-shadow:var(--rp-shadow);font:13px/1.5 var(--rp-sans)}
.rp-static-note b{color:var(--rp-ink)}
.rp-static-note button{flex:none;border:0;background:none;color:var(--rp-ink-faint);font:inherit;
  cursor:pointer;padding:2px 6px;border-radius:var(--rp-radius)}
.rp-static-note button:hover{color:var(--rp-ink)}
.rp-static-note button:focus-visible{outline:2px solid var(--rp-accent)}
@media print{.rp-static-note{display:none}}
</style>
<script>
(function () {
  var note = document.querySelector(".rp-static-note");
  note.querySelector("button").addEventListener("click", function () { note.remove(); });
})();
</script>
"""
NOT_BUILT = """<!doctype html><meta charset="utf-8"><title>No copy yet</title>
<meta name="color-scheme" content="light dark">
<body style="font:16px/1.6 system-ui,sans-serif;max-width:34em;margin:12vh auto;padding:0 24px">
<h1 style="font-size:1.3em">No built copy yet</h1>
<p>%(what)s has no %(file)s, so there is nothing to show without serving it.</p>
<p>Press <b>Serve</b> on the hub: it builds the report and opens it here.</p>
</body>
"""


def static_copy(req):
    d = _listed(req, req.query.get("dir", ""))
    page = d / reports.OUTPUT
    try:
        built = page.read_bytes()
        when = datetime.fromtimestamp(page.stat().st_mtime).strftime("%-d %b %H:%M")
    except OSError:
        text = NOT_BUILT % {"what": html.escape(str(d)), "file": reports.OUTPUT}
        return req.Response(text, status=404,
                            headers={"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'"})
    note = (NOTE % {"when": html.escape(when)}).encode("utf-8")
    at = built.rfind(b"</body>")
    body = built + note if at < 0 else built[:at] + note + built[at:]
    return req.Response(body, headers={"Content-Security-Policy": SANDBOX})
