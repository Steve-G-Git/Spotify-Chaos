"""Local history, read-only catalog access, and a manual playlist test."""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
from dataclasses import asdict, replace
from datetime import date, timedelta
from functools import partial
from itertools import chain
from pathlib import Path

import requests

from . import __version__
from .auth import AuthError, AuthManager
from .catalog import CatalogClient, SpotifyAPIError
from .catalog_verification import (
    CatalogCache,
    CatalogProjection,
    rank_candidates,
    verify_candidates,
)
from .clock import denver_now, playlist_date, playlist_name
from .config import MISSING_SPOTIFY_CLIENT_ID, Settings, load_settings
from .cooldowns import CooldownIndex
from .decision_models import ChaosAppearance, TrackIdentity
from .errors import ChaosError
from .familiarity import score_history
from .growth import grow
from .growth_store import effective_curation
from .history import UNREADABLE_HISTORY_DATABASE, HistoryStore, backup_history_database
from .history_assessment import assess_history
from .history_import import discover_history_files, parse_history_file
from .history_models import HistoryError
from .history_profile import build_history_profile
from .logging_config import configure_logging
from .playlist_daily import daily_run_key, publish_daily_plan
from .playlist_http import PlaylistHTTP, publish_spotify_plan, recover_spotify_plan
from .playlist_plan import (
    CATEGORY_TARGETS,
    MAX_PLAYLIST_SIZE,
    PLAYLIST_SIZE,
    PlanError,
    demo_pool,
    select_plan,
    validate_plan,
)
from .playlist_pool import (
    MAX_HISTORY_DEPTH,
    UNEXPECTED_CURATION_TABLES,
    UNREADABLE_CURATION_TOML,
    is_known_blocked_discovery,
    pool_entries,
    prepare_pool,
)
from .playlist_schedule import MAX_RESERVE_HEADROOM, run_scheduled_playlist, scheduled_publish_at
from .publication_journal import PublicationJournal, daily_publish_lock
from .recent import recent_auth, sync_recent

_PLAYLIST_ACCOUNT_SCOPES = (
    "user-library-modify",
    "user-library-read",
    "user-read-private",
)
_TEST_SCOPES = ("playlist-modify-private", "playlist-read-private", *_PLAYLIST_ACCOUNT_SCOPES)
_PUBLIC_SCOPES = ("playlist-modify-public", *_PLAYLIST_ACCOUNT_SCOPES)
_TEST_RUN_KEY = "first-live-test"
_TEST_NAME = "Spotify Chaos 2.0 Live Test"
_SCHEDULED_SETUP_DIAGNOSTICS = (
    MISSING_SPOTIFY_CLIENT_ID,
    UNREADABLE_CURATION_TOML,
    UNEXPECTED_CURATION_TABLES,
    UNREADABLE_HISTORY_DATABASE,
)
_MAX_POOL_OFFSET = (
    MAX_HISTORY_DEPTH * (CATEGORY_TARGETS["favorites"] + CATEGORY_TARGETS["rediscoveries"])
    + 3 * (CATEGORY_TARGETS["adjacent_discoveries"] + CATEGORY_TARGETS["wildcards"])
    - 1
)


def _calendar_date(value: str) -> date:
    try:
        parsed = date.fromisoformat(value)
        if parsed.isoformat() != value:
            raise ValueError
        return parsed
    except ValueError:
        raise argparse.ArgumentTypeError("Use a calendar date in YYYY-MM-DD format.") from None


