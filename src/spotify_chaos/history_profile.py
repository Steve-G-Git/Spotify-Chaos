"""Summarize genuine imported listening evidence without inferring preference.

All windows use Denver calendar dates. Duration thresholds describe recorded
listening time, not completed songs or intent. This module neither selects
playlist candidates nor contacts Spotify.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta

from .clock import DENVER
from .config import Settings
from .history import HistoryStore
from .history_models import HistoryError, ListeningEvidence

_MAX_INTEGER = 2**63 - 1
_SPOTIFY_ID = re.compile(r"[A-Za-z0-9]{22}\Z")
_CANONICAL_UTC = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z\Z")
_DETAIL_TOTAL_FIELDS = (
    "eligible_count",
    "eligible_ms",
    "zero_duration_count",
    "short_count",
    "short_ms",
    "qualifying_count",
    "qualifying_ms",
    "recent_qualifying_count",
    "recent_qualifying_ms",
    "older_qualifying_count",
    "older_qualifying_ms",
    "last_any_listened",
    "last_qualifying",
    "last_recent_qualifying",
    "last_older_qualifying",
)
_NOTES = (
    "These are imported listening-duration records, not completed-song, liking, favorite, "
    "or recommendation claims.",
    "Qualifying means recorded duration met the configured threshold; missing skip flags "
    "do not establish listening intent.",
    "Artist and track counts use local stored identities. Collaborators, aliases, and "
    "recording equivalence remain unverified.",
    "This profile makes no Spotify requests and does not verify current catalog availability, "
    "playback, playlist selection, or publication.",
    "Recent includes the configured number of Denver calendar dates through as_of, "
    "ending immediately before the next local midnight.",
    "Exclusions apply before as-of classification and all listening aggregates. "
    "events_after_as_of counts only nonexcluded events.",
    "Detail rankings include identities with qualifying events in their respective bucket. "
    "Older-only means older qualifying evidence with no recent qualifying evidence.",
)


def _utc_string(instant: datetime) -> str:
    return instant.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _bounds(
    as_of: date, recent_days: int, min_listen_seconds: int, details: bool, limit: int
) -> tuple[date, datetime, datetime]:
    if type(as_of) is not date:
        raise HistoryError("History profile as-of must be a calendar date, not a timestamp.")
    if type(recent_days) is not int or not 1 <= recent_days <= 36500:
        raise HistoryError("History profile recent-days must be an integer from 1 to 36500.")
    if type(min_listen_seconds) is not int or not 1 <= min_listen_seconds <= 86400:
        raise HistoryError("History profile min-listen-seconds must be an integer from 1 to 86400.")
    if type(details) is not bool:
        raise HistoryError("History profile details must be a boolean.")
    if type(limit) is not int or not 1 <= limit <= 100:
        raise HistoryError("History profile limit must be an integer from 1 to 100.")
    try:
        recent_start_date = as_of - timedelta(days=recent_days - 1)
        following_date = as_of + timedelta(days=1)
        recent_start = datetime.combine(recent_start_date, time.min, tzinfo=DENVER).astimezone(UTC)
        cutoff = datetime.combine(following_date, time.min, tzinfo=DENVER).astimezone(UTC)
    except (OverflowError, ValueError):
        raise HistoryError("History profile dates exceed the supported calendar range.") from None
    return recent_start_date, recent_start, cutoff


def _invalid_evidence() -> HistoryError:
    return HistoryError("Stored listening evidence is invalid; no profile was produced.")


def _valid_text(value: object) -> bool:
    if not isinstance(value, str) or not value.strip() or len(value) > 4096:
        return False
    if any(unicodedata.category(character) == "Cc" for character in value):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _valid_spotify_id(value: object) -> bool:
    return value is None or (isinstance(value, str) and _SPOTIFY_ID.fullmatch(value) is not None)


def validate_listening_evidence(row: ListeningEvidence) -> datetime:
    """Validate every field before exclusion or date filtering can hide damage."""
    if not isinstance(row, ListeningEvidence):
        raise _invalid_evidence()
    if (
        any(
            type(value) is not int or not 1 <= value <= _MAX_INTEGER
            for value in (row.event_id, row.artist_id, row.track_id)
        )
        or not _valid_text(row.artist_name)
        or not _valid_text(row.track_name)
        or not _valid_spotify_id(row.spotify_artist_id)
        or not _valid_spotify_id(row.spotify_track_id)
        or type(row.catalog_verified) is not bool
        or type(row.ms_played) is not int
        or not 0 <= row.ms_played <= _MAX_INTEGER
        or not isinstance(row.source_format, str)
        or row.source_format not in {"standard", "extended"}
        or not isinstance(row.timestamp_precision, str)
        or row.timestamp_precision not in {"minute", "second", "subsecond"}
        or not isinstance(row.ended_at, str)
        or _CANONICAL_UTC.fullmatch(row.ended_at) is None
    ):
        raise _invalid_evidence()
    try:
        instant = datetime.fromisoformat(row.ended_at)
        if _utc_string(instant) != row.ended_at:
            raise ValueError
        if row.timestamp_precision == "minute" and (instant.second or instant.microsecond):
            raise ValueError
        if row.timestamp_precision == "second" and instant.microsecond:
            raise ValueError
    except (ValueError, OverflowError):
        raise _invalid_evidence() from None
    return instant


# Retain the old internal spelling for callers of the earlier module.
_validated_instant = validate_listening_evidence


def _instant_order(instant: datetime) -> int:
    """An exact sorting value, avoiding floating-point Unix timestamps."""
    seconds = ((instant.toordinal() * 24 + instant.hour) * 60 + instant.minute) * 60
    return (seconds + instant.second) * 1_000_000 + instant.microsecond


@dataclass
class _Totals:
    eligible_count: int = 0
    eligible_ms: int = 0
    zero_duration_count: int = 0
    short_count: int = 0
    short_ms: int = 0
    qualifying_count: int = 0
    qualifying_ms: int = 0
    recent_qualifying_count: int = 0
    recent_qualifying_ms: int = 0
    older_qualifying_count: int = 0
    older_qualifying_ms: int = 0
    last_any_listened: str | None = None
    last_qualifying: str | None = None
    last_recent_qualifying: str | None = None
    last_older_qualifying: str | None = None
    _qualifying_order: int = 0
    _recent_qualifying_order: int = 0
    _older_qualifying_order: int = 0

    def record(
        self, row: ListeningEvidence, instant: datetime, *, threshold_ms: int, recent: bool
    ) -> None:
        self.eligible_count += 1
        self.eligible_ms += row.ms_played
        if self.last_any_listened is None or row.ended_at > self.last_any_listened:
            self.last_any_listened = row.ended_at
        if row.ms_played == 0:
            self.zero_duration_count += 1
            return
        if row.ms_played < threshold_ms:
            self.short_count += 1
            self.short_ms += row.ms_played
            return
        self.qualifying_count += 1
        self.qualifying_ms += row.ms_played
        order = _instant_order(instant)
        if order > self._qualifying_order:
            self.last_qualifying = row.ended_at
            self._qualifying_order = order
        bucket = "recent" if recent else "older"
        count_field, ms_field = f"{bucket}_qualifying_count", f"{bucket}_qualifying_ms"
        setattr(self, count_field, getattr(self, count_field) + 1)
        setattr(self, ms_field, getattr(self, ms_field) + row.ms_played)
        order_field = f"_{bucket}_qualifying_order"
        if order > getattr(self, order_field):
            setattr(self, f"last_{bucket}_qualifying", row.ended_at)
            setattr(self, order_field, order)


@dataclass
class _Identity:
    evidence: ListeningEvidence
    totals: _Totals = field(default_factory=_Totals)


def _identity_counts(identities: dict[int, _Identity]) -> dict[str, int]:
    totals = [identity.totals for identity in identities.values()]
    return {
        "eligible": len(totals),
        "qualifying": sum(item.qualifying_count > 0 for item in totals),
        "recent_qualifying": sum(item.recent_qualifying_count > 0 for item in totals),
        "older_qualifying": sum(item.older_qualifying_count > 0 for item in totals),
        "older_only_qualifying": sum(
            item.older_qualifying_count > 0 and item.recent_qualifying_count == 0 for item in totals
        ),
    }


def _detail(identity: _Identity, *, kind: str) -> dict:
    row = identity.evidence
    result = {
        "artist_id": row.artist_id,
        "artist_name": row.artist_name,
        "spotify_artist_id": row.spotify_artist_id,
    }
    if kind == "tracks":
        result.update(
            track_id=row.track_id,
            track_name=row.track_name,
            spotify_track_id=row.spotify_track_id,
            catalog_verified=row.catalog_verified,
        )
    result.update((name, getattr(identity.totals, name)) for name in _DETAIL_TOTAL_FIELDS)
    return result


def _ranked(identities: dict[int, _Identity], *, bucket: str, kind: str, limit: int) -> list[dict]:
    metric = {"top": "qualifying", "recent": "recent_qualifying", "older_only": "older_qualifying"}[
        bucket
    ]
    matching = [
        (local_id, identity)
        for local_id, identity in identities.items()
        if getattr(identity.totals, f"{metric}_count") > 0
        and (bucket != "older_only" or identity.totals.recent_qualifying_count == 0)
    ]
    matching.sort(
        key=lambda item: (
            -getattr(item[1].totals, f"{metric}_count"),
            -getattr(item[1].totals, f"{metric}_ms"),
            -getattr(item[1].totals, f"_{metric}_order"),
            item[0],
        )
    )
    return [_detail(identity, kind=kind) for _, identity in matching[:limit]]


def build_history_profile(
    store: HistoryStore,
    settings: Settings,
    *,
    as_of: date,
    recent_days: int = 90,
    min_listen_seconds: int = 30,
    details: bool = False,
    limit: int = 10,
) -> dict:
    """Return safe counts by default, with optional local evidence rankings.

    ``as_of`` includes its entire Denver calendar date. Exclusions take priority
    over the after-as-of bucket, so the three stored-event counts are disjoint.
    Only the store's genuine listening iterator is consumed; generated playlist
    appearances never enter this computation.
    """
    start_date, recent_start, cutoff = _bounds(
        as_of, recent_days, min_listen_seconds, details, limit
    )
    threshold_ms = min_listen_seconds * 1000
    stored_count = excluded_count = after_count = 0
    totals = _Totals()
    artists: dict[int, _Identity] = {}
    tracks: dict[int, _Identity] = {}
    source_counts = {"standard": 0, "extended": 0}
    precision_counts = {"minute": 0, "second": 0, "subsecond": 0}
    for row in store.iter_listening_evidence():
        instant = _validated_instant(row)
        stored_count += 1
        if settings.is_excluded_artist(row.artist_name, row.spotify_artist_id):
            excluded_count += 1
            continue
        if instant >= cutoff:
            after_count += 1
            continue
        recent = instant >= recent_start
        totals.record(row, instant, threshold_ms=threshold_ms, recent=recent)
        artists.setdefault(row.artist_id, _Identity(row)).totals.record(
            row, instant, threshold_ms=threshold_ms, recent=recent
        )
        tracks.setdefault(row.track_id, _Identity(row)).totals.record(
            row, instant, threshold_ms=threshold_ms, recent=recent
        )
        source_counts[row.source_format] += 1
        precision_counts[row.timestamp_precision] += 1
    counts = {
        "total_stored_events": stored_count,
        "excluded_events": excluded_count,
        "events_after_as_of": after_count,
        "eligible_events": totals.eligible_count,
        "zero_duration_events": totals.zero_duration_count,
        "short_events": totals.short_count,
        "qualifying_events": totals.qualifying_count,
        "recent_qualifying_events": totals.recent_qualifying_count,
        "older_qualifying_events": totals.older_qualifying_count,
    }
    for kind, identities in (("artists", artists), ("tracks", tracks)):
        for bucket, count in _identity_counts(identities).items():
            counts[f"distinct_{bucket}_{kind}"] = count
    result = {
        "options": {
            "as_of": as_of.isoformat(),
            "timezone": "America/Denver",
            "recent_days": recent_days,
            "recent_start_date": start_date.isoformat(),
            "recent_start_utc": _utc_string(recent_start),
            "as_of_cutoff_utc": _utc_string(cutoff),
            "min_listen_seconds": min_listen_seconds,
            "details_included": details,
            "limit": limit,
        },
        "counts": counts,
        "listening_ms": {
            "eligible": totals.eligible_ms,
            "qualifying": totals.qualifying_ms,
            "recent_qualifying": totals.recent_qualifying_ms,
            "older_qualifying": totals.older_qualifying_ms,
            "short": totals.short_ms,
        },
        "eligible_events_by_source_format": source_counts,
        "eligible_events_by_timestamp_precision": precision_counts,
        "notes": list(_NOTES),
    }
    if details:
        for bucket in ("top", "recent", "older_only"):
            for kind, identities in (("artists", artists), ("tracks", tracks)):
                result[f"{bucket}_{kind}"] = _ranked(
                    identities, bucket=bucket, kind=kind, limit=limit
                )
    return result
