"""Tests for hash_helper.hashing. Only synthetic files in temp directories."""

import builtins
import hashlib
import math
import os

import pytest

from hash_helper import hashing
from hash_helper.hashing import HashingCancelled, HashingError, hash_file

# Published SHA-256 test vectors (FIPS 180-4 / NIST examples).
EMPTY = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
ABC = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
NIST_448_BIT = "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1"
MILLION_A = "cdc76e5c9914fb9281a1c7e284d73e67f1809a48a497200e046d39ccc7112cd0"


def make_file(directory, name, data: bytes):
    path = directory / name
    path.write_bytes(data)
    return path


def snapshot(path):
    st = os.stat(path)
    return path.read_bytes(), st.st_size, st.st_mtime_ns


# -- known vectors -------------------------------------------------------------


def test_empty_file(tmp_path):
    result = hash_file(make_file(tmp_path, "empty.bin", b""))
    assert result.sha256 == EMPTY
    assert result.size == 0


def test_abc_vector(tmp_path):
    assert hash_file(make_file(tmp_path, "abc.txt", b"abc")).sha256 == ABC


def test_nist_448_bit_vector(tmp_path):
    data = b"abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq"
    assert hash_file(make_file(tmp_path, "nist.txt", data)).sha256 == NIST_448_BIT


def test_million_a_vector(tmp_path):
    assert hash_file(make_file(tmp_path, "a.txt", b"a" * 1_000_000)).sha256 == MILLION_A


def test_result_fields_and_lowercase_hex(tmp_path):
    path = make_file(tmp_path, "abc.txt", b"abc")
    result = hash_file(path)
    assert result.path == path
    assert result.size == 3
    assert result.sha256 == result.sha256.lower() and len(result.sha256) == 64


# -- larger files and chunking --------------------------------------------------


def test_larger_file_matches_hashlib(tmp_path):
    data = bytes(range(256)) * (5 * 4096)  # ~5 MiB, deterministic
    path = make_file(tmp_path, "big.bin", data)
    assert hash_file(path).sha256 == hashlib.sha256(data).hexdigest()


@pytest.mark.parametrize("chunk_size", [1, 7, 4096, 1000, 100_000, 10_000_000])
def test_digest_independent_of_chunk_size(tmp_path, chunk_size):
    data = bytes(i % 251 for i in range(100_000))
    path = make_file(tmp_path, "data.bin", data)
    assert hash_file(path, chunk_size=chunk_size).sha256 == hashlib.sha256(data).hexdigest()


def test_file_is_read_in_bounded_chunks(tmp_path, monkeypatch):
    data = b"x" * 10_000
    path = make_file(tmp_path, "data.bin", data)
    sizes = []
    real_open = builtins.open

    class Spy:
        def __init__(self, handle):
            self._h = handle

        def read(self, n=-1):
            sizes.append(n)
            return self._h.read(n)

        def __getattr__(self, name):
            return getattr(self._h, name)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._h.close()

    monkeypatch.setattr(hashing, "open", lambda *a, **k: Spy(real_open(*a, **k)), raising=False)
    hash_file(path, chunk_size=1000)
    assert sizes and all(n == 1000 for n in sizes)  # never read(-1) / whole file


def test_progress_callback_reports_chunks(tmp_path):
    path = make_file(tmp_path, "data.bin", b"y" * 2500)
    calls = []
    hash_file(path, chunk_size=1000, progress_callback=lambda d, t: calls.append((d, t)))
    assert calls[0] == (0, 2500)
    assert calls[-1] == (2500, 2500)
    assert [d for d, _ in calls] == [0, 1000, 2000, 2500]


def test_invalid_chunk_size(tmp_path):
    path = make_file(tmp_path, "a", b"a")
    with pytest.raises(ValueError):
        hash_file(path, chunk_size=0)


# -- inputs ----------------------------------------------------------------------


def test_accepts_str_and_pathlike(tmp_path):
    path = make_file(tmp_path, "abc.txt", b"abc")
    assert hash_file(str(path)).sha256 == ABC
    assert hash_file(path).sha256 == ABC


