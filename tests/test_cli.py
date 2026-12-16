import json
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from spotify_chaos import cli
from spotify_chaos.cli import main
from spotify_chaos.clock import DENVER
from spotify_chaos.config import Settings


def test_check_never_creates_auth_or_network_and_does_not_require_credentials(capsys):
    with (
        patch("spotify_chaos.cli.load_settings", return_value=Settings()),
        patch("spotify_chaos.cli.AuthManager") as auth,
    ):
        assert main(["check"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["mode"] == "OFFLINE_CHECK"
    assert result["blue_october_excluded"] is True
    assert result["spotify_access"] == "NOT_TESTED"
    assert result["playlist_writes_available"] is True
    assert result["publication_mode"] == "manual"
    auth.assert_not_called()


def test_catalog_check_without_client_id_is_blocked(capsys):
    with (
        patch("spotify_chaos.cli.load_settings", return_value=Settings()),
        patch("spotify_chaos.cli.AuthManager") as auth,
    ):
        assert main(["catalog-check"]) == 2
    assert json.loads(capsys.readouterr().out)["status"] == "BLOCKED"
    auth.assert_not_called()


def test_scheduled_cli_uses_project_python_and_logs_verified_result(tmp_path, monkeypatch, capsys):
    settings = Settings(data_dir=tmp_path)
    monkeypatch.setattr(cli, "load_settings", lambda *_: settings)
    times = iter(
        (datetime(2026, 11, 23, 4, 20, tzinfo=DENVER), datetime(2026, 11, 23, 4, 23, tzinfo=DENVER))
    )
    monkeypatch.setattr(cli, "denver_now", lambda: next(times))

    curation = "private/playlist-curation.public-labeled.toml"
    target = "2026-11-23"
    target_args = ["--target-date", target, "--curation", str(Path(curation))]
    policy_args = [
        "--depth",
        "3",
        "--history-depth",
        "12",
        "--diversify-history",
        "--skip-blocked-discovery-tracks",
        "--prioritize-history-by-cooldown",
        "--use-catalog-reserve",
    ]
    prefix = [cli.sys.executable, "-m", "spotify_chaos", "--config", "custom.toml"]
    checked_commands = []

    def child(command, **options):
        assert command[: len(prefix)] == prefix
        assert options["stdin"] == cli.subprocess.DEVNULL
        subcommand, *args = command[len(prefix) :]
        checked_commands.append(subcommand)
        if subcommand == "playlist-daily-dry-run":
            assert args == [*target_args, *policy_args]
            result = {"mode": "PLAYLIST_DAILY_DRY_RUN", "status": "VALIDATED", "track_count": 90}
        else:
            assert subcommand == "playlist-daily-publish"
            assert args == [*target_args, *policy_args, "--public"]
            result = {
                "mode": "PLAYLIST_DAILY_PUBLISH",
                "status": "VERIFIED",
                "verified_tracks": 90,
                "profile_public": True,
                "library_saved": True,
            }
        return cli.subprocess.CompletedProcess(
            command, 0, json.dumps(result | {"target_date": target}), "private stderr"
        )

    monkeypatch.setattr(cli.subprocess, "run", child)
    assert main(["--config", "custom.toml", "playlist-scheduled-run", "--curation", curation]) == 0
    result = json.loads(capsys.readouterr().out)
    assert checked_commands == ["playlist-daily-dry-run", "playlist-daily-publish"]
    assert result["status"] == "VERIFIED"
    assert result["profile_public"] is True
    assert result["started_at"] == "2026-11-23T04:20:00-07:00"
    assert result["finished_at"] == "2026-11-23T04:23:00-07:00"
    record = tmp_path / "scheduled-runs" / f"{target}.jsonl"
    assert json.loads(record.read_text(encoding="utf-8")) == result
    assert "private stderr" not in record.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("client_id", "curation_text", "diagnostic"),
    [
        ("", None, "Set SPOTIFY_CLIENT_ID in your local .env before authorizing Spotify"),
        (
            "fixture-client-id",
            None,
            "Cannot read the local curation TOML file. Check its path, permissions, and TOML syntax.",
        ),
        (
            "fixture-client-id",
            "[incorrect_section]\n",
            "Use track_genres, artist_genres, and discoveries tables.",
        ),
        (
            "fixture-client-id",
            "[discoveries]\n",
            "Cannot open local history database; check its path and permissions.",
        ),
    ],
    ids=["missing-client-id", "unreadable-curation", "unknown-curation-table", "missing-history"],
)
def test_scheduled_cli_logs_actionable_local_setup_error(
    tmp_path, monkeypatch, capsys, client_id, curation_text, diagnostic
):
    env_file = tmp_path / ".env"
    env_file.write_text("", encoding="utf-8")
    data_dir = tmp_path / "data"
    monkeypatch.setenv("CHAOS_DATA_DIR", str(data_dir))
    monkeypatch.setenv("SPOTIFY_CLIENT_ID", client_id)
    monkeypatch.setenv("SPOTIFY_REDIRECT_URI", "http://127.0.0.1:8765/callback")
    monkeypatch.setattr(cli, "denver_now", lambda: datetime(2026, 12, 16, 4, 20, tzinfo=DENVER))
    curation = tmp_path / "private-curation-location" / "curation.toml"
    if curation_text is not None:
        curation.parent.mkdir()
        curation.write_text(curation_text, encoding="utf-8")

    assert (
        main(
            [
                "--env-file",
                str(env_file),
                "playlist-scheduled-run",
                "--curation",
                str(curation),
                "--request-budget",
                "0",
            ]
        )
        == 2
    )
    output = capsys.readouterr().out
    result = json.loads(output)
    assert (result["status"], result["stage"], result["failure_kind"]) == (
        "BLOCKED",
        "dry_run",
        "local_error",
    )
    assert result["diagnostic"] == diagnostic
    assert result["stop_reason"] == "The dry run could not complete."
    assert result["catalog_http_attempts"] == 0
    assert "private-curation-location" not in output
    assert not (data_dir / "history.sqlite3").exists()
    log = data_dir / "scheduled-runs" / "2026-12-16.jsonl"
    assert json.loads(log.read_text(encoding="utf-8")) == result


def test_scheduled_cli_distinguishes_catalog_process_timeout(tmp_path, monkeypatch, capsys):
    settings = Settings(data_dir=tmp_path)
    monkeypatch.setattr(cli, "load_settings", lambda *_: settings)
    monkeypatch.setattr(cli, "denver_now", lambda: datetime(2026, 11, 24, 11, 20, tzinfo=UTC))
    checked_commands = []

    def child(command, **options):
        subcommand = command[3]
        checked_commands.append(subcommand)
        if subcommand == "playlist-pool":
            raise cli.subprocess.TimeoutExpired(
                command, options["timeout"], stderr="private stderr"
            )
        assert subcommand == "playlist-daily-dry-run"
        result = {
            "mode": "PLAYLIST_DAILY_DRY_RUN",
            "status": "BLOCKED",
            "target_date": "2026-11-24",
            "category_status_counts": {"wildcards": {"CACHE_MISS": 5}},
        }
        return cli.subprocess.CompletedProcess(command, 2, json.dumps(result), "private stderr")

    monkeypatch.setattr(cli.subprocess, "run", child)
    assert main(["playlist-scheduled-run", "--curation", "private/curation.toml"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert checked_commands == ["playlist-daily-dry-run", "playlist-pool", "playlist-daily-dry-run"]
    assert result["stage"] == "catalog_refresh"
    assert result["failure_kind"] == "timeout"
    assert result["diagnostic"] == "The Spotify Chaos subprocess exceeded five minutes."
    assert "private stderr" not in json.dumps(result)


def test_reserve_preview_can_measure_headroom_without_making_catalog_requests(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(cli, "load_settings", lambda *_: Settings(data_dir=tmp_path))
    monkeypatch.setattr(cli, "denver_now", lambda: datetime(2026, 12, 1, 18, 0, tzinfo=UTC))
    eligible = {"favorites": 28, "rediscoveries": 29, "adjacent_discoveries": 36, "wildcards": 11}

    def child(command, **_):
        assert command[3] == "playlist-daily-dry-run"
        assert "--use-catalog-reserve" in command
        assert "--fresh-through-morning" in command
        result = {
            "mode": "PLAYLIST_DAILY_DRY_RUN",
            "target_date": "2026-12-02",
            "status": "VALIDATED",
            "track_count": 90,
            "eligible_counts": eligible,
            "eligible_primary_artist_counts": eligible,
            "category_status_counts": {name: {"CACHE_MISS": 20} for name in eligible},
        }
        return cli.subprocess.CompletedProcess(command, 0, json.dumps(result), "")

    monkeypatch.setattr(cli.subprocess, "run", child)
    assert (
        main(
            [
                "playlist-scheduled-run",
                "--preview",
                "--target-date",
                "2026-12-02",
                "--curation",
                "private/curation.toml",
                "--reserve-headroom",
                "5",
                "--total-request-budget",
                "0",
            ]
        )
        == 0
    )
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "VALIDATED" and report["reserve_status"] == "SHORT"
    assert report["catalog_fresh_through"] == "2026-12-02T04:20:00-07:00"
    assert report["reserve_shortfalls"] == {
        "rediscoveries": 2,
        "adjacent_discoveries": 4,
        "wildcards": 3,
    }
    assert report["catalog_http_attempts"] == 0
    assert not (tmp_path / "scheduled-runs").exists()
