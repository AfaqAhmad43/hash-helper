"""Time display helpers: local time, relative age and exact tooltips (not yet used on screen)."""

from datetime import datetime, timedelta, timezone

from hash_helper import timefmt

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
