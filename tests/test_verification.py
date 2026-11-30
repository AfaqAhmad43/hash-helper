"""Tests for hash_helper.verification (pure comparison logic)."""

import pytest

from hash_helper import hashing, verification
from hash_helper.hashing import HashingError, HashResult
from hash_helper.storage import RegisteredFile
from hash_helper.verification import (
    CHANGED,
    INACCESSIBLE,
    MATCH,
    MISSING,
    can_verify,
    compare_with_baseline,
    failure_result,
)

ABC = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
OTHER = "0" * 64


def record(baseline=ABC, size=3):
    return RegisteredFile(1, "C:/x/f.bin", "f.bin", size, "2026-01-01T00:00:00+00:00", baseline,
                          "2026-01-01T00:00:00+00:00" if baseline else None)


def hashed(sha=ABC, size=3):
    return HashResult(path="C:/x/f.bin", size=size, sha256=sha)


def test_can_verify():
    assert can_verify(record())
    assert not can_verify(record(baseline=None))
    assert not can_verify(None)


def test_match():
    r = compare_with_baseline(record(), hashed())
    assert r.status == MATCH == "MATCH"
    assert r.baseline_sha256 == ABC and r.current_sha256 == ABC
    assert "matches" in r.detail and "not changed" in r.detail


def test_changed_keeps_baseline_and_explains_without_assuming_cause():
    r = compare_with_baseline(record(), hashed(sha=OTHER, size=4))
    assert r.status == CHANGED == "CHANGED"
    assert r.baseline_sha256 == ABC and r.current_sha256 == OTHER
    assert (r.baseline_size, r.current_size) == (3, 4)
    assert "unchanged" in r.detail and "does not show corruption" in r.detail


def test_comparison_ignores_hex_case():
    assert compare_with_baseline(record(), hashed(sha=ABC.upper())).status == MATCH


def test_same_size_different_content_is_changed():
    assert compare_with_baseline(record(size=3), hashed(sha=OTHER, size=3)).status == CHANGED


def test_no_baseline_cannot_be_compared():
    with pytest.raises(ValueError):
        compare_with_baseline(record(baseline=None), hashed())


@pytest.mark.parametrize(
    "reason, expected",
    [
        (hashing.REASON_MISSING, MISSING),
        (hashing.REASON_INACCESSIBLE, INACCESSIBLE),
        (hashing.REASON_READ_ERROR, INACCESSIBLE),
    ],
)
def test_failures_map_to_missing_or_inaccessible(reason, expected):
    r = failure_result(record(), HashingError("boom", reason))
    assert r.status == expected
    assert r.baseline_sha256 == ABC and r.current_sha256 is None
    assert "baseline have been kept" in r.detail


@pytest.mark.parametrize("reason", [hashing.REASON_CHANGED, hashing.REASON_NOT_A_FILE, "unexpected"])
def test_other_failures_give_no_status(reason):
    assert failure_result(record(), HashingError("x", reason)) is None


def test_failure_without_baseline_gives_no_status():
    assert failure_result(record(baseline=None), HashingError("x", hashing.REASON_MISSING)) is None


def test_module_never_writes(monkeypatch):
    # The module has no storage-writing dependency at all.
    assert not hasattr(verification, "Store")
    assert not hasattr(verification, "add_registration")


def test_changed_message_data_uses_the_size_recorded_with_the_baseline():
    late = RegisteredFile(1, "C:/x/f.bin", "f.bin", 3, "t", ABC, "t2", 11)  # registered at 3 bytes, baselined at 11
    result = compare_with_baseline(late, hashed(sha=OTHER, size=12))
    assert (result.baseline_size, result.current_size) == (11, 12)
    assert failure_result(late, HashingError("x", hashing.REASON_MISSING)).baseline_size == 11


def test_falls_back_to_the_registration_size_when_no_baseline_size_is_known():
    assert compare_with_baseline(record(size=3), hashed(sha=OTHER, size=4)).baseline_size == 3
