# Hash-Helper — Project Foundation

## 1. Project Identity

Application name: Hash-Helper

Formal description: General-Purpose File Integrity Manager

Platform: Windows desktop application

Programming language: Python

Preferred GUI framework: PySide6, subject to technical validation.

Hash-Helper is a Windows desktop application for registering ordinary files, establishing trusted SHA-256 integrity baselines, and verifying files against those baselines.

It supports general file-integrity management, with particular emphasis on audio files and personal music libraries.

The application must prioritize correctness, data safety, reliability, and transparency.

## 2. Project Purpose

Hash-Helper helps users monitor the integrity of files they care about.

Users can register files, establish trusted SHA-256 integrity baselines, and subsequently verify registered files against those baselines.

The application identifies and reports discrepancies, including changed, missing, and inaccessible files.

Hash-Helper is a general-purpose file-integrity manager. It must not restrict registration or verification to particular file extensions or predefined audio formats.

Its integrity operations must work with ordinary files regardless of their format.

The application does not need to interpret file contents or understand their formats. Its primary concern is determining whether file contents match their trusted integrity baselines.

## 3. Initial Product Scope

The initial version should establish a small but genuinely useful file-integrity workflow.

Its essential capabilities include:

- Registering individually selected files.
- Selecting folders for file discovery and registration.
- Recursively discovering files within selected folders.
- Reviewing discovered files before registration.
- Explicitly authorizing file registration.
- Creating initial SHA-256 integrity baselines with explicit authorization.
- Storing registered-file records and trusted baselines locally.
- Verifying registered files against their trusted baselines.
- Identifying matching, changed, missing, and inaccessible files.
- Preserving verification history.
- Presenting understandable verification results and basic operation progress.

The initial implementation should remain focused on these capabilities.

More advanced functionality should be introduced incrementally when justified by actual requirements.

## 4. File Discovery and Registration

### 4.1 Individual File Selection

Users must be able to select individual files for registration.

Ordinary files must be eligible regardless of their extension, including files without extensions and hidden files.

The application must not impose an audio-extension whitelist or otherwise restrict file registration to music formats.

### 4.2 Folder Selection and Discovery

Users must be able to select folders for file discovery.

Folder discovery must recursively inspect the selected folder and its subfolders.

Recursive discovery is part of the initial version and must be supported by appropriate safety tests.

Discovery must identify ordinary files, not register directories as files.

Hidden files are excluded from folder discovery by default.

Users must have an explicit option to include hidden files.

The application must not follow symbolic links, junctions, or other directory redirections or reparse-point redirections during folder discovery.

Discovery must not unintentionally traverse outside the selected folder or create circular traversal.

### 4.3 Observational Discovery

File discovery is observational only.

Discovering a file must never automatically:

- Register the file.
- Create a trusted integrity baseline.
- Modify an existing registered-file record.
- Change an existing trusted baseline.

Discovered files must be presented for review before registration.

The user must explicitly authorize registration.

### 4.4 Registration Approval

The application must support:

- Individual approval of selected files.
- Reviewed batch approval of multiple selected files.

Batch approval must apply only to files included in the user's reviewed selection.

Files discovered after review must not silently be added to an approved batch.

The user may explicitly authorize file registration and initial SHA-256 baseline creation together in one deliberate action.

Registration without baseline creation must also be supported.

When registering a file without creating a baseline:

- The file must be registered without establishing a trusted baseline.
- Its integrity status must be UNVERIFIED.
- The application must explain that meaningful integrity verification requires an explicitly authorized trusted baseline.
- The application must not implicitly create a baseline during registration or subsequent verification.

Registration and initial baseline creation are separate operations in principle, even when the user authorizes both together.

Every initial baseline creation must be traceable.

### 4.5 Registration and Baseline-Creation Failures

Initial baseline creation must only be considered successful when the complete file has been read and its SHA-256 hash has been calculated successfully.

If a file disappears, becomes inaccessible, or produces a read error during baseline creation:

- No incomplete or invalid trusted baseline may be created.
- The operation must report the failure accurately.
- The application must preserve any existing registered-file record and trusted baseline.
- The application must not report successful baseline creation unless it actually succeeded.

If registration itself cannot be completed safely, the application must report the failure rather than creating a misleading or incomplete record.

The exact transaction and recovery mechanisms are implementation decisions.

### 4.6 Duplicate Content

Duplicate-content detection is not part of the initial version.

The application must not merge or collapse independent file records merely because their contents happen to be identical.

## 5. Absolute File Safety Requirements

### 5.1 Registered Files Are Strictly Read-Only

Every registered file is strictly read-only from the application's perspective.

Hash-Helper may inspect and read file contents as necessary for integrity verification.

It must never modify registered files.

Prohibited operations include:

- Modifying or rewriting file contents.
- Renaming or moving files.
- Deleting or replacing files.
- Repairing or rewriting files.
- Modifying tags or metadata.
- Modifying artwork.
- Transcoding or transforming files.
- Performing any other operation that writes to a registered file.

These restrictions apply to every registered file, regardless of its format or extension.

### 5.2 Trusted Baseline Protection

Trusted SHA-256 baselines must never be silently created, replaced, or updated.

A detected hash difference must not automatically change the trusted baseline.

The original trusted baseline must be preserved when a file is marked CHANGED.

Hash mismatches must not automatically be interpreted as evidence of corruption, compromise, malicious activity, or any particular cause.

Initial baseline creation requires explicit user authorization.

Baseline replacement is not supported in the initial version.

### 5.3 Development and Testing Safety

Development and testing must use only:

- Synthetic files.
- Temporary directories.
- Disposable databases.
- Deliberately constructed test scenarios.

The user's actual music library and production data must never be used for development or testing.

Development inspection and testing commands must never be pointed at actual music-library paths.

Destructive filesystem commands must never be run against registered-file paths.

### 5.4 Permissions

The application and its development tools must operate under the current Windows user's normal permissions.

