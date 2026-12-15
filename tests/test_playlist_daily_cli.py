import json
import time
from collections import Counter
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest

from spotify_chaos import cli, clock
from spotify_chaos.catalog import Artist, CatalogTrack, TrackLookup
from spotify_chaos.config import Settings
from spotify_chaos.cooldowns import CooldownIndex
from spotify_chaos.decision_models import ArtistIdentity
from spotify_chaos.history import HistoryStore
from spotify_chaos.playlist_plan import demo_pool, select_plan
from spotify_chaos.publication_journal import PublicationJournal

CURATION = Path("private/playlist-curation.toml")
DAILY_ARGS = ["playlist-daily-dry-run", "--curation", str(CURATION)]
COUNTS = {
    "favorites": 20,
    "rediscoveries": 26,
    "adjacent_discoveries": 35,
    "wildcards": 9,
}


@pytest.fixture
def dry_run(tmp_path, monkeypatch):
    settings = Settings(client_id="fixture-client-id", data_dir=tmp_path / "data")
    pool = demo_pool()
    auth = Mock()
    auth.get_access_token.side_effect = AssertionError("Dry run must use the cache")
    auth.authorize.side_effect = AssertionError("Dry run must not authorize scopes")

    def prepare(options, pool_settings, pool_auth):
        assert pool_settings is settings
        assert pool_auth is auth
        assert options.request_budget == 0
        assert options.details is False
        cooldowns = CooldownIndex(
            (), settings, target_date=options.target_date, policy=settings.cooldowns
        )
        inventory = {
            "eligible_counts": COUNTS,
            "category_status_counts": {},
            "cache_hits": len(pool),
        }
        return pool, cooldowns, inventory

    prepare = Mock(side_effect=prepare)
    for name, replacement in (
        ("load_settings", Mock(return_value=settings)),
        ("AuthManager", Mock(return_value=auth)),
        ("_prepare_playlist_pool", prepare),
        ("CatalogClient", Mock(side_effect=AssertionError("Unexpected catalog access"))),
        ("publish_spotify_plan", Mock(side_effect=AssertionError("Unexpected publication"))),
        ("recover_spotify_plan", Mock(side_effect=AssertionError("Unexpected remote recovery"))),
    ):
        monkeypatch.setattr(cli, name, replacement)
    journal = PublicationJournal(settings.data_dir / "daily-publication.sqlite3")
    return pool, prepare, journal


def test_explicit_date_is_repeatable_with_no_journal_claim(dry_run, capsys, monkeypatch):
    pool, prepare, journal = dry_run
    claim = Mock(side_effect=AssertionError("Dry run must not claim the key"))
    monkeypatch.setattr(PublicationJournal, "claim", claim)
    args = [
        *DAILY_ARGS,
        "--target-date",
        "2026-11-19",
        "--database",
        "history.db",
        "--depth",
        "3",
        "--history-depth",
        "12",
    ]

    reports = []
    for _ in range(2):
        assert cli.main(args) == 0
        output = capsys.readouterr().out
        assert pool[0].identity.spotify_track_id not in output
        reports.append(json.loads(output))

    first, second = reports
    assert first == second
    assert first["mode"] == "PLAYLIST_DAILY_DRY_RUN"
    assert first["status"] == "VALIDATED"
    assert first["run_key"] == "daily:2026-11-19"
    assert (first["as_of"], first["target_date"]) == ("2026-11-18", "2026-11-19")
    assert first["timezone"] == "America/Denver"
    assert first["category_counts"] == COUNTS
    assert first["track_count"] == 90
    assert first["history_depth"] == 12
    assert first["spotify_access"] == "NOT_CONTACTED"
    assert first["catalog_http_attempts"] == 0
    assert first["playlist_created"] is False
    assert prepare.call_count == 2
    options = prepare.call_args.args[0]
    assert options.curation == CURATION
    assert options.target_date == date(2026, 11, 19)
    assert options.as_of == date(2026, 11, 18)
    assert options.database == Path("history.db")
    assert options.depth == 3
    assert options.history_depth == 12
    claim.assert_not_called()
    assert not journal.path.exists()