def test_hidden_file_unusual_name_and_no_extension(tmp_path):
    assert hash_file(make_file(tmp_path, ".hidden", b"abc")).sha256 == ABC
    assert hash_file(make_file(tmp_path, "no_extension", b"abc")).sha256 == ABC
    assert hash_file(make_file(tmp_path, "ünïcode name ✓.xyz", b"abc")).sha256 == ABC


# -- read-only behaviour ---------------------------------------------------------


def test_file_is_not_modified(tmp_path):
    path = make_file(tmp_path, "keep.bin", os.urandom(50_000))
    before = snapshot(path)
    listing = sorted(os.listdir(tmp_path))
    hash_file(path, chunk_size=1000)
    assert snapshot(path) == before
    assert sorted(os.listdir(tmp_path)) == listing  # no sidecar/baseline files


def test_file_opened_read_only_binary(tmp_path, monkeypatch):
    path = make_file(tmp_path, "abc.txt", b"abc")
    modes = []
    real_open = builtins.open

    def spy(file, mode="r", *a, **k):
        modes.append(mode)
        return real_open(file, mode, *a, **k)

    monkeypatch.setattr(hashing, "open", spy, raising=False)
    hash_file(path)
    assert modes == ["rb"]


def test_read_only_attribute_file_can_be_hashed(tmp_path):
    path = make_file(tmp_path, "ro.txt", b"abc")
    os.chmod(path, 0o444)
    try:
        assert hash_file(path).sha256 == ABC
    finally:
        os.chmod(path, 0o666)


# -- errors ----------------------------------------------------------------------


def test_missing_file(tmp_path):
    with pytest.raises(HashingError, match="not found"):
        hash_file(tmp_path / "nope.bin")


def test_directory_is_rejected(tmp_path):
    with pytest.raises(HashingError, match="folder"):
        hash_file(tmp_path)


def test_permission_denied(tmp_path, monkeypatch):
    path = make_file(tmp_path, "locked.bin", b"abc")

    def deny(*a, **k):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(hashing, "open", deny, raising=False)
    with pytest.raises(HashingError, match="Access denied"):
        hash_file(path)


def test_read_error_midway(tmp_path, monkeypatch):
    path = make_file(tmp_path, "bad.bin", b"z" * 5000)
    real_open = builtins.open

    class Failing:
        def __init__(self, handle):
            self._h = handle
            self._reads = 0

        def read(self, n=-1):
            self._reads += 1
            if self._reads > 1:
                raise OSError(5, "Input/output error")
            return self._h.read(n)

        def __getattr__(self, name):
            return getattr(self._h, name)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._h.close()

    monkeypatch.setattr(hashing, "open", lambda *a, **k: Failing(real_open(*a, **k)), raising=False)
    with pytest.raises(HashingError, match="Could not read"):
        hash_file(path, chunk_size=1000)


def test_file_that_grows_during_read_is_rejected(tmp_path):
    path = make_file(tmp_path, "grow.bin", b"a" * 3000)

    def append_once(done, total, state={"done": False}):
        if done == 1000 and not state["done"]:
            state["done"] = True
            with open(path, "ab") as f:  # test mutates its OWN synthetic file
                f.write(b"b" * 500)

    with pytest.raises(HashingError, match="changed while"):
        hash_file(path, chunk_size=1000, progress_callback=append_once)


def test_cancel(tmp_path):
    path = make_file(tmp_path, "big.bin", b"c" * 10_000)
    seen = {"n": 0}

    def cancel_after_two():
        seen["n"] += 1
        return seen["n"] > 2

    before = snapshot(path)
    with pytest.raises(HashingCancelled):
        hash_file(path, chunk_size=1000, cancel_check=cancel_after_two)
    assert snapshot(path) == before


def test_progress_chunk_count_for_exact_multiple(tmp_path):
    path = make_file(tmp_path, "d.bin", b"q" * 4000)
    calls = []
    hash_file(path, chunk_size=1000, progress_callback=lambda d, t: calls.append(d))
    assert len(calls) == 1 + math.ceil(4000 / 1000)


# -- modification during hashing (same size) ---------------------------------------

OLD_NS = 1_500_000_000_000_000_000  # an old, fixed mtime so any rewrite visibly changes it


