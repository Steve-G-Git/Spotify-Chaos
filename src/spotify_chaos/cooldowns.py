"""Indexed, conservative checks against generated playlist appearances.

Cooldown clearance is independent of catalog availability and playlist selection.
Only Denver calendar dates are compared; this module makes no Spotify requests.
"""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta

from .config import Settings, normalize_artist_name
from .decision_models import ArtistIdentity, ChaosAppearance, TrackIdentity
from .decision_rules import CooldownPolicy
from .errors import ConfigError
from .history_models import HistoryError

_MAX_INTEGER = 2**63 - 1
_SPOTIFY_ID = re.compile(r"[A-Za-z0-9]{22}\Z")
_STATUSES = {"planned", "publishing", "verified", "partial", "blocked", "failed", "unverified"}
_BLOCK_ORDER = (
    "ABSOLUTE_EXCLUSION",
    "SAME_DAY_TRACK",
    "YESTERDAY_TRACK",
    "TRACK_COOLDOWN",
    "ARTIST_COOLDOWN",
)
_UNCERTAINTY_ORDER = (
    "CANDIDATE_CREDITS_UNVERIFIED",
    "TRACK_IDENTITY_UNRESOLVED",
    "HISTORICAL_CREDITS_UNVERIFIED",
)


@dataclass(frozen=True)
class CooldownResult:
    status: str
    known_history_clear: bool
    blocking_reasons: tuple[str, ...]
    uncertainty_reasons: tuple[str, ...]
    not_before: date | None
    matches: tuple[dict, ...]


def _invalid() -> HistoryError:
    return HistoryError(
        "Cooldown identity or appearance evidence is invalid; no decision was produced."
    )


def _local_id(value: object) -> bool:
    return value is None or (type(value) is int and 1 <= value <= _MAX_INTEGER)


def _spotify_id(value: object) -> bool:
    return value is None or (isinstance(value, str) and _SPOTIFY_ID.fullmatch(value) is not None)


def _name(value: object) -> bool:
    if not isinstance(value, str) or len(value) > 4096:
        return False
    normalized = " ".join(unicodedata.normalize("NFKC", value).split())
    if not normalized or any(unicodedata.category(character) == "Cc" for character in normalized):
        return False
    try:
        normalized.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _artist_match(candidate: ArtistIdentity, historical: ArtistIdentity) -> str | None:
    if candidate.spotify_artist_id is not None and historical.spotify_artist_id is not None:
        return (
            "spotify_artist_id"
            if candidate.spotify_artist_id == historical.spotify_artist_id
            else None
        )
    if candidate.artist_id is not None and candidate.artist_id == historical.artist_id:
        return "local_artist_id"
    if normalize_artist_name(candidate.artist_name) == normalize_artist_name(
        historical.artist_name
    ):
        return "normalized_artist_name"
    return None


def _validate_track(track: TrackIdentity) -> None:
    if (
        not isinstance(track, TrackIdentity)
        or not _local_id(track.track_id)
        or not _spotify_id(track.spotify_track_id)
        or not _name(track.track_name)
        or type(track.catalog_verified) is not bool
        or type(track.credits_verified) is not bool
        or not isinstance(track.artists, tuple)
    ):
        raise _invalid()
    for artist in track.artists:
        if (
            not isinstance(artist, ArtistIdentity)
            or not _local_id(artist.artist_id)
            or not _spotify_id(artist.spotify_artist_id)
            or not _name(artist.artist_name)
        ):
            raise _invalid()
    if track.credits_verified and (
        not track.artists or any(artist.spotify_artist_id is None for artist in track.artists)
    ):
        raise _invalid()
    # A single credit list must not count aliases or duplicate references twice.
    for index, artist in enumerate(track.artists):
        for other in track.artists[:index]:
            if artist.artist_id is not None and artist.artist_id == other.artist_id:
                raise _invalid()
            if _artist_match(artist, other) is not None:
                raise _invalid()


def _register(local_id: int | None, spotify_id: str | None, known: dict[int, str]) -> None:
    if local_id is not None and spotify_id is not None:
        if local_id in known and known[local_id] != spotify_id:
            raise _invalid()
        known[local_id] = spotify_id


def _check_registered(local_id: int | None, spotify_id: str | None, known: dict[int, str]) -> None:
    if local_id is not None and spotify_id is not None:
        if local_id in known and known[local_id] != spotify_id:
            raise _invalid()


