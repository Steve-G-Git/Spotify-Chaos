import json
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest
from test_publication_recovery import PLAYLIST_ID, SpotifyFixture

from spotify_chaos import cli
from spotify_chaos.clock import playlist_name
from spotify_chaos.config import Settings
from spotify_chaos.cooldowns import CooldownIndex
from spotify_chaos.history import HistoryStore
from spotify_chaos.playlist_daily import daily_run_key
from spotify_chaos.playlist_plan import demo_pool, select_plan
from spotify_chaos.publication_journal import JournalError, PublicationJournal, daily_publish_lock

TARGET = date(2026, 11, 19)
CURATION = Path("private/playlist-curation.toml")


@pytest.fixture
def daily_publish(tmp_path, monkeypatch):
    settings = Settings(client_id="fixture-client-id", data_dir=tmp_path / "data")
    catalog_auth = Mock()
    live_auth = Mock()
    scoped_auth = Mock(return_value=live_auth)
    today = Mock(return_value=TARGET)
    cooldowns = CooldownIndex((), settings, target_date=TARGET, policy=settings.cooldowns)
    prepare = Mock(return_value=(demo_pool(), cooldowns, {}))
    spotify = SpotifyFixture(playlist_name(TARGET))
    transport = Mock(return_value=spotify.client)
    for name, replacement in (
        ("load_settings", Mock(return_value=settings)),
        ("playlist_date", today),
        ("AuthManager", Mock(return_value=catalog_auth)),
        ("_playlist_test_auth", scoped_auth),
        ("_prepare_playlist_pool", prepare),
        ("PlaylistHTTP", transport),
    ):
        monkeypatch.setattr(cli, name, replacement)
    return settings, today, prepare, spotify, transport


@pytest.mark.parametrize("profile_public", [False, True], ids=["hidden", "public"])
def test_daily_publish_persists_verified_appearances_and_recovers_without_pool(
    daily_publish, capsys, profile_public
):
    settings, today, prepare, spotify, transport = daily_publish
    history_path = settings.data_dir / "history.sqlite3"
    journal = PublicationJournal(settings.data_dir / "daily-publication.sqlite3")
    with HistoryStore(history_path, settings) as store:
        store.initialize(allow_migration=False)
    args = [
        "playlist-daily-publish",
        "--target-date",
        TARGET.isoformat(),
    ]

    def playlist_with_visibility(method, path, params, body):
        if (method, path) != ("POST", "/me/playlists"):
            return spotify.request(method, path, params, body)
        assert body["public"] is profile_public
        reply = spotify.request(method, path, params, body | {"public": False})
        spotify.playlists[-1]["public"] = profile_public
        return reply

    spotify.client.side_effect = playlist_with_visibility
    visibility_args = ["--public"] if profile_public else []

    assert (
        cli.main(
            [
                *args,
                *visibility_args,
                "--curation",
                str(CURATION),
                "--depth",
                "3",
                "--history-depth",
                "12",
                "--diversify-history",
            ]
        )
        == 0
    )

    first = json.loads(capsys.readouterr().out)
    assert first["mode"] == "PLAYLIST_DAILY_PUBLISH"
    assert first["target_date"] == TARGET.isoformat()
    assert first["run_key"] == daily_run_key(TARGET)
    assert first["recovery_only"] is False
    assert (first["status"], first["stage"], first["playlist_id"], first["verified_tracks"]) == (
        "VERIFIED",
        "complete",
        PLAYLIST_ID,
        90,
    )
    assert first["profile_public"] is profile_public
    assert first["library_saved"] is True
    prepare.assert_called_once()
    options = prepare.call_args.args[0]
    assert options.curation == CURATION
    assert options.database is None
    assert options.target_date == TARGET
    assert options.as_of == TARGET - timedelta(days=1)
    assert options.request_budget == 0
    assert options.depth == 3
    assert options.history_depth == 12
    assert options.diversify_history is True
    cli._playlist_test_auth.assert_called_once_with(settings, public=profile_public)
    transport.assert_called_once()
    assert transport.call_args.args[0] is cli._playlist_test_auth.return_value
    assert transport.call_args.kwargs.get("profile_public", False) is profile_public
    assert [call.args[:2] for call in spotify.client.call_args_list if call.args[0] != "GET"] == [
        ("POST", "/me/playlists"),
        ("POST", f"/playlists/{PLAYLIST_ID}/items"),
        ("PUT", "/me/library"),
    ]

    saved = journal.load(daily_run_key(TARGET))
    assert saved.intent.playlist_id == PLAYLIST_ID
    assert saved.profile_public is profile_public
    assert len(saved.track_identities) == 90
    with HistoryStore(history_path, settings, read_only=True) as store:
        store.initialize(allow_migration=False)
        appearances = list(store.iter_chaos_appearances())
        assert len(appearances) == 90
        assert all(item.track.credits_verified for item in appearances)
        assert not list(store.iter_listening_evidence())

    today.return_value = TARGET + timedelta(days=1)
    spotify.client.reset_mock()
    prepare.reset_mock()
    cli._playlist_test_auth.reset_mock()
    transport.reset_mock()
    assert cli.main(args) == 0

    second = json.loads(capsys.readouterr().out)
    assert second == (first | {"recovery_only": True})
    prepare.assert_not_called()
    cli._playlist_test_auth.assert_called_once_with(settings, public=profile_public)
    transport.assert_called_once()
    assert transport.call_args.kwargs.get("profile_public", False) is profile_public
    assert spotify.client.call_args_list
    assert all(call.args[0] == "GET" for call in spotify.client.call_args_list)
    assert len(spotify.playlists) == 1
    with HistoryStore(history_path, settings, read_only=True) as store:
        store.initialize(allow_migration=False)
        assert list(store.iter_chaos_appearances()) == appearances