Privilege escalation is not permitted.

If an operation's safety is uncertain, development or execution must stop until the uncertainty is resolved.

## 6. File Records and Integrity Statuses

The application must preserve registered-file records independently of whether the corresponding files remain accessible.

The initial version must distinguish the following integrity states:

### MATCH

The file was successfully read, a reliable SHA-256 hash was calculated, and that hash matches its trusted baseline.

The application must not report MATCH if it cannot establish a reliable result for the file's contents.

### CHANGED

The file was successfully read and a reliable SHA-256 hash was calculated, but that hash differs from its trusted baseline.

The original baseline must remain unchanged.

A hash mismatch alone does not establish corruption, compromise, malicious activity, or the cause of the discrepancy.

### MISSING

The registered file has been confirmed as absent from its recorded location.

Its registration record, trusted baseline, and historical records must be preserved.

### INACCESSIBLE

The application cannot reliably read the file or establish its integrity status because access was denied or another access-related failure occurred.

The application must distinguish this from a confirmed missing file whenever possible.

Where possible, the application should preserve and report the reason for the access failure.

Access failures must not change registration records, trusted baselines, or historical records.

### UNVERIFIED

The file has not yet completed a successful verification against its trusted baseline.

This includes files registered without an initial trusted baseline.

The application must explain that meaningful integrity verification requires an explicitly authorized trusted baseline.

Unverified files must remain distinguishable from MATCH files.

They must never be counted or presented as successfully matching files.

### Additional Status Rules

A file that has moved from its original registered location remains MISSING at that original location.

Automatic relocation detection and registered-path updates are deferred.

The initial version must not provide a registered-file removal feature.

Registered-file records and their associated baselines and history must be retained.

## 7. Verification

### 7.1 Verification Scope

Users must be able to initiate verification of:

- An individual registered file.
- A user-selected group of registered files.
- All registered files.

Verification is manual and user-initiated in the initial version.

Scheduled, automatic, startup, and background verification are deferred.

Files without trusted baselines cannot undergo meaningful integrity verification.

The application must explain why such files cannot be verified rather than treating them as matching files.

### 7.2 Verification Process

The application must calculate the SHA-256 hash of each accessible registered file and compare it against its trusted baseline.

Verification must not modify the registered file or its trusted baseline.

The application must report the resulting integrity status accurately.

The application must avoid reporting MATCH or CHANGED when it cannot establish a reliable hash of the file contents.

If a file changes, disappears, or becomes inaccessible during verification, the application must report an appropriate error or INACCESSIBLE outcome rather than claiming successful verification.

The exact mechanisms for detecting unreliable reads or concurrent file changes are implementation decisions.

### 7.3 Verification History

The application must record verification operations and preserve their history.

Records must include:

- Operation identification.
- Operation date and time.
- Verification scope.
- Individual file results.
- Relevant errors and access failures.
- Operation completion status.
- Interruption information where applicable.

Previous verification results must remain available even when later verification operations produce different results.

New verification operations must not overwrite or erase previous completed results.

Verification-history retention and cleanup policies are deferred to later architectural work.

### 7.4 Progress Reporting

The initial version must provide basic live verification progress.

Progress information should include:

- Number of completed files.
- Total number of files.
- Currently processed file.
- Number of MATCH results.
- Number of CHANGED results.
- Number of MISSING results.
- Number of INACCESSIBLE results.
- Number of errors.
- Current operation status.

Elapsed time and estimated completion time are not required in the initial version.

### 7.5 Interrupted Verification

If a verification operation is interrupted:

- Safely recorded results must be preserved.
- The operation must be recorded as ended whenever the application knows how it ended (CANCELLED, or ABORTED when the application knew it stopped without completing), and marked INTERRUPTED only when interruption can be reliably established. A run that has been started and has no end record is reported as NO COMPLETION RECORDED and left unclassified: the application cannot tell whether it crashed, was killed, or is still being worked on (for example by another instance), and it must not guess.
- Partial verification history must be retained.
- Unprocessed files must not be marked as successfully verified.
- The user must be able to initiate a new verification operation.

The four terms are distinct. CANCELLED: the user cancelled, or the window was closed, and that was recorded. ABORTED: the application knew the run stopped without completing, and recorded it. NO COMPLETION RECORDED: a started run with no end record, shown neutrally. INTERRUPTED: reserved for a run whose interruption can be established; the single-file verification history does not yet have a reliable way to establish it, so it never produces INTERRUPTED. "Completed" means the application finished processing the run and recorded its outcome; it does not mean every file received a definitive verification result.

Automatic resumption of interrupted verification operations is deferred.

### 7.6 Results Presentation

Verification results must include:

- A straightforward operation summary.
- A file-by-file results list.

Advanced filtering and sorting are deferred.

The initial version reports changed files but does not provide baseline replacement functionality.

## 8. Initial User Interface

The initial application should contain four main areas.

### 8.1 Dashboard

The Dashboard is the application's main landing area.

It should display:

- Total number of registered files.
- Number of MATCH files.
- Number of CHANGED files.
- Number of MISSING files.
- Number of INACCESSIBLE files.
- Most recent verification operation.

UNVERIFIED files must not be counted as MATCH.

The Dashboard must make it clear that displayed statuses are the latest known results, not necessarily the results of a fresh verification.

Where applicable, the application should display the time of the most recent successful verification.

A previously recorded MATCH must not be presented as proof that the file still matches its baseline.

Charts and advanced analytics are deferred.

### 8.2 Register Files

This area supports:

- Individual file selection.
- Folder selection.
- Recursive file discovery.
- Hidden-file inclusion options.
- Reviewing discovered files.
- Individual registration approval.
- Reviewed batch registration approval.
- Explicit authorization of initial baseline creation.
- Registration without baseline creation.

### 8.3 Verify Files

This area supports:

