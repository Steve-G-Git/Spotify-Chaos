import json
from dataclasses import replace
from datetime import date
from unittest.mock import Mock

import pytest
from test_catalog import client, response, track
from test_familiarity import scored, three_plays
from test_history_import import extended, write_history

from spotify_chaos.catalog import Artist, CatalogTrack, TrackLookup
from spotify_chaos.catalog_verification import CatalogCache
from spotify_chaos.cli import main
from spotify_chaos.config import Settings
from spotify_chaos.cooldowns import CooldownIndex
from spotify_chaos.decision_models import ArtistIdentity, ChaosAppearance, TrackIdentity
from spotify_chaos.discovery_affinity import adjacent_seed_affinities
from spotify_chaos.playlist_plan import (
    CATEGORY_TARGETS,
    PlanError,
    demo_pool,
    select_plan,
    validate_plan,
)
from spotify_chaos.playlist_pool import (
    MAX_HISTORY_DEPTH,
    Curation,
    PoolEntry,
    is_known_blocked_discovery,
    pool_entries,
    prepare_pool,
    read_curation,
)

AS_OF = date(2026, 11, 18)
TARGET = date(2026, 11, 19)


@pytest.mark.parametrize(
    ("category", "bucket", "limit"),
    [
        ("favorites", "recent_familiar_evidence", 60),
        ("rediscoveries", "older_familiar_evidence", 78),
    ],
)
def test_opt_in_history_diversity_prefers_distinct_artists_before_cutoff(category, bucket, limit):
    (template,) = scored(three_plays()).tracks
    ranked = [
        replace(
            template,
            identity_id=index,
            track_id=index,
            spotify_track_id=f"T{index:021}",
            bucket=bucket,
        )
        for index in range(1, limit + 2)
    ]
    ranked[-1] = replace(ranked[-1], artist_id=2, artist_name="Another fixture artist")
    history = tuple(reversed(ranked))
    discoveries = {"adjacent_discoveries": ("A" * 22, "B" * 22), "wildcards": ("W" * 22,)}
    curation = Curation(discoveries=discoveries)

    default = pool_entries(history, curation, depth=3)
    diverse = pool_entries(history, curation, depth=3, diversify_history=True)

    assert [entry.evidence for entry in default if entry.category == category] == ranked[:limit]
    assert [entry.evidence for entry in diverse if entry.category == category] == [
        ranked[0],
        ranked[-1],
        *ranked[1 : limit - 1],
    ]
    for discovery, ids in discoveries.items():
        expected = [PoolEntry(discovery, track_id) for track_id in ids]
        assert [entry for entry in default if entry.category == discovery] == expected
        assert [entry for entry in diverse if entry.category == discovery] == expected


def test_history_depth_widens_only_ranked_history_windows():
    (template,) = scored(three_plays()).tracks
    ranked = {}
    for prefix, category, bucket in (
        ("F", "favorites", "recent_familiar_evidence"),
        ("R", "rediscoveries", "older_familiar_evidence"),
    ):
        count = MAX_HISTORY_DEPTH * CATEGORY_TARGETS[category] + 1
        ranked[category] = [
            replace(
                template,
                identity_id=index,
                track_id=index,
                spotify_track_id=f"{prefix}{index:021}",
                bucket=bucket,
            )
            for index in range(1, count + 1)
        ]
    history = tuple(reversed(ranked["favorites"] + ranked["rediscoveries"]))
    discoveries = {
        "adjacent_discoveries": tuple(f"D{index:021}" for index in range(106)),
        "wildcards": tuple(f"W{index:021}" for index in range(28)),
    }
    curation = Curation(discoveries=discoveries)

    default = pool_entries(history, curation, depth=3)
    assert default == pool_entries(history, curation, depth=3, history_depth=3)
    wide = pool_entries(history, curation, depth=3, history_depth=MAX_HISTORY_DEPTH)

    for category, tracks in ranked.items():
        target = CATEGORY_TARGETS[category]
        assert [entry.evidence for entry in default if entry.category == category] == tracks[
            : 3 * target
        ]
        assert [entry.evidence for entry in wide if entry.category == category] == tracks[:-1]
    for category, ids in discoveries.items():
        bounded = ids[: 3 * CATEGORY_TARGETS[category]]
        assert tuple(entry.track_id for entry in default if entry.category == category) == bounded
        assert tuple(entry.track_id for entry in wide if entry.category == category) == bounded


@pytest.mark.parametrize("category", ["adjacent_discoveries", "wildcards"])
def test_discovery_exact_track_cooldown_passes_over_blocked_seeds_before_limit(category):
    limit = CATEGORY_TARGETS[category]
    ids = tuple(f"D{index:021}" for index in range(limit + 5))
    already_heard = ids[1]
    blocked = {ids[0], ids[2]}
    (evidence,) = scored(three_plays(spotify_track_id=already_heard)).tracks
    curation = Curation(discoveries={category: ids})
    is_blocked = Mock(side_effect=blocked.__contains__)

    baseline = pool_entries((evidence,), curation, depth=1)
    filtered = pool_entries((evidence,), curation, depth=1, is_discovery_track_blocked=is_blocked)

    assert [entry.track_id for entry in baseline if entry.category == category] == [
        ids[0],
        *ids[2 : limit + 1],
    ]
    assert [entry.track_id for entry in filtered if entry.category == category] == list(
        ids[3 : limit + 3]
    )
    assert [call.args[0] for call in is_blocked.call_args_list] == [ids[0], *ids[2 : limit + 3]]


def test_known_discovery_track_cooldown_does_not_read_cache():
    settings = Settings()
    track_id = "T" * 22
    artist = ArtistIdentity(None, "Past artist", "P" * 22)
    appearance = ChaosAppearance(
        1,
        AS_OF,
        "verified",
        TrackIdentity(None, "Prior recording", track_id, (artist,), True, True),
    )
    cooldowns = CooldownIndex(
        (appearance,), settings, target_date=TARGET, policy=settings.cooldowns
    )
    cache = Mock(spec=CatalogCache)

    assert is_known_blocked_discovery(track_id, cooldowns, cache)
    cache.read.assert_not_called()


