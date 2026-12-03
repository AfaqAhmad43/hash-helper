"""Native Windows file handles for the restore's final replacement (standard-library ``ctypes`` only; no dependency).

Why this exists: between its last check and the replacement, the restore must be sure that no other process can write to the
live database file. A *deny-write handle* does that: a handle opened with read access and a sharing mode that does not include
write. While it is held, nobody can open the file for writing (SQLite included), and anyone who already has it open for writing
makes the open fail. The staged copy is then moved over the live name through a handle (``FileRenameInfoEx`` with
``FILE_RENAME_FLAG_REPLACE_IF_EXISTS | FILE_RENAME_FLAG_POSIX_SEMANTICS``), which is allowed to replace a target that is open
without write sharing; ``os.replace`` is not, so it is never used as a fallback.

Requirements: Windows 10 version 1709 or later, and a file system that supports the rename (NTFS). Where the rename is not
supported, ``RenameUnsupported`` is raised and the restore refuses: it never falls back to anything weaker.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import hashlib
import msvcrt
import os
import threading
from pathlib import Path

GENERIC_READ = 0x80000000
DELETE = 0x00010000
FILE_SHARE_READ = 0x1
FILE_SHARE_WRITE = 0x2
FILE_SHARE_DELETE = 0x4
OPEN_EXISTING = 3
FILE_ATTRIBUTE_NORMAL = 0x80
FileRenameInfoEx = 22
FILE_RENAME_FLAG_REPLACE_IF_EXISTS = 0x1
FILE_RENAME_FLAG_POSIX_SEMANTICS = 0x2
_INVALID = ctypes.c_void_p(-1).value

ERROR_ACCESS_DENIED = 5
ERROR_SHARING_VIOLATION = 32
ERROR_LOCK_VIOLATION = 33
_REFUSED = (ERROR_ACCESS_DENIED, ERROR_SHARING_VIOLATION, ERROR_LOCK_VIOLATION)
# invalid function, not supported, invalid parameter, call not implemented, invalid level: the rename kind is not available here
_UNSUPPORTED = (1, 50, 87, 120, 124)

_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_kernel32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p, wt.DWORD, wt.DWORD, wt.HANDLE]
_kernel32.CreateFileW.restype = wt.HANDLE
_kernel32.CloseHandle.argtypes = [wt.HANDLE]
_kernel32.CloseHandle.restype = wt.BOOL
_kernel32.SetFileInformationByHandle.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD]
_kernel32.SetFileInformationByHandle.restype = wt.BOOL


class SharingViolation(OSError):
    """The file could not be opened because another process has it open in a way that conflicts (error 32)."""


class RenameRefused(OSError):
    """Windows refused the rename: the target is in use, or access is denied. Nothing was replaced."""


class RenameUnsupported(OSError):
    """This Windows version or file system does not support the handle-based replacement. Nothing was replaced."""


class _RenameInfoHead(ctypes.Structure):
    _fields_ = [("Flags", wt.DWORD), ("RootDirectory", wt.HANDLE), ("FileNameLength", wt.DWORD)]


def _open(path: str | os.PathLike[str], access: int, share: int) -> int:
    handle = _kernel32.CreateFileW(os.fspath(path), access, share, None, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, None)
    if handle is None or handle == _INVALID:
        code = ctypes.get_last_error()
        if code == ERROR_SHARING_VIOLATION:
            raise SharingViolation(code, "the file is open in another process", os.fspath(path))
        raise ctypes.WinError(code)
    return handle


def open_deny_write(path: str | os.PathLike[str]) -> int:
    """Read access; others may read and delete but not write. Raises SharingViolation if someone has it open for writing."""
    return _open(path, GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_DELETE)


def open_for_rename(path: str | os.PathLike[str]) -> int:
    """Read and DELETE access (the access a handle-based rename needs); others may read and delete but not write."""
    return _open(path, GENERIC_READ | DELETE, FILE_SHARE_READ | FILE_SHARE_DELETE)


def close(handle: int | None) -> None:
    if handle:
        _kernel32.CloseHandle(handle)


def rename_over(handle: int, new_path: str | os.PathLike[str]) -> None:
    """Move the file behind ``handle`` onto ``new_path``, replacing what is there, in one step (POSIX semantics).

    Raises RenameRefused (the target is in use or access was denied), RenameUnsupported, or OSError. Never falls back."""
    name = os.fspath(Path(new_path).absolute()).encode("utf-16-le")
    head = _RenameInfoHead(FILE_RENAME_FLAG_REPLACE_IF_EXISTS | FILE_RENAME_FLAG_POSIX_SEMANTICS, None, len(name))
    offset = _RenameInfoHead.FileNameLength.offset + 4
    buffer = ctypes.create_string_buffer(offset + len(name) + 2)
    ctypes.memmove(buffer, ctypes.byref(head), ctypes.sizeof(head))
    ctypes.memmove(ctypes.addressof(buffer) + offset, name, len(name))
    if not _kernel32.SetFileInformationByHandle(handle, FileRenameInfoEx, buffer, len(buffer)):
        code = ctypes.get_last_error()
        if code in _REFUSED:
            raise RenameRefused(code, "Windows refused the replacement", os.fspath(new_path))
        if code in _UNSUPPORTED:
            raise RenameUnsupported(code, "the handle-based replacement is not supported here", os.fspath(new_path))
        raise ctypes.WinError(code)


def hash_path(path: str | os.PathLike[str], cancel: threading.Event | None = None) -> tuple[str, int]:
    """SHA-256 and size of a file read through a native handle that allows every other kind of sharing (so it works even
    while a handle with DELETE access is held on the same file, which makes an ordinary ``open`` fail)."""
    handle = _open(path, GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE)
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY)
    except OSError:
        close(handle)
        raise
    digest, size = hashlib.sha256(), 0
    with os.fdopen(descriptor, "rb") as stream:  # closing the stream closes the handle
        while True:
            if cancel is not None and cancel.is_set():
                from .backup import BackupCancelled

                raise BackupCancelled()
            chunk = stream.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size
