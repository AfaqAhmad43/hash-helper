"""Which semantic status a stored outcome, attempt state or run state is drawn as.

Presentation only: it never decides anything about a file. A stored MATCH is MATCHED (neutral, outlined), and
nothing here ever produces a "good" or "healthy" status.
"""

from __future__ import annotations

from ..storage import (
    ATTEMPT_ABORTED,
    ATTEMPT_CANCELLED,
    ATTEMPT_NO_COMPLETION,
    OUTCOME_INCOMPLETE,
)
from ..verification import CHANGED as OUTCOME_CHANGED
from ..verification import INACCESSIBLE as OUTCOME_INACCESSIBLE
from ..verification import MATCH as OUTCOME_MATCH
from ..verification import MISSING as OUTCOME_MISSING
from . import tokens as t

_OUTCOMES = {
    OUTCOME_MATCH: t.MATCHED,
    OUTCOME_CHANGED: t.CHANGED,
    OUTCOME_MISSING: t.MISSING,
    OUTCOME_INACCESSIBLE: t.INACCESSIBLE,
    OUTCOME_INCOMPLETE: t.UNFINISHED,
}
_ATTEMPTS = {
    **_OUTCOMES,
    ATTEMPT_CANCELLED: t.UNFINISHED,
    ATTEMPT_ABORTED: t.WARNING,
    ATTEMPT_NO_COMPLETION: t.UNFINISHED,
}


def key_for_outcome(outcome: str | None) -> str | None:
    """MATCH / CHANGED / MISSING / INACCESSIBLE / INCOMPLETE -> a status key (None when unknown or absent)."""
    return _OUTCOMES.get(outcome) if outcome else None


def key_for_attempt(state: str | None) -> str | None:
    """A file's latest attempt state (an outcome, or CANCELLED / ABORTED / NO COMPLETION RECORDED) -> a status key."""
    return _ATTEMPTS.get(state) if state else None


def problem_key(outcome: str | None) -> str | None:
    """The status that marks a row for attention (an edge bar), or None."""
    key = key_for_outcome(outcome)
    return key if key in t.PROBLEM_KEYS else None
