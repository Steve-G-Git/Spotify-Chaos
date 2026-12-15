"""Rank imported candidates and verify exact Spotify recording IDs."""

import hashlib
import json
import os
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import asdict
from datetime import date
from math import isfinite
from pathlib import Path

from .catalog import SPOTIFY_ID, CatalogClient, TrackLookup
from .config import Settings
from .cooldowns import CooldownIndex
from .decision_models import ArtistIdentity, ChaosAppearance, TrackIdentity
from .errors import ChaosError
from .familiarity import IdentityScore

# Skip inconclusive responses briefly so subsequent batches get new tracks.
_UNVERIFIED = {"IDENTITY_UNVERIFIED", "CREDITS_UNVERIFIED", "RESPONSE_UNVERIFIED"}
# Keep playable tracks across consecutive daily runs and recheck other answers sooner.
_CACHE_TTL_BY_STATUS = {
    **dict.fromkeys(_UNVERIFIED, 15 * 60),
    "PLAYABLE": 48 * 60 * 60,
    "AVAILABILITY_UNKNOWN": 24 * 60 * 60,
    "UNAVAILABLE": 24 * 60 * 60,
    "NOT_FOUND": 24 * 60 * 60,
}


class CatalogCache:
    """Disposable per-recording JSON files with an optional playable freshness deadline."""

    def __init__(
        self,
        settings: Settings,
        generation: float,
        *,
        clock: Callable[[], float] = time.time,
        fresh_through: float | None = None,
    ) -> None:
        if fresh_through is not None and (
            type(fresh_through) not in (int, float) or not isfinite(fresh_through)
        ):
            raise ValueError("Expected a finite catalog freshness deadline.")
        scope = json.dumps(
            [settings.client_id, str(settings.token_path.resolve()), generation, settings.market]
        )
        key = hashlib.sha256(scope.encode()).hexdigest()
        self.directory = settings.data_dir / "catalog-cache-v1" / key
        self.clock = clock
        self.fresh_through = fresh_through

    def read(self, track_id: str) -> TrackLookup | None:
        lookup, fresh = self.read_with_freshness(track_id)
        return lookup if fresh else None

    def read_with_freshness(self, track_id: str) -> tuple[TrackLookup | None, bool]:
        """Read validated evidence and flag whether it is fresh for this cache view."""
        if not SPOTIFY_ID.fullmatch(track_id):
            raise ValueError("Expected a Spotify track ID.")
        try:
            entry = json.loads((self.directory / f"{track_id}.json").read_text(encoding="utf-8"))
            if not isinstance(entry, dict):
                return None, False
            checked_at, status, item = entry["checked_at"], entry["status"], entry["track"]
            ttl = _CACHE_TTL_BY_STATUS.get(status)
            if ttl is None or type(checked_at) not in (int, float):
                return None, False
            age = self.clock() - checked_at
            if not isfinite(age) or age < 0:
                return None, False
            fresh = age < ttl
            if status == "PLAYABLE" and self.fresh_through is not None:
                fresh = fresh and self.fresh_through - checked_at < ttl
            if status == "NOT_FOUND" or status in _UNVERIFIED:
                return (TrackLookup(status), fresh) if item is None else (None, False)
            if not isinstance(item, dict):
                return None, False
            track = CatalogClient._track({**item, "type": "track"})
            if track is None or track.id != track_id:
                return None, False
            if len({artist.id for artist in track.artists}) != len(track.artists):
                return None, False
            return TrackLookup(status, track), fresh
        except (OSError, ValueError, KeyError, TypeError, OverflowError):
            return None, False

    def write(self, track_id: str, lookup: TrackLookup) -> None:
        if not SPOTIFY_ID.fullmatch(track_id):
            raise ValueError("Expected a Spotify track ID.")
        if lookup.status not in _CACHE_TTL_BY_STATUS:
            return
        self.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor, temporary = tempfile.mkstemp(dir=self.directory, suffix=".tmp")
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(
                    {
                        "checked_at": self.clock(),
                        "status": lookup.status,
                        "track": asdict(lookup.track) if lookup.track else None,
                    },
                    stream,
                )
            os.replace(temporary, self.directory / f"{track_id}.json")
        finally:
            Path(temporary).unlink(missing_ok=True)


class CatalogProjection:
    """Read-only capacity view using prior playable evidence without verifying it."""

    def __init__(self, cache: CatalogCache) -> None:
        self._strict_cache = cache

    def read(self, track_id: str) -> TrackLookup | None:
        lookup, _ = self.read_with_freshness(track_id)
        return lookup

    def read_with_freshness(self, track_id: str) -> tuple[TrackLookup | None, bool]:
        """Use prior positives as simulated cache hits for the reserve shortlist."""
        lookup, fresh = self._strict_cache.read_with_freshness(track_id)
        if lookup is not None and (fresh or lookup.status == "PLAYABLE"):
            return lookup, True
        return None, False

    def recheck_required(self, track_id: str) -> bool:
        """Report the absence of fresh playable evidence in the real cache."""
        lookup = self._strict_cache.read(track_id)
        return lookup is None or lookup.status != "PLAYABLE"


