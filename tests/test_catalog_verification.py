"""Synthetic end-to-end checks for exact lookup, cache reuse, and private output."""

import json
import os
from datetime import date
from unittest.mock import Mock

import pytest
from test_catalog import client, response, track
from test_history_import import extended, write_history

from spotify_chaos.catalog import CatalogBudgetExhausted, SpotifyAPIError, TrackLookup
from spotify_chaos.catalog_verification import CatalogCache, CatalogProjection
from spotify_chaos.cli import main
from spotify_chaos.config import Settings


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (track(is_playable=True), "PLAYABLE"),
        (track(), "AVAILABILITY_UNKNOWN"),
        (track(is_playable=False), "UNAVAILABLE"),
        (track(restrictions={"reason": "market"}), "UNAVAILABLE"),
        (track("B", is_playable=True), "IDENTITY_UNVERIFIED"),
        (track(linked_from={"id": "B" * 22}), "IDENTITY_UNVERIFIED"),
        (track(is_local=True), "IDENTITY_UNVERIFIED"),
        (track(artists=[{"id": "invalid", "name": "Artist"}]), "CREDITS_UNVERIFIED"),
        (track(artists=[{"id": "Z" * 22, "name": "Artist"}] * 2), "CREDITS_UNVERIFIED"),
        (track(is_playable="true"), "RESPONSE_UNVERIFIED"),
    ],
)
def test_exact_lookup_classifies_current_and_missing_fields(body, expected):
    catalog, session, _, _ = client([response(body=body)], Settings(market="US"))
    found = catalog.lookup_track("A" * 22)
    assert found.status == expected
    assert (found.track is not None) == (
        expected in {"PLAYABLE", "AVAILABILITY_UNKNOWN", "UNAVAILABLE"}
    )
    assert session.get.call_args.args == ("https://api.spotify.com/v1/tracks/" + "A" * 22,)
    assert session.get.call_args.kwargs["params"] == {"market": "US"}
    assert session.get.call_args.kwargs["allow_redirects"] is False


def test_not_found_is_distinct_from_denied_or_bad_input():
    catalog, session, _, _ = client([response(404), response(403)])
    assert catalog.lookup_track("A" * 22).status == "NOT_FOUND"
    with pytest.raises(SpotifyAPIError, match="denied"):
        catalog.lookup_track("B" * 22)
    with pytest.raises(ValueError, match="track ID"):
        catalog.lookup_track("../../me")
    assert session.get.call_count == 2


@pytest.mark.parametrize("status", [401, 429, 503])
def test_budget_counts_actual_attempts_and_avoids_wait_or_refresh_when_spent(status):
    catalog, session, auth, sleep = client([response(status)], request_budget=1)
    with pytest.raises(CatalogBudgetExhausted):
        catalog.lookup_track("A" * 22)
    assert catalog.requests_sent == session.get.call_count == 1
    auth.get_access_token.assert_called_once_with()
    sleep.assert_not_called()


def test_cache_is_atomic_private_scoped_expiring_and_tolerates_corruption(tmp_path):
    settings = Settings(data_dir=tmp_path)
    clock = Mock(return_value=100000)
    cache = CatalogCache(settings, 1, clock=clock)
    catalog, _, _, _ = client([response(body=track(is_playable=True)), response(404)])
    positive = catalog.lookup_track("A" * 22)
    negative = catalog.lookup_track("B" * 22)
    cache.write("A" * 22, positive)
    cache.write("B" * 22, negative)
    assert cache.read("A" * 22) == positive
    assert cache.read("B" * 22) == negative
    assert cache.read_with_freshness("C" * 22) == (None, False)
    assert list(cache.directory.glob("*.tmp")) == []
    if os.name == "posix":
        assert (cache.directory / ("A" * 22 + ".json")).stat().st_mode & 0o077 == 0
    assert CatalogCache(settings, 2, clock=clock).read("A" * 22) is None
    assert CatalogCache(settings, 2, clock=clock).read_with_freshness("A" * 22) == (None, False)
    other_market = Settings(data_dir=tmp_path, market="US")
    assert CatalogCache(other_market, 1, clock=clock).read("A" * 22) is None
    assert CatalogCache(other_market, 1, clock=clock).read_with_freshness("A" * 22) == (None, False)
    (cache.directory / ("A" * 22 + ".json")).write_text("invalid", encoding="utf-8")
    assert cache.read("A" * 22) is None
    assert cache.read_with_freshness("A" * 22) == (None, False)
    clock.return_value += 86400
    assert cache.read("B" * 22) is None


