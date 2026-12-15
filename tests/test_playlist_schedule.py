from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import Mock, call

import pytest

from spotify_chaos.playlist_schedule import run_scheduled_playlist

TARGETS = {"favorites": 20, "rediscoveries": 26, "adjacent_discoveries": 35, "wildcards": 9}
TARGET = "2026-07-15"
NOW = datetime(2026, 7, 15, 10, 20, tzinfo=UTC)
CURATION = Path("private/playlist-curation.public.toml")
DATE_ARGS = ["--target-date", TARGET]
POOL_ARGS = [
    *DATE_ARGS,
    "--curation",
    str(CURATION),
    "--depth",
    "3",
    "--history-depth",
    "12",
    "--diversify-history",
    "--skip-blocked-discovery-tracks",
    "--prioritize-history-by-cooldown",
    "--use-catalog-reserve",
]
DRY = ["playlist-daily-dry-run", *POOL_ARGS]
REFRESH = [
    "playlist-pool",
    *POOL_ARGS,
    "--stop-when-plan-ready",
    "--as-of",
    "2026-07-14",
    "--request-budget",
    "100",
]
WARM_RESERVE = [argument for argument in REFRESH if argument != "--stop-when-plan-ready"]
PUBLISH = ["playlist-daily-publish", *POOL_ARGS, "--public"]


def dry_report(status="VALIDATED", **fields):
    return {
        "mode": "PLAYLIST_DAILY_DRY_RUN",
        "target_date": TARGET,
        "status": status,
        **fields,
    }


def reserve_dry_args(headroom):
    return [*DRY, "--reserve-headroom-check", str(headroom)]


def publication_report(**fields):
    return {
        "mode": "PLAYLIST_DAILY_PUBLISH",
        "target_date": TARGET,
        "status": "VERIFIED",
        "verified_tracks": 90,
        "library_saved": True,
        "profile_public": True,
        "playlist_id": "P" * 22,
        "recovery_only": False,
        **fields,
    }


def inventory_report(attempts):
    return {
        "mode": "PLAYLIST_POOL",
        "target_date": TARGET,
        "status": "INVENTORY",
        "catalog_http_attempts": attempts,
    }


def schedule(run_command, **options):
    return run_scheduled_playlist(
        curation=CURATION, run_command=run_command, **({"now": NOW} | options)
    )


@pytest.mark.parametrize(
    "instant",
    [datetime(2026, 1, 15, 11, 19, tzinfo=UTC), datetime(2026, 7, 15, 10, 19, tzinfo=UTC)],
)
def test_early_denver_run_skips_without_running_commands(instant):
    run_command = Mock()

    code, result = schedule(run_command, now=instant)

    assert code == 0
    assert (result["status"], result["stage"]) == ("SKIPPED", "time_gate")
    assert result["catalog_http_attempts"] == 0
    run_command.assert_not_called()


@pytest.mark.parametrize("instant", [NOW, datetime(2026, 7, 16, 1, tzinfo=UTC)])
def test_validated_plan_publishes_publicly_for_the_denver_date(instant):
    run_command = Mock(side_effect=[(0, dry_report(track_count=90)), (0, publication_report())])

    code, result = schedule(run_command, now=instant)

    assert code == 0
    assert (result["status"], result["stage"], result["target_date"]) == (
        "VERIFIED",
        "publish",
        TARGET,
    )
    assert result["verified_tracks"] == 90
    assert result["profile_public"] is True
    assert result["catalog_http_attempts"] == 0
    assert run_command.call_args_list == [call(DRY), call(PUBLISH)]


@pytest.mark.parametrize("size", [91, 97, 100])
def test_scheduled_run_verifies_the_full_variable_playlist(size):
    counts = TARGETS | {"favorites": size - 70}
    run_command = Mock(
        side_effect=[
            (0, dry_report(track_count=size, category_counts=counts)),
            (0, publication_report(verified_tracks=size)),
        ]
    )
    code, result = schedule(run_command)
    assert code == 0 and result["status"] == "VERIFIED"
    assert result["track_count"] == result["verified_tracks"] == size
    assert result["category_counts"] == counts
    assert run_command.call_args_list == [call(DRY), call(PUBLISH)]


@pytest.mark.parametrize("verified", [90, 98.0, 99, 101])
def test_different_count_from_dry_run_is_never_verified(verified):
    run_command = Mock(
        side_effect=[
            (0, dry_report(track_count=98)),
            (0, publication_report(verified_tracks=verified)),
        ]
    )
    code, result = schedule(run_command)
    assert code == 2 and result["status"] == "BLOCKED"
    assert run_command.call_args_list == [call(DRY), call(PUBLISH)]


