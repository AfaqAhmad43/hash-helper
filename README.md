# Hash-Helper

**General-Purpose File Integrity Manager**

Hash-Helper is a Windows desktop application for registering ordinary files, establishing trusted SHA-256 integrity baselines, and verifying files against those baselines.

It supports general file-integrity management, with particular emphasis on audio files and personal music libraries.

## Project Status

Early development. Slices 1 to 5 are implemented.

**Implemented:**

- Select one file with the native file dialog and review its name, location, size, and modification time. Nothing is hashed or stored at this point.
- **Calculate SHA-256** (informational only): standard-library `hashlib`, read in chunks, with progress and cancel. The digest can be copied to the clipboard. Nothing is registered or stored.
- **Register and Create Baseline…**: after an explicit authorization prompt (which defaults to Cancel), the file is hashed and recorded together with its initial SHA-256 baseline in a single atomic database transaction. Afterwards the file's status is shown as **UNVERIFIED**: a baseline exists, but the file has not yet been verified against it.
- **Register Without Baseline…**: an intentional registration mode. After its own authorization prompt (default Cancel), the file is recorded **without reading or hashing its contents** and without any baseline. It appears in the list as **UNVERIFIED**, and Hash-Helper explains that meaningful integrity verification requires an explicitly authorized trusted baseline. Verifying such a file (from the top button or the list) is refused with that explanation, and verification never creates a baseline.
- A file that is already registered is never re-registered, and its baseline is never replaced. If a file was registered without a baseline, registering it again (either way) is refused: adding a baseline to an existing registration is not supported yet. A failed, cancelled, or interrupted registration records nothing.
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
- The database records its schema version (currently 2) and is checked against the expected structure and protections on every start. If it is corrupt, not a Hash-Helper database, has an older unsupported schema (including the unreleased development schema, version 1), or comes from a newer version, Hash-Helper reports the problem, disables registration, and leaves the file untouched. There is no automatic migration, reset, or deletion.

**Not yet implemented:** creating a baseline for a file that was registered without one, folder discovery, batch registration, bulk verification, verification history, the Dashboard/History/Settings areas, the operation log, and everything else described in `docs/PROJECT_FOUNDATION.md`.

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