# AI File Sorter user manual

This manual walks through the dashboard step by step. For an overview and installation, see the [README](../README.md).

Contents: [Starting and stopping](#1-starting-and-stopping) | [The five tabs](#2-the-five-tabs) | [Scan](#3-scan-tab) | [Review](#4-review-tab) | [Quarantine](#5-quarantine-tab) | [History](#6-history-tab) | [Settings](#7-settings-tab) | [Recovery](#8-recovery-after-a-crash) | [Troubleshooting](#9-troubleshooting-faq) | [Glossary](#10-glossary)

Golden rules: nothing moves until you approve it and press **Execute approved...**; nothing is ever deleted except by an explicit, typed **Purge** of quarantined files; and every move can be undone from History. Try the tool on a copy of a folder first.

---

## 1. Starting and stopping

### Start

1. Open a terminal in the project folder and run `.venv\Scripts\python -m filesorter serve`, or double-click `Start File Sorter.bat`.
2. The window prints `AI File Sorter dashboard: http://127.0.0.1:<port>/?t=<token>` and your browser opens that link. If it does not, copy the link into a browser on the same computer.
3. Keep the window open while you work.

Options of `serve`:

| Option | Meaning |
|---|---|
| `--port N` | Use port N. If N is busy the program exits with code 4. |
| `--port 0` | Pick a free port automatically. |
| (no `--port`) | Use 8766 if free, otherwise a free port (the message `Port 8766 is in use by another program; using port N instead.` is printed). |
| `--no-browser` | Do not open the browser; just print the link. |
| `--host` | Only `127.0.0.1` is accepted. |

The link contains an access token that is exchanged for a session cookie. The token stays valid while the server runs, so treat the link as private.

### Exit codes

| Code | Meaning |
|---|---|
| 0 | Normal stop. |
| 3 | Another File Sorter instance is already running (they share one data folder and one lock). |
| 4 | The port requested with `--port` is already in use. |
| 2 | Bad command line usage. |

### Stop

Close the window or press Ctrl+C. Work that was already finished stays finished; an operation interrupted by a crash is repaired the next time the app starts (see [Recovery](#8-recovery-after-a-crash)).

---

## 2. The five tabs

| Tab | What it is for |
|---|---|
| **Scan** | Choose a folder and filters, scan it, then create a plan (dry run). |
| **Review** | Look at the proposals, edit, approve or reject them, and execute the approved ones. |
| **Quarantine** | Restore quarantined files, or purge them permanently. |
| **History** | Batches and the journal of every action; undo; entries that need attention. |
| **Settings** | Categories, folder names, AI provider, safety checks. |

The button at the top right switches the theme (system, light or dark).

---

## 3. Scan tab

The page is a sequence of panels: Folder, Extensions to sort, Age and date (optional), Scan, Classification, Past scans. A stepper at the top (Folder, Extensions, Scan, Classify and plan) shows where you are.

### 3.1 Choose the folder

1. Click **Browse...** to open the normal Windows folder window (it opens on the computer running the app; if you do not see it, check the taskbar). Or type a full path such as `C:\Users\you\Downloads\ToSort` into **Root folder**.
2. Click **Validate** (Browse does this for you). The folder is checked and a message tells you whether it is acceptable.
3. Optional: open **Options**:

| Option | Meaning |
|---|---|
| **Include hidden files** | On by default. Off skips hidden files. (The Settings tab can also block hidden files at the guard level.) |
| **Max depth** | Empty means unlimited. `0` means only the files directly in the root. The server accepts 0 to 64. |
| **Exclude globs** | Patterns separated by commas or new lines, for example `*.tmp, build`. Matching entries are skipped. |

Scan roots that are refused: an empty or relative path, a path that does not exist or is not a folder, network (UNC) paths, symlinks or junctions, drive roots (`C:\`), the Windows folder, Program Files, ProgramData, the Users folder and user profile folders themselves (choose a subfolder), AppData (a Temp folder is allowed), the app's own data folder, and the sorted and quarantine output folders.

### 3.2 Discover extensions and choose them

1. Click **Discover extensions**. A quick count runs over the folder and fills the table.
2. The table lists each extension with **Files** (count), **Total size** and a tick box under **Sort**. Use the filter box, **Select all** and **Select none** (they act on the rows currently shown) and the column headings to sort. A file without an extension appears as `(no extension)`.
3. Tick the extensions you want. Only files with ticked extensions are scanned, proposed and ever touched. The guard re-checks this at execution time.
4. To add an extension that was not found, type it (for example `.pdf`) in **Add an extension manually** and click **Add extension**. Use a single extension with no inner dots.
5. To include everything, switch on **Sort all extensions (asks for confirmation)** and confirm with **Sort all**. You still review every proposal before anything moves.

Settings can preselect extensions (Settings > Extensions > Default extensions to sort). If the count was capped (by the "Extension discovery file cap" setting, default 200000) the page says the list may be incomplete.

### 3.3 Age and date filter (optional)

Off by default. Switch on **Only sort or quarantine files by age or date** to reveal the panel. When on, only files whose date falls inside the window are sorted or quarantined. Every other file is left completely untouched: it is not stored as a candidate, not proposed, not moved. The age filter combines with the extension filter by AND. It never affects undo, restore or purge.

| Control | Meaning |
|---|---|
| **Which date to use** | **Modified (last changed)** is the default and recommended. **Created** is unreliable because copying or sorting a file resets it; it is disabled where the system does not expose a creation time. |
| **Older than** | `No 'older than' rule`, or a preset (30 days, 90 days, 6 months, 1 year, 2 years), or `Older than (custom)...` with a whole number and a unit (days, weeks, months, years). |
| **Also only files newer than** | Tick it, then enter a number and a unit. |
| **From date (included)** / **To date (included)** | Calendar dates. From starts at 00:00 that day, To includes the whole day. Allowed range: 1980-01-01 to 2099-12-31. |

Limits for custom amounts: whole numbers of at least 1, at most 18250 days, 2600 weeks, 600 months or 50 years.

How it is calculated:

- Days and weeks are exact elapsed time. Months and years are calendar steps; a day that does not exist is clamped (31 March minus 1 month is the end of February).
- Dates are read in the time zone of the computer running File Sorter. If your browser is in another zone the page shows a warning.
- Several conditions are intersected. A combination that can match nothing (for example older than 2 years and newer than 1 year, a From date after the To date, or a date in the future) is flagged on the page and **Start scan** stays disabled.
- "Older than N" is strict: a file exactly N old is not older. "Newer than N" includes a file exactly N old.
- Files with a missing, zero, negative or future timestamp never match.
- The exact cut-off is fixed when the scan starts and stored with the scan. Later planning, approval and execution use the stored values, never the current clock. Rescan to get a fresh window.
- At execution time the guard re-checks the file's live timestamp (`AGE_OUT_OF_RANGE`); a file modified after the scan is refused.
- A bundle is never split: if only some members match, the matching ones are shown as blocked (`BUNDLE_PARTIAL_AGE`) and nothing in the bundle moves.
- Duplicates are only detected among files that match the filter.

A live plain-language summary under the controls says exactly what will be selected, for example "Only files last modified before 28 Nov 2025 will be sorted or quarantined."

**Age buckets.** After Discover, the panel shows approximate counts per age group (from the quick count), and how many files each preset would capture:

| Age group | Meaning |
|---|---|
| Unknown date | No usable timestamp. Never matched by an age filter. |
| Under 30 days | Newer than 30 days. |
| 30 to 90 days | |
| 90 days to 6 months | |
| 6 months to 1 year | |
| 1 to 2 years | |
| Over 2 years | |

**Worked examples** (in all of them tick the extension in the table first; today is 28 Nov 2026):

1. *Only PDFs older than 1 year.* Tick `.pdf`. Switch on the age filter, keep **Modified**, choose **Older than 1 year**. Files last modified before 28 Nov 2025 are included.
2. *Only files from January to March 2024.* Switch on the age filter, set **From date** to 2024-01-01 and **To date** to 2024-03-31, leave **Older than** on `No 'older than' rule`. Both dates are inclusive, so 31 March counts fully.
3. *Files between 6 months and 2 years old.* Choose **Older than 6 months** and tick **Also only files newer than** `2` `years`.
4. *Everything from the last 90 days.* Leave **Older than** unset, tick **Also only files newer than**, enter `90` `days`. (Useful to quarantine-review only recent downloads.)
5. *Files not touched since the start of 2023.* Set **To date** to 2022-12-31 only.

### 3.4 Start the scan

1. Click **Start scan** (enabled when a root is set, at least one extension is ticked or Sort all is confirmed, and any age filter is valid). **Cancel** stops a running scan.
2. When it completes you see tiles with the number of files and, if any, **Skipped as protected**. The scan appears under **Past scans**, where you can **Select** an older one to continue with it.

**Skipped as protected.** Some folders are never scanned into, sorted or used as destinations: system and program locations, `.git`, `node_modules`, Python virtual environments, software projects (folders with `package.json`, `pyproject.toml`, `.git` and similar markers), application folders, and names you add in Settings. After Discover or a scan, the collapsible list **Skipped as protected (N)** shows each folder with the reason (and "and N more" beyond the first entries). Nothing inside a protected folder can be sorted.

If the root folder itself is protected, a banner replaces the extension table: "This whole folder was skipped because it ... Nothing in it can be sorted." If it looks like an application or project folder and it is not, move the loose files into their own subfolder and run **Discover extensions** again. Do not point the tool at an installed program's folder.

How application folders are recognised: a folder directly containing at least one `.exe` and one `.dll` is a candidate. It is protected if there is strong evidence (an `.exe` with a same-name companion such as `App.dll` or `App.exe.config`, an uninstaller, .NET metadata such as `*.deps.json`, an Electron or Chromium runtime, `qt.conf`), or if program files are the majority, or if the folder is small (8 files or fewer). A Downloads folder with many installers and a stray DLL is not treated as an application. Known gap: an application whose top folder holds only a launcher `.exe` (its DLLs live in `bin\`) is not recognised at the top level.

### 3.5 Classification and plan (dry run)

In the **Classification** panel choose a **Provider**:

| Provider | What it does |
|---|---|
| `rules` | Default. Offline; maps file extensions to categories (Documents, PDFs, Spreadsheets, Presentations, Images, Videos, Audio, Archives, Code, Installers, Fonts, Ebooks, Other). Never proposes quarantine itself. |
| `ollama` | A local Ollama server (default `http://127.0.0.1:11434`, loopback only) with the model named in Settings. Local only. |
| `claude_cli (remote)` | Runs your installed `claude` CLI. Disabled in the list until you enable remote AI in Settings ("Remote AI is not enabled. Enable it in Settings."). |

For `claude_cli` also choose a **Model** (`claude-opus-5-5`, `claude-sonnet-5-5`, `claude-haiku-5-5` or **Custom...** with your own id) and **Effort** (low, medium, high, xhigh, max). The defaults come from Settings (`claude-haiku-5-5`, `low`).

**What is sent to Claude.** The page shows a "Remote service: Claude CLI" notice. For each file only: file name, extension, a coarse size bucket (for example `<1MB`), MIME type and the name of the parent folder, plus the category list. Never sent: file contents and full paths (the root folder is not sent either). A short text excerpt is sent only if both "Send text excerpts to the local provider" and "Allow excerpts to remote AI" are on (both off by default). The payload goes through stdin; the CLI runs without a shell, with tools disabled and without `FILESORTER_*` environment variables. The file names reach Anthropic through your Claude account and use your login and quota. If the CLI is unavailable or a batch fails, the affected files fall back to the offline rules and are marked **rules fallback** in Review.

Click **Plan (dry run)**. A progress bar shows the work. When finished you see **Plan complete.** with tiles (Provider used, Proposals, Rules fallback), any warnings, and a **Go to Review** link. Planning only creates proposals; nothing on disk changes. Exact duplicates (byte-identical files) are proposed for quarantine in a category named `Duplicates`, keeping the oldest copy.

---

## 4. Review tab

Title: "Review proposals". Pick the scan in the **Scan** drop-down (the one you just planned is preselected). A **Filter** line shows the extension filter, the age/date summary, how many files were left out by age, how many were skipped as protected, and the scan date.

### 4.1 Filters

| Filter | Values |
|---|---|
| **Decision** | All, Pending (default), Approved, Rejected, Executed, Failed, Stale |
| **Guard** | All, OK, Warning, Blocked |
| **Action** | All, Move, Quarantine, Keep |
| **Search** | File name or path |
| **More filters** | **Category**, **Per page** (25, 50, 100, 200) |

Click **Apply** to apply the search and category. If nothing matches, **Clear filters** resets them.

### 4.2 The proposals table

| Column | Meaning |
|---|---|
| (tick box) | Select for bulk actions. Blocked rows cannot be selected. |
| **File** | Name, relative path, dates (modified; created too if the scan filters by created), the reason given by the classifier, and a **rules fallback** badge when the offline rules were used instead of the chosen provider. |
| **Action** | `move`, `quarantine` or `keep` (editable). |
| **Category** | Target category (editable). |
| **Destination** | Destination path relative to the root (editable; not for `keep`). |
| **Conf.** | Classifier confidence in percent. |
| **Guard** | One badge per guard finding (the code is shown; hover or focus for the explanation). Blocking findings are red, warnings amber. |
| **Status** | pending, approved, rejected, executed, failed or stale. |
| (last) | **Approve**, **Reject**, or "cannot approve" for blocked rows. |

### 4.3 Editing

1. Change **Action**, **Category** or **Destination** in the row.
2. Click **Save edit**. The guard is re-run on the edited proposal; read the badges before approving.
3. A destination may not change the file extension (`EXTENSION_CHANGED`).

### 4.4 Bundles

Related files (a web page and its `_files` folder, split archives such as `.part1`/`.part2`, sidecar files, cue/bin pairs, shapefile parts, application and project folders) are grouped under a header "Bundle of N files - moves together or not at all". You approve or reject the whole bundle with **Approve bundle** and **Reject bundle**. The action, category and destination of a single member cannot be edited. If any member is blocked, the bundle cannot be approved. Undoing a batch that contains a bundle whose members cannot all be returned can leave it split (see the README limitations).

### 4.5 Approve and reject

- One row: **Approve** or **Reject**.
- Several rows: tick them, then **Approve selected** or **Reject selected** (counted on the current page).
- Everything matching the current filters, across pages: **Approve all filtered (N)** or **Reject all filtered**. A confirmation dialog appears. Blocked proposals are always skipped; the message reports how many were updated, blocked-skipped and otherwise skipped.

### 4.6 Execute approved...

1. Click **Execute approved...** in the Execute panel at the bottom.
2. A dialog "Files on disk will be changed." shows tiles for Move, Quarantine and Keep counts. Check them.
3. Click **Execute batch**. Each action is verified, journaled and re-checked by the guard right before it runs; items that fail are skipped and reported ("committed", "failed", "skipped", "rolled_back" counts).
4. The result names the batch number. See History for the journal.

Moved files go to `<root>\_Sorted\<category>`; quarantined files go to `<root>\_FileSorter_Quarantine\<batch id>`.

### 4.7 Guard codes

Every code the guard can raise. Blocking findings stop the item; warnings do not (but you should read them). The guard runs at plan time (so you see badges in Review) and again at execution time (so something that changed in between is still caught).

| Code | Severity | Meaning | What to do |
|---|---|---|---|
| `OUTSIDE_ROOT` | block | The source or destination is outside the scanned root folder. | Nothing; this is never allowed. Check the destination path you typed. |
| `REPARSE_POINT` | block | The file or one of its folders is a symlink or junction. Links are never followed. | Move such files manually, or exclude the folder with an exclude glob. |
| `LOCKED` | block | The file is open in another program, or an Office lock file (`~$name`) exists next to it. | Close the program, then rescan and plan again. |
| `SYSTEM_FILE` | block (warn for hidden) | The file has the Windows SYSTEM attribute, or attributes cannot be read. A hidden file is a warning, or blocked if "Block hidden files" is on. | Leave system files alone. For hidden files, change the setting if you want them blocked. |
| `PROTECTED_LOCATION` | block | The source is in a protected folder (project, `.git`, `node_modules`, program files, application folder, your extra protected names). | Leave it, or move the loose files out of that folder first. |
| `CLOUD_PLACEHOLDER` | block | The file is an online-only cloud placeholder; moving it would trigger a download. | Make it available offline in your cloud app first, or leave it. |
| `DEST_EXISTS` | block | Something already exists at the destination. Nothing is ever overwritten. | Edit the destination or category to a free name. |
| `DISK_SPACE` | block | Not enough free disk space for a verified copy. | Free up space on the destination drive. |
| `PATH_TOO_LONG` | block | The destination path is longer than the limit (default 259 characters). | Shorten the destination, or raise "Maximum path length" and enable "Allow long paths" in Settings if your system supports it. |
| `ILLEGAL_NAME` | block | The destination contains characters or a reserved name that Windows does not allow. | Rename the category or destination. |
| `BUNDLE_BREAK` | block | The file belongs to a bundle but not all members are included, or a member is missing or its destination exists. | Include the whole bundle or leave it. |
| `CHANGED_SINCE_SCAN` | block | The size or modification time changed after the scan. | Rescan and plan again. |
| `RECENTLY_MODIFIED` | warn (block if "Block recently modified files" is on) | The file was modified within the "recently modified window" (default 10 minutes) and may still be in use. | Wait, or rescan later. |
| `SAME_PATH` | block | The destination is the same as the current location. | Nothing to do; choose `keep`, or edit the destination. |
| `DEST_PROTECTED` | block | The destination is inside a protected location or the quarantine folder. | Pick a different destination. |
| `READ_ONLY` | warn | The file is read-only. The attribute is kept when it moves. | Informational. |
| `EXTENSION_NOT_SELECTED` | block | The file's extension was not selected in the scan, so it must not be touched. | Rescan with the extension ticked if you want it. |
| `BUNDLE_PARTIAL_SELECTION` | block | The file is part of a bundle where some members have extensions you did not select. A bundle is never split. | Select all extensions of the bundle, or leave it. |
| `EXTENSION_CHANGED` | block | The edited destination has a different extension than the source. | Keep the original extension. |
| `AGE_OUT_OF_RANGE` | block | The file's date is outside the scan's age/date filter, or cannot be read. A file modified after the scan can trigger this. | Rescan with a new window if intended. |
| `BUNDLE_PARTIAL_AGE` | block | Some members of the bundle are outside the age/date filter, so the bundle is kept together and not moved. | Widen the age window or leave it. |

---

## 5. Quarantine tab

Quarantine is the tool's replacement for deletion. A quarantined file is moved into `<root>\_FileSorter_Quarantine\<batch id>` (with a `manifest.json`) and keeps a recorded hash.

- **Show**: Active (default), Restored or Purged. **Refresh** reloads.
- Columns: Original path, Quarantine path, Size, Hash (SHA-256, first characters), Quarantined (time), State.

### Restore

1. Tick items in the Active view (or the header box for all).
2. Click **Restore selected (N)**. Files return to their original paths if those are free and the file is unchanged.

### Purge (permanent deletion)

1. Tick items, click **Purge selected... (N)**.
2. A red dialog "Permanently delete N files?" warns that files are not sent to the Recycle Bin and cannot be restored.
3. Type the exact phrase shown, for example `PURGE 3 FILES` (case-sensitive, the number is the count of selected files) into **Confirmation phrase**.
4. **Purge permanently** becomes enabled only when the phrase matches. Click it.

Purge checks the file hash and only touches the quarantine folder. It is the only action in the tool that removes files.

---

## 6. History tab

"Every action is journaled and can be undone."

- **Batches** lists each batch as "Batch #N", its kind (execute, undo, purge, restore), a status (completed, partial, failed, running), creation and finish times. Expand a batch to see its journal and the scan's filter summary.
- Journal columns: #, Op (move, quarantine, restore, undo_move, purge, mkdir, rmdir), From, To, Size, State (committed, failed, rolled_back, undone, pending), Error, Reversible, Action.
- **Undo batch**: on completed or partial execute batches. A confirmation says every reversible committed entry will be moved back; entries modified since, or whose original path is occupied, are skipped and reported.
- **Undo** (per row): undoes a single committed, reversible move or quarantine entry.
- **Needs attention** (top of the page): entries that could not be repaired safely, for example because the file on disk no longer matches the recorded hash. Nothing was deleted; check those files by hand. "Nothing needs attention." is the normal state.

---

## 7. Settings tab

"Changes apply to new scans and plans." Edit the values, then **Save settings**; **Discard changes** reverts. A sidebar jumps between sections. Invalid values are highlighted and not saved.

### Folders and destinations

| Setting | Default | Notes |
|---|---|---|
| Categories (taxonomy) | Documents, PDFs, Spreadsheets, Presentations, Images, Videos, Audio, Archives, Code, Installers, Fonts, Ebooks, Other | One per line. Must include `Other`; names must be plain folder names. |
| Destination pattern | `{category}` | Must contain `{category}`; `{ext}` is optional; use `/` separators; relative only. |
| Sorted folder name | `_Sorted` | Created inside the root. |
| Quarantine folder name | `_FileSorter_Quarantine` | Created inside the root. |

Do not rename the two folders while quarantined or undoable items exist.

### Extensions

| Setting | Default | Notes |
|---|---|---|
| Default extensions to sort | empty | Preselected on the Scan page. |
| Extension discovery file cap | 200000 | Maximum files counted by Discover. |

### Classification

| Setting | Default | Notes |
|---|---|---|
| Provider | `rules` | `rules`, `ollama`, `claude_cli` (needs remote AI enabled). |
| Ollama URL | `http://127.0.0.1:11434` | Must be a loopback address. |
| Ollama model | `llama3.2` | |
| Send text excerpts to the local provider | off | Reads the first bytes of text-like files into the request. |
| Excerpt size in bytes | 512 | 0 to 4096. |
| Minimum confidence to suggest quarantine | 0.9 | 0 to 1; AI quarantine suggestions below this are dropped. |

### Claude CLI (remote AI)

Enabling needs confirmation ("I understand, enable"). The detail fields appear after enabling.

| Setting | Default | Notes |
|---|---|---|
| Enable remote AI | off | Required for the `claude_cli` provider. Turning it off while `claude_cli` is selected switches to `rules`. |
| Model | `claude-haiku-5-5` | Preset or custom id. |
| Effort | `low` | low, medium, high, xhigh, max. |
| Timeout per call (seconds) | 120 | 10 to 600. |
| Batch size | 25 | 1 to 100 files per call. |
| Stop using Claude after this many failed batches | 3 | The rest of the plan falls back to rules. |
| Max turns | 1 | 1 to 10. May have no effect (not offered by some CLI versions). |
| Max budget per call in USD | empty (none) | Must be above 0 if set. |
| Path to claude.exe | empty (auto-detect) | Absolute path to `claude.exe`. |
| Allow excerpts to remote AI | off | Separate opt-in, confirmation required. |
| **Check CLI** button | | Reports whether the CLI is available and any missing flags. |

### Safety checks

| Setting | Default | Notes |
|---|---|---|
| Recently modified window (minutes) | 10 | 0 turns the check off. |
| Block recently modified files | off | Off means warn only. |
| Block hidden files | off | Off means warn only. |
| Maximum path length | 259 | 100 to 32000. |
| Allow long paths | off | |
| Extra protected names | empty | Folder names (one per line) that are treated as protected. |

Settings are stored in `settings.json` in the app data folder.

---

## 8. Recovery after a crash

Every operation is journaled step by step (planned, copying, copied, verified, committed). If the app or computer stops in the middle of an operation, the next start of `serve` repairs the interrupted entries automatically, rolling back temporary copies or completing safe steps. Entries that cannot be repaired safely appear under **Needs attention** in History; nothing is deleted in that case.

You can also run the repair without the dashboard:

```powershell
.venv\Scripts\python -m filesorter recover
```

It prints a summary and exits. Run it only when no File Sorter server is running; it needs the same instance lock and exits with code 3 if another instance is active.

---

## 9. Troubleshooting FAQ

**Discover shows 0 files, or "This whole folder was skipped ... application folder".**
The root looks like a program, project or other protected folder (see "Skipped as protected"). Choose a different folder, or move the loose files into their own subfolder. If you did tick extensions but nothing appears, check the extension filter, "Include hidden files", "Max depth" and exclude globs.

**The port is busy.**
Without `--port` the app picks a free port by itself and prints it. With `--port N` and a busy port the program exits with code 4: omit `--port` or choose another.

**"Another File Sorter is already running" (exit code 3).**
Only one instance may use the data folder. Use the existing window, or close it first. If a previous run crashed, the lock is released when the process ends; just start again.

**The folder window did not appear after Browse....**
It may be behind other windows (check the taskbar). Only one window can be open at a time. If the folder window is unavailable on your system, or was left open too long (10 minutes), type the path instead.

**The Claude CLI is unavailable, or the plan used "rules fallback".**
Check that remote AI is enabled in Settings, `claude.exe` is installed and logged in, and use **Check CLI** in Settings. The app refuses `.cmd`/`.bat` shims, and falls back to offline rules if the CLI cannot disable tools or a batch fails or times out. Raise the timeout or lower the batch size if calls are slow.

**A file is blocked. Why?**
Hover over or focus the red badge in the Guard column and look up its code in the [guard code table](#47-guard-codes).

**Undo was refused or skipped an entry.**
Undo only restores a file if its content is unchanged since the move and the original path is free. If the file was edited, or something now exists at the original path, the entry is skipped and reported. Move or rename the blocker, or restore manually.

**Planning seems slow.**
Remote providers send files in batches and each call has a timeout (default 120 s). Exact duplicate detection hashes candidate files, which takes time on big files. The progress bar shows done and total. Use `rules` for a fast first pass.

**The scan root was refused.**
See the list of refused roots in [3.1](#31-choose-the-folder). Choose a subfolder of your profile such as `C:\Users\you\Downloads\ToSort` rather than the profile or Downloads folder's parents.

**Settings would not save, with a message about folder names.**
You changed the sorted or quarantine folder name while items from the old name still exist. Discard, or restore/undo first.

**Proposals say "stale" or `CHANGED_SINCE_SCAN`.**
The files changed after the scan. Rescan and plan again.

---

## 10. Glossary

| Term | Meaning |
|---|---|
| **Root** | The folder you scan. Everything the tool does stays inside it. |
| **Dry run** | Planning only: proposals are created, no file is touched. |
| **Proposal** | A suggested action (move, quarantine, keep) for one file, with category, destination and guard result. |
| **Guard** | The safety layer that checks every operation at plan time and again at execution time and blocks unsafe ones. |
| **Bundle** | A set of related files or a protected unit that moves together or not at all. |
| **Quarantine** | A folder inside the root that holds files taken out of the way. Files can be restored until purged. |
| **Purge** | Permanent removal of quarantined files, after typing the confirmation phrase. |
| **Batch** | One execution of the approved proposals of a scan. |
| **Journal** | The record of every step of every operation, used for undo and crash recovery. |
| **Reference time** | The moment the scan was created. Age and date cut-offs are measured from it and never change afterwards. |
| **Provider** | The classifier: `rules` (offline), `ollama` (local) or `claude_cli` (remote, opt-in). |
