"""Run the existing daily workflow from an unattended scheduler."""

from collections import Counter
from collections.abc import Callable, Mapping
from datetime import date, datetime, time, timedelta
from pathlib import Path

from .catalog import SPOTIFY_ID
from .clock import DENVER, denver_now, playlist_date
from .playlist_plan import CATEGORY_TARGETS, MAX_PLAYLIST_SIZE, PLAYLIST_SIZE, SEARCH_EXHAUSTED

_RUN_AFTER = time(4, 20)
_MAX_REFRESH_BATCHES = 7
# The scheduled wildcard pool has 27 slots, six reserved for cache misses.
# At most 21 ready tracks leave 12 alternatives beyond its nine required tracks.
MAX_RESERVE_HEADROOM = 12
_PUBLICATION_FAILURES = ("BLOCKED", "FAILED", "PARTIAL", "UNVERIFIED")
_FAILURE_KINDS = (
    "authorization",
    "spotify_http",
    "spotify_transport",
    "timeout",
    "invalid_response",
    "local_error",
)
_POOL_STATUSES = (
    "AVAILABILITY_UNKNOWN",
    "CACHE_MISS",
    "COOLDOWN_BLOCKED",
    "COOLDOWN_UNKNOWN",
    "CREDITS_UNVERIFIED",
    "ELIGIBLE",
    "EXCLUDED",
    "IDENTITY_UNVERIFIED",
    "NOT_FOUND",
    "RESPONSE_UNVERIFIED",
    "UNAVAILABLE",
    "UNKNOWN_GENRE",
)
_DRY_RUN_STOP_REASONS = (
    "The eligible pool falls short of at least one category target.",
    "The eligible pool falls short of the 90-track minimum.",
    SEARCH_EXHAUSTED,
    "No plan satisfies the category, artist, and genre rules in this pool.",
)


def scheduled_publish_at(target_date: date) -> datetime:
    return datetime.combine(target_date, _RUN_AFTER, tzinfo=DENVER)


def _is_report(report: dict[str, object], mode: str, target: str) -> bool:
    return report.get("mode") == mode and report.get("target_date") == target


def _failure_details(report: dict[str, object]) -> dict[str, object]:
    details: dict[str, object] = {}
    kind = report.get("failure_kind")
    if kind in _FAILURE_KINDS:
        details["failure_kind"] = kind
        diagnostic = report.get("diagnostic")
        if isinstance(diagnostic, str) and len(diagnostic) <= 240 and diagnostic.isprintable():
            details["diagnostic"] = diagnostic
    http_status = report.get("spotify_http_status")
    if kind == "spotify_http" and type(http_status) is int and 100 <= http_status <= 599:
        details["spotify_http_status"] = http_status
    if kind == "authorization" or report.get("authorization_error") is True:
        details["authorization_error"] = True
    return details


def _dry_run_counts(
    report: dict[str, object],
) -> tuple[dict[str, int], dict[str, int], dict[str, int], dict[str, dict[str, int]]]:
    eligible = report.get("eligible_counts")
    primary_artists = report.get("eligible_primary_artist_counts")
    unlabeled = report.get("unlabeled_primary_artist_counts")
    counts = report.get("category_status_counts")
    eligible_counts: dict[str, int] = {}
    primary_counts: dict[str, int] = {}
    unlabeled_counts: dict[str, int] = {}
    status_counts: dict[str, dict[str, int]] = {}
    for category in CATEGORY_TARGETS:
        eligible_count = eligible.get(category) if isinstance(eligible, dict) else None
        if type(eligible_count) is int and eligible_count >= 0:
            eligible_counts[category] = eligible_count
            primary_count = (
                primary_artists.get(category) if isinstance(primary_artists, dict) else None
            )
            if type(primary_count) is int and 0 <= primary_count <= eligible_count:
                primary_counts[category] = primary_count
        category_counts = counts.get(category) if isinstance(counts, dict) else None
        if isinstance(category_counts, dict):
            status_counts[category] = {
                status: count
                for status, count in category_counts.items()
                if status in _POOL_STATUSES and type(count) is int and count >= 0
            }
            unlabeled_count = unlabeled.get(category) if isinstance(unlabeled, dict) else None
            if type(unlabeled_count) is int and 0 <= unlabeled_count <= status_counts[category].get(
                "UNKNOWN_GENRE", 0
            ):
                unlabeled_counts[category] = unlabeled_count
    return eligible_counts, primary_counts, unlabeled_counts, status_counts


