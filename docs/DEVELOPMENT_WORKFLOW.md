# Hash-Helper — Development Workflow

## 1. Development Philosophy

Hash-Helper will be developed through small, focused, independently reviewable increments.

Development should prioritize correctness, safety, reliability, maintainability, and understandable behavior.

The initial goal is to establish the essential file-integrity workflow. Additional functionality should be introduced only when it has a clear purpose and is explicitly approved.

Avoid speculative features, unnecessary complexity, and premature architectural decisions.

Claude Code Pro usage should be managed thoughtfully, without sacrificing essential safety checks, correctness, or testing.

## 2. Roles and Authority

### User

The user is the project owner and final decision-maker.

The user approves:
- Task plans.
- Material changes to established requirements.
- Git commits.
- Merges into the main branch.
- Deletion of merged feature branches.
- Final task acceptance.

### Claude Code

Claude Code Pro with Sonnet is the primary implementation environment.

Claude is responsible for:
- Inspecting relevant project files.
- Preparing focused implementation plans.
- Implementing approved tasks.
- Running appropriate tests.
- Correcting in-scope problems.
- Reporting implementation and testing results.

Claude does not approve its own work or independently advance to another development task.

### ChatGPT

ChatGPT may assist with:
- Requirements clarification.
- Task planning.
- Implementation review.
- Technical discussions.
- Project continuity.

ChatGPT's reviews and recommendations are advisory. The user remains the final decision-maker.

## 3. Task Planning and Approval

For each meaningful development task, Claude must:

1. Inspect the relevant parts of the repository.
2. Describe the task's goal and intended outcome.
3. Identify the proposed scope and files or areas likely to be affected.
4. Explain relevant risks and safety considerations.
5. Describe the testing approach.
6. Define clear acceptance criteria.
7. Present the plan and wait for explicit user approval.

Claude must not begin implementation before receiving approval.

Once a task plan is approved, Claude may make routine technical and implementation decisions within that approved scope.

Claude must stop and obtain approval before making material changes to:

- Task scope or acceptance criteria.
- Project architecture.
- Dependencies or frameworks.
- Safety requirements.
- Established project requirements.
- The development environment.
- Other consequential decisions not already authorized.

If instructions conflict, appear inconsistent, or remain ambiguous, Claude must stop and ask for clarification rather than guessing.

Claude must not independently approve completed work or move on to another task.

## 4. Implementation and Review Cycle

Each meaningful task follows this general cycle:

1. Define the task and its acceptance criteria.
2. Inspect relevant existing code and project guidance.
3. Prepare a focused implementation plan.
4. Obtain explicit user approval.
5. Create or use the appropriate feature branch.
6. Implement only the approved scope.
7. Run relevant automated tests and appropriate manual checks.
8. Correct in-scope failures and rerun relevant tests.
9. Report the changes, tests, results, and limitations.
10. Submit the work for user review.
11. Obtain acceptance before merging into `main`.

A task is not automatically accepted because implementation or testing has completed.

### 4.1 Review Corrections

If review identifies problems:

- Make corrections on the same feature branch.
- Keep corrections within the approved task scope.
- Rerun relevant tests after corrections.
- Report the additional changes and results.
- Obtain approval for any new commit.
- Resubmit the corrected work for review.

If a correction materially expands the task or changes its requirements, stop and obtain approval for a revised plan before proceeding.

## 5. Git and Version Control

Use a local Git repository from the beginning of development.

### 5.1 Branching

- `main` represents the stable, accepted project state.
- Use a separate feature branch for each meaningful development task.
- Claude proposes an appropriate branch name.
- Keep task implementation and review corrections on that task's branch.

### 5.2 Commits

Claude may prepare changes and propose meaningful commit messages, but must obtain explicit user approval before creating each commit.

Before requesting approval, Claude must review and show the intended changes and proposed commit message.

Do not create commits automatically.

### 5.3 Merging

Merge a feature branch into `main` only after:

- The implementation has been reviewed.
- Relevant tests have been run and reported.
- The user has explicitly accepted the work.
- The user has explicitly approved the merge.

Do not merge automatically.

### 5.3.1 Milestone Integration

Merging at every completed milestone is the default workflow. A milestone is a coherent set of accepted work, typically one or more slices, that should not remain only on feature branches.

At each completed milestone:

1. Verify the actual state of the local and remote branches. Do not rely on earlier reports of branch positions.
2. Open a pull request from the feature branch into `main`, or reuse the existing one. The pull request must include every commit that is not yet on the remote `main`.
3. Review the complete pull-request diff for scope, safety, regression risks, tests, and documentation. Run the full test suite from the source branch and check whether the merge is conflict-free.
4. Present the review, test results, and merge plan to the user.
5. Merge only after the user separately and explicitly authorizes the merge. Opening or reviewing a pull request is not merge approval.

The default merge strategy is a merge commit, which preserves each slice's commits and their hashes. Do not squash or rebase-merge unless the user approves it. Never resolve conflicts by rewriting history.

After an approved merge, update the local `main` with a fast-forward-only pull, rerun the full test suite on `main`, and then follow Section 5.4 for branch cleanup.

### 5.4 Branch Cleanup

After a successful merge, Claude may recommend deleting the merged feature branch.

Obtain explicit user approval before deleting it.

Do not delete branches automatically.

## 6. Testing and Verification

Write automated tests wherever practical.

Use manual testing to supplement automated tests when appropriate.

Testing must use only:

- Synthetic files.
- Temporary directories.
- Disposable databases.
- Deliberately constructed test scenarios.

Never use the user's actual music library or production data for development or testing.

Claude may select and run additional relevant tests within an approved task, provided all established safety requirements are respected.

Claude may investigate and fix test failures within the approved task scope.

Relevant tests must be rerun after corrections.

Testing reports must state:

- Which tests were actually executed.
- Their actual results.
- Any unresolved failures.
- Testing limitations.
- Functionality that could not reasonably be automated.

Never claim that a test passed unless it was actually executed and passed.

Testing and implementation must never modify registered files or trusted baselines.

## 7. Resource-Conscious Development

Use Claude Code Pro resources thoughtfully.

- Prefer focused repository inspections over repeated full-repository analysis.
- Keep prompts, plans, and reports concise.
- Avoid unnecessary agents and parallel investigations.
- Avoid speculative planning and premature implementation.
- Reuse relevant existing context where practical.
- Do not sacrifice essential safety checks, correctness, or testing to reduce usage.

## 8. Project Organization and Documentation

Keep the repository understandable and maintainable.

Project requirements and development procedures are maintained in their designated authoritative documents.

Documentation directly affected by an approved implementation task may be updated within that task, provided the changes:

- Accurately reflect the actual implementation.
- Remain within the approved task scope.
- Do not silently change established requirements.

Obtain approval before broader documentation restructuring, introducing new documentation standards, or changing established project requirements.

Keep permanent project instructions concise and focused on lasting guidance.

## 9. Absolute Development and Testing Safety

All registered files are strictly read-only.

The application and development process must never modify, rename, move, delete, replace, repair, rewrite, or otherwise write to registered files.

Trusted baselines must never be silently created, replaced, or updated.

Initial baseline creation requires explicit user authorization.

Development and testing must use synthetic files, temporary directories, disposable databases, and deliberately constructed test scenarios only.

Never use actual music-library paths or production data for development inspection or testing.

Never run destructive filesystem commands against registered-file paths.

Operate under the current Windows user's normal permissions.

Do not use privilege escalation.

Do not install, remove, or update dependencies or make consequential changes to the development environment without explicit authorization.

If an operation's safety is uncertain, stop and ask rather than assume it is safe.