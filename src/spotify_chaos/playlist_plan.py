"""Offline selection and independent validation for prepared, labeled candidates."""

from collections import Counter
from collections.abc import Iterator, Mapping, Set
from dataclasses import dataclass
from functools import lru_cache
from heapq import heapify, heappop, heappush
from itertools import combinations
from types import MappingProxyType
from typing import TypedDict

from .catalog import SPOTIFY_ID
from .cooldowns import CooldownIndex
from .decision_models import ArtistIdentity, TrackIdentity
from .errors import ChaosError

CATEGORY_TARGETS = MappingProxyType(
    {"favorites": 20, "rediscoveries": 26, "adjacent_discoveries": 35, "wildcards": 9}
)
PLAYLIST_SIZE = sum(CATEGORY_TARGETS.values())
# Preserve the single, journaled Spotify upload (up to 100 URIs).
MAX_PLAYLIST_SIZE = 100
SEARCH_EXHAUSTED = "Selection search budget exhausted before finding a valid plan."


class PlanError(ChaosError):
    """The supplied pool could not produce a validated plan."""


class _SearchBudgetExhausted(Exception):
    """A search still had candidate branches when its budget ran out."""


@dataclass(frozen=True)
class Candidate:
    identity: TrackIdentity
    category: str
    genre: str
    score: int
    availability: str


@dataclass(frozen=True, slots=True)
class _SelectionOption:
    track_id: str
    primary_artist_id: str
    artist_ids: frozenset[str]
    genre: str


class PrimaryArtistShortfall(TypedDict):
    categories: tuple[str, ...]
    artists_needed: int
    artists_available: int


def primary_artist_shortfalls(
    artist_sets: Mapping[str, Set[str]], *, targets: Mapping[str, int] = CATEGORY_TARGETS
) -> list[PrimaryArtistShortfall]:
    """Find the smallest category subsets lacking distinct verified primary artists."""
    shortfalls: list[PrimaryArtistShortfall] = []
    for size in range(1, len(targets) + 1):
        for categories in combinations(targets, size):
            subset = set(categories)
            if any(subset.issuperset(shortfall["categories"]) for shortfall in shortfalls):
                continue
            needed = sum(targets[name] for name in categories)
            available = len(set().union(*(artist_sets.get(name, ()) for name in categories)))
            if available < needed:
                shortfalls.append(
                    {
                        "categories": categories,
                        "artists_needed": needed,
                        "artists_available": available,
                    }
                )
    return shortfalls


def _eligible(candidate: Candidate, cooldowns: CooldownIndex) -> bool:
    identity = candidate.identity
    track_id = identity.spotify_track_id
    return (
        candidate.category in CATEGORY_TARGETS
        and bool(candidate.genre.strip())
        and candidate.genre.strip().casefold() != "unknown"
        and type(candidate.score) is int
        and 0 <= candidate.score <= 100
        and candidate.availability == "PLAYABLE"
        and identity.catalog_verified
        and identity.credits_verified
        and track_id is not None
        and SPOTIFY_ID.fullmatch(track_id) is not None
        and cooldowns.check(identity).status == "CLEAR"
    )


def validate_plan(
    ordered_ids: tuple[str, ...], pool: tuple[Candidate, ...], cooldowns: CooldownIndex
) -> dict[str, int]:
    """Recheck the complete ordered ID list against its original candidate pool."""
    size = len(ordered_ids)
    if not PLAYLIST_SIZE <= size <= MAX_PLAYLIST_SIZE or len(set(ordered_ids)) != size:
        raise PlanError("Expected 90 to 100 distinct Spotify track IDs.")
    candidates = _index_pool(pool)
    counts: Counter[str] = Counter()
    credited_artists: set[str] = set()
    previous_genre = None
    for track_id in ordered_ids:
        candidate = candidates.get(track_id)
        if candidate is None or not _eligible(candidate, cooldowns):
            raise PlanError("The plan includes an ineligible or unknown track.")
        artists = _artist_ids(candidate)
        if credited_artists.intersection(artists):
            raise PlanError("The plan repeats a credited artist.")
        credited_artists.update(artists)
        genre = _genre(candidate)
        if genre == previous_genre:
            raise PlanError("Adjacent tracks share a genre.")
        previous_genre = genre
        counts[candidate.category] += 1
    if any(counts[name] < target for name, target in CATEGORY_TARGETS.items()):
        raise PlanError("The plan has incorrect category counts.")
    return dict(counts)


