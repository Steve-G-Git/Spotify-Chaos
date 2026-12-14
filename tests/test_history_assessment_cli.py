import hashlib
import json
import sqlite3
from datetime import date
from unittest.mock import patch

import pytest

import spotify_chaos.history as history_module
from spotify_chaos.cli import main
from spotify_chaos.config import Settings


@pytest.fixture
def local_assessment(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    settings = Settings(data_dir=tmp_path / "data")
    with (
        patch("spotify_chaos.cli.load_settings", return_value=settings),
        patch("spotify_chaos.cli.playlist_date", return_value=date(2026, 11, 17)),
        patch("spotify_chaos.cli.AuthManager") as auth,
        patch("spotify_chaos.cli.CatalogClient") as catalog,
    ):
        yield tmp_path
        auth.assert_not_called()
        catalog.assert_not_called()


def import_history(root, capsys):
    source = root / "synthetic.json"
    source.write_text(
        json.dumps(
            [
                {
                    "endTime": day + " 18:00",
                    "artistName": "PRIVATE Artist",
                    "trackName": "PRIVATE Track",
                    "msPlayed": 60000,
                }
                for day in ("2026-11-14", "2026-11-15", "2026-11-16")
            ]
        ),
        encoding="utf-8",
    )
    assert main(["history-import", str(source)]) == 0
    capsys.readouterr()
    return root / "data/history.sqlite3"


def test_assessment_is_private_readonly_and_reports_incomplete_credits(local_assessment, capsys):
    database = import_history(local_assessment, capsys)
    before = (hashlib.sha256(database.read_bytes()).digest(), database.stat().st_mtime_ns)
    assert main(["history-assess"]) == 0
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert report["mode"] == "HISTORY_ASSESS"
    assert report["options"]["as_of"] == "2026-11-17"
    assert report["options"]["target_date"] == "2026-11-18"
    assert report["counts"]["track_buckets"]["recent_familiar_evidence"] == 1
    assert report["counts"]["artist_buckets"]["recent_familiar_evidence"] == 1
    assert report["cooldowns"]["recorded_appearances"] == 0
    assert report["cooldowns"]["status_counts"] == {"CLEAR": 0, "BLOCKED": 0, "UNKNOWN": 1}
    assert report["cooldowns"]["known_history_clear_tracks"] == 1
    assert report["spotify_access"] == "NOT_CONTACTED" and not report["playlist_created"]
    assert "PRIVATE" not in captured.out + captured.err
    assert "track_evidence" not in report and "artist_evidence" not in report
    assert before == (hashlib.sha256(database.read_bytes()).digest(), database.stat().st_mtime_ns)


def test_details_explain_score_components_without_promising_selection(local_assessment, capsys):
    import_history(local_assessment, capsys)
    assert main(["history-assess", "--details", "--limit", "1"]) == 0
    report = json.loads(capsys.readouterr().out)
    detail = report["track_evidence"][0]
    assert detail["track_name"] == "PRIVATE Track"
    assert detail["score"] == 48
    assert detail["components"] == {"repeat_points": 12, "day_points": 18, "recent_points": 18}
    assert detail["cooldown"]["status"] == "UNKNOWN"
    assert "CANDIDATE_CREDITS_UNVERIFIED" in detail["cooldown"]["uncertainty_reasons"]


def test_cli_overrides_change_evidence_rules_and_cooldown_policy(local_assessment, capsys):
    import_history(local_assessment, capsys)
    assert (
        main(
            [
                "history-assess",
                "--min-plays",
                "4",
                "--min-days",
                "2",
                "--min-recent-plays",
                "2",
                "--artist-days",
                "0",
                "--track-days",
                "0",
            ]
        )
        == 0
    )
    report = json.loads(capsys.readouterr().out)
    assert report["counts"]["track_buckets"]["limited_evidence"] == 1
    assert report["options"]["cooldown_policy"] == {"artist_days": 0, "track_days": 0}


def test_assessment_empty_and_missing_database_do_not_invent_evidence(local_assessment, capsys):
    assert main(["history-assess"]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "BLOCKED"
    assert not (local_assessment / "data").exists()
    assert main(["history-init"]) == 0
    capsys.readouterr()
    assert main(["history-assess"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["counts"]["total_stored_events"] == 0
    assert report["cooldowns"]["candidate_tracks_checked"] == 0


@pytest.mark.parametrize("target", ["2026-11-17", "2026-11-16"])
def test_target_cannot_use_same_or_earlier_day_than_listening_cutoff(
    local_assessment, capsys, target
):
    database = import_history(local_assessment, capsys)
    before = database.read_bytes()
    assert main(["history-assess", "--target-date", target]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "BLOCKED"
    assert database.read_bytes() == before


def test_backup_command_preserves_source_and_refuses_existing_destination(local_assessment, capsys):
    database = import_history(local_assessment, capsys)
    before = database.read_bytes()
    destination = local_assessment / "backups/history.sqlite3"
    assert main(["history-backup", str(destination)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["backup_created"] is True and report["schema_version"] == 2
    assert database.read_bytes() == before
    with sqlite3.connect(destination) as connection:
        assert connection.execute("SELECT count(*) FROM listening_events").fetchone()[0] == 3
    backup = destination.read_bytes()
    assert main(["history-backup", str(destination)]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "BLOCKED"
    assert destination.read_bytes() == backup


def test_real_toml_and_cli_precedence_also_apply_to_history_profile(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    source = tmp_path / "rules.toml"
    source.write_text(
        "[familiarity]\nmin_listen_seconds=60\nrecent_days=45\nmin_qualifying_plays=5\n"
        "[cooldowns]\nartist_days=14\ntrack_days=60\n",
        encoding="utf-8",
    )
    assert main(["--config", str(source), "history-init"]) == 0
    capsys.readouterr()
    assert (
        main(
            ["--config", str(source), "history-assess", "--as-of", "2026-11-17", "--min-plays", "4"]
        )
        == 0
    )
    report = json.loads(capsys.readouterr().out)
    assert report["options"]["familiarity_policy"]["min_qualifying_plays"] == 4
    assert report["options"]["familiarity_policy"]["recent_days"] == 45
    assert report["options"]["cooldown_policy"]["artist_days"] == 14
    assert main(["--config", str(source), "history-profile", "--as-of", "2026-11-17"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["options"]["min_listen_seconds"] == 60 and report["options"]["recent_days"] == 45


def test_old_schema_import_requires_explicit_backup_then_migration(
    local_assessment, capsys, monkeypatch
):
    with monkeypatch.context() as legacy:
        legacy.setattr(history_module, "SCHEMA_VERSION", 1)
        database = import_history(local_assessment, capsys)
    before = database.read_bytes()
    source = local_assessment / "synthetic.json"
    assert main(["history-import", str(source)]) == 2
    failure = json.loads(capsys.readouterr().out)
    assert failure["status"] == "BLOCKED" and "history-backup" in failure["error"]
    assert database.read_bytes() == before
    assert main(["history-backup", str(local_assessment / "before-v2.sqlite3")]) == 0
    assert json.loads(capsys.readouterr().out)["schema_version"] == 1
    assert main(["history-init"]) == 0
    migrated = json.loads(capsys.readouterr().out)
    assert migrated["schema_version"] == 2 and migrated["listening_events"] == 3
    assert main(["history-import", str(source)]) == 0
    assert json.loads(capsys.readouterr().out)["events_added"] == 0