def test_discovery_window_passes_over_cached_artist_blocks_and_unavailable_tracks(tmp_path):
    settings = Settings(data_dir=tmp_path)
    cache = CatalogCache(settings, 123)
    prior = Artist("P" * 22, "Past artist")
    other = Artist("O" * 22, "Different artist")
    excluded = Artist("E" * 22, "Blue October")
    appearance = ChaosAppearance(
        1,
        AS_OF,
        "verified",
        TrackIdentity(
            None,
            "Prior recording",
            "T" * 22,
            (ArtistIdentity(None, prior.name, prior.id),),
            True,
            True,
        ),
    )
    cooldowns = CooldownIndex(
        (appearance,), settings, target_date=TARGET, policy=settings.cooldowns
    )
    category = "adjacent_discoveries"
    limit = 3 * CATEGORY_TARGETS[category]
    blocked = tuple(f"D{index:021}" for index in range(limit))
    miss, unknown, incomplete, clear = (letter * 22 for letter in "MUIC")
    tail = (miss, unknown, incomplete, clear)
    curation = Curation(discoveries={category: blocked + tail}, tracks={clear: "rock"})

    def cache_track(track_id, status, artists):
        item = CatalogTrack(track_id, f"spotify:track:{track_id}", "Fixture track", artists)
        cache.write(track_id, TrackLookup(status, item))

    block_cases = (
        ("PLAYABLE", (prior,)),
        ("PLAYABLE", (other, prior)),
        ("PLAYABLE", (other, excluded)),
        ("UNAVAILABLE", (other,)),
    )
    for index, track_id in enumerate(blocked):
        if index % 5 == 4:
            cache.write(track_id, TrackLookup("NOT_FOUND"))
        else:
            cache_track(track_id, *block_cases[index % 5])
    cache_track(unknown, "AVAILABILITY_UNKNOWN", (prior,))
    cache_track(incomplete, "PLAYABLE", ())
    cache_track(clear, "PLAYABLE", (other,))

    baseline = pool_entries((), curation, depth=3)
    filtered = pool_entries(
        (),
        curation,
        depth=3,
        is_discovery_track_blocked=lambda track_id: is_known_blocked_discovery(
            track_id, cooldowns, cache
        ),
    )
    assert [entry.track_id for entry in baseline] == list(blocked)
    assert [entry.track_id for entry in filtered] == list(tail)

    candidates, report = prepare_pool(
        filtered,
        curation,
        cooldowns,
        cache,
        client=None,
        confirm_authorization=lambda: None,
    )
    assert [candidate.identity.spotify_track_id for candidate in candidates] == [clear]
    assert report["category_status_counts"][category] == {
        "CACHE_MISS": 2,
        "AVAILABILITY_UNKNOWN": 1,
        "ELIGIBLE": 1,
    }


@pytest.mark.parametrize(
    ("category", "bucket"),
    [("favorites", "recent_familiar_evidence"), ("adjacent_discoveries", None)],
)
@pytest.mark.parametrize("depth", [1, 2])
def test_catalog_reserve_recovers_fresh_distinct_tracks_past_cutoff(
    tmp_path, category, bucket, depth
):
    settings = Settings(data_dir=tmp_path)
    prior = ArtistIdentity(None, "Past artist", "P" * 22)
    history_row = ChaosAppearance(
        1, AS_OF, "verified", TrackIdentity(None, "Prior recording", "T" * 22, (prior,), True, True)
    )
    cooldowns = CooldownIndex(
        (history_row,), settings, target_date=TARGET, policy=settings.cooldowns
    )
    now = 0
    cache = CatalogCache(settings, 123, clock=lambda: now)
    target = CATEGORY_TARGETS[category]
    limit = depth * target
    miss_slots = (limit + 4) // 5 if depth > 1 else 0
    higher_ranks = tuple(f"A{index:021}" for index in range(limit))
    stale, unclassified, featured_blocked, already_heard = (letter * 22 for letter in "SUFB")
    lower_ranks = tuple(f"L{index:021}" for index in range(limit - miss_slots + 1))
    track_ids = (*higher_ranks, stale, unclassified, featured_blocked, *lower_ranks)
    (template,) = scored(three_plays(spotify_track_id=already_heard)).tracks
    if bucket is None:
        evidence = (template,)
        discoveries = {category: (already_heard, *track_ids)}
    else:
        evidence = tuple(
            replace(
                template,
                identity_id=index,
                track_id=index,
                spotify_track_id=track_id,
                bucket=bucket,
            )
            for index, track_id in enumerate(track_ids, 1)
        )
        discoveries = {}
    curation = Curation(
        tracks={
            track_id: "rock" for track_id in (*track_ids, already_heard) if track_id != unclassified
        },
        discoveries=discoveries,
    )

    def warm(track_id, artist_id, featured=False):
        artists = (Artist(artist_id, "Main artist"),)
        if featured:
            artists += (Artist(prior.spotify_artist_id, prior.artist_name),)
        item = CatalogTrack(track_id, f"spotify:track:{track_id}", "Fixture track", artists)
        cache.write(track_id, TrackLookup("PLAYABLE", item))

    warm(stale, "K" * 22)
    now += 49 * 60 * 60
    warm(unclassified, "U" * 22)
    warm(featured_blocked, "F" * 22, featured=True)
    warm(already_heard, "B" * 22)
    for index, track_id in enumerate(lower_ranks):
        warm(track_id, f"R{(0 if index == 1 else index):021}")

    baseline = pool_entries(evidence, curation, depth=depth)
    reserved = pool_entries(
        evidence, curation, depth=depth, reserve_cache=cache, reserve_cooldowns=cooldowns
    )
    assert [entry.track_id for entry in baseline if entry.category == category] == list(
        higher_ranks
    )
    recovered = [lower_ranks[0], *lower_ranks[2:]]
    rechecks = [stale, *higher_ranks][:miss_slots]
    assert [entry.track_id for entry in reserved if entry.category == category] == [
        *recovered,
        *rechecks,
    ]

    candidates, report = prepare_pool(
        reserved,
        curation,
        cooldowns,
        cache,
        client=None,
        confirm_authorization=lambda: None,
    )
    assert [
        item.identity.spotify_track_id for item in candidates if item.category == category
    ] == recovered
    assert report["catalog_http_attempts"] == 0
    statuses = {"ELIGIBLE": len(recovered)}
    if miss_slots:
        statuses["CACHE_MISS"] = miss_slots
    assert report["category_status_counts"][category] == statuses


