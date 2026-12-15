"""Exercise the whole growth path against a private synthetic library."""

import json
from datetime import datetime
from unittest.mock import Mock

import pytest
from test_catalog import response, track
from test_recent import grant, item
from test_reserve_growth import TARGET, reserve  # noqa: F401

from spotify_chaos import cli
from spotify_chaos.catalog import Artist, CatalogTrack, TrackLookup
from spotify_chaos.catalog_verification import CatalogCache, CatalogProjection
from spotify_chaos.clock import DENVER
from spotify_chaos.growth import expand, infer_artist_genres
from spotify_chaos.growth_store import DiscoveryBank, effective_curation, load_bank, save_bank
from spotify_chaos.history import HistoryStore
from spotify_chaos.playlist_pool import Curation, _curated_genre, read_curation


@pytest.fixture
def project(reserve, monkeypatch, capsys):  # noqa: F811
    script, path, get, _ = reserve
    settings = script.load_settings()
    monkeypatch.setattr(cli, "load_settings", lambda *_: settings)
    monkeypatch.setattr(cli, "denver_now", lambda: datetime(2026, 12, 15, 17, 0, tzinfo=DENVER))

    def run(budget, *extra, code=0):
        args = ["playlist-grow", "--curation", str(path), "--request-budget", str(budget), *extra]
        assert cli.main(args) == code
        output = capsys.readouterr().out
        assert "spotify:track" not in output and "private-" not in output
        assert str(settings.data_dir) not in output
        return json.loads(output)

    return settings, path, get, run


def test_offline_forecast_neither_writes_nor_authorizes(project, monkeypatch):
    settings, _, get, run = project
    before = set(settings.data_dir.rglob("*"))
    report = run(0)
    assert report["status"] == "OFFLINE"
    assert report["first_blocked_date"] == TARGET.isoformat()
    assert report["next_artist_gaps"] == {"rediscoveries": 12, "adjacent_discoveries": 9}
    assert report["observations"]["status"] == "SKIPPED"
    monkeypatch.setattr(cli, "denver_now", lambda: datetime(2026, 12, 16, 3, 35, tzinfo=DENVER))
    assert run(0)["start_date"] == TARGET.isoformat()
    get.assert_not_called()
    assert set(settings.data_dir.rglob("*")) == before


def test_grow_combines_sync_search_and_exact_checks_without_faking_listens(project):
    settings, path, get, run = project
    grant(settings)
    old = read_curation(path).discoveries["adjacent_discoveries"][0]
    path.write_text(path.read_text() + "\n[artist_genres]\n" + "Z" * 22 + ' = "dream pop"\n')
    original = path.read_bytes()
    with HistoryStore(settings.data_dir / "history.sqlite3", settings, read_only=True) as store:
        store.initialize()
        before = store.stats()
    lookup = get.side_effect
    new = track("N", artists=[{"id": "Y" * 22, "name": "private-new"}], is_playable=True)
    heard = item("H", when="2026-12-15T19:30:00Z", duration_ms=180000)
    known = item("K", when="2026-12-15T17:00:00Z", id=old, uri="spotify:track:" + old)

    def serve(url, **kwargs):
        if url.endswith("/me"):
            return response(body={"account_id": "private-person"})
        if url.endswith("/recently-played"):
            return response(body={"items": [heard, heard, known]})
        if url.endswith("/search"):
            assert kwargs["params"]["q"] == 'genre:"dream pop"'
            return response(items=[new, heard["track"], known["track"]])
        if url.endswith(new["id"]):
            return response(body=new)
        return lookup(url, **kwargs)

    get.side_effect = serve
    report = run(30)
    assert report["observations"]["observations_added"] == 2
    assert report["observations"]["duplicates"] == 1
    assert report["seeds_added"] == 1
    assert report["artist_gaps"] == {"adjacent_discoveries": 10, "rediscoveries": 12}
    assert report["projected_days_before"] == 0 and report["projected_days"] == 1
    assert report["catalog_http_attempts"] == 23
    assert get.call_count == 25
    assert report["playlist_created"] is False
    assert path.read_bytes() == original
    bank = load_bank(settings, path)
    assert list(bank.leads) == [new["id"]]
    merged = effective_curation(settings, path, TARGET)
    assert old not in merged.discoveries["adjacent_discoveries"]
    assert new["id"] in merged.discoveries["adjacent_discoveries"]
    assert _curated_genre(merged, new["id"], "Y" * 22) == "dream pop"
    assert _curated_genre(merged, new["id"], "Q" * 22) == "unknown"
    with HistoryStore(settings.data_dir / "history.sqlite3", settings, read_only=True) as store:
        store.initialize()
        assert store.stats() == before
    log = settings.data_dir / "growth-runs" / "2026-12-15.jsonl"
    assert json.loads(log.read_text()) == report
    assert new["id"] not in log.read_text()


def test_one_attempt_prioritizes_pending_tracks_before_search(project):
    settings, path, get, run = project
    assert run(1, "--skip-sync")["next_artist_gaps"]["rediscoveries"] == 11
    assert "/tracks/" in get.call_args.args[0]
    assert get.call_count == 1


