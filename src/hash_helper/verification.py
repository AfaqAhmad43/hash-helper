"""Compare a file's current SHA-256 with its stored trusted baseline.

Nothing here writes to the database, creates, replaces or updates a baseline, or
touches the file being verified. Recording an attempt in the verification history
is the storage layer's job (see storage.py); this module only decides what a
completed hash means.

A result is only ever produced from a completed, reliable hash:
``compare_with_baseline`` is the single place that yields MATCH or CHANGED.
"""

from __future__ import annotations

from dataclasses import dataclass

from .hashing import (
    REASON_INACCESSIBLE,
    REASON_MISSING,
    REASON_READ_ERROR,
    HashingError,
    HashResult,
)
from .storage import RegisteredFile

MATCH = "MATCH"
CHANGED = "CHANGED"
MISSING = "MISSING"
INACCESSIBLE = "INACCESSIBLE"


@dataclass(frozen=True)
class VerificationResult:
    status: str  # MATCH, CHANGED, MISSING or INACCESSIBLE
    baseline_sha256: str
    current_sha256: str | None  # None when the file could not be hashed
    baseline_size: int  # file size when the baseline was created
    current_size: int | None
    detail: str  # user-readable explanation


def _baseline_size(record: RegisteredFile) -> int:
    """Size when the baseline was created (a baseline may be created after registration)."""
    if record.baseline_size_bytes is not None:
        return record.baseline_size_bytes
    return record.size_bytes


def can_verify(record: RegisteredFile | None) -> bool:
    """Only a registered file that has a trusted baseline can be verified."""
    return record is not None and record.baseline_sha256 is not None


def compare_with_baseline(record: RegisteredFile, result: HashResult) -> VerificationResult:
    """MATCH if the freshly calculated digest equals the baseline, otherwise CHANGED."""
    if record.baseline_sha256 is None:
        raise ValueError("a file without a trusted baseline cannot be verified")
    if result.sha256.lower() == record.baseline_sha256.lower():
        return VerificationResult(
            status=MATCH,
            baseline_sha256=record.baseline_sha256,
            current_sha256=result.sha256,
            baseline_size=_baseline_size(record),
            current_size=result.size,
            detail=(
                "The file's current SHA-256 matches its trusted baseline. "
                "The baseline was not changed."
            ),
        )
    return VerificationResult(
        status=CHANGED,
        baseline_sha256=record.baseline_sha256,
        current_sha256=result.sha256,
        baseline_size=_baseline_size(record),
        current_size=result.size,
        detail=(
            "The file's current SHA-256 differs from its trusted baseline. "
            "The original baseline has been kept unchanged. A difference alone does not show "
            "corruption, tampering, or what caused it: the contents simply differ from when "
            "the file was registered."
        ),
    )


def failure_result(record: RegisteredFile, error: HashingError) -> VerificationResult | None:
    """Map a failed hash to MISSING or INACCESSIBLE, or None if no status applies.

    Failures such as a file that changed while being read, or a folder chosen
    instead of a file, give no integrity status: they are errors, not results.
    """
    if record.baseline_sha256 is None:
        return None
    if error.reason == REASON_MISSING:
        status, detail = MISSING, (
            "The file was not found at its registered location. Its record and trusted "
            "baseline have been kept."
        )
    elif error.reason in (REASON_INACCESSIBLE, REASON_READ_ERROR):
        status, detail = INACCESSIBLE, (
            f"The file could not be read, so its integrity could not be checked ({error}). "
            "Its record and trusted baseline have been kept."
        )
    else:
        return None
    return VerificationResult(
        status=status,
        baseline_sha256=record.baseline_sha256,
        current_sha256=None,
        baseline_size=_baseline_size(record),
        current_size=None,
        detail=detail,
    )
