"""Time display helpers: relative ages, exact local times with their UTC offset, and the UTC tooltip.

Stored times are UTC (ISO 8601) and stay that way; nothing here is ever written back or used to decide anything. These
functions only decide how a time is SHOWN: as a relative age ("3 days ago") in tables, panels and the history, and as the
exact local time (always with its UTC offset, so it cannot be mistaken for another zone) plus the exact UTC time.

"Now" comes from an injectable clock, so tests and screenshots are deterministic. An unreadable timestamp never raises
into the interface: the tolerant functions return ``UNKNOWN_TIME`` instead.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone, tzinfo

UNKNOWN_TIME = "time unknown"

_clock: Callable[[], datetime] | None = None


def set_clock(clock: Callable[[], datetime] | None) -> None:
    """Use ``clock`` (a callable returning an aware datetime) as "now"; ``None`` restores the real clock."""
    global _clock
    _clock = clock


def now() -> datetime:
    """The current moment, in UTC, from the injected clock if there is one."""
    moment = _clock() if _clock is not None else datetime.now(timezone.utc)
    return moment.astimezone(timezone.utc)


def parse_utc(iso_timestamp: str) -> datetime:
    """``2026-11-29T18:46:27+00:00`` (or without an offset, taken as UTC) -> an aware UTC datetime."""
    moment = datetime.fromisoformat(iso_timestamp)
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment.astimezone(timezone.utc)


def _local(moment: datetime, tz: tzinfo | None) -> datetime:
    return moment.astimezone(tz)  # tz None: the computer's local time zone


def local_text(iso_timestamp: str, tz: tzinfo | None = None, *, seconds: bool = False) -> str:
    """``2026-11-29 20:46`` in local time (with seconds when asked)."""
    return _local(parse_utc(iso_timestamp), tz).strftime("%Y-%m-%d %H:%M:%S" if seconds else "%Y-%m-%d %H:%M")


def try_parse(iso_timestamp: object) -> datetime | None:
    """``parse_utc``, but None for anything that is not a readable timestamp."""
    if not isinstance(iso_timestamp, str) or not iso_timestamp:
        return None
    try:
        return parse_utc(iso_timestamp)
    except ValueError:
        return None


def relative_age(iso_timestamp: str, at: datetime | None = None) -> str:
    """``just now``, ``5 minutes ago``, ``3 days ago``, ``2 months ago``. A time in the future reads ``in the future``.

    Ages are differences between instants, so a daylight-saving change never shifts them.
    """
    moment = parse_utc(iso_timestamp)
    at = (at or now()).astimezone(timezone.utc)
    delta = at - moment
    if delta < timedelta(seconds=-60):
        return "in the future"
    seconds = int(delta.total_seconds())
    if seconds < 60:
        return "just now"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} minute{'s' if minutes != 1 else ''} ago"
    hours = minutes // 60
    if hours < 24:
        return f"{hours} hour{'s' if hours != 1 else ''} ago"
    days = hours // 24
    if days < 60:
        return f"{days} day{'s' if days != 1 else ''} ago"
    if days < 730:  # under two years: months (so the age never seems to shrink from "23 months" to "1 year")
        months = days // 30
        return f"{months} month{'s' if months != 1 else ''} ago"
    years = days // 365
    return f"{years} year{'s' if years != 1 else ''} ago"


def age_text(iso_timestamp: object, at: datetime | None = None) -> str:
    """``relative_age`` for the screens: an unreadable timestamp reads ``time unknown`` instead of raising."""
    moment = try_parse(iso_timestamp)
    return UNKNOWN_TIME if moment is None else relative_age(iso_timestamp, at)


def _offset_text(local: datetime) -> str:
    offset = local.strftime("%z")  # +0200, -0500, +0000 (empty only for a naive time, which parse_utc never returns)
    return f"UTC{offset[:3]}:{offset[3:5]}" if offset else "local time"


def exact_local(iso_timestamp: object, tz: tzinfo | None = None) -> str:
    """``2026-11-29 20:46:27 (UTC+02:00)``: the exact local time, always with its offset from UTC."""
    moment = try_parse(iso_timestamp)
    if moment is None:
        return UNKNOWN_TIME
    local = _local(moment, tz)
    return f"{local.strftime('%Y-%m-%d %H:%M:%S')} ({_offset_text(local)})"


def exact_tooltip(iso_timestamp: object, tz: tzinfo | None = None) -> str:
    """Both exact times, for a tooltip: the local one (with its offset) first, then UTC."""
    moment = try_parse(iso_timestamp)
    if moment is None:
        return UNKNOWN_TIME
    return f"{exact_local(iso_timestamp, tz)}\n{moment.strftime('%Y-%m-%d %H:%M:%S')} UTC"
