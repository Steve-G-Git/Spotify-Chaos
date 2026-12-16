"""Build a bounded playlist pool from listening evidence and local curation."""

import tomllib
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from itertools import chain, islice, zip_longest
from pathlib import Path

from .catalog import SPOTIFY_ID, CatalogBudgetExhausted, CatalogClient
from .catalog_verification import (
    CatalogCache,
    CatalogProjection,
    ordered_candidates,
    verified_identity,
)
from .config import normalize_artist_name
from .cooldowns import CooldownIndex
from .decision_models import ArtistIdentity
from .discovery_affinity import adjacent_seed_affinities, order_adjacent_seeds
from .familiarity import IdentityScore
from .history_models import HistoryError
from .playlist_plan import (
    CATEGORY_TARGETS,
    PLAYLIST_SIZE,
    Candidate,
    PlanError,
    primary_artist_shortfalls,
    select_plan,
    validate_plan,
)

_HISTORY_BUCKETS = {
    "favorites": "recent_familiar_evidence",
    "rediscoveries": "older_familiar_evidence",
}
_DISCOVERY_CATEGORIES = ("adjacent_discoveries", "wildcards")
_MAX_DISCOVERY_SEEDS = 4096
UNREADABLE_CURATION_TOML = (
    "Cannot read the local curation TOML file. Check its path, permissions, and TOML syntax."
)
UNEXPECTED_CURATION_TABLES = "Use track_genres, artist_genres, and discoveries tables."
# With depth 3 for discovery, this keeps the full pool within the selector's 1,000-entry cap.
MAX_HISTORY_DEPTH = 18


@dataclass(frozen=True)
class Curation:
    tracks: dict[str, str] = field(default_factory=dict)
    artists: dict[str, str] = field(default_factory=dict)
    discoveries: dict[str, tuple[str, ...]] = field(default_factory=dict)
    search_genres: dict[str, tuple[str, str]] = field(default_factory=dict)


def read_curation(path: Path | None) -> Curation:
    if path is None:
        return Curation()
    try:
        with path.open("rb") as stream:
            data = tomllib.load(stream)
    except (OSError, ValueError):
        raise PlanError(UNREADABLE_CURATION_TOML) from None
    if data.keys() - {"track_genres", "artist_genres", "discoveries"}:
        raise PlanError(UNEXPECTED_CURATION_TABLES)

    def genre_map(table: str) -> dict[str, str]:
        entries = data.get(table, {})
        if not isinstance(entries, dict):
            raise PlanError("Genre labels must be tables keyed by Spotify IDs.")
        labels = {}
        for identity, label in entries.items():
            if not SPOTIFY_ID.fullmatch(identity) or not isinstance(label, str):
                raise PlanError("Genre labels require Spotify IDs and text values.")
            genre = normalize_artist_name(label)
            if not genre or len(genre) > 80 or not genre.isprintable():
                raise PlanError("Genre labels must contain 1 to 80 printable characters.")
            labels[identity] = genre
        return labels

    discoveries = data.get("discoveries", {})
    if not isinstance(discoveries, dict) or discoveries.keys() - set(_DISCOVERY_CATEGORIES):
        raise PlanError("Use adjacent_discoveries and wildcards lists in the discoveries table.")
    unique = set()
    seeds = {}
    for category, ids in discoveries.items():
        if not isinstance(ids, list) or len(ids) > _MAX_DISCOVERY_SEEDS:
            raise PlanError(
                f"Discovery lists require up to {_MAX_DISCOVERY_SEEDS:,} Spotify track IDs each."
            )
        for track_id in ids:
            if not isinstance(track_id, str) or not SPOTIFY_ID.fullmatch(track_id):
                raise PlanError("Discovery lists require Spotify track IDs.")
            if track_id in unique:
                raise PlanError("A Spotify track ID occurs more than once in the discovery lists.")
            unique.add(track_id)
        seeds[category] = tuple(ids)

    return Curation(genre_map("track_genres"), genre_map("artist_genres"), seeds)


@dataclass(frozen=True)
class PoolEntry:
    category: str
    track_id: str
    evidence: IdentityScore | None = None