- Individual file verification.
- Verification of selected registered files.
- Verification of all registered files.
- Basic live progress.
- Verification result summaries.
- File-by-file results.

### 8.4 History

This area provides access to previous verification operations and their recorded results.

The initial version should make it possible to review earlier operations without overwriting their historical results.

The History area is a read-only tab in the main window. It lists verification runs newest first with their scope, state (completed, cancelled, aborted, or no completion recorded), target count, and outcome counts, and shows the selected run's targets with their recorded outcomes, check times, recorded baseline, and details. A target without a saved result is shown as having none. It shows what was recorded at the time, never a recalculation, distinguishes the latest verification attempt from the latest definitive verification, and marks a result superseded by a newer attempt. Viewing the history never creates, changes, or deletes any record.

### 8.5 Registered-File List

The registered-file list should display:

- File name.
- Original registered path.
- File size.
- Registration date.
- Current known integrity status.

Where applicable, the list should also communicate when the file was last successfully verified.

The list can be sorted by any column, searched by file name or path, and filtered by stored status (the last definitive result or the latest attempt). These only change which rows are shown and in what order: they never change a record, a baseline, or the files a verification run covers (Verify All always covers every registered file). The size shown is the size recorded when the file was registered. The list must stay responsive with libraries of 100,000 registered files. Advanced filtering and sorting (saved filters, multi-column sorts) remain deferred.

A separate individual-file details view is not required initially.

Underlying registration and verification history must still be preserved.

### 8.6 Settings

The application must provide a dedicated Settings area for basic application preferences.

Everyday settings should be straightforward to understand.

The initial settings may include:

- Default folder-discovery behavior.
- Whether hidden files should be included during folder discovery, disabled by default.
- Whether the application backs itself up automatically at start-up, and how often (Section 10.3); off by default.
- Other essential everyday preferences.

Advanced configuration is deferred.

### 8.7 Notifications

The initial version should provide simple in-app notifications for important events, including:

- Registration outcomes.
- Verification completion.
- Important file-status changes.
- Errors.
- Interrupted operations.
- Recovery events.

Windows desktop notifications are deferred.

Notifications must never imply that an operation succeeded before its completion is established.

### 8.8 Operation Log

The application must maintain a basic chronological operation log that persists between sessions.

The log should include timestamps and descriptive entries for important events, including:

- Registration operations.
- Verification operations.
- Individual file outcomes.
- Errors.
- Interruptions.
- Recovery events.

The operation log is separate from verification History.

Advanced filtering, exporting, and log-cleanup controls are deferred.

### 8.9 Backup

The application provides a dedicated Backup area for the database backups described in Section 10.2. It shows the configured destination (with a warning when it is on the same drive as the database), lets the user create a backup now (with progress and a way to cancel), and lists the backups it finds, each with its validation state and a way to validate it again.

The list has two clearly distinguished kinds. **Backups** are those in the configured destination. **Safety copies made before a database upgrade** are those in a dedicated folder beside the database. The safety copies are listed and can be validated even when the configured destination is unavailable.

Files that look like unfinished or unrecognised backup material are shown separately and inertly, with the reason. The user can start a restore from any recognised backup, safety copy or pre-restore backup (Section 10.3): a preview shows what the backup holds compared with the current database, and an explicit confirmation is required. A pending restore, and what the last start found (applied, not applied, uncertain), are shown in a card with the actions that apply to it. Controls for automatic backups and retention appear as described in Section 10.3; controls for encryption appear only when the corresponding capability has been approved and implemented. The application never shows a control or a status for a function that does not exist.

## 9. Application Startup and Shutdown

### 9.1 Startup

The application opens on the Dashboard by default. The user may instead choose Registered files as the startup page in Settings; the choice applies at the next start, and Settings is never the startup page.

During startup, it should:

- Load locally stored registered-file records.
- Load trusted integrity baselines.
- Load the latest known file statuses.
- Display information about the most recent verification operation.

Startup must not automatically verify files.

It must not recalculate or replace trusted baselines.

Previously recorded MATCH statuses must not be presented as proof that files have been freshly verified during the current session.

If stored application data cannot be loaded safely, the application must report the problem rather than silently modifying or discarding existing data.

### 9.2 Controlled Shutdown

Users must be able to request application shutdown during active operations.

The application should stop active work at a safe checkpoint and preserve safely committed work.

If no safe checkpoint is available, the application must explain the situation and allow the user to continue the operation or attempt safe cancellation.

It must not force an unsafe shutdown that risks corrupting local application data.

A backup that is in progress when shutdown is requested is cancelled directly through the backup's thread-safe cancellation signal, which the window sets itself; it is not a command queued behind the running backup. The backup stops at its next safe step boundary and discards its own unpublished partial files, the database thread completes its current command and shuts down cleanly, and the application waits for the thread to terminate, using the existing shutdown warning if the wait is long. The application never forcibly terminates the database thread. If the backup had already been completely published when the cancellation arrived, the completed backup remains valid.

### 9.3 Basic Crash Recovery

The application must provide basic protection against interrupted operations caused by crashes or unexpected shutdowns.

On the next launch, it should:

- Detect incomplete operations where possible. For verification, this means reporting runs that have no end record as NO COMPLETION RECORDED, without startup writes and without guessing that they were interrupted (see Section 7.5).
- Preserve safely committed work.
- Avoid duplicate or inconsistent records.
- Report incomplete operations.
- Allow the user to start a new operation.

A backup interrupted by a crash or an unexpected shutdown leaves, at worst, an unpublished partial file or a backup file without a completed manifest. Neither is ever recognised as a valid backup.

Ordinary startup does not modify, repair, clean up or delete any backup file, partial file or manifest, and does not write to the backup destination. There are two separately governed exceptions, each described in Section 10.3 and neither a general startup cleanup:

- The mandatory pre-migration safety copy. When startup finds that a schema migration is required, the application creates a safety copy before the migration begins. It only adds new, uniquely named files in the dedicated safety-copy folder beside the database.
- Applying a pending restore that the user requested and confirmed. This happens before any window and before the database is opened, only while the application holds the exclusive restore/startup lock, and only through the steps and checks of Section 10.3. It adds a pre-restore backup, replaces the database file once, and removes only the application's own pending-restore and staging files.

Neither exception ever modifies, replaces or deletes an existing backup file, partial file or manifest, and neither authorises any other startup write.

Automatic resumption of interrupted operations is deferred.

## 10. Local Data Storage

The initial application must store its required data locally.

Locally stored information includes:

- Registered-file records.
- Trusted SHA-256 baselines.
- Verification history.
- Application settings.
- Persistent operation logs.
- Database backups (Section 10.2), stored in a destination the user configures.

The data must remain available between application sessions.

Normal application operation must not depend on an internet connection, online account, or cloud service.

### 10.1 Approved Storage Decisions

The following decisions were made during implementation design and are approved for the initial architecture:

- **Database technology:** SQLite, accessed through Python's standard-library `sqlite3` module. No additional dependency is required.
- **Location:** `%LOCALAPPDATA%\Hash-Helper\hash_helper.db`, a per-user location outside the repository and outside any registered file's location. The `HASH_HELPER_DATA_DIR` environment variable overrides the data folder, so testing can use isolated, disposable data directories.
- **File identity:** a registered file is identified by its selected path, normalized as `os.path.normcase(os.path.normpath(os.path.abspath(path)))`. Symbolic links and other redirections are not resolved: identity is based on the selected path, not on the path's target.
- **Atomic registration:** a registered-file record and its initial baseline are written in a single transaction, so a failed or interrupted registration leaves no partial or invalid record.
- **Baseline protection:** baselines are append-only. They are never updated or deleted, registered-file records are never deleted, and a file has at most one initial baseline. Baseline replacement remains unsupported in the initial version. Each baseline records its origin: `initial_registration` (created as part of the original authorized registration) or `explicit_later_creation` (created afterwards for an existing registration through a separate, explicitly authorized action).
- **Deferred initial baseline:** the initial baseline may be created at registration or later, for a registration that has none, always with explicit authorization and only after the file has been completely and reliably hashed. The later baseline is added to the existing registration in a single transaction; the registration record is unchanged, and an existing baseline is never replaced.
- **Schema versioning and migration:** the database records its schema version (currently 7: version 3 added the `explicit_later_creation` origin, version 4 added the verification history, version 5 added the activity log, version 6 widened the activity log's permitted categories to include `backup`, `recovery` and `retention`, rebuilding that one table with every entry preserved unchanged, and version 7 added a unique index that makes a recovery entry idempotent, at most one per event and request id). A supported older schema (version 2 or 3) is migrated only by defined migrations, one version at a time, each that runs in a single transaction, keeps every existing record unchanged (including each baseline's hash, timestamp, and origin), preserves the append-only protections, and leaves the database untouched if it fails or is interrupted. A new database is created directly at the current version. A database that is corrupt, unrecognized, structurally unexpected, or of any other unsupported (older or newer) version is reported to the user and left unmodified. A database is never reset, repaired, recreated, or replaced automatically.

- **Verification history:** insert-only, like baselines (the database rejects updating or deleting any history row). Four tables: runs, run targets, results, and run ends. Insert-only also holds under SQLite's REPLACE conflict resolution (which deletes a conflicting row without firing delete triggers): every key that could conflict is refused by an explicit insert trigger, and baselines and registered-file records are protected the same way against replacement (registration records are not otherwise made immutable). Each run's targets, the registered file and the exact baseline being checked, are recorded before any hashing, and composite foreign keys guarantee that a target's baseline belongs to the same registered file and that a result belongs to its run, file and baseline. A run end is written once and is final; a run with targets and no end record is a valid, recoverable state, never corruption. A MATCH or CHANGED result is accepted only if it agrees with the baseline that was checked. For each file, the latest verification attempt, the latest recorded result, and the latest definitive verification (MATCH, CHANGED, MISSING or INACCESSIBLE) are distinct, and an older definitive result is never presented as the outcome of a newer attempt. A stored result is a historical record of that moment, never proof of a file's current state. Multi-file verification (Verify Selected, Verify All Registered Files) uses one `multi_file` run: only files with a trusted baseline are eligible and the rest are reported as skipped with their reason; every eligible target is recorded, with its registration and baseline re-read, before any file is read; each file's result is committed on its own, with the last result committed together with the run's `completed` end; a result that cannot be saved ends the run as ABORTED once the database has been read back to confirm what it holds. Cancellation follows one rule for single-file and multi-file verification: a cancel (or window close) that arrives before a result's transaction begins wins and discards the unsaved result; once that transaction has begun it is allowed to finish, cancellation then only prevents further files from starting, and committed results are never rolled back.

