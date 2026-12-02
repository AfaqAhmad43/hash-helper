"""Time display helpers: relative age, exact local times with their UTC offset, the injectable clock, and bad input."""

import re
import time
from datetime import datetime, timedelta, timezone

import pytest

from hash_helper import timefmt
from time_support import UsEastern

UTC = "2026-11-29T18:46:27+00:00"
PLUS2 = timezone(timedelta(hours=2))
NOW = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)


def test_parse_accepts_offsets_and_assumes_utc_without_one():
    assert timefmt.parse_utc(UTC) == datetime(2026, 11, 29, 18, 46, 27, tzinfo=timezone.utc)
    assert timefmt.parse_utc("2026-11-29T18:46:27") == timefmt.parse_utc(UTC)
    assert timefmt.parse_utc("2026-11-29T20:46:27+02:00") == timefmt.parse_utc(UTC)


def test_local_text_uses_the_given_zone():
    assert timefmt.local_text(UTC, PLUS2) == "2026-11-29 20:46"
    assert timefmt.local_text(UTC, PLUS2, seconds=True) == "2026-11-29 20:46:27"
    assert timefmt.local_text(UTC, timezone.utc) == "2026-11-29 18:46"


def test_a_local_time_can_cross_midnight():
    assert timefmt.local_text("2026-11-29T23:30:00+00:00", PLUS2) == "2026-11-30 01:30"


def test_relative_ages_read_naturally():
    def age(**delta):
        return timefmt.relative_age((NOW - timedelta(**delta)).isoformat(), NOW)

    assert age(seconds=5) == "just now" and age(seconds=59) == "just now"
    assert age(minutes=1) == "1 minute ago" and age(minutes=45) == "45 minutes ago"
    assert age(hours=1) == "1 hour ago" and age(hours=23) == "23 hours ago"
    assert age(days=1) == "1 day ago" and age(days=3) == "3 days ago" and age(days=41) == "41 days ago"
    assert age(days=70) == "2 months ago" and age(days=400) == "13 months ago" and age(days=800) == "2 years ago"


def test_a_time_in_the_future_is_not_called_an_age():
    assert timefmt.relative_age((NOW + timedelta(hours=3)).isoformat(), NOW) == "in the future"
    assert timefmt.relative_age((NOW + timedelta(seconds=30)).isoformat(), NOW) == "just now"  # clock skew is tolerated


def test_the_tooltip_gives_the_exact_local_and_utc_times():
    tip = timefmt.exact_tooltip(UTC, PLUS2)
    assert tip == "2026-11-29 20:46:27 (UTC+02:00)\n2026-11-29 18:46:27 UTC"
    assert timefmt.exact_tooltip(UTC, timezone.utc).splitlines()[1] == "2026-11-29 18:46:27 UTC"


# -- boundaries ---------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "delta, expected",
    [
        (timedelta(0), "just now"),
        (timedelta(seconds=59), "just now"),
        (timedelta(seconds=60), "1 minute ago"),
        (timedelta(seconds=119), "1 minute ago"),
        (timedelta(seconds=120), "2 minutes ago"),
        (timedelta(minutes=59, seconds=59), "59 minutes ago"),
        (timedelta(hours=1), "1 hour ago"),
        (timedelta(hours=23, minutes=59, seconds=59), "23 hours ago"),
        (timedelta(hours=24), "1 day ago"),
        (timedelta(days=59, hours=23), "59 days ago"),
        (timedelta(days=60), "2 months ago"),
        (timedelta(days=729), "24 months ago"),
        (timedelta(days=730), "2 years ago"),  # never "1 year" straight after "24 months": the age only grows
        (timedelta(days=3650), "10 years ago"),
    ],
)
def test_every_boundary_of_the_relative_age(delta, expected):
    assert timefmt.relative_age((NOW - delta).isoformat(), NOW) == expected


def test_the_age_never_shrinks_as_time_passes():
    """Walk forward in time: the label's size in seconds never goes down, so an older record never reads newer."""
    unit = {"just now": 0, "minute": 60, "hour": 3600, "day": 86400, "month": 30 * 86400, "year": 365 * 86400}
    previous = -1
    for seconds in list(range(0, 4000, 37)) + [86400 * d for d in range(1, 900, 7)]:
        label = timefmt.relative_age((NOW - timedelta(seconds=seconds)).isoformat(), NOW)
        if label == "just now":
            value = 0
        else:
            number, word = label.split()[:2]
            value = int(number) * unit[word.rstrip("s")]
        assert value >= previous, (seconds, label)
        previous = value