def test_catalog_reserve_retains_alternate_credits_after_room_for_artist_deficits(tmp_path):
    category = "wildcards"
    target = CATEGORY_TARGETS[category]
    settings = Settings(data_dir=tmp_path)
    cache = CatalogCache(settings, 123)
    cooldowns = CooldownIndex((), settings, target_date=TARGET, policy=settings.cooldowns)
    misses = tuple(f"M{index:021}" for index in range(2 * target))
    first, alternate = (letter * 22 for letter in "AB")
    artist = Artist("P" * 22, "Primary artist")
    featured = Artist("F" * 22, "Featured artist")
    for track_id, artists in [(first, (artist, featured)), (alternate, (artist,))]:
        item = CatalogTrack(track_id, f"spotify:track:{track_id}", "Fixture track", artists)
        cache.write(track_id, TrackLookup("PLAYABLE", item))
    curation = Curation(
        artists={artist.id: "rock"}, discoveries={category: (*misses, first, alternate)}
    )

    reserved = pool_entries(
        (),
        curation,
        depth=2,
        reserve_cache=cache,
        reserve_cooldowns=cooldowns,
    )

    assert [entry.track_id for entry in reserved] == [
        first,
        *misses[: target - 1],
        alternate,
        *misses[target - 1 : 2 * target - 2],
    ]


def test_catalog_reserve_interleaves_viable_stale_rechecks_and_never_seen_tracks(tmp_path):
    settings = Settings(data_dir=tmp_path)
    prior = Artist("P" * 22, "Past artist")
    appearance = ChaosAppearance(
        1,
        AS_OF,
        "verified",
        TrackIdentity(
            None,
            "Prior recording",
            "T" * 22,
            (ArtistIdentity(None, prior.name, prior.id),),
            True,
            True,
        ),
    )
    cooldowns = CooldownIndex(
        (appearance,), settings, target_date=TARGET, policy=settings.cooldowns
    )
    now = 0
    cache = CatalogCache(settings, 123, clock=lambda: now)
    hint = Artist("A" * 22, "First recheck artist")
    fresh_artist = Artist("S" * 22, "Fresh artist")

    def cache_track(letter, *artists):
        track_id = letter * 22
        item = CatalogTrack(track_id, f"spotify:track:{track_id}", "Fixture track", artists)
        cache.write(track_id, TrackLookup("PLAYABLE", item))

    cache_track("G", Artist("C" * 22, "New Artist"), prior)
    cache_track("U", Artist("U" * 22, "Unknown genre artist"))
    cache.write("Z" * 22, TrackLookup("NOT_FOUND"))
    cache_track("H", hint)
    cache_track("I", hint)
    cache_track("B", fresh_artist)
    cache_track("J", Artist("J" * 22, "Second recheck artist"))
    cache_track("K", Artist("K" * 22, "Third recheck artist"))
    now += 49 * 60 * 60
    cache_track("F", fresh_artist)
    ranked_ids = tuple(letter * 22 for letter in "G U Z N Q R H I B J K F".split())
    curation = Curation(
        tracks={track_id: "rock" for track_id in ranked_ids if track_id != "U" * 22},
        discoveries={"wildcards": ranked_ids},
    )
    reserve = {"reserve_cache": cache, "reserve_cooldowns": cooldowns}

    bounded = pool_entries((), curation, depth=1, **reserve)
    expanded = pool_entries((), curation, depth=2, **reserve)
    assert [entry.track_id for entry in bounded] == [letter * 22 for letter in "FHNJQKRIB"]
    assert [entry.track_id for entry in expanded] == [letter * 22 for letter in "FHNJQKRIBGUZ"]

    candidates, report = prepare_pool(
        bounded,
        curation,
        cooldowns,
        cache,
        client=None,
        confirm_authorization=lambda: None,
    )
    assert [candidate.identity.spotify_track_id for candidate in candidates] == ["F" * 22]
    assert report["category_status_counts"]["wildcards"] == {"ELIGIBLE": 1, "CACHE_MISS": 8}
    assert report["catalog_http_attempts"] == 0

    fresh_reply = track("H", artists=[{"id": hint.id, "name": hint.name}], is_playable=True)
    catalog, transport, _, _ = client([response(body=fresh_reply)], settings, request_budget=1)
    candidates, report = prepare_pool(
        bounded,
        curation,
        cooldowns,
        cache,
        client=catalog,
        confirm_authorization=lambda: None,
    )
    assert [candidate.identity.spotify_track_id for candidate in candidates] == ["F" * 22, "H" * 22]
    assert report["catalog_http_attempts"] == 1
    transport.get.assert_called_once()
    assert transport.get.call_args.args[0].endswith(f"/tracks/{'H' * 22}")


def test_catalog_reserve_looks_beyond_cold_adjacent_prefix_without_reordering_wildcards(tmp_path):
    settings = Settings(data_dir=tmp_path)
    cooldowns = CooldownIndex((), settings, target_date=TARGET, policy=settings.cooldowns)
    now = 0
    cache = CatalogCache(settings, 123, clock=lambda: now)
    heard, ready, stale, same_genre, first_neighbor, second_neighbor, two_hops = (
        letter * 22 for letter in "HFSKYAB"
    )
    (familiar,) = scored(three_plays(spotify_track_id=heard)).tracks
    filler = tuple(f"C{index:021}" for index in range(40))
    wildcards = tuple(f"W{index:021}" for index in range(11))
    curation = Curation(
        tracks={
            heard: "alt-rock",
            ready: "soul",
            stale: "jazz",
            same_genre: "alternative rock",
            first_neighbor: "grunge",
            second_neighbor: "grunge",
            two_hops: "hard rock",
        },
        discoveries={
            "adjacent_discoveries": (
                heard,
                ready,
                stale,
                *filler,
                two_hops,
                first_neighbor,
                same_genre,
                second_neighbor,
            ),
            "wildcards": wildcards,
        },
    )

    def warm(track_id):
        item = CatalogTrack(
            track_id,
            f"spotify:track:{track_id}",
            "Fixture track",
            (Artist(track_id, "Fixture artist"),),
        )
        cache.write(track_id, TrackLookup("PLAYABLE", item))

    warm(stale)
    now += 49 * 60 * 60
    warm(ready)
    baseline = pool_entries((familiar,), curation, depth=1)
    reserved = pool_entries(
        (familiar,),
        curation,
        depth=1,
        reserve_cache=cache,
        reserve_cooldowns=cooldowns,
    )
    adjacent = [entry.track_id for entry in reserved if entry.category == "adjacent_discoveries"]
    assert len(adjacent) == CATEGORY_TARGETS["adjacent_discoveries"]
    assert adjacent[:8] == [
        ready,
        stale,
        same_genre,
        filler[0],
        first_neighbor,
        filler[1],
        second_neighbor,
        filler[2],
    ]
    assert heard not in adjacent and two_hops not in adjacent
    assert same_genre not in {entry.track_id for entry in baseline}
    assert [entry.track_id for entry in reserved if entry.category == "wildcards"] == list(
        wildcards[:9]
    )

    candidates, report = prepare_pool(
        reserved,
        curation,
        cooldowns,
        cache,
        client=None,
        confirm_authorization=lambda: None,
    )
    assert [candidate.identity.spotify_track_id for candidate in candidates] == [ready]
    assert report["catalog_http_attempts"] == 0