@pytest.mark.parametrize(
    ("result", "status", "ttl_hours"),
    [
        (response(body=track(is_playable=True)), "PLAYABLE", 48),
        (response(body=track(is_playable=False)), "UNAVAILABLE", 24),
        (response(body=track()), "AVAILABILITY_UNKNOWN", 24),
        (response(404), "NOT_FOUND", 24),
    ],
)
def test_cache_expiration_depends_on_availability(tmp_path, result, status, ttl_hours):
    checked_at = 100_000
    clock = Mock(return_value=checked_at)
    settings = Settings(data_dir=tmp_path)
    cache = CatalogCache(settings, 1, clock=clock)
    projection = CatalogProjection(cache)
    horizon = CatalogCache(settings, 1, clock=clock, fresh_through=checked_at + 24 * 3600)
    catalog, _, _, _ = client([result], settings)
    track_id = "A" * 22
    lookup = catalog.lookup_track(track_id)
    assert lookup.status == status
    cache.write(track_id, lookup)

    clock.return_value = checked_at - 1
    assert cache.read(track_id) is None
    assert cache.read_with_freshness(track_id) == (None, False)
    assert projection.read_with_freshness(track_id) == (None, False)
    assert projection.recheck_required(track_id)
    clock.return_value = checked_at + 24 * 3600
    assert cache.read(track_id) == (lookup if status == "PLAYABLE" else None)
    assert cache.read_with_freshness(track_id) == (lookup, status == "PLAYABLE")
    clock.return_value = checked_at + ttl_hours * 3600 - 1
    assert cache.read(track_id) == lookup
    assert cache.read_with_freshness(track_id) == (lookup, True)
    assert horizon.read(track_id) == lookup
    assert projection.read(track_id) == lookup
    assert projection.read_with_freshness(track_id) == (lookup, True)
    assert projection.recheck_required(track_id) == (status != "PLAYABLE")
    clock.return_value += 1
    assert cache.read(track_id) is None
    assert cache.read_with_freshness(track_id) == (lookup, False)
    assert horizon.read(track_id) is None
    assert projection.read_with_freshness(track_id) == (
        (lookup, True) if status == "PLAYABLE" else (None, False)
    )
    assert projection.recheck_required(track_id)


@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_cache_playable_must_survive_the_freshness_deadline(tmp_path, offset):
    checked_at = 100_000
    clock = Mock(return_value=checked_at)
    settings = Settings(data_dir=tmp_path)
    cache = CatalogCache(settings, 1, clock=clock)
    horizon = CatalogCache(settings, 1, clock=clock, fresh_through=checked_at + 48 * 3600 + offset)
    track_id = "A" * 22
    catalog, _, _, _ = client([response(body=track(is_playable=True))], settings)
    lookup = catalog.lookup_track(track_id)
    cache.write(track_id, lookup)

    clock.return_value += 38 * 3600

    assert cache.read(track_id) == lookup
    assert horizon.read_with_freshness(track_id) == (lookup, offset < 0)
    assert horizon.read(track_id) == (lookup if offset < 0 else None)
    projection = CatalogProjection(horizon)
    assert projection.read(track_id) == lookup
    assert projection.read_with_freshness(track_id) == (lookup, True)
    assert projection.recheck_required(track_id) == (offset >= 0)


