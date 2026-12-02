"""rapport command line."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date
from pathlib import Path

from . import __version__, history, writinglog
from . import config as config_mod
from .schema import is_leaf, load_core_tree
from .util import RapportError, state_dir, toml_repr

REPORT_TEMPLATE = """+++
title = {title}
subtitle = ""
date = "{today}"
tags = []
+++

## Summary

Lead with the conclusions.
"""

VALUE_OPTIONS = {"-C", "--set", "--key", "--kind", "--scope", "--note", "--quote", "--block", "--action", "--extends",
                 "-n", "-m", "--message"}

# commands whose first positional is an action: `rapport feedback <dir>` means `feedback list <dir>`
DEFAULT_ACTIONS = {
    "feedback": ("list", {"list", "resolve", "reopen", "add", "reply"}),
    "config": ("show", {"show", "validate", "defaults", "paths"}),
    "modules": ("list", {"list", "info", "new", "check", "diff", "state"}),
    "history": ("list", {"list", "show", "diff", "restore", "save"}),
}


# ── helpers ──────────────────────────────────────────────────────────────────── #
def report_dir_of(args) -> Path:
    d = getattr(args, "dir", None) or getattr(args, "C", None) or "."
    p = Path(d).expanduser().resolve()
    if p.is_file():
        p = p.parent
    return p


def load_cfg(args):
    d = report_dir_of(args)
    try:
        cfg, _ = config_mod.load_for_report(d, getattr(args, "set", None))
    except RapportError:
        if (d / "report.md").exists():
            raise
        cfg = config_mod.load(d, None, getattr(args, "set", None))
    return cfg


def print_messages(lines, stream=sys.stderr):
    for line in lines:
        print(line, file=stream)


# ── commands ─────────────────────────────────────────────────────────────────── #
def cmd_init(args) -> int:
    target = args.dir or getattr(args, "C", None)
    if not target:
        raise RapportError("usage: rapport init <dir> [--title TITLE]")
    d = Path(target).expanduser().resolve()
    src = d / "report.md"
    if src.exists() and not args.force:
        raise RapportError(f"{src} exists (use --force to overwrite)")
    if src.exists():
        history.edited(d, None, "init")         # --force: the report it replaces stays in the history
    d.mkdir(parents=True, exist_ok=True)
    (d / "assets").mkdir(exist_ok=True)
    title = args.title or d.name.replace("-", " ").replace("_", " ").capitalize()
    src.write_text(REPORT_TEMPLATE.format(title=toml_repr(title), today=date.today().isoformat()),
                   encoding="utf-8")
    history.created(d)
    print(f"created {src}")
    print(f"next: rapport brief {d}   (writing rules + modules), then write report.md")
    return 0


def cmd_build(args) -> int:
    from .build import build
    d = report_dir_of(args)
    if args.watch:
        from .serve import watch_loop
        return watch_loop(d, args.set)
    res = build(d, args.set)
    print_messages(res.messages())
    print(f"{'built' if res.ok else 'built with errors'} {res.config.output_path}")
    writinglog.agent_done(d, res.config, res.blocks, "build")
    history.edited(d, res.config, "build")
    return 0 if res.ok else 1


def cmd_serve(args) -> int:
    from . import serve
    d = report_dir_of(args)
    if args.stop:
        return serve.stop(d)
    if args.status:
        return serve.status(d)
    if args.detach:
        return serve.detach(d, args)
    return serve.run(d, args)


def cmd_list(args) -> int:
    from . import reports
    try:
        cfg = load_cfg(args)
    except RapportError:            # a report here with broken front matter: listing doesn't need its config
        cfg = config_mod.load(Path.cwd(), None, getattr(args, "set", None))
    return reports.list_cmd(cfg, args.roots, args.json)


def cmd_hub(args) -> int:
    """`rapport hub`: serve the hub report (every report under [hub] roots) in the background."""
    from . import hub
    return hub.cli(args)


def cmd_feedback(args) -> int:
    from . import feedback
    return feedback.cli(args, report_dir_of(args))


def cmd_history(args) -> int:
    return history.cli(args, report_dir_of(args))


def cmd_lint(args) -> int:
    from .lint import lint
    d = report_dir_of(args)
    problems, res = lint(d, args.set)
    writinglog.agent_done(d, res.config, res.blocks, "lint")
    print_messages(problems + res.notes(), sys.stdout)       # notes are for the user: they don't fail lint
    if not problems:
        print("lint: clean")
    return 1 if problems else 0


def cmd_brief(args) -> int:
    from .brief import brief
    print(brief(load_cfg(args)))
    return 0


def cmd_config(args) -> int:
    if args.action == "defaults":
        print(config_defaults_text())
        return 0
    if args.action == "paths":
        return config_paths(report_dir_of(args), args.json)
    cfg = load_cfg(args)
    if args.action == "validate":
        print_messages(cfg.warnings, sys.stdout)
        print("config: valid" if not cfg.warnings else f"config: {len(cfg.warnings)} problem(s)")
        return 1 if cfg.warnings else 0
    # show
    if args.json:
        print(json.dumps(cfg.data, indent=2, ensure_ascii=False, default=str))   # TOML dates → strings
        return 0
    print(f"# resolved config for {cfg.report_dir}")
    print("# layers: " + " → ".join(layer.name for layer in cfg.layers))
    for line in _flatten(cfg.data, (), cfg if args.origin else None, args.key):
        print(line)
    print_messages([f"warning: {w}" for w in cfg.warnings])
    return 0


def _flatten(data, path, cfg, prefix):
    for k, v in data.items():
        p = path + (k,)
        dotted = ".".join(p)
        if isinstance(v, dict) and v and not (p[0] in ("meta",) and len(p) > 1):
            yield from _flatten(v, p, cfg, prefix)
            continue
        if prefix and not dotted.startswith(prefix):
            continue
        line = f"{dotted} = {json.dumps(v, ensure_ascii=False)}"
        if cfg is not None:
            line += f"    # {cfg.origin(dotted, v)}"
        yield line


def _status(p: Path | None) -> str:
    return "disabled" if p is None else "exists" if p.exists() else "missing"


def config_paths(report_dir: Path, as_json: bool) -> int:
    """Where config is read from. Reports a bad RAPPORT_CONFIG instead of failing on it."""
    up = config_mod.user_paths(strict=False)
    status = (lambda p: "unusable") if up.error else _status       # noqa: E731 - nothing there is read
    user = {"config": up.config_file, "learned": up.learned_file, "modules": up.modules_dir,
            "presets": up.presets_dir}
    env = {var: os.environ[var] for var in (config_mod.CONFIG_ENV, config_mod.CONFIG_DIR_ENV, "XDG_CONFIG_HOME")
           if os.environ.get(var)}
    notes = [f"{up.ignored} ignored because {config_mod.CONFIG_ENV} is set"] if up.ignored else []
    if up.config_file is None:
        notes.append(f"{config_mod.CONFIG_ENV} isn't a regular file: no user config, learned rules, modules or presets")
    mine = {p.resolve() for p in (up.config_file, up.learned_file) if p}
    project = [p for d in config_mod.project_dirs_for(report_dir)
               for p in (d / config_mod.PROJECT_FILE, d / config_mod.LEARNED_PROJECT) if p.is_file()]
    state = state_dir(report_dir)
    if as_json:
        print(json.dumps({
            "source": up.source, "env": env, "error": up.error, "notes": notes,
            "user": {k: {"path": str(p) if p else None, "status": status(p)} for k, p in user.items()},
            "project": [{"path": str(p), "loaded_as_user": p.resolve() in mine} for p in project],
            "state_dir": {"path": str(state), "status": _status(state)},
        }, indent=2))
        return 0
    chosen = f"{up.source}={env[up.source]}" if up.source in env else "default (~/.config/rapport)"
    print(f"user config (chosen by {chosen})")
    for k, p in user.items():
        print(f"  {k:<8} {p or '-'}  [{status(p)}]")
    if up.error:
        print(f"  error: {up.error} (every other command but serve --stop/--status fails until this is fixed)")
    for n in notes:
        print(f"  note: {n}")
    print(f"project files for {report_dir}")
    for p in project:
        print(f"  {p}" + ("  [same file as the user config: loaded once, as user]" if p.resolve() in mine else ""))
    if not project:
        print("  (none)")
    print(f"state folder\n  {state}  [{_status(state)}]")
    return 0


def config_defaults_text() -> str:
    core = load_core_tree()
    out = ["# rapport configuration reference (generated from config/schema.toml).",
           "# Put any of this in your user config (`rapport config paths` shows where), a",
           "# rapport.toml next to (or above) a report, or the report's +++ front matter.",
           "# Nearer wins.", ""]

    def emit(tree, path):
        leaves = [(k, v) for k, v in tree.items() if is_leaf(v)]
        sections = [(k, v) for k, v in tree.items() if not is_leaf(v) and isinstance(v, dict)]
        if leaves and path:
            out.append(f"[{'.'.join(path)}]")
        for k, spec in leaves:
            doc = spec.get("doc", "")
            extra = []
            if spec.get("merge") == "append":
                extra.append('appends across layers; a "" entry drops what came before it')
            if spec.get("choices"):
                extra.append("one of: " + ", ".join(spec["choices"]))
            out.append(f"# {doc}" + (f" ({'; '.join(extra)})" if extra else ""))
            out.append(f"{config_mod.toml_key(k)} = {toml_repr(spec.get('default'))}")
        if leaves:
            out.append("")
        for k, sub in sections:
            emit(sub, path + (k,))

    emit(core, ())
    out += ["# ── modules ──", "# Each module's settings live at [modules.<name>]; see",
            "# `rapport modules info <name>`. Every module takes `enabled = true|false`."]
    return "\n".join(out)


def cmd_modules(args) -> int:
    from . import modules_cmd
    from .registry import NAME_RE
    # `modules list ./reports/x`: a path is never a module name
    if args.name and not args.dir and not NAME_RE.match(args.name) and Path(args.name).expanduser().is_dir():
        args.dir, args.name = args.name, None
    return modules_cmd.cli(args, load_cfg(args))


def cmd_gallery(args) -> int:
    from . import modules_cmd
    return modules_cmd.gallery(args, load_cfg(args))


def cmd_export(args) -> int:
    from .confluence_cli import export_cmd
    return export_cmd(args, report_dir_of(args))


def cmd_confluence(args) -> int:
    from .confluence_cli import confluence_cmd
    if args.page and not args.dir and Path(args.page).expanduser().is_dir():    # `diff --local DIR`
        args.page, args.dir = None, args.page
    return confluence_cmd(args, report_dir_of(args))


def cmd_writing(args) -> int:
    from .lint import writing_add
    d = report_dir_of(args)
    if args.action in ("add", "reject"):
        if not args.rule:
            raise RapportError(f'usage: rapport writing {args.action} "<rule>"')
        if args.action == "add":
            return writing_add(d, args.rule, args.scope, args.avoid, args.approved)
        cfg, _ = config_mod.load_for_report(d, getattr(args, "set", None))
        writinglog.rule_decision(cfg, " ".join(args.rule.split()), "rejected", "avoid" if args.avoid else "rule")
        print("noted: not proposed again" if writinglog.enabled(cfg) else "noted (the writing log is off, so nothing kept)")
        return 0
    if args.rule:
        raise RapportError(f"rapport writing {args.action} takes no rule; use -C <dir> for the report folder")
    if args.action == "forget":
        return writinglog.forget(args.report, args.before, args.entry)
    cfg = load_cfg(args)            # the log spans every report: any folder will do
    if args.action == "log":
        return writinglog.status(cfg, d)
    return writinglog.digest(cfg, args.all, args.json, args.done)


# ── parser ───────────────────────────────────────────────────────────────────── #
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="rapport", description="Modular HTML reports with in-page reader feedback.")
    ap.add_argument("--version", action="version", version=f"rapport {__version__}")
    ap.add_argument("-C", metavar="DIR", help="report folder (default: current directory)")
    sub = ap.add_subparsers(dest="cmd", metavar="COMMAND")

    def add(name, fn, help_, dir_arg=True):
        p = sub.add_parser(name, help=help_, description=help_)
        p.set_defaults(fn=fn)
        p.add_argument("-C", metavar="DIR", default=argparse.SUPPRESS, help="report folder")
        p.add_argument("--set", action="append", metavar="KEY=VALUE", help="override a config key for this run")
        if dir_arg:
            p.add_argument("dir", nargs="?", help="report folder (default: current directory)")
        return p

    p = add("init", cmd_init, "scaffold a report folder (report.md + assets/)")
    p.add_argument("--title")
    p.add_argument("--force", action="store_true")

    p = add("build", cmd_build, "build report.html")
    p.add_argument("--watch", action="store_true", help="rebuild whenever sources change")

    p = add("serve", cmd_serve, "serve the report for review: comments autosave, page live-reloads")
    p.add_argument("--port", type=int, help="pin a port (fails if busy)")
    p.add_argument("--no-open", action="store_true", help="don't open a browser")
    p.add_argument("--detach", action="store_true", help="run in the background and print the URL")
    p.add_argument("--status", action="store_true", help="show the running server for this report")
    p.add_argument("--stop", action="store_true", help="stop the background server")

    p = add("list", cmd_list, "list every report under [hub] roots (or the folders given), most recent first",
            dir_arg=False)
    p.add_argument("roots", nargs="*", help="folders to search instead of [hub] roots")
    p.add_argument("--json", action="store_true", help="machine-readable output")

    p = add("hub", cmd_hub, "serve a page listing every report under [hub] roots, to re-serve, stop or open them",
            dir_arg=False)
    p.add_argument("--port", type=int, help="use this port instead of [hub] port (fails if busy)")
    p.add_argument("--no-open", action="store_true", help="don't open a browser")
    p.add_argument("--foreground", action="store_true", help="run in this terminal instead of the background")
    p.add_argument("--status", action="store_true", help="show the running hub and its login agent")
    p.add_argument("--stop", action="store_true", help="stop the hub")
    p.add_argument("--install", action="store_true",
                   help="keep the hub running: a macOS login agent starts it at login and after a crash")
    p.add_argument("--uninstall", action="store_true", help="remove the login agent and stop the hub")
    p.add_argument("--agent", action="store_true", help=argparse.SUPPRESS)     # what the login agent runs

    p = add("export", cmd_export, "export the report for another tool: rapport export confluence [dir]", dir_arg=False)
    p.add_argument("target", choices=["confluence"])
    p.add_argument("dir", nargs="?", help="report folder (default: current directory)")
    p.add_argument("-o", "--out", help="write the page body here (default: .rapport/confluence/export.html)")
    p.add_argument("--json", action="store_true", help="print {title, body_file, warnings, handovers} as JSON")

    p = add("confluence", cmd_confluence, "keep a report and its published Confluence page in sync: "
            "diff | check | prepare | record", dir_arg=False)
    p.add_argument("action", choices=["diff", "check", "prepare", "record"])
    p.add_argument("page", nargs="?", help="the page as getConfluencePage returns it (JSON, HTML body), saved to a file")
    p.add_argument("dir", nargs="?", help="report folder (default: current directory)")
    p.add_argument("--local", action="store_true", help="diff: report.md's changes since the last publish instead")
    p.add_argument("--detach", action="append", default=[], metavar="ID",
                   help="prepare: let this inline comment come loose (only once the user agrees)")
    p.add_argument("--force", action="store_true",
                   help="record: replace the base although the page has changes report.md lacks (or is another page)")

    p = sub.add_parser("feedback", help="list open reader feedback (agent loop); subcommands: resolve, reply, reopen, add",
                       description="List open reader feedback, or resolve/reply to/reopen/add items.")
    p.set_defaults(fn=cmd_feedback, fb_cmd="list")
    p.add_argument("-C", metavar="DIR", default=argparse.SUPPRESS, help="report folder")
    p.add_argument("--set", action="append", metavar="KEY=VALUE")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    p.add_argument("--all", action="store_true", help="include resolved items and those waiting for the reader")
    fsub = p.add_subparsers(dest="fb_cmd", metavar="ACTION")
    fl = fsub.add_parser("list", help="list items (default)")
    fl.add_argument("dir", nargs="?")
    # SUPPRESS: `feedback --json list` must keep the --json given before `list`
    fl.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    fl.add_argument("--all", action="store_true", default=argparse.SUPPRESS)
    fr = fsub.add_parser("resolve", help="mark items done: rapport feedback resolve FB-1 FB-2 --note '…' [dir]")
    fr.add_argument("ids", nargs="+", help="item ids; a trailing folder is the report folder")
    fr.add_argument("--note", default="", help="one line on what changed (shown to the reader)")
    fp = fsub.add_parser("reply", help="answer an item in its thread instead of editing: "
                                       "rapport feedback reply FB-1 '…' (three short sentences at most)")
    fp.add_argument("id", help="item id")
    fp.add_argument("text", help="the reply: direct, at most three short sentences")
    fp.add_argument("dir", nargs="?")
    fo = fsub.add_parser("reopen", help="reopen resolved items")
    fo.add_argument("ids", nargs="+", help="item ids; a trailing folder is the report folder")
    fa = fsub.add_parser("add", help="record feedback given in chat")
    fa.add_argument("comment", nargs="?", default="")
    fa.add_argument("dir", nargs="?")
    fa.add_argument("--quote", help="passage the feedback is about (exact text)")
    fa.add_argument("--block", help="block id (from .rapport/blocks.json)")
    fa.add_argument("--action", action="append", default=[], help="action id (repeatable)")
    for sp in (fl, fr, fp, fo, fa):
        sp.add_argument("-C", metavar="DIR", default=argparse.SUPPRESS, help="report folder")

    p = add("history", cmd_history, "the report's snapshots: list, show <ref>, diff [<ref> [<ref>]], restore <ref>, "
            "save -m \"…\"", dir_arg=False)
    p.add_argument("action", nargs="?", default="list", choices=["list", "show", "diff", "restore", "save"])
    p.add_argument("refs", nargs="*", metavar="REF",
                   help="vN (the resolve that made version N) or a rev from the list; a trailing folder is the report")
    p.add_argument("-n", type=int, default=20, help="(list) the newest N snapshots (default 20; 0: all)")
    p.add_argument("-m", "--message", help="(save) what this checkpoint is")
    p.add_argument("--json", action="store_true", help="(list) machine-readable output")

    add("lint", cmd_lint, "check writing rules (avoid-list, paragraph length) and build problems")
    add("brief", cmd_brief, "print the writing rules and module catalog the agent writes against")

    p = add("config", cmd_config, "inspect configuration: show, validate, defaults, paths (where config is read from)",
            dir_arg=False)
    p.add_argument("action", nargs="?", default="show", choices=["show", "validate", "defaults", "paths"])
    p.add_argument("dir", nargs="?", help="report folder (default: current directory)")
    p.add_argument("--origin", action="store_true", help="show which file set each key")
    p.add_argument("--json", action="store_true", help="(show, paths) machine-readable output")
    p.add_argument("--key", help="only keys starting with this prefix")

    p = add("modules", cmd_modules, "discover and author modules; `state <name>` reads a module's stored state",
            dir_arg=False)
    p.add_argument("action", nargs="?", default="list", choices=["list", "info", "new", "check", "diff", "state"])
    p.add_argument("name", nargs="?")
    p.add_argument("dir", nargs="?", help="report folder (default: current directory)")
    p.add_argument("--kind", choices=["block", "element", "inline", "layout", "theme", "feature"])
    p.add_argument("--scope", choices=["report", "project", "user"], default="project")
    p.add_argument("--js", action="store_true", help="(new) include a script.js")
    p.add_argument("--server", action="store_true", help="(new) a feature with a server.py: routes and state")
    p.add_argument("--extends", metavar="BASE", help="(new) a module based on BASE: it inherits what it doesn't change")
    p.add_argument("--copy", action="store_true",
                   help="(new <installed name>) copy the whole module instead of a thin override that extends it")
    p.add_argument("--json", action="store_true", help="(state) the raw JSON, not the module's description")

    p = add("gallery", cmd_gallery, "render every module's example into one servable report")
    p.add_argument("--out", default="rapport-gallery", help="output folder (default: ./rapport-gallery)")

    p = sub.add_parser("writing", help="writing rules and the writing log: add \"…\" --approved, reject \"…\", "
                                       "log (status), digest, forget")
    p.set_defaults(fn=cmd_writing)
    p.add_argument("-C", metavar="DIR", default=argparse.SUPPRESS)
    p.add_argument("action", choices=["add", "reject", "log", "digest", "forget"])
    p.add_argument("rule", nargs="?")
    p.add_argument("dir", nargs="?", help="report folder (default: current directory)")
    p.add_argument("--scope", choices=["user", "project"], default="user")
    p.add_argument("--avoid", action="store_true", help="a phrase to avoid rather than a rule")
    p.add_argument("--approved", action="store_true",
                   help="the user said yes to this exact rule and scope (required: agents propose, users decide)")
    p.add_argument("--all", action="store_true", help="digest: every entry, not only those since the last digest")
    p.add_argument("--json", action="store_true", help="digest: the entries and counts as JSON")
    p.add_argument("--done", action="store_true", help="digest: mark it done, so the next starts from here")
    p.add_argument("--report", metavar="DIR", help="forget: every entry about this report")
    p.add_argument("--before", metavar="YYYY-MM-DD", help="forget: entries from before this date")
    p.add_argument("--entry", metavar="ID", help="forget: one entry (its [e:…] id)")
    return ap


def with_default_action(argv: list[str]) -> list[str]:
    """`rapport feedback ./r` → `rapport feedback list ./r` (same for config, modules)."""
    argv, i = list(argv), 0
    while i < len(argv):
        if argv[i] == "-C":
            i += 2
            continue
        if argv[i].startswith("-"):
            i += 1
            continue
        cmd = argv[i]
        if cmd in DEFAULT_ACTIONS:
            default, actions = DEFAULT_ACTIONS[cmd]
            j = i + 1
            while j < len(argv) and argv[j].startswith("-"):     # flags may come first: --all .
                j += 2 if argv[j] in VALUE_OPTIONS else 1
            if j < len(argv) and argv[j] not in actions:
                argv.insert(j, default)
        break
    return argv


def fill_split_positionals(ap: argparse.ArgumentParser, args, extra: list[str]) -> list[str]:
    """Python 3.11's argparse gives up on optional positionals once an option splits them:
    `writing add --approved "rule"` and `config paths --json <dir>` leave the last ones over.
    Fill the command's unset ones in order, as newer Pythons do; return what's still left."""
    parser = ap
    while True:         # down to the command's own parser (`feedback add` is two levels)
        subs = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
        name = getattr(args, subs[0].dest, None) if subs else None
        if name not in (subs[0].choices if subs else {}):
            break
        parser = subs[0].choices[name]
    extra = list(extra)
    for a in parser._actions:
        if not extra:
            break
        if a.option_strings or a.nargs != "?":
            continue
        value = getattr(args, a.dest, None)
        unset = value is None or (value == a.default and a.choices is None)
        if unset and (a.choices is None or extra[0] in a.choices):
            setattr(args, a.dest, extra.pop(0))
    return extra


def main(argv=None) -> int:
    ap = build_parser()
    args, extra = ap.parse_known_args(with_default_action(sys.argv[1:] if argv is None else argv))
    if extra and getattr(args, "ids", None) and not any(x.startswith("-") for x in extra):
        args.ids += extra       # `feedback resolve FB-1 --note "…" <dir>`: argparse ends the ids at --note
        extra = []
    if extra and isinstance(getattr(args, "refs", None), list) and not any(x.startswith("-") for x in extra):
        args.refs += extra      # `history save -m "…" <dir>`: the same for refs
        extra = []
    if extra and not any(x.startswith("-") for x in extra):
        extra = fill_split_positionals(ap, args, extra)
    if extra:
        ap.error("unrecognized arguments: " + " ".join(extra))
    if not getattr(args, "fn", None):
        ap.print_help()
        return 0
    try:
        config_mod.start_cwd()          # before anything can delete it (--set paths resolve against it)
        config_mod.export_env()         # absolute, so the detached server sees the same files
        diagnostic = args.fn is cmd_config and args.action == "paths"
        lifecycle = args.fn is cmd_serve and (args.stop or args.status)     # never blocked by config
        if not (diagnostic or lifecycle):
            config_mod.user_paths()     # a RAPPORT_CONFIG that doesn't exist fails every command
        return args.fn(args) or 0
    except RapportError as e:
        print(f"rapport: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