def _primary_artist_shortfalls(
    raw: object,
    eligible: dict[str, int],
    primary: dict[str, int],
    targets: Mapping[str, int] = CATEGORY_TARGETS,
) -> dict[tuple[str, ...], tuple[int, int]]:
    shortfalls: dict[tuple[str, ...], tuple[int, int]] = {}
    if not isinstance(raw, list):
        return shortfalls
    upper = eligible | primary
    for row in raw:
        names = row.get("categories") if isinstance(row, dict) else None
        if not isinstance(names, list) or not 0 < len(names) <= len(targets):
            continue
        categories = tuple(category for category in targets if category in names)
        if len(categories) != len(names):
            continue
        needed = row.get("artists_needed")
        available = row.get("artists_available")
        if (
            type(needed) is not int
            or needed != sum(targets[category] for category in categories)
            or type(available) is not int
            or not 0 <= available < needed
            or any(available < primary.get(category, 0) for category in categories)
            or available > sum(upper.get(category, needed) for category in categories)
        ):
            continue
        shortfalls.setdefault(categories, (needed, available))
    return shortfalls


def _shortfall_rows(shortfalls: dict[tuple[str, ...], tuple[int, int]]) -> list[dict[str, object]]:
    return [
        {"categories": list(categories), "artists_needed": needed, "artists_available": available}
        for categories, (needed, available) in shortfalls.items()
    ]


def _refresh_options(
    eligible: dict[str, int],
    statuses: dict[str, dict[str, int]],
    request_budget: int,
    no_progress: Counter[str],
    shortfalls: dict[tuple[str, ...], tuple[int, int]],
) -> tuple[int, list[str]]:
    if len(eligible) != len(CATEGORY_TARGETS) and not shortfalls:
        return request_budget, []

    misses = {
        category: statuses.get(category, {}).get("CACHE_MISS", 0) for category in CATEGORY_TARGETS
    }
    deficits = {
        frozenset(categories): needed - available
        for categories, (needed, available) in shortfalls.items()
    }
    for category, count in eligible.items():
        deficit = CATEGORY_TARGETS[category] - count
        if deficit > 0:
            singleton = frozenset((category,))
            deficits[singleton] = max(deficit, deficits.get(singleton, 0))
    if deficits:
        possible = {group: sum(misses[category] for category in group) for group in deficits}
        # The current shortlist may show only part of the unchecked bank.
        # Each completed batch can reveal more candidates in the next window.
        pending = [group for group in deficits if possible[group]]
        categories = [
            category
            for category in CATEGORY_TARGETS
            if misses[category] and any(category in group for group in pending)
        ]
        useful_attempts = sum(min(deficits[group] + 3, possible[group]) for group in pending)
        return min(request_budget, useful_attempts, sum(misses[c] for c in categories)), categories

    # Try the tightest categories first, giving others a turn if those batches stall.
    priorities = {
        category: (no_progress[category], eligible[category] - target)
        for category, target in CATEGORY_TARGETS.items()
        if misses[category]
    }
    if not priorities:
        return 0, []
    best = min(priorities.values())
    categories = [category for category, priority in priorities.items() if priority == best]
    # A single category at its exact quota needs enough alternatives to swap tracks.
    alternatives = 12 if len(categories) == 1 and best[1] == 0 else 3
    useful_attempts = sum(min(alternatives, misses[category]) for category in categories)
    return min(request_budget, useful_attempts), categories


def _reserve_refresh_options(
    shortfalls: dict[str, int],
    shared_shortfalls: dict[tuple[str, ...], tuple[int, int]],
    statuses: dict[str, dict[str, int]],
    request_budget: int,
) -> tuple[int, list[str]]:
    deficits = {(category,): shortfall for category, shortfall in shortfalls.items()} | {
        group: needed - available
        for group, (needed, available) in shared_shortfalls.items()
        if len(group) > 1
    }
    misses = {
        category: statuses.get(category, {}).get("CACHE_MISS", 0) for category in CATEGORY_TARGETS
    }
    categories = [
        category
        for category in CATEGORY_TARGETS
        if misses[category] and any(category in group for group in deficits)
    ]
    useful_attempts = sum(
        min(shortfall, sum(misses[category] for category in group))
        for group, shortfall in deficits.items()
    )
    available_attempts = sum(misses[category] for category in categories)
    return min(request_budget, useful_attempts, available_attempts), categories


