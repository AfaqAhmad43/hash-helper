"""Recursive, observational discovery of the ordinary files under one folder.

Discovery only LISTS a folder tree. It never opens or reads a file, never
calculates a hash, never writes anything, and never registers anything:
``discover`` is built on ``os.scandir``, which returns names and metadata
without opening the files.

Traversal safety:

* Symbolic links, junctions and every other Windows reparse point are never
  followed: they are reported as skipped. Reparse points are detected from the
  file attributes (not only "is it a symlink"), so junctions and similar
  redirections are caught. Files that are reparse points (for example
  cloud-storage placeholders) are skipped too, and the report says so.
* Nothing is ever entered unless it is a real directory found inside the
  folder being scanned, so the scan cannot leave the selected folder.
* A set of already-visited directories guards against any circular structure.
* An unreadable directory or file is reported and skipped; the scan carries on
  with everything else.
"""

from __future__ import annotations

import os
import stat
import time
from dataclasses import dataclass, field
from typing import Callable

# Outcomes shown in the preview.
FOUND = "Found"
SKIPPED_LINK = "Skipped: link or reparse point"
SKIPPED_DIRECTORY = "Skipped: folder not accessible"
SKIPPED_FILE = "Skipped: file not accessible"
SKIPPED_GONE = "Skipped: disappeared during the scan"
SKIPPED_NOT_ORDINARY = "Skipped: not an ordinary file"
SKIPPED_CIRCULAR = "Skipped: folder already visited (circular)"

CancelCheck = Callable[[], bool]
# progress(files_found, folders_scanned, current_folder)
ProgressCallback = Callable[[int, int, str], None]
_PROGRESS_INTERVAL_SECONDS = 0.1


@dataclass(frozen=True)
class DiscoveredFile:
    name: str
    path: str  # full path
    size: int
    details: str  # accessibility information taken from file attributes


@dataclass(frozen=True)
class SkippedEntry:
    path: str
    outcome: str  # one of the SKIPPED_* outcomes
    details: str


@dataclass
class DiscoveryResult:
    root: str
    files: list[DiscoveredFile] = field(default_factory=list)
    skipped: list[SkippedEntry] = field(default_factory=list)
    folders_scanned: int = 0
    hidden_skipped: int = 0  # hidden entries left out because hidden files were not requested
    cancelled: bool = False
    error: str | None = None  # the whole scan could not start (e.g. the folder is a link)


def is_redirection(info: os.stat_result) -> bool:
    """True for a symbolic link, junction or any other reparse point.

    The Windows file attributes are checked in addition to the mode bits,
    because a junction is not reported as a symbolic link.
    """
    if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        return True
    return stat.S_ISLNK(info.st_mode)


def is_hidden(name: str, info: os.stat_result) -> bool:
    """Windows: the Hidden attribute. Elsewhere: a leading dot."""
    attributes = getattr(info, "st_file_attributes", None)
    if attributes is not None:
        return bool(attributes & stat.FILE_ATTRIBUTE_HIDDEN)
    return name.startswith(".")


def file_details(info: os.stat_result) -> str:
    """Accessibility information from attributes only. Whether a file can really
    be read is established when it is opened, which discovery never does."""
    attributes = getattr(info, "st_file_attributes", 0)
    notes = []
    if attributes & stat.FILE_ATTRIBUTE_READONLY:
        notes.append("read-only attribute")
    if attributes & stat.FILE_ATTRIBUTE_HIDDEN:
        notes.append("hidden")
    if attributes & stat.FILE_ATTRIBUTE_SYSTEM:
        notes.append("system file")
    return ", ".join(notes) if notes else "No restrictions reported"


def _identity(info: os.stat_result) -> tuple[int, int] | None:
    return (info.st_dev, info.st_ino) if info.st_ino else None  # not available on every filesystem