def ordered_candidates(
    tracks: Iterable[IdentityScore], *, diversify_artists: bool = False
) -> list[IdentityScore]:
    """Rank qualifying evidence deterministically, with optional artist diversity."""
    ranked = sorted(
        (track for track in tracks if track.qualifying_plays > 0),
        key=lambda track: (
            -track.score,
            -track.qualifying_plays,
            -track.qualifying_days,
            track.identity_id,
        ),
    )
    if diversify_artists:
        first_by_artist = {}
        repeats = []
        for track in ranked:
            if track.artist_id in first_by_artist:
                repeats.append(track)
            else:
                first_by_artist[track.artist_id] = track
        ranked = [*first_by_artist.values(), *repeats]
    return ranked


def rank_candidates(
    tracks: Iterable[IdentityScore], *, limit: int, offset: int = 0, diversify_artists: bool = False
) -> list[IdentityScore]:
    """Rank evidence deterministically and take one bounded window."""
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("Candidate limit must be 1..100.")
    if type(offset) is not int or not 0 <= offset <= 900:
        raise ValueError("Candidate offset must be 0..900.")
    return ordered_candidates(tracks, diversify_artists=diversify_artists)[offset : offset + limit]


def verified_identity(
    evidence: IdentityScore | None, lookup: TrackLookup, *, track_id: str | None = None
) -> TrackIdentity | None:
    track = lookup.track
    expected_id = evidence.spotify_track_id if evidence is not None else track_id
    if track is None or track.id != expected_id:
        return None
    # An imported album artist may differ from the credited artists. Bind a local
    # artist only when the Spotify artist ID independently establishes the link.
    return TrackIdentity(
        track_id=evidence.track_id if evidence is not None else None,
        track_name=track.name,
        spotify_track_id=track.id,
        artists=tuple(
            ArtistIdentity(
                evidence.artist_id
                if evidence is not None and artist.id == evidence.spotify_artist_id
                else None,
                artist.name,
                artist.id,
            )
            for artist in track.artists
        ),
        catalog_verified=True,
        credits_verified=True,
    )


def verify_candidates(
    candidates: list[IdentityScore],
    appearances: Iterable[ChaosAppearance],
    settings: Settings,
    client: CatalogClient,
    cache: CatalogCache,
    *,
    target_date: date,
    confirm_authorization: Callable[[], None],
) -> dict:
    """Return counts without disclosing identities or granting selection eligibility."""
    if len(candidates) > 100 or client.request_budget is None:
        raise ValueError("Catalog verification requires a bounded pool and request budget.")
    index = CooldownIndex(appearances, settings, target_date=target_date, policy=settings.cooldowns)
    counts: Counter[str] = Counter()
    cooldowns: Counter[str] = Counter()
    cache_hits = 0
    checked = 0
    error = None
    for item in candidates:
        if settings.is_excluded_artist(item.artist_name, item.spotify_artist_id):
            counts["EXCLUDED"] += 1
            cooldowns["BLOCKED"] += 1
        elif item.spotify_track_id is None:
            counts["MISSING_SPOTIFY_ID"] += 1
            cooldowns["UNKNOWN"] += 1
        else:
            try:
                confirm_authorization()
                lookup = cache.read(item.spotify_track_id)
                if lookup is None:
                    lookup = client.lookup_track(item.spotify_track_id)
                    confirm_authorization()
                    cache.write(item.spotify_track_id, lookup)
                else:
                    cache_hits += 1
                identity = verified_identity(item, lookup)
                if identity is not None:
                    result = index.check(identity)
                    cooldowns[result.status] += 1
                    excluded = "ABSOLUTE_EXCLUSION" in result.blocking_reasons
                else:
                    cooldowns["UNKNOWN"] += 1
                    excluded = False
                counts["EXCLUDED" if excluded else lookup.status] += 1
            except ChaosError as problem:
                error = str(problem)
                break
        checked += 1

    return {
        "candidates": len(candidates),
        "checked": checked,
        "unchecked": len(candidates) - checked,
        "catalog_status_counts": dict(sorted(counts.items())),
        "cooldown_status_counts": dict(sorted(cooldowns.items())),
        "cache_hits": cache_hits,
        "catalog_http_attempts": client.requests_sent,
        "catalog_http_attempt_budget": client.request_budget,
        "status": "INCOMPLETE" if error else "COMPLETE",
        "stop_reason": error,
    }