def _genre(candidate: Candidate) -> str:
    return " ".join(candidate.genre.casefold().split())


def _artist_ids(candidate: Candidate) -> frozenset[str]:
    return frozenset(
        artist.spotify_artist_id
        for artist in candidate.identity.artists
        if artist.spotify_artist_id is not None
    )


def _index_pool(pool: tuple[Candidate, ...]) -> dict[str, Candidate]:
    if len(pool) > 1000:
        raise PlanError("Supply at most 1,000 prepared candidates.")
    by_id = {}
    for candidate in pool:
        track_id = candidate.identity.spotify_track_id
        if track_id is None:
            continue
        if track_id in by_id:
            raise PlanError("The candidate pool repeats a Spotify track ID.")
        by_id[track_id] = candidate
    return by_id


def _option_indices(mask: int) -> Iterator[int]:
    while mask:
        bit = mask & -mask
        yield bit.bit_length() - 1
        mask ^= bit


def _select_constrained(
    groups: list[list[_SelectionOption]], targets: list[int], genre_limit: int, search_budget: int
) -> list[tuple[str, str]] | None:
    """Search the most constrained category at each step using current candidate masks."""
    options = [option for group in groups for option in group]
    domains = []
    offset = 0
    for group in groups:
        domains.append(((1 << len(group)) - 1) << offset)
        offset += len(group)

    artist_options: dict[str, int] = {}
    genre_options: dict[str, int] = {}
    primary_indices: dict[str, int] = {}
    primary_bits = []
    for index, option in enumerate(options):
        bit = 1 << index
        genre_options[option.genre] = genre_options.get(option.genre, 0) | bit
        for artist in option.artist_ids:
            artist_options[artist] = artist_options.get(artist, 0) | bit
        primary = primary_indices.setdefault(option.primary_artist_id, len(primary_indices))
        primary_bits.append(1 << primary)
    conflicts = []
    secondary_conflicts = []
    for option in options:
        mask = 0
        for artist in option.artist_ids:
            mask |= artist_options[artist]
        conflicts.append(mask)
        secondary_conflicts.append(mask & ~artist_options[option.primary_artist_id])

    subsets = tuple(
        group_indices
        for size in range(2, len(groups) + 1)
        for group_indices in combinations(range(len(groups)), size)
    )
    capped_genres = [
        (genre, mask) for genre, mask in genre_options.items() if mask.bit_count() > genre_limit
    ]
    chosen: list[tuple[str, str]] = []
    genre_counts: Counter[str] = Counter()
    remaining_budget = search_budget

    @lru_cache(maxsize=4096)
    def primary_mask(domain: int) -> int:
        mask = 0
        for index in _option_indices(domain):
            mask |= primary_bits[index]
        return mask

    def fill(available: tuple[int, ...], needed: tuple[int, ...]) -> bool:
        nonlocal remaining_budget
        if len(chosen) == PLAYLIST_SIZE:
            return True
        primary_masks = tuple(primary_mask(domain) for domain in available)
        headroom = tuple(mask.bit_count() - count for mask, count in zip(primary_masks, needed))
        if min(headroom) < 0:
            return False
        for indices in subsets:
            artists = required = 0
            for index in indices:
                artists |= primary_masks[index]
                required += needed[index]
            if artists.bit_count() < required:
                return False

        live_options = 0
        for domain in available:
            live_options |= domain
        for genre, mask in capped_genres:
            capacity = genre_limit - genre_counts[genre]
            if (live_options & mask).bit_count() <= capacity:
                continue
            mandatory = sum(
                max(0, count - primary_mask(domain & ~mask).bit_count())
                for domain, count in zip(available, needed)
            )
            if mandatory > capacity:
                return False

        category = min(
            (index for index, count in enumerate(needed) if count),
            key=lambda index: (
                headroom[index],
                available[index].bit_count() - needed[index],
                index,
            ),
        )
        remaining = available[category]
        # Preserve alternatives lost to secondary credits before comparing all conflicts.
        choices = sorted(
            _option_indices(remaining),
            key=lambda index: (
                (live_options & secondary_conflicts[index]).bit_count(),
                (live_options & conflicts[index]).bit_count(),
            ),
        )
        next_needed = tuple(count - (index == category) for index, count in enumerate(needed))
        next_domains = list(available)
        for index in choices:
            if remaining.bit_count() < needed[category]:
                break
            if remaining_budget == 0:
                raise _SearchBudgetExhausted
            remaining_budget -= 1
            option = options[index]
            # Earlier sibling choices stay excluded, so every set is tried only once.
            remaining ^= 1 << index
            next_domains[category] = remaining if next_needed[category] else 0
            keep = ~conflicts[index]
            genre_counts[option.genre] += 1
            if genre_counts[option.genre] == genre_limit:
                keep &= ~genre_options[option.genre]
            chosen.append((option.track_id, option.genre))
            if fill(tuple(domain & keep for domain in next_domains), next_needed):
                return True
            chosen.pop()
            genre_counts[option.genre] -= 1
        return False

    return chosen if fill(tuple(domains), tuple(targets)) else None


