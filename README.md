# Hash-Helper

**General-Purpose File Integrity Manager**

Hash-Helper is a Windows desktop application for registering ordinary files, establishing trusted SHA-256 integrity baselines, and verifying files against those baselines.

It supports general file-integrity management, with particular emphasis on audio files and personal music libraries.

## Project Status

Early development. A UI redesign phase has begun (its first step, a fast and sortable Registered files list, is described below). Slices 1 to 11 are implemented: files can be discovered in a folder, registered one at a time or as a reviewed batch (with or without baselines), given a baseline later, listed, and verified, and verified one at a time or several at a time, with every verification attempt recorded in a permanent, insert-only verification history.

**Implemented:**

- Select one file with the native file dialog and review its name, location, size, and modification time. Nothing is hashed or stored at this point.
- **Calculate SHA-256** (informational only): standard-library `hashlib`, read in chunks, with progress and cancel. The digest can be copied to the clipboard. Nothing is registered or stored.
- **Discover Folder…** (the *Folder discovery* tab): choose a folder and Hash-Helper lists the ordinary files under it, recursively, in a reviewable preview table (file name, full path, size, outcome, accessibility details, and whether the file is already registered). Every extension is included, and so are files without one. Discovery runs in the background with a cancel button and shows its progress, and a cancelled scan is clearly labelled incomplete.
  - **Discovery is observational.** It only lists files: it never opens or reads a file, never calculates a hash, never writes anything (to the files, the folders, or the database), and never registers anything or creates a baseline.
  - **Links are never followed.** Symbolic links, junctions, and every other reparse point (found from the Windows file attributes, not only the symlink flag) are listed as skipped, so the scan cannot leave the selected folder or loop. A selected folder that is itself a link or junction is refused. Reparse-point *files*, such as cloud-storage placeholders, are skipped too, because they cannot be told apart from redirections safely; they are listed with the reason, and can still be registered with **Select File…**.
  - **Problems are reported, not fatal.** An inaccessible folder or file, an entry that vanishes during the scan, or an unexpected filesystem error is listed with its reason, and the scan carries on with everything else. Hidden files are left out by default (the summary says how many), and **Include hidden files** adds them on the next scan.
  - **Registration is always explicitly authorized.** Select one discovered file and use **Register This File with Baseline…** or **Register This File Without Baseline…** (the existing single-file workflows, with their own prompts), or register several files at once as described next. Nothing is ever registered automatically, and selecting files (including **Select All**) registers nothing.
