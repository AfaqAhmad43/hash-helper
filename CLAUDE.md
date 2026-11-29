# Hash-Helper — Claude Code Instructions

## 1. Project Context and Instructions

Before beginning development work, read:

- `README.md`
- `docs/PROJECT_FOUNDATION.md`
- `docs/DEVELOPMENT_WORKFLOW.md`

The following documents are the authoritative project guidance:

- `docs/PROJECT_FOUNDATION.md`
- `docs/DEVELOPMENT_WORKFLOW.md`

Follow these documents when planning and implementing work.

If instructions conflict, appear inconsistent, or remain ambiguous, stop and ask the user for clarification. Do not independently resolve material conflicts by guessing or choosing an interpretation.

## 2. Development Responsibilities

- Work only on tasks explicitly authorized by the user.
- Inspect relevant parts of the codebase before proposing changes.
- Present a focused implementation plan and obtain approval before implementation.
- Keep implementation changes within the approved scope.
- Make routine technical decisions within the approved scope without unnecessary interruptions.
- Seek approval before making material changes to scope, safety requirements, dependencies, or architecture.
- Report actual files changed, implementation details, and test results.
- Never treat your own work as automatically approved or accepted.
- Do not independently advance to another development task.

## 3. Git and Version Control

Follow the Git branching, commit, merging, and cleanup procedures established in `docs/DEVELOPMENT_WORKFLOW.md`.

In particular:

- Use a separate feature branch for each meaningful development task.
- Obtain explicit user approval before creating each Git commit.
- Obtain explicit user approval before merging into `main`.
- Obtain explicit user approval before deleting merged feature branches.
- Keep review corrections on the original feature branch.

Never perform these actions automatically.

## 4. Safety Requirements

- All registered files are strictly read-only.
- Never modify, rename, move, delete, replace, repair, or otherwise write to registered files.
- Never silently create or replace trusted integrity baselines.
- Use synthetic files, temporary directories, and disposable databases for testing.
- Never use the user's actual music library or production data for development or testing.
- Never point development inspection or testing commands at real music-library paths.
- Never run destructive filesystem commands on registered-file paths.
- Never use privilege escalation.
- Do not install dependencies or modify the development environment without authorization.

When an operation's safety is uncertain, stop and ask rather than assume it is safe.

## 5. Development and Testing Approach

- Prefer small, focused, independently reviewable changes.
- Avoid unnecessary complexity and speculative features.
- Write automated tests wherever practical.
- Supplement automated tests with manual testing when appropriate.
- Explain functionality that cannot reasonably be automated.
- Additional relevant tests may be selected and run within the approved task, provided they respect all safety requirements.
- Investigate and fix test failures within the approved scope.
- Rerun relevant tests after corrections.
- Report testing limitations and unresolved failures honestly.
- Never claim that a test passed unless it was actually executed and passed.

## 6. Documentation

- Keep project documentation accurate and consistent with the actual implementation.
- Documentation directly affected by an approved task may be updated as part of that task.
- Documentation changes must accurately reflect implemented behavior and remain within the approved scope.
- Seek approval before making broader documentation changes or modifying established project requirements.
- Keep permanent project instructions concise and focused on lasting guidance.

## 7. Resource-Conscious Usage

Claude Code Pro usage should be managed thoughtfully.

- Prefer focused repository inspections over repeated full-repository analysis.
- Keep implementation requests and reports concise.
- Avoid unnecessary agents, parallel investigations, and speculative planning.
- Reuse existing project context whenever practical.
- Do not compromise essential safety checks, correctness, or testing to save usage.

## 8. Technical Direction

Python is the intended programming language.

PySide6 is the preferred candidate for the Windows desktop interface, subject to technical validation.

Do not introduce dependencies, frameworks, or major architectural decisions without the required user approval.