def test_public_option_cannot_change_a_saved_hidden_intent(daily_publish, capsys):
    settings, _, prepare, spotify, transport = daily_publish
    with HistoryStore(settings.data_dir / "history.sqlite3", settings) as store:
        store.initialize(allow_migration=False)
    journal = PublicationJournal(settings.data_dir / "daily-publication.sqlite3")
    pool, cooldowns, _ = prepare.return_value
    key = daily_run_key(TARGET)
    _, fresh = journal.claim(
        key,
        spotify.name,
        spotify.account["id"],
        spotify.account["account_id"],
        select_plan(pool, cooldowns),
    )
    assert fresh
    before = journal.path.read_bytes()

    assert (
        cli.main(["playlist-daily-publish", "--target-date", TARGET.isoformat(), "--public"]) == 2
    )

    assert json.loads(capsys.readouterr().out)["status"] == "BLOCKED"
    assert journal.path.read_bytes() == before
    assert journal.load(key).profile_public is False
    prepare.assert_not_called()
    cli._playlist_test_auth.assert_not_called()
    transport.assert_not_called()
    spotify.client.assert_not_called()


@pytest.mark.parametrize(
    ("day_offset", "history_state"),
    [(-1, "initialized"), (1, "initialized"), (0, "missing"), (0, "blank")],
)
def test_fresh_daily_publish_requires_today_and_initialized_history(
    daily_publish, capsys, day_offset, history_state
):
    settings, _, prepare, spotify, transport = daily_publish
    history_path = settings.data_dir / "history.sqlite3"
    if history_state == "initialized":
        with HistoryStore(history_path, settings) as store:
            store.initialize(allow_migration=False)
    elif history_state == "blank":
        history_path.parent.mkdir()
        history_path.touch()
    original = history_path.read_bytes() if history_path.exists() else None
    target = TARGET + timedelta(days=day_offset)
    args = [
        "playlist-daily-publish",
        "--target-date",
        target.isoformat(),
        "--curation",
        str(CURATION),
    ]

    assert cli.main(args) == 2

    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "BLOCKED"
    transport.assert_not_called()
    spotify.client.assert_not_called()
    if day_offset:
        prepare.assert_not_called()
    assert not (settings.data_dir / "daily-publication.sqlite3").exists()
    assert (history_path.read_bytes() if history_path.exists() else None) == original


def test_daily_publish_serializes_writers_in_the_data_directory(daily_publish, capsys):
    settings, _, prepare, spotify, transport = daily_publish
    with HistoryStore(settings.data_dir / "history.sqlite3", settings) as store:
        store.initialize(allow_migration=False)
    args = [
        "playlist-daily-publish",
        "--target-date",
        TARGET.isoformat(),
        "--curation",
        str(CURATION),
    ]

    with daily_publish_lock(settings.data_dir):
        assert cli.main(args) == 2

    blocked = json.loads(capsys.readouterr().out)
    assert blocked["status"] == "BLOCKED"
    assert "Another daily publication" in blocked["error"]
    prepare.assert_not_called()
    transport.assert_not_called()
    spotify.client.assert_not_called()
    assert not (settings.data_dir / "daily-publication.sqlite3").exists()

    def request(method, path, params, body):
        if (method, path) == ("POST", "/me/playlists"):
            with (
                pytest.raises(JournalError, match="Another daily publication"),
                daily_publish_lock(settings.data_dir),
            ):
                pytest.fail("The daily command did not hold the lock during publication")
        return spotify.request(method, path, params, body)

    spotify.client.side_effect = request
    assert cli.main(args) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "VERIFIED"
    with daily_publish_lock(settings.data_dir):
        assert len(spotify.playlists) == 1
