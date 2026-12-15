"""Forecast shortages and choose targeted catalog checks for the daily reserve."""

from argparse import Namespace
from collections import Counter
from collections.abc import Callable
from datetime import date, timedelta
from functools import partial
from itertools import chain

from .catalog_verification import CatalogCache, CatalogProjection
from .config import Settings
from .cooldowns import CooldownIndex
from .decision_models import ChaosAppearance, TrackIdentity
from .errors import ChaosError
from .familiarity import score_history
from .growth_store import effective_curation
from .history import HistoryStore
from .playlist_pool import Curation, PoolEntry, is_known_blocked_discovery, pool_entries


def find_gap(
    options: Namespace,
    settings: Settings,
    start: date,
    *,
    evaluate: Callable[
        [Namespace, Settings, date, tuple[ChaosAppearance, ...]],
        tuple[dict, tuple[TrackIdentity, ...]],
    ],
    verified_count: Callable[[Namespace, Settings, date], int],
    days: int = 7,
) -> tuple[date | None, dict[date, dict], tuple[ChaosAppearance, ...]]:
    """Return the first blocked date and the simulated appearances leading to it."""
    reports = {}
    simulated: tuple[ChaosAppearance, ...] = ()
    for offset in range(days):
        day = start + timedelta(days=offset)
        report, tracks = evaluate(options, settings, day, simulated)
        reports[day] = report
        if report["status"] == "VALIDATED":
            simulated += tuple(
                ChaosAppearance(day.toordinal(), day, "planned", track) for track in tracks
            )
        elif not (
            report["status"] == "ALREADY_JOURNALED"
            and not simulated
            and verified_count(options, settings, day)
        ):
            return day, reports, simulated
    return None, reports, simulated


def artist_gaps(report: dict) -> dict[str, int]:
    """Share deficits across affected categories without adding overlapping shortfalls."""
    gaps = {}
    for row in report.get("primary_artist_shortfalls", ()):
        categories = row["categories"]
        gap = row["artists_needed"] - row["artists_available"]
        share = (gap + len(categories) - 1) // len(categories)
        for category in categories:
            gaps[category] = max(gaps.get(category, 0), share)
    return gaps


def prepare_refresh(
    options: Namespace,
    settings: Settings,
    day: date,
    simulated: tuple[ChaosAppearance, ...],
    projection: CatalogCache | CatalogProjection,
    gaps: dict[str, int],
) -> tuple[tuple[PoolEntry, ...], Curation, CooldownIndex]:
    """Rank unchecked candidates using the same evidence cutoff as the forecast.

    A strict cache includes expired positives for refresh. A projection treats
    those as known and reserves the budget for newly uncovered artists.
    """
    as_of = day - timedelta(days=1)
    curation = effective_curation(settings, options.curation, as_of)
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
        evidence = score_history(store, settings, as_of=as_of, policy=settings.familiarity)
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