- **Reviewed batch registration**: in the discovery preview, select several files (Ctrl/Shift-click, or **Select All**, which selects only eligible files; **Clear Selection** empties it). The window shows how many files are selected, how many of those are eligible, and how many are eligible in the whole list. Skipped entries and files that are already registered are never eligible. Then choose **Register Selected with Baselines…** or **Register Selected Without Baselines…**.
  - **One explicit authorization per batch.** A confirmation states how many files will be registered, the mode, and the safety rules, and **Cancel is the default** (so Escape or closing the dialog cancels). With baselines, it explains that each file will be read in full to calculate its SHA-256. Without baselines, it explains that file contents will not be read and no trusted baselines will be created.
  - **Every file is handled on its own.** Before each file, eligibility is checked again (it may have been registered, moved, or deleted since the scan). With baselines, the file is hashed by the same hashing code as everywhere else (including its detection of a file changing while it is read), and its record and baseline are then saved in one atomic transaction. Without baselines, nothing is read and only the record is saved, again atomically. A failure never creates a partial record, never undoes files that were already saved, and never stops the other files. Existing registrations and baselines are never changed or replaced.
  - **A result for every file**, shown in the **Batch result** column: *Registered with baseline*, *Registered without baseline*, *Already registered*, *Not an ordinary file*, *Missing*, *Inaccessible*, *Changed during hashing*, *Hashing failed*, *Registration/storage failed*, *Cancelled*, or *Not processed*. An unrecognized error is reported as a failure, never as a success. The Registration column updates for every file that was registered, and a summary gives the counts of registered, skipped, failed, and not-processed files.
  - **Progress and cancellation.** The window stays responsive and shows files completed out of the total, the file being processed, and the running counts of registered, skipped, and failed files. **Cancel** stops new files from starting. The file being read stops at its next read boundary (a read of at most 1 MiB cannot be interrupted) and is **not** registered; a cancel that arrives before a file's hashing starts means the file is not even opened. The exact rule: once a file's hash is complete, cancellation is checked one last time immediately before its database transaction begins. If you cancelled before that check, nothing is saved for the file and it is reported as *Cancelled*. If the check passed, the transaction finishes and the file is reported as registered: a committed registration is never undone and never reported as cancelled. Files already registered stay registered, and the rest are left untouched and shown as *Not processed*.
  - **Closing the window during a batch** cancels it the same way: nothing further is saved or started, a file in the middle of being read stops at its next read boundary (so closing waits at most for one read of up to 1 MiB), and the hashing thread is stopped and waited for before the window goes away. Registrations that were already committed stay committed, no partial record or baseline is left, and the interrupted file is not registered.
  - **Reports always follow the database, and nothing unexpected can stall a batch.** An unforeseen error while processing a file never leaves a partial record (the file's transaction rolls back) and is reported for that file as a registration failure; the batch carries on, so it can always finish and be cancelled. If an error happens *after* a file's registration has already been committed, the file is still reported as registered (with a note about the error), never as failed or cancelled: Hash-Helper checks what is actually stored, never retries, and never undoes a committed registration. If it cannot check, the report says plainly that it could not confirm whether the file was saved.
- **Register and Create Baseline…**: after an explicit authorization prompt (which defaults to Cancel), the file is hashed and recorded together with its initial SHA-256 baseline in a single atomic database transaction. Afterwards the file's status is shown as **UNVERIFIED**: a baseline exists, but the file has not yet been verified against it.
- **Register Without Baseline…**: an intentional registration mode. After its own authorization prompt (default Cancel), the file is recorded **without reading or hashing its contents** and without any baseline. It appears in the list as **UNVERIFIED**, and Hash-Helper explains that meaningful integrity verification requires an explicitly authorized trusted baseline. Verifying such a file (from the top button or the list) is refused with that explanation, and verification never creates a baseline.
- A file that is already registered is never re-registered, and its baseline is never replaced. If a file was registered without a baseline, registering it again (either way) is refused; use **Create Baseline…** instead. A failed, cancelled, or interrupted registration records nothing.
- **Create Baseline…** (in the registered-files list): the way to give a registration that has no baseline its initial trusted baseline. It is enabled only when the selected registration has none. After an authorization prompt (default Cancel) that explains the file will be read to calculate its SHA-256, the file is hashed with the same hashing code (including its error handling and detection of a file changing while it is read), and **only after a successful hash** the baseline is added to the existing registration in one transaction. The registration's identity and record are kept, and the file can be verified normally afterwards. A missing, unreadable, changing, or cancelled attempt records nothing. An existing baseline is never replaced, updated, or deleted (baselines are append-only), a duplicate attempt is rejected, and a baseline can only be created for a file that is already registered, using that file's own path.
- **Verify Against Baseline**: for a file that is registered and has a trusted baseline, the file is hashed and compared with the stored baseline, and the result is shown with both hashes and an explanation:
  - **MATCH**: the current SHA-256 equals the baseline.
  - **CHANGED**: it differs. The original baseline is kept; a difference alone does not show corruption or tampering.
  - **MISSING**: the file is confirmed absent from its registered location (its drive or share is reachable). **INACCESSIBLE**: it could not be read: access denied, locked by another program, an unreachable drive or network share, a path that is too long, or another read error. In both cases the record and baseline are kept.
  - A file that is not registered, or has no baseline, cannot be verified and is not hashed. A file that changes while being read, or an unexpected error, gives no result at all (never a guessed MATCH).
  - Verification never creates, replaces, or updates a baseline, and never modifies the file. It does **write to the verification history** (see below): a run and its target are recorded **before** the file is read, and the result afterwards.
  - **Cancelling** follows one rule for single-file and multi-file verification: a cancel that arrives before the result is saved wins, and the unsaved result is discarded (the attempt is recorded as cancelled); once saving has begun, that transaction finishes and stands, and cancelling only prevents further files. Results already saved are never rolled back.
  - A saved result is a **historical record of that moment**, never proof of the file's current state. The window says so, shows the UTC time it was recorded, and a result that could not be saved is **never** reported as saved: it is shown once, with a clear warning, and is not added to the list.
- **Registered files list**: a table of every registered file (file name, full path, **size as recorded when the file was registered**, registration date in UTC, **Latest attempt**, and **Last definitive verification**), loaded from the local database when the app starts, after each registration or verification, and on **Refresh List**. An empty library shows a short explanation instead. Select one row and choose **Verify This File** to verify it through the same verification as above.
  - **Latest attempt** is the newest verification attempt for the file, whatever became of it: a result with the time it was recorded, **Could not be completed** (the attempt produced no finding, e.g. the file changed while being read), **Cancelled**, **Aborted** (the application knew the run stopped without completing, e.g. its result could not be saved), or **No completion recorded**. A file that has never been attempted shows *UNVERIFIED (never attempted)*; a file registered without a baseline shows *No baseline*.
  - **Last definitive verification** is the newest MATCH, CHANGED, MISSING or INACCESSIBLE result, always shown with its time and marked *(historical)*. When a newer attempt exists, it also says **older than the latest attempt**, so an old MATCH can never stand in for a newer cancelled, aborted, incomplete, or unfinished attempt. Stored results are drawn in neutral colours (no reassuring green).
  - The list is locked while an operation is running, so verifications cannot conflict.
  - **Sorting.** Click a column header to sort by it, click again to reverse the order, and a third time to go back to registration order. Sorting only changes the order in which the files are shown.
  - **Search and status filter** (above the table). Type words in the search box (Ctrl+F jumps to it, Esc clears it): a file is shown when its name or path contains every word, ignoring case. The status choice filters by what is **stored** about each file (its last definitive result, or its latest attempt), for example *Last result: Changed*, *Never verified (has a baseline)*, *No baseline*, or *Latest attempt not finished*; it never claims anything about a file's current state. The count above the table says how many of the registered files are shown.
  - **Searching and filtering never change what is verified.** They only change which rows are shown: **Verify All Registered Files** still covers every registered file (it reads them from the database when you click, and stays available even when no row matches), while **Verify This File** and **Verify Selected** act only on the selected rows that are shown (a selected row that a search hides is no longer selected).
  - **Built for large libraries.** The table is a Qt model/view: it holds the records once and builds the text of a row only when it is drawn, columns keep the widths you give them instead of being re-measured, and sorting and filtering happen in memory (no database or file access). `scripts/benchmark_registered_files.py` measures it with a synthetic library (see below). One consequence of keeping rows in place: while a verification run is saving results, a row updates where it stands, and the list is sorted and filtered again when the run ends.
- **Appearance.** A light and a dark theme, designed separately and defined in one place (`src/hash_helper/ui/tokens.py`; nothing else in the code names a colour). **View → Theme** switches between *System* (follows Windows, live), *Light* and *Dark* for the current session only; it is not saved. With Windows high-contrast themes on, the application's own styling steps aside and Windows' colours are used. Text and status colours reach 4.5:1 contrast and control borders and focus rings 3:1, checked by tests.
  - **Status colours mean the same everywhere and never rely on colour alone**: each state has its own dot shape (solid, outlined or dashed) and its own words. There is deliberately no green: a stored *MATCH* is history, so it is drawn neutral and outlined, never as reassurance. Files whose stored result is Changed, Missing or Inaccessible also get a coloured edge bar on their row.
  - Icons are bundled [Lucide](https://lucide.dev) 1.73.0 SVG files (credited in `THIRD_PARTY_NOTICES.md`), recoloured from the theme and drawn sharply at 100–200 % display scaling.
- **Verification history tab** (third tab, beside *Registered files* and *Folder discovery*): a strictly **read-only** view of the stored runs. It only reads the database: it never writes, repairs, deletes, hashes, or looks at a file, and it offers no way to change anything (only **Refresh History** and **Load Older Runs**).
  - **Runs** are listed newest first (by run id), 200 at a time: started time (UTC), scope (*Single file* or *Multiple files*), state, number of files, saved results, a breakdown such as "2 MATCH, 1 CHANGED", files without a result, and the end time.
  - **States.** *Completed*, *Cancelled* and *Aborted* come from the recorded end of the run (an aborted run also shows why, in words). A run that was started and has no end record shows **No completion recorded**: the application cannot tell whether it stopped unexpectedly or is still being worked on (for example by another instance), so it never says "crashed" or "interrupted". The one exception is a run this window is running right now, shown as *In progress (this window)*.
  - **Selecting a run** lists its files in the order they were processed: file name, the file's current registered path, the **recorded** outcome, when it was checked, the baseline the run actually checked (short hash, and when and how it was created), the recorded current hash, the recorded detail, and a *Standing* column. A file without a saved result says so explicitly (for example "No result: not processed (run cancelled)"); no outcome is ever invented for it, and "could not be completed" is shown as not a definitive result.
  - **Standing** tells a recorded result apart from the file's newest attempt and newest definitive verification: *Latest attempt and latest definitive verification*, *Latest attempt (not a definitive result)*, or *Superseded by a newer attempt (run #N: …)*, followed by whether it is still the latest definitive verification or a newer definitive result exists.
  - **Nothing is recalculated.** The view shows what was recorded at the time, from the recorded baseline, not from current file contents or current baselines, and it is not the status in the Registered files list (a stored result is never proof of a file's current state). The registered path shown is the current registration's path, because the history stores only which file it was.
- **Verify Selected** and **Verify All Registered Files** (Registered files tab): both verify several registered files in ONE `multi_file` run, through the same implementation. Select several rows (Ctrl/Shift-click) for **Verify Selected**; **Verify All Registered Files** reads the registered files from the database at the moment you click, not from what the list shows.
  - **Eligibility and preflight.** Only files with a trusted baseline are eligible. The others are skipped, and the status line says how many and why (for example "Skipped 2 files with no trusted baseline: a.bin, b.bin", or "no longer registered"), including when nothing at all can be verified, in which case no run is created and nothing is read. Every registration and baseline is re-read when the run starts, so a stale list cannot change what is verified. Verification never creates or changes a baseline.
  - **Recording before reading.** The run and *every* eligible target are saved in one transaction before any file is read; if that fails, no file is read.
  - **Processing.** Files are hashed one at a time, in the background, with the existing hashing code (read-only). Each file's result (MATCH, CHANGED, MISSING, INACCESSIBLE, or INCOMPLETE for a hash that could not finish) is saved on its own as soon as it is known, so saved results survive a later cancellation or failure. The progress bar and each row follow what the database holds; a file still waiting in the run shows "Verification in progress…".
  - **How a run ends.** *Completed*: every target has a saved result (INCOMPLETE counts; it means the application finished processing the run, not that every file was definitively verified). *Cancelled* (Cancel, or closing the window): no new file starts, the file being read stops at its next read boundary and is not recorded, and saved results are kept; unprocessed files simply have no result and show "Cancelled, no result". *Aborted*: a result could not be saved. The database is read back first (a result that was in fact saved counts as saved and the run carries on); otherwise processing stops, the run is ended as aborted where that can be written, and the result is reported as calculated but **not saved**, never as saved. A run with no end record still shows "No completion recorded".
- **Verification history** (schema version 4): insert-only, like baselines. The database rejects updating, deleting, or **replacing** any history row, including through `INSERT OR REPLACE`, which SQLite would otherwise apply without firing delete protections.
  - Four tables: runs (one per verification run), run targets (the registered file and the exact baseline being checked, written before hashing), results (at most one per target, tied to that target's file and baseline by composite keys), and run ends (written once, when the application knows how the run ended).
  - A run can hold many results. Single-file verification creates `single_file` runs; **Verify Selected** and **Verify All Registered Files** create `multi_file` runs (below).
  - **Terms.** *Cancelled*: the user cancelled or closed the window, and that was recorded. *Aborted*: the application knew the run stopped without completing, and recorded it. *No completion recorded*: a run has been started and has no end record. The application cannot tell whether it crashed, was killed, or is still being worked on (for example by another instance of Hash-Helper), so it is **left unclassified**, and nothing is written at startup to guess otherwise. This is a valid state, never treated as corruption. *Interrupted* is not used in this version: it is reserved for a run the application can establish was interrupted.
  - **Completed** means the application finished processing the run and recorded its outcome. It does not mean every file was definitively verified: an *INCOMPLETE* result is valid in a completed run, and is never shown as a verification.
  - **Failures while saving.** If hashing succeeds but the result cannot be saved, the application reads the database to find out what it actually holds before reporting anything: saved, not saved (the attempt is recorded as aborted when possible), or, if even that cannot be read, that it is not known.
  - No retention, cleanup, or deletion of history exists; it is deferred.
- Cancellation, missing or inaccessible files, folders, read errors, and files that appear to change while being read (size, modification time, or file identity) are reported without crashing. Change detection is best effort: a modification that leaves the timestamp unchanged cannot be detected.

Selected files are only ever opened read-only. Registering or verifying a file never modifies it.

**Local storage (approved decisions):**

- SQLite via Python's standard library, in `%LOCALAPPDATA%\Hash-Helper\hash_helper.db`. Set `HASH_HELPER_DATA_DIR` to use a different folder (the automated tests always do).
- A file's identity is its selected path, normalized as `os.path.normcase(os.path.normpath(os.path.abspath(path)))`. Symbolic links are not resolved.
- A registration and its initial baseline are saved in one transaction, so nothing partial is ever stored. Baselines are append-only: the database rejects updating, deleting, or replacing a baseline, or deleting or replacing a registered-file record, and allows only one initial baseline per file. Baseline replacement is not supported in this version.
- Every baseline records where it came from (`origin`): **`initial_registration`** for a baseline created as part of the original authorized *Register and Create Baseline…* workflow, and **`explicit_later_creation`** for a baseline created afterwards through *Create Baseline…* for an existing registration. A file can have only one of them, never both.
- The database records its schema version, currently **4** (version 3 added the `explicit_later_creation` origin; version 4 added the verification history), and is checked against the expected structure and protections on every start. SQLite foreign-key enforcement, which the history relies on, is switched on and then confirmed on every connection; if it cannot be enabled, the database is not opened and nothing is changed.
- **Safe migration:** a version-2 or version-3 database is upgraded to the current version automatically and safely, one step at a time. Each step runs in a single transaction, so a failure or interruption (including a crash) leaves the database exactly as it was. The 2 → 3 step rebuilds the baselines table, verifies that every baseline was copied identically, and recreates the append-only protections. The 3 → 4 step is purely additive: it adds the history tables, their indexes and protections, and one unique index on baselines, and rebuilds or changes nothing that exists. All registrations and baselines, with their hashes, timestamps, and origins, are kept unchanged, and the app tells you once that the upgrade happened. A new database is created directly at version 4. No backup is made, and an upgraded database can no longer be opened by an older version of Hash-Helper.
- If the database is corrupt, not a Hash-Helper database, does not match the expected structure, has an unsupported older schema (including the unreleased development schema, version 1), or comes from a newer version, Hash-Helper reports the problem, disables registration, and leaves the file untouched. It is never reset, recreated, or deleted.

**Not yet implemented:** history deletion, editing or export, history retention or cleanup, the Dashboard/Settings areas, the operation log, and everything else described in `docs/PROJECT_FOUNDATION.md`.

## Running and Testing

Requires CPython 3.13 and PySide6 6.12 (`pip install "PySide6==6.12.*"`) in a virtual environment. Tests additionally require `pytest`.

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install "PySide6==6.12.*" pytest
.\.venv\Scripts\python.exe run_hash_helper.py
.\.venv\Scripts\python.exe -m pytest
```

Tests use only synthetic files and disposable databases in temporary directories, and the GUI tests run on Qt's offscreen platform.

To measure the Registered files list with a large library (100,000 synthetic registered files by default, in a disposable database that is deleted afterwards; no real file or real library is touched), run:

```powershell
.\.venv\Scripts\python.exe scripts\benchmark_registered_files.py            # add --files 20000 for a smaller library
```

It reports database retrieval, model population, the first render, an in-place reload, sorting, searching and filtering, selection, and memory, together with the machine it ran on. It reports numbers rather than asserting them, because timings depend on the machine. Seeding 100,000 files takes several minutes; `--keep` keeps the database and `--use-db` reuses it.

To review how the application looks, `scripts/capture_screenshots.py` builds a synthetic library and a disposable database, then saves PNGs of the application's own window (never the desktop) in both themes at several window sizes and simulated display scales:

```powershell
.\.venv\Scripts\python.exe scripts\capture_screenshots.py --out shots --themes light,dark --sizes 1440x900,1040x820,820x600 --scale 1.25 --states all
```

Display scaling is simulated with `QT_SCALE_FACTOR`; the Windows setting itself is not changed. The native title bar is not part of a widget capture.

## Project Documents

Read these documents before beginning development:

- [`docs/PROJECT_FOUNDATION.md`](docs/PROJECT_FOUNDATION.md) — authoritative product scope, behavior, safety requirements, and initial technical direction.
- [`docs/DEVELOPMENT_WORKFLOW.md`](docs/DEVELOPMENT_WORKFLOW.md) — authoritative development approval, implementation, testing, Git, and documentation procedures.
- [`CLAUDE.md`](CLAUDE.md) — instructions for Claude Code.

`docs/PROJECT_FOUNDATION.md` and `docs/DEVELOPMENT_WORKFLOW.md` are the authoritative project guidance.

If instructions conflict, appear inconsistent, or remain ambiguous, stop and ask the user for clarification.

## Initial Technical Direction

- Platform: Windows desktop
- Programming language: Python
- Preferred GUI candidate: PySide6, subject to technical validation
- Integrity algorithm: SHA-256
- Version control: Local Git
- Testing: Automated tests wherever practical, using synthetic files and disposable test environments

Technical choices remain subject to the approval rules in the project documents.

## Safety

All registered files are strictly read-only.

Never use the user's actual music library or production data for development or testing.

See `docs/PROJECT_FOUNDATION.md` for the complete safety requirements.