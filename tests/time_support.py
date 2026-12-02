"""Shared by the tests that look at relative ages ("3 days ago") in the screens."""

import re
from datetime import datetime, timezone

from hash_helper import timefmt

AGE = r"(?:just now|\d+ (?:minute|hour|day|month|year)s? ago)"
NOW = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)


def is_age(text: str) -> bool:
    return re.fullmatch(AGE, text) is not None


def freeze(moment: datetime = NOW) -> None:
    timefmt.set_clock(lambda: moment)


def unfreeze() -> None:
    timefmt.set_clock(None)


# -- a time zone with daylight saving, for the DST tests (the system has no tz database, and none is installed) ----------------------
from datetime import timedelta, tzinfo  # noqa: E402

_HOUR, _ZERO = timedelta(hours=1), timedelta(0)


def _first_sunday_on_or_after(moment: datetime) -> datetime:
    days = 6 - moment.weekday()
    return moment + timedelta(days=days) if days else moment


class UsEastern(tzinfo):
    """US Eastern time, 2007 rules: DST from the second Sunday of March (02:00 EST) to the first Sunday of November
    (02:00 EDT). A reference zone for the DST tests: the system has no tz database and none is installed.

    ``fromutc`` works from the UTC instants of the two switches and marks the repeated November hour with ``fold=1``;
    ``utcoffset`` reads the fold, so the two 01:30s of that night get different offsets.
    """

    _std = timedelta(hours=-5)

    @staticmethod
    def _switches(year: int) -> tuple[datetime, datetime]:
        """The wall-clock times (naive) at which DST starts (in standard time) and ends (in daylight time)."""
        return (_first_sunday_on_or_after(datetime(year, 3, 8, 2)), _first_sunday_on_or_after(datetime(year, 11, 1, 2)))

    def utcoffset(self, dt):
        start, end = self._switches(dt.year)
        wall = dt.replace(tzinfo=None)
        if wall < start or wall >= end:
            return self._std
        if end - _HOUR <= wall < end:  # the hour that happens twice: the first time is still daylight time
            return self._std + _HOUR if dt.fold == 0 else self._std
        return self._std + _HOUR

    def dst(self, dt):
        return self.utcoffset(dt) - self._std

    def tzname(self, dt):
        return "EDT" if self.dst(dt) else "EST"

    def fromutc(self, dt):
        start, end = self._switches(dt.year)
        utc = dt.replace(tzinfo=None)
        start_utc, end_utc = start - self._std, end - (self._std + _HOUR)
        if start_utc <= utc < end_utc:
            return (utc + self._std + _HOUR).replace(tzinfo=self)
        fold = 1 if end_utc <= utc < end_utc + _HOUR else 0
        return (utc + self._std).replace(tzinfo=self, fold=fold)