def test_cache_miss_refreshes_and_rechecks_before_publishing():
    missing = {"favorites": {"CACHE_MISS": 20}, "wildcards": {"CACHE_MISS": 8}}
    run_command = Mock(
        side_effect=[
            (2, dry_report("BLOCKED", category_status_counts=missing)),
            (0, inventory_report(28)),
            (0, dry_report(track_count=90)),
            (0, publication_report()),
        ]
    )

    code, result = schedule(run_command)

    assert code == 0 and result["status"] == "VERIFIED"
    assert result["catalog_http_attempts"] == 28
    assert run_command.call_args_list == [call(DRY), call(REFRESH), call(DRY), call(PUBLISH)]


@pytest.mark.parametrize(("cap", "attempts"), [(100, 7), (4, 4)])
def test_refresh_targets_only_deficient_categories_with_adaptive_budget(cap, attempts):
    eligible = TARGETS | {"favorites": 18, "rediscoveries": 24}
    statuses = {
        "favorites": {"CACHE_MISS": 15},
        "rediscoveries": {"CACHE_MISS": 2},
        "adjacent_discoveries": {"CACHE_MISS": 70},
        "wildcards": {"CACHE_MISS": 8},
    }
    run_command = Mock(
        side_effect=[
            (2, dry_report("BLOCKED", eligible_counts=eligible, category_status_counts=statuses)),
            (0, inventory_report(attempts)),
            (0, dry_report(track_count=90)),
        ]
    )

    code, result = schedule(run_command, preview=True, request_budget=cap)

    assert code == 0 and result["status"] == "VALIDATED"
    assert result["catalog_http_attempts"] == attempts
    assert run_command.call_args_list == [
        call(DRY),
        call(
            [
                *REFRESH[:-1],
                str(attempts),
                "--refresh-category",
                "favorites",
                "--refresh-category",
                "rediscoveries",
            ]
        ),
        call(DRY),
    ]


@pytest.mark.parametrize("wildcard_shortfall", [0, 3])
def test_preview_warms_only_reserve_shortfalls_with_cache_misses(wildcard_shortfall):
    reserve_targets = {category: target + 3 for category, target in TARGETS.items()}
    primary = reserve_targets | {"favorites": 21, "wildcards": 12 - wildcard_shortfall}
    fields = {
        "track_count": 90,
        "eligible_counts": reserve_targets,
        "reserve_primary_artist_shortfalls": [],
        "category_status_counts": {
            "favorites": {"CACHE_MISS": 10},
            "rediscoveries": {"CACHE_MISS": 20},
            "wildcards": {"UNKNOWN_GENRE": 4},
        },
    }
    run_command = Mock(
        side_effect=[
            (0, dry_report(eligible_primary_artist_counts=primary, **fields)),
            (0, inventory_report(2)),
            (0, dry_report(eligible_primary_artist_counts=primary | {"favorites": 23}, **fields)),
        ]
    )

    code, result = schedule(run_command, preview=True, reserve_headroom=3)

    assert code == 0 and result["status"] == "VALIDATED"
    assert result["catalog_http_attempts"] == 2
    assert result["reserve_targets"] == reserve_targets
    assert result["reserve_status"] == ("SHORT" if wildcard_shortfall else "READY")
    assert result["reserve_shortfalls"] == ({"wildcards": 3} if wildcard_shortfall else {})
    assert run_command.call_args_list == [
        call(reserve_dry_args(3)),
        call([*WARM_RESERVE[:-1], "2", "--refresh-category", "favorites"]),
        call(reserve_dry_args(3)),
    ]