def test_dry_run_reaches_cached_discovery_after_a_blocked_shortlist(tmp_path, monkeypatch, capsys):
    settings = Settings(client_id="fixture-client-id", data_dir=tmp_path / "data")
    auth = Mock()
    auth.authorization_generation.return_value = 123
    monkeypatch.setattr(cli, "load_settings", lambda *_: settings)
    monkeypatch.setattr(cli, "AuthManager", lambda _: auth)
    assert cli.main(["history-init"]) == 0
    capsys.readouterr()

    ids = [f"T{i:021}" for i in range(10)]
    cache = cli.CatalogCache(settings, 123)
    for track_id in ids[:-1]:
        cache.write(track_id, TrackLookup("NOT_FOUND"))
    track_id = ids[-1]
    track = CatalogTrack(
        track_id, f"spotify:track:{track_id}", "Later seed", (Artist("A" * 22, "Artist"),)
    )
    cache.write(track_id, TrackLookup("PLAYABLE", track))
    curation = tmp_path / "curation.toml"
    curation.write_text(
        f'[discoveries]\nwildcards = {json.dumps(ids)}\n[track_genres]\n"{track_id}" = "rock"\n',
        encoding="utf-8",
    )
    args = ["playlist-daily-dry-run", "--curation", str(curation), "--depth", "1"]
    assert cli.main([*args, "--target-date", "2026-11-19"]) == 2
    assert json.loads(capsys.readouterr().out)["eligible_counts"]["wildcards"] == 0
    assert (
        cli.main(
            [
                *args,
                "--target-date",
                "2026-11-19",
                "--skip-blocked-discovery-tracks",
                "--reserve-headroom-check",
                "5",
            ]
        )
        == 2
    )
    report = json.loads(capsys.readouterr().out)
    assert report["eligible_counts"]["wildcards"] == 1
    assert report["reserve_primary_artist_shortfalls"][-1] == {
        "categories": ["wildcards"],
        "artists_needed": 14,
        "artists_available": 1,
    }
    assert report["catalog_http_attempts"] == 0
    auth.get_access_token.assert_not_called()


@pytest.mark.parametrize(
    ("instant", "target", "as_of"),
    [
        (datetime(2026, 1, 1, 6, 59, tzinfo=UTC), "2025-12-31", "2025-12-30"),
        (datetime(2026, 1, 1, 7, tzinfo=UTC), "2026-01-01", "2025-12-31"),
        (datetime(2028, 3, 1, 7, tzinfo=UTC), "2028-03-01", "2028-02-29"),
    ],
)
def test_default_date_uses_denver_and_previous_calendar_day(
    dry_run, capsys, monkeypatch, instant, target, as_of
):
    _, prepare, journal = dry_run
    monkeypatch.setattr(clock, "denver_now", lambda: instant.astimezone(clock.DENVER))

    assert cli.main(DAILY_ARGS) == 0

    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "VALIDATED"
    assert "history_depth" not in report
    assert report["target_date"] == target
    assert report["as_of"] == as_of
    assert report["run_key"] == f"daily:{target}"
    options = prepare.call_args.args[0]
    assert (options.target_date.isoformat(), options.as_of.isoformat()) == (target, as_of)
    assert not journal.path.exists()


def test_existing_daily_key_is_reported_without_pool_or_journal_changes(
    dry_run, capsys, monkeypatch
):
    pool, prepare, journal = dry_run
    settings = Settings()
    cooldowns = CooldownIndex(
        (), settings, target_date=date(2026, 11, 19), policy=settings.cooldowns
    )
    key = "daily:2026-11-19"
    _, fresh = journal.claim(
        key, "Fixture", "fixture-owner", "fixture-account", select_plan(pool, cooldowns)
    )
    assert fresh
    before = journal.path.read_bytes()
    claim = Mock(side_effect=AssertionError("Dry run must not claim the key"))
    monkeypatch.setattr(PublicationJournal, "claim", claim)

    assert cli.main([*DAILY_ARGS, "--target-date", "2026-11-19"]) == 0

    report = json.loads(capsys.readouterr().out)
    assert (report["status"], report["run_key"]) == ("ALREADY_JOURNALED", key)
    assert report["spotify_access"] == "NOT_CONTACTED"
    assert report["playlist_created"] is False
    prepare.assert_not_called()
    cli.AuthManager.assert_not_called()
    claim.assert_not_called()
    assert journal.path.read_bytes() == before


