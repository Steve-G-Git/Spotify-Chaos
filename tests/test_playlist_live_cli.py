import json
from datetime import date
from pathlib import Path
from unittest.mock import Mock

import pytest

from spotify_chaos import cli
from spotify_chaos.config import Settings
from spotify_chaos.cooldowns import CooldownIndex
from spotify_chaos.playlist_plan import demo_pool, select_plan
from spotify_chaos.playlist_publication import Publication
from spotify_chaos.publication_journal import PublicationJournal

RUN_KEY = "first-live-test"
NAME = "Spotify Chaos 2.0 Live Test"
PLAYLIST_ID = "P" * 22
TARGET_DATE = date(2026, 11, 19)
LIVE_ARGS = [
    "playlist-live-test",
    "--curation",
    "private/playlist-curation.toml",
    "--as-of",
    "2026-11-18",
    "--target-date",
    "2026-11-19",
]


def test_public_authorization_uses_its_own_token_and_public_scope(tmp_path, monkeypatch, capsys):
    catalog_token = tmp_path / "catalog-token.json"
    hidden_token = tmp_path / "playlist-test-token.json"
    settings = Settings(client_id="fixture-client-id", data_dir=tmp_path, token_path=catalog_token)
    catalog_token.write_text("catalog fixture")
    hidden_token.write_text("hidden fixture")
    auth = Mock()
    monkeypatch.setattr(cli, "load_settings", lambda *_: settings)
    monkeypatch.setattr(cli, "AuthManager", auth)

    assert cli.main(["playlist-test-auth", "--public", "--no-browser", "--timeout", "60"]) == 0
    assert auth.call_args.args[0].token_path == tmp_path / "playlist-public-token.json"
    assert set(auth.call_args.kwargs["scopes"]) == {
        "playlist-modify-public",
        "user-library-modify",
        "user-library-read",
        "user-read-private",
    }
    auth.return_value.authorize.assert_called_once_with(open_browser=False, timeout=60)
    assert catalog_token.read_text() == "catalog fixture"
    assert hidden_token.read_text() == "hidden fixture"
    assert capsys.readouterr().out.strip() == "Public playlist authorization saved separately."


@pytest.fixture
def live_cli(tmp_path, monkeypatch):
    settings = Settings(
        client_id="fixture-client-id",
        data_dir=tmp_path / "data",
        token_path=tmp_path / "catalog-token.json",
    )
    settings.token_path.write_text("existing read-only token", encoding="utf-8")
    catalog_auth = Mock()
    live_auth = Mock()

    def build_auth(auth_settings, **kwargs):
        if auth_settings.token_path == settings.token_path:
            return catalog_auth
        assert auth_settings.token_path == settings.data_dir / "playlist-test-token.json"
        return live_auth

    auth = Mock(side_effect=build_auth)
    cooldowns = CooldownIndex((), settings, target_date=TARGET_DATE, policy=settings.cooldowns)
    prepare = Mock(return_value=(demo_pool(), cooldowns, {}))
    published = Publication("VERIFIED", "complete", PLAYLIST_ID, 90)
    publish = Mock(return_value=published)
    recover = Mock(return_value=published)

    for name, replacement in (
        ("load_settings", Mock(return_value=settings)),
        ("AuthManager", auth),
        ("_prepare_playlist_pool", prepare),
        ("publish_spotify_plan", publish),
        ("recover_spotify_plan", recover),
    ):
        monkeypatch.setattr(cli, name, replacement)

    return settings, auth, catalog_auth, live_auth, prepare, publish, recover


