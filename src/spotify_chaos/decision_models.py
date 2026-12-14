"""Local identities and appearance evidence for explainable decision checks."""

from dataclasses import dataclass
from datetime import date


@dataclass(frozen=True)
class ArtistIdentity:
    artist_id: int | None
    artist_name: str
    spotify_artist_id: str | None = None


@dataclass(frozen=True)
class TrackIdentity:
    track_id: int | None
    track_name: str
    spotify_track_id: str | None
    artists: tuple[ArtistIdentity, ...]
    catalog_verified: bool = False
    credits_verified: bool = False


@dataclass(frozen=True)
class ChaosAppearance:
    playlist_run_id: int
    playlist_date: date
    run_status: str
    track: TrackIdentity
