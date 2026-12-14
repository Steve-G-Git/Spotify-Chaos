"""Shared, offline-only contracts for listening-history parsing and storage."""

from dataclasses import dataclass

from .errors import ChaosError


class HistoryError(ChaosError):
    """A safe history error that never embeds raw records or database contents."""


@dataclass(frozen=True)
class ListeningEvent:
    artist_name: str
    track_name: str
    ended_at: str  # Canonical UTC: YYYY-MM-DDTHH:MM:SS.ffffffZ.
    ms_played: int
    timestamp_precision: str  # minute, second, or subsecond.
    spotify_track_id: str | None
    source_format: str  # standard or extended.


@dataclass(frozen=True)
class ListeningEvidence:
    """One persisted listening event, never a generated playlist appearance."""

    event_id: int
    artist_id: int
    artist_name: str
    spotify_artist_id: str | None
    track_id: int
    track_name: str
    spotify_track_id: str | None
    catalog_verified: bool
    ended_at: str
    timestamp_precision: str
    ms_played: int
    source_format: str


@dataclass(frozen=True)
class ParsedImport:
    source_name: str
    sha256: str
    source_format: str
    records_total: int
    skipped_non_music: int
    skipped_excluded: int
    events: tuple[ListeningEvent, ...]


@dataclass(frozen=True)
class ImportReport:
    files_seen: int = 0
    files_imported: int = 0
    files_already_imported: int = 0
    records_total: int = 0
    events_added: int = 0
    duplicate_events: int = 0
    skipped_non_music: int = 0
    skipped_excluded: int = 0