def make_old_file(directory, name, data: bytes):
    path = make_file(directory, name, data)
    os.utime(path, ns=(OLD_NS, OLD_NS))
    return path


def overwrite_in_place(path, offset: int, data: bytes):
    """Same-size, in-place edit of the test's own synthetic file."""
    with open(path, "r+b") as f:
        f.seek(offset)
        f.write(data)


@pytest.mark.parametrize("offset", [0, 1500, 2990], ids=["already-read", "mid-file", "unread"])
def test_same_size_modification_during_read_is_detected(tmp_path, offset):
    path = make_old_file(tmp_path, "same.bin", b"a" * 3000)
    fired = []

    def modify_after_first_chunk(done, total):
        if done == 1000 and not fired:
            fired.append(True)
            overwrite_in_place(path, offset, b"ZZZZZZZZ")

    with pytest.raises(HashingError, match="changed while"):
        hash_file(path, chunk_size=1000, progress_callback=modify_after_first_chunk)
    assert fired
    assert os.stat(path).st_size == 3000  # confirms the edit really was same-size


def test_unmodified_file_with_old_mtime_still_hashes(tmp_path):
    path = make_old_file(tmp_path, "old.bin", b"abc")
    assert hash_file(path).sha256 == ABC


def test_known_limitation_restored_timestamp_is_not_detected(tmp_path):
    """Documents the limit of metadata-based detection (not a desired behaviour)."""
    original = b"a" * 30_000
    path = make_old_file(tmp_path, "sneaky.bin", original)
    fired = []

    def modify_and_restore_mtime(done, total):
        if done == 10_000 and not fired:
            fired.append(True)
            overwrite_in_place(path, 20_000, b"ZZZZZZZZ")  # not yet read
            os.utime(path, ns=(OLD_NS, OLD_NS))

    # chunk_size > the 8 KiB io buffer, so reads reach the file rather than a buffer
    result = hash_file(path, chunk_size=10_000, progress_callback=modify_and_restore_mtime)
    assert fired
    assert result.sha256 != hashlib.sha256(original).hexdigest()  # mixed content, undetected


class FakeStat:
    def __init__(self, dev, ino):
        self.st_dev, self.st_ino = dev, ino


def test_path_naming_a_different_file_is_detected(tmp_path, monkeypatch):
    monkeypatch.setattr(hashing.os, "stat", lambda p: FakeStat(1, 99))
    assert hashing._path_refers_elsewhere(tmp_path / "x", FakeStat(1, 42))


def test_path_naming_the_same_file_is_not_a_change(tmp_path, monkeypatch):
    monkeypatch.setattr(hashing.os, "stat", lambda p: FakeStat(1, 42))
    assert not hashing._path_refers_elsewhere(tmp_path / "x", FakeStat(1, 42))


def test_identity_unavailable_is_not_treated_as_change(tmp_path, monkeypatch):
    monkeypatch.setattr(hashing.os, "stat", lambda p: FakeStat(0, 0))
    assert not hashing._path_refers_elsewhere(tmp_path / "x", FakeStat(0, 0))


def test_path_removed_is_detected(tmp_path):
    assert hashing._path_refers_elsewhere(tmp_path / "does_not_exist", FakeStat(1, 42))


def test_real_file_identity_is_stable(tmp_path):
    path = make_file(tmp_path, "same.bin", b"abc")
    assert not hashing._path_refers_elsewhere(path, os.stat(path))


# -- failure reasons (used by verification to tell MISSING from INACCESSIBLE) --------------


def reason_of(fn):
    with pytest.raises(HashingError) as info:
        fn()
    return info.value.reason


def test_reason_missing(tmp_path):
    assert reason_of(lambda: hash_file(tmp_path / "nope.bin")) == hashing.REASON_MISSING


def test_reason_not_a_file(tmp_path):
    assert reason_of(lambda: hash_file(tmp_path)) == hashing.REASON_NOT_A_FILE


def test_reason_inaccessible(tmp_path, monkeypatch):
    path = make_file(tmp_path, "locked.bin", b"abc")
    monkeypatch.setattr(hashing, "open", lambda *a, **k: (_ for _ in ()).throw(PermissionError(13, "denied")), raising=False)
    assert reason_of(lambda: hash_file(path)) == hashing.REASON_INACCESSIBLE


