from datetime import UTC, date, datetime

import pytest

from spotify_chaos.clock import DENVER, playlist_date, playlist_name


@pytest.mark.parametrize(
    "instant, expected",
    [
        (datetime(2026, 1, 2, 6, 59, tzinfo=UTC), date(2026, 1, 1)),
        (datetime(2026, 1, 2, 7, tzinfo=UTC), date(2026, 1, 2)),
        (datetime(2026, 7, 2, 5, 59, tzinfo=UTC), date(2026, 7, 1)),
        (datetime(2026, 7, 2, 6, tzinfo=UTC), date(2026, 7, 2)),
    ],
)
def test_mountain_date_boundaries(instant, expected):
    assert playlist_date(instant) == expected


def test_spring_forward_uses_mountain_dst():
    before = datetime(2026, 3, 8, 8, 59, tzinfo=UTC).astimezone(DENVER)
    after = datetime(2026, 3, 8, 9, 0, tzinfo=UTC).astimezone(DENVER)
    assert (before.hour, before.minute) == (1, 59)
    assert (after.hour, after.minute) == (3, 0)
    assert playlist_date(before) == playlist_date(after) == date(2026, 3, 8)


def test_fall_back_has_one_playlist_date():
    first = datetime(2026, 11, 1, 7, 30, tzinfo=UTC).astimezone(DENVER)
    repeated = datetime(2026, 11, 1, 8, 30, tzinfo=UTC).astimezone(DENVER)
    assert first.hour == repeated.hour == 1
    assert (first.fold, repeated.fold) == (0, 1)
    assert playlist_date(first) == playlist_date(repeated)


def test_naive_dates_are_rejected():
    with pytest.raises(ValueError, match="timezone-aware"):
        playlist_date(datetime(2026, 11, 14))


def test_playlist_name_has_no_leading_zero_and_fixed_english_month():
    assert playlist_name(date(2026, 11, 4)) == "Nov 4 Chaos Mix"
