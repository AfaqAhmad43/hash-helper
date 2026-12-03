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
from dataclasses import dataclass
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


# -- pins and deletion through a handle (retention cleanup; see retention.py) -----------------------------------------------------
#
# A *pin* is a handle opened with read access (plus DELETE access when the file is about to be deleted) and a sharing mode that
# allows only other readers: while it is held nobody can write to, remove, rename or replace the file, and nobody can rename the
# folder it is in or any folder above it. A pin that carries DELETE access also stops ordinary readers (SQLite included), which
# is why structural validation happens under a plain read pin first. Everything is opened with FILE_FLAG_OPEN_REPARSE_POINT, so a
# link is opened as the link itself and shows up as a reparse point; nothing here ever follows one.

FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
FILE_ATTRIBUTE_DIRECTORY = 0x10
FileDispositionInfo = 4
FileIdInfo = 18
FileDispositionInfoEx = 21
FILE_DISPOSITION_FLAG_DELETE = 0x1
FILE_DISPOSITION_FLAG_POSIX_SEMANTICS = 0x2
FILE_BEGIN = 0

_kernel32.GetFileInformationByHandle.argtypes = [wt.HANDLE, ctypes.c_void_p]
_kernel32.GetFileInformationByHandle.restype = wt.BOOL
_kernel32.GetFileInformationByHandleEx.argtypes = [wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD]
_kernel32.GetFileInformationByHandleEx.restype = wt.BOOL
_kernel32.GetFinalPathNameByHandleW.argtypes = [wt.HANDLE, wt.LPWSTR, wt.DWORD, wt.DWORD]
_kernel32.GetFinalPathNameByHandleW.restype = wt.DWORD
_kernel32.ReadFile.argtypes = [wt.HANDLE, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
_kernel32.ReadFile.restype = wt.BOOL
_kernel32.SetFilePointerEx.argtypes = [wt.HANDLE, ctypes.c_longlong, ctypes.c_void_p, wt.DWORD]
_kernel32.SetFilePointerEx.restype = wt.BOOL


class DeleteRefused(OSError):
    """Windows refused to delete the file behind the handle (a read-only file, or it is in use). Nothing was deleted."""


@dataclass(frozen=True)
class HandleInfo:
    """What a handle says about the object behind it (not what its name currently points at)."""

    attributes: int
    links: int
    size: int
    identity: tuple  # (volume serial number, file id): the same object has the same identity whatever it is called

    @property
    def is_reparse(self) -> bool:
        return bool(self.attributes & FILE_ATTRIBUTE_REPARSE_POINT)

    @property
    def is_directory(self) -> bool:
        return bool(self.attributes & FILE_ATTRIBUTE_DIRECTORY)


def open_pin(path: str | os.PathLike[str], *, delete: bool = False, directory: bool = False) -> int:
    """Pin a file (or, with ``directory``, a folder): read access, and DELETE access when ``delete``; others may only read.

    Raises SharingViolation when another program has it open in a way that conflicts, FileNotFoundError when it is gone."""
    access = GENERIC_READ | (DELETE if delete else 0)
    # A file is opened as itself (a link shows as a link). A folder is the one thing that is followed, because the destination the
    # user chose may itself be a link: the handle then names the real folder, and ``final_path`` says which one.
    flags = (FILE_FLAG_BACKUP_SEMANTICS if directory else FILE_FLAG_OPEN_REPARSE_POINT) | FILE_ATTRIBUTE_NORMAL
    handle = _kernel32.CreateFileW(os.fspath(path), access, FILE_SHARE_READ, None, OPEN_EXISTING, flags, None)
    if handle is None or handle == _INVALID:
        code = ctypes.get_last_error()
        if code == ERROR_SHARING_VIOLATION:
            raise SharingViolation(code, "the file is open in another process", os.fspath(path))
        raise ctypes.WinError(code)
    return handle


def handle_info(handle: int) -> HandleInfo:
    buffer = ctypes.create_string_buffer(52)  # BY_HANDLE_FILE_INFORMATION
    if not _kernel32.GetFileInformationByHandle(handle, buffer):
        raise ctypes.WinError(ctypes.get_last_error())
    raw = buffer.raw
    attributes = int.from_bytes(raw[0:4], "little")
    volume = int.from_bytes(raw[28:32], "little")
    size = (int.from_bytes(raw[32:36], "little") << 32) | int.from_bytes(raw[36:40], "little")
    links = int.from_bytes(raw[40:44], "little")
    index = (int.from_bytes(raw[44:48], "little") << 32) | int.from_bytes(raw[48:52], "little")
    identity: tuple = (volume, index)
    wide = ctypes.create_string_buffer(24)  # FILE_ID_INFO: a 64-bit volume serial number and a 128-bit file id
    if _kernel32.GetFileInformationByHandleEx(handle, FileIdInfo, wide, 24):
        identity = (int.from_bytes(wide.raw[0:8], "little"), wide.raw[8:24])
    return HandleInfo(attributes, links, size, identity)


def final_path(handle: int) -> str:
    """The real path of the object behind the handle (links resolved), without the ``\\\\?\\`` prefix."""
    buffer = ctypes.create_unicode_buffer(32768)
    length = _kernel32.GetFinalPathNameByHandleW(handle, buffer, len(buffer), 0)
    if length == 0 or length >= len(buffer):
        raise ctypes.WinError(ctypes.get_last_error() or 122)
    text = buffer.value
    if text.startswith("\\\\?\\UNC\\"):
        return "\\\\" + text[8:]
    return text[4:] if text.startswith("\\\\?\\") else text


def _read_chunks(handle: int, cancel: threading.Event | None):
    if not _kernel32.SetFilePointerEx(handle, 0, None, FILE_BEGIN):
        raise ctypes.WinError(ctypes.get_last_error())
    buffer = ctypes.create_string_buffer(1024 * 1024)
    got = wt.DWORD()
    while True:
        if cancel is not None and cancel.is_set():
            from .backup import BackupCancelled

            raise BackupCancelled()
        if not _kernel32.ReadFile(handle, buffer, len(buffer), ctypes.byref(got), None):
            raise ctypes.WinError(ctypes.get_last_error())
        if got.value == 0:
            return
        yield buffer.raw[: got.value]


def hash_handle(handle: int, cancel: threading.Event | None = None) -> tuple[str, int]:
    """SHA-256 and size of everything behind the handle, read through the handle itself (never through the name)."""
    digest, size = hashlib.sha256(), 0
    for chunk in _read_chunks(handle, cancel):
        digest.update(chunk)
        size += len(chunk)
    return digest.hexdigest(), size


def read_handle(handle: int, limit: int) -> bytes:
    """Up to ``limit`` + 1 bytes from the start of the object behind the handle (one more than allowed shows it is too big)."""
    out = bytearray()
    for chunk in _read_chunks(handle, None):
        out += chunk
        if len(out) > limit:
            break
    return bytes(out[: limit + 1])


def delete_by_handle(handle: int) -> str:
    """Delete the object behind ``handle`` (it needs DELETE access). Returns "posix" or "classic" for the kind used.

    The POSIX-semantics disposition is tried first; where this Windows version or file system does not support it the classic
    disposition is used. Both act on the object the handle refers to, never on a name, and there is no other fallback: a failure
    raises DeleteRefused (or OSError) and nothing is deleted. The name disappears when the last handle to it is closed."""
    flags = ctypes.c_uint32(FILE_DISPOSITION_FLAG_DELETE | FILE_DISPOSITION_FLAG_POSIX_SEMANTICS)
    if _kernel32.SetFileInformationByHandle(handle, FileDispositionInfoEx, ctypes.byref(flags), 4):
        return "posix"
    code = ctypes.get_last_error()
    if code in _UNSUPPORTED:
        flag = ctypes.c_ubyte(1)
        if _kernel32.SetFileInformationByHandle(handle, FileDispositionInfo, ctypes.byref(flag), 1):
            return "classic"
        code = ctypes.get_last_error()
    if code in _REFUSED:
        raise DeleteRefused(code, "Windows refused to delete the file", None)
    raise ctypes.WinError(code)
