import json
from collections import Counter
from dataclasses import replace
from datetime import date, timedelta

import pytest

from spotify_chaos.cli import main
from spotify_chaos.config import Settings
from spotify_chaos.cooldowns import CooldownIndex
from spotify_chaos.decision_models import ArtistIdentity, ChaosAppearance, TrackIdentity
from spotify_chaos.playlist_plan import (
    PLAYLIST_SIZE,
    SEARCH_EXHAUSTED,
    Candidate,
    PlanError,
    demo_pool,
    primary_artist_shortfalls,
    select_plan,
    validate_plan,
)

EXPECTED = {"favorites": 20, "rediscoveries": 26, "adjacent_discoveries": 35, "wildcards": 9}
TARGET = date(2026, 11, 19)


def cooldown_index(appearances=()):
    settings = Settings()
    return CooldownIndex(appearances, settings, target_date=TARGET, policy=settings.cooldowns)


def test_exact_deterministic_split_and_independent_validation():
    pool = demo_pool()
    cooldowns = cooldown_index()
    plan = select_plan(pool, cooldowns)
    assert len(plan) == len(set(plan)) == 90
    assert select_plan(tuple(reversed(pool)), cooldowns) == plan
    assert validate_plan(plan, pool, cooldowns) == EXPECTED

    by_id = {candidate.identity.spotify_track_id: candidate for candidate in pool}
    with pytest.raises(PlanError, match="distinct"):
        validate_plan(plan[:-1] + plan[:1], pool, cooldowns)
    clustered = tuple(sorted(plan, key=lambda track_id: by_id[track_id].genre))
    with pytest.raises(PlanError, match="Adjacent"):
        validate_plan(clustered, pool, cooldowns)
    unused = next(
        track_id
        for track_id in by_id
        if track_id not in plan and by_id[track_id].category != by_id[plan[0]].category
    )
    relabeled = tuple(
        replace(item, genre=by_id[plan[0]].genre)
        if item.identity.spotify_track_id == unused
        else item
        for item in pool
    )
    with pytest.raises(PlanError, match="category counts"):
        validate_plan((unused, *plan[1:]), relabeled, cooldowns)

    changed = tuple(
        replace(item, identity=replace(item.identity, artists=by_id[plan[0]].identity.artists))
        if item.identity.spotify_track_id == plan[1]
        else item
        for item in pool
    )
    with pytest.raises(PlanError, match="repeats a credited artist"):
        validate_plan(plan, changed, cooldowns)


def test_selector_skips_ineligible_and_rechecks_genuine_cooldown_evidence():
    pool = demo_pool()
    top, next_top, third, *rest = pool
    pool = (
        replace(
            top,
            identity=replace(
                top.identity,
                artists=(*top.identity.artists, ArtistIdentity(None, "Blue October", "B" * 22)),
            ),
        ),
        replace(next_top, genre="UNKNOWN"),
        third,
        *rest,
    )
    appearance = ChaosAppearance(1, date(2026, 11, 18), "verified", third.identity)
    cooldowns = cooldown_index((appearance,))
    plan = select_plan(pool, cooldowns)
    assert not {candidate.identity.spotify_track_id for candidate in pool[:3]}.intersection(plan)
    assert validate_plan(plan, pool, cooldowns) == EXPECTED


def test_search_finds_an_alternative_and_fails_safely():
    pool = demo_pool()
    chosen = Counter()
    tight = []
    for item in pool:
        if chosen[item.category] < EXPECTED[item.category]:
            tight.append(item)
            chosen[item.category] += 1
    favorite = tight[0]
    alternative = pool[EXPECTED["favorites"]]
    tight[0] = replace(
        favorite, identity=replace(favorite.identity, artists=tight[-1].identity.artists)
    )
    # The colliding favorite outranks its eligible substitute.
    tight[0] = replace(tight[0], score=100)
    pool_with_alternative = (*tight, replace(alternative, score=0))
    cooldowns = cooldown_index()
    assert (
        validate_plan(
            select_plan(pool_with_alternative, cooldowns), pool_with_alternative, cooldowns
        )
        == EXPECTED
    )
    with pytest.raises(PlanError, match="No plan"):
        select_plan(tuple(tight), cooldowns, search_budget=1)
    with pytest.raises(PlanError, match="budget exhausted"):
        select_plan(demo_pool(), cooldowns, search_budget=1)
    with pytest.raises(PlanError, match="falls short"):
        select_plan(tuple(tight[:-1]), cooldowns)
    one_genre = tuple(replace(item, genre="rock") for item in tight)
    with pytest.raises(PlanError, match="No plan"):
        select_plan(one_genre, cooldowns)


def test_duplicate_primary_artists_can_make_a_category_impossible_before_search():
    pool = list(demo_pool())
    shared_primary = pool[0].identity.artists[0]
    for index in range(1, 5):
        candidate = pool[index]
        pool[index] = replace(
            candidate,
            identity=replace(
                candidate.identity, artists=(shared_primary, *candidate.identity.artists)
            ),
        )

    with pytest.raises(PlanError, match="No plan satisfies the category, artist, and genre rules"):
        select_plan(tuple(pool), cooldown_index(), search_budget=1)