def test_live_authorization_uses_separate_scoped_token(live_cli, capsys):
    settings, auth, catalog_auth, live_auth, prepare, publish, recover = live_cli

    assert cli.main(["playlist-test-auth", "--no-browser", "--timeout", "60"]) == 0

    live_auth.authorize.assert_called_once_with(open_browser=False, timeout=60)
    catalog_auth.authorize.assert_not_called()
    scoped_settings = auth.call_args.args[0]
    assert scoped_settings.token_path == settings.data_dir / "playlist-test-token.json"
    assert scoped_settings.client_id == settings.client_id
    assert set(auth.call_args.kwargs["scopes"]) == {
        "playlist-modify-private",
        "playlist-read-private",
        "user-library-modify",
        "user-library-read",
        "user-read-private",
    }
    assert settings.token_path.read_text(encoding="utf-8") == "existing read-only token"
    assert "fixture-client-id" not in capsys.readouterr().out
    prepare.assert_not_called()
    publish.assert_not_called()
    recover.assert_not_called()

    auth.reset_mock()
    assert cli.main(["auth", "--no-browser", "--timeout", "60"]) == 0
    catalog_auth.authorize.assert_called_once_with(open_browser=False, timeout=60)
    assert auth.call_args.args[0] == settings
    assert not auth.call_args.kwargs.get("scopes")


def test_live_cli_validates_cache_only_pool_before_publication(live_cli, capsys):
    settings, _, catalog_auth, live_auth, prepare, publish, recover = live_cli
    pool, cooldowns, _ = prepare.return_value

    assert cli.main(LIVE_ARGS) == 0

    options, pool_settings, pool_auth = prepare.call_args.args
    assert options.curation == Path("private/playlist-curation.toml")
    assert options.as_of == date(2026, 11, 18)
    assert options.target_date == TARGET_DATE
    assert options.request_budget == 0
    assert pool_settings == settings
    assert pool_auth is catalog_auth
    publish.assert_called_once()
    assert publish.call_args.args == (
        select_plan(pool, cooldowns),
        pool,
        cooldowns,
        NAME,
    )
    assert publish.call_args.kwargs["auth"] is live_auth
    assert publish.call_args.kwargs["run_key"] == RUN_KEY
    assert publish.call_args.kwargs["journal"].path == (
        settings.data_dir / "playlist-test-publication.sqlite3"
    )
    recover.assert_not_called()
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "VERIFIED"
    assert report["verified_tracks"] == 90
    assert report["playlist_id"] == PLAYLIST_ID


def test_insufficient_live_pool_never_attempts_publication(live_cli, capsys):
    settings, _, _, _, prepare, publish, recover = live_cli
    _, cooldowns, report = prepare.return_value
    prepare.return_value = ((), cooldowns, report)

    assert cli.main(LIVE_ARGS) == 2

    assert json.loads(capsys.readouterr().out)["status"] == "BLOCKED"
    prepare.assert_called_once()
    publish.assert_not_called()
    recover.assert_not_called()
    assert not (settings.data_dir / "playlist-test-publication.sqlite3").exists()


def test_existing_intent_uses_recovery_without_curation_or_cache(live_cli, capsys):
    settings, _, _, live_auth, prepare, publish, recover = live_cli
    pool, cooldowns, _ = prepare.return_value
    db_path = settings.data_dir / "playlist-test-publication.sqlite3"
    old_journal = PublicationJournal(db_path)
    intent, created = old_journal.claim(
        RUN_KEY, NAME, "fixture-user", "fixture-account", select_plan(pool, cooldowns)
    )
    assert created and intent is not None
    old_journal.advance(intent, "upload_requested", PLAYLIST_ID)

    assert cli.main(["playlist-live-test"]) == 0

    recover.assert_called_once()
    assert recover.call_args.kwargs["auth"] is live_auth
    assert recover.call_args.kwargs["journal"].path == db_path
    assert recover.call_args.kwargs["run_key"] == RUN_KEY
    prepare.assert_not_called()
    publish.assert_not_called()
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "VERIFIED"
    assert report["verified_tracks"] == 90


def test_new_live_test_without_selection_inputs_is_blocked(live_cli, capsys):
    _, _, _, _, prepare, publish, recover = live_cli

    assert cli.main(["playlist-live-test"]) == 2

    assert json.loads(capsys.readouterr().out)["status"] == "BLOCKED"
    prepare.assert_not_called()
    publish.assert_not_called()
    recover.assert_not_called()