@pytest.mark.parametrize("budget", [0, 12])
def test_preview_warms_shared_reserve_shortfall_even_when_singletons_are_ready(budget):
    primary = {category: target + 5 for category, target in TARGETS.items()}
    shared = [
        {
            "categories": ["favorites", "rediscoveries"],
            "artists_needed": 56,
            "artists_available": 54,
        }
    ]
    fields = {
        "track_count": 90,
        "eligible_counts": primary,
        "eligible_primary_artist_counts": primary,
        "category_status_counts": {
            "favorites": {"CACHE_MISS": 3},
            "rediscoveries": {"CACHE_MISS": 4},
            "wildcards": {"CACHE_MISS": 20},
        },
    }
    replies = [(0, dry_report(reserve_primary_artist_shortfalls=shared, **fields))]
    expected = [call(reserve_dry_args(5))]
    if budget:
        replies += [
            (0, inventory_report(2)),
            (0, dry_report(reserve_primary_artist_shortfalls=[], **fields)),
        ]
        expected += [
            call(
                [
                    *WARM_RESERVE[:-1],
                    "2",
                    "--refresh-category",
                    "favorites",
                    "--refresh-category",
                    "rediscoveries",
                ]
            ),
            call(reserve_dry_args(5)),
        ]
    run_command = Mock(side_effect=replies)

    code, result = schedule(
        run_command, preview=True, reserve_headroom=5, total_request_budget=budget
    )

    assert code == 0 and result["status"] == "VALIDATED"
    assert result["reserve_status"] == ("READY" if budget else "SHORT")
    assert result["reserve_shortfalls"] == {}
    assert result["reserve_primary_artist_shortfalls"] == ([] if budget else shared)
    assert result["catalog_http_attempts"] == (2 if budget else 0)
    assert run_command.call_args_list == expected


def test_total_budget_covers_both_playlist_preparation_and_reserve_warming():
    primary = {category: target + 5 for category, target in TARGETS.items()}
    statuses = {"favorites": {"CACHE_MISS": 30}}
    blocked = dry_report(
        "BLOCKED",
        eligible_counts=primary | {"favorites": 19},
        category_status_counts=statuses,
    )
    validated = dry_report(
        track_count=90,
        eligible_counts=primary,
        eligible_primary_artist_counts=primary | {"favorites": 20},
        category_status_counts=statuses,
    )
    run_command = Mock(
        side_effect=[
            (2, blocked),
            (0, inventory_report(4)),
            (0, validated),
            (0, inventory_report(2)),
            (0, validated),
        ]
    )

    code, result = schedule(
        run_command, preview=True, reserve_headroom=5, request_budget=4, total_request_budget=6
    )

    assert code == 0 and result["status"] == "VALIDATED"
    assert result["catalog_http_attempts"] == result["total_request_budget"] == 6
    assert result["reserve_status"] == "SHORT" and result["reserve_shortfalls"] == {"favorites": 5}
    assert run_command.call_args_list == [
        call(reserve_dry_args(5)),
        call([*REFRESH[:-1], "4", "--refresh-category", "favorites"]),
        call(reserve_dry_args(5)),
        call([*WARM_RESERVE[:-1], "2", "--refresh-category", "favorites"]),
        call(reserve_dry_args(5)),
    ]


@pytest.mark.parametrize("options", [{}, {"reserve_headroom": 5, "total_request_budget": 0}])
def test_validated_preview_without_warming_budget_leaves_cache_alone(options):
    run_command = Mock(
        return_value=(
            0,
            dry_report(
                track_count=90,
                eligible_counts=TARGETS,
                eligible_primary_artist_counts=TARGETS,
                category_status_counts={"favorites": {"CACHE_MISS": 10}},
            ),
        )
    )

    code, result = schedule(run_command, preview=True, **options)

    assert code == 0 and result["status"] == "VALIDATED"
    assert result["catalog_http_attempts"] == 0
    if options:
        assert result["reserve_status"] == "SHORT"
        assert result["reserve_shortfalls"] == dict.fromkeys(TARGETS, 5)
    else:
        assert "reserve_status" not in result
    run_command.assert_called_once_with(reserve_dry_args(5) if options else DRY)


@pytest.mark.parametrize("still_valid", [True, False])
def test_warming_quota_failure_rechecks_once_and_never_retries(still_valid):
    fields = {
        "eligible_counts": TARGETS,
        "eligible_primary_artist_counts": TARGETS,
        "category_status_counts": {"favorites": {"CACHE_MISS": 10}},
    }
    quota = {
        "failure_kind": "spotify_http",
        "spotify_http_status": 429,
        "diagnostic": "Spotify development quota is exhausted. Stop and retry later.",
    }
    last = (
        (0, dry_report(track_count=90, **fields))
        if still_valid
        else (2, dry_report("BLOCKED", **fields))
    )
    run_command = Mock(
        side_effect=[
            (0, dry_report(track_count=90, **fields)),
            (2, quota | {"cache_may_have_changed": False, "error": "private child error"}),
            last,
        ]
    )

    code, result = schedule(run_command, preview=True, reserve_headroom=3)

    assert code == (0 if still_valid else 2)
    assert result["status"] == ("VALIDATED" if still_valid else "BLOCKED")
    assert result["reserve_status"] == ("SHORT" if still_valid else "BLOCKED")
    assert result["catalog_http_attempts"] is None
    if still_valid:
        assert result["catalog_refresh_failure"] == quota
        assert result["track_count"] == 90
    else:
        assert result["spotify_http_status"] == 429
        assert "track_count" not in result
    assert "private child error" not in str(result)
    assert run_command.call_args_list == [
        call(reserve_dry_args(3)),
        call([*WARM_RESERVE[:-1], "3", "--refresh-category", "favorites"]),
        call(reserve_dry_args(3)),
    ]


