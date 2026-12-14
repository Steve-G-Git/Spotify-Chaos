"""Verify one bounded batch of candidates for the first projected artist shortage."""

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
    _forecast_daily_runs,
    _forecast_has_verified_history,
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
    simulated = ()
    for offset in range(FORECAST_DAYS):
        day = start + timedelta(days=offset)
        report, tracks = _evaluate_daily_dry_run(options, settings, day, simulated)
        if report["status"] == "VALIDATED":
            simulated += tuple(
                ChaosAppearance(day.toordinal(), day, "planned", track) for track in tracks
            )
        elif not (
            report["status"] == "ALREADY_JOURNALED"
            and not simulated
            and _forecast_has_verified_history(options, settings, day)
        ):
            return day, report, simulated
    return None, None, simulated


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
    # Work through each category in its existing order, balancing the first
    # requests by the measured shortage. A category with no misses takes no slots.
    considered = Counter()
    ranked = []
    for order, entry in enumerate(entries):
        category = entry.category
        if category not in gaps or projection.read(entry.track_id) is not None:
            continue
        considered[category] += 1
        priority = considered[category] / gaps[category]
        ranked.append((priority, order, entry))
    missing = tuple(entry for _, _, entry in sorted(ranked))
    return missing, curation, cooldowns


def refill(curation_path, request_budget):
    settings = load_settings()
    options = parser().parse_args(["playlist-reserve-audit", "--curation", str(curation_path)])
    start = playlist_date() + timedelta(days=1)
    day, before, simulated = find_gap(options, settings, start)
    result = {
        "mode": MODE,
        "catalog_http_attempts": 0,
        "catalog_request_budget": request_budget,
    }
    if day is None:
        return result | {"status": "WEEK_PROJECTED"}
    result["target_date"] = day.isoformat()
    gaps = artist_gaps(before)
    if before["status"] != "BLOCKED" or not gaps:
        return result | {
            "status": "NO_TARGETED_ARTIST_SHORTFALL",
            "audit_status": before["status"],
            "reason": before.get("stop_reason"),
        }
    result.update(
        targeted_categories=[category for category in CATEGORY_TARGETS if category in gaps],
        eligible_primary_artist_counts_before=before.get("eligible_primary_artist_counts", {}),
        primary_artist_shortfalls_before=before.get("primary_artist_shortfalls", []),
    )

    auth = AuthManager(settings)
    generation = auth.authorization_generation()
    cache = CatalogCache(settings, generation)
    projection = CatalogProjection(cache)
    missing, curation, cooldowns = prepare_refresh(
        options, settings, day, simulated, projection, gaps
    )
    if not missing:
        return result | {
            "status": "NO_UNCHECKED_CANDIDATES",
            "unlabeled_primary_artist_counts": before.get("unlabeled_primary_artist_counts", {}),
        }

    def confirm_authorization():
        if auth.authorization_generation() != generation:
            raise AuthError("Saved authorization changed during the refill.")

    client = CatalogClient(settings, auth, request_budget=request_budget)
    report = {}
    try:
        _, report = prepare_pool(
            missing,
            curation,
            cooldowns,
            cache,
            client=client,
            confirm_authorization=confirm_authorization,
            refresh_categories=frozenset(gaps),
            skip_recent_history_tracks=True,
            skip_recent_discovery_tracks=True,
        )
    except AuthError as error:
        return result | {
            "status": "AUTHORIZATION_STOPPED",
            "catalog_http_attempts": client.requests_sent,
            "reason": str(error),
        }
    except SpotifyAPIError as error:
        result.update(
            status="SPOTIFY_STOPPED",
            spotify_http_status=error.status,
            reason=str(error),
        )
    else:
        result["status"] = "BATCH_FINISHED"
    result["catalog_http_attempts"] = client.requests_sent
    if report:
        result["batch_outcomes"] = {
            category: report["category_status_counts"][category]
            for category in result["targeted_categories"]
        }
    reports, first_blocked = _forecast_daily_runs(options, settings, start, skip_verified=True)
    after = next((item for item in reports if item["target_date"] == day.isoformat()), {})
    result["first_blocked_date"] = first_blocked
    result["eligible_primary_artist_counts_after"] = after.get("eligible_primary_artist_counts", {})
    if after:
        result["audit_status"] = "PROJECTED" if after["status"] == "VALIDATED" else after["status"]
    if first_blocked is not None:
        result["next_primary_artist_shortfalls"] = reports[-1].get("primary_artist_shortfalls", [])
        result["next_stop_reason"] = reports[-1].get("stop_reason")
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
        help="Cap Spotify catalog HTTP attempts for this batch (default 40)",
    )
    args = cli.parse_args()
    try:
        report = refill(args.curation, args.request_budget)
    except ChaosError as error:
        report = {
            "mode": MODE,
            "status": "BLOCKED",
            "reason": str(error),
        }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