def _add_surplus(chosen: list[tuple[str, str]], groups: dict[str, list[_SelectionOption]]) -> None:
    """Add bonuses only from surplus beyond at least one more full mix.

    Set aside disjoint mixes from the current candidates before taking extras.
    This is a conservative local check, not a guarantee of future availability.
    No lookups or extra catalog attempts are made for bonus tracks.
    """
    by_id = {option.track_id: option for group in groups.values() for option in group}
    if len(by_id) <= 2 * PLAYLIST_SIZE:
        return
    protected = set()
    reserve = chosen
    spare_mixes = 0
    while True:
        for track_id, _ in reserve:
            protected.update(by_id[track_id].artist_ids)
        remaining = {
            name: [option for option in groups[name] if protected.isdisjoint(option.artist_ids)]
            for name in CATEGORY_TARGETS
        }
        available = {item.primary_artist_id for group in remaining.values() for item in group}
        if len(available) < PLAYLIST_SIZE:
            break
        # Never spend a full planning budget trying to earn optional tracks.
        try:
            spare = _select_constrained(
                list(remaining.values()),
                list(CATEGORY_TARGETS.values()),
                (PLAYLIST_SIZE + 1) // 2,
                PLAYLIST_SIZE * 2,
            )
        except _SearchBudgetExhausted:
            return
        if not spare:
            break
        reserve = spare
        spare_mixes += 1

    if not spare_mixes:
        return
    genres = Counter(genre for _, genre in chosen)
    counts = Counter(CATEGORY_TARGETS)
    while len(chosen) < MAX_PLAYLIST_SIZE:
        # Prefer the least represented category relative to its base share.
        limit = (len(chosen) + 2) // 2
        for name in sorted(CATEGORY_TARGETS, key=lambda key: counts[key] / CATEGORY_TARGETS[key]):
            option = next(
                (
                    item
                    for item in remaining[name]
                    if genres[item.genre] < limit and protected.isdisjoint(item.artist_ids)
                ),
                None,
            )
            if option is not None:
                chosen.append((option.track_id, option.genre))
                protected.update(option.artist_ids)
                counts[name] += 1
                genres[option.genre] += 1
                break
        else:
            break