def _publish_summary(
    code: int, report: dict[str, object], target: str, *, expected_tracks: int | None
) -> tuple[int, dict[str, object]]:
    recover = expected_tracks is None
    status = report.get("status")
    facts: dict[str, object] = {"stage": "recovery" if recover else "publish"}
    if _is_report(report, "PLAYLIST_DAILY_PUBLISH", target):
        for key in ("recovery_only", "profile_public", "library_saved"):
            value = report.get(key)
            if type(value) is bool:
                facts[key] = value
        playlist_id = report.get("playlist_id")
        if isinstance(playlist_id, str) and SPOTIFY_ID.fullmatch(playlist_id):
            facts["playlist_id"] = playlist_id
        verified_tracks = report.get("verified_tracks")
        if type(verified_tracks) is int and 0 <= verified_tracks <= MAX_PLAYLIST_SIZE:
            facts["verified_tracks"] = verified_tracks
        if (
            code == 0
            and status == "VERIFIED"
            and type(verified_tracks) is int
            and PLAYLIST_SIZE <= verified_tracks <= MAX_PLAYLIST_SIZE
            and (recover or verified_tracks == expected_tracks)
            and facts.get("library_saved") is True
            and (
                (recover and facts.get("recovery_only") is True and "profile_public" in facts)
                or (not recover and facts.get("profile_public") is True)
            )
        ):
            return 0, facts | {"status": "VERIFIED"}
    return 2, facts | _failure_details(report) | {
        "status": status if status in _PUBLICATION_FAILURES else "BLOCKED",
        "stop_reason": "The daily playlist was not verified.",
    }