def test_future_times_are_reported_as_such_after_a_minute_of_tolerated_clock_skew():
    assert timefmt.relative_age((NOW + timedelta(seconds=60)).isoformat(), NOW) == "just now"
    assert timefmt.relative_age((NOW + timedelta(seconds=61)).isoformat(), NOW) == "in the future"
    assert timefmt.relative_age((NOW + timedelta(days=400)).isoformat(), NOW) == "in the future"


# -- bad input ------------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["", "not a time", "2026-13-45T99:99:99", "yesterday", None, 12345, b"2026-11-29"])
def test_an_unreadable_timestamp_never_raises_into_the_screens(bad):
    assert timefmt.try_parse(bad) is None
    assert timefmt.age_text(bad) == timefmt.UNKNOWN_TIME == "time unknown"
    assert timefmt.exact_local(bad) == timefmt.UNKNOWN_TIME
    assert timefmt.exact_tooltip(bad) == timefmt.UNKNOWN_TIME


def test_the_strict_parser_still_refuses_bad_input_so_no_caller_mistakes_it_for_a_time():
    with pytest.raises(ValueError):
        timefmt.parse_utc("not a time")
    with pytest.raises(ValueError):
        timefmt.relative_age("not a time", NOW)


# -- the injectable clock ----------------------------------------------------------------------------------------------------------------


@pytest.fixture
def restore_clock():
    yield
    timefmt.set_clock(None)


def test_the_injected_clock_decides_what_now_is_and_none_restores_the_real_one(restore_clock):
    timefmt.set_clock(lambda: NOW)
    assert timefmt.now() == NOW and timefmt.age_text("2026-11-30T12:00:00+00:00") == "1 day ago"
    timefmt.set_clock(lambda: NOW + timedelta(days=1))  # time passes
    assert timefmt.age_text("2026-11-30T12:00:00+00:00") == "2 days ago"
    timefmt.set_clock(None)
    assert abs((timefmt.now() - datetime.now(timezone.utc)).total_seconds()) < 5


def test_a_clock_in_another_zone_is_converted_to_utc(restore_clock):
    timefmt.set_clock(lambda: datetime(2026, 12, 1, 17, 0, tzinfo=PLUS2))  # 15:00 UTC
    assert timefmt.now() == datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)
    assert timefmt.age_text("2026-12-01T12:00:00+00:00") == "3 hours ago"


# -- exact times: the offset is always there ----------------------------------------------------------------------------------------------


def test_an_exact_local_time_always_names_its_offset_from_utc():
    assert timefmt.exact_local(UTC, PLUS2) == "2026-11-29 20:46:27 (UTC+02:00)"
    assert timefmt.exact_local(UTC, timezone.utc) == "2026-11-29 18:46:27 (UTC+00:00)"  # even for UTC itself
    assert timefmt.exact_local(UTC, timezone(timedelta(hours=-5, minutes=-30))) == "2026-11-29 13:16:27 (UTC-05:30)"
    assert timefmt.exact_local(UTC, timezone(timedelta(hours=5, minutes=45))) == "2026-11-30 00:31:27 (UTC+05:45)"


def test_the_tooltip_is_the_local_time_then_utc_and_a_naive_stored_time_counts_as_utc():
    assert timefmt.exact_tooltip("2026-11-29T18:46:27", PLUS2) == "2026-11-29 20:46:27 (UTC+02:00)\n2026-11-29 18:46:27 UTC"


# -- daylight saving ---------------------------------------------------------------------------------------------------------------------


def test_the_same_clock_time_gets_the_offset_that_was_in_force_then():
    eastern = UsEastern()
    assert timefmt.exact_local("2026-01-15T17:00:00+00:00", eastern) == "2026-01-15 12:00:00 (UTC-05:00)"  # winter: EST
    assert timefmt.exact_local("2026-07-15T16:00:00+00:00", eastern) == "2026-07-15 12:00:00 (UTC-04:00)"  # summer: EDT