def _bounded_integer(minimum: int, maximum: int):
    def parse(value: str) -> int:
        try:
            result = int(value)
        except ValueError:
            raise argparse.ArgumentTypeError(
                f"Choose an integer from {minimum} through {maximum}."
            ) from None
        if not minimum <= result <= maximum:
            raise argparse.ArgumentTypeError(f"Choose an integer from {minimum} through {maximum}.")
        return result

    return parse


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(
        description="Spotify Chaos 2.0: local history and Spotify playlist tools"
    )
    result.add_argument("--version", action="version", version=__version__)
    result.add_argument("--env-file", type=Path, help="Explicit local .env path")
    result.add_argument("--config", type=Path, help="Optional TOML configuration")
    commands = result.add_subparsers(dest="command", required=True)
    commands.add_parser("check", help="Offline configuration and Mountain Time check")
    commands.add_parser("playlist-dry-run", help="Select and validate a synthetic playlist offline")
    pool = commands.add_parser("playlist-pool", help="Prepare real candidates and validate offline")
    pool.add_argument("--curation", type=Path, help="Private TOML file with genre labels and seeds")
    pool.add_argument("--database", type=Path, help="Override the local history database")
    pool.add_argument("--as-of", type=_calendar_date, help="Evidence cutoff date (Denver)")
    pool.add_argument("--target-date", type=_calendar_date, help="Cooldown target date")
    pool.add_argument(
        "--depth", type=_bounded_integer(1, 3), default=2, help="Candidates per target slot"
    )
    pool.add_argument("--request-budget", type=_bounded_integer(0, 100), default=0)
    pool.add_argument(
        "--refresh-category",
        action="append",
        choices=tuple(CATEGORY_TARGETS),
        help="Limit new catalog requests to this category. May be repeated.",
    )
    pool.add_argument(
        "--verify-offset",
        type=_bounded_integer(0, _MAX_POOL_OFFSET),
        default=0,
        help="Skip earlier cache misses when sending catalog requests",
    )
    pool.add_argument("--select", action="store_true", help="Select and validate from cache only")
    pool.add_argument(
        "--details", action="store_true", help="Include private names and IDs for local curation"
    )
    pool.add_argument("--stop-when-plan-ready", action="store_true", help=argparse.SUPPRESS)
    daily = commands.add_parser(
        "playlist-daily-dry-run",
        help="Validate Denver daily playlists from the current local cache",
    )
    daily.add_argument("--curation", type=Path, required=True)
    daily.add_argument("--target-date", type=_calendar_date, help="Defaults to today in Denver")
    daily.add_argument("--database", type=Path, help="Override the local history database")
    daily.add_argument("--depth", type=_bounded_integer(1, 3), default=2)
    daily.add_argument(
        "--days",
        type=_bounded_integer(1, 7),
        default=1,
        help="Forecast 1 to 7 consecutive Denver dates using the current local cache",
    )
    for stage in (pool, daily):
        stage.add_argument("--fresh-through-morning", action="store_true", help=argparse.SUPPRESS)
    daily.add_argument(
        "--reserve-headroom-check",
        type=_bounded_integer(0, MAX_RESERVE_HEADROOM),
        default=0,
        help=argparse.SUPPRESS,
    )
    audit = commands.add_parser(
        "playlist-reserve-audit",
        help="Check how many daily mixes the previously verified catalog can support",
    )
    audit.add_argument("--curation", type=Path, required=True)
    audit.add_argument("--database", type=Path, help="Override the local history database")
    audit.add_argument("--target-date", type=_calendar_date, help="Defaults to tomorrow in Denver")
    audit.add_argument("--days", type=_bounded_integer(1, 30), default=7)
    audit.set_defaults(
        depth=3,
        history_depth=MAX_HISTORY_DEPTH,
        diversify_history=True,
        skip_blocked_discovery_tracks=True,
        prioritize_history_by_cooldown=True,
        use_catalog_reserve=True,
        request_budget=0,
        details=False,
        verify_offset=0,
    )
    publish = commands.add_parser(
        "playlist-daily-publish", help="Manually publish or recover one Denver day's playlist"
    )
    publish.add_argument("--target-date", type=_calendar_date, required=True)
    publish.add_argument("--curation", type=Path, help="Required for a new daily playlist")
    publish.add_argument(
        "--public", action="store_true", help="Publish a new playlist on your Spotify profile"
    )
    publish.add_argument(
        "--resume-upload",
        action="store_true",
        help="Finish a journaled empty playlist after checking its profile visibility",
    )
    publish.add_argument("--depth", type=_bounded_integer(1, 3), default=2)
    for pool_command in (pool, daily, publish):
        pool_command.add_argument(
            "--history-depth",
            type=_bounded_integer(1, MAX_HISTORY_DEPTH),
            help="Candidates per favorite or rediscovery slot (defaults to --depth)",
        )
        pool_command.add_argument(
            "--diversify-history",
            action="store_true",
            help="Consider one track per imported artist before repeats in each history category",
        )
        pool_command.add_argument(
            "--skip-blocked-discovery-tracks",
            action="store_true",
            help="Skip known blocked discovery tracks before applying the candidate limit",
        )
        pool_command.add_argument(
            "--prioritize-history-by-cooldown",
            action="store_true",
            help="Rank history tracks with likely clear cooldowns before the candidate limit",
        )
        pool_command.add_argument(
            "--use-catalog-reserve",
            action="store_true",
            help="Look across local history and discovery seeds for fresh verified alternatives",
        )
    daily.set_defaults(request_budget=0, details=False, verify_offset=0)
    publish.set_defaults(database=None, request_budget=0, details=False, verify_offset=0)
    scheduled = commands.add_parser(
        "playlist-scheduled-run", help="Run or preview one unattended public daily mix"
    )
    scheduled.add_argument("--curation", type=Path, required=True)
    scheduled.add_argument(
        "--preview",
        action="store_true",
        help="Prepare and validate without Spotify playlist writes",
    )
    scheduled.add_argument("--target-date", type=_calendar_date, help="Optional date for a preview")
    scheduled.add_argument(
        "--request-budget",
        type=_bounded_integer(0, 100),
        default=40,
        help="Maximum catalog attempts per batch (default 40) for up to seven batches",
    )
    scheduled.add_argument(
        "--total-request-budget",
        type=_bounded_integer(0, 700),
        help="Optional ceiling on catalog attempts across all batches",
    )
    scheduled.add_argument(
        "--reserve-headroom",
        type=_bounded_integer(0, MAX_RESERVE_HEADROOM),
        default=0,
        help="Extra distinct eligible primary artists to warm per category in preview mode",
    )
    auth = commands.add_parser("auth", help="Authorize read-only catalog access using PKCE")
    auth.add_argument("--no-browser", action="store_true", help="Open the displayed URL yourself")
    auth.add_argument(
        "--timeout", type=int, default=180, help="Callback timeout in seconds (10..600)"
    )
    recent = commands.add_parser(
        "recent-auth", help="Authorize read-only recent playback separately"
    )
    recent.add_argument("--no-browser", action="store_true")
    recent.add_argument("--timeout", type=_bounded_integer(10, 600), default=180)
    commands.add_parser("history-sync", help="Collect recent playback without changing familiarity")
    growth = commands.add_parser(
        "playlist-grow",
        help="Collect recent playback and expand the local reserve without publishing",
    )
    growth.add_argument("--curation", type=Path, required=True)
    growth.add_argument(
        "--request-budget",
        type=_bounded_integer(0, 100),
        default=10,
        help="Catalog attempts including search (0 for offline forecast only). Sync uses up to 5 additional reads.",
    )
    growth.add_argument(
        "--skip-sync", action="store_true", help="Use existing local listening data"
    )
    test_auth = commands.add_parser(
        "playlist-test-auth", help="Authorize playlist publication separately from catalog access"
    )
    test_auth.add_argument(
        "--public", action="store_true", help="Authorize public daily publication"
    )
    test_auth.add_argument("--no-browser", action="store_true")
    test_auth.add_argument("--timeout", type=int, default=180)
    live = commands.add_parser(
        "playlist-live-test", help="Create or verify the one private test playlist"
    )
    live.add_argument("--curation", type=Path)
    live.add_argument("--database", type=Path)
    live.add_argument("--as-of", type=_calendar_date)
    live.add_argument("--target-date", type=_calendar_date)
    live.add_argument("--depth", type=_bounded_integer(1, 3), default=2)
    live.set_defaults(request_budget=0, details=False, verify_offset=0)
    catalog = commands.add_parser(
        "catalog-check", help="Read-only Spotify catalog capability probe"
    )
    catalog.add_argument("--query", default="artist:TOOL", help="Spotify catalog search query")
    catalog.add_argument("--limit", type=int, choices=range(1, 101), default=5, metavar="1..100")
    verify = commands.add_parser(
        "catalog-verify", help="Verify a bounded ranked history pool with read-only Spotify GETs"
    )
    verify.add_argument("--database", type=Path, help="Override the local history database")
    verify.add_argument("--as-of", type=_calendar_date, help="Evidence cutoff date (Denver)")
    verify.add_argument("--target-date", type=_calendar_date, help="Cooldown target date")
    verify.add_argument("--limit", type=_bounded_integer(1, 100), default=10)
    verify.add_argument("--offset", type=_bounded_integer(0, 900), default=0)
    verify.add_argument("--request-budget", type=_bounded_integer(1, 100), default=10)
    for name, help_text in (
        ("history-init", "Create or migrate the local SQLite history database; no Spotify access"),
        ("history-status", "Show local history counts without displaying listening records"),
        ("history-import", "Atomically import Spotify history JSON files; no Spotify access"),
        ("history-profile", "Summarize listening evidence from an existing database; read-only"),
        ("history-assess", "Explain familiarity scores and Chaos cooldowns; read-only"),
        ("history-backup", "Create a consistent local SQLite backup without overwriting files"),
    ):
        history = commands.add_parser(name, help=help_text)
        history.add_argument(
            "--database", type=Path, help="Override the default CHAOS_DATA_DIR/history.sqlite3"
        )
        if name == "history-import":
            history.add_argument("paths", type=Path, nargs="+", help="JSON files or export folders")
        elif name == "history-backup":
            history.add_argument("destination", type=Path, help="New private SQLite backup path")
        elif name in {"history-profile", "history-assess"}:
            history.add_argument(
                "--as-of",
                type=_calendar_date,
                help="Include evidence through this Denver date (YYYY-MM-DD; default: today)",
            )
            history.add_argument(
                "--recent-days",
                type=_bounded_integer(1, 36500),
                default=None,
                help="Recent Denver calendar days (1..36500; configured default: 90)",
            )
            history.add_argument(
                "--min-listen-seconds",
                type=_bounded_integer(1, 86400),
                default=None,
                help="Minimum qualifying listening seconds (1..86400; configured default: 30)",
            )
            history.add_argument(
                "--details",
                action="store_true",
                help="Include private artist/track names and identities; keep this output local",
            )
            history.add_argument(
                "--limit",
                type=_bounded_integer(1, 100),
                default=10,
                help="Maximum rows in each detailed ranking (1..100; default: 10)",
            )
            if name == "history-assess":
                history.add_argument(
                    "--target-date",
                    type=_calendar_date,
                    help="Cooldown target date after as-of (default: the following Denver date)",
                )
                for flag, maximum, help_text in (
                    ("--min-plays", 100000, "Minimum qualifying plays for familiar evidence"),
                    ("--min-days", 36500, "Minimum distinct qualifying Denver dates"),
                    (
                        "--min-recent-plays",
                        100000,
                        "Minimum recent plays for recent familiar evidence",
                    ),
                ):
                    history.add_argument(flag, type=_bounded_integer(1, maximum), help=help_text)
                history.add_argument(
                    "--artist-days",
                    type=_bounded_integer(0, 36500),
                    help="Artist Chaos cooldown in Denver dates (configured default: 4)",
                )
                history.add_argument(
                    "--track-days",
                    type=_bounded_integer(0, 36500),
                    help="Track Chaos cooldown in Denver dates (configured default: 7)",
                )
    return result