@pytest.mark.parametrize(
    ("options", "error"),
    [
        ({"reserve_headroom": 1}, "requires preview mode"),
        ({"reserve_headroom": 13, "preview": True}, "0 through 12"),
        ({"total_request_budget": 701, "preview": True}, "0 through 700"),
    ],
)
def test_reserve_warming_options_are_validated_before_commands(options, error):
    run_command = Mock()

    with pytest.raises(ValueError, match=error):
        schedule(run_command, **options)

    run_command.assert_not_called()


def test_refresh_advances_through_new_candidates_even_when_first_window_is_too_small():
    def shortage(count, misses):
        return 2, dry_report(
            "BLOCKED",
            eligible_counts=TARGETS | {"rediscoveries": count},
            category_status_counts={
                "favorites": {"CACHE_MISS": 40},
                "rediscoveries": {"CACHE_MISS": misses},
            },
        )

    run_command = Mock(
        side_effect=[
            shortage(14, 5),
            (0, inventory_report(5)),
            shortage(19, 10),
            (0, inventory_report(7)),
            (0, dry_report(track_count=90)),
        ]
    )
    code, result = schedule(run_command, preview=True)
    assert code == 0 and result["refresh_batches"] == 2
    assert result["catalog_http_attempts"] == 12
    assert run_command.call_args_list == [
        call(DRY),
        call([*REFRESH[:-1], "5", "--refresh-category", "rediscoveries"]),
        call(DRY),
        call([*REFRESH[:-1], "10", "--refresh-category", "rediscoveries"]),
        call(DRY),
    ]


def test_equal_slack_allows_compact_refresh_for_artist_and_genre_conflicts():
    statuses = {"favorites": {"CACHE_MISS": 3}, "wildcards": {"CACHE_MISS": 10}}
    run_command = Mock(
        side_effect=[
            (2, dry_report("BLOCKED", eligible_counts=TARGETS, category_status_counts=statuses)),
            (0, inventory_report(6)),
            (0, dry_report(track_count=90)),
        ]
    )

    code, result = schedule(run_command, preview=True)

    assert code == 0 and result["status"] == "VALIDATED"
    assert result["catalog_http_attempts"] == 6
    assert run_command.call_args_list == [
        call(DRY),
        call(
            [
                *REFRESH[:-1],
                "6",
                "--refresh-category",
                "favorites",
                "--refresh-category",
                "wildcards",
            ]
        ),
        call(DRY),
    ]


@pytest.mark.parametrize("budget", [8, 20])
def test_refresh_gives_single_tight_category_a_batch_of_alternatives(budget):
    eligible = {"favorites": 26, "rediscoveries": 26, "adjacent_discoveries": 48, "wildcards": 21}
    statuses = {category: {"CACHE_MISS": 30} for category in TARGETS}
    expected = min(budget, 12)
    run_command = Mock(
        side_effect=[
            (2, dry_report("BLOCKED", eligible_counts=eligible, category_status_counts=statuses)),
            (0, inventory_report(expected)),
            (0, dry_report(track_count=90)),
        ]
    )

    code, result = schedule(run_command, request_budget=budget, preview=True)

    assert code == 0 and result["status"] == "VALIDATED"
    assert result["catalog_http_attempts"] == expected
    assert run_command.call_args_list == [
        call(DRY),
        call([*REFRESH[:-1], str(expected), "--refresh-category", "rediscoveries"]),
        call(DRY),
    ]


def test_refresh_uses_primary_artist_counts_for_category_deficits():
    primary = TARGETS | {"favorites": 18}
    statuses = {"favorites": {"CACHE_MISS": 20}, "wildcards": {"CACHE_MISS": 20}}
    run_command = Mock(
        side_effect=[
            (
                2,
                dry_report(
                    "BLOCKED",
                    eligible_counts=TARGETS,
                    eligible_primary_artist_counts=primary,
                    category_status_counts=statuses,
                ),
            ),
            (0, inventory_report(5)),
            (0, dry_report(track_count=90)),
        ]
    )

    code, result = schedule(run_command, preview=True)

    assert code == 0 and result["status"] == "VALIDATED"
    assert run_command.call_args_list == [
        call(DRY),
        call([*REFRESH[:-1], "5", "--refresh-category", "favorites"]),
        call(DRY),
    ]