def test_primary_artist_shortfalls_detects_shared_artists_across_categories():
    shared = {f"S{index:021}" for index in range(9)}
    artist_sets = {
        "favorites": shared | {f"F{index:021}" for index in range(12)},
        "rediscoveries": shared | {f"R{index:021}" for index in range(18)},
        "adjacent_discoveries": {f"A{index:021}" for index in range(53)},
        "wildcards": {f"W{index:021}" for index in range(23)},
    }

    assert primary_artist_shortfalls(artist_sets) == [
        {
            "categories": ("favorites", "rediscoveries"),
            "artists_needed": 46,
            "artists_available": 39,
        }
    ]

    artist_sets["rediscoveries"].update(f"N{index:021}" for index in range(7))
    assert primary_artist_shortfalls(artist_sets) == []
    artist_sets["favorites"].update(f"R{index:021}" for index in range(4))
    reserve_targets = {category: target + 5 for category, target in EXPECTED.items()}
    assert primary_artist_shortfalls(artist_sets, targets=reserve_targets) == [
        {
            "categories": ("favorites", "rediscoveries"),
            "artists_needed": 56,
            "artists_available": 46,
        }
    ]


def test_primary_artist_shortfalls_omits_supersets_of_other_shortfalls():
    artist_sets = {
        "wildcards": {f"A{index:021}" for index in range(9)},
        "adjacent_discoveries": {f"A{index:021}" for index in range(35)},
        "rediscoveries": {f"R{index:021}" for index in range(26)},
        "favorites": {f"F{index:021}" for index in range(19)},
    }

    assert primary_artist_shortfalls(artist_sets) == [
        {"categories": ("favorites",), "artists_needed": 20, "artists_available": 19},
        {
            "categories": ("adjacent_discoveries", "wildcards"),
            "artists_needed": 44,
            "artists_available": 35,
        },
    ]


def test_search_backtracks_from_a_favorite_whose_credited_artist_is_needed_for_wildcards():
    demo = demo_pool()
    groups = {
        category: [item for item in demo if item.category == category][
            : target + (category in {"favorites", "wildcards"})
        ]
        for category, target in EXPECTED.items()
    }
    favorites = groups["favorites"]
    wildcards = groups["wildcards"]
    favorite = favorites[0]
    favorites[0] = replace(
        favorite,
        score=100,
        identity=replace(
            favorite.identity, artists=(*favorite.identity.artists, *wildcards[0].identity.artists)
        ),
    )
    favorites[-1] = replace(favorites[-1], score=0)
    wildcards[-1] = replace(
        wildcards[-1],
        score=0,
        identity=replace(wildcards[-1].identity, artists=wildcards[1].identity.artists),
    )
    pool = tuple(item for group in groups.values() for item in group)
    cooldowns = cooldown_index()

    plan = select_plan(pool, cooldowns, search_budget=PLAYLIST_SIZE + 1)

    assert favorite.identity.spotify_track_id not in plan
    assert favorites[-1].identity.spotify_track_id in plan
    assert select_plan(tuple(reversed(pool)), cooldowns, search_budget=PLAYLIST_SIZE + 1) == plan
    assert validate_plan(plan, pool, cooldowns) == EXPECTED


def _cross_category_budget_fixture(*, enough_distinct_artists=True):
    pool = []

    def add(category, primaries, genre):
        entries = []
        for primary in primaries:
            index = len(pool)
            identity = TrackIdentity(
                None,
                f"Synthetic recording {index}",
                f"T{index:021}",
                (ArtistIdentity(None, f"Synthetic artist {primary}", f"A{primary:021}"),),
                True,
                True,
            )
            entries.append(Candidate(identity, category, genre, 100, "PLAYABLE"))
            pool.append(entries[-1])
        return entries

    favorites = add("favorites", range(35), "rock")
    other_rediscoveries = list(range(35, 46))
    if not enough_distinct_artists:
        other_rediscoveries[-1] = 0
    rediscoveries = add("rediscoveries", [*range(13, 35), *other_rediscoveries], "soul")
    adjacent_rock = add("adjacent_discoveries", range(46, 72), "rock")
    adjacent_soul = add("adjacent_discoveries", range(72, 87), "soul")
    wildcards = add("wildcards", range(87, 104), "soul")
    # This top adjacent pick removes one of the 46 shared history primaries as a featured credit.
    trap = adjacent_rock[0]
    featured = rediscoveries[22].identity.artists[0]
    pool[35 + 33] = replace(
        trap, identity=replace(trap.identity, artists=(*trap.identity.artists, featured))
    )
    rock = favorites[:20] + adjacent_rock[1:]
    soul = rediscoveries[7:] + adjacent_soul[:10] + wildcards[:9]
    witness = tuple(
        candidate.identity.spotify_track_id
        for pair in zip(rock, soul, strict=True)
        for candidate in pair
    )
    return tuple(pool), trap.identity.spotify_track_id, witness