class CooldownIndex:
    """Build history indexes once, then inspect candidates without history scans.

    All persisted run statuses count. Incomplete historical credits introduce
    uncertainty only while their artist window is active. Future rows are
    validated for corruption before they are omitted from cooldown indexes.
    """

    def __init__(
        self,
        appearances: Iterable[ChaosAppearance],
        settings: Settings,
        *,
        target_date: date,
        policy: CooldownPolicy,
    ):
        if (
            type(target_date) is not date
            or not isinstance(policy, CooldownPolicy)
            or not isinstance(settings, Settings)
        ):
            raise _invalid()
        self.target_date = target_date
        try:
            self.policy = CooldownPolicy(
                artist_days=policy.artist_days, track_days=policy.track_days
            )
        except (AttributeError, ConfigError):
            raise _invalid() from None
        self.settings = settings
        self._known_tracks: dict[int, str] = {}
        self._known_artists: dict[int, str] = {}
        self._appearances: list[ChaosAppearance] = []
        self._track_local: dict[int, set[int]] = defaultdict(set)
        self._track_spotify: dict[str, set[int]] = defaultdict(set)
        self._artist_local: dict[int, set[tuple[int, int]]] = defaultdict(set)
        self._artist_spotify: dict[str, set[tuple[int, int]]] = defaultdict(set)
        self._artist_name: dict[str, set[tuple[int, int]]] = defaultdict(set)
        self._artist_local_unresolved: dict[int, set[tuple[int, int]]] = defaultdict(set)
        self._artist_name_unresolved: dict[str, set[tuple[int, int]]] = defaultdict(set)
        self._historical_credits_unverified = False
        try:
            for appearance in appearances:
                self._add(appearance)
        except HistoryError:
            raise
        except Exception:
            raise _invalid() from None

    def _add(self, appearance: ChaosAppearance) -> None:
        if (
            not isinstance(appearance, ChaosAppearance)
            or type(appearance.playlist_run_id) is not int
            or not 1 <= appearance.playlist_run_id <= _MAX_INTEGER
            or type(appearance.playlist_date) is not date
            or not isinstance(appearance.run_status, str)
            or appearance.run_status not in _STATUSES
        ):
            raise _invalid()
        track = appearance.track
        _validate_track(track)
        if track.track_id is None and track.spotify_track_id is None:
            raise _invalid()  # Persisted appearances must identify the appearing track.
        _register(track.track_id, track.spotify_track_id, self._known_tracks)
        for artist in track.artists:
            _register(artist.artist_id, artist.spotify_artist_id, self._known_artists)
        if appearance.playlist_date > self.target_date:
            return
        delta = (self.target_date - appearance.playlist_date).days
        track_active = delta < max(2, self.policy.track_days)
        artist_active = delta < self.policy.artist_days
        if not track_active and not artist_active:
            return
        index = len(self._appearances)
        self._appearances.append(appearance)
        if track_active:
            if track.track_id is not None:
                self._track_local[track.track_id].add(index)
            if track.spotify_track_id is not None:
                self._track_spotify[track.spotify_track_id].add(index)
        if artist_active:
            if not track.credits_verified:
                self._historical_credits_unverified = True
            for position, artist in enumerate(track.artists):
                reference = (index, position)
                name = normalize_artist_name(artist.artist_name)
                if artist.artist_id is not None:
                    self._artist_local[artist.artist_id].add(reference)
                self._artist_name[name].add(reference)
                if artist.spotify_artist_id is not None:
                    self._artist_spotify[artist.spotify_artist_id].add(reference)
                else:
                    if artist.artist_id is not None:
                        self._artist_local_unresolved[artist.artist_id].add(reference)
                    self._artist_name_unresolved[name].add(reference)

    def is_track_blocked(self, spotify_track_id: str) -> bool:
        """Check an exact Spotify track ID against active track cooldowns."""
        return spotify_track_id in self._track_spotify

    def _artist_references(self, artist: ArtistIdentity) -> set[tuple[int, int]]:
        references: set[tuple[int, int]] = set()
        name = normalize_artist_name(artist.artist_name)
        if artist.spotify_artist_id is not None:
            references.update(self._artist_spotify.get(artist.spotify_artist_id, ()))
            if artist.artist_id is not None:
                references.update(self._artist_local_unresolved.get(artist.artist_id, ()))
            references.update(self._artist_name_unresolved.get(name, ()))
        else:
            if artist.artist_id is not None:
                references.update(self._artist_local.get(artist.artist_id, ()))
            references.update(self._artist_name.get(name, ()))
        return references

    def is_artist_on_cooldown(self, artist: ArtistIdentity) -> bool:
        """Report whether this supplied artist identity matches an active cooldown."""
        return bool(self._artist_references(artist))

    def _appearance_order(self, index: int) -> tuple:
        appearance = self._appearances[index]
        return (
            appearance.playlist_date,
            appearance.playlist_run_id,
            appearance.track.track_id or 0,
            appearance.track.spotify_track_id or "",
            appearance.run_status,
        )

    def _match_detail(self, index: int, reason: str, matched_by: str) -> dict:
        appearance = self._appearances[index]
        return {
            "playlist_run_id": appearance.playlist_run_id,
            "playlist_date": appearance.playlist_date.isoformat(),
            "run_status": appearance.run_status,
            "reason": reason,
            "matched_by": matched_by,
            "track_id": appearance.track.track_id,
            "track_name": appearance.track.track_name,
            "spotify_track_id": appearance.track.spotify_track_id,
        }

    def check(self, candidate: TrackIdentity) -> CooldownResult:
        _validate_track(candidate)
        _check_registered(candidate.track_id, candidate.spotify_track_id, self._known_tracks)
        for artist in candidate.artists:
            _check_registered(artist.artist_id, artist.spotify_artist_id, self._known_artists)
        blocks: set[str] = set()
        uncertainties: set[str] = set()
        details: list[dict] = []
        releases: list[date] = []
        overflow = False

        def block(index: int, reason: str, days: int, matched_by: str) -> dict:
            nonlocal overflow
            blocks.add(reason)
            try:
                releases.append(self._appearances[index].playlist_date + timedelta(days=days))
            except (OverflowError, ValueError):
                overflow = True
            detail = self._match_detail(index, reason, matched_by)
            details.append(detail)
            return detail

        if any(
            self.settings.is_excluded_artist(a.artist_name, a.spotify_artist_id)
            for a in candidate.artists
        ):
            blocks.add("ABSOLUTE_EXCLUSION")
        if not candidate.credits_verified:
            uncertainties.add("CANDIDATE_CREDITS_UNVERIFIED")
        if candidate.track_id is None and candidate.spotify_track_id is None:
            uncertainties.add("TRACK_IDENTITY_UNRESOLVED")
        if self._historical_credits_unverified:
            uncertainties.add("HISTORICAL_CREDITS_UNVERIFIED")

        track_matches: set[int] = set()
        if candidate.track_id is not None:
            track_matches.update(self._track_local.get(candidate.track_id, ()))
        if candidate.spotify_track_id is not None:
            track_matches.update(self._track_spotify.get(candidate.spotify_track_id, ()))
        for index in sorted(track_matches, key=self._appearance_order):
            appearance = self._appearances[index]
            delta = (self.target_date - appearance.playlist_date).days
            matched_by = (
                "spotify_track_id"
                if candidate.spotify_track_id is not None
                and candidate.spotify_track_id == appearance.track.spotify_track_id
                else "local_track_id"
            )
            if delta == 0:
                block(index, "SAME_DAY_TRACK", 2, matched_by)
            if delta == 1:
                block(index, "YESTERDAY_TRACK", 2, matched_by)
            if delta < self.policy.track_days:
                block(index, "TRACK_COOLDOWN", self.policy.track_days, matched_by)

        for candidate_artist in candidate.artists:
            for index, position in sorted(
                self._artist_references(candidate_artist),
                key=lambda ref: (self._appearance_order(ref[0]), ref[1]),
            ):
                historical_artist = self._appearances[index].track.artists[position]
                matched_by = _artist_match(candidate_artist, historical_artist)
                if matched_by is None:
                    continue
                detail = block(index, "ARTIST_COOLDOWN", self.policy.artist_days, matched_by)
                detail.update(
                    artist_id=historical_artist.artist_id,
                    artist_name=historical_artist.artist_name,
                    spotify_artist_id=historical_artist.spotify_artist_id,
                    candidate_artist_id=candidate_artist.artist_id,
                    candidate_artist_name=candidate_artist.artist_name,
                    candidate_spotify_artist_id=candidate_artist.spotify_artist_id,
                )
        details.sort(
            key=lambda row: (
                row["playlist_date"],
                row["playlist_run_id"],
                _BLOCK_ORDER.index(row["reason"]),
                row["track_id"] or 0,
                row["spotify_track_id"] or "",
                row.get("candidate_artist_id") or 0,
                row.get("candidate_spotify_artist_id") or "",
                row.get("candidate_artist_name", ""),
                row.get("artist_id") or 0,
                row.get("spotify_artist_id") or "",
                row.get("artist_name", ""),
                row["matched_by"],
            )
        )
        blocking_reasons = tuple(reason for reason in _BLOCK_ORDER if reason in blocks)
        uncertainty_reasons = tuple(
            reason for reason in _UNCERTAINTY_ORDER if reason in uncertainties
        )
        not_before = (
            max(releases)
            if releases
            and not overflow
            and not uncertainty_reasons
            and "ABSOLUTE_EXCLUSION" not in blocks
            else None
        )
        return CooldownResult(
            status="BLOCKED" if blocking_reasons else "UNKNOWN" if uncertainty_reasons else "CLEAR",
            known_history_clear=not blocking_reasons,
            blocking_reasons=blocking_reasons,
            uncertainty_reasons=uncertainty_reasons,
            not_before=not_before,
            matches=tuple(details),
        )