def _run_history(args: argparse.Namespace, settings: Settings) -> int:
    database = args.database if args.database is not None else settings.data_dir / "history.sqlite3"
    if args.command == "history-backup":
        result = {
            "mode": "HISTORY_BACKUP",
            **backup_history_database(database, args.destination, settings),
        }
        result.update(spotify_access="NOT_CONTACTED", playlist_created=False)
        print(json.dumps(result, indent=2))
        return 0
    read_only = args.command in {"history-status", "history-profile", "history-assess"}
    if read_only and not database.is_file():
        raise HistoryError("History database does not exist. Run history-init or history-import.")
    paths = discover_history_files(args.paths) if args.command == "history-import" else ()
    with HistoryStore(database, settings, read_only=read_only) as store:
        store.initialize(allow_migration=args.command != "history-import")
        if args.command == "history-import":
            # Parse lazily INSIDE the transaction: a later invalid file rolls back
            # earlier files, without retaining every parsed export in memory.
            report = store.import_history(parse_history_file(path, settings) for path in paths)
            result = {"mode": "LOCAL_HISTORY_IMPORT", **asdict(report), "database": store.stats()}
        elif args.command == "history-profile":
            result = {
                "mode": "HISTORY_PROFILE",
                **build_history_profile(
                    store,
                    settings,
                    as_of=args.as_of if args.as_of is not None else playlist_date(),
                    recent_days=(
                        args.recent_days
                        if args.recent_days is not None
                        else settings.familiarity.recent_days
                    ),
                    min_listen_seconds=(
                        args.min_listen_seconds
                        if args.min_listen_seconds is not None
                        else settings.familiarity.min_listen_seconds
                    ),
                    details=args.details,
                    limit=args.limit,
                ),
            }
        elif args.command == "history-assess":
            as_of = args.as_of if args.as_of is not None else playlist_date()
            try:
                target = (
                    args.target_date if args.target_date is not None else as_of + timedelta(days=1)
                )
            except OverflowError:
                raise HistoryError(
                    "Assessment target date exceeds the supported calendar range."
                ) from None
            familiarity_overrides = {
                name: value
                for name, value in (
                    ("recent_days", args.recent_days),
                    ("min_listen_seconds", args.min_listen_seconds),
                    ("min_qualifying_plays", args.min_plays),
                    ("min_qualifying_days", args.min_days),
                    ("min_recent_plays", args.min_recent_plays),
                )
                if value is not None
            }
            cooldown_overrides = {
                name: value
                for name, value in (
                    ("artist_days", args.artist_days),
                    ("track_days", args.track_days),
                )
                if value is not None
            }
            result = {
                "mode": "HISTORY_ASSESS",
                **assess_history(
                    store,
                    settings,
                    as_of=as_of,
                    target_date=target,
                    familiarity=replace(settings.familiarity, **familiarity_overrides),
                    cooldowns=replace(settings.cooldowns, **cooldown_overrides),
                    details=args.details,
                    limit=args.limit,
                ),
            }
        else:
            result = {"mode": args.command.upper().replace("-", "_"), **store.stats()}
    result.update(spotify_access="NOT_CONTACTED", playlist_created=False)
    print(json.dumps(result, indent=2))
    return 0