def test_insufficient_pool_is_blocked_without_journal(dry_run, capsys):
    _, prepare, journal = dry_run
    prepare.side_effect = None
    prepare.return_value = (
        (),
        CooldownIndex((), Settings(), target_date=date(2026, 11, 19), policy=Settings().cooldowns),
        {
            "eligible_counts": dict.fromkeys(COUNTS, 0),
            "category_status_counts": {},
            "cache_hits": 0,
        },
    )

    assert cli.main([*DAILY_ARGS, "--target-date", "2026-11-19"]) == 2

    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "BLOCKED"
    assert "falls short" in report["stop_reason"]
    assert report["catalog_http_attempts"] == 0
    assert report["playlist_created"] is False
    assert not journal.path.exists()


def test_two_day_dry_run_carries_complete_credits_into_next_day(dry_run, capsys):
    pool, prepare, journal = dry_run
    candidate = pool[0]
    featured = ArtistIdentity(None, "Fixture featured artist", "F" * 22)
    track = replace(candidate.identity, artists=(*candidate.identity.artists, featured))
    pool = (replace(candidate, identity=track), *pool[1:])

    def prepare_day(options, settings, auth, *, simulated_appearances, check_existing_history):
        assert check_existing_history is True
        assert options.diversify_history is True
        assert options.request_budget == 0
        cooldowns = CooldownIndex(
            simulated_appearances,
            settings,
            target_date=options.target_date,
            policy=settings.cooldowns,
        )
        eligible = Counter(
            candidate.category
            for candidate in pool
            if cooldowns.check(candidate.identity).status == "CLEAR"
        )
        inventory = {
            "eligible_counts": dict(eligible),
            "category_status_counts": {},
            "cache_hits": len(pool),
        }
        return pool, cooldowns, inventory

    prepare.side_effect = prepare_day
    args = [*DAILY_ARGS, "--target-date", "2026-11-19", "--days", "2", "--diversify-history"]
    assert cli.main(args) == 2

    output = capsys.readouterr().out
    report = json.loads(output)
    assert report["mode"] == "TWO_DAY_DRY_RUN"
    assert set(report) == {"mode", "status", "catalog_http_attempts", "playlist_created", "days"}
    assert report["status"] == "BLOCKED"
    assert report["catalog_http_attempts"] == 0
    assert report["playlist_created"] is False
    first, second = report["days"]
    assert (first["status"], first["track_count"], first["simulated_appearances"]) == (
        "VALIDATED",
        90,
        0,
    )
    assert first["category_counts"] == COUNTS
    assert (second["status"], second["simulated_appearances"]) == ("BLOCKED", 90)
    assert "falls short" in second["stop_reason"]
    assert (first["as_of"], first["target_date"]) == ("2026-11-18", "2026-11-19")
    assert (second["as_of"], second["target_date"]) == ("2026-11-19", "2026-11-20")
    assert track.spotify_track_id not in output and featured.artist_name not in output
    assert not journal.path.exists()

    first_call, second_call = prepare.call_args_list
    assert first_call.kwargs["simulated_appearances"] == ()
    appearances = second_call.kwargs["simulated_appearances"]
    by_id = {candidate.identity.spotify_track_id: candidate.identity for candidate in pool}
    settings = first_call.args[1]
    cooldowns = CooldownIndex(
        (), settings, target_date=date(2026, 11, 19), policy=settings.cooldowns
    )
    assert tuple(appearance.track for appearance in appearances) == tuple(
        by_id[track_id] for track_id in select_plan(pool, cooldowns)
    )
    assert all(appearance.playlist_date == date(2026, 11, 19) for appearance in appearances)
    assert track in {appearance.track for appearance in appearances}


