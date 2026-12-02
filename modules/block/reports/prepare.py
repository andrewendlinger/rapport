"""The rows come from rapport_core.reports, the same as `rapport list`, grouped by when each
report was last active; the starred ones form a group of their own above them all. A title or
picture links to the served report, or, for one that isn't serving, to its last build through the
page's own `/static` route (server.py). A served page watches every listed report's source and
state, so it rebuilds (and reloads) when one is edited, served, stopped, commented on or published.

Thumbnails, in order: the figure the report's `thumbnail` front matter names (an image file, or
text from the figure's source line), the first figure in its report.html (every image there is
already a data: URI), a miniature of its page drawn from its headings, a tile with the project's
initials. Figures are shrunk with a local tool (sips on macOS, ImageMagick elsewhere), kept as PNG
while that is small and else made WebP, and cached on the files' mtimes and sizes, so only a
changed report is looked at again. The served page leaves out the figures of the groups that
start closed; its script fetches them (`/thumbs`) when one opens."""
import base64
import hashlib
import json
import re
import tempfile
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from rapport_core import reports
from rapport_core.config import split_front_matter
from rapport_core.util import BLOCKS_FILE, RapportError, deep_get, state_dir

STATIC_ROUTE = "/api/m/reports/static"     # server.py: the last build of a report, read-only
# (id, label, newer than this many days, open at first)
GROUPS = [("today", "Today", 1, True), ("week", "This week", 7, True), ("month", "This month", 31, False),
          ("older", "Older", None, False)]


def _when(iso, now):
    """Short, since the group already says roughly when: 15:03, yesterday, Mon, 12 Nov, 12 Nov 2025."""
    if not iso:
        return ""
    try:
        t = datetime.fromisoformat(iso)
    except ValueError:
        return str(iso)
    days = (now.date() - t.date()).days
    if days <= 0:
        return t.strftime("%H:%M")
    if days == 1:
        return "yesterday"
    if days < 7:
        return t.strftime("%a")
    return t.strftime("%-d %b") if t.year == now.year else t.strftime("%-d %b %Y")


def _age(iso, now):
    """Whole days since `iso`; never negative, so a clock ahead of this one still lands in Today."""
    try:
        return max(0, (now.date() - datetime.fromisoformat(iso).date()).days)
    except (TypeError, ValueError):
        return 10 ** 6


IMG_RE = re.compile(rb'<img\b([^>]*?)\bsrc="data:(image/(?:png|jpeg|gif|webp|svg\+xml));base64,([A-Za-z0-9+/=]+)"')
TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
         ".webp": "image/webp", ".svg": "image/svg+xml"}
MIN_BYTES = 1500            # smaller: an icon, not a figure
RAW_MAX = 160_000           # a raster image used as it is when no tool can shrink it
SVG_MAX = 400_000
# A shrunk figure stays PNG up to this size: diagrams, plots and text compress well and stay
# crisp. Larger ones (photos, scans, dense collages) become WebP at this quality, the same to the
# eye at thumbnail size and about a fifth of the bytes.
PNG_MAX = 40_000
WEBP_QUALITY = 85
TILES = 5                   # tile colours (style.css: .is-c0 … .is-c4)
WORKERS = 4                 # figures shrunk at once, on a hub's first build


def first_image(html: bytes, start: int | None = None, end: int | None = None):
    """(mime, bytes) of the first figure in the content of a built report (or between `start`
    and `end`), or None. The dark variant of a diagram, icons and other chrome (data-rp-ui) are skipped."""
    if start is None:
        start = max(html.find(b'id="rp-content"'), 0)
    for m in IMG_RE.finditer(html, start, len(html) if end is None else end):
        attrs = m.group(1)
        if b"rp-diagram-dark" in attrs or b"rp-icon" in attrs or b"data-rp-ui" in attrs:
            continue
        data = base64.b64decode(m.group(3))
        if len(data) >= MIN_BYTES:
            return m.group(2).decode(), data
    return None