def test_catalog_projection_preserves_scope_and_does_not_write(tmp_path):
    clock = Mock(return_value=100_000)
    settings = Settings(data_dir=tmp_path, market="US")
    cache = CatalogCache(settings, 1, clock=clock)
    projection = CatalogProjection(cache)
    track_id = "A" * 22
    catalog, _, _, _ = client([response(body=track(is_playable=True))], settings)
    playable = catalog.lookup_track(track_id)
    cache.write(track_id, playable)
    path = cache.directory / f"{track_id}.json"
    before = path.read_bytes(), path.stat().st_mtime_ns
    clock.return_value += 49 * 3600

    assert projection.read(track_id) == playable
    assert projection.recheck_required(track_id)
    assert cache.read(track_id) is None
    assert not hasattr(projection, "write")
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before

    for strict in (
        CatalogCache(settings, 2, clock=clock),
        CatalogCache(Settings(data_dir=tmp_path, market="GB"), 1, clock=clock),
    ):
        other = CatalogProjection(strict)
        assert other.read_with_freshness(track_id) == (None, False)
        assert other.recheck_required(track_id)


def test_cache_deadline_does_not_change_scope_or_the_actual_clock(tmp_path):
    checked_at = 100_000
    clock = Mock(return_value=checked_at)
    settings = Settings(data_dir=tmp_path)
    horizon = CatalogCache(settings, 1, clock=clock, fresh_through=checked_at + 10 * 3600)
    track_id = "A" * 22
    catalog, _, _, _ = client([response(body=track(is_playable=True))], settings)
    lookup = catalog.lookup_track(track_id)
    horizon.write(track_id, lookup)

    cache = CatalogCache(settings, 1, clock=clock)
    assert horizon.directory == cache.directory
    assert horizon.read(track_id) == cache.read(track_id) == lookup
    path = cache.directory / f"{track_id}.json"
    assert json.loads(path.read_text(encoding="utf-8"))["checked_at"] == checked_at

    clock.return_value = checked_at - 1
    assert horizon.read_with_freshness(track_id) == (None, False)
    clock.return_value = checked_at + 48 * 3600
    assert horizon.read_with_freshness(track_id) == (lookup, False)


@pytest.mark.parametrize("deadline", [float("nan"), float("inf"), float("-inf"), True, "tomorrow"])
def test_cache_rejects_invalid_freshness_deadlines(tmp_path, deadline):
    with pytest.raises(ValueError, match="finite catalog freshness deadline"):
        CatalogCache(Settings(data_dir=tmp_path), 1, fresh_through=deadline)


@pytest.mark.parametrize(
    "replacement",
    [
        {"checked_at": float("nan")},
        {"checked_at": float("-inf")},
        {"checked_at": True},
        {"track": None},
        {"track": track("B", is_playable=True)},
        {"track": track(artists=[{"id": "Z" * 22, "name": "Duplicate artist"}] * 2)},
    ],
)
def test_invalid_expired_rows_cannot_be_ranking_hints(tmp_path, replacement):
    clock = Mock(return_value=100_000)
    settings = Settings(data_dir=tmp_path)
    cache = CatalogCache(settings, 1, clock=clock)
    track_id = "A" * 22
    catalog, _, _, _ = client([response(body=track(is_playable=True))], settings)
    cache.write(track_id, catalog.lookup_track(track_id))
    path = cache.directory / f"{track_id}.json"
    stored = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps(stored | replacement), encoding="utf-8")

    clock.return_value += 48 * 3600

    assert cache.read_with_freshness(track_id) == (None, False)
    assert cache.read(track_id) is None
    projection = CatalogProjection(cache)
    assert projection.read(track_id) is None
    assert projection.recheck_required(track_id)