def test_the_offset_changes_exactly_at_the_dst_switch():
    eastern = UsEastern()
    before = timefmt.exact_local("2026-03-08T06:59:59+00:00", eastern)  # 01:59:59 EST, a second before the clocks jump
    after = timefmt.exact_local("2026-03-08T07:00:00+00:00", eastern)  # 03:00:00 EDT
    assert before == "2026-03-08 01:59:59 (UTC-05:00)" and after == "2026-03-08 03:00:00 (UTC-04:00)"
    assert timefmt.exact_local("2026-11-01T05:59:59+00:00", eastern) == "2026-11-01 01:59:59 (UTC-04:00)"  # last second of EDT
    assert timefmt.exact_local("2026-11-01T07:00:00+00:00", eastern) == "2026-11-01 02:00:00 (UTC-05:00)"  # back on EST


def test_an_age_is_elapsed_time_so_a_dst_change_does_not_move_it():
    at = datetime(2026, 3, 8, 8, 0, tzinfo=timezone.utc)  # an hour after the clocks jumped
    # the local wall clock moved 3 hours (01:00 EST -> 04:00 EDT) while only 2 hours of real time passed
    assert timefmt.relative_age("2026-03-08T06:00:00+00:00", at) == "2 hours ago"
    assert timefmt.relative_age("2026-03-07T08:00:00+00:00", at) == "1 day ago"  # exactly 24 hours of real time


def test_the_hour_that_happens_twice_is_still_unambiguous_because_of_the_offset():
    eastern = UsEastern()
    first = timefmt.exact_local("2026-11-01T05:30:00+00:00", eastern)  # 01:30 daylight time
    second = timefmt.exact_local("2026-11-01T06:30:00+00:00", eastern)  # 01:30 again, an hour later, standard time
    assert first == "2026-11-01 01:30:00 (UTC-04:00)" and second == "2026-11-01 01:30:00 (UTC-05:00)"
    assert first != second  # the same wall-clock text, told apart by the offset


# -- a smoke test against this computer's real zone (nothing injected) ---------------------------------------------------------------------


def _oracle(iso: str) -> str:
    """What the operating system itself says the local time is, via the C library (not via ``datetime.astimezone``)."""
    local = time.localtime(datetime.fromisoformat(iso).timestamp())
    seconds = local.tm_gmtoff  # seconds east of UTC at that very instant, daylight saving included
    sign = "+" if seconds >= 0 else "-"
    hours, minutes = divmod(abs(seconds) // 60, 60)
    return f"{time.strftime('%Y-%m-%d %H:%M:%S', local)} (UTC{sign}{hours:02d}:{minutes:02d})"


@pytest.mark.parametrize(
    "iso",
    [
        "2026-01-15T12:00:00+00:00",  # northern winter
        "2026-07-15T12:00:00+00:00",  # northern summer
        "2026-03-08T06:59:59+00:00",  # either side of the US spring switch
        "2026-03-08T07:00:00+00:00",
        "2026-03-29T00:59:59+00:00",  # either side of the EU spring switch
        "2026-03-29T01:00:00+00:00",
        "2026-10-25T00:59:59+00:00",  # EU autumn switch
        "2026-11-01T06:30:00+00:00",  # US autumn switch (the repeated hour)
        UTC,
    ],
)
def test_the_real_system_zone_agrees_with_the_operating_system(iso):
    """Whatever zone this computer is in (with or without daylight saving), the exact local time and its offset are what
    the OS reports. The reference-zone tests above prove the rules; this proves the real thing on the machine running them."""
    assert timefmt.exact_local(iso) == _oracle(iso)
    assert timefmt.exact_tooltip(iso).splitlines()[0] == _oracle(iso)


def test_the_real_clock_and_zone_work_together_without_any_injection():
    timefmt.set_clock(None)
    now = datetime.now(timezone.utc)
    assert timefmt.age_text(now.isoformat()) == "just now"
    assert timefmt.age_text((now - timedelta(hours=3, minutes=5)).isoformat()) == "3 hours ago"
    here = timefmt.exact_local(now.isoformat(timespec="seconds"))
    assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d \(UTC[+-]\d\d:\d\d\)", here)
    offset = time.localtime().tm_gmtoff
    assert here.endswith(f"(UTC{'+' if offset >= 0 else '-'}{abs(offset) // 3600:02d}:{abs(offset) // 60 % 60:02d})")