def _run_catalog_verification(
    args: argparse.Namespace, settings: Settings, auth: AuthManager
) -> int:
    as_of = args.as_of if args.as_of is not None else playlist_date()
    try:
        target = args.target_date if args.target_date is not None else as_of + timedelta(days=1)
    except OverflowError:
        raise HistoryError("Catalog verification target date exceeds the calendar range.") from None
    if target <= as_of:
        raise HistoryError("Catalog verification target-date must be after as-of.")
    database = args.database if args.database is not None else settings.data_dir / "history.sqlite3"
    with HistoryStore(database, settings, read_only=True) as store:
        store.initialize(allow_migration=False)
        evidence = score_history(store, settings, as_of=as_of, policy=settings.familiarity)
        candidates = rank_candidates(evidence.tracks, limit=args.limit, offset=args.offset)
        appearances = tuple(store.iter_chaos_appearances())

    generation = auth.authorization_generation()

    def confirm_authorization() -> None:
        if auth.authorization_generation() != generation:
            raise AuthError(
                "Saved authorization changed during catalog verification. Rerun the check."
            )

    result = verify_candidates(
        candidates,
        appearances,
        settings,
        CatalogClient(settings, auth, request_budget=args.request_budget),
        CatalogCache(settings, generation),
        target_date=target,
        confirm_authorization=confirm_authorization,
    )
    print(
        json.dumps(
            {
                "mode": "READ_ONLY_CATALOG_VERIFICATION",
                "as_of": as_of.isoformat(),
                "target_date": target.isoformat(),
                "offset": args.offset,
                "limit": args.limit,
                "playlist_created": False,
                **result,
            },
            indent=2,
        )
    )
    return 0 if result["status"] == "COMPLETE" else 2


def _prepare_playlist_pool(
    args: argparse.Namespace,
    settings: Settings,
    auth: AuthManager,
    *,
    simulated_appearances: tuple[ChaosAppearance, ...] = (),
    check_existing_history: bool = False,
):
    as_of = args.as_of if args.as_of is not None else playlist_date()
    try:
        target = args.target_date if args.target_date is not None else as_of + timedelta(days=1)
    except OverflowError:
        raise PlanError("The target date exceeds the calendar range.") from None
    if target <= as_of:
        raise PlanError("The target date must be after the evidence cutoff date.")
    curation = effective_curation(settings, args.curation, as_of)
    audit = args.command == "playlist-reserve-audit"
    fresh_through = (
        scheduled_publish_at(target).timestamp()
        if audit or getattr(args, "fresh_through_morning", False)
        else None
    )

    database = args.database if args.database is not None else settings.data_dir / "history.sqlite3"
    diversify_history = getattr(args, "diversify_history", False)
    history_depth = getattr(args, "history_depth", None)
    refresh_categories = getattr(args, "refresh_category", None)
    skip_blocked_discoveries = getattr(args, "skip_blocked_discovery_tracks", False)
    prioritize_history = getattr(args, "prioritize_history_by_cooldown", False)
    use_catalog_reserve = getattr(args, "use_catalog_reserve", False)
    reserve_headroom = getattr(args, "reserve_headroom_check", 0)
    with HistoryStore(database, settings, read_only=True) as store:
        store.initialize(allow_migration=False)
        if check_existing_history and store.has_playlist_run(target):
            raise PlanError("A real daily run already exists for this date.")
        evidence = score_history(store, settings, as_of=as_of, policy=settings.familiarity)
        cooldowns = CooldownIndex(
            chain(store.iter_chaos_appearances(), simulated_appearances),
            settings,
            target_date=target,
            policy=settings.cooldowns,
        )

    generation = auth.authorization_generation()
    strict_cache = CatalogCache(settings, generation, fresh_through=fresh_through)
    cache = CatalogProjection(strict_cache) if audit else strict_cache
    entries = pool_entries(
        evidence.tracks,
        curation,
        depth=args.depth,
        history_depth=history_depth,
        diversify_history=diversify_history,
        cooldowns=cooldowns if prioritize_history else None,
        reserve_cache=cache if use_catalog_reserve else None,
        reserve_cooldowns=cooldowns if use_catalog_reserve else None,
        is_discovery_track_blocked=(
            partial(is_known_blocked_discovery, cooldowns=cooldowns, cache=cache)
            if skip_blocked_discoveries
            else None
        ),
    )

    def confirm_authorization() -> None:
        if auth.authorization_generation() != generation:
            raise AuthError("Saved authorization changed during pool preparation. Rerun the check.")

    client = (
        CatalogClient(settings, auth, request_budget=args.request_budget)
        if args.request_budget
        else None
    )
    candidates, report = prepare_pool(
        entries,
        curation,
        cooldowns,
        cache,
        client=client,
        confirm_authorization=confirm_authorization,
        details=args.details,
        verify_offset=args.verify_offset,
        prioritize_provisional=use_catalog_reserve,
        stop_when_plan_ready=getattr(args, "stop_when_plan_ready", False),
        reserve_targets=(
            {category: target + reserve_headroom for category, target in CATEGORY_TARGETS.items()}
            if reserve_headroom
            else None
        ),
        skip_recent_history_tracks=history_depth is not None,
        skip_recent_discovery_tracks=skip_blocked_discoveries,
        refresh_categories=frozenset(refresh_categories) if refresh_categories else None,
    )
    if audit:
        report["tracks_requiring_rechecks"] = {
            track_id
            for candidate in candidates
            if (track_id := candidate.identity.spotify_track_id) is not None
            and cache.recheck_required(track_id)
        }
    report.update(
        mode="PLAYLIST_POOL",
        status="INVENTORY",
        as_of=as_of.isoformat(),
        target_date=target.isoformat(),
        depth=args.depth,
        category_targets=dict(CATEGORY_TARGETS),
        playlist_created=False,
    )
    if diversify_history:
        report["diversify_history"] = True
    if history_depth is not None:
        report["history_depth"] = history_depth
    if prioritize_history:
        report["prioritize_history_by_cooldown"] = True
    if use_catalog_reserve:
        report["catalog_reserve"] = True
    if refresh_categories:
        report["refresh_categories"] = [
            name for name in CATEGORY_TARGETS if name in refresh_categories
        ]
    return candidates, cooldowns, report