def test_adjacent_affinity_balances_artists_and_requires_matching_cached_primary(tmp_path):
    settings = Settings(data_dir=tmp_path)
    now = 0
    cache = CatalogCache(settings, 123, clock=lambda: now)
    (template,) = scored(three_plays()).tracks
    rows = (
        ("R", 1, "Rock artist", None, "recent_familiar_evidence"),
        ("S", 1, "Rock artist", None, "recent_familiar_evidence"),
        ("T", 2, "Linked punk artist", "P", "recent_familiar_evidence"),
        ("L", 3, "  CACHED FOLK ARTIST ", None, "older_familiar_evidence"),
        ("M", 4, "Another imported name", None, "recent_familiar_evidence"),
        ("I", 5, "Limited evidence", "I", "limited_evidence"),
    )
    history = tuple(
        replace(
            template,
            identity_id=index,
            artist_id=artist_id,
            artist_name=name,
            spotify_track_id=letter * 22,
            spotify_artist_id=linked * 22 if linked else None,
            bucket=bucket,
        )
        for index, (letter, artist_id, name, linked, bucket) in enumerate(rows, 1)
    )
    for letter, artist_id, name in [
        ("L", "F", "Cached Folk Artist"),
        ("M", "M", "Different primary"),
    ]:
        track_id = letter * 22
        item = CatalogTrack(
            track_id,
            f"spotify:track:{track_id}",
            "Fixture track",
            (Artist(artist_id * 22, name),),
        )
        cache.write(track_id, TrackLookup("PLAYABLE", item))
    now += 49 * 60 * 60
    seed_labels = {
        "A": "alternative rock",
        "G": "grunge",
        "H": "hard rock",
        "P": "punk rock",
        "F": "folk rock",
        "K": "funk",
    }
    seeds = tuple(letter * 22 for letter in seed_labels)
    track_genres = {letter * 22: label for letter, label in seed_labels.items()}
    track_genres.update({"R" * 22: "alternative rock", "S" * 22: "alt rock"})
    artist_genres = {"P" * 22: "punk rock", "F" * 22: "folk", "M" * 22: "funk", "I" * 22: "funk"}
    read_only_cache = Mock(wraps=cache)

    affinity = adjacent_seed_affinities(
        history, seeds, track_genres, artist_genres, read_only_cache
    )

    assert affinity == {"A" * 22: 4, "G" * 22: 2, "P" * 22: 4, "F" * 22: 1}
    assert read_only_cache.read_with_freshness.call_count == 2
    read_only_cache.write.assert_not_called()


def test_catalog_reserve_prioritizes_supported_genre_hints_for_cold_history(tmp_path):
    settings = Settings(data_dir=tmp_path)
    previous = ArtistIdentity(None, "Recent artist", "Q" * 22)
    appearance = ChaosAppearance(
        1,
        AS_OF,
        "verified",
        TrackIdentity(None, "Prior recording", "Z" * 22, (previous,), True, True),
    )
    cooldowns = CooldownIndex(
        (appearance,), settings, target_date=TARGET, policy=settings.cooldowns
    )
    now = 0
    cache = CatalogCache(settings, 123, clock=lambda: now)
    (template,) = scored(three_plays()).tracks
    rows = [
        ("Q", 1, "Recent artist", "Q"),
        ("A", 2, "Unclassified artist", None),
        ("R", 3, "Ready artist", "S"),
        ("X", 4, "Matched local artist", "X"),  # Explicit link disagrees with the cached sample.
        ("Y", 5, "Ambiguous artist", None),
        ("N", 6, "Different local artist", None),
        ("L", 4, "  MATCHED LOCAL ARTIST ", None),
        ("T", 7, "Explicit track label", None),
        ("E", 8, "Exact artist link", "E"),
        ("I", 4, "Matched local artist", None),
        ("P", 3, "Ready artist", None),
        ("M", 4, "Matched local artist", None),
        ("B", 5, "Ambiguous artist", None),
        ("C", 5, "Ambiguous artist", None),
        ("W", 6, "Different local artist", None),
    ]
    history = tuple(
        replace(
            template,
            identity_id=index,
            track_id=index,
            spotify_track_id=letter * 22,
            artist_id=local_id,
            artist_name=name,
            spotify_artist_id=linked * 22 if linked else None,
            bucket="recent_familiar_evidence",
        )
        for index, (letter, local_id, name, linked) in enumerate(rows, 1)
    )
    curation = Curation(
        tracks={"T" * 22: "rock", **{letter * 22: "unknown" for letter in "MBCW"}},
        artists={letter * 22: "rock" for letter in "QSEXMBCW"},
    )

    def warm(letter, artist_id, name):
        track_id = letter * 22
        item = CatalogTrack(
            track_id,
            f"spotify:track:{track_id}",
            "Fixture track",
            (Artist(artist_id * 22, name),),
        )
        cache.write(track_id, TrackLookup("PLAYABLE", item))

    warm("M", "M", "Matched Local Artist")
    warm("B", "B", "Ambiguous artist")
    warm("C", "C", "Ambiguous artist")
    warm("W", "W", "Unrelated catalog artist")
    now += 49 * 60 * 60
    warm("P", "S", "Ready artist")

    baseline = pool_entries(history, curation, depth=1)
    reserved = pool_entries(
        history,
        curation,
        depth=1,
        reserve_cache=cache,
        reserve_cooldowns=cooldowns,
    )
    assert [entry.track_id for entry in baseline] == [row[0] * 22 for row in rows]
    assert [entry.track_id for entry in reserved] == [letter * 22 for letter in "PLATXEYNQRIMBCW"]
    candidates, report = prepare_pool(
        reserved,
        curation,
        cooldowns,
        cache,
        client=None,
        confirm_authorization=lambda: None,
    )
    assert [candidate.identity.spotify_track_id for candidate in candidates] == ["P" * 22]
    assert report["catalog_http_attempts"] == 0
    assert report["category_status_counts"]["favorites"] == {"ELIGIBLE": 1, "CACHE_MISS": 14}


