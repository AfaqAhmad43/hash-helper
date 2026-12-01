"""Time display helpers: system-local timestamps with relative ages, and the exact times for tooltips.

Stored times are UTC (ISO 8601) and stay that way; these functions only decide how a time is SHOWN: in the
computer's local time, with a relative age ("3 days ago"), and with the exact local and UTC times for a tooltip.
They are not wired into the screens yet; each screen adopts them when it is rebuilt.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone, tzinfo


def parse_utc(iso_timestamp: str) -> datetime:
    """``2026-11-29T18:46:27+00:00`` (or without an offset, taken as UTC) -> an aware UTC datetime."""
    moment = datetime.fromisoformat(iso_timestamp)
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment.astimezone(timezone.utc)


def _local(moment: datetime, tz: tzinfo | None) -> datetime:
    return moment.astimezone(tz)  # tz None: the computer's local time zone


def local_text(iso_timestamp: str, tz: tzinfo | None = None, *, seconds: bool = False) -> str:
    """``2026-11-29 20:46`` in local time (with seconds when asked)."""
    return _local(parse_utc(iso_timestamp), tz).strftime("%Y-%m-%d %H:%M:%S" if seconds else "%Y-%m-%d %H:%M")


def relative_age(iso_timestamp: str, now: datetime | None = None) -> str:
    """``just now``, ``5 minutes ago``, ``3 days ago``, ``2 months ago``. A time in the future reads ``in the future``."""
    moment = parse_utc(iso_timestamp)
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    delta = now - moment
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
    months = days // 30
    if months < 24:
        return f"{months} month{'s' if months != 1 else ''} ago"
    years = days // 365
    return f"{years} year{'s' if years != 1 else ''} ago"


def exact_tooltip(iso_timestamp: str, tz: tzinfo | None = None) -> str:
    """Both exact times, for a tooltip: the local one first, then UTC."""
    moment = parse_utc(iso_timestamp)
    local = _local(moment, tz)
    offset = local.strftime("%z")
    offset = f"UTC{offset[:3]}:{offset[3:]}" if offset else "local time"
    return f"{local.strftime('%Y-%m-%d %H:%M:%S')} ({offset})\n{moment.strftime('%Y-%m-%d %H:%M:%S')} UTC"