def run_scheduled_playlist(
    *,
    curation: Path,
    run_command: Callable[[list[str]], tuple[int, dict[str, object]]],
    now: datetime | None = None,
    request_budget: int = 100,
    preview: bool = False,
    target_date: date | None = None,
    reserve_headroom: int = 0,
    total_request_budget: int | None = None,
) -> tuple[int, dict[str, object]]:
    """Prepare and verify one Denver date, refreshing the cache only when needed.

    Preview headroom can also refresh toward per-category distinct primary artist goals.
    The command adapter supplies only safe, structured failure diagnostics. It may
    mark a failed refresh as having possibly written cache entries.
    """
    if type(request_budget) is not int or not 0 <= request_budget <= 100:
        raise ValueError("The catalog request budget must be 0 through 100.")
    if total_request_budget is not None and (
        type(total_request_budget) is not int or not 0 <= total_request_budget <= 700
    ):
        raise ValueError("The total catalog request budget must be 0 through 700.")
    if type(reserve_headroom) is not int or not 0 <= reserve_headroom <= MAX_RESERVE_HEADROOM:
        raise ValueError(f"Reserve headroom must be 0 through {MAX_RESERVE_HEADROOM}.")
    if reserve_headroom and not preview:
        raise ValueError("Reserve headroom requires preview mode.")
    if target_date is not None and (not preview or type(target_date) is not date):
        raise ValueError("An explicit target date requires preview mode.")

    current_time = denver_now() if now is None else now
    today = playlist_date(current_time)
    target = target_date or today
    target_text = target.isoformat()
    date_args = ["--target-date", target_text]
    summary: dict[str, object] = {
        "mode": "SCHEDULED_PLAYLIST",
        "target_date": target_text,
        "preview": preview,
        "catalog_http_attempts": 0,
    }
    reserve_targets = (
        {category: count + reserve_headroom for category, count in CATEGORY_TARGETS.items()}
        if reserve_headroom
        else {}
    )
    if reserve_targets:
        summary["reserve_targets"] = reserve_targets
    if total_request_budget is not None:
        summary["total_request_budget"] = total_request_budget
    if not preview and current_time.astimezone(DENVER).time() < _RUN_AFTER:
        return 0, summary | {"status": "SKIPPED", "stage": "time_gate"}

    pool_args = [
        *date_args,
        "--curation",
        str(curation),
        "--depth",
        "3",
        "--history-depth",
        "12",
        "--diversify-history",
        "--skip-blocked-discovery-tracks",
        "--prioritize-history-by-cooldown",
        "--use-catalog-reserve",
    ]
    if preview and (target - today).days == 1:
        pool_args.append("--fresh-through-morning")
        summary["catalog_fresh_through"] = scheduled_publish_at(target).isoformat(
            timespec="seconds"
        )
    dry_args = ["playlist-daily-dry-run", *pool_args]
    if reserve_headroom:
        dry_args.extend(("--reserve-headroom-check", str(reserve_headroom)))
    attempts = 0
    can_refresh = request_budget > 0
    refresh_failure = None
    last_known_misses = 0
    no_progress: Counter[str] = Counter()
    pre_refresh_counts: dict[str, int] = {}
    for batch in range(_MAX_REFRESH_BATCHES + 1):
        code, dry = run_command(dry_args)
        valid_report = _is_report(dry, "PLAYLIST_DAILY_DRY_RUN", target_text)
        dry_status = dry.get("status")
        track_count = dry.get("track_count")
        validated = (
            code == 0
            and valid_report
            and dry_status == "VALIDATED"
            and type(track_count) is int
            and PLAYLIST_SIZE <= track_count <= MAX_PLAYLIST_SIZE
        )
        eligible, primary_artists, unlabeled_artists, statuses = (
            _dry_run_counts(dry) if valid_report else ({}, {}, {}, {})
        )
        distinct_artists = dry.get("distinct_primary_artist_count")
        if (
            valid_report
            and type(distinct_artists) is int
            and max(primary_artists.values(), default=0)
            <= distinct_artists
            <= sum(eligible.values())
        ):
            summary["distinct_primary_artist_count"] = distinct_artists
            summary["minimum_artist_shortfall"] = max(0, PLAYLIST_SIZE - distinct_artists)
        else:
            summary.pop("distinct_primary_artist_count", None)
            summary.pop("minimum_artist_shortfall", None)
        categories = dry.get("category_counts")
        summary.pop("category_counts", None)
        if (
            validated
            and isinstance(categories, dict)
            and categories.keys() == CATEGORY_TARGETS.keys()
            and all(
                type(value) is int and value >= CATEGORY_TARGETS[name]
                for name, value in categories.items()
            )
            and sum(categories.values()) == track_count
        ):
            summary["category_counts"] = categories
        reserve_shortfalls = {
            category: target - primary_artists[category]
            for category, target in reserve_targets.items()
            if category in primary_artists and primary_artists[category] < target
        }
        measured_reserve = bool(reserve_targets) and len(primary_artists) == len(reserve_targets)
        shared_reserve_shortfalls = {}
        if reserve_targets:
            raw_reserve_shortfalls = dry.get("reserve_primary_artist_shortfalls")
            if valid_report:
                shared_reserve_shortfalls = _primary_artist_shortfalls(
                    raw_reserve_shortfalls,
                    eligible,
                    primary_artists,
                    reserve_targets,
                )
            reserve_status = "NOT_CHECKED"
            if valid_report and code == 2 and dry_status == "BLOCKED":
                reserve_status = "BLOCKED"
            elif validated and measured_reserve:
                if reserve_shortfalls or shared_reserve_shortfalls:
                    reserve_status = "SHORT"
                elif isinstance(raw_reserve_shortfalls, list) and not raw_reserve_shortfalls:
                    reserve_status = "READY"
            summary.update(
                reserve_shortfalls=reserve_shortfalls,
                reserve_primary_artist_shortfalls=_shortfall_rows(shared_reserve_shortfalls),
                reserve_status=reserve_status,
            )
        shortfalls = (
            _primary_artist_shortfalls(
                dry.get("primary_artist_shortfalls"), eligible, primary_artists
            )
            if valid_report
            else {}
        )
        if shortfalls:
            summary["primary_artist_shortfalls"] = _shortfall_rows(shortfalls)
        elif valid_report:
            summary.pop("primary_artist_shortfalls", None)
        eligible_bound = eligible | primary_artists
        for category, previous in pre_refresh_counts.items():
            if eligible_bound.get(category, previous) > previous:
                no_progress[category] = 0
            else:
                no_progress[category] += 1
        pre_refresh_counts = {}
        misses = sum(counts.get("CACHE_MISS", 0) for counts in statuses.values())
        if eligible or statuses:
            summary.update(eligible_counts=eligible, category_status_counts=statuses)
            if primary_artists:
                summary["eligible_primary_artist_counts"] = primary_artists
            else:
                summary.pop("eligible_primary_artist_counts", None)
            if unlabeled_artists:
                summary["unlabeled_primary_artist_counts"] = unlabeled_artists
            else:
                summary.pop("unlabeled_primary_artist_counts", None)
            last_known_misses = misses
        if code == 0 and valid_report and dry_status == "ALREADY_JOURNALED":
            if preview:
                return 0, summary | {"status": "ALREADY_JOURNALED", "stage": "dry_run"}
            code, report = run_command(["playlist-daily-publish", *date_args])
            code, publication = _publish_summary(code, report, target_text, expected_tracks=None)
            return code, summary | publication
        if validated and not preview:
            summary["track_count"] = track_count
            code, report = run_command(["playlist-daily-publish", *pool_args, "--public"])
            code, publication = _publish_summary(
                code, report, target_text, expected_tracks=track_count
            )
            return code, summary | publication

        batch_budget = (
            request_budget
            if total_request_budget is None
            else min(request_budget, total_request_budget - attempts)
        )
        refresh_budget = 0
        refresh_categories = []
        warming_reserve = validated and measured_reserve
        if can_refresh and misses and batch_budget > 0 and batch < _MAX_REFRESH_BATCHES:
            if warming_reserve:
                refresh_budget, refresh_categories = _reserve_refresh_options(
                    reserve_shortfalls, shared_reserve_shortfalls, statuses, batch_budget
                )
            elif (
                valid_report
                and code == 2
                and dry_status == "BLOCKED"
                and dry.get("stop_reason") != SEARCH_EXHAUSTED
            ):
                refresh_budget, refresh_categories = _refresh_options(
                    eligible_bound,
                    statuses,
                    batch_budget,
                    no_progress,
                    shortfalls,
                )
        if not refresh_budget:
            if validated:
                return 0, summary | {
                    "status": "VALIDATED",
                    "stage": "dry_run",
                    "track_count": track_count,
                }
            if (
                can_refresh
                and misses
                and attempts
                and valid_report
                and dry_status == "BLOCKED"
                and dry.get("stop_reason") != SEARCH_EXHAUSTED
            ):
                if batch_budget <= 0:
                    summary["refresh_stop_reason"] = "total_request_budget"
                elif batch == _MAX_REFRESH_BATCHES:
                    summary["refresh_stop_reason"] = "batch_limit"
            break
        refresh_args = ["--request-budget", str(refresh_budget)]
        for category in refresh_categories:
            refresh_args.extend(("--refresh-category", category))
        code, inventory = run_command(
            [
                "playlist-pool",
                *pool_args,
                *([] if warming_reserve else ["--stop-when-plan-ready"]),
                "--as-of",
                (target - timedelta(days=1)).isoformat(),
                *refresh_args,
            ]
        )
        used = inventory.get("catalog_http_attempts")
        if type(used) is int and 0 <= used <= refresh_budget:
            attempts += used
            summary["catalog_http_attempts"] = attempts
        else:
            summary["catalog_http_attempts"] = None
        if (
            code != 0
            or not _is_report(inventory, "PLAYLIST_POOL", target_text)
            or inventory.get("status") != "INVENTORY"
            or summary["catalog_http_attempts"] is None
        ):
            refresh_failure = _failure_details(inventory)
            if code == 0:
                refresh_failure.setdefault("failure_kind", "invalid_response")
            # A failed warming batch may have filled part of the cache before stopping.
            if warming_reserve or (
                inventory.get("cache_may_have_changed") is True
                and "failure_kind" in refresh_failure
                and "authorization_error" not in refresh_failure
            ):
                summary["catalog_refresh_failure"] = refresh_failure
                can_refresh = False
                continue
            break
        summary["refresh_batches"] = batch + 1
        can_refresh = used > 0
        pre_refresh_counts = {
            category: eligible_bound[category]
            for category in refresh_categories
            if category in eligible_bound
        }

    if refresh_failure is not None:
        if summary.pop("catalog_refresh_failure", None) is not None:
            recheck_failure = _failure_details(dry)
            if recheck_failure:
                summary["cache_recheck_failure"] = recheck_failure
        return 2, summary | refresh_failure | {
            "status": "BLOCKED",
            "stage": "catalog_refresh",
            "cache_misses": last_known_misses,
            "stop_reason": "The catalog refresh did not complete.",
        }

    reason = dry.get("stop_reason")
    failure = _failure_details(dry)
    if valid_report and dry_status == "BLOCKED" and reason in _DRY_RUN_STOP_REASONS:
        safe_reason = reason
    elif failure:
        safe_reason = "The dry run could not complete."
    else:
        safe_reason = "The dry run did not validate a plan of at least 90 tracks."
    return 2, summary | failure | {
        "status": "BLOCKED",
        "stage": "dry_run",
        "cache_misses": last_known_misses,
        "stop_reason": safe_reason,
    }