def _run_playlist_pool(args: argparse.Namespace, settings: Settings, auth: AuthManager) -> int:
    if args.select and args.request_budget:
        raise PlanError("Selection requires a zero request budget.")
    candidates, cooldowns, report = _prepare_playlist_pool(args, settings, auth)
    if args.select:
        try:
            plan = select_plan(candidates, cooldowns)
            report.update(
                status="VALIDATED",
                track_count=len(plan),
                category_counts=validate_plan(plan, candidates, cooldowns),
            )
            if args.details:
                report["private_ordered_track_ids"] = plan
        except PlanError as error:
            report.update(status="BLOCKED", stop_reason=str(error))
    print(json.dumps(report, indent=2))
    return 2 if report["status"] == "BLOCKED" else 0


def _playlist_test_auth(settings: Settings, *, public: bool = False) -> AuthManager:
    private_token_path = settings.data_dir / "playlist-test-token.json"
    token_path = settings.data_dir / "playlist-public-token.json" if public else private_token_path
    if token_path.resolve() == settings.token_path.resolve():
        raise AuthError(
            "The playlist test token path must be separate from the catalog token path."
        )
    if public and token_path.resolve() == private_token_path.resolve():
        raise AuthError("Public publication uses a separate token from private publication.")
    return AuthManager(
        replace(settings, token_path=token_path), scopes=_PUBLIC_SCOPES if public else _TEST_SCOPES
    )


def _run_live_test(args: argparse.Namespace, settings: Settings) -> int:
    journal = PublicationJournal(settings.data_dir / "playlist-test-publication.sqlite3")
    live_auth = _playlist_test_auth(settings)
    recovered = journal.load(_TEST_RUN_KEY) is not None
    if recovered:
        result = recover_spotify_plan(auth=live_auth, journal=journal, run_key=_TEST_RUN_KEY)
    else:
        if args.curation is None or args.as_of is None or args.target_date is None:
            raise PlanError("The first live test requires --curation, --as-of, and --target-date.")
        candidates, cooldowns, _ = _prepare_playlist_pool(args, settings, AuthManager(settings))
        ordered_ids = select_plan(candidates, cooldowns)
        result = publish_spotify_plan(
            ordered_ids,
            candidates,
            cooldowns,
            _TEST_NAME,
            auth=live_auth,
            journal=journal,
            run_key=_TEST_RUN_KEY,
        )
    print(
        json.dumps(
            {"mode": "PLAYLIST_LIVE_TEST", "recovery_only": recovered, **asdict(result)}, indent=2
        )
    )
    return 0 if result.status == "VERIFIED" else 2


def _run_daily_publish(args: argparse.Namespace, settings: Settings, today: date) -> int:
    target = args.target_date
    run_key = daily_run_key(target)
    journal = PublicationJournal(settings.data_dir / "daily-publication.sqlite3")
    saved = journal.load(run_key)
    recovered = saved is not None
    if saved is not None and args.public and not saved.profile_public:
        raise PlanError("The daily playlist already has a hidden profile setting in the journal.")
    profile_public = saved.profile_public if saved is not None else args.public
    if args.resume_upload and not recovered:
        raise PlanError("Resuming an upload requires an existing daily journal entry.")
    if not recovered:
        if target != today:
            raise PlanError("A new daily playlist requires today's date in America/Denver.")
        if args.curation is None:
            raise PlanError("A new daily playlist requires --curation.")

    with HistoryStore(
        settings.data_dir / "history.sqlite3", settings, require_existing=True
    ) as store:
        store.initialize(allow_migration=False)
        candidates = ()
        if not recovered:
            args.as_of = target - timedelta(days=1)
            candidates, _, _ = _prepare_playlist_pool(
                args, settings, AuthManager(settings), check_existing_history=True
            )
            if target != playlist_date():
                raise PlanError("The Denver date changed during preparation. Run a fresh dry run.")
        auth = _playlist_test_auth(settings, public=profile_public)
        with requests.Session() as session:
            publication = publish_daily_plan(
                target,
                candidates,
                store,
                journal,
                PlaylistHTTP(auth, session=session, profile_public=profile_public),
                resume_upload=args.resume_upload,
                profile_public=profile_public,
            )
    print(
        json.dumps(
            {
                "mode": "PLAYLIST_DAILY_PUBLISH",
                "target_date": target.isoformat(),
                "run_key": run_key,
                "recovery_only": recovered and not args.resume_upload,
                **({"resume_upload": True} if args.resume_upload else {}),
                **({"expected_profile_public": True} if profile_public else {}),
                **asdict(publication),
            },
            indent=2,
        )
    )
    return 0 if publication.status == "VERIFIED" else 2


