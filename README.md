# Hash-Helper

**General-Purpose File Integrity Manager**

Hash-Helper is a Windows desktop application for registering ordinary files, establishing trusted SHA-256 integrity baselines, and verifying files against those baselines.

It supports general file-integrity management, with particular emphasis on audio files and personal music libraries.

## Project Status

Early development. Slices 1 to 8 are implemented: files can be discovered in a folder, registered one at a time or as a reviewed batch (with or without baselines), given a baseline later, listed, and verified.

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
  - Verification only reads the database. It never creates, replaces, or updates a baseline, and **its result is not saved** (verification history is not implemented yet).
- **Registered files list**: a table of every registered file (file name, full path, registration date in UTC, status, and when the status was checked), loaded from the local database when the app starts, after each registration, and on **Refresh List**. An empty library shows a short explanation instead.
  - Every file starts as **UNVERIFIED**. Select a row and choose **Verify Selected File** to verify it through the same verification as above; the row updates immediately with MATCH, CHANGED, MISSING, or INACCESSIBLE and the time it was checked, and the full result is shown in the panel above.
  - These statuses exist **for the current session only**. They are kept in memory, never stored, and are not carried into a later session, so a previous result is never presented as current. A verification that ends without a result (cancelled, or an error) leaves the row as it was, with its original check time.
  - The list is locked while an operation is running, so verifications cannot conflict. Listing and verifying only read the database.
- Cancellation, missing or inaccessible files, folders, read errors, and files that appear to change while being read (size, modification time, or file identity) are reported without crashing. Change detection is best effort: a modification that leaves the timestamp unchanged cannot be detected.

Selected files are only ever opened read-only. Registering or verifying a file never modifies it.

**Local storage (approved decisions):**

- SQLite via Python's standard library, in `%LOCALAPPDATA%\Hash-Helper\hash_helper.db`. Set `HASH_HELPER_DATA_DIR` to use a different folder (the automated tests always do).
- A file's identity is its selected path, normalized as `os.path.normcase(os.path.normpath(os.path.abspath(path)))`. Symbolic links are not resolved.
- A registration and its initial baseline are saved in one transaction, so nothing partial is ever stored. Baselines are append-only: the database rejects updating or deleting a baseline, or deleting a registered-file record, and allows only one initial baseline per file. Baseline replacement is not supported in this version.
- Every baseline records where it came from (`origin`): **`initial_registration`** for a baseline created as part of the original authorized *Register and Create Baseline…* workflow, and **`explicit_later_creation`** for a baseline created afterwards through *Create Baseline…* for an existing registration. A file can have only one of them, never both.
- The database records its schema version, currently **3** (version 3 added the `explicit_later_creation` origin), and is checked against the expected structure and protections on every start.
- **Safe migration:** a version-2 database is upgraded to version 3 automatically and safely. The upgrade runs in a single transaction that rebuilds the baselines table, verifies that every baseline was copied identically, and recreates the append-only protections, so a failure or interruption (including a crash) leaves the database exactly as it was. All registrations and baselines, with their hashes, timestamps, and `initial_registration` origins, are kept unchanged, and the app tells you once that the upgrade happened. A new database is created directly at version 3. No backup is made, and an upgraded database can no longer be opened by an older version of Hash-Helper.
- If the database is corrupt, not a Hash-Helper database, does not match the expected structure, has an unsupported older schema (including the unreleased development schema, version 1), or comes from a newer version, Hash-Helper reports the problem, disables registration, and leaves the file untouched. It is never reset, recreated, or deleted.

**Not yet implemented:** bulk verification, verification history, the Dashboard/History/Settings areas, the operation log, and everything else described in `docs/PROJECT_FOUNDATION.md`.

## Running and Testing

Requires CPython 3.13 and PySide6 6.12 (`pip install "PySide6==6.12.*"`) in a virtual environment. Tests additionally require `pytest`.

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install "PySide6==6.12.*" pytest
.\.venv\Scripts\python.exe run_hash_helper.py
.\.venv\Scripts\python.exe -m pytest
```

Tests use only synthetic files and disposable databases in temporary directories, and the GUI tests run on Qt's offscreen platform.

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