def test_cli_ranked_window_uses_cache_and_keeps_history_read_only(tmp_path, monkeypatch, capsys):
    settings = Settings(data_dir=tmp_path / "data", client_id="fixture-client")
    monkeypatch.setattr("spotify_chaos.cli.load_settings", lambda *_: settings)
    monkeypatch.setattr("spotify_chaos.cli.playlist_date", lambda: date(2026, 11, 18))
    auth = Mock()
    auth.authorization_generation.return_value = 123
    monkeypatch.setattr("spotify_chaos.cli.AuthManager", lambda _: auth)

    source = write_history(
        tmp_path,
        [
            extended(
                ts=f"2026-11-{day}T18:20:35Z", spotify_track_uri=f"spotify:track:{letter * 22}"
            )
            for letter, days in (("A", (14, 15, 16)), ("B", (14, 15)), ("C", (14,)))
            for day in days
        ],
    )
    name_only = write_history(
        tmp_path,
        [extended(spotify_track_uri=None, master_metadata_track_name="Different fixture")],
        filename="name-only.json",
    )
    assert main(["history-import", str(source), str(name_only)]) == 0
    capsys.readouterr()
    database = settings.data_dir / "history.sqlite3"
    original = database.read_bytes(), database.stat().st_mtime_ns
    artists = [
        {"id": "X" * 22, "name": "PRIVATE fixture lead"},
        {"id": "Y" * 22, "name": " BLUE OCTOBER "},
    ]
    first, transport, _, _ = client(
        [response(body=track("A", artists=artists, is_playable=True))],
        settings,
        request_budget=1,
    )
    monkeypatch.setattr("spotify_chaos.cli.CatalogClient", lambda *_, **__: first)
    args = ["catalog-verify", "--limit", "2", "--request-budget", "1"]
    assert main(args) == 2
    initial = json.loads(capsys.readouterr().out)
    assert initial["checked"] == 1 and initial["unchecked"] == 1
    assert initial["status"] == "INCOMPLETE"
    assert initial["catalog_status_counts"] == {"EXCLUDED": 1}
    assert initial["catalog_http_attempts"] == transport.get.call_count == 1

    second, transport, _, _ = client(
        [response(body=track("B", is_playable=True))], settings, request_budget=1
    )
    monkeypatch.setattr("spotify_chaos.cli.CatalogClient", lambda *_, **__: second)
    assert main(args) == 0
    captured = capsys.readouterr()
    rerun = json.loads(captured.out)
    assert rerun["catalog_status_counts"] == {"EXCLUDED": 1, "PLAYABLE": 1}
    assert rerun["cooldown_status_counts"] == {"BLOCKED": 1, "CLEAR": 1}
    assert rerun["cache_hits"] == rerun["catalog_http_attempts"] == transport.get.call_count == 1
    assert rerun["playlist_created"] is False
    assert "PRIVATE" not in captured.out + captured.err
    assert ("A" * 22) not in captured.out and ("B" * 22) not in captured.out

    warm, warm_transport, _, _ = client([], settings, request_budget=1)
    monkeypatch.setattr("spotify_chaos.cli.CatalogClient", lambda *_, **__: warm)
    assert main(args) == 0
    warm_report = json.loads(capsys.readouterr().out)
    assert warm_report["catalog_status_counts"] == rerun["catalog_status_counts"]
    assert warm_report["cache_hits"] == 2 and warm_report["catalog_http_attempts"] == 0
    warm_transport.get.assert_not_called()

    auth.authorization_generation.side_effect = [123, 124]
    assert main(args) == 2
    changed = json.loads(capsys.readouterr().out)
    assert changed["checked"] == 0 and "authorization changed" in changed["stop_reason"]
    auth.authorization_generation.side_effect = None

    third, transport, _, _ = client([response(404)], settings, request_budget=1)
    monkeypatch.setattr("spotify_chaos.cli.CatalogClient", lambda *_, **__: third)
    assert main(["catalog-verify", "--offset", "2", "--limit", "2"]) == 0
    remaining = json.loads(capsys.readouterr().out)
    assert remaining["catalog_status_counts"] == {"MISSING_SPOTIFY_ID": 1, "NOT_FOUND": 1}
    assert remaining["cooldown_status_counts"] == {"UNKNOWN": 2}
    assert remaining["catalog_http_attempts"] == transport.get.call_count == 1
    assert original == (database.read_bytes(), database.stat().st_mtime_ns)


@pytest.mark.parametrize(
    "status", ["RESPONSE_UNVERIFIED", "CREDITS_UNVERIFIED", "IDENTITY_UNVERIFIED"]
)
def test_inconclusive_lookups_yield_to_new_candidates_and_can_be_retried(tmp_path, status):
    clock = Mock(return_value=100_000)
    cache = CatalogCache(Settings(data_dir=tmp_path), 1, clock=clock)
    key = "X" * 22
    cache.write(key, TrackLookup(status))
    assert cache.read(key) == TrackLookup(status)
    clock.return_value += 15 * 60
    assert cache.read(key) is None
    assert CatalogProjection(cache).read(key) is None
