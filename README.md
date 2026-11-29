# Hash-Helper

**General-Purpose File Integrity Manager**

Hash-Helper is a Windows desktop application for registering ordinary files, establishing trusted SHA-256 integrity baselines, and verifying files against those baselines.

It supports general file-integrity management, with particular emphasis on audio files and personal music libraries.

## Project Status

This repository contains the initial project foundation and development guidance.

Application implementation has not yet begun.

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