@pytest.mark.parametrize("history_misses", [3, 4])
def test_refresh_targets_shared_artist_shortage_only(history_misses):
    eligible = {"favorites": 21, "rediscoveries": 27, "adjacent_discoveries": 53, "wildcards": 24}
    shortfalls = [
        {
            "categories": ["favorites", "rediscoveries"],
            "artists_needed": 46,
            "artists_available": 39,
        }
    ]
    report = dry_report(
        "BLOCKED",
        eligible_counts=eligible,
        eligible_primary_artist_counts=eligible | {"wildcards": 23},
        category_status_counts={
            category: {"CACHE_MISS": 44 if category == "adjacent_discoveries" else history_misses}
            for category in TARGETS
        },
        primary_artist_shortfalls=shortfalls,
    )
    run_command = Mock(side_effect=[(2, report), (0, inventory_report(0)), (2, report)])

    code, result = schedule(run_command, preview=True)

    assert code == 2 and result["primary_artist_shortfalls"] == shortfalls
    refresh_args = [*REFRESH[:-1], str(history_misses * 2)]
    for category in ("favorites", "rediscoveries"):
        refresh_args.extend(["--refresh-category", category])
    assert run_command.call_args_list == [call(DRY), call(refresh_args), call(DRY)]


def test_shortage_with_no_remaining_candidates_does_not_check_unrelated_categories():
    primary = {"favorites": 28, "rediscoveries": 14, "adjacent_discoveries": 26, "wildcards": 12}
    blocked = dry_report(
        "BLOCKED",
        eligible_counts=primary,
        eligible_primary_artist_counts=primary,
        distinct_primary_artist_count=78,
        category_status_counts={
            "favorites": {"CACHE_MISS": 12},
            "wildcards": {"CACHE_MISS": 8},
        },
    )
    run_command = Mock(return_value=(2, blocked))
    code, result = schedule(run_command, preview=True)
    assert code == 2 and result["minimum_artist_shortfall"] == 12
    assert result["distinct_primary_artist_count"] == 78
    assert result["catalog_http_attempts"] == 0
    run_command.assert_called_once_with(DRY)


def test_refresh_broadens_after_primary_artist_counts_stall_in_tight_categories():
    primary = {"favorites": 20, "rediscoveries": 26, "adjacent_discoveries": 36, "wildcards": 24}
    initial = {"favorites": 21, "rediscoveries": 27, "adjacent_discoveries": 37, "wildcards": 24}
    with_more_tracks = initial | {"favorites": 22, "rediscoveries": 28}
    misses = {category: {"CACHE_MISS": 7} for category in TARGETS}
    after = misses | {"favorites": {"CACHE_MISS": 4}, "rediscoveries": {"CACHE_MISS": 4}}
    run_command = Mock(
        side_effect=[
            (
                2,
                dry_report(
                    "BLOCKED",
                    eligible_counts=initial,
                    eligible_primary_artist_counts=primary,
                    category_status_counts=misses,
                ),
            ),
            (0, inventory_report(6)),
            (
                2,
                dry_report(
                    "BLOCKED",
                    eligible_counts=with_more_tracks,
                    eligible_primary_artist_counts=primary,
                    category_status_counts=after,
                ),
            ),
            (0, inventory_report(3)),
            (0, dry_report(track_count=90)),
        ]
    )

    code, result = schedule(run_command, preview=True)

    assert code == 0 and result["status"] == "VALIDATED"
    assert result["catalog_http_attempts"] == 9
    assert run_command.call_args_list == [
        call(DRY),
        call(
            [
                *REFRESH[:-1],
                "6",
                "--refresh-category",
                "favorites",
                "--refresh-category",
                "rediscoveries",
            ]
        ),
        call(DRY),
        call([*REFRESH[:-1], "3", "--refresh-category", "adjacent_discoveries"]),
        call(DRY),
    ]


@pytest.mark.parametrize(
    "reason",
    [
        "The eligible pool falls short of at least one category target.",
        "The eligible pool falls short of the 90-track minimum.",
        "Selection search budget exhausted before finding a valid plan.",
        "No plan satisfies the category, artist, and genre rules in this pool.",
    ],
)
def test_blocked_dry_run_preserves_allowlisted_planner_reason(reason):
    run_command = Mock(return_value=(2, dry_report("BLOCKED", stop_reason=reason)))

    code, result = schedule(run_command, request_budget=0)

    assert code == 2 and result["stage"] == "dry_run"
    assert result["stop_reason"] == reason


