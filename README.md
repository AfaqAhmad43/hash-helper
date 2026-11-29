# Hash-Helper

**General-Purpose File Integrity Manager**

Hash-Helper is a Windows desktop application for registering ordinary files, establishing trusted SHA-256 integrity baselines, and verifying files against those baselines.

It supports general file-integrity management, with particular emphasis on audio files and personal music libraries.

## Project Status

Early development. Only the first slice is implemented.

**Implemented (Slice 1 — single-file SHA-256 hashing):**

- Select one file with the native file dialog.
- Calculate its SHA-256 digest (standard-library `hashlib`, read in chunks, with progress and cancel).
- Display the file name, location, size, last-modified time, and the full digest.
- Copy the digest to the clipboard.
- Cancellation, missing or inaccessible files, folders, read errors, and files that appear to change while being read (size, modification time, or file identity) are reported without crashing. Change detection is best effort: a modification that leaves the timestamp unchanged cannot be detected.

This slice is informational only. It does not register files, create trusted baselines, verify anything, or store any data. The files selected are only ever opened read-only.

**Not yet implemented:** file registration, folder discovery, trusted baselines, verification, verification history, the Dashboard/History/Settings areas, local storage, and everything else described in `docs/PROJECT_FOUNDATION.md`.

## Running and Testing

Requires CPython 3.13 and PySide6 6.12 (`pip install "PySide6==6.12.*"`) in a virtual environment. Tests additionally require `pytest`.

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install "PySide6==6.12.*" pytest
.\.venv\Scripts\python.exe run_hash_helper.py
.\.venv\Scripts\python.exe -m pytest
```

Tests use only synthetic files in temporary directories, and the GUI tests run on Qt's offscreen platform.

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