@pytest.mark.parametrize("available_days", [2, 7])
def test_seven_day_forecast_keeps_all_earlier_appearances_and_stops_at_the_first_block(
    dry_run, capsys, available_days
):
    template, prepare, journal = dry_run
    target = date(2026, 11, 19)
    pool = tuple(
        replace(
            candidate,
            identity=replace(
                candidate.identity,
                spotify_track_id=f"T{day * len(template) + index:021}",
                artists=(
                    ArtistIdentity(
                        None,
                        f"Forecast artist {day}/{index}",
                        f"A{day * len(template) + index:021}",
                    ),
                ),
            ),
        )
        for day in range(available_days)
        for index, candidate in enumerate(template)
    )

    sizes = []

    def prepare_day(options, settings, auth, *, simulated_appearances, check_existing_history):
        assert options.request_budget == 0
        assert check_existing_history is True
        assert options.as_of == options.target_date - timedelta(days=1)
        prior_days = (options.target_date - target).days
        assert Counter(item.playlist_date for item in simulated_appearances) == {
            target + timedelta(days=offset): sizes[offset] for offset in range(prior_days)
        }
        assert len({item.track.spotify_track_id for item in simulated_appearances}) == sum(sizes)
        assert all(item.track.credits_verified for item in simulated_appearances)
        cooldowns = CooldownIndex(
            simulated_appearances,
            settings,
            target_date=options.target_date,
            policy=settings.cooldowns,
        )
        if prior_days < available_days:
            sizes.append(len(select_plan(pool, cooldowns)))
        counts = Counter(
            candidate.category
            for candidate in pool
            if cooldowns.check(candidate.identity).status == "CLEAR"
        )
        return (
            pool,
            cooldowns,
            {
                "eligible_counts": {category: counts[category] for category in COUNTS},
                "category_status_counts": {},
                "cache_hits": len(pool),
            },
        )

    prepare.side_effect = prepare_day
    expected_blocked = available_days < 7
    expected_date = (
        (target + timedelta(days=available_days)).isoformat() if expected_blocked else None
    )
    args = [*DAILY_ARGS, "--target-date", target.isoformat(), "--days", "7"]

    assert cli.main(args) == (2 if expected_blocked else 0)

    output = capsys.readouterr().out
    report = json.loads(output)
    assert report["mode"] == "MULTI_DAY_DRY_RUN"
    assert report["status"] == ("BLOCKED" if expected_blocked else "VALIDATED")
    assert report["requested_days"] == 7
    assert report["validated_days"] == available_days
    assert report["recorded_days"] == 0
    assert report["first_blocked_date"] == expected_date
    assert report["cache_basis"] == "CURRENT_FRESH_CACHE"
    assert report["catalog_http_attempts"] == 0
    assert report["playlist_created"] is False
    assert len(report["days"]) == prepare.call_count == available_days + expected_blocked
    assert [day["simulated_appearances"] for day in report["days"]] == [
        sum(sizes[:offset]) for offset in range(prepare.call_count)
    ]
    assert [date.fromisoformat(day["target_date"]) for day in report["days"]] == [
        target + timedelta(days=offset) for offset in range(prepare.call_count)
    ]
    assert sizes[0] == 100 and sizes[-1] == 90
    for day, size in zip(report["days"][:available_days], sizes, strict=True):
        assert day["track_count"] == size == sum(day["category_counts"].values())
        assert all(day["category_counts"][key] >= target for key, target in COUNTS.items())
    if expected_blocked:
        assert report["days"][-1]["status"] == "BLOCKED"
        assert sum(report["days"][-1]["eligible_counts"].values()) == len(pool) - sum(sizes)
    assert all(candidate.identity.spotify_track_id not in output for candidate in pool)
    assert not journal.path.exists()