def test_search_budget_exhaustion_stops_catalog_refresh():
    eligible = {"favorites": 39, "rediscoveries": 38, "adjacent_discoveries": 48, "wildcards": 21}
    reason = "Selection search budget exhausted before finding a valid plan."
    run_command = Mock(
        return_value=(
            2,
            dry_report(
                "BLOCKED",
                stop_reason=reason,
                eligible_counts=eligible,
                eligible_primary_artist_counts=eligible,
                category_status_counts={name: {"CACHE_MISS": 30} for name in eligible},
            ),
        )
    )

    code, result = schedule(run_command, request_budget=40, preview=True)

    assert code == 2 and result["stop_reason"] == reason
    assert result["catalog_http_attempts"] == 0
    run_command.assert_called_once_with(DRY)


def test_unlabeled_artist_diagnostic_counts_only_valid_category_candidates():
    run_command = Mock(
        return_value=(
            2,
            dry_report(
                "BLOCKED",
                category_status_counts={
                    "favorites": {"UNKNOWN_GENRE": 23},
                    "rediscoveries": {"UNKNOWN_GENRE": 2},
                    "wildcards": {"UNKNOWN_GENRE": 1},
                },
                unlabeled_primary_artist_counts={
                    "favorites": 13,
                    "rediscoveries": 3,
                    "wildcards": True,
                    "private-name": 1,
                },
            ),
        )
    )

    code, result = schedule(run_command, request_budget=0, preview=True)

    assert code == 2 and result["unlabeled_primary_artist_counts"] == {"favorites": 13}


def test_refresh_attempt_count_cannot_exceed_the_adaptive_batch_budget():
    run_command = Mock(
        side_effect=[
            (
                2,
                dry_report(
                    "BLOCKED",
                    eligible_counts=TARGETS | {"favorites": 18},
                    category_status_counts={"favorites": {"CACHE_MISS": 20}},
                ),
            ),
            (0, inventory_report(6)),
        ]
    )

    code, result = schedule(run_command)

    assert code == 2 and result["stage"] == "catalog_refresh"
    assert result["catalog_http_attempts"] is None
    assert result["failure_kind"] == "invalid_response"
    assert run_command.call_args_list == [
        call(DRY),
        call([*REFRESH[:-1], "5", "--refresh-category", "favorites"]),
    ]


@pytest.mark.parametrize(
    ("code", "report"),
    [
        (0, dry_report(track_count=89)),
        (0, dry_report(track_count=101)),
        (0, dry_report(track_count=99.0)),
        (0, dry_report(track_count=90, target_date="2026-07-16")),
        (2, dry_report(track_count=90)),
        (2, dry_report("BLOCKED", category_status_counts={"favorites": {"COOLDOWN_BLOCKED": 5}})),
    ],
)
def test_invalid_dry_runs_do_not_publish_or_refresh_for_non_cache_errors(code, report):
    run_command = Mock(return_value=(code, report))

    code, result = schedule(run_command)

    assert code == 2 and result["status"] == "BLOCKED"
    run_command.assert_called_once_with(DRY)


def test_successful_refreshes_are_bounded_even_if_the_dry_run_does_not_improve():
    missing = {"favorites": {"CACHE_MISS": 20}}
    run_command = Mock(
        side_effect=[
            *(
                (2, dry_report("BLOCKED", category_status_counts=missing)),
                (0, inventory_report(100)),
            )
            * 7,
            (2, dry_report("BLOCKED", category_status_counts=missing)),
        ]
    )

    code, result = schedule(run_command)

    assert code == 2 and result["status"] == "BLOCKED"
    assert result["catalog_http_attempts"] == 700
    assert result["refresh_stop_reason"] == "batch_limit"
    assert run_command.call_args_list == [call(DRY), call(REFRESH)] * 7 + [call(DRY)]


def test_reports_local_total_budget_when_a_plan_is_still_blocked():
    blocked = dry_report(
        "BLOCKED",
        eligible_counts=TARGETS | {"favorites": 18},
        category_status_counts={"favorites": {"CACHE_MISS": 10}},
    )
    run_command = Mock(side_effect=[(2, blocked), (0, inventory_report(3)), (2, blocked)])

    code, result = schedule(run_command, total_request_budget=3)

    assert code == 2 and result["status"] == "BLOCKED"
    assert result["catalog_http_attempts"] == 3
    assert result["refresh_stop_reason"] == "total_request_budget"
    assert run_command.call_args_list == [
        call(DRY),
        call([*REFRESH[:-1], "3", "--refresh-category", "favorites"]),
        call(DRY),
    ]