def is_known_blocked_discovery(
    track_id: str, cooldowns: CooldownIndex, cache: CatalogCache | CatalogProjection
) -> bool:
    """Skip definite discovery blockers before the bounded pool is filled."""
    if cooldowns.is_track_blocked(track_id):
        return True
    lookup = cache.read(track_id)
    if lookup is None:
        return False
    if lookup.status in ("UNAVAILABLE", "NOT_FOUND"):
        return True
    if lookup.status != "PLAYABLE":
        return False
    identity = verified_identity(None, lookup, track_id=track_id)
    return identity is not None and cooldowns.check(identity).status == "BLOCKED"


def _prefer_history_off_cooldown(
    ranked: list[IdentityScore], cooldowns: CooldownIndex
) -> list[IdentityScore]:
    """Keep the existing order within each group and retain provisional matches."""
    clear = []
    artist_cooldown = []
    track_cooldown = []
    for item in ranked:
        track_id = item.spotify_track_id
        if track_id is not None and cooldowns.is_track_blocked(track_id):
            track_cooldown.append(item)
        elif cooldowns.is_artist_on_cooldown(
            ArtistIdentity(item.artist_id, item.artist_name, item.spotify_artist_id)
        ):
            artist_cooldown.append(item)
        else:
            clear.append(item)
    return clear + artist_cooldown + track_cooldown


def _curated_genre(curation: Curation, track_id: str, primary_artist_id: str | None) -> str:
    hint = curation.search_genres.get(track_id)
    fallback = hint[1] if hint and hint[0] == primary_artist_id else "unknown"
    return curation.tracks.get(track_id, curation.artists.get(primary_artist_id, fallback))


def _order_cold_history(
    entries: list[PoolEntry],
    curation: Curation,
    cooldowns: CooldownIndex,
    artist_links: dict[int, tuple[str, str] | None],
    ready: dict[str, PoolEntry],
) -> list[PoolEntry]:
    if not entries or entries[0].evidence is None:
        return entries
    represented = set(ready)
    hinted = []
    explore = []
    fallback = []
    for entry in entries:
        evidence = entry.evidence
        assert evidence is not None  # Each reserve window has one candidate category.
        artist_id = evidence.spotify_artist_id
        if evidence.artist_id in artist_links:
            link = artist_links[evidence.artist_id]
            if (
                link is not None
                and link[0] == normalize_artist_name(evidence.artist_name)
                and artist_id in (None, link[1])
            ):
                artist_id = link[1]
            else:
                artist_id = None
        artist = ArtistIdentity(
            evidence.artist_id, evidence.artist_name, artist_id or evidence.spotify_artist_id
        )
        if (
            artist_id in represented
            or cooldowns.is_artist_on_cooldown(artist)
            or cooldowns.settings.is_excluded_artist(artist.artist_name, artist.spotify_artist_id)
        ):
            fallback.append(entry)
        elif _curated_genre(curation, entry.track_id, artist_id) != "unknown":
            hinted.append(entry)
            if artist_id is not None:
                represented.add(artist_id)
        else:
            explore.append(entry)
    # Keep an exploratory lane even when many imported tracks have genre hints.
    ordered = [
        entry for pair in zip_longest(hinted, explore) for entry in pair if entry is not None
    ]
    return ordered + fallback