def _evaluate_daily_dry_run(
    args: argparse.Namespace,
    settings: Settings,
    target: date,
    simulated_appearances: tuple[ChaosAppearance, ...] | None = None,
) -> tuple[dict, tuple[TrackIdentity, ...]]:
    try:
        as_of = target - timedelta(days=1)
    except OverflowError:
        raise PlanError("The target date needs a preceding calendar date.") from None

    run_key = daily_run_key(target)
    result = {
        "mode": "PLAYLIST_DAILY_DRY_RUN",
        "run_key": run_key,
        "timezone": "America/Denver",
        "as_of": as_of.isoformat(),
        "target_date": target.isoformat(),
        "playlist_name": playlist_name(target),
        "category_targets": dict(CATEGORY_TARGETS),
        "spotify_access": "NOT_CONTACTED",
        "catalog_http_attempts": 0,
        "playlist_created": False,
    }
    journal = PublicationJournal(settings.data_dir / "daily-publication.sqlite3")
    if args.diversify_history:
        result["diversify_history"] = True
    if args.history_depth is not None:
        result["history_depth"] = args.history_depth
    if getattr(args, "use_catalog_reserve", False):
        result["catalog_reserve"] = True
    tracks: tuple[TrackIdentity, ...] = ()
    if simulated_appearances is not None:
        result["simulated_appearances"] = len(simulated_appearances)
    if journal.load(run_key) is not None:
        result["status"] = "ALREADY_JOURNALED"
    else:
        args = argparse.Namespace(**(vars(args) | {"as_of": as_of, "target_date": target}))
        settings.validate_for_auth()
        auth = AuthManager(settings)
        if simulated_appearances is None:
            candidates, cooldowns, inventory = _prepare_playlist_pool(args, settings, auth)
        else:
            candidates, cooldowns, inventory = _prepare_playlist_pool(
                args,
                settings,
                auth,
                simulated_appearances=simulated_appearances,
                check_existing_history=True,
            )
        for name in ("eligible_counts", "category_status_counts", "cache_hits"):
            result[name] = inventory[name]
        for name in (
            "eligible_primary_artist_counts",
            "distinct_primary_artist_count",
            "minimum_artist_shortfall",
            "unlabeled_primary_artist_counts",
            "primary_artist_shortfalls",
            "reserve_primary_artist_shortfalls",
        ):
            if name in inventory:
                result[name] = inventory[name]
        try:
            plan = select_plan(candidates, cooldowns)
            counts = validate_plan(plan, candidates, cooldowns)
        except PlanError as error:
            result.update(status="BLOCKED", stop_reason=str(error))
        else:
            result.update(status="VALIDATED", track_count=len(plan), category_counts=counts)
            if args.command == "playlist-reserve-audit":
                result["track_rechecks_needed"] = sum(
                    track_id in inventory["tracks_requiring_rechecks"] for track_id in plan
                )
            if simulated_appearances is not None:
                by_track = {
                    candidate.identity.spotify_track_id: candidate.identity
                    for candidate in candidates
                }
                tracks = tuple(by_track[track_id] for track_id in plan)
    return result, tracks


def _forecast_verified_count(args: argparse.Namespace, settings: Settings, day: date) -> int:
    """Only skip an already journaled day when the entire saved order is accounted for."""
    journal = PublicationJournal(settings.data_dir / "daily-publication.sqlite3")
    saved = journal.load(daily_run_key(day))
    if saved is None or not PLAYLIST_SIZE <= len(saved.ordered_ids) <= MAX_PLAYLIST_SIZE:
        return 0
    database = args.database if args.database is not None else settings.data_dir / "history.sqlite3"
    with HistoryStore(database, settings, read_only=True) as store:
        store.initialize(allow_migration=False)
        appearances = [item for item in store.iter_chaos_appearances() if item.playlist_date == day]
    if (
        len(set(saved.ordered_ids)) == len(saved.ordered_ids)
        and tuple(item.track.spotify_track_id for item in appearances) == saved.ordered_ids
        and all(
            item.run_status == "verified"
            and item.track.catalog_verified
            and item.track.credits_verified
            for item in appearances
        )
    ):
        return len(appearances)
    return 0


def _run_daily_dry_run(args: argparse.Namespace, settings: Settings, today: date) -> int:
    target = args.target_date if args.target_date is not None else today
    if args.days == 1:
        result, _ = _evaluate_daily_dry_run(args, settings, target)
        print(json.dumps(result, indent=2))
        return 2 if result["status"] == "BLOCKED" else 0

    multi_day = args.days > 2
    reports, blocked_date = _forecast_daily_runs(args, settings, target, skip_verified=multi_day)
    result = {
        "mode": "MULTI_DAY_DRY_RUN" if multi_day else "TWO_DAY_DRY_RUN",
        "status": "VALIDATED" if blocked_date is None else "BLOCKED",
        "catalog_http_attempts": 0,
        "playlist_created": False,
        "days": reports,
    }
    if multi_day:
        result.update(
            cache_basis="CURRENT_FRESH_CACHE",
            requested_days=args.days,
            validated_days=sum(report["status"] == "VALIDATED" for report in reports),
            recorded_days=sum("recorded_appearances" in report for report in reports),
            first_blocked_date=blocked_date,
        )
    print(json.dumps(result, indent=2))
    return 2 if blocked_date is not None else 0


def _forecast_daily_runs(
    args: argparse.Namespace, settings: Settings, target: date, *, skip_verified: bool
) -> tuple[list[dict], str | None]:
    try:
        days = tuple(target + timedelta(days=offset) for offset in range(args.days))
    except OverflowError:
        message = (
            "The last forecast date exceeds the calendar range."
            if skip_verified
            else "The second date exceeds the calendar range."
        )
        raise PlanError(message) from None
    reports = []
    simulated: tuple[ChaosAppearance, ...] = ()
    blocked_date = None
    for day in days:
        try:
            report, tracks = _evaluate_daily_dry_run(args, settings, day, simulated)
        except ChaosError as error:
            report = {
                "target_date": day.isoformat(),
                "status": "BLOCKED",
                "stop_reason": str(error),
            }
        reports.append(report)
        if report["status"] == "VALIDATED":
            simulated += tuple(
                ChaosAppearance(day.toordinal(), day, "planned", track) for track in tracks
            )
            continue
        if skip_verified and not simulated and report["status"] == "ALREADY_JOURNALED":
            try:
                recorded = _forecast_verified_count(args, settings, day)
            except ChaosError as error:
                report["stop_reason"] = str(error)
            else:
                if recorded:
                    # Later forecasts already read these real appearances from history.
                    report["recorded_appearances"] = recorded
                    continue
                report["stop_reason"] = "The journaled date lacks matching verified history."
        blocked_date = day.isoformat()
        break
    return reports, blocked_date