def test_failed_refresh_surfaces_authorization_error_without_rechecking_or_leaking():
    missing = {"favorites": {"CACHE_MISS": 20}}
    run_command = Mock(
        side_effect=[
            (2, dry_report("BLOCKED", category_status_counts=missing)),
            (
                2,
                {
                    "failure_kind": "authorization",
                    "diagnostic": "Spotify authorization could not be refreshed.",
                    "error": "private child diagnostic",
                    "cache_may_have_changed": True,
                },
            ),
        ]
    )

    code, result = schedule(run_command)

    assert code == 2
    assert (result["status"], result["stage"]) == ("BLOCKED", "catalog_refresh")
    assert result["catalog_http_attempts"] is None
    assert result["authorization_error"] is True
    assert result["failure_kind"] == "authorization"
    assert result["diagnostic"] == "Spotify authorization could not be refreshed."
    assert "private child" not in str(result)
    assert run_command.call_args_list == [call(DRY), call(REFRESH)]


@pytest.mark.parametrize(
    "failure",
    [
        {"failure_kind": "private child diagnostic", "diagnostic": "private child diagnostic"},
        {"failure_kind": "local_error", "diagnostic": "Extra line\nprivate child diagnostic"},
        {"failure_kind": "local_error", "diagnostic": "private child diagnostic" * 12},
        {"failure_kind": "local_error", "spotify_http_status": 503},
        {"failure_kind": "spotify_http", "spotify_http_status": True},
        {"failure_kind": "spotify_http", "spotify_http_status": "503"},
        {"failure_kind": "spotify_http", "spotify_http_status": 999},
    ],
)
def test_failed_refresh_omits_unrecognized_or_malformed_diagnostics(failure):
    missing = {"favorites": {"CACHE_MISS": 20}}
    run_command = Mock(
        side_effect=[
            (2, dry_report("BLOCKED", category_status_counts=missing)),
            (2, failure),
        ]
    )

    code, result = schedule(run_command)

    assert code == 2 and result["stage"] == "catalog_refresh"
    assert "diagnostic" not in result and "private child" not in str(result)
    assert "spotify_http_status" not in result
    run_command.assert_has_calls([call(DRY), call(REFRESH)])


@pytest.mark.parametrize("preview", [False, True])
def test_failed_refresh_can_recheck_cached_tracks_without_retrying_spotify(preview):
    missing = {"favorites": {"CACHE_MISS": 20}}
    refresh_problem = {
        "failure_kind": "spotify_http",
        "diagnostic": "Spotify catalog returned HTTP 503.",
        "spotify_http_status": 503,
    }
    run_command = Mock(
        side_effect=[
            (2, dry_report("BLOCKED", category_status_counts=missing)),
            (2, refresh_problem | {"cache_may_have_changed": True}),
            (0, dry_report(track_count=90, eligible_counts={"favorites": 28})),
            (0, publication_report()),
        ]
    )

    code, result = schedule(run_command, preview=preview)

    assert code == 0
    assert result["status"] == ("VALIDATED" if preview else "VERIFIED")
    assert result["catalog_refresh_failure"] == refresh_problem
    assert result["catalog_http_attempts"] is None
    assert result["eligible_counts"] == {"favorites": 28}
    expected_calls = [call(DRY), call(REFRESH), call(DRY)]
    assert run_command.call_args_list == (
        expected_calls if preview else expected_calls + [call(PUBLISH)]
    )


def test_failed_refresh_stops_if_cache_recheck_is_still_blocked():
    before = {"favorites": {"CACHE_MISS": 20}}
    after = {"favorites": {"CACHE_MISS": 16}}
    run_command = Mock(
        side_effect=[
            (2, dry_report("BLOCKED", category_status_counts=before)),
            (2, {"failure_kind": "timeout", "cache_may_have_changed": True}),
            (2, dry_report("BLOCKED", category_status_counts=after)),
        ]
    )

    code, result = schedule(run_command)

    assert code == 2
    assert (result["status"], result["stage"]) == ("BLOCKED", "catalog_refresh")
    assert result["failure_kind"] == "timeout"
    assert result["cache_misses"] == 16
    assert result["category_status_counts"] == after
    assert run_command.call_args_list == [call(DRY), call(REFRESH), call(DRY)]


