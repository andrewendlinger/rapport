# Where rapport keeps things

The user config folder (and how to move it), a report's review state and its history. Settings and styling are in [config.md](config.md).

## Keeping your config elsewhere

User config lives in `~/.config/rapport/` (`$XDG_CONFIG_HOME/rapport/` if that's set): `config.toml`, `learned.toml`, `rapport-modules/` and `presets/`. To keep it in a dotfiles repo or a synced folder, set one of these in your shell profile:

```sh
export RAPPORT_CONFIG_DIR=~/dotfiles/rapport        # a folder laid out like ~/.config/rapport/
export RAPPORT_CONFIG=~/dotfiles/rapport.toml       # or: the config file itself, any name
```

- **`RAPPORT_CONFIG_DIR`** replaces the whole folder and wins over `XDG_CONFIG_HOME`. A folder that doesn't exist yet just means no user config.
- **`RAPPORT_CONFIG`** names the file and wins over `RAPPORT_CONFIG_DIR`. Its siblings follow the project names, as if it were a rapport.toml: learned rules in `rapport-learned.toml`, modules in `rapport-modules/`, presets in `rapport-presets/`, all beside it. Relative paths inside it resolve against its folder. If the file doesn't exist, every command stops with an error, except `config paths`, which reports it, and `serve --stop` / `serve --status`.
- `RAPPORT_CONFIG=/dev/null` turns user config off: no user layer, learned rules, modules or presets, and `writing add --scope user` and `modules new --scope user` refuse. Pointing it at a folder is an error; that's what `RAPPORT_CONFIG_DIR` is for.
- Empty values are ignored. `~` and relative paths work; rapport makes them absolute against the current folder.
- A `RAPPORT_CONFIG` that is also a project file (`~/rapport.toml`) loads once, as the user layer.

`rapport config paths` shows what's in effect.

`rapport hub` keeps its page, a report of its own, in `$XDG_STATE_HOME/rapport/hub/` (`~/.local/state/rapport/hub/`), or in `[hub] dir`.

## Review state

A report's review state lives in `.rapport/` next to report.md:

| file | holds |
|---|---|
| `feedback.json` | reader feedback. Each item's `status` is `open` (the agent's turn), `waiting` (the agent replied in its `thread`: the reader's turn) or `resolved`; a thread the reader resolved has `"resolution": {"by": "reader"}` and no version. `pass` is the version of the agent's pass in progress (below) |
| `state.json` | report version and its notes, one per resolve or restore (its `history` list is those notes, not the [history](#history) below) |
| `blocks.json` | block index and the files the build read in the report folder, rewritten by `build` and each `serve` rebuild (`lint` and `feedback add` build without writing it) |
| `rounds.json` | the blocks as they were when each feedback round began, for the change bars |
| `modules/<name>.json` | the state of a module with a `server.py` (a sign-off, a poll); `rapport modules state <name>` reads it |
| `history/` | the report's [history](#history), a git repository |
| `server.json`, `server.log`, `feedback.lock`, `history.lock`, `modules/<name>.lock` | review server (URL, pid, local token) and locking |
| `confluence/` | Confluence sync ([confluence.md](confluence.md)): `export.html` from `export confluence`; `base.html` and `page.json`, the page as last recorded, which `diff` and `prepare` compare against; `publish.html`/`publish.json` from `prepare`, until `record`. Never committed, even with `commit_feedback`: in another checkout, `prepare` has no base and says how to make one |

**Versions.** A version is one pass of the agent applying feedback, however many items it resolves. The first `rapport feedback resolve` after anything the reader did raises the version, and the rest of the pass shares it: the reader commenting, editing or deleting a comment, answering or closing a thread, and `feedback add` and `feedback reopen` all count; the agent's own replies don't. A history restore is a version of its own and ends the pass. A store without `pass` (an older report) starts a new version at the next resolve.

The folder ignores itself: rapport keeps a `.gitignore` in it containing `*`, so `git add -A` skips it and a rebuild never dirties the tree. It's working data for one checkout: the block index churns, server.json holds a local token, and feedback is a conversation about a draft. The `.gitignore` starts with `# managed by rapport` and the build rewrites it to match the config. Replace that first line and rapport treats the file as yours and leaves it alone.

To commit feedback and version history with the report:

```toml
[report]
commit_feedback = true
```

The `.gitignore` then lets `feedback.json`, `state.json`, `rounds.json`, module state (`modules/*.json`) and itself through (so clones keep the rule and the change bars); everything else stays ignored. An outer `.gitignore` that ignores `.rapport/` still wins; `build` and `lint` say so in a note for the user, with the `git check-ignore -v` command that shows which file does it.

- `git clean -fd` skips ignored files, so it keeps `.rapport/`; `git clean -fdx` and `-fdX` delete it, unresolved feedback included. With `commit_feedback = true`, `feedback.json`, `state.json`, `rounds.json`, module state and the `.gitignore` aren't ignored: until they're committed they're untracked, and `git clean -fd` deletes them.
- Files committed before the folder ignored itself stay tracked. `build` and `lint` print a note for the user with the exact command, e.g. `git rm --cached reports/q3/.rapport/blocks.json reports/q3/.rapport/feedback.json`; it doesn't fail `lint`, since changing git state is the user's call. Once that's committed, collaborators' tracked copies are deleted on their next pull (they're recoverable from git history).

## History

Each report keeps a history of its sources: a git repository whose git dir is `.rapport/history/` and whose work tree is the report folder. Nothing named `.git` goes in the report folder, so a project repo keeps tracking `report.md` as before. Like the rest of `.rapport/`, the history belongs to one checkout and is never committed, not even with `commit_feedback`. Deleting `.rapport/` deletes it. It needs git; without it, rapport works as before and says once that it keeps no history. `[history] enabled = false` switches it off ([config.md](config.md#recipes)).

**What is tracked:** the report's sources, never the whole folder (`report.md` may sit at a project's root): `report.md`, `rapport.toml` and `rapport-learned.toml` in the folder, `assets/`, `rapport-modules/` and `rapport-presets/`, and every file in the folder the last build read (an image outside `assets/`, a data file). Not `report.html`, not `.rapport/`, not dotfiles, and no file larger than `report.max_inline_mb`. A `report.md` that is a symlink is kept as the text it leads to; a file git won't add (inside another git repository) is named in a warning. A `.rapport/` or `.rapport/history/` that leads elsewhere through a symlink gets no history, and nor does a `history/` whose config isn't one rapport wrote.

**When:** one snapshot (a commit) per event. An event with nothing new still commits, as a marker.

| kind | when |
|---|---|
| `create` | `rapport init` |
| `start` | the first snapshot of a report that had no history: the report as it was then |
| `edit` | `rapport serve` starting and `rapport build`, when the sources changed since the last snapshot; before a restore or `init --force`. Not serve's automatic rebuilds |
| `round` | a feedback round begins (the reader's first comment while none is open): what the reader reviewed |
| `resolve` | each `rapport feedback resolve`, so a pass of several resolves has a snapshot each under one version |
| `restore` | `rapport history restore`, a new version |
| `publish` | `rapport confluence record` |
| `save` | `rapport history save -m "…"` |

**Commands:**

- `rapport history [-n N] [--json]`: the snapshots, newest first: rev, date, kind, version, subject, lines changed.
- `rapport history show <ref>`: one snapshot's message and its change.
- `rapport history diff [<ref> [<ref>]]`: between two snapshots, or from one (default: the last) to the report as it is now.
- `rapport history restore <ref>`: the report's own files as they were then: `report.md`, `rapport.toml`, `assets/`, `rapport-modules/` and `rapport-presets/`, exactly (a file added under `assets/` since is removed). Other files the history holds, `rapport-learned.toml` (the approved writing rules) and files the build read elsewhere in the folder, stay as they are; it names those that differ. The restore is a new version (`state.json` notes "restored v3"), so the page's version matches its content. It rewrites nothing and loses nothing: changes since the last snapshot become an `edit` snapshot first, and the restore is a new snapshot that `restore` can undo. It never overwrites a file the history doesn't hold. It works even when the report's config doesn't load. Open feedback re-locates as after any edit.
- `rapport history save -m "<message>"`: a checkpoint.

A `<ref>` is `vN`, the newest snapshot at version N: the end of the pass that made it, or the round that followed (the report as the reader got it). Or any git rev: a hash from the list, `HEAD~2`.

**For tools (stable):** every commit's author is `rapport`, and its message ends in git trailers:

| trailer | value |
|---|---|
| `Rapport-Kind` | one of the kinds above |
| `Rapport-Version` | the report version at that point, shared by the resolves of one pass |
| `Rapport-Round` | the feedback round, when one is known (several: comma-separated) |
| `Rapport-Items` | the feedback items, comma-separated (`FB-3, FB-4`) |
| `Rapport-Restored` | `restore`: the full hash of the snapshot brought back |
| `Rapport-Page`, `Rapport-Page-Version` | `publish`: the Confluence page id and version |

A `resolve` subject is `vN · FB-3: <note>`, a `restore` one `vN: restored v3` (or `restored <short rev>`); its body has one entry per item: the id and actions, an indented `quote:`, `comment:` and the `thread:` if there is one. `rapport history --json` prints `{report, total, snapshots}`; each snapshot has `rev`, `short`, `date` (ISO 8601), `kind`, `version`, `round` (the highest, or null), `items`, `subject`, `body` (the message without subject and trailers), `added`, `removed`, `files` (the paths it changed) and `trailers`. To read the repository yourself: `git --git-dir=.rapport/history --work-tree=. log`, from the report folder.

## Writing log

With `[writing] log = true`, rapport keeps how the user corrected the agent's writing, across all reports, for `rapport writing digest` and the playbook in [writing-digest.md](writing-digest.md):

- **Where:** `writing-log/` beside the user config (`rapport-writing-log/` beside a `RAPPORT_CONFIG` file), one `YYYY-MM.jsonl` per month plus `digest.json` (when the last digest was done). The folder is readable by the user only. Without a user config (`RAPPORT_CONFIG=/dev/null`) there is no log. Inside a git work tree it must be git-ignored, or nothing is written (`rapport writing log` says so).
- **What:** per resolved or reopened feedback item, and per block edited between rounds, the block's Markdown before and after (up to 2,000 characters each), its heading path, the neighbouring blocks' text, the actions, comment and the agent's note; per round, the title, headings and length. Never a whole report. Emails, URLs and `writing.log_redact` terms are blanked as entries are written.
- **Who edited:** rapport can't see who typed. `build`, `lint` and `feedback resolve` leave a snapshot (`.rapport/writing-snapshot.json`); `rapport feedback` (and `add`, `reopen`) log what changed since then as edited by "owner?". An agent that edits and then lints or resolves isn't mistaken for the user; edits made while the agent is mid-round are missed instead.
- **Never** in report.html, a served page, an export or `commit_feedback`. `rapport writing forget --report <dir>`, `--before YYYY-MM-DD` or `--entry <id>` removes entries.

Switch it off for one project or report with `[writing] log = false` in its `rapport.toml` or front matter.