def _run_reserve_audit(args: argparse.Namespace, settings: Settings, today: date) -> int:
    try:
        target = args.target_date if args.target_date is not None else today + timedelta(days=1)
    except OverflowError:
        raise PlanError("The reserve audit start date exceeds the calendar range.") from None
    reports, blocked_date = _forecast_daily_runs(args, settings, target, skip_verified=True)
    for report in reports:
        report["mode"] = "RESERVE_CAPACITY_AUDIT_DAY"
        if report["status"] == "VALIDATED":
            report["status"] = "PROJECTED"
    result = {
        "mode": "RESERVE_CAPACITY_AUDIT",
        "cooldowns": asdict(settings.cooldowns),
        "status": "PROJECTED" if blocked_date is None else "BLOCKED",
        "catalog_http_attempts": 0,
        "playlist_created": False,
        "cache_basis": "PREVIOUSLY_VERIFIED_PLAYABLE",
        "requested_days": args.days,
        "projected_days": sum(report["status"] == "PROJECTED" for report in reports),
        "recorded_days": sum("recorded_appearances" in report for report in reports),
        "first_blocked_date": blocked_date,
        "track_rechecks_needed": sum(report.get("track_rechecks_needed", 0) for report in reports),
        "days": reports,
    }
    print(json.dumps(result, indent=2))
    return 2 if blocked_date is not None else 0


def _import_inbox(settings: Settings) -> dict | None:
    """Opt in by placing extracted Spotify audio exports in the private inbox."""
    folder = settings.data_dir / "history-inbox"
    if not folder.is_dir():
        return None
    files = sorted(
        path
        for path in folder.iterdir()
        if not path.is_symlink()
        and path.is_file()
        and path.name.casefold().startswith(("streaming_history_audio", "streaminghistory_music"))
        and path.suffix.casefold() == ".json"
    )
    if not files:
        return None
    with HistoryStore(
        settings.data_dir / "history.sqlite3", settings, require_existing=True
    ) as store:
        store.initialize(allow_migration=False)
        report = store.import_history(parse_history_file(path, settings) for path in files)
    return asdict(report)


def _run_scheduled(args: argparse.Namespace, settings: Settings) -> int:
    started = denver_now()
    inbox = None
    if not args.preview and started >= scheduled_publish_at(playlist_date(started)):
        try:
            inbox = _import_inbox(settings)
        except (HistoryError, OSError):
            # A partial download must not invalidate the previous committed history.
            inbox = {"status": "IMPORT_FAILED", "events_added": 0}
    base_command = [sys.executable, "-m", "spotify_chaos"]
    if args.env_file is not None:
        base_command.extend(("--env-file", str(args.env_file)))
    if args.config is not None:
        base_command.extend(("--config", str(args.config)))

    def run_command(arguments: list[str]) -> tuple[int, dict[str, object]]:
        inventory = arguments[0] == "playlist-pool"
        try:
            child = subprocess.run(
                [*base_command, *arguments],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                check=False,
                timeout=300,
                encoding="utf-8",
                env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            )
            result = json.loads(child.stdout)
        except subprocess.TimeoutExpired:
            return 2, {
                "status": "FAILED",
                "failure_kind": "timeout",
                "diagnostic": "The Spotify Chaos subprocess exceeded five minutes.",
                "cache_may_have_changed": inventory,
            }
        except OSError:
            return 2, {
                "status": "FAILED",
                "failure_kind": "local_error",
                "diagnostic": "The Spotify Chaos subprocess could not start.",
            }
        except ValueError:
            result = None
        if not isinstance(result, dict):
            return 2, {
                "status": "FAILED",
                "failure_kind": "invalid_response",
                "diagnostic": "The Spotify Chaos subprocess returned no readable JSON report.",
                "cache_may_have_changed": inventory,
            }
        if child.returncode and "error" in result:
            kind = result.get("failure_kind")
            error = result["error"]
            if kind in ("authorization", "spotify_http", "spotify_transport"):
                result["diagnostic"] = error
                result["cache_may_have_changed"] = (
                    inventory
                    and kind != "authorization"
                    and result.get("spotify_http_status") not in (401, 403, 429)
                )
            else:
                # Only forward fixed local diagnostics that contain no paths or values.
                result.update(
                    failure_kind="local_error",
                    diagnostic=(
                        error
                        if error in _SCHEDULED_SETUP_DIAGNOSTICS
                        else "The Spotify Chaos subprocess could not complete a local check."
                    ),
                )
        return child.returncode, result

    code, report = run_scheduled_playlist(
        curation=args.curation,
        run_command=run_command,
        now=started,
        preview=args.preview,
        target_date=args.target_date,
        request_budget=args.request_budget,
        reserve_headroom=args.reserve_headroom,
        total_request_budget=args.total_request_budget,
    )
    report.update(
        started_at=started.isoformat(timespec="seconds"),
        finished_at=denver_now().isoformat(timespec="seconds"),
    )
    if inbox is not None:
        report["history_inbox"] = inbox
    if not args.preview:
        logs = settings.data_dir / "scheduled-runs"
        logs.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (logs / f"{report['target_date']}.jsonl").open("a", encoding="utf-8") as log:
            log.write(json.dumps(report) + "\n")
    print(json.dumps(report, indent=2))
    return code


def _run_growth(args: argparse.Namespace, settings: Settings) -> int:
    now = denver_now()
    today = playlist_date(now)
    start = today if now < scheduled_publish_at(today) else today + timedelta(days=1)
    options = parser().parse_args(["playlist-reserve-audit", "--curation", str(args.curation)])
    try:
        report = grow(
            settings,
            options,
            start,
            auth=AuthManager(settings),
            budget=args.request_budget,
            sync=not args.skip_sync,
            evaluate=_evaluate_daily_dry_run,
            verified_count=_forecast_verified_count,
        )
    except ChaosError as error:
        report = {
            "mode": "PLAYLIST_GROWTH",
            "status": "BLOCKED",
            "reason": str(error),
            "playlist_created": False,
        }
        if isinstance(error, SpotifyAPIError):
            report["spotify_http_status"] = error.status
    report["started_at"] = now.isoformat(timespec="seconds")
    if args.request_budget:
        folder = settings.data_dir / "growth-runs"
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (folder / f"{today.isoformat()}.jsonl").open("a", encoding="utf-8") as log:
            log.write(json.dumps(report) + "\n")
    print(json.dumps(report, indent=2))
    return 2 if report["status"] in {"BLOCKED", "SPOTIFY_STOPPED", "JOURNAL_BLOCKED"} else 0