def test_reason_read_error(tmp_path, monkeypatch):
    path = make_file(tmp_path, "bad.bin", b"abc")
    monkeypatch.setattr(hashing, "open", lambda *a, **k: (_ for _ in ()).throw(OSError(5, "I/O error")), raising=False)
    assert reason_of(lambda: hash_file(path)) == hashing.REASON_READ_ERROR


def test_reason_changed(tmp_path):
    path = make_old_file(tmp_path, "c.bin", b"a" * 3000)

    def edit(done, total, fired=[]):
        if done == 1000 and not fired:
            fired.append(1)
            overwrite_in_place(path, 0, b"ZZ")

    assert reason_of(lambda: hash_file(path, chunk_size=1000, progress_callback=edit)) == hashing.REASON_CHANGED


# -- Windows-specific failure classification (real OS errors, not mocks) -------------------

windows_only = pytest.mark.skipif(os.name != "nt", reason="Windows-specific behaviour")


def test_reasons_are_distinct():
    reasons = {
        hashing.REASON_MISSING,
        hashing.REASON_INACCESSIBLE,
        hashing.REASON_READ_ERROR,
        hashing.REASON_NOT_A_FILE,
        hashing.REASON_CHANGED,
    }
    assert len(reasons) == 5


def test_missing_folder_above_file_is_missing(tmp_path):
    assert reason_of(lambda: hash_file(tmp_path / "gone_dir" / "f.bin")) == hashing.REASON_MISSING


def test_file_used_as_folder_is_missing(tmp_path):
    f = make_file(tmp_path, "f.bin", b"abc")
    assert reason_of(lambda: hash_file(f / "child.bin")) == hashing.REASON_MISSING


@windows_only
def test_unavailable_drive_is_not_reported_as_missing():
    import string

    free = [c for c in reversed(string.ascii_uppercase) if not os.path.exists(f"{c}:\\")]
    if not free:
        pytest.skip("no unused drive letter")
    # The location cannot be checked, so the file is NOT "confirmed missing".
    assert reason_of(lambda: hash_file(f"{free[0]}:\\folder\\f.bin")) == hashing.REASON_READ_ERROR


@windows_only
def test_over_long_path_is_not_reported_as_missing(tmp_path):
    long_path = tmp_path / ("a" * 300) / "f.bin"
    assert reason_of(lambda: hash_file(long_path)) == hashing.REASON_READ_ERROR


@windows_only
def test_invalid_file_name_is_a_read_error(tmp_path):
    assert reason_of(lambda: hash_file(tmp_path / "bad|name")) == hashing.REASON_READ_ERROR


@windows_only
def test_real_sharing_violation_is_inaccessible(tmp_path):
    import ctypes

    path = make_file(tmp_path, "locked.bin", b"abc")
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = ctypes.c_void_p
    # Another handle on the test's own file, opened with no sharing allowed.
    handle = kernel32.CreateFileW(str(path), 0x80000000, 0, None, 3, 0x80, None)
    assert handle not in (None, ctypes.c_void_p(-1).value)
    try:
        assert reason_of(lambda: hash_file(path)) == hashing.REASON_INACCESSIBLE
    finally:
        kernel32.CloseHandle(ctypes.c_void_p(handle))
    assert hash_file(path).sha256 == ABC  # readable again once the lock is gone


@windows_only
def test_real_locked_region_midway_is_inaccessible(tmp_path):
    import msvcrt

    path = make_file(tmp_path, "region.bin", b"a" * 5000)
    fd = os.open(path, os.O_RDWR)
    try:
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 100)  # byte-range lock held by another handle
        assert reason_of(lambda: hash_file(path)) == hashing.REASON_INACCESSIBLE
    finally:
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 100)
        os.close(fd)


def test_error_messages_and_default_reason_keep_slice_1_behaviour(tmp_path):
    with pytest.raises(HashingError, match="File not found"):
        hash_file(tmp_path / "nope.bin")
    assert HashingError("plain message").reason == hashing.REASON_READ_ERROR  # old one-argument form
    assert str(HashingError("plain message")) == "plain message"
