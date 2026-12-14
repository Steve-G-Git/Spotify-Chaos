"""Exercise the public offline CLI with real temporary databases and JSON files."""

import json
import sqlite3
from unittest.mock import patch

import pytest

from spotify_chaos.cli import main
from spotify_chaos.config import Settings


@pytest.fixture
def local_history(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    settings = Settings(data_dir=tmp_path / "data")
    with (
        patch("spotify_chaos.cli.load_settings", return_value=settings),
        patch("spotify_chaos.cli.AuthManager") as auth,
        patch("spotify_chaos.cli.CatalogClient") as catalog,
    ):
        yield tmp_path
        auth.assert_not_called()
        catalog.assert_not_called()


def write_standard(path, artist="Synthetic Artist", title="Synthetic Song"):
    path.write_text(
        json.dumps(
            [
                {
                    "endTime": "2024-04-14 18:20",
                    "artistName": artist,
                    "trackName": title,
                    "msPlayed": 182000,
                }
            ]
        ),
        encoding="utf-8",
    )


def test_history_init_and_status_without_spotify_credentials(local_history, capsys):
    assert main(["history-init"]) == 0
    initialized = json.loads(capsys.readouterr().out)
    assert initialized["schema_version"] == 2
    assert initialized["listening_events"] == 0
    assert initialized["spotify_access"] == "NOT_CONTACTED"
    assert initialized["playlist_created"] is False
    assert (local_history / "data/history.sqlite3").is_file()
    assert main(["history-status"]) == 0
    assert json.loads(capsys.readouterr().out)["listening_events"] == 0


def test_missing_status_does_not_create_database(local_history, capsys):
    assert main(["history-status"]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "BLOCKED"
    assert not (local_history / "data").exists()


def test_import_and_reimport_persist_one_genuine_event(local_history, capsys):
    source = local_history / "StreamingHistory_music_0.json"
    write_standard(source)
    assert main(["history-import", str(source)]) == 0
    imported = json.loads(capsys.readouterr().out)
    assert imported["events_added"] == 1
    assert imported["database"]["listening_events"] == 1
    assert imported["database"]["chaos_appearances"] == 0
    assert imported["playlist_created"] is False
    assert "Synthetic Artist" not in json.dumps(imported)
    assert main(["history-import", str(source)]) == 0
    repeated = json.loads(capsys.readouterr().out)
    assert repeated["events_added"] == 0
    assert repeated["files_already_imported"] == 1
    assert repeated["database"]["listening_events"] == 1


def test_late_invalid_file_rolls_back_the_entire_cli_batch(local_history, capsys):
    valid = local_history / "valid.json"
    invalid = local_history / "invalid.json"
    write_standard(valid)
    invalid.write_text('{"private-example": "DO-NOT-ECHO"}', encoding="utf-8")
    assert main(["history-import", str(valid), str(invalid)]) == 2
    failure = capsys.readouterr()
    assert "DO-NOT-ECHO" not in failure.out + failure.err
    assert json.loads(failure.out)["status"] == "BLOCKED"
    assert main(["history-status"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["listening_events"] == 0
    assert status["imported_files"] == 0


def test_excluded_artist_never_becomes_positive_evidence(local_history, capsys):
    source = local_history / "excluded.json"
    write_standard(source, artist="ＢＬＵＥ  OCTOBER")
    assert main(["history-import", str(source)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["skipped_excluded"] == 1
    assert result["events_added"] == 0
    assert result["database"]["artists"] == 0
    assert result["database"]["eligible_listening_events"] == 0


def test_database_override_does_not_create_default_database(local_history, capsys):
    database = local_history / "private/custom.sqlite3"
    assert main(["history-init", "--database", str(database)]) == 0
    capsys.readouterr()
    assert database.is_file()
    assert not (local_history / "data").exists()


def test_missing_input_does_not_create_database(local_history, capsys):
    assert main(["history-import", str(local_history / "missing.json")]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "BLOCKED"
    assert not (local_history / "data").exists()


def test_empty_array_import_is_a_repeatable_no_event_import(local_history, capsys):
    source = local_history / "empty.json"
    source.write_text("[]", encoding="utf-8")
    assert main(["history-import", str(source)]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["events_added"] == 0
    assert first["files_imported"] == 1
    assert first["database"]["listening_events"] == 0
    assert main(["history-import", str(source)]) == 0
    repeated = json.loads(capsys.readouterr().out)
    assert repeated["files_already_imported"] == 1
    assert repeated["database"]["imported_files"] == 1


def test_long_track_title_survives_import_and_reimport_without_truncation(local_history, capsys):
    source = local_history / "long-title.json"
    title = "T" * 1274
    write_standard(source, title=title)
    assert main(["history-import", str(source)]) == 0
    assert json.loads(capsys.readouterr().out)["events_added"] == 1
    with sqlite3.connect(local_history / "data/history.sqlite3") as database:
        assert database.execute("SELECT name FROM tracks").fetchone() == (title,)
    assert main(["history-import", str(source)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["events_added"] == 0
    assert result["database"]["listening_events"] == 1
