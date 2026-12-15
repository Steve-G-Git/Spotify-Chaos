"""Exercise reserve replenishment with synthetic exports, cache and catalog responses."""

import importlib.util
import json
from dataclasses import asdict
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest
from test_catalog import response
from test_history_import import extended, write_history

from spotify_chaos import cli
from spotify_chaos.catalog import Artist, CatalogTrack, TrackLookup
from spotify_chaos.catalog_verification import CatalogCache
from spotify_chaos.clock import DENVER
from spotify_chaos.config import Settings
from spotify_chaos.history import HistoryStore
from spotify_chaos.playlist_plan import CATEGORY_TARGETS

TARGET = date(2026, 12, 16)


@pytest.fixture
def reserve(tmp_path, monkeypatch):
    path = Path(__file__).resolve().parents[1] / "scripts" / "Refill-DiscoveryReserve.py"
    spec = importlib.util.spec_from_file_location("refill_script", path)
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    settings = Settings(client_id="fixture", data_dir=tmp_path)
    auth = Mock()
    auth.authorization_generation.return_value = 123
    for module in (script, cli):
        monkeypatch.setattr(module, "load_settings", lambda **kwargs: settings)
        monkeypatch.setattr(module, "AuthManager", lambda _: auth)
    monkeypatch.setattr(script, "playlist_date", lambda: TARGET - timedelta(days=1))
    cache = CatalogCache(settings, 123)
    history = []
    seeds = {"adjacent_discoveries": [], "wildcards": []}
    genres = []
    catalog = {}
    initial = {"favorites": 28, "rediscoveries": 14, "adjacent_discoveries": 26, "wildcards": 12}
    for name, quota in CATEGORY_TARGETS.items():
        for position in range(max(quota, initial[name])):
            index = len(catalog)
            artist = Artist(f"A{index:021}", f"Artist {index}")
            key = f"T{index:021}"
            track = CatalogTrack(key, f"spotify:track:{key}", f"Track {index}", (artist,))
            catalog[key] = track
            genres.append(f'{key} = "genre{index % 4}"')
            if name in seeds:
                seeds[name].append(key)
            else:
                month = 11 if name == "favorites" else 1
                history.extend(
                    extended(
                        ts=f"2026-{month:02}-{day:02}T18:20:35Z",
                        master_metadata_track_name=track.name,
                        master_metadata_album_artist_name=artist.name,
                        spotify_track_uri=track.uri,
                    )
                    for day in (5, 6, 7)
                )
            if position < initial[name]:
                cache.write(key, TrackLookup("PLAYABLE", track))
    path = tmp_path / "curation.toml"
    path.write_text(
        "[discoveries]\n"
        + "\n".join(f"{k} = {json.dumps(v)}" for k, v in seeds.items())
        + "\n[track_genres]\n"
        + "\n".join(genres),
        encoding="utf-8",
    )
    with HistoryStore(tmp_path / "history.sqlite3", settings) as store:
        store.initialize()
        source = write_history(tmp_path, history)
        store.import_history([cli.parse_history_file(source, settings)])

    def lookup(url, **kwargs):
        track = catalog[url.rsplit("/", 1)[1]]
        return response(
            body=asdict(track)
            | {"type": "track", "is_playable": True, "artists": [asdict(track.artists[0])]}
        )

    get = Mock(side_effect=lookup)
    monkeypatch.setattr("requests.Session.get", get)
    return script, path, get, initial


def test_december_shortages_use_new_candidates_across_batches(reserve):
    script, path, get, initial = reserve
    report = script.refill(path, 40)
    assert report["eligible_primary_artist_counts_before"] == initial
    assert report["minimum_artist_shortfall_before"] == 10
    assert report["distinct_primary_artist_count_before"] == 80
    assert report["primary_artist_shortfalls_after"] == []
    assert report["audit_status"] == "PROJECTED"
    assert report["first_blocked_date"] == "2026-12-17"
    assert report["status"] == "NO_UNCHECKED_CANDIDATES"
    assert report["playlist_created"] is False
    assert [b["catalog_http_attempts"] for b in report["batches"]] == [10, 10, 1]
    assert report["catalog_http_attempts"] == get.call_count == 21
    assert len({call.args[0] for call in get.call_args_list}) == 21
    assert report["targeted_categories"] == ["rediscoveries", "adjacent_discoveries"]
    assert "spotify:track:" not in json.dumps(report)
    # A restart uses the new entries and exhausts no further quota.
    again = script.refill(path, 40)
    assert again["target_date"] == "2026-12-17" and again["catalog_http_attempts"] == 0