def test_search_is_only_a_lead_and_offsets_persist(project):
    settings, path, get, run = project
    lookup = get.side_effect

    def serve(url, **kwargs):
        if url.endswith("/search"):
            return response(items=[track("N")])
        return lookup(url, **kwargs)

    get.side_effect = serve
    for _ in range(6):
        assert run(2, "--skip-sync")["catalog_http_attempts"] == 2
    pages = [
        call.kwargs["params"] for call in get.call_args_list if call.args[0].endswith("/search")
    ]
    assert {page["offset"] for page in pages} == {0, 10}
    assert len(load_bank(settings, path).leads) == 1
    assert CatalogCache(settings, 123).read("N" * 22) is None
    assert sum(run(0)["next_artist_gaps"].values()) == 21 - 6


def test_grow_credentials_are_optional_for_offline_checks_only(project):
    _, _, get, run = project
    report = run(10, code=2)
    assert report["status"] == "BLOCKED"
    assert "recent-auth" in report["reason"]
    get.assert_not_called()


def test_growth_stops_at_quota_and_keeps_partial_progress(project):
    _, _, get, run = project
    lookup = get.side_effect

    def serve(url, **kwargs):
        if url.endswith("/search"):
            return response(items=[])
        if get.call_count == 3:
            return response(429, body={"error": {"reason": "QUOTA_EXCEEDED"}})
        return lookup(url, **kwargs)

    get.side_effect = serve
    report = run(10, "--skip-sync", code=2)
    assert report["status"] == "SPOTIFY_STOPPED"
    assert report["spotify_http_status"] == 429
    assert report["catalog_http_attempts"] == get.call_count == 3
    assert report["next_artist_gaps"]["rediscoveries"] == 11


def test_new_sources_respect_manual_assignment_and_conflicting_labels(project):
    settings, path, _, _ = project
    key = "K" * 22
    primary = "X" * 22
    cache = CatalogCache(settings, 123)

    def put(key):
        track = CatalogTrack(key, f"spotify:track:{key}", "New", (Artist(primary, "Someone"),))
        cache.write(key, TrackLookup("PLAYABLE", track))

    put(key)
    tags = Curation({key: "rock", "D" * 22: "soul"})
    assert infer_artist_genres(tags, CatalogProjection(cache)) == {primary: "rock"}
    put("D" * 22)
    assert infer_artist_genres(tags, CatalogProjection(cache)) == {}
    bank = DiscoveryBank(
        leads={key: ("adjacent_discoveries", primary, "pop")}, artists={primary: "pop"}
    )
    save_bank(settings, path, bank)
    path.write_text(f'[discoveries]\nwildcards=["{key}"]\n[artist_genres]\n{primary}="unknown"\n')
    merged = effective_curation(settings, path, TARGET)
    assert merged.discoveries["wildcards"] == (key,)
    assert merged.discoveries["adjacent_discoveries"] == ()
    assert _curated_genre(merged, key, primary) == "unknown"
    assert not load_bank(settings, path.with_name("other.toml")).leads


def test_no_wildcard_search_without_an_example_and_no_invented_history_candidates():
    client = Mock()
    for gaps in ({"wildcards": 3}, {"favorites": 1}, {"rediscoveries": 9}):
        assert (
            expand(
                DiscoveryBank(),
                Curation(),
                {"adjacent_discoveries": ["rock"], "wildcards": []},
                set(),
                gaps,
                client,
            )
            == []
        )
    client.search_genre.assert_not_called()


def test_recent_auth_and_sync_are_explicit(project, monkeypatch, capsys):
    settings, _, get, _ = project
    fake = Mock()
    monkeypatch.setattr(cli, "recent_auth", lambda _: fake)
    assert cli.main(["recent-auth", "--timeout", "22", "--no-browser"]) == 0
    fake.authorize.assert_called_once_with(open_browser=False, timeout=22)
    capsys.readouterr()
    grant(settings)
    get.side_effect = [response(body={"id": "test"}), response(body={"items": [item()]})]
    assert cli.main(["history-sync"]) == 0
    assert json.loads(capsys.readouterr().out)["observations_added"] == 1


def test_optional_history_shortage_cannot_prevent_discovery_growth(project, monkeypatch):
    _, _, get, run = project
    lookup = get.side_effect

    def evaluate(args, settings, target, simulated):
        return {
            "status": "VALIDATED",
            "reserve_primary_artist_shortfalls": [
                {"categories": ["favorites"], "artists_needed": 25, "artists_available": 24}
            ],
        }, ()

    def serve(url, **kwargs):
        if url.endswith("/search"):
            return response(items=[track("N")])
        if url.endswith("N" * 22):
            return response(body=track("N", is_playable=True))
        return lookup(url, **kwargs)

    monkeypatch.setattr(cli, "_evaluate_daily_dry_run", evaluate)
    get.side_effect = serve
    report = run(4, "--skip-sync")
    assert report["priority"] == "SPARES"
    assert report["seeds_added"] == 1
    assert report["batch_eligible_counts"]["adjacent_discoveries"] == 1
    assert report["projected_days"] == 7


def test_journal_appearing_during_check_stops_before_search(project, monkeypatch):
    _, _, get, run = project

    def evaluate(args, settings, target, simulated):
        if args.command == "playlist-reserve-audit":
            return {"status": "VALIDATED"}, ()
        return {"status": "ALREADY_JOURNALED"}, ()

    monkeypatch.setattr(cli, "_evaluate_daily_dry_run", evaluate)
    assert run(5, "--skip-sync", code=2)["status"] == "JOURNAL_BLOCKED"
    get.assert_not_called()