def main(argv: list[str] | None = None) -> int:
    command_parser = parser()
    args = command_parser.parse_args(argv)
    if args.command in {"auth", "playlist-test-auth"} and not 10 <= args.timeout <= 600:
        command_parser.error("--timeout must be 10..600 seconds")
    if (
        args.command == "playlist-scheduled-run"
        and args.target_date is not None
        and not args.preview
    ):
        command_parser.error("--target-date requires --preview for a scheduled run")
    if args.command == "playlist-scheduled-run" and args.reserve_headroom and not args.preview:
        command_parser.error("--reserve-headroom requires --preview for a scheduled run")
    try:
        settings = load_settings(args.env_file, args.config)
        configure_logging(settings.log_level, secrets=(settings.client_id,))
        today = playlist_date()
        if args.command == "playlist-daily-dry-run":
            return _run_daily_dry_run(args, settings, today)
        if args.command == "playlist-reserve-audit":
            return _run_reserve_audit(args, settings, today)
        if args.command == "playlist-scheduled-run":
            return _run_scheduled(args, settings)
        if args.command == "playlist-dry-run":
            pool = demo_pool()
            cooldowns = CooldownIndex((), settings, target_date=today, policy=settings.cooldowns)
            plan = select_plan(pool, cooldowns)
            counts = validate_plan(plan, pool, cooldowns)
            print(
                json.dumps(
                    {
                        "mode": "SYNTHETIC_PLAYLIST_DRY_RUN",
                        "status": "VALIDATED",
                        "track_count": len(plan),
                        "category_counts": counts,
                        "spotify_access": "NOT_CONTACTED",
                        "playlist_created": False,
                    },
                    indent=2,
                )
            )
            return 0
        if args.command == "check":
            print(
                json.dumps(
                    {
                        "mode": "OFFLINE_CHECK",
                        "version": __version__,
                        "cooldowns": asdict(settings.cooldowns),
                        "playlist_minimum": PLAYLIST_SIZE,
                        "playlist_maximum": MAX_PLAYLIST_SIZE,
                        "timezone": "America/Denver",
                        "playlist_date": today.isoformat(),
                        "playlist_name": playlist_name(today),
                        "client_id_configured": bool(settings.client_id)
                        and not settings.client_id.startswith("your_"),
                        "blue_october_excluded": settings.is_excluded("Blue October"),
                        "playlist_writes_available": True,
                        "publication_mode": "manual",
                        "spotify_access": "NOT_TESTED",
                    },
                    indent=2,
                )
            )
            return 0
        if args.command in {
            "history-init",
            "history-status",
            "history-import",
            "history-profile",
            "history-assess",
            "history-backup",
        }:
            return _run_history(args, settings)
        settings.validate_for_auth()
        if args.command == "recent-auth":
            recent_auth(settings).authorize(open_browser=not args.no_browser, timeout=args.timeout)
            print("Recent playback authorization saved separately. Next run history-sync.")
            return 0
        if args.command == "history-sync":
            print(json.dumps(sync_recent(settings), indent=2))
            return 0
        if args.command == "playlist-grow":
            return _run_growth(args, settings)
        if args.command == "playlist-test-auth":
            _playlist_test_auth(settings, public=args.public).authorize(
                open_browser=not args.no_browser, timeout=args.timeout
            )
            print(
                "Public playlist authorization saved separately."
                if args.public
                else "Playlist test authorization saved separately."
            )
            return 0
        if args.command == "playlist-live-test":
            return _run_live_test(args, settings)
        if args.command == "playlist-daily-publish":
            with daily_publish_lock(settings.data_dir):
                return _run_daily_publish(args, settings, today)
        auth = AuthManager(settings)
        if args.command == "catalog-verify":
            return _run_catalog_verification(args, settings, auth)
        if args.command == "playlist-pool":
            return _run_playlist_pool(args, settings, auth)
        if args.command == "auth":
            auth.authorize(open_browser=not args.no_browser, timeout=args.timeout)
            print("Authorization saved locally. Next run catalog-check to test catalog access.")
            return 0
        tracks = CatalogClient(settings, auth).search_tracks(args.query, limit=args.limit)
        print(
            json.dumps(
                {
                    "mode": "READ_ONLY_CATALOG_CHECK",
                    "catalog_request": "VERIFIED" if tracks else "EMPTY_RESPONSE",
                    "track_count": len(tracks),
                    "blue_october_excluded": True,
                    "playlist_created": False,
                    "note": "Catalog evidence only. Playback, familiarity, and playlist upload are untested.",
                    "tracks": [asdict(track) for track in tracks],
                },
                indent=2,
            )
        )
        return 0 if tracks else 1
    except (AuthError, SpotifyAPIError) as error:
        # Exceptions from our adapter contain only fixed, sanitized descriptions.
        auth_error = isinstance(error, AuthError)
        report = {
            "status": "BLOCKED" if auth_error or error.blocked else "FAILED",
            "error": str(error),
        }
        if auth_error:
            report["authorization_error"] = True
            report["failure_kind"] = "authorization"
        else:
            report["failure_kind"] = (
                "spotify_http" if error.status is not None else "spotify_transport"
            )
            if error.status is not None:
                report["spotify_http_status"] = error.status
        print(json.dumps(report))
        return 2
    except ChaosError as error:
        print(json.dumps({"status": "BLOCKED", "error": str(error)}))
        return 2
    except ValueError:
        print(json.dumps({"status": "FAILED", "error": "Invalid command input. Check --help."}))
        return 2
    except OSError:
        history_command = args.command.startswith("history-")
        logging.getLogger(__name__).error(
            "Local history operation failed"
            if history_command
            else "Local file or callback listener operation failed"
        )
        print(
            json.dumps(
                {
                    "status": "BLOCKED",
                    "error": (
                        "Local history access failed. Check database and import paths."
                        if history_command
                        else "Local access failed. Check paths, permissions, and callback port."
                    ),
                }
            )
        )
        return 2
    except KeyboardInterrupt:
        print("Stopped.")
        return 130