def _catalog_reserve(
    entries: Iterable[PoolEntry],
    limit: int,
    target: int,
    curation: Curation,
    cooldowns: CooldownIndex,
    cache: CatalogCache | CatalogProjection,
    *,
    cold_affinity: Mapping[str, int] | None = None,
) -> list[PoolEntry]:
    minimum_misses = min(limit - target, (limit + 4) // 5)
    ready: dict[str, PoolEntry] = {}
    never_seen = []
    artist_links: dict[int, tuple[str, str] | None] = {}
    stale_distinct: dict[str, PoolEntry] = {}
    stale_repeats = []
    stale_fallback = []
    repeats = []
    other_cached = []
    for entry in entries:
        if cooldowns.is_track_blocked(entry.track_id):
            continue
        lookup, fresh = cache.read_with_freshness(entry.track_id)
        if lookup is None:
            never_seen.append(entry)
        else:
            identity = (
                verified_identity(entry.evidence, lookup, track_id=entry.track_id)
                if lookup.status == "PLAYABLE"
                else None
            )
            primary = identity.artists[0].spotify_artist_id if identity is not None else None
            evidence = entry.evidence
            if evidence is not None and identity is not None and primary is not None:
                name = normalize_artist_name(evidence.artist_name)
                if name == normalize_artist_name(identity.artists[0].artist_name):
                    link = (name, primary)
                    if (
                        evidence.spotify_artist_id not in (None, primary)
                        or artist_links.setdefault(evidence.artist_id, link) != link
                    ):
                        artist_links[evidence.artist_id] = None
            if (
                identity is None
                or primary is None
                or _curated_genre(curation, entry.track_id, primary) == "unknown"
                or cooldowns.check(identity).status != "CLEAR"
            ):
                (other_cached if fresh else stale_fallback).append(entry)
            elif fresh:
                if primary in ready:
                    repeats.append(entry)
                else:
                    ready[primary] = entry
            elif primary in stale_distinct:
                stale_repeats.append(entry)
            else:
                stale_distinct[primary] = entry
        if (
            not cold_affinity
            and len(ready) >= limit - minimum_misses
            and len(never_seen) >= minimum_misses // 2
            and len(stale_distinct.keys() - ready.keys()) >= (minimum_misses + 1) // 2
        ):
            break

    # Alternate promising rechecks with untried tracks. Stale entries remain misses.
    if cold_affinity:
        cold_entries = {entry.track_id: entry for entry in never_seen}
        never_seen = [
            cold_entries[track_id] for track_id in order_adjacent_seeds(cold_entries, cold_affinity)
        ]
    else:
        never_seen = _order_cold_history(never_seen, curation, cooldowns, artist_links, ready)
    hints = []
    for primary, entry in stale_distinct.items():
        if primary in ready:
            stale_repeats.append(entry)
        else:
            hints.append(entry)
    misses = [
        entry for pair in zip_longest(hints, never_seen) for entry in pair if entry is not None
    ]
    misses.extend(stale_repeats)
    misses.extend(stale_fallback)

    # Leave enough misses to reach the artist target before filling with repeat primaries.
    miss_slots = min(len(misses), max(minimum_misses, target - len(ready)))
    ordered = chain(
        islice(ready.values(), limit - miss_slots),
        misses[:miss_slots],
        repeats,
        misses[miss_slots:],
        other_cached,
    )
    return list(islice(ordered, limit))


def pool_entries(
    tracks: tuple[IdentityScore, ...],
    curation: Curation,
    *,
    depth: int,
    diversify_history: bool = False,
    history_depth: int | None = None,
    cooldowns: CooldownIndex | None = None,
    is_discovery_track_blocked: Callable[[str], bool] | None = None,
    reserve_cache: CatalogCache | CatalogProjection | None = None,
    reserve_cooldowns: CooldownIndex | None = None,
) -> tuple[PoolEntry, ...]:
    if depth not in (1, 2, 3):
        raise ValueError("Pool depth must be 1 through 3.")
    if history_depth is None:
        history_depth = depth
    elif type(history_depth) is not int or not 1 <= history_depth <= MAX_HISTORY_DEPTH:
        raise ValueError(f"History depth must be 1 through {MAX_HISTORY_DEPTH}.")
    if (reserve_cache is None) != (reserve_cooldowns is None):
        raise ValueError("The catalog reserve requires a cache and cooldown index together.")

    seen = {item.spotify_track_id for item in tracks}
    affinity: dict[str, int] = {}
    if reserve_cache is not None:
        adjacent_seeds = curation.discoveries.get("adjacent_discoveries", ())
        affinity = adjacent_seed_affinities(
            tracks,
            (track_id for track_id in adjacent_seeds if track_id not in seen),
            curation.tracks,
            curation.artists,
            reserve_cache,
        )

    def window(entries: Iterable[PoolEntry], limit: int, category: str) -> list[PoolEntry]:
        if reserve_cache is not None and reserve_cooldowns is not None:
            return _catalog_reserve(
                entries,
                limit,
                CATEGORY_TARGETS[category],
                curation,
                reserve_cooldowns,
                reserve_cache,
                cold_affinity=affinity if category == "adjacent_discoveries" else None,
            )
        return list(islice(entries, limit))

    groups = []
    for category, bucket in _HISTORY_BUCKETS.items():
        limit = history_depth * CATEGORY_TARGETS[category]
        ranked = ordered_candidates(
            (item for item in tracks if item.bucket == bucket and item.spotify_track_id),
            diversify_artists=diversify_history,
        )
        if cooldowns is not None:
            ranked = _prefer_history_off_cooldown(ranked, cooldowns)
        entries = (PoolEntry(category, item.spotify_track_id, item) for item in ranked)
        groups.append(window(entries, limit, category))
    for category in _DISCOVERY_CATEGORIES:
        available = (
            track_id
            for track_id in curation.discoveries.get(category, ())
            if track_id not in seen
            and (is_discovery_track_blocked is None or not is_discovery_track_blocked(track_id))
        )
        limit = depth * CATEGORY_TARGETS[category]
        entries = (PoolEntry(category, track_id) for track_id in available)
        groups.append(window(entries, limit, category))
    return tuple(entry for batch in zip_longest(*groups) for entry in batch if entry is not None)


def _prioritize_provisional_plan(
    entries: tuple[PoolEntry, ...],
    curation: Curation,
    cooldowns: CooldownIndex,
    cache: CatalogCache,
    refresh_categories: frozenset[str] | None,
    *,
    stop_when_plan_ready: bool,
) -> tuple[tuple[PoolEntry, ...], tuple[str, ...]]:
    """Determine a recheck order from an internal, tentative plan."""
    prior = []
    expired = set()
    for entry in entries:
        lookup, fresh = cache.read_with_freshness(entry.track_id)
        if lookup is None or lookup.status != "PLAYABLE":
            continue
        if (
            not fresh
            and refresh_categories is not None
            and entry.category not in refresh_categories
        ):
            continue
        identity = verified_identity(entry.evidence, lookup, track_id=entry.track_id)
        if identity is None:
            continue
        genre = _curated_genre(curation, entry.track_id, identity.artists[0].spotify_artist_id)
        if genre == "unknown":
            continue
        # The temporary score puts every fresh option ahead of expired options of the same category.
        score = entry.evidence.score if entry.evidence else 0
        prior.append(
            Candidate(
                identity, entry.category, genre, score // 3 + (50 if fresh else 0), lookup.status
            )
        )
        if not fresh:
            expired.add(entry.track_id)
    if len(prior) < PLAYLIST_SIZE or (not expired and not stop_when_plan_ready):
        return entries, ()
    candidates = tuple(prior)
    try:
        plan = select_plan(candidates, cooldowns, allow_bonus=False)
        validate_plan(plan, candidates, cooldowns)
    except (PlanError, HistoryError):
        return entries, ()
    pending = expired.intersection(plan)
    priority = dict.fromkeys(plan, 1) if stop_when_plan_ready else {}
    priority.update(dict.fromkeys(pending, 0))
    if priority:
        entries = tuple(sorted(entries, key=lambda entry: priority.get(entry.track_id, 2)))
    return entries, plan if stop_when_plan_ready else ()


def prepare_pool(
    entries: tuple[PoolEntry, ...],
    curation: Curation,
    cooldowns: CooldownIndex,
    cache: CatalogCache | CatalogProjection,
    *,
    client: CatalogClient | None,
    confirm_authorization: Callable[[], None],
    details: bool = False,
    verify_offset: int = 0,
    skip_recent_history_tracks: bool = False,
    refresh_categories: frozenset[str] | None = None,
    reserve_targets: Mapping[str, int] | None = None,
    skip_recent_discovery_tracks: bool = False,
    prioritize_provisional: bool = False,
    stop_when_plan_ready: bool = False,
) -> tuple[tuple[Candidate, ...], dict]:
    """Reuse fresh cache entries and optionally fill misses in selected categories."""
    if client is not None and client.request_budget is None:
        raise ValueError("Pool catalog verification requires a request budget.")
    if client is not None and isinstance(cache, CatalogProjection):
        raise ValueError("Catalog projection requires offline preparation.")

    candidates = []
    counts = {category: Counter() for category in CATEGORY_TARGETS}
    primary_artists: dict[str, set[str]] = {category: set() for category in CATEGORY_TARGETS}
    unlabeled_artists: dict[str, set[str]] = {category: set() for category in CATEGORY_TARGETS}
    cache_hits = 0
    catalog_enabled = client is not None
    private_rows = []
    witness: tuple[str, ...] = ()
    confirm_authorization()
    if (
        prioritize_provisional
        and verify_offset == 0
        and client is not None
        and client.requests_sent < client.request_budget
    ):
        entries, witness = _prioritize_provisional_plan(
            entries,
            curation,
            cooldowns,
            cache,
            refresh_categories,
            stop_when_plan_ready=stop_when_plan_ready,
        )
        confirm_authorization()
    unchecked_witness_ids = set(witness)
    for position, entry in enumerate(entries):
        track_id = entry.track_id
        outcomes = counts[entry.category]
        skip_exact_cooldown = (
            skip_recent_history_tracks
            if entry.evidence is not None
            else skip_recent_discovery_tracks and entry.category in _DISCOVERY_CATEGORIES
        )
        if skip_exact_cooldown and cooldowns.is_track_blocked(track_id):
            outcomes["COOLDOWN_BLOCKED"] += 1
            continue
        lookup = cache.read(track_id)
        cache_hit = lookup is not None
        if cache_hit:
            cache_hits += 1
        elif (
            client is not None
            and catalog_enabled
            and position >= verify_offset
            and (refresh_categories is None or entry.category in refresh_categories)
            and client.requests_sent < client.request_budget
        ):
            try:
                lookup = client.lookup_track(track_id)
            except CatalogBudgetExhausted:
                catalog_enabled = False
            else:
                confirm_authorization()
                cache.write(track_id, lookup)
        if lookup is None:
            outcomes["CACHE_MISS"] += 1
            continue
        if lookup.status != "PLAYABLE":
            outcomes[lookup.status] += 1
            continue
        identity = verified_identity(entry.evidence, lookup, track_id=track_id)
        if identity is None:
            outcomes["IDENTITY_UNVERIFIED"] += 1
            continue
        cooldown = cooldowns.check(identity)
        if cooldown.status != "CLEAR":
            reason = (
                "EXCLUDED"
                if "ABSOLUTE_EXCLUSION" in cooldown.blocking_reasons
                else f"COOLDOWN_{cooldown.status}"
            )
            outcomes[reason] += 1
            continue
        primary = identity.artists[0]
        genre = _curated_genre(curation, track_id, primary.spotify_artist_id)
        if details:
            private_rows.append(
                {
                    "category": entry.category,
                    "track_id": track_id,
                    "track": identity.track_name,
                    "primary_artist_id": primary.spotify_artist_id,
                    "primary_artist": primary.artist_name,
                    "genre": genre,
                }
            )
        if genre == "unknown":
            outcomes["UNKNOWN_GENRE"] += 1
            if primary.spotify_artist_id is not None:
                unlabeled_artists[entry.category].add(primary.spotify_artist_id)
            continue
        outcomes["ELIGIBLE"] += 1
        if primary.spotify_artist_id is not None:
            primary_artists[entry.category].add(primary.spotify_artist_id)
        candidates.append(
            Candidate(
                identity,
                entry.category,
                genre,
                entry.evidence.score if entry.evidence else 0,
                lookup.status,
            )
        )
        if track_id in unchecked_witness_ids and (
            cache_hit or cache.fresh_through is None or cache.read(track_id) == lookup
        ):
            unchecked_witness_ids.remove(track_id)
            if not unchecked_witness_ids:
                try:
                    validate_plan(witness, tuple(candidates), cooldowns)
                except PlanError:
                    pass
                else:
                    catalog_enabled = False
    confirm_authorization()
    distinct_artists = len(set().union(*primary_artists.values()))
    report = {
        "distinct_primary_artist_count": distinct_artists,
        "minimum_artist_shortfall": max(0, PLAYLIST_SIZE - distinct_artists),
        "category_status_counts": {
            category: dict(outcomes) for category, outcomes in counts.items()
        },
        "eligible_counts": {
            category: outcomes["ELIGIBLE"] for category, outcomes in counts.items()
        },
        "eligible_primary_artist_counts": {
            category: len(artists) for category, artists in primary_artists.items()
        },
        "unlabeled_primary_artist_counts": {
            category: len(artists - primary_artists[category])
            for category, artists in unlabeled_artists.items()
        },
        "primary_artist_shortfalls": primary_artist_shortfalls(primary_artists),
        "cache_hits": cache_hits,
        "verify_offset": verify_offset,
        "catalog_http_attempts": client.requests_sent if client is not None else 0,
        "catalog_http_attempt_budget": client.request_budget if client is not None else 0,
    }
    if reserve_targets is not None:
        report["reserve_primary_artist_shortfalls"] = primary_artist_shortfalls(
            primary_artists, targets=reserve_targets
        )
    if details:
        report["private_candidates"] = private_rows
    return tuple(candidates), report