@pytest.mark.parametrize("diversify_history", [False, True])
def test_cooldown_ranking_keeps_fallbacks_after_preferred_history(diversify_history):
    settings = Settings()
    (template,) = scored(three_plays()).tracks
    limit = CATEGORY_TARGETS["favorites"]
    ranked = [
        replace(
            template,
            identity_id=index,
            track_id=index,
            spotify_track_id=f"T{index:021}",
            artist_id=index,
            artist_name=f"Fixture artist {index}",
        )
        for index in range(1, limit + 2)
    ]
    exact, provisional, first, repeat, *rest = ranked
    repeat = replace(repeat, artist_id=first.artist_id, artist_name=first.artist_name)
    history = tuple(reversed([exact, provisional, first, repeat, *rest]))
    appearances = (
        ChaosAppearance(
            1,
            AS_OF,
            "verified",
            TrackIdentity(
                None,
                "Previously played recording",
                exact.spotify_track_id,
                (ArtistIdentity(None, "Previously played artist", "X" * 22),),
                True,
                True,
            ),
        ),
        ChaosAppearance(
            1,
            AS_OF,
            "verified",
            TrackIdentity(
                None,
                "Other recording",
                "R" * 22,
                (ArtistIdentity(None, provisional.artist_name, "Y" * 22),),
                True,
                True,
            ),
        ),
    )
    cooldowns = CooldownIndex(appearances, settings, target_date=TARGET, policy=settings.cooldowns)
    preferred = [first, *rest, repeat] if diversify_history else [first, repeat, *rest]
    options = {"depth": 1, "diversify_history": diversify_history}

    baseline = pool_entries(history, Curation(), **options)
    bounded = pool_entries(history, Curation(), cooldowns=cooldowns, **options)
    wide = pool_entries(history, Curation(), history_depth=2, cooldowns=cooldowns, **options)

    assert [entry.evidence for entry in baseline] == [exact, provisional, *preferred][:limit]
    assert [entry.evidence for entry in bounded] == [*preferred, provisional]
    assert [entry.evidence for entry in wide] == [*preferred, provisional, exact]


def test_provisional_artist_cooldown_does_not_override_verified_catalog_credits(tmp_path):
    track_id = "T" * 22
    settings = Settings(data_dir=tmp_path)
    (evidence,) = scored(
        three_plays(artist_name="Imported album artist", spotify_track_id=track_id)
    ).tracks
    previous = TrackIdentity(
        None,
        "Previous recording",
        "P" * 22,
        (ArtistIdentity(None, evidence.artist_name, "X" * 22),),
        True,
        True,
    )
    cooldowns = CooldownIndex(
        (ChaosAppearance(1, AS_OF, "verified", previous),),
        settings,
        target_date=TARGET,
        policy=settings.cooldowns,
    )
    cache = CatalogCache(settings, 123)
    verified = CatalogTrack(
        track_id,
        f"spotify:track:{track_id}",
        "Verified track",
        (Artist("Y" * 22, "Verified track artist"),),
    )
    cache.write(track_id, TrackLookup("PLAYABLE", verified))
    curation = Curation(tracks={track_id: "rock"})
    entries = pool_entries((evidence,), curation, depth=1, cooldowns=cooldowns)

    candidates, report = prepare_pool(
        entries, curation, cooldowns, cache, client=None, confirm_authorization=lambda: None
    )

    assert cooldowns.is_artist_on_cooldown(ArtistIdentity(evidence.artist_id, evidence.artist_name))
    assert [candidate.identity.artists for candidate in candidates] == [
        (ArtistIdentity(None, "Verified track artist", "Y" * 22),)
    ]
    assert report["category_status_counts"]["favorites"] == {"ELIGIBLE": 1}


@pytest.mark.parametrize("history_depth", [0, True, MAX_HISTORY_DEPTH + 1])
def test_invalid_history_depth_fails_before_preparation(history_depth):
    with pytest.raises(ValueError, match="History depth"):
        pool_entries((), Curation(), depth=3, history_depth=history_depth)


def test_curation_normalizes_tracks_and_rejects_duplicate_seeds(tmp_path):
    file = tmp_path / "labels.toml"
    file.write_text("[track_genres]\n" + "T" * 22 + ' = "  Alt   Rock  "\n')
    assert read_curation(file).tracks == {"T" * 22: "alt rock"}
    file.write_text(
        f'[discoveries]\nadjacent_discoveries = ["{"T" * 22}"]\nwildcards = ["{"T" * 22}"]\n'
    )
    with pytest.raises(PlanError, match="more than once"):
        read_curation(file)


def test_curation_accepts_4096_seeds_per_category(tmp_path):
    path = tmp_path / "curation.toml"
    adjacent = [f"D{index:021}" for index in range(4097)]
    wildcards = [f"W{index:021}" for index in range(4096)]
    header = f"[discoveries]\nwildcards = {json.dumps(wildcards)}\n"
    path.write_text(
        header + f"adjacent_discoveries = {json.dumps(adjacent[:-1])}\n", encoding="utf-8"
    )

    curation = read_curation(path)

    assert curation.discoveries == {
        "adjacent_discoveries": tuple(adjacent[:-1]),
        "wildcards": tuple(wildcards),
    }
    path.write_text(header + f"adjacent_discoveries = {json.dumps(adjacent)}\n", encoding="utf-8")
    with pytest.raises(PlanError, match="up to 4,096 Spotify track IDs each"):
        read_curation(path)


