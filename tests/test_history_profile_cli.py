"""Verify the user's offline command, privacy defaults, and read-only database use."""

import hashlib
import json
import sqlite3
from datetime import date
from unittest.mock import patch

import pytest

from spotify_chaos.cli import main
from spotify_chaos.config import Settings

PRIVATE_ARTIST = "PRIVATE Synthetic Artist"
PRIVATE_TRACK = "PRIVATE Synthetic Track"


@pytest.fixture
def local_profile(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    settings = Settings(client_id="PRIVATE-CLIENT-ID", data_dir=tmp_path / "data")
    with (
        patch("spotify_chaos.cli.load_settings", return_value=settings),
        patch("spotify_chaos.cli.playlist_date", return_value=date(2026, 11, 17)),
        patch("spotify_chaos.cli.AuthManager") as auth,
        patch("spotify_chaos.cli.CatalogClient") as catalog,
    ):
        yield tmp_path
        auth.assert_not_called()
        catalog.assert_not_called()


def import_evidence(root, capsys):
    rows = [
        {
            "endTime": timestamp,
            "artistName": PRIVATE_ARTIST,
            "trackName": PRIVATE_TRACK,
            "msPlayed": milliseconds,
        }
        for timestamp, milliseconds in (
            ("2026-11-16 18:00", 0),
            ("2026-11-16 18:01", 29999),
            ("2026-11-16 18:02", 30000),
            ("2025-01-01 00:00", 60000),
        )
    ]
    source = root / "synthetic.json"
    source.write_text(json.dumps(rows), encoding="utf-8")
    assert main(["history-import", str(source)]) == 0
    capsys.readouterr()
    return root / "data/history.sqlite3"


def test_default_profile_is_counts_only_and_leaves_database_untouched(local_profile, capsys):
    database = import_evidence(local_profile, capsys)
    before = (hashlib.sha256(database.read_bytes()).digest(), database.stat().st_mtime_ns)
    before_files = set(database.parent.iterdir())
    assert main(["history-profile"]) == 0
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert result["mode"] == "HISTORY_PROFILE"
    assert result["options"]["as_of"] == "2026-11-17"
    assert result["options"]["recent_start_date"] == "2026-08-20"
    assert result["options"]["recent_days"] == 90
    assert result["options"]["min_listen_seconds"] == 30
    assert result["options"]["details_included"] is False
    assert result["counts"]["total_stored_events"] == 4
    assert result["counts"]["qualifying_events"] == 2
    assert result["counts"]["recent_qualifying_events"] == 1
    assert result["counts"]["older_qualifying_events"] == 1
    assert result["counts"]["zero_duration_events"] == 1
    assert result["counts"]["short_events"] == 1
    assert result["spotify_access"] == "NOT_CONTACTED"
    assert result["playlist_created"] is False
    assert "top_artists" not in result
    assert PRIVATE_ARTIST not in captured.out + captured.err
    assert PRIVATE_TRACK not in captured.out + captured.err
    assert "PRIVATE-CLIENT-ID" not in captured.out + captured.err
    assert before == (hashlib.sha256(database.read_bytes()).digest(), database.stat().st_mtime_ns)
    assert before_files == set(database.parent.iterdir())


def test_explicit_details_and_custom_threshold_reach_the_profile(local_profile, capsys):
    import_evidence(local_profile, capsys)
    assert (
        main(
            [
                "history-profile",
                "--details",
                "--as-of",
                "2026-11-17",
                "--recent-days",
                "7",
                "--min-listen-seconds",
                "31",
                "--limit",
                "1",
            ]
        )
        == 0
    )
    captured = capsys.readouterr()
    result = json.loads(captured.out)
    assert result["options"]["details_included"] is True
    assert result["options"]["recent_days"] == 7
    assert result["options"]["min_listen_seconds"] == 31
    assert result["counts"]["qualifying_events"] == 1
    assert result["counts"]["recent_qualifying_events"] == 0
    assert PRIVATE_ARTIST in captured.out
    assert PRIVATE_TRACK in captured.out
    assert len(result["top_tracks"]) == 1
    assert "PRIVATE-CLIENT-ID" not in captured.out


def test_historical_as_of_excludes_later_listening(local_profile, capsys):
    import_evidence(local_profile, capsys)
    assert main(["history-profile", "--as-of", "2025-01-01"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["counts"]["total_stored_events"] == 4
    assert result["counts"]["events_after_as_of"] == 3
    assert result["counts"]["eligible_events"] == 1
    assert result["counts"]["qualifying_events"] == 1


def test_missing_database_profile_does_not_create_directories(local_profile, capsys):
    assert main(["history-profile"]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "BLOCKED"
    assert not (local_profile / "data").exists()


def test_existing_empty_database_profiles_with_zero_counts(local_profile, capsys):
    assert main(["history-init"]) == 0
    capsys.readouterr()
    assert main(["history-profile"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["counts"]["total_stored_events"] == 0
    assert result["counts"]["qualifying_events"] == 0


def test_profile_database_override_stays_read_only(local_profile, capsys):
    database = local_profile / "alternate.sqlite3"
    assert main(["history-init", "--database", str(database)]) == 0
    capsys.readouterr()
    before = database.read_bytes()
    assert main(["history-profile", "--database", str(database)]) == 0
    assert json.loads(capsys.readouterr().out)["counts"]["total_stored_events"] == 0
    assert database.read_bytes() == before
    assert not (local_profile / "data").exists()


def test_future_schema_is_blocked_without_echoing_private_path(local_profile, capsys):
    database = local_profile / "PRIVATE-DATABASE.sqlite3"
    assert main(["history-init", "--database", str(database)]) == 0
    capsys.readouterr()
    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA user_version = 999")
    before = database.read_bytes()
    assert main(["history-profile", "--database", str(database)]) == 2
    captured = capsys.readouterr()
    assert json.loads(captured.out)["status"] == "BLOCKED"
    assert "PRIVATE-DATABASE" not in captured.out + captured.err
    assert database.read_bytes() == before


@pytest.mark.parametrize(
    "arguments",
    [
        ["--recent-days", "0"],
        ["--recent-days", "36501"],
        ["--min-listen-seconds", "0"],
        ["--min-listen-seconds", "86401"],
        ["--limit", "0"],
        ["--limit", "101"],
        ["--limit", "not-an-integer"],
        ["--as-of", "2026-02-30"],
        ["--as-of", "20261117"],
    ],
)
def test_invalid_profile_options_fail_before_any_database_creation(local_profile, arguments):
    with pytest.raises(SystemExit) as error:
        main(["history-profile", *arguments])
    assert error.value.code == 2
    assert not (local_profile / "data").exists()
