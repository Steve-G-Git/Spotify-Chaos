"""Recheck the week between targeted batches, using one shared request budget."""

import argparse
import json
from collections import Counter
from datetime import timedelta
from functools import partial
from itertools import chain
from pathlib import Path

from spotify_chaos.auth import AuthError, AuthManager
from spotify_chaos.catalog import CatalogClient, SpotifyAPIError
from spotify_chaos.catalog_verification import CatalogCache, CatalogProjection
from spotify_chaos.cli import (
    _evaluate_daily_dry_run,
    _forecast_verified_count,
    parser,
)
from spotify_chaos.clock import playlist_date
from spotify_chaos.config import load_settings
from spotify_chaos.cooldowns import CooldownIndex
from spotify_chaos.decision_models import ChaosAppearance
from spotify_chaos.errors import ChaosError
from spotify_chaos.familiarity import score_history
from spotify_chaos.history import HistoryStore
from spotify_chaos.playlist_plan import CATEGORY_TARGETS
from spotify_chaos.playlist_pool import (
    is_known_blocked_discovery,
    pool_entries,
    prepare_pool,
    read_curation,
)

DEFAULT_REQUEST_BUDGET = 40
FORECAST_DAYS = 7
MODE = "RESERVE_REFILL"


def find_gap(options, settings, start):
    reports = {}
    simulated = ()
    for offset in range(FORECAST_DAYS):
        day = start + timedelta(days=offset)
        report, tracks = _evaluate_daily_dry_run(options, settings, day, simulated)
        reports[day] = report
        if report["status"] == "VALIDATED":
            simulated += tuple(
                ChaosAppearance(day.toordinal(), day, "planned", track) for track in tracks
            )
        elif not (
            report["status"] == "ALREADY_JOURNALED"
            and not simulated
            and _forecast_verified_count(options, settings, day)
        ):
            return day, reports, simulated
    return None, reports, simulated


def artist_gaps(report):
    gaps = {}
    for row in report.get("primary_artist_shortfalls", ()):
        categories = row["categories"]
        gap = row["artists_needed"] - row["artists_available"]
        share = (gap + len(categories) - 1) // len(categories)
        for category in categories:
            gaps[category] = max(gaps.get(category, 0), share)
    return gaps


def prepare_refresh(options, settings, day, simulated, projection, gaps):
    curation = read_curation(options.curation)
    with HistoryStore(settings.data_dir / "history.sqlite3", settings, read_only=True) as store:
        store.initialize(allow_migration=False)
        if store.has_playlist_run(day):
            raise ChaosError("A daily run already exists for the candidate refill date.")
        cooldowns = CooldownIndex(
            chain(store.iter_chaos_appearances(), simulated),
            settings,
            target_date=day,
            policy=settings.cooldowns,
        )
        evidence = score_history(
            store, settings, as_of=day - timedelta(days=1), policy=settings.familiarity
        )
    entries = pool_entries(
        evidence.tracks,
        curation,
        depth=options.depth,
        history_depth=options.history_depth,
        diversify_history=options.diversify_history,
        cooldowns=cooldowns,
        reserve_cache=projection,
        reserve_cooldowns=cooldowns,
        is_discovery_track_blocked=partial(
            is_known_blocked_discovery, cooldowns=cooldowns, cache=projection
        ),
    )
    # Allocate early checks proportionally across the first day's gaps.
    considered = Counter()
    ranked = []
    for order, entry in enumerate(entries):
        category = entry.category
        if category not in gaps or projection.read(entry.track_id) is not None:
            continue
        considered[category] += 1
        ranked.append((considered[category] / gaps[category], order, entry))
    missing = tuple(entry for _, _, entry in sorted(ranked))
    return missing, curation, cooldowns