def test_refill_budget_applies_to_entire_run_and_retries(reserve):
    script, path, get, _ = reserve
    success = get.side_effect
    responses = iter([response(401)])

    def lookup(url, **kwargs):
        return next(responses, None) or success(url, **kwargs)

    get.side_effect = lookup
    report = script.refill(path, 12, batch_size=5)
    assert report["status"] == "REQUEST_BUDGET_REACHED"
    assert report["catalog_http_attempts"] == get.call_count == 12
    assert [b["catalog_http_attempts"] for b in report["batches"]] == [6, 5, 1]
    assert report["first_blocked_date"] == "2026-12-16"


def test_quota_stops_refill_without_another_batch(reserve):
    script, path, get, _ = reserve
    get.side_effect = [response(429, body={"error": {"reason": "QUOTA_EXCEEDED"}})]
    report = script.refill(path, 40)
    assert report["status"] == "SPOTIFY_STOPPED" and report["spotify_http_status"] == 429
    assert report["catalog_http_attempts"] == get.call_count == 1


def test_inbox_imports_real_events_once_and_never_during_preview(tmp_path, monkeypatch, capsys):
    settings = Settings(data_dir=tmp_path)
    folder = tmp_path / "history-inbox"
    folder.mkdir()
    monkeypatch.setattr(cli, "load_settings", lambda *_: settings)
    monkeypatch.setattr(cli, "denver_now", lambda: datetime(2026, 12, 16, 4, 20, tzinfo=DENVER))
    monkeypatch.setattr(
        cli, "run_scheduled_playlist", lambda **kwargs: (0, {"target_date": TARGET.isoformat()})
    )
    with HistoryStore(tmp_path / "history.sqlite3", settings) as store:
        store.initialize()
    write_history(folder, [extended()], "Streaming_History_Audio_0.json")
    write_history(folder, [extended(ts="2026-11-13T01:00:00Z")], "other.json")
    args = ["playlist-scheduled-run", "--curation", "fixture.toml"]
    assert cli.main([*args, "--preview"]) == 0
    assert "history_inbox" not in json.loads(capsys.readouterr().out)
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out)["history_inbox"]["events_added"] == 1
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out)["history_inbox"]["events_added"] == 0
    write_history(folder, [extended(ts="2026-11-19T18:20:35Z")], "Streaming_History_Audio_1.json")
    invalid = folder / "Streaming_History_Audio_2.json"
    invalid.write_text("incomplete", encoding="utf-8")
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out)["history_inbox"]["status"] == "IMPORT_FAILED"
    with HistoryStore(tmp_path / "history.sqlite3", settings, read_only=True) as store:
        store.initialize()
        assert store.stats()["listening_events"] == 1


def test_refill_stops_once_remaining_dates_are_projected(reserve, monkeypatch):
    script, path, get, _ = reserve
    monkeypatch.setattr(script, "FORECAST_DAYS", 1)
    result = script.refill(path, 40)
    assert result["status"] == "WEEK_PROJECTED"
    assert result["first_blocked_date"] is None
    assert get.call_count == 21
    assert script.refill(path, 40)["catalog_http_attempts"] == 0
    assert get.call_count == 21


def test_partial_batch_quota_stop_keeps_new_evidence(reserve):
    script, path, get, _ = reserve
    success = get.side_effect

    def lookup(url, **kwargs):
        if get.call_count == 3:
            return response(429, body={"error": {"reason": "QUOTA_EXCEEDED"}})
        return success(url, **kwargs)

    get.side_effect = lookup
    report = script.refill(path, 40)
    assert report["status"] == "SPOTIFY_STOPPED"
    assert report["catalog_http_attempts"] == get.call_count == 3
    assert report["distinct_primary_artist_count_after"] == 82