def select_plan(
    pool: tuple[Candidate, ...],
    cooldowns: CooldownIndex,
    *,
    search_budget: int = 20_000,
    allow_bonus: bool = True,
) -> tuple[str, ...]:
    """Fill the required mix, add safe surplus tracks, then interleave all genres."""
    if type(search_budget) is not int or not 1 <= search_budget <= 100_000:
        raise PlanError("Selection search budget must be 1 through 100,000.")
    groups: dict[str, list[tuple[str, Candidate]]] = {name: [] for name in CATEGORY_TARGETS}
    for track_id, candidate in _index_pool(pool).items():
        if _eligible(candidate, cooldowns):
            groups[candidate.category].append((track_id, candidate))
    if sum(map(len, groups.values())) < PLAYLIST_SIZE:
        raise PlanError("The eligible pool falls short of the 90-track minimum.")
    if any(len(groups[name]) < target for name, target in CATEGORY_TARGETS.items()):
        raise PlanError("The eligible pool falls short of at least one category target.")
    categories = sorted(groups, key=lambda name: len(groups[name]) - CATEGORY_TARGETS[name])
    targets = [CATEGORY_TARGETS[name] for name in categories]
    ranked_groups: list[list[_SelectionOption]] = []
    for name in categories:
        options = []
        for track_id, candidate in sorted(groups[name], key=lambda item: (-item[1].score, item[0])):
            primary_artist_id = candidate.identity.artists[0].spotify_artist_id
            assert primary_artist_id is not None  # Cooldown validation checked verified credits.
            options.append(
                _SelectionOption(
                    track_id, primary_artist_id, _artist_ids(candidate), _genre(candidate)
                )
            )
        ranked_groups.append(options)

    chosen: list[tuple[str, str]] = []
    used_artists: set[str] = set()
    genre_counts: Counter[str] = Counter()
    genre_limit = (PLAYLIST_SIZE + 1) // 2
    # Keep small diagnostic budgets on the ranked search. Larger budgets leave
    # room to restart with a different order if the ranked search gets stuck.
    fast_budget = search_budget if search_budget < 4 * PLAYLIST_SIZE else search_budget // 2
    remaining_budget = fast_budget

    def available(option: _SelectionOption) -> bool:
        return genre_counts[option.genre] < genre_limit and used_artists.isdisjoint(
            option.artist_ids
        )

    def can_fill(category_index: int, start: int, remaining: int) -> bool:
        all_primary_artists: set[str] = set()
        total_needed = 0
        for index in range(category_index, len(ranked_groups)):
            offset, needed = (start, remaining) if index == category_index else (0, targets[index])
            options = ranked_groups[index]
            primary_artists = {
                option.primary_artist_id for option in options[offset:] if available(option)
            }
            # Any valid selection uses a distinct primary artist for every seat.
            # Future credited-artist and genre conflicts can only lower this bound.
            if len(primary_artists) < needed:
                return False
            all_primary_artists.update(primary_artists)
            total_needed += needed
        return len(all_primary_artists) >= total_needed

    def fill(category_index: int, start: int, remaining: int) -> bool:
        nonlocal remaining_budget
        if len(chosen) == PLAYLIST_SIZE:
            return True
        if remaining == 0:
            category_index += 1
            start = 0
            remaining = targets[category_index]
        if not can_fill(category_index, start, remaining):
            return False
        entries = ranked_groups[category_index]
        for index in range(start, len(entries) - remaining + 1):
            if remaining_budget == 0:
                raise _SearchBudgetExhausted
            remaining_budget -= 1
            option = entries[index]
            if not available(option):
                continue
            chosen.append((option.track_id, option.genre))
            used_artists.update(option.artist_ids)
            genre_counts[option.genre] += 1
            if fill(category_index, index + 1, remaining - 1):
                return True
            genre_counts[option.genre] -= 1
            used_artists.difference_update(option.artist_ids)
            chosen.pop()
        return False

    try:
        selected = chosen if fill(0, 0, targets[0]) else None
    except _SearchBudgetExhausted:
        fallback_budget = search_budget - fast_budget
        if fallback_budget == 0:
            raise PlanError(SEARCH_EXHAUSTED) from None
        try:
            selected = _select_constrained(ranked_groups, targets, genre_limit, fallback_budget)
        except _SearchBudgetExhausted:
            raise PlanError(SEARCH_EXHAUSTED) from None
    if selected is None:
        raise PlanError("No plan satisfies the category, artist, and genre rules in this pool.")

    if allow_bonus:
        _add_surplus(selected, dict(zip(categories, ranked_groups, strict=True)))

    by_genre: dict[str, list[str]] = {}
    for track_id, genre in reversed(selected):
        by_genre.setdefault(genre, []).append(track_id)
    queue = [(-len(tracks), genre) for genre, tracks in by_genre.items()]
    heapify(queue)
    held = None
    ordered = []
    while queue:
        count, genre = heappop(queue)
        ordered.append(by_genre[genre].pop())
        if held is not None:
            heappush(queue, held)
        held = (count + 1, genre) if count < -1 else None
    return tuple(ordered)


def demo_pool() -> tuple[Candidate, ...]:
    """Invented input for the offline smoke test only."""
    pool = []
    for category, target in CATEGORY_TARGETS.items():
        for _ in range(target + 3):
            idx = len(pool)
            pool.append(
                Candidate(
                    TrackIdentity(
                        None,
                        f"Synthetic track {idx}",
                        f"T{idx:021}",
                        (ArtistIdentity(None, f"Synthetic artist {idx}", f"A{idx:021}"),),
                        catalog_verified=True,
                        credits_verified=True,
                    ),
                    category,
                    ("rock", "soul", "electronic", "jazz")[idx % 4],
                    100 - idx % 20,
                    "PLAYABLE",
                )
            )
    return tuple(pool)
