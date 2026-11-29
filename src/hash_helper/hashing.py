"""Read-only SHA-256 hashing of a single file.

Files are opened in binary read-only mode and read in fixed-size chunks, so
memory use does not depend on file size. Nothing here writes to, renames, or
otherwise alters the file being hashed, and no records of any kind are kept.
"""

from __future__ import annotations

import hashlib
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

DEFAULT_CHUNK_SIZE = 1024 * 1024  # 1 MiB

# Called as progress_callback(bytes_read, total_bytes) after each chunk.
ProgressCallback = Callable[[int, int], None]
# Called between chunks; return True to cancel the operation.
CancelCheck = Callable[[], bool]


class HashingError(Exception):
    """The file could not be hashed reliably. ``str(error)`` is user-readable."""


class HashingCancelled(Exception):
    """The caller cancelled the operation before hashing completed."""


@dataclass(frozen=True)
class HashResult:
    path: Path
    size: int
    sha256: str  # lowercase hexadecimal digest


def hash_file(
    path: str | os.PathLike[str],
    *,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
    progress_callback: ProgressCallback | None = None,
    cancel_check: CancelCheck | None = None,
) -> HashResult:
    """Return the SHA-256 digest of the complete contents of ``path``.

    Raises HashingError if the file is missing, inaccessible, not a regular
    file, unreadable, or appears to change while being read (so no digest is
    returned that might not describe a consistent file). Raises
    HashingCancelled if ``cancel_check`` returns True between chunks.

    Change detection is best effort: the file's size and nanosecond
    modification time are compared before and after reading, and the path is
    checked to still refer to the same file where the OS provides file
    identity. A modification that leaves the timestamp unchanged (for example
    one whose timestamp is deliberately restored, or that falls within the
    filesystem's timestamp granularity) cannot be detected this way.
    """
    if chunk_size <= 0:
        raise ValueError("chunk_size must be positive")

    file_path = Path(path)
    if file_path.is_dir():
        raise HashingError(f"Not a file (it is a folder): {file_path}")
    try:
        with open(file_path, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise HashingError(f"Not a regular file: {file_path}")
            expected_size = info.st_size

            digest = hashlib.sha256()
            bytes_read = 0
            if progress_callback:
                progress_callback(0, expected_size)
            while True:
                if cancel_check and cancel_check():
                    raise HashingCancelled()
                chunk = handle.read(chunk_size)
                if not chunk:
                    break
                digest.update(chunk)
                bytes_read += len(chunk)
                if progress_callback:
                    progress_callback(bytes_read, expected_size)

            after = os.fstat(handle.fileno())
            if (
                bytes_read != expected_size
                or after.st_size != expected_size
                or after.st_mtime_ns != info.st_mtime_ns
                or _path_refers_elsewhere(file_path, info)
            ):
                raise HashingError(
                    "The file changed while it was being read, so no hash was produced."
                )
    except HashingError:
        raise
    except FileNotFoundError:
        raise HashingError(f"File not found: {file_path}") from None
    except PermissionError:
        raise HashingError(f"Access denied: {file_path}") from None
    except OSError as exc:
        raise HashingError(f"Could not read {file_path}: {exc.strerror or exc}") from exc

    return HashResult(path=file_path, size=bytes_read, sha256=digest.hexdigest())


def _path_refers_elsewhere(path: Path, opened: os.stat_result) -> bool:
    """True if ``path`` is gone or no longer names the file that was opened."""
    try:
        current = os.stat(path)
    except OSError:
        return True
    if opened.st_ino and current.st_ino:  # identity is not available everywhere
        return (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino)
    return False