def refill(curation_path, request_budget, *, batch_size=10, config=None):
    settings = load_settings(config_file=config)
    options = parser().parse_args(["playlist-reserve-audit", "--curation", str(curation_path)])
    start = playlist_date() + timedelta(days=1)
    day, reports, simulated = find_gap(options, settings, start)
    batches = []
    result = {
        "mode": MODE,
        "catalog_http_attempts": 0,
        "catalog_request_budget": request_budget,
        "batches": batches,
        "playlist_created": False,
    }
    if day is None:
        return result | {"status": "WEEK_PROJECTED", "first_blocked_date": None}
    original_day = day
    result["target_date"] = day.isoformat()
    metrics = (
        "eligible_primary_artist_counts",
        "primary_artist_shortfalls",
        "distinct_primary_artist_count",
        "minimum_artist_shortfall",
    )
    for key in metrics:
        if key in reports[day]:
            result[f"{key}_before"] = reports[day][key]
    auth = AuthManager(settings)
    generation = auth.authorization_generation()
    cache = CatalogCache(settings, generation)
    projection = CatalogProjection(cache)

    def confirm_authorization():
        if auth.authorization_generation() != generation:
            raise AuthError("Saved authorization changed during the refill.")

    # A single client counts retries and authorization retries against the same
    # invocation-wide ceiling. Each pass submits only new exact IDs.
    client = CatalogClient(settings, auth, request_budget=request_budget)
    checked = set()
    outcomes = {category: Counter() for category in CATEGORY_TARGETS}
    while day is not None:
        before = reports[day]
        gaps = artist_gaps(before)
        if before["status"] != "BLOCKED" or not gaps:
            result.update(status="NO_TARGETED_ARTIST_SHORTFALL", reason=before.get("stop_reason"))
            break
        if client.requests_sent >= request_budget:
            result["status"] = "REQUEST_BUDGET_REACHED"
            break
        missing, curation, cooldowns = prepare_refresh(
            options, settings, day, simulated, projection, gaps
        )
        entries = tuple(item for item in missing if item.track_id not in checked)[
            : min(batch_size, request_budget - client.requests_sent)
        ]
        if not entries:
            result.update(
                status="NO_UNCHECKED_CANDIDATES",
                unlabeled_primary_artist_counts=before.get("unlabeled_primary_artist_counts", {}),
            )
            break
        checked.update(item.track_id for item in entries)
        previous = client.requests_sent
        batch = {"target_date": day.isoformat(), "targeted_categories": list(gaps)}
        batches.append(batch)
        try:
            _, report = prepare_pool(
                entries,
                curation,
                cooldowns,
                cache,
                client=client,
                confirm_authorization=confirm_authorization,
                skip_recent_history_tracks=True,
                skip_recent_discovery_tracks=True,
            )
        except AuthError as error:
            result.update(status="AUTHORIZATION_STOPPED", reason=str(error))
            break
        except SpotifyAPIError as error:
            # Successful lookups earlier in this batch can still have filled a gap.
            # Recompute offline without retrying the failed request.
            day, reports, simulated = find_gap(options, settings, start)
            result.update(
                status="SPOTIFY_STOPPED", spotify_http_status=error.status, reason=str(error)
            )
            break
        finally:
            batch["catalog_http_attempts"] = client.requests_sent - previous
        for name, counts in report["category_status_counts"].items():
            outcomes[name].update(counts)
        if client.requests_sent == previous:
            result["status"] = "NO_UNCHECKED_CANDIDATES"
            break
        # Earlier mixes can change as the reserve grows. Recompute the full
        # simulation, including their cooldowns, before spending another request.
        day, reports, simulated = find_gap(options, settings, start)
    else:
        result["status"] = "WEEK_PROJECTED"

    result["catalog_http_attempts"] = client.requests_sent
    result["targeted_categories"] = [
        name
        for name in CATEGORY_TARGETS
        if any(name in batch["targeted_categories"] for batch in batches)
    ]
    result["batch_outcomes"] = {name: counts for name, counts in outcomes.items() if counts}
    result["first_blocked_date"] = day.isoformat() if day else None
    after = reports.get(original_day, {})
    for key in metrics:
        if key in after:
            result[f"{key}_after"] = after[key]
    if after:
        result["audit_status"] = "PROJECTED" if after["status"] == "VALIDATED" else after["status"]
    if day:
        result["next_primary_artist_shortfalls"] = reports[day].get("primary_artist_shortfalls", [])
        result["next_stop_reason"] = reports[day].get("stop_reason")
    return result


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument(
        "--curation",
        type=Path,
        default=Path("private/playlist-curation.public-index.toml"),
    )
    cli.add_argument(
        "--request-budget",
        type=int,
        choices=range(1, 101),
        metavar="1..100",
        default=DEFAULT_REQUEST_BUDGET,
        help="Cap Spotify catalog HTTP attempts across all batches (default 40)",
    )
    cli.add_argument(
        "--batch-size",
        type=int,
        choices=range(1, 101),
        metavar="1..100",
        default=10,
        help="Check the week again after this many candidates (default 10)",
    )
    cli.add_argument("--config", type=Path, help="Use the same TOML configuration as the scheduler")
    args = cli.parse_args()
    try:
        report = refill(
            args.curation, args.request_budget, batch_size=args.batch_size, config=args.config
        )
    except ChaosError as error:
        report = {
            "mode": MODE,
            "status": "BLOCKED",
            "reason": str(error),
        }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