@pytest.mark.parametrize("recorded, extra", [(True, 0), (True, 8), (False, 8)])
def test_forecast_continues_from_a_journaled_start_only_with_verified_local_history(
    dry_run, capsys, recorded, extra
):
    pool, prepare, journal = dry_run
    settings = cli.load_settings.return_value
    target = date(2026, 11, 19)
    cooldowns = CooldownIndex((), settings, target_date=target, policy=settings.cooldowns)
    plan = select_plan(pool, cooldowns)
    plan += tuple(
        item.identity.spotify_track_id
        for item in pool
        if item.identity.spotify_track_id not in plan
    )[:extra]
    identities = {candidate.identity.spotify_track_id: candidate.identity for candidate in pool}
    intent, claimed = journal.claim(
        f"daily:{target.isoformat()}", "Fixture", "owner", "account", plan
    )
    assert claimed
    database = settings.data_dir / "history.sqlite3"
    with HistoryStore(database, settings) as store:
        store.initialize()
        if recorded:
            playlist_id = "P" * 22
            journal.advance(intent, "created", playlist_id)
            store.record_verified_playlist(
                target, playlist_id, tuple(identities[key] for key in plan)
            )
    before = database.read_bytes(), journal.path.read_bytes()

    def prepare_day(options, settings, auth, *, simulated_appearances, check_existing_history):
        assert not simulated_appearances
        assert options.target_date == target + timedelta(days=1)
        assert check_existing_history is True
        with HistoryStore(database, settings, read_only=True) as store:
            store.initialize(allow_migration=False)
            appearances = tuple(store.iter_chaos_appearances())
        assert len(appearances) == 90 + extra
        cooldowns = CooldownIndex(
            appearances, settings, target_date=options.target_date, policy=settings.cooldowns
        )
        assert all(cooldowns.is_track_blocked(track_id) for track_id in plan)
        return (
            (),
            cooldowns,
            {
                "eligible_counts": dict.fromkeys(COUNTS, 0),
                "category_status_counts": {},
                "cache_hits": 0,
            },
        )

    prepare.side_effect = prepare_day
    args = [*DAILY_ARGS, "--target-date", target.isoformat(), "--days", "7"]

    assert cli.main(args) == 2

    report = json.loads(capsys.readouterr().out)
    assert report["days"][0]["status"] == "ALREADY_JOURNALED"
    assert report["recorded_days"] == int(recorded)
    assert report["validated_days"] == 0
    assert report["first_blocked_date"] == (target + timedelta(days=int(recorded))).isoformat()
    assert prepare.call_count == int(recorded)
    if recorded:
        assert report["days"][0]["recorded_appearances"] == 90 + extra
        assert report["days"][1]["status"] == "BLOCKED"
    else:
        assert (
            report["days"][0]["stop_reason"]
            == "The journaled date lacks matching verified history."
        )
    assert before == (database.read_bytes(), journal.path.read_bytes())


@pytest.mark.parametrize("days", ["0", "8", "week"])
def test_daily_dry_run_rejects_forecasts_outside_one_to_seven_days(dry_run, capsys, days):
    _, prepare, _ = dry_run

    with pytest.raises(SystemExit) as error:
        cli.main([*DAILY_ARGS, "--days", days])

    assert error.value.code == 2
    assert "Choose an integer from 1 through 7." in capsys.readouterr().err
    prepare.assert_not_called()