def test_blocked_dry_run_exposes_only_safe_inventory_counts():
    run_command = Mock(
        return_value=(
            2,
            dry_report(
                "BLOCKED",
                eligible_counts={"favorites": 8, "rediscoveries": True, "unknown": 30},
                eligible_primary_artist_counts={
                    "favorites": 7,
                    "rediscoveries": 1,
                    "wildcards": 1,
                    "unknown": 30,
                },
                category_status_counts={
                    "favorites": {
                        "COOLDOWN_BLOCKED": 40,
                        "CACHE_MISS": 7,
                        "UNKNOWN_GENRE": "private detail",
                        "EXCLUDED": -1,
                        "RESPONSE_UNVERIFIED": False,
                        "unrecognized operator detail": 17,
                    },
                    "wildcards": {},
                    "private category": {"CACHE_MISS": 1},
                },
                stop_reason="private child diagnostic",
            ),
        )
    )

    code, result = schedule(run_command, request_budget=0)

    assert code == 2 and result["status"] == "BLOCKED"
    assert result["eligible_counts"] == {"favorites": 8}
    assert result["eligible_primary_artist_counts"] == {"favorites": 7}
    assert result["category_status_counts"] == {
        "favorites": {"COOLDOWN_BLOCKED": 40, "CACHE_MISS": 7},
        "wildcards": {},
    }
    assert result["cache_misses"] == 7
    assert "private" not in str(result)
    run_command.assert_called_once_with(DRY)


@pytest.mark.parametrize("size", [90, 100])
def test_existing_run_recovers_with_date_only_and_preserves_its_visibility(size):
    run_command = Mock(
        side_effect=[
            (0, dry_report("ALREADY_JOURNALED")),
            (0, publication_report(recovery_only=True, profile_public=False, verified_tracks=size)),
        ]
    )

    code, result = schedule(run_command)

    assert code == 0 and result["status"] == "VERIFIED"
    assert result["stage"] == "recovery" and result["recovery_only"] is True
    assert result["profile_public"] is False
    assert result["verified_tracks"] == size
    assert run_command.call_args_list == [call(DRY), call(["playlist-daily-publish", *DATE_ARGS])]


@pytest.mark.parametrize("status", ["VALIDATED", "ALREADY_JOURNALED"])
def test_preview_bypasses_time_gate_and_does_not_publish_or_recover(status):
    target = date(2026, 7, 13)
    run_command = Mock(
        return_value=(0, dry_report(status, target_date=target.isoformat(), track_count=90))
    )

    code, result = schedule(
        run_command,
        now=datetime(2026, 7, 15, tzinfo=UTC),
        preview=True,
        target_date=target,
    )

    assert code == 0 and result["status"] == status
    assert result["preview"] is True and result["target_date"] == target.isoformat()
    run_command.assert_called_once_with(
        [
            "playlist-daily-dry-run",
            "--target-date",
            target.isoformat(),
            *POOL_ARGS[2:],
        ]
    )


def test_live_run_cannot_override_its_denver_date():
    run_command = Mock()

    with pytest.raises(ValueError, match="requires preview mode"):
        schedule(run_command, target_date=date(2026, 7, 14))

    run_command.assert_not_called()


def test_tomorrow_preview_checks_and_refreshes_through_denver_morning_after_dst_change():
    target = date(2026, 3, 8)
    target_text = target.isoformat()
    run_command = Mock(
        side_effect=[
            (
                2,
                dry_report(
                    "BLOCKED",
                    target_date=target_text,
                    category_status_counts={"favorites": {"CACHE_MISS": 20}},
                ),
            ),
            (0, inventory_report(20) | {"target_date": target_text}),
            (0, dry_report(target_date=target_text, track_count=90)),
        ]
    )

    code, result = schedule(
        run_command,
        now=datetime(2026, 3, 8, 2, tzinfo=UTC),
        preview=True,
        target_date=target,
    )

    assert code == 0 and result["status"] == "VALIDATED"
    assert result["catalog_fresh_through"] == "2026-03-08T04:20:00-06:00"
    assert result["catalog_http_attempts"] == 20
    commands = [invocation.args[0] for invocation in run_command.call_args_list]
    assert [argv[0] for argv in commands] == [
        "playlist-daily-dry-run",
        "playlist-pool",
        "playlist-daily-dry-run",
    ]
    assert all("--fresh-through-morning" in argv for argv in commands)