def test_pool_reads_cache_applies_exclusions_and_bounds_misses(tmp_path):
    settings = Settings(data_dir=tmp_path)
    cache = CatalogCache(settings, 123)
    cooldowns = CooldownIndex((), settings, target_date=TARGET, policy=settings.cooldowns)
    file = tmp_path / "curation.toml"
    file.write_text(f'[artist_genres]\n{"Z" * 22} = "rock"\n[track_genres]\n{"B" * 22} = "jazz"\n')
    labels = read_curation(file)
    entries = tuple(PoolEntry("wildcards", letter * 22) for letter in "ABCD")
    blocked = track(
        "C",
        is_playable=True,
        artists=[
            {"id": "Z" * 22, "name": "Primary fixture"},
            {"id": "Y" * 22, "name": "Blue October"},
        ],
    )
    catalog, transport, _, _ = client(
        [response(body=track("B", is_playable=True)), response(body=blocked)],
        settings,
        request_budget=2,
    )
    candidates, report = prepare_pool(
        entries,
        labels,
        cooldowns,
        cache,
        client=catalog,
        confirm_authorization=lambda: None,
        verify_offset=1,
    )
    assert [candidate.genre for candidate in candidates] == ["jazz"]
    assert report["category_status_counts"]["wildcards"] == {
        "CACHE_MISS": 2,
        "ELIGIBLE": 1,
        "EXCLUDED": 1,
    }
    assert report["catalog_http_attempts"] == transport.get.call_count == 2

    candidates, report = prepare_pool(
        entries,
        read_curation(None),
        cooldowns,
        cache,
        client=None,
        confirm_authorization=lambda: None,
    )
    assert not candidates
    assert report["cache_hits"] == 2
    assert report["category_status_counts"]["wildcards"]["UNKNOWN_GENRE"] == 1


def test_pool_counts_distinct_eligible_primary_artists(tmp_path):
    settings = Settings(data_dir=tmp_path)
    cooldowns = CooldownIndex((), settings, target_date=TARGET, policy=settings.cooldowns)
    cache = CatalogCache(settings, 123)
    primary = Artist("P" * 22, "Primary artist")
    featured = Artist("F" * 22, "Featured artist")
    unlabeled = Artist("U" * 22, "Unlabeled artist")
    track_ids = tuple(letter * 22 for letter in "ABCDE")
    credits = ((primary,), (primary, featured), (primary,), (unlabeled,), (unlabeled,))
    for track_id, artists in zip(track_ids, credits, strict=True):
        catalog_track = CatalogTrack(track_id, f"spotify:track:{track_id}", "Track", artists)
        cache.write(track_id, TrackLookup("PLAYABLE", catalog_track))

    candidates, report = prepare_pool(
        tuple(PoolEntry("wildcards", track_id) for track_id in track_ids),
        Curation(tracks={track_ids[2]: "unknown"}, artists={primary.id: "rock"}),
        cooldowns,
        cache,
        client=None,
        confirm_authorization=lambda: None,
    )

    assert len(candidates) == report["eligible_counts"]["wildcards"] == 2
    assert report["eligible_primary_artist_counts"]["wildcards"] == 1
    assert report["category_status_counts"]["wildcards"]["UNKNOWN_GENRE"] == 3
    assert report["unlabeled_primary_artist_counts"]["wildcards"] == 1


def test_pool_only_refreshes_selected_categories_but_uses_cache_in_all_categories(tmp_path):
    settings = Settings(data_dir=tmp_path)
    cooldowns = CooldownIndex((), settings, target_date=TARGET, policy=settings.cooldowns)
    a, b, c, d, e = (letter * 22 for letter in "ABCDE")
    entries = (
        PoolEntry("adjacent_discoveries", a),
        PoolEntry("wildcards", b),
        PoolEntry("wildcards", c),
        PoolEntry("adjacent_discoveries", d),
        PoolEntry("adjacent_discoveries", e),
    )
    cache = CatalogCache(settings, 123)
    cached_track = CatalogTrack(
        b, f"spotify:track:{b}", "Cached fixture", (Artist("X" * 22, "Cached artist"),)
    )
    cache.write(b, TrackLookup("PLAYABLE", cached_track))
    catalog, transport, _, _ = client(
        [response(body=track("D", is_playable=True))], settings, request_budget=1
    )

    candidates, report = prepare_pool(
        entries,
        Curation(tracks={b: "rock", d: "jazz"}),
        cooldowns,
        cache,
        client=catalog,
        confirm_authorization=lambda: None,
        verify_offset=2,
        refresh_categories=frozenset({"adjacent_discoveries"}),
    )

    assert [candidate.identity.spotify_track_id for candidate in candidates] == [b, d]
    assert report["category_status_counts"]["wildcards"] == {"ELIGIBLE": 1, "CACHE_MISS": 1}
    assert report["category_status_counts"]["adjacent_discoveries"] == {
        "ELIGIBLE": 1,
        "CACHE_MISS": 2,
    }
    assert report["cache_hits"] == report["catalog_http_attempts"] == 1
    transport.get.assert_called_once()
    assert transport.get.call_args.args[0].endswith(f"/tracks/{d}")


@pytest.mark.parametrize(
    ("skip_history", "skip_discovery"), [(False, False), (True, False), (False, True), (True, True)]
)
def test_pool_can_skip_exact_cooldowns_without_moving_verification_offsets(
    tmp_path, skip_history, skip_discovery
):
    settings = Settings(data_dir=tmp_path)
    artist = ArtistIdentity(None, "Past artist", "X" * 22)
    a, b, d = (letter * 22 for letter in "ABD")
    appearances = [
        ChaosAppearance(
            1,
            AS_OF,
            "verified",
            TrackIdentity(None, "Prior recording", track_id, (artist,), True, True),
        )
        for track_id in (a, d)
    ]
    cooldowns = CooldownIndex(appearances, settings, target_date=TARGET, policy=settings.cooldowns)
    (evidence,) = scored(three_plays(artist_name="Past artist")).tracks
    entries = (
        PoolEntry("favorites", a, replace(evidence, spotify_track_id=a)),
        PoolEntry("favorites", b, replace(evidence, spotify_track_id=b)),
        PoolEntry("wildcards", d),
    )
    cache = Mock(wraps=CatalogCache(settings, 123))
    catalog, transport, _, _ = client(
        [response(body=track("B", is_playable=True))], settings, request_budget=1
    )

    candidates, report = prepare_pool(
        entries,
        Curation(tracks={b: "rock"}),
        cooldowns,
        cache,
        client=catalog,
        confirm_authorization=lambda: None,
        verify_offset=1,
        skip_recent_history_tracks=skip_history,
        skip_recent_discovery_tracks=skip_discovery,
    )

    assert [candidate.identity.spotify_track_id for candidate in candidates] == [b]
    cache_reads = [
        track_id
        for track_id, skipped in ((a, skip_history), (b, False), (d, skip_discovery))
        if not skipped
    ]
    assert [call.args[0] for call in cache.read.call_args_list] == cache_reads
    transport.get.assert_called_once()
    assert transport.get.call_args.args[0].endswith(f"/tracks/{b}")
    history_status = "COOLDOWN_BLOCKED" if skip_history else "CACHE_MISS"
    discovery_status = "COOLDOWN_BLOCKED" if skip_discovery else "CACHE_MISS"
    assert report["category_status_counts"]["favorites"] == {history_status: 1, "ELIGIBLE": 1}
    assert report["category_status_counts"]["wildcards"] == {discovery_status: 1}