@pytest.mark.parametrize("requested_days", [2, 7])
def test_reserve_audit_projects_expired_tracks_without_changing_live_eligibility(
    tmp_path, monkeypatch, capsys, requested_days
):
    target = date(2026, 11, 19)
    settings = Settings(client_id="fixture-client-id", data_dir=tmp_path / "data")
    auth = Mock()
    auth.authorization_generation.return_value = 123
    for name in ("get_access_token", "authorize"):
        getattr(auth, name).side_effect = AssertionError("Offline audit")
    monkeypatch.setattr(cli, "load_settings", lambda *_: settings)
    monkeypatch.setattr(cli, "AuthManager", lambda _: auth)
    monkeypatch.setattr(cli, "playlist_date", lambda: target - timedelta(days=1))
    for name in ("CatalogClient", "publish_spotify_plan", "recover_spotify_plan"):
        monkeypatch.setattr(cli, name, Mock(side_effect=AssertionError("Offline audit")))

    checked_at = time.time() - 72 * 60 * 60
    cache = cli.CatalogCache(settings, 123, clock=lambda: checked_at)
    history = []
    discoveries = {"adjacent_discoveries": [], "wildcards": []}
    genres = []
    for index, category in enumerate(
        category for category, count in COUNTS.items() for _ in range(count * 2)
    ):
        track_id = f"T{index:021}"
        artist = Artist(f"A{index:021}", f"Audit fixture artist {index}")
        track = CatalogTrack(
            track_id, f"spotify:track:{track_id}", f"Audit track {index}", (artist,)
        )
        cache.write(track_id, TrackLookup("PLAYABLE", track))
        genre = ("rock", "jazz", "soul")[index % 3]
        genres.append(f'{track_id} = "{genre}"')
        if category in discoveries:
            discoveries[category].append(track_id)
        else:
            month = 11 if category == "favorites" else 4
            history.extend(
                {
                    "ts": f"2026-{month:02}-{day:02}T18:20:35Z",
                    "ms_played": 120000,
                    "master_metadata_track_name": track.name,
                    "master_metadata_album_artist_name": artist.name,
                    "spotify_track_uri": track.uri,
                }
                for day in (14, 15, 16)
            )
    exported = tmp_path / "history.json"
    exported.write_text(json.dumps(history), encoding="utf-8")
    assert cli.main(["history-import", str(exported)]) == 0
    capsys.readouterr()
    curation = tmp_path / "curation.toml"
    curation.write_text(
        "[discoveries]\n"
        + "\n".join(f"{name} = {json.dumps(ids)}" for name, ids in discoveries.items())
        + "\n[track_genres]\n"
        + "\n".join(genres),
        encoding="utf-8",
    )

    def local_files():
        paths = [curation, *(path for path in settings.data_dir.rglob("*") if path.is_file())]
        return {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in paths}

    before = local_files()
    args = ["--curation", str(curation)]
    blocked = requested_days > 2
    audit_args = ["playlist-reserve-audit", *args]
    if not blocked:
        audit_args.extend(("--days", str(requested_days)))
    assert cli.main(audit_args) == (2 if blocked else 0)
    output = capsys.readouterr().out
    report = json.loads(output)
    assert report["mode"] == "RESERVE_CAPACITY_AUDIT"
    assert report["status"] == ("BLOCKED" if blocked else "PROJECTED")
    assert report["cache_basis"] == "PREVIOUSLY_VERIFIED_PLAYABLE"
    assert report["requested_days"] == requested_days
    assert report["projected_days"] == 2
    assert report["recorded_days"] == 0
    assert report["first_blocked_date"] == ("2026-11-21" if blocked else None)
    assert report["track_rechecks_needed"] == 180
    assert report["catalog_http_attempts"] == 0
    assert report["playlist_created"] is False
    assert len(report["days"]) == 2 + blocked
    for offset, day in enumerate(report["days"][:2]):
        assert day["mode"] == "RESERVE_CAPACITY_AUDIT_DAY"
        assert day["status"] == "PROJECTED"
        assert day["target_date"] == (target + timedelta(days=offset)).isoformat()
        assert day["track_count"] == day["track_rechecks_needed"] == 90
        assert day["category_counts"] == COUNTS
    if blocked:
        assert report["days"][-1]["status"] == "BLOCKED"
    assert "Audit fixture artist" not in output and f"T{0:021}" not in output

    assert cli.main(["playlist-daily-dry-run", *args, "--target-date", target.isoformat()]) == 2
    strict = json.loads(capsys.readouterr().out)
    assert strict["status"] == "BLOCKED"
    assert strict["eligible_counts"] == dict.fromkeys(COUNTS, 0)
    assert strict["catalog_http_attempts"] == 0
    assert local_files() == before
    auth.get_access_token.assert_not_called()
