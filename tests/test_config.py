import os
from pathlib import Path

import pytest

from spotify_chaos.config import (
    DEFAULT_REDIRECT_URI,
    Settings,
    load_settings,
    normalize_artist_name,
)
from spotify_chaos.errors import ConfigError


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch, tmp_path):
    monkeypatch.setattr(os, "environ", os.environ.copy())
    monkeypatch.chdir(tmp_path)
    for key in (
        "SPOTIFY_CLIENT_ID",
        "SPOTIFY_REDIRECT_URI",
        "SPOTIFY_TOKEN_PATH",
        "SPOTIFY_MARKET",
        "CHAOS_DATA_DIR",
        "CHAOS_LOG_LEVEL",
    ):
        monkeypatch.delenv(key, raising=False)


def test_offline_configuration_needs_no_credentials_or_side_effects(tmp_path):
    settings = load_settings()
    assert settings.redirect_uri == DEFAULT_REDIRECT_URI
    assert settings.token_path == Path("data/token.json")
    assert not (tmp_path / "data").exists()
    with pytest.raises(ConfigError, match="SPOTIFY_CLIENT_ID"):
        settings.validate_for_auth()


def test_dotenv_does_not_override_existing_environment(monkeypatch, tmp_path):
    (tmp_path / ".env").write_text(
        "SPOTIFY_CLIENT_ID=file-value\nCHAOS_LOG_LEVEL=debug\n", encoding="utf-8"
    )
    monkeypatch.setenv("SPOTIFY_CLIENT_ID", "existing-value")
    settings = load_settings()
    assert settings.client_id == "existing-value"
    assert settings.log_level == "DEBUG"
    assert "existing-value" not in repr(settings)


def test_custom_config_preserves_absolute_exclusion(monkeypatch, tmp_path):
    config = tmp_path / "config.toml"
    config.write_text(
        '[chaos]\ndata_dir = "private"\n[spotify]\nmarket = "us"\n[exclusions]\nartists = ["  SOME Artist "]\nartist_ids = ["stable-id"]\n',
        encoding="utf-8",
    )
    settings = load_settings(config_file=config)
    assert settings.market == "US"
    assert settings.token_path == Path("private/token.json")
    assert settings.is_excluded_artist("  bLuE\tOctober  ")
    assert settings.is_excluded_artist("some ARTIST")
    assert settings.is_excluded_artist("renamed artist", "stable-id")
    assert not settings.is_excluded_artist("NOFX")


def test_unicode_artist_normalization():
    assert normalize_artist_name("ＢＬＵＥ  OCTOBER") == "blue october"


@pytest.mark.parametrize(
    "redirect",
    [
        "http://localhost:8765/callback",
        "https://example.com/callback",
        "http://192.168.1.20:8765/callback",
        "http://127.0.0.1/callback",
        "http://127.0.0.1:8765/callback?code=secret",
        "http://user:password@127.0.0.1:8765/callback",
        "http://127.0.0.1:bad/callback",
        "http://127.0.0.1:8765",
        "http://[::1]:8765/callback",
        "http://127.0.0.2:8765/callback",
    ],
)
def test_local_auth_rejects_unsupported_redirects(redirect):
    with pytest.raises(ConfigError):
        Settings(client_id="configured-id", redirect_uri=redirect).validate_for_auth()


@pytest.mark.parametrize("redirect", [DEFAULT_REDIRECT_URI])
def test_local_auth_accepts_explicit_loopback(redirect):
    Settings(client_id="configured-id", redirect_uri=redirect).validate_for_auth()


@pytest.mark.parametrize(
    "content",
    [
        "[spotify]\nmarket = 123\n",
        '[chaos]\nlog_level = "VERBOSE"\n',
        '[exclusions]\nartists = "NOFX"\n',
        'spotify = "bad"\n',
    ],
)
def test_bad_configuration_fails_cleanly(tmp_path, content):
    config = tmp_path / "bad.toml"
    config.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigError):
        load_settings(config_file=config)


def test_syntax_errors_do_not_echo_configuration_contents(tmp_path):
    config = tmp_path / "bad.toml"
    config.write_text('client_secret = "private_value\n', encoding="utf-8")
    with pytest.raises(ConfigError) as error:
        load_settings(config_file=config)
    assert "private_value" not in str(error.value)