def named_figure(d: Path, value: str, html: bytes | None):
    """The figure the front matter's `thumbnail` names: an image file in the report folder, or
    a figure inside the first block whose source line mentions it (a file name, a caption:
    blocks.json holds each block's source and lines). None if nothing matches."""
    p = (d / value).resolve()
    if TYPES.get(p.suffix.lower()) and p.is_relative_to(d.resolve()) and p.is_file():
        return TYPES[p.suffix.lower()], p.read_bytes()
    if html is None:
        return None
    try:
        blocks = json.loads((state_dir(d) / BLOCKS_FILE).read_text(encoding="utf-8")).get("blocks", {})
    except (OSError, ValueError):
        return None
    items = [(bid, b) for bid, b in blocks.items() if isinstance(b, dict)]
    for i, (bid, b) in enumerate(items):
        if value not in str(b.get("src", "")):
            continue
        at = html.find(f'data-rp-id="{bid}"'.encode())
        if at < 0:
            continue
        last = (b.get("lines") or [0, 0])[-1]
        after = next((n for n, nb in items[i + 1:] if (nb.get("lines") or [0])[0] > last), None)  # not nested
        end = html.find(f'data-rp-id="{after}"'.encode(), at) if after else -1
        found = first_image(html, at, end if end > 0 else None)
        if found:
            return found
    return None


def _magick(ctx):
    return ctx.tool("magick") or ctx.tool("convert")


def shrink(ctx, mime: str, data: bytes, px: int):
    """The figure at thumbnail size (compact()), the image as it is (an SVG, or a small raster
    when no tool can shrink it), or None."""
    if mime == "image/svg+xml":
        return (mime, data) if len(data) <= SVG_MAX else None
    sips, magick = ctx.tool("sips"), _magick(ctx)
    if sips or magick:
        with tempfile.TemporaryDirectory(prefix="rapport-thumb-", ignore_cleanup_errors=True) as tmp:
            src, out = Path(tmp) / ("in" + next((k for k, v in TYPES.items() if v == mime), "")), Path(tmp) / "out.png"
            src.write_bytes(data)
            try:
                if sips:
                    ctx.run([sips, "-Z", str(px), "-s", "format", "png", str(src), "--out", str(out)])
                else:
                    ctx.run([magick, f"{src}[0]", "-thumbnail", f"{px}x{px}>", str(out)])
                return compact(ctx, out.read_bytes())
            except (ValueError, OSError):
                pass
    return (mime, data) if len(data) <= RAW_MAX else None


def compact(ctx, png: bytes):
    """(mime, bytes): the PNG while it is small (PNG_MAX), else WebP when that is smaller. Without
    a WebP encoder (cwebp, or ImageMagick built with WebP) the PNG: larger, never worse."""
    cwebp, magick = ctx.tool("cwebp"), _magick(ctx)
    if len(png) <= PNG_MAX or not (cwebp or magick):
        return "image/png", png
    with tempfile.TemporaryDirectory(prefix="rapport-thumb-", ignore_cleanup_errors=True) as tmp:
        src, out = Path(tmp) / "in.png", Path(tmp) / "out.webp"
        src.write_bytes(png)
        try:
            if cwebp:       # sharp_yuv: crisp coloured edges, as on lines and text
                ctx.run([cwebp, "-quiet", "-q", str(WEBP_QUALITY), "-m", "6", "-sharp_yuv", str(src), "-o", str(out)])
            else:
                ctx.run([magick, str(src), "-quality", str(WEBP_QUALITY), "-define", "webp:method=6", str(out)])
            webp = out.read_bytes()
        except (ValueError, OSError):
            return "image/png", png
    return ("image/webp", webp) if 0 < len(webp) < len(png) else ("image/png", png)


def _stamp(p: Path) -> str:
    try:
        st = p.stat()
        return f"{st.st_mtime_ns}:{st.st_size}"
    except OSError:
        return "-"


