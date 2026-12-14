"""Use local familiarity and curated genre relationships to rank adjacent seeds."""

from collections import Counter
from collections.abc import Iterable, Mapping

from .catalog_verification import CatalogCache, CatalogProjection, verified_identity
from .config import normalize_artist_name
from .familiarity import IdentityScore

_FAVORITE = "recent_familiar_evidence"
_REDISCOVERY = "older_familiar_evidence"
_MAX_CACHE_READS = 128
_MAX_CACHE_READS_PER_ARTIST = 2
_ALIASES = {
    "alt rock": "alternative rock",
    "alt-rock": "alternative rock",
    "hip-hop": "hip hop",
    "pop-punk": "pop punk",
    "post hardcore": "post-hardcore",
    "post punk": "post-punk",
}
_NEIGHBORS = (
    ("grunge", "alternative rock"),
    ("grunge", "hard rock"),
    ("alternative rock", "indie rock"),
    ("alternative rock", "alternative metal"),
    ("indie rock", "indie pop"),
    ("dream pop", "indie pop"),
    ("dream pop", "shoegaze"),
    ("punk rock", "pop punk"),
    ("punk rock", "ska punk"),
    ("punk rock", "folk punk"),
    ("punk rock", "hardcore punk"),
    ("hardcore punk", "post-hardcore"),
    ("emo", "post-hardcore"),
    ("emo", "pop punk"),
    ("post-punk", "new wave"),
    ("folk", "folk rock"),
    ("folk", "indie folk"),
    ("hip hop", "boom bap"),
    ("hip hop", "alternative hip hop"),
    ("alternative hip hop", "jazz rap"),
    ("soul", "funk"),
    ("funk", "electro funk"),
    ("blues", "blues rock"),
    ("reggae", "dub"),
)


def _genre(label: str) -> str:
    label = normalize_artist_name(label)
    return _ALIASES.get(label, label) if label != "unknown" else ""


def _genre_weights(
    history: Iterable[IdentityScore],
    track_genres: Mapping[str, str],
    artist_genres: Mapping[str, str],
    cache: CatalogCache | CatalogProjection,
) -> Counter[str]:
    ranked = sorted(
        (
            item
            for item in history
            if item.qualifying_plays > 0 and item.bucket in (_FAVORITE, _REDISCOVERY)
        ),
        key=lambda item: (item.bucket != _FAVORITE, -item.score, item.identity_id),
    )
    votes: dict[int, tuple[str, str | None, int]] = {}
    for item in ranked:
        label = _genre(
            track_genres.get(item.spotify_track_id, artist_genres.get(item.spotify_artist_id, ""))
        )
        if label:
            weight = 2 if item.bucket == _FAVORITE else 1
            votes.setdefault(item.artist_id, (label, item.spotify_artist_id, weight))

    attempts: Counter[int] = Counter()
    remaining_reads = _MAX_CACHE_READS if artist_genres else 0
    for item in ranked:
        if not remaining_reads:
            break
        track_id = item.spotify_track_id
        if (
            item.artist_id in votes
            or item.spotify_artist_id is not None
            or track_id is None
            or track_id in track_genres
            or attempts[item.artist_id] >= _MAX_CACHE_READS_PER_ARTIST
        ):
            continue
        attempts[item.artist_id] += 1
        remaining_reads -= 1
        lookup, _ = cache.read_with_freshness(track_id)
        if lookup is None or lookup.status != "PLAYABLE":
            continue
        identity = verified_identity(item, lookup, track_id=track_id)
        if identity is None:
            continue
        primary = identity.artists[0]
        if normalize_artist_name(primary.artist_name) != normalize_artist_name(item.artist_name):
            continue
        label = _genre(artist_genres.get(primary.spotify_artist_id, ""))
        if label:
            weight = 2 if item.bucket == _FAVORITE else 1
            votes[item.artist_id] = (label, primary.spotify_artist_id, weight)

    weights: Counter[str] = Counter()
    represented = set()
    for label, spotify_id, weight in votes.values():
        if spotify_id is not None:
            if spotify_id in represented:
                continue
            represented.add(spotify_id)
        weights[label] += weight
    return weights


def adjacent_seed_affinities(
    history: Iterable[IdentityScore],
    seed_ids: Iterable[str],
    track_genres: Mapping[str, str],
    artist_genres: Mapping[str, str],
    cache: CatalogCache | CatalogProjection,
) -> dict[str, int]:
    """Score only existing seed labels, using direct taste and one-hop neighbors."""
    labels = {track_id: _genre(track_genres.get(track_id, "")) for track_id in seed_ids}
    if not any(labels.values()):
        return {}
    taste = _genre_weights(history, track_genres, artist_genres, cache)
    affinity = Counter({label: 2 * weight for label, weight in taste.items()})
    for left, right in _NEIGHBORS:
        affinity[left] += taste[right]
        affinity[right] += taste[left]
    return {track_id: affinity[label] for track_id, label in labels.items() if affinity[label]}


def order_adjacent_seeds(seed_ids: Iterable[str], affinities: Mapping[str, int]) -> list[str]:
    """Alternate affinity picks with the earliest remaining seed in curated order."""
    original_order = list(seed_ids)
    preferred = sorted(
        (track_id for track_id in original_order if affinities.get(track_id)),
        key=lambda track_id: -affinities[track_id],
    )
    original = iter(original_order)
    ordered = []
    selected: set[str] = set()
    for track_id in preferred:
        if track_id in selected:
            continue
        ordered.append(track_id)
        selected.add(track_id)
        for next_id in original:
            if next_id not in selected:
                ordered.append(next_id)
                selected.add(next_id)
                break
    ordered.extend(track_id for track_id in original if track_id not in selected)
    return ordered
