# AI File Sorter

A safe, local Windows tool that sorts the files of a folder tree into category folders, with a review dashboard, a verified mover and a full undo journal.

> **Status:** early version (0.1.0). Try it on a copy of a folder first, not on the only copy of anything important.

## About

AI File Sorter is for people whose Downloads, Desktop or archive folders have grown into a mess and who want help sorting them without the risk of a script that silently moves or deletes the wrong thing. You choose a folder, choose which file types (and optionally which age or date range) to include, and the tool proposes where every file should go. Nothing changes on disk until you have reviewed the plan in a local web dashboard and approved it. Every move is verified, journaled and undoable, and "delete" never really deletes: it quarantines.

Classification is offline by default (rules based on file extensions). You can optionally use a local Ollama model or, as an explicit opt-in, your installed Claude Code CLI.

## Key features

- Scan a folder tree, with options for hidden files, maximum depth and exclude patterns.
- Extension filter: only the extensions you pick are scanned, proposed and ever touched (or "Sort all", after confirmation).
- Age and date filter: only files older or newer than a given age, or inside a date range (modified or created time).
- AI-assisted categories: offline rules (default), a local Ollama model, or the opt-in Claude CLI with model and effort selection.
- Dry run first: planning only creates proposals. You approve, reject and edit them in the dashboard.
- Verified copy-then-remove moves: copy to a temporary name, verify the hash, rename into place without overwriting, re-check the source, and only then remove the source.
- Undo journal for every step, plus automatic repair after a crash or power loss.
- Quarantine instead of delete. Purging quarantined files requires typing an exact confirmation phrase.
- Guard layer that blocks risky moves, including application folders, software projects, system locations, locked files, cloud placeholders and partial bundles.
- Related files (a web page and its `_files` folder, split archives, sidecars, cue/bin pairs) are moved together or not at all.
- Native Browse... folder picker on the Scan page.
- Local-only dashboard (loopback address, session cookie, CSRF protection) with a light and dark theme.

## Safety model

- **Dry run first.** Scanning and planning never change your files.
- **Explicit approval.** Only proposals you approve are executed.
- **Never overwrite.** An existing destination blocks the move.
- **Verified moves.** Hash-checked copy, then rename, then source removal.
- **Guard checks twice.** Every operation is checked at plan time and again at execution time. A blocked item is skipped, never forced.
- **No deletion.** The only code path that removes your files is "Purge" in the Quarantine tab, which needs the typed phrase, checks the file hash and only touches the quarantine folder.
- **Undo.** Every move is journaled and can be undone from History, if the file is unchanged and the original path is free.
- **AI is advisory.** The guard and your approval decide; a provider can never bypass either.
- **Local only.** The server binds to 127.0.0.1, checks the Host header and has no CORS.

## Requirements