def thumbnail(ctx, r: dict) -> tuple[str, str]:
    """(data: URI of the report's figure, or "" for none; a problem with the front matter's
    `thumbnail`). Cached on the files it comes from and the tools that shrink it."""
    d = Path(r["dir"])
    page = d / reports.OUTPUT
    value, px = r["thumbnail"], ctx.module("reports").get("thumbnail_px", 480)
    tools = "|".join(str(ctx.tool(t)) for t in ("sips", "magick", "convert", "cwebp"))
    key = "\0".join(["reports-thumb-4", str(d), value, _stamp(page), _stamp(state_dir(d) / BLOCKS_FILE),
                     _stamp(d / value) if value else "", str(px), tools])

    def produce() -> bytes:
        try:
            html = page.read_bytes()
        except OSError:
            html = None
        note, found = "", None
        if value:
            found = named_figure(d, value, html)
            if not found:
                note = f"thumbnail {value!r} names no image file or figure in it"
        if not found and html is not None:
            found = first_image(html)
        small = shrink(ctx, *found, px) if found else None
        head = f"{small[0] if small else ''}\n{note}\n".encode()
        return head + (small[1] if small else b"")

    mime, note, data = ctx.cached(key, produce).split(b"\n", 2)
    uri = f"data:{mime.decode()};base64,{base64.b64encode(data).decode()}" if mime else ""
    return uri, note.decode()


# ── the miniature of a report without figures ─────────────────────────────── #
FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
HEADING_RE = re.compile(r"^ {0,3}(#{1,4})[ \t]+(.+?)(?:[ \t]+#+)?[ \t]*$")
ATTRS_RE = re.compile(r"\s*\{[^{}]*\}\s*$")         # {#id .class}
LINK_RE = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")
MARKS_RE = re.compile(r"[*_`]+")
OUTLINE_MAX = 12


def outline(source: Path, title: str = "") -> list[dict]:
    """The report's section headings, two levels deep, as plain text (`level` 1 or 2, `text`).
    Read from the source, not report.html, so a report never built has them too. A heading that
    repeats the title (a leading `# Title`) is left out."""
    try:
        text = source.read_text(encoding="utf-8")
        _, body, _ = split_front_matter(text)
    except (OSError, RapportError):
        return []
    found, fence = [], None
    for line in body.split("\n"):
        m = FENCE_RE.match(line)
        if m and (fence is None or (m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence)
                                    and not m.group(2).strip())):
            fence = m.group(1) if fence is None else None
            continue
        h = None if fence else HEADING_RE.match(line)
        if h:
            words = MARKS_RE.sub("", LINK_RE.sub(r"\1", ATTRS_RE.sub("", h.group(2)))).strip()
            if words and not (len(h.group(1)) == 1 and words == title):
                found.append((len(h.group(1)), words))
    if not found:
        return []
    top = min(level for level, _ in found)
    return [{"level": level - top + 1, "text": words} for level, words in found if level <= top + 1][:OUTLINE_MAX]


def initials(project: str) -> str:
    words = [w for w in re.split(r"[-_ .]+", project) if w]
    if len(words) == 1:
        return words[0][:2].upper()
    return "".join(w[0] for w in words[:2]).upper() or "?"


def link_of(ctx, r) -> str:
    """Where a click on the report goes: its server while it runs, else the last build, which the
    page's route hands out (a browser won't open a file: link from an http page). A static copy of
    this page isn't served, so there the file itself ("" if the report has no build)."""
    if r["serving"]:
        return r["serving"]
    if ctx.served:
        return f"{STATIC_ROUTE}?dir={urllib.parse.quote(r['dir'], safe='')}"
    built = Path(r["dir"]) / reports.OUTPUT
    return built.as_uri() if built.is_file() else ""