@pytest.mark.parametrize(
    "mode", ["stop_ready", "warm_headroom", "changed_credit", "offset", "restricted", "legacy"]
)
def test_provisional_plan_prioritizes_only_recheckable_tracks(tmp_path, mode):
    settings = Settings(data_dir=tmp_path)
    cooldowns = CooldownIndex((), settings, target_date=TARGET, policy=settings.cooldowns)
    now = 0
    cache = CatalogCache(settings, 123, clock=lambda: now)
    pool = demo_pool()
    exact = tuple(
        item
        for category, target in CATEGORY_TARGETS.items()
        for item in [item for item in pool if item.category == category][:target]
    )
    needed, fresh_favorite = exact[:2]
    wildcard = exact[-1]
    needed_id = needed.identity.spotify_track_id
    alternate = replace(
        fresh_favorite, identity=replace(fresh_favorite.identity, spotify_track_id="A" * 22)
    )
    conflict = replace(
        needed,
        identity=replace(
            needed.identity,
            spotify_track_id="B" * 22,
            artists=needed.identity.artists + wildcard.identity.artists,
        ),
    )
    unlabeled = "D" * 22
    curation = Curation(
        tracks={
            item.identity.spotify_track_id: item.genre for item in (*exact, alternate, conflict)
        }
    )
    entries = (
        PoolEntry("wildcards", "W" * 22),
        PoolEntry("favorites", unlabeled),
        *(
            PoolEntry(item.category, item.identity.spotify_track_id)
            for item in (alternate, conflict, *exact)
        ),
    )

    def warm(candidate):
        identity = candidate.identity
        track_id = identity.spotify_track_id
        item = CatalogTrack(
            track_id,
            f"spotify:track:{track_id}",
            identity.track_name,
            tuple(
                Artist(artist.spotify_artist_id, artist.artist_name) for artist in identity.artists
            ),
        )
        cache.write(track_id, TrackLookup("PLAYABLE", item))

    expired = (
        (needed, alternate, conflict, wildcard)
        if mode == "restricted"
        else (needed, alternate, conflict)
    )
    for candidate in expired:
        warm(candidate)
    now += 49 * 60 * 60
    for item in exact:
        if item not in expired:
            warm(item)

    options = {
        "confirm_authorization": lambda: None,
        "prioritize_provisional": mode != "legacy",
        "stop_when_plan_ready": mode != "warm_headroom",
        "verify_offset": 1 if mode == "offset" else 0,
        "refresh_categories": frozenset({"favorites"}),
    }
    offline, report = prepare_pool(entries, curation, cooldowns, cache, client=None, **options)
    assert needed_id not in {item.identity.spotify_track_id for item in offline}
    assert report["catalog_http_attempts"] == 0
    assert len(offline) == (88 if mode == "restricted" else 89)
    with pytest.raises(PlanError, match="falls short"):
        select_plan(offline, cooldowns)

    should_prioritize = mode in {"stop_ready", "warm_headroom", "changed_credit"}
    expected_id = needed_id if should_prioritize else unlabeled
    artists = conflict.identity.artists if mode == "changed_credit" else needed.identity.artists
    request_candidates = [(expected_id, artists)]
    if mode in {"warm_headroom", "changed_credit"}:
        request_candidates.extend(
            [
                (unlabeled, needed.identity.artists),
                (alternate.identity.spotify_track_id, alternate.identity.artists),
            ]
        )
    replies = [
        response(
            body=track(
                id=track_id,
                uri=f"spotify:track:{track_id}",
                is_playable=True,
                artists=[
                    {"id": artist.spotify_artist_id, "name": artist.artist_name}
                    for artist in credits
                ],
            )
        )
        for track_id, credits in request_candidates
    ]
    catalog, transport, _, _ = client(
        replies, settings, request_budget=3 if should_prioritize else 1
    )
    candidates, report = prepare_pool(
        entries, curation, cooldowns, cache, client=catalog, **options
    )

    assert [call.args[0].rsplit("/", 1)[-1] for call in transport.get.call_args_list] == [
        track_id for track_id, _ in request_candidates
    ]
    assert report["catalog_http_attempts"] == len(request_candidates)
    if mode in {"stop_ready", "warm_headroom"}:
        assert (
            validate_plan(select_plan(candidates, cooldowns), candidates, cooldowns)
            == CATEGORY_TARGETS
        )
        if mode == "stop_ready":
            assert report["category_status_counts"]["favorites"] == {
                "ELIGIBLE": 20,
                "CACHE_MISS": 3,
            }
            assert report["category_status_counts"]["wildcards"]["CACHE_MISS"] == 1
            unused_client, unused_transport, _, _ = client([], settings, request_budget=3)
            _, cached_report = prepare_pool(
                entries, curation, cooldowns, cache, client=unused_client, **options
            )
            unused_transport.get.assert_not_called()
            assert cached_report["catalog_http_attempts"] == 0
    elif mode == "changed_credit":
        with pytest.raises(PlanError, match="No plan satisfies"):
            select_plan(candidates, cooldowns)
    else:
        assert needed_id not in {item.identity.spotify_track_id for item in candidates}