- **Activity log (the operation log of Section 8.8):** a persistent, chronological, insert-only record of significant operations and how they ended, kept in one table, `activity_log` (schema 5; added by a defined, atomic 4 to 5 migration that only creates the table and its protections and writes nothing). Each entry has an id (the order of entries is the order of ids, never the clock), a UTC timestamp, a category (`registration`, `baseline`, `verification`, `error`, `backup`, `recovery`, `retention`), an event name, an outcome (`recorded`, `started`, `completed`, `cancelled`, `aborted`, `failed`, `not_confirmed`), a descriptive message fixed when it was written, and optional links to a registered file, a verification run and a path. The database rejects updating, deleting or replacing an entry, including under REPLACE conflict resolution. It is separate from the verification history, which keeps every per-file result and is never copied into the log; a run's entries link to the run, and the application opens the run's history from them. Entries that state a committed fact (a registration, a baseline created later, a verification run's start, and its completed, cancelled or aborted end) are written in the same transaction as that fact, so an entry exists exactly when the fact does; "completed" means the application finished and recorded the run, never that every file matched. Entries with no committed fact behind them (a registration or baseline that failed or could not be confirmed, a file that could not be read for registration, a batch registration's summary) are written separately and best effort: a failure to write one never changes or blocks the operation, and the application states how many events of the session could not be recorded. Backup, restore and retention operations are recorded here as described in Section 10.3. Discovery is not recorded, and no recovery entries are written (startup writes nothing; a run with no end record stays "No completion recorded", and the log shows only its start). If the database itself is failing, nothing can be logged. Retention, cleanup, deletion, export and advanced filtering remain deferred: the log grows without limit until an approved later design, and adding any of them would need its own approved migration.
- **Application settings:** stored outside the database, in `settings.json` in the same data folder as the database (derived from the database's location), read once at startup and written atomically when a setting changes. It holds only the preferences of Section 8.6 as implemented (hidden files in discovery, the startup page, the theme, the backup destination, and the automatic-backup switch and interval); no registration, baseline, history or log record is stored in it. A missing file is normal; a damaged one is reported and the defaults are used.

History retention and cleanup, log retention, cleanup and export, and any other storage architecture beyond these decisions remain deferred until the relevant work is designed and approved.

Reliable local storage and protection of existing records take priority.

The application should use safe data-writing practices to reduce the risk of accidental loss or corruption of its own stored data.

Database backup and recovery are described in Sections 10.2 to 10.4. The parts that are implemented and the parts that remain deferred are distinguished there.

### 10.2 Backup and Recovery: Established Requirements

The application must protect the user's records with database backups, without ever endangering the database, the registered files or the trusted history. The following are requirements of the product.

1. **Manual and automatic backups.** The user can create a backup of the application database at any time. The user can also configure automatic backups.
2. **Backup history and validation.** The application keeps a visible history of the backups it knows about and validates them. A backup is not treated as valid until it has been completely written and validated.
3. **Restoration with a preview and explicit confirmation.** The user can restore the database from a backup. Before anything is replaced, the application shows a preview of what the backup contains compared with the current database. The user must give explicit confirmation.
4. **Retention.** Backup retention is configurable. Cleanup of old backups is previewed first. The last valid backup is never deleted by cleanup.
5. **Destinations.** Backups can be stored in local folders, on removable storage, and in network locations the user can already reach through the file system.
6. **Encryption.** Backup encryption is configurable and optional.
7. **Offline operation.** Backup and recovery work entirely offline. No cloud service, account or internet connection is required or used.
8. **Preservation.** Backup and recovery preserve the database, the registered-file records, the trusted baselines and the verification history. They never create, replace or modify a trusted baseline and never rewrite verification history.
9. **Registered files are never touched.** Backup and recovery never modify, rename, move, delete or otherwise write to a registered file or its metadata. A backup contains records about files (paths, sizes, digests, history), never the files themselves.
10. **Interruption and shutdown.** Interrupted backup and recovery operations, and controlled shutdown during them, are handled safely as described in Sections 9.2 and 9.3. Existing backups and the live database are never left in a half-changed state.

### 10.3 Backup and Recovery: Approved Technical Decisions

**Status.** Implemented: pre-migration safety copies, manual backups, validation, sidecar manifests, backup listing, re-validation, restoration (requested in the running application and applied at the next start), and the Activity Log events for those operations. Also implemented: automatic backups at start-up (opt-in; the `automatic` kind), and retention cleanup (a preview and an explicitly confirmed, permanent deletion; the *Retention* decisions below). Not yet implemented, and deferred to later slices: backup encryption and multiple configured destinations. The decisions below cover both.

**Backup format.**
- A backup is a plain SQLite database file accompanied by a sidecar manifest file.
- The manifest is published only after the backup file has been completely written and validated. A backup file without a valid, completed manifest is not recognised as a valid backup.
- An existing backup file or manifest is never overwritten.

**Manifests and discovery.**
- A manifest is untrusted data, whoever wrote it. It is validated strictly: its format identifier, its manifest version, every required field and the type and range of each field. A manifest with a missing, duplicated, unexpected or mistyped field, or with an unsupported version, is not recognised.
- A manifest may name only a plain file name. A path, a directory component or a drive in a manifest is rejected, and no path taken from a manifest is ever followed. The backup file's location is determined from the directory being examined and the manifest's own file name, and the manifest's content must agree with it.
- Malformed, unsupported or inconsistent manifests are reported as unrecognised entries with the reason. They never stop discovery.
- Discovery and validation only read. They never modify, repair or delete an existing backup file or manifest.
- Only files that follow the application's naming for backup files, partial files and manifests are ever listed. Other files are ignored.

**Snapshot and cancellation.**
- The snapshot is taken with SQLite's backup API, executed through the database thread, which keeps exclusive ownership of the runtime SQLite connection.
- A running backup is cancelled through a thread-safe signal that it checks between steps (and within long checks), not through a command queued behind it. The same signal is used for user cancellation and for shutdown.
- Cancellation discards only the files that operation created. Once the backup and its manifest have been published, cancellation has no effect and the backup stands.

**Validation.**
- Every backup is validated against its own actual schema version, after its SQLite header has been read directly from the file and found to be the rollback-journal format (a WAL-mode or otherwise unexpected candidate is refused before SQLite opens it, since opening it could create extra files beside it): database integrity, foreign-key consistency, that the schema version is a supported one, that the tables and protections expected for that version are present, that the version agrees with its manifest, and its SHA-256 digest and size.
- A backup that is valid for its own older schema is a valid backup. Whether it is also compatible with the currently running application is reported separately: a backup at the current schema version can be used as it is, an older supported schema would be upgraded by the normal migration when it is used, and a newer or unsupported schema is rejected.
- Validation never modifies a backup or its manifest.
- These checks establish that a backup is intact and internally consistent. They are not proof of authenticity: the digest and the manifest do not protect against deliberate modification by someone who can write to the destination, and the application does not claim tamper resistance.

**Pre-migration safety copies.**
- Before any schema migration can modify the database, the application creates a safety copy and validates it against the database's own schema. This is mandatory and independent of any automatic-backup setting.
- Safety copies are stored in a dedicated local folder, `pre-migration-backups`, beside the database. They are never stored in the configured destination, and their creation never depends on it.
- If the safety copy cannot be created and validated, the migration does not run and the database is left untouched.
- The Backup area lists them separately from ordinary backups (Section 8.9).

**Restoration.**
- A restore is requested in the running application: a recognised backup of any kind (ordinary, pre-migration or pre-restore) is validated again, the user sees a preview (the backup's facts, current and backup record counts and newest dates, and what restoring replaces) and gives an explicit confirmation. Only then is a small pending-restore file written; nothing else changes. The request can be withdrawn until it begins to be applied. A retry after a restore that was not applied is a new request with a new request id, never the old one.
- It is applied at the next start, before any window and before the database is opened. The steps are: re-validate the marker and backup from scratch; recover the live database through SQLite and require that no `-journal`, `-wal` or `-shm` file is beside it (a stray one is reported, never deleted); make the mandatory pre-restore backup (kept in `pre-restore-backups` beside the database, independent of the destination) and require it to be the same pages as the exact database state that is about to be replaced (the live file is hashed before and after, and must not change while it is made); stage a verified byte copy of the backup beside the database and validate it; then take a deny-write handle on the live database (below), re-check everything under it, and replace the database file with a single atomic, handle-based replacement while no SQLite connection is open; verify that the live file is byte-identical to the backup; record the result before the database is opened and only then release the handles. If the safety backup fails, or anything it relies on changes, the restore stops and the live database is not replaced.
- **No lost commits from other programs.** From the first final check until the replacement has been verified, the restore holds a native Windows handle on the live database that others may not write through (read access, sharing read and delete only). While it is held, no other process can open the file for writing, SQLite included, so nothing can be committed between the final checks and the replacement; a program that already has the file open for writing makes the restore stop (after a short wait, about three seconds) as not applied, with the live database unchanged. A commit made before the handle is taken either lands in the pre-restore backup (it was made before the backup was copied) or changes the live file after it, which the hash comparison detects: the restore is then not applied and the commit stays in the live database. Every commit that SQLite acknowledged is therefore either in the pre-restore backup (applied) or still in the live database (not applied); none can disappear between the two. The staged copy is moved over the live name through a second handle (`SetFileInformationByHandle`, `FileRenameInfoEx` with replace-if-exists and POSIX semantics), which Windows allows over a file that is open without write sharing, and both handles stay held across the checks, the replacement, the verification and the recording of the result. **Requirements: Windows 10 version 1709 or later and an NTFS volume.** Where that replacement is not supported the restore refuses (not applied, reason `replace_unsupported`); it never falls back to an ordinary `os.replace` or rename, and nothing is replaced. Any other failure of the replacement is classified by evidence: not applied only if the live database is demonstrably unchanged, otherwise uncertain.
- Cancellation is possible until the last check before the replacement and ends the restore with the database unchanged; once the replacement begins it is not cancellable. A crash at any point is recovered at the next start: whether the replacement happened is decided by the SHA-256 of the live file against the recorded old database and the backup, never by a flag.
- The outcome is one of four: applied now; already applied (an earlier interrupted start had completed it); not applied (the live database is provably unchanged, with a fixed reason code); or uncertain (the evidence does not decide it). When the outcome is uncertain, no Hash-Helper instance opens the database until the user has explicitly acknowledged it. Nothing is ever retried automatically. The pending-restore file stays until the user acknowledges the result.
- The restore changes only the database file: no registered file, no backup file and no manifest is ever modified, and no backup is deleted.

**The restore/startup lock.**
- Every instance takes part in an application-wide lock protocol before it opens the database. It uses real operating-system file locks (`LockFileEx`) on a separate `hash_helper.lock` file beside the database, with two regions: a gate, held shared by an instance while it starts up and exclusively by the instance applying a restore, and a presence lock, held shared by every running instance for its whole life.
- An instance takes the gate shared, inspects the pending-restore file before it takes presence or opens SQLite, and, if there is nothing to apply, takes presence shared, opens the database and releases the gate. If there is something to apply it releases the shared gate, takes the gate exclusively, then takes presence exclusively, which no running instance allows (the request is then deferred, not failed, and stays pending), re-reads the file, and applies the restore only while holding both. Afterwards presence is downgraded to shared while the gate is still held exclusively, and the gate is released once the instance has opened the database.
- The lock never involves an SQLite connection, so it cannot prevent the database file from being replaced. The operating system releases every lock when the process ends, however it ends. Between releasing the shared gate and obtaining it exclusively another instance may start up; that is harmless, because safety rests on exclusive presence.
- Limit: if the data folder is on a network share, how reliably these locks are honoured depends on the file server (SQLite has the same caveat). The SQLite exclusive probe, the hash comparisons, the deny-write handle and Windows refusing to replace an open file remain as further protection.
- Limits of the deny-write handle: it excludes writers that open the file through the normal Windows path, which is how SQLite and every ordinary program do. It cannot stop a program running with backup privileges, or one that wrote to the file before the handle was taken, which the hash comparisons catch instead. Antivirus or indexing software that has the file open without sharing delete can make the replacement refuse; that ends as not applied, the database unchanged, and a retry is a new request.

**Automatic backups.**
- Automatic backups are scheduled at application startup only, once per start, and are **off until the user turns them on** (Settings). They use the one configured destination and need no other configuration.
- An automatic backup is a normal backup of its own kind, `automatic` (file names `HashHelper-backup-automatic-...`; manifest kind `automatic`). It is made by the same procedure as a manual one and is validated and published in the same way (backup file first, manifest last, validated before it is published); it is not a weaker form. Existing manual backups and manifests are unchanged. Both kinds are listed in the destination, labelled, and can be validated and restored.
- The default interval is seven days (1 to 90 can be chosen). It is counted from the newest automatic backup in the **currently configured destination** that passes full validation at that moment. A backup that was moved or deleted, that no longer validates, that is dated in the future, or that is a manual backup, does not count; so a failed, cancelled or skipped attempt, which publishes nothing, can never reset the interval. A backup counts only after it has been published and validated.
- The check reads the destination off the user-interface thread and never delays the start. If the destination is missing or unavailable, or none is chosen, the attempt is skipped: no folder picker, no other location, no waiting. The skip is recorded in the Activity Log (event `backup.automatic_skipped`, which is separate from a created or failed backup) and shown on the Backup page, and the next start reconsiders it.
- No competing operation is queued: if another operation is running when a backup is due, the attempt is skipped and reported, and the next start reconsiders it. It never runs while a restore is pending, deferred or uncertain, or while the pending-restore file cannot be read; in those cases it makes nothing and records no entry, because the database may be about to be replaced.
- No automatic backup is made on exit. Automatic scheduling never deletes anything and never triggers retention or any cleanup.
- The created, failed and cancelled outcomes use the ordinary backup events, worded as automatic backups. Recording is best effort: a failure to write an entry never changes the outcome of the backup.
- The Backup page shows whether automatic backups are on, the interval, the last valid automatic backup and when the next is due, and what this session's attempt did (created, skipped with the reason, failed or cancelled).

**Retention.** (Implemented: preview and explicitly confirmed cleanup.)
- Two limits are configurable in Settings: the number of newest valid backups to always keep (`retention_keep_count`, 1 to 1000, default 10) and the age below which a backup is always kept (`retention_keep_days`, 1 to 3650, default 90). There is no on/off switch: cleanup exists only as the user's explicit request.
- A backup is **eligible** only if it is valid, strictly older than the age limit, and outside the newest `retention_keep_count` valid backups. Manual and automatic backups are ranked together by creation time (ties by name). The newest valid backup is always kept, every young valid backup is kept, a future-dated backup counts as young, an invalid backup is never deleted and takes no slot, and a backup that a restore marker refers to is kept.
- **Scope.** Only recognised `manual` and `automatic` backups (and their manifests) directly in the configured destination. Never a pre-migration or pre-restore safety copy, and never an unrecognised, incomplete, orphan or partial file; there is no recursion and no link following. A cleanup is refused as a whole while a restore is pending, deferred or uncertain, or the restore marker cannot be read, and when the destination holds more than 5000 candidates.
- **Preview, then confirmation.** *Review cleanup…* (Backup page) opens a read-only preview, planned on a worker thread with progress and Cancel: what would be deleted (name, type, created, size, age), a collapsible list of what is kept and why, a warning that deletion is permanent and not moved to the Recycle Bin, and a confirmation check box. The delete button is disabled until the box is ticked and is never the default button; Cancel is. The preview is **advisory**: it takes no locks.
- **Execution** is one exclusive operation on a worker thread and cannot start while another operation runs. It first makes this process the **only instance**: it takes the start-up gate exclusively without waiting, releases its own shared presence and takes presence exclusively; on any failure it restores the shared presence before it releases the gate and reports that another Hash-Helper window or process is running. Because a restore request can be made only by a running instance, none can become pending while the cleanup holds the locks. It re-reads the restore marker under the locks, then **pins every candidate's manifest and backup file (read access, share read) before it validates or ranks anything**; a candidate that cannot be pinned, or is not an ordinary single file, stops the run with nothing deleted. It re-plans from scratch under the pins and intersects the result with the confirmed preview. That **eligible list is fixed**: it is never recomputed, so a backup that appears later can never change what is deleted.
- **Deletion, per backup, oldest first.** The planning pins of that backup are closed and delete-capable handles are opened (a sharing violation is retried briefly, then the run stops). Identity, size, link count, not-a-reparse-point, final path and SHA-256 are verified against the plan; then the manifest and the backup are deleted **through the verified handles** (the POSIX delete semantics where available, the classic disposition as a fallback, never a deletion by path). The manifest goes first, so a failure between the two leaves an inert orphan backup, never a manifest without its backup; a failure before the manifest deletion deletes nothing. Before each deletion, a backup or manifest name that did not exist at planning stops the cleanup (the partial result is reported; there is no re-plan). A candidate that appears after the last check is harmless. A directory handle guards the destination's path identity only; it cannot stop files being created there.
- The cleanup stops at the first error, can be cancelled between backups only, and reports exactly what was deleted, what failed and what was left. Every handle and lock is released on every exit path (shared presence before the gate).
- **Limits (documented, not hidden).** Deletion is permanent. Another instance cannot be started to interfere (it waits for the gate; the waiting text says a cleanup may be running), but a program that ignores the locks and shares delete access, a privileged actor, an antivirus or indexer holding a file (the run stops), and a file system other than NTFS (network shares, FAT, exFAT: not verified) are outside what the application can guard against. The destination should not be shared with other programs that write to it during a cleanup.
- **Activity log.** One `retention.backup_deleted` entry per deleted backup and one `retention.cleanup_finished` summary (completed, cancelled or failed), recorded best effort: a failure to write an entry never changes the outcome.

**Destinations.**
- Initially one destination is configured. It can be a local folder, a removable-storage folder or a network folder reachable through the file system.
- Availability and write access are validated whenever an operation uses the destination.
- The user is warned when the destination is on the same drive as the database, since that protects against corruption but not against loss of the drive.
- The design must not prevent a later extension to several destinations.

**Activity log.**
- Backup and recovery operations are recorded in the persistent Activity Log: successful and failed backup attempts, validation, restore requests and outcomes, and retention actions. Each is recorded when the corresponding capability is implemented. Implemented: backup created, failed and cancelled (manual or automatic), an automatic backup that was due but skipped, validation passed and failed, the pre-migration safety copy, the restore events (requested, applied, not applied, uncertain, and a withdrawn request), and the retention events (a backup deleted, and the cleanup's summary).
- Entries describe backup operations. A backup entry never states the outcome of a migration, and the Activity Log has no migration-outcome event.
- A pre-migration safety copy is recorded best effort after the migration has succeeded, because the database it was made from cannot yet hold backup entries. If the migration fails, the validated safety copy and its manifest remain, without an Activity Log entry.
- Writing an entry never decides whether a backup or a migration proceeds, and a failure to write one never invalidates a completed backup or compromises a migration.
- Restore events are recorded at most once per event and request id: the request id is the entry's detail and the database refuses a repeat, so a restart or a second instance cannot duplicate them. They are best effort and never decide an outcome.
- The request event is recorded in the database that a successful restore then replaces, so it does not survive the restore (the pre-restore backup still holds it). The applied, not-applied and uncertain events are recorded in the database in use after the start; nothing can be recorded when the outcome is uncertain, because the database is not opened.
- Passphrases and other secrets are never recorded.
- Because the log is part of the database being backed up, a backup contains the entries made before it was taken and not the entry describing itself.

**Encryption.**
- Encryption is an optional feature, implemented in a separate slice after its own focused security design and explicit approval.
- No cipher, key-derivation function, parameters or dependency is selected by this document.

### 10.4 Backup and Recovery: Decisions Not Yet Made

The following are deliberately unresolved and must not be assumed:

- The encryption algorithm, key-derivation function and its parameters, how a passphrase or key is supplied, whether a key can be recovered, and any dependency needed.
- The behaviour for several destinations.
- How network locations that are slow or intermittently unreachable are handled beyond reporting the failure.

## 11. Technical Direction

The initial technical direction is:

- Operating system: Windows.
- Programming language: Python.
- Desktop interface: PySide6 as the preferred candidate, subject to technical validation.
- Integrity algorithm: SHA-256.
- Local storage: SQLite through Python's standard library (see Section 10.1).
- Version control: Local Git repository.
- Testing: Automated tests wherever practical, using synthetic files and disposable test environments.

These are initial technical preferences, not a complete architectural specification.

Detailed implementation decisions should be made when the relevant development work requires them.

## 12. Dependencies and Environment

Dependencies should be kept to a minimum.

The Python standard library should be preferred wherever practical.

Any proposed external dependency should have a clear technical purpose and justification.

Introducing or installing dependencies requires explicit user approval.

Development tools must not independently install, remove, or modify dependencies or make consequential changes to the development environment without authorization.

## 13. Testing and Verification of Implementation

Automated tests should be written wherever practical.

Manual testing should supplement automated tests when appropriate.

Testing must use synthetic files, temporary directories, disposable databases, and deliberately constructed test scenarios.

The user's actual music library and production data must never be used for development or testing.

Claude may select and run additional relevant tests within an approved task, provided they respect all established safety requirements.

Claude may investigate and fix test failures within the approved task scope.

Relevant tests must be rerun after corrections.

Testing reports must accurately describe:

- Tests actually executed.
- Their actual results.
- Any unresolved failures.
- Testing limitations.
- Functionality that could not reasonably be automated.

Tests must never be reported as passing unless they were actually executed and passed.

## 14. Development and Growth Strategy

Hash-Helper will be developed through small, independently reviewable increments.

The project should begin with its essential file-integrity workflow and expand only when additional functionality has a clear purpose.

Development should prioritize:

- Correctness.
- Safety.
- Reliability.
- Understandable behavior.
- Maintainable implementation.
- Appropriate automated testing.

Avoid unnecessary complexity, speculative features, and premature architectural decisions.

Potential future functionality may be considered as the project develops.

Future possibilities are not automatically part of the initial implementation scope.

Previous project specifications and decisions may be consulted as historical reference material, but they do not automatically impose requirements on the new implementation.

### 14.1 Deferred Functionality

The following functionality is outside the initial implementation scope unless explicitly approved later:

- Trusted-baseline replacement.
- Duplicate-content detection and grouping.
- Automatic file-relocation detection and path updates.
- Registered-file removal and archival management.
- Scheduled or automatic verification.
- Automatic resumption of interrupted operations.
- Advanced filtering and sorting.
- Advanced analytics and charts.
- Verification report exports.
- Advanced operation-log filtering and exports.
- Windows desktop notifications.
- Advanced settings and configuration.
- Backup encryption and multiple backup destinations. (Manual and automatic backup, validation, pre-migration safety copies, backup listing, restoration and retention cleanup are implemented; see Section 10.3.)
- Database architecture beyond what is necessary for the initial implementation.
- Online update checking and update management.
- Windows installer and portable distribution packaging.

Deferring a feature does not prohibit discussing or planning it later. It simply means the feature must not be assumed to be part of the approved initial implementation.

## 15. Updates and Distribution

The initial version must display its installed application version.

Internet update checking, downloading, and installation are not required.

Update management is deferred.

Windows packaging and distribution decisions are also deferred until the application reaches an appropriate level of stability.

No particular installer or portable-package model is currently mandated.

## 16. Project Authority and Decision-Making

The user is the project owner and final decision-maker.

Claude Code Pro with Sonnet is the primary implementation environment.

ChatGPT may assist with planning, requirements clarification, implementation review, and continuity.

Claude may make routine technical and implementation decisions independently within the scope of an explicitly approved task.

Explicit user approval is required before material changes to:

- Project scope.
- Architecture.
- Dependencies.
- Safety requirements.
- Established project requirements.
- Other consequential decisions outside existing authorization.

Claude must not independently approve its own work or advance to another development task without authorization.

If instructions conflict, appear inconsistent, or remain ambiguous, Claude must stop and ask the user for clarification rather than guessing or selecting an interpretation independently.

Development approval, Git procedures, and documentation-maintenance rules are established in DEVELOPMENT_WORKFLOW.md.