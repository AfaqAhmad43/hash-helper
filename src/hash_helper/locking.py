"""The application-wide restore/startup lock: real operating-system file locks, nothing a marker file could fake.

A zero-byte ``hash_helper.lock`` file beside the database carries two single-byte regions locked with Windows ``LockFileEx``
(through the standard library's ``ctypes``; the application is Windows-only, and no dependency is added):

* **gate** (byte 0): held SHARED by every instance while it starts up (it opens the database only while holding it), and
  EXCLUSIVELY by the instance that is applying a pending restore, from before the first step until the restore decision has
  been recorded and its own first open of the database is done.
* **presence** (byte 1): held SHARED by every running instance for its whole life. A restore may only be applied while its
  applier holds presence EXCLUSIVELY, which is impossible while any other instance is alive.

The operating system releases every lock when the process ends, however it ends, so a crash never leaves one behind. The lock
file is a different file from the database: no SQLite connection is involved, and the locks never get in the way of replacing
the database file. Locks are per file handle, so two lock objects (even in one process) conflict exactly as two processes do.

Limit: if the data folder is on a network share, how reliably these locks are honoured depends on the file server (SQLite has
the same caveat). The SQLite exclusive probe, the hash re-checks and Windows refusing to replace an open file stay as further
protection.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import msvcrt
import os
import time
from pathlib import Path
from typing import Callable

LOCK_FILE_NAME = "hash_helper.lock"
GATE, PRESENCE = 0, 1  # the byte offsets of the two regions

_LOCKFILE_FAIL_IMMEDIATELY = 0x1
_LOCKFILE_EXCLUSIVE_LOCK = 0x2
_ERROR_LOCK_VIOLATION = 33
_ERROR_IO_PENDING = 997

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)


class _OVERLAPPED(ctypes.Structure):
    _fields_ = [
        ("Internal", ctypes.c_void_p), ("InternalHigh", ctypes.c_void_p), ("Offset", wt.DWORD), ("OffsetHigh", wt.DWORD),
        ("hEvent", wt.HANDLE),
    ]


_kernel32.LockFileEx.argtypes = [wt.HANDLE, wt.DWORD, wt.DWORD, wt.DWORD, wt.DWORD, ctypes.POINTER(_OVERLAPPED)]
_kernel32.LockFileEx.restype = wt.BOOL
_kernel32.UnlockFileEx.argtypes = [wt.HANDLE, wt.DWORD, wt.DWORD, wt.DWORD, ctypes.POINTER(_OVERLAPPED)]
_kernel32.UnlockFileEx.restype = wt.BOOL


class LockFile:
    """The lock file and its two regions. Every operation is non-blocking (it reports whether it got the lock)."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._file = open(self.path, "a+b", buffering=0)  # created if missing, never truncated, never deleted
        self._handle = msvcrt.get_osfhandle(self._file.fileno())
        self.held: dict[int, str | None] = {GATE: None, PRESENCE: None}  # region -> "shared" | "exclusive" | None

    def try_lock(self, region: int, exclusive: bool) -> bool:
        if self.held[region] is not None:
            raise RuntimeError("this region is already held by this lock object; release it first")
        overlapped = _OVERLAPPED()
        overlapped.Offset = region
        flags = _LOCKFILE_FAIL_IMMEDIATELY | (_LOCKFILE_EXCLUSIVE_LOCK if exclusive else 0)
        if _kernel32.LockFileEx(self._handle, flags, 0, 1, 0, ctypes.byref(overlapped)):
            self.held[region] = "exclusive" if exclusive else "shared"
            return True
        error = ctypes.get_last_error()
        if error in (_ERROR_LOCK_VIOLATION, _ERROR_IO_PENDING):
            return False
        raise OSError(error, f"the lock file could not be locked (Windows error {error})")

    def unlock(self, region: int) -> None:
        if self.held[region] is None:
            return
        overlapped = _OVERLAPPED()
        overlapped.Offset = region
        if not _kernel32.UnlockFileEx(self._handle, 0, 1, 0, ctypes.byref(overlapped)):
            raise OSError(ctypes.get_last_error(), "the lock file could not be unlocked")
        self.held[region] = None

    def close(self) -> None:
        """Release everything (closing the handle does it; the operating system does the same if the process dies)."""
        for region in (GATE, PRESENCE):
            self.held[region] = None
        try:
            self._file.close()
        except OSError:
            pass


# A wait callback is called between attempts while a lock is busy. It returns False when the user chose to stop waiting.
Wait = Callable[[], bool]


def sleep_wait(seconds: float = 0.25) -> bool:
    time.sleep(seconds)
    return True


class StartupLocks:
    """The startup protocol's locks for one instance. See ``restore.startup`` for the sequence that uses them."""

    def __init__(self, data_dir: str | os.PathLike[str]) -> None:
        self.file = LockFile(Path(data_dir) / LOCK_FILE_NAME)

    # -- acquiring ----------------------------------------------------------------------------------------------------------------

    def _acquire(self, region: int, exclusive: bool, wait: Wait | None) -> bool:
        while True:
            if self.file.try_lock(region, exclusive):
                return True
            if wait is None or not wait():
                return False

    def gate_shared(self, wait: Wait | None = None) -> bool:
        return self._acquire(GATE, False, wait)

    def gate_exclusive(self, wait: Wait | None = None) -> bool:
        return self._acquire(GATE, True, wait)

    def presence_shared(self) -> bool:
        return self.file.try_lock(PRESENCE, False)

    def presence_exclusive(self) -> bool:
        return self.file.try_lock(PRESENCE, True)

    # -- changing and releasing -----------------------------------------------------------------------------------------------------

    def release_gate(self) -> None:
        self.file.unlock(GATE)

    def release_presence(self) -> None:
        self.file.unlock(PRESENCE)

    def downgrade_presence(self) -> None:
        """Exclusive presence -> shared. Only while holding the gate EXCLUSIVELY: nobody else can take the gate (and so nobody
        can start up) in between, and nobody else holds presence, so the hand-over cannot be raced."""
        if self.file.held[GATE] != "exclusive" or self.file.held[PRESENCE] != "exclusive":
            raise RuntimeError("downgrading needs the gate and presence held exclusively")
        self.file.unlock(PRESENCE)
        if not self.file.try_lock(PRESENCE, False):
            raise OSError("presence could not be re-taken shared while the gate was held exclusively")

    def holds(self) -> dict[str, str | None]:
        return {"gate": self.file.held[GATE], "presence": self.file.held[PRESENCE]}

    def close(self) -> None:
        self.file.close()