def discover(
    root: str | os.PathLike[str],
    *,
    include_hidden: bool = False,
    cancel_check: CancelCheck | None = None,
    progress_callback: ProgressCallback | None = None,
) -> DiscoveryResult:
    """List the ordinary files under ``root``, recursively and read-only."""
    root_path = os.path.abspath(root)
    result = DiscoveryResult(root=root_path)

    try:
        root_info = os.stat(root_path, follow_symlinks=False)
    except FileNotFoundError:
        result.error = "The folder was not found."
        return result
    except OSError as exc:
        result.error = f"The folder could not be accessed: {exc.strerror or exc}."
        return result
    if is_redirection(root_info):
        result.error = (
            "The selected folder is a symbolic link, junction or reparse point. Discovery never "
            "follows these, so choose the real folder instead."
        )
        return result
    if not stat.S_ISDIR(root_info.st_mode):
        result.error = "The selected path is not a folder."
        return result

    visited: set[tuple[int, int]] = set()
    root_identity = _identity(root_info)
    if root_identity:
        visited.add(root_identity)

    last_progress = 0.0

    def report(current: str) -> None:
        nonlocal last_progress
        if progress_callback is None:
            return
        now = time.monotonic()
        if now - last_progress >= _PROGRESS_INTERVAL_SECONDS:
            last_progress = now
            progress_callback(len(result.files), result.folders_scanned, current)

    pending = [root_path]
    while pending:
        if cancel_check and cancel_check():
            result.cancelled = True
            break
        directory = pending.pop()
        try:
            with os.scandir(directory) as iterator:
                entries = sorted(iterator, key=lambda e: e.name.lower())
        except FileNotFoundError:
            result.skipped.append(SkippedEntry(directory, SKIPPED_GONE, "The folder disappeared."))
            continue
        except OSError as exc:
            result.skipped.append(SkippedEntry(directory, SKIPPED_DIRECTORY, exc.strerror or str(exc)))
            continue
        result.folders_scanned += 1
        report(directory)

        subdirectories: list[str] = []
        for entry in entries:
            if cancel_check and cancel_check():
                result.cancelled = True
                break
            try:
                _examine(entry, include_hidden, result, subdirectories, visited)
            except FileNotFoundError:
                result.skipped.append(SkippedEntry(entry.path, SKIPPED_GONE, "The entry disappeared."))
            except OSError as exc:
                result.skipped.append(SkippedEntry(entry.path, SKIPPED_FILE, exc.strerror or str(exc)))
        if result.cancelled:
            break
        pending.extend(reversed(subdirectories))  # keep a stable, alphabetical depth-first order
    if progress_callback:
        progress_callback(len(result.files), result.folders_scanned, root_path)
    return result


def _examine(
    entry: os.DirEntry,
    include_hidden: bool,
    result: DiscoveryResult,
    subdirectories: list[str],
    visited: set[tuple[int, int]],
) -> None:
    # lstat-style metadata: never follows a link, and (on Windows) comes from the
    # directory listing without opening the file.
    info = entry.stat(follow_symlinks=False)

    # Redirections first, using every signal available, before anything else is decided.
    is_junction = getattr(entry, "is_junction", None)  # only on Python 3.12+; the attributes still catch junctions
    if is_redirection(info) or entry.is_symlink() or (is_junction is not None and is_junction()):
        tag = getattr(info, "st_reparse_tag", 0)
        detail = f"Not followed (reparse tag 0x{tag:08X})" if tag else "Not followed (symbolic link or junction)"
        result.skipped.append(SkippedEntry(entry.path, SKIPPED_LINK, detail))
        return

    if not include_hidden and is_hidden(entry.name, info):
        result.hidden_skipped += 1
        return

    if stat.S_ISDIR(info.st_mode):
        identity = _identity(info)
        if identity and identity in visited:
            result.skipped.append(SkippedEntry(entry.path, SKIPPED_CIRCULAR, "This folder was already scanned."))
            return
        if identity:
            visited.add(identity)
        subdirectories.append(entry.path)
    elif stat.S_ISREG(info.st_mode):
        result.files.append(DiscoveredFile(entry.name, entry.path, info.st_size, file_details(info)))
    else:
        result.skipped.append(SkippedEntry(entry.path, SKIPPED_NOT_ORDINARY, "Not a regular file or folder."))