def rows(ctx, watch=True, thumbs=True):
    cfg = ctx.config
    mod = ctx.module("reports")
    roots = [r for r in deep_get(cfg, "hub.roots", []) or [] if isinstance(r, str) and r]
    exclude = [r for r in deep_get(cfg, "hub.exclude", []) or [] if isinstance(r, str) and r]
    quiet = {s.lower() for s in mod.get("quiet_status", [])}
    now = datetime.now()
    found = reports.collect(roots, exclude + [str(ctx.report_dir)], deep_get(cfg, "confluence.site", "") or "",
                            cache=True)
    reports.apply_stars(found, reports.stars(ctx.report_dir))
    thumbs = thumbs and mod.get("thumbnails", True)
    with ThreadPoolExecutor(WORKERS) as pool:       # shrinking takes a moment per figure, the first time
        pics = list(pool.map(lambda r: thumbnail(ctx, r), found)) if thumbs else [("", "")] * len(found)
    for r, (pic, note) in zip(found, pics):
        r["thumb"], r["thumb_later"] = pic, False
        r["outline"] = outline(reports.source_of(Path(r["dir"])), r["title"]) if thumbs and not pic else []
        if note:
            ctx.warn(f"{r['where']}: {note}; showing another picture")
        r["link"] = link_of(ctx, r)
        r["when"] = _when(r["active"], now)
        r["status_shown"] = "" if r["status"].lower() in quiet else r["status"]
        r["info"] = " · ".join(x for x in (
            r["status_shown"], f"v{r['version']}", r["edited"] and f"edited {r['edited'].replace('T', ' ')}",
            r["served"] and f"served {r['served'].replace('T', ' ')}") if x)
        r["initials"] = initials(r["project"])
        r["tile"] = int(hashlib.md5(r["project"].encode()).hexdigest(), 16) % TILES
        r["search"] = " ".join([r["title"], r["subtitle"], r["project"], r["where"], r["status"], *r["tags"]]).lower()
        for f in reports.watch_files(r["dir"]) if watch else ():
            ctx.watch(f)
    return found


def groups(found, cards=()):
    """Starred first (always open, always cards), then serving, then by last activity. Each group:
    id, label, rows, open, cards, pinned (can't be closed)."""
    now = datetime.now()
    starred = [r for r in found if r.get("starred")]
    found = [r for r in found if not r.get("starred")]
    out = [{"id": "starred", "label": "Starred", "rows": starred, "open": True, "pinned": True},
           {"id": "serving", "label": "Serving", "rows": [r for r in found if r["serving"]], "open": True}]
    rest = [r for r in found if not r["serving"]]
    newer = 0
    for gid, label, days, is_open in GROUPS:
        mine = [r for r in rest if newer <= _age(r["active"], now) and (days is None or _age(r["active"], now) < days)]
        out.append({"id": gid, "label": label, "rows": mine, "open": is_open})
        newer = days or newer
    out = [g for g in out if g["rows"]]
    for g in out:
        g["cards"] = g.get("pinned", False) or g["id"] in cards
    if len(out) == 1:
        out[0]["open"] = True
    return out


def hold_closed(ctx, found_groups) -> None:
    """On the served page, the figures of the groups that start closed stay out of the page: most
    reports are in them, and most visits never open them. The page's /thumbs route hands them
    out when one opens. report.html keeps them all, so it stays a complete file."""
    held = {}
    if ctx.served:
        for g in found_groups:
            for r in g["rows"] if not g["open"] else ():
                if r["thumb"]:
                    held[r["dir"]], r["thumb_later"] = r["thumb"], True
        reports.HELD[str(Path(ctx.report_dir).resolve())] = held


def keep_hint(ctx):
    """On the hub's own page: how to keep it at hand (an installed web app, a bookmark) and, on
    macOS without the login agent, how to keep it running. The script shows it only on a served
    page in a browser tab, until dismissed; an installed app window never shows it."""
    hub_dir = reports.hub_dir_from(deep_get(ctx.config, "hub.dir", "") or "")
    if Path(ctx.report_dir).resolve() != hub_dir.resolve():
        return None
    from rapport_core import hub
    return {"install": hub.macos() and not hub.installed()}


def prepare(node, ctx):
    found = rows(ctx)
    found_groups = groups(found, ctx.module("reports").get("cards", []))
    hold_closed(ctx, found_groups)
    return {"rows": found, "groups": found_groups, "keep": keep_hint(ctx)}


def confluence(node, ctx, cf):
    return {"rows": rows(ctx, watch=False, thumbs=False)}
