"""Mountain Time calendar helpers, independent of the execution host's zone."""

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

DENVER = ZoneInfo("America/Denver")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def denver_now() -> datetime:
    return datetime.now(UTC).astimezone(DENVER)


def playlist_date(now: datetime | None = None) -> date:
    """Convert an aware instant to the date used for playlist identity."""
    if now is None:
        return denver_now().date()
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("playlist_date requires a timezone-aware datetime")
    return now.astimezone(DENVER).date()


def playlist_name(day: date) -> str:
    """Use English month abbreviations regardless of the host's locale."""
    return f"{_MONTHS[day.month - 1]} {day.day} Chaos Mix"