def test_dynamic_search_finds_valid_plan_after_ranked_search_budget():
    pool, trap, witness = _cross_category_budget_fixture()
    cooldowns = cooldown_index()
    assert validate_plan(witness, pool, cooldowns) == EXPECTED
    with pytest.raises(PlanError, match=SEARCH_EXHAUSTED):
        select_plan(pool, cooldowns, search_budget=PLAYLIST_SIZE * 2)

    plan = select_plan(pool, cooldowns, search_budget=1000)

    assert trap not in plan
    assert validate_plan(plan, pool, cooldowns) == EXPECTED
    assert select_plan(tuple(reversed(pool)), cooldowns, search_budget=1000) == plan


def test_dynamic_search_distinguishes_definitive_subset_and_genre_impossibility():
    pool, _, _ = _cross_category_budget_fixture(enough_distinct_artists=False)
    with pytest.raises(PlanError, match="No plan satisfies"):
        select_plan(pool, cooldown_index(), search_budget=400)

    pool, _, _ = _cross_category_budget_fixture()
    all_history_rock = tuple(
        replace(item, genre=" ROCK ") if item.category == "rediscoveries" else item for item in pool
    )
    with pytest.raises(PlanError, match="No plan satisfies"):
        select_plan(all_history_rock, cooldown_index(), search_budget=400)


def test_cli_dry_run_never_initializes_auth_or_history(monkeypatch, tmp_path, capsys):
    monkeypatch.chdir(tmp_path)

    def forbidden(*args, **kwargs):
        pytest.fail("Dry run must be offline and independent of the history database.")

    monkeypatch.setattr("spotify_chaos.cli.AuthManager", forbidden)
    monkeypatch.setattr("spotify_chaos.cli.HistoryStore", forbidden)
    assert main(["playlist-dry-run"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["mode"] == "SYNTHETIC_PLAYLIST_DRY_RUN"
    assert report["category_counts"] == EXPECTED
    assert report["track_count"] == 90
    assert report["spotify_access"] == "NOT_CONTACTED"
    assert report["playlist_created"] is False
    assert not list(tmp_path.iterdir())


def _multiple_mixes(days, extras=0):
    source = demo_pool()
    base = [
        item
        for name, target in EXPECTED.items()
        for item in [item for item in source if item.category == name][:target]
    ]
    return tuple(
        replace(
            item,
            identity=replace(
                item.identity,
                spotify_track_id=f"T{index:021}",
                artists=(ArtistIdentity(None, f"Artist {index}", f"A{index:021}"),),
            ),
        )
        for index, item in enumerate(base * days + base[:extras])
    )


@pytest.mark.parametrize(
    "days,extras,total", [(1, 15, 90), (2, 0, 90), (2, 1, 91), (2, 7, 97), (2, 17, 100), (3, 0, 90)]
)
def test_bonus_tracks_protect_other_complete_mixes(days, extras, total):
    pool = _multiple_mixes(days, extras)
    cooldowns = cooldown_index()
    plan = select_plan(pool, cooldowns)
    assert len(plan) == total and len(set(plan)) == total
    assert plan == select_plan(tuple(reversed(pool)), cooldowns)
    counts = validate_plan(plan, pool, cooldowns)
    assert counts == EXPECTED | {"favorites": 20 + total - 90}
    remaining = pool
    for _ in range(days - 1):
        remaining = tuple(item for item in remaining if item.identity.spotify_track_id not in plan)
        plan = select_plan(remaining, cooldowns)
        validate_plan(plan, remaining, cooldowns)


def test_bonus_rejects_featured_conflict_exclusion_and_unknown_genre():
    pool = list(_multiple_mixes(2, 3))
    for offset in range(3):
        item = pool[-1 - offset]
        pool[-1 - offset] = replace(item, score=0)
    pool[-1] = replace(pool[-1], genre="unknown")
    for index, other in [
        (-2, ArtistIdentity(None, "Blue October", "Z" * 22)),
        (-3, pool[1].identity.artists[0]),
    ]:
        item = pool[index]
        pool[index] = replace(
            item, identity=replace(item.identity, artists=(*item.identity.artists, other))
        )
    assert len(select_plan(tuple(pool), cooldown_index())) == 90


def test_minimum_pool_can_repeat_after_a_full_week_without_reusing_tracks_early():
    pool = _multiple_mixes(7)
    by_id = {item.identity.spotify_track_id: item.identity for item in pool}
    appearances = []
    settings = Settings()
    for day in range(8):
        target = TARGET + timedelta(days=day)
        cooldowns = CooldownIndex(
            appearances, settings, target_date=target, policy=settings.cooldowns
        )
        plan = select_plan(pool, cooldowns)
        assert validate_plan(plan, pool, cooldowns) == EXPECTED
        if day == 0:
            first = plan
        if day == 7:
            assert set(plan) == set(first)
        appearances.extend(ChaosAppearance(day + 1, target, "verified", by_id[key]) for key in plan)