def test_wider_history_window_fills_plan_with_later_tracks_after_cooldowns(tmp_path):
    settings = Settings(data_dir=tmp_path)
    cache = CatalogCache(settings, 123)
    (template,) = scored(three_plays()).tracks
    history = []
    genres = {}
    discoveries = {"adjacent_discoveries": [], "wildcards": []}
    cooldown_tracks = {}
    buckets = {"favorites": "recent_familiar_evidence", "rediscoveries": "older_familiar_evidence"}
    for index, candidate in enumerate(demo_pool(), 1):
        identity = candidate.identity
        track_id = identity.spotify_track_id
        artists = tuple(
            Artist(artist.spotify_artist_id, artist.artist_name) for artist in identity.artists
        )
        track = CatalogTrack(track_id, f"spotify:track:{track_id}", identity.track_name, artists)
        cache.write(track_id, TrackLookup("PLAYABLE", track))
        genres[track_id] = candidate.genre
        if candidate.category in discoveries:
            discoveries[candidate.category].append(track_id)
            continue
        cooldown_tracks.setdefault(candidate.category, identity)
        history.append(
            replace(
                template,
                identity_id=index,
                track_id=index,
                spotify_track_id=track_id,
                bucket=buckets[candidate.category],
                score=candidate.score,
            )
        )
    curation = Curation(
        tracks=genres, discoveries={category: tuple(ids) for category, ids in discoveries.items()}
    )
    appearances = tuple(
        ChaosAppearance(1, AS_OF, "verified", identity) for identity in cooldown_tracks.values()
    )
    cooldowns = CooldownIndex(appearances, settings, target_date=TARGET, policy=settings.cooldowns)

    def prepare(history_depth=None):
        return prepare_pool(
            pool_entries(tuple(history), curation, depth=1, history_depth=history_depth),
            curation,
            cooldowns,
            cache,
            client=None,
            confirm_authorization=lambda: None,
        )[0]

    with pytest.raises(PlanError, match="falls short"):
        select_plan(prepare(), cooldowns)
    wider = prepare(history_depth=2)
    selected = select_plan(wider, cooldowns)
    assert validate_plan(selected, wider, cooldowns) == CATEGORY_TARGETS
    assert not set(selected).intersection(
        item.spotify_track_id for item in cooldown_tracks.values()
    )


def test_cli_validates_ninety_prepared_candidates_without_http(tmp_path, monkeypatch, capsys):
    settings = Settings(data_dir=tmp_path / "data", client_id="synthetic")
    monkeypatch.setattr("spotify_chaos.cli.load_settings", lambda *_: settings)
    monkeypatch.setattr("spotify_chaos.cli.playlist_date", lambda: AS_OF)
    auth = Mock()
    auth.authorization_generation.return_value = 123
    monkeypatch.setattr("spotify_chaos.cli.AuthManager", lambda _: auth)
    monkeypatch.setattr(
        "spotify_chaos.cli.CatalogClient", Mock(side_effect=AssertionError("Offline CLI"))
    )
    history = []
    genres = {}
    ids = [f"T{i:021}" for i in range(90)]
    cache = CatalogCache(settings, 123)
    for i, track_id in enumerate(ids):
        artist = Artist(f"A{i:021}", f"PRIVATE artist {i}")
        catalog_track = CatalogTrack(
            track_id, f"spotify:track:{track_id}", f"PRIVATE track {i}", (artist,)
        )
        cache.write(track_id, TrackLookup("PLAYABLE", catalog_track))
        genres[artist.id] = ("rock", "jazz", "soul")[i % 3]
        if i < 46:
            month = 11 if i < 20 else 4
            history.extend(
                extended(
                    ts=f"2026-{month:02}-{day:02}T18:20:35Z",
                    master_metadata_track_name=catalog_track.name,
                    master_metadata_album_artist_name=artist.name,
                    spotify_track_uri=catalog_track.uri,
                )
                for day in (14, 15, 16)
            )
    exported = write_history(tmp_path, history)
    assert main(["history-import", str(exported)]) == 0
    capsys.readouterr()
    database = settings.data_dir / "history.sqlite3"
    original = database.read_bytes(), database.stat().st_mtime_ns

    curation = tmp_path / "curation.toml"
    # Include a previously played exact ID to verify it is filtered out of discovery.
    curation.write_text(
        f"[discoveries]\nadjacent_discoveries = {json.dumps([ids[0], *ids[46:81]])}\n"
        f"wildcards = {json.dumps(ids[81:])}\n[artist_genres]\n"
        + "\n".join(f'{key} = "{value}"' for key, value in genres.items()),
        encoding="utf-8",
    )
    args = ["playlist-pool", "--curation", str(curation), "--select"]
    assert main(args) == 0
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert report["status"] == "VALIDATED"
    assert report["track_count"] == report["cache_hits"] == 90
    assert report["category_counts"] == {
        "favorites": 20,
        "rediscoveries": 26,
        "adjacent_discoveries": 35,
        "wildcards": 9,
    }
    assert report["catalog_http_attempts"] == 0 and not report["playlist_created"]
    assert ids[0] not in captured.out and "PRIVATE" not in captured.out
    assert original == (database.read_bytes(), database.stat().st_mtime_ns)
    auth.get_access_token.assert_not_called()

    assert main([*args, "--request-budget", "1"]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "BLOCKED"

    assert main([*args, "--details"]) == 0
    detailed = json.loads(capsys.readouterr().out)
    assert set(detailed["private_ordered_track_ids"]) == set(ids)
    assert len(detailed["private_candidates"]) == 90

    assert (
        main(["playlist-daily-dry-run", "--curation", str(curation), "--target-date", "2026-11-19"])
        == 0
    )
    daily = json.loads(capsys.readouterr().out)
    assert daily["status"] == "VALIDATED"
    assert daily["as_of"] == "2026-11-18"
    assert daily["run_key"] == "daily:2026-11-19"
    assert daily["track_count"] == daily["cache_hits"] == 90
    assert daily["category_counts"] == report["category_counts"]
    assert daily["eligible_primary_artist_counts"] == report["eligible_primary_artist_counts"]
    assert daily["eligible_primary_artist_counts"] == daily["category_counts"]
    assert daily["primary_artist_shortfalls"] == report["primary_artist_shortfalls"] == []
    assert daily["catalog_http_attempts"] == 0
    assert not (settings.data_dir / "daily-publication.sqlite3").exists()
    assert original == (database.read_bytes(), database.stat().st_mtime_ns)
    auth.get_access_token.assert_not_called()