- Windows 10 or 11. (The safety checks use Windows file APIs; not tested on other systems.)
- Python 3.11 or newer.
- Optional: [Ollama](https://ollama.com) running locally, for the `ollama` provider.
- Optional: the Claude Code CLI (`claude.exe`) installed and logged in, for the `claude_cli` provider.

## Install and quick start

```powershell
git clone https://github.com/hhalai007/ai-file-sorter.git
cd ai-file-sorter
py -3.11 -m venv .venv
.venv\Scripts\python -m pip install -e ".[dev]"
```

(Use `-e .` instead of `-e ".[dev]"` if you do not need the test tools.)

Start the dashboard with either:

```powershell
.venv\Scripts\python -m filesorter serve
```

or double-click `Start File Sorter.bat` in the project folder. Keep that window open while you use the app; close it or press Ctrl+C to stop.

The server prints an access link of the form `http://127.0.0.1:<port>/?t=<token>` and opens it in your browser (add `--no-browser` to prevent that). The token in the link is exchanged for a session cookie.

- The port is 8766 when free, otherwise a free port is chosen automatically and printed. `--port N` picks a port explicitly; `--port 0` always picks a free one.
- Only `127.0.0.1` is accepted as `--host`.
- Exit code **3**: another File Sorter instance is already running. Exit code **4**: the port you asked for with `--port` is busy.

Then open the dashboard and follow the [user manual](docs/USAGE.md).

To repair operations that were interrupted by a crash without starting the dashboard (only when no server is running):

```powershell
.venv\Scripts\python -m filesorter recover
```

## How it works

1. **Scan.** Pick a root folder, discover its extensions, choose the extensions (and optionally an age or date window), and run the scan. Protected folders are skipped and listed.
2. **Plan (dry run).** The classifier proposes a category and an action (move, quarantine, keep) for each file; exact duplicates are proposed for quarantine. The guard annotates every proposal.
3. **Review.** Edit categories and destinations, approve or reject proposals. Blocked items cannot be approved.
4. **Execute.** Approved proposals run as one batch. Moves go to `<root>\_Sorted\<category>`; quarantined files go to `<root>\_FileSorter_Quarantine\<batch id>`.
5. **Undo or restore.** Undo a batch or entry from History, or restore or purge quarantined files from the Quarantine tab.

## Configuration and data

- App data (database, `settings.json`, instance lock): `%LOCALAPPDATA%\FileSorter`. Override with the `FILESORTER_HOME` environment variable.
- Sorted files: `<root>\_Sorted\<category>` (folder name configurable; destination pattern configurable).
- Quarantine: `<root>\_FileSorter_Quarantine\<batch id>`, with a `manifest.json` per batch. Both output folders are skipped by scans.
- Settings are edited in the dashboard (Settings tab). Defaults: provider `rules`, remote AI off, Claude model `claude-haiku-5-5` with effort `low`, Ollama at `http://127.0.0.1:11434`.

See the [user manual](docs/USAGE.md) for every setting, the guard codes, recovery and troubleshooting.

## Testing and development

```powershell
.venv\Scripts\python -m pytest -q
.venv\Scripts\python -m ruff check src tests
```

The dashboard's pure JavaScript helpers are tested with Node (no dependencies). Run the files one by one:

```powershell
node tests/web/contrast.test.mjs
node tests/web/view_review_helpers.test.mjs
node tests/web/view_scan_state.test.mjs
node tests/web/view_settings_helpers.test.mjs
```

Tests only use temporary directories and never touch real folders. The test in `tests/manual` can invoke the real `claude` CLI and is opt-in only (marker `claude_live`).

### Project layout

```
ai-file-sorter/
  README.md
  docs/USAGE.md                  user manual
  pyproject.toml
  Start File Sorter.bat          Windows launcher
  src/filesorter/
    __main__.py                  CLI: serve, recover
    config.py                    settings model and atomic load/save
    models.py                    enums and frozen dataclasses (guard codes, filters)
    extfilter.py, agefilter.py   extension and age/date filters
    errors.py
    api/                         FastAPI app, security, routes (scans, proposals,
                                 batches, quarantine, settings, folder dialog), jobs
    classifier/                  providers: rules, ollama, claude_cli; registry, redaction
    db/                          SQLite schema and connection
    fsutil/                      hashing, verified copy, Windows path and probe helpers
    guard/                       guard rules, scan-root validation
    ops/                         mover, quarantine, undo, batch, recovery, instance lock
    planner/                     proposals, destinations, duplicate detection
    scanner/                     scanner, prescan, bundles, protected folders, app folders
    web/static/                  dashboard (index.html, css/, js/view-*.js)
  tests/                         unit, integration, e2e, web (Node), manual
```

## Known limitations

- Only the main data stream of a file is copied. NTFS alternate data streams (including `Zone.Identifier`, the downloaded-from-internet mark) are not preserved when a file moves. Encrypted (EFS) files are copied as plain data, hard links are split, and creation time and explicit ACLs are not kept.
- The ARCHIVE attribute: NTFS sets it again on the renamed file, so a cleared ARCHIVE bit comes back. Backup tools may treat moved files as changed.
- Undoing a batch that contains a bundle whose members cannot all be returned (for example an original path is occupied) can leave that bundle split between the old and new folders. Bundle undo is not all-or-nothing.
- Bundle and sidecar matching is based on the last file suffix.
- Application-folder detection looks only at file names in one folder. An app whose top folder holds only a launcher `.exe` (its DLLs live in a subfolder) is not detected at the top level; its loose top-level files can still be sorted. Do not point the tool at such a folder.
- Created time is reset when a file is copied or sorted, so filtering by Created is unreliable; use Modified. On FAT drives, timestamps are stored in local time, so files within about an hour of a cut-off can flip across a daylight saving change.
- The age/date cut-off is fixed when the scan is created; running an old plan later still uses its original cut-off. Rescan for a fresh window.
- Changing the sorted or quarantine folder name while quarantined or undoable items exist can confuse restore and scans. Restore or undo first.
- The `--max-turns` option is not offered by some versions of the `claude` CLI, so the "max turns" setting may have no effect. Tools are disabled, so a run is effectively one turn; `--max-budget-usd` is the cost cap where supported.
- The launch token in the URL is reusable while the server runs and stays in browser history.
- Windows only; not tested on other systems.

## License

No license has been chosen yet.
