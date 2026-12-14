"""Persistence, deduplication, and fail-closed history boundaries using synthetic data."""

import hashlib
import json
import os
import sqlite3
import stat
from collections import Counter
from contextlib import closing
from dataclasses import replace
from datetime import date
from types import SimpleNamespace

import pytest

from spotify_chaos import history as history_module
from spotify_chaos.config import Settings
from spotify_chaos.decision_models import ArtistIdentity, ChaosAppearance, TrackIdentity
from spotify_chaos.history import HistoryStore
from spotify_chaos.history_models import (
    HistoryError,
    ListeningEvent,
    ListeningEvidence,
    ParsedImport,
)


def event(**changes):
    defaults = {
        "artist_name": "Synthetic Band",
        "track_name": "Invented Track",
        "ended_at": "2024-01-01T00:01:00.000000Z",
        "ms_played": 180000,
        "timestamp_precision": "minute",
        "spotify_track_id": None,
        "source_format": "standard",
    }
    defaults.update(changes)
    return ListeningEvent(**defaults)


def source(*events, seed="file-one", name="history.json", source_format=None, **counts):
    source_format = source_format or (events[0].source_format if events else "standard")
    skipped_non_music = counts.get("skipped_non_music", 0)
    skipped_excluded = counts.get("skipped_excluded", 0)
    return ParsedImport(
        source_name=name,
        sha256=hashlib.sha256(seed.encode()).hexdigest(),
        source_format=source_format,
        records_total=len(events) + skipped_non_music + skipped_excluded,
        skipped_non_music=skipped_non_music,
        skipped_excluded=skipped_excluded,
        events=tuple(events),
    )


def opened(path, settings=None, *, read_only=False):
    """Keep explicit initialization visible in each test's public API usage."""
    return HistoryStore(path, settings or Settings(), read_only=read_only)


def test_new_store_initializes_and_survives_restart(tmp_path):
    path = tmp_path / "nested" / "history.sqlite3"
    years = ("2015", "2020", "2026")
    data = source(*(event(ended_at=f"{year}-01-01T00:01:00.000000Z") for year in years))
    with opened(path) as store:
        store.initialize()
        report = store.import_history([data])
        assert report.events_added == 3
        assert store.stats()["listening_events"] == 3
    with opened(path) as store:
        store.initialize()
        stats = store.stats()
        assert stats["schema_version"] == 2
        assert stats["listening_events"] == stats["eligible_listening_events"] == 3
        assert stats["artists"] == stats["tracks"] == stats["imported_files"] == 1
        assert stats["playlist_runs"] == stats["chaos_appearances"] == 0


def test_identical_file_and_renamed_copy_do_not_repeat_events(tmp_path):
    path = tmp_path / "history.sqlite3"
    data = source(event())
    with opened(path) as store:
        store.initialize()
        assert store.import_history([data]).events_added == 1
        for duplicate in (data, replace(data, source_name="renamed-copy.json")):
            report = store.import_history([duplicate])
            assert report.files_seen == report.files_already_imported == 1
            assert report.files_imported == report.events_added == 0
        assert store.stats()["listening_events"] == store.stats()["imported_files"] == 1


def test_overlapping_files_keep_maximum_identical_event_multiplicity(tmp_path):
    a = event()
    b = event(ended_at="2024-01-01T00:02:00.000000Z")
    c = event(ended_at="2024-01-01T00:03:00.000000Z")
    with opened(tmp_path / "history.sqlite3") as store:
        store.initialize()
        assert store.import_history([source(a, a, b)]).events_added == 3
        second = store.import_history([source(a, b, c, seed="overlap")])
        assert second.events_added == 1
        assert second.duplicate_events == 2
        assert store.stats()["listening_events"] == 4
        third = store.import_history([source(a, a, a, b, seed="more-identical-rows")])
        assert third.events_added == 1
        assert third.duplicate_events == 3
        assert store.stats()["listening_events"] == 5


@pytest.mark.parametrize("reverse", [False, True])
def test_overlap_multiplicity_is_independent_of_import_order(tmp_path, reverse):
    a = event()
    files = [source(a, seed="small"), source(a, a, a, seed="large")]
    if reverse:
        files.reverse()
    with opened(tmp_path / "history.sqlite3") as store:
        store.initialize()
        report = store.import_history(files)
        assert report.events_added == store.stats()["listening_events"] == 3


def test_distinct_durations_and_track_versions_are_not_blindly_merged(tmp_path):
    data = source(
        event(),
        event(ms_played=180001),
        event(track_name="Invented Track - Remastered"),
        event(track_name="Invented Track (Live)"),
    )
    with opened(tmp_path / "history.sqlite3") as store:
        store.initialize()
        report = store.import_history([data])
        assert report.events_added == 4
        assert store.stats()["tracks"] == 3


def test_distinct_spotify_ids_stay_distinct_and_are_not_catalog_verified(tmp_path):
    path = tmp_path / "history.sqlite3"
    data = source(
        event(source_format="extended", spotify_track_id="A" * 22),
        event(source_format="extended", spotify_track_id="B" * 22),
    )
    with opened(path) as store:
        store.initialize()
        assert store.import_history([data]).events_added == 2
        assert store.stats()["tracks"] == 2
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT DISTINCT catalog_verified FROM tracks").fetchall() == [
            (0,)
        ]


@pytest.mark.parametrize("reverse", [False, True])
def test_equal_extended_timestamps_deduplicate_across_precision_labels(tmp_path, reverse):
    same_instant = event(source_format="extended", spotify_track_id="A" * 22)
    files = [
        source(replace(same_instant, timestamp_precision="second"), seed="whole-second"),
        source(replace(same_instant, timestamp_precision="subsecond"), seed="fractional-zero"),
    ]
    if reverse:
        files.reverse()
    with opened(tmp_path / "history.sqlite3") as store:
        store.initialize()
        report = store.import_history(files)
        assert report.events_added == report.duplicate_events == 1
        assert store.stats()["listening_events"] == 1


@pytest.mark.parametrize("name", ["Blue October", "  bLuE\tOctober ", "ＢＬＵＥ OCTOBER"])
def test_storage_rechecks_absolute_exclusion_for_handcrafted_records(tmp_path, name):
    path = tmp_path / "history.sqlite3"
    with opened(path, Settings(excluded_artist_names=frozenset())) as store:
        store.initialize()
        report = store.import_history([source(event(artist_name=name))])
        assert report.events_added == 0
        assert report.skipped_excluded == 1
        stats = store.stats()
        assert stats["artists"] == stats["tracks"] == stats["listening_events"] == 0
        assert stats["eligible_listening_events"] == 0


def test_current_exclusion_policy_rechecks_existing_listening_evidence(tmp_path):
    path = tmp_path / "history.sqlite3"
    with opened(path) as store:
        store.initialize()
        store.import_history([source(event())])
    settings = Settings(excluded_artist_names=frozenset({"synthetic band"}))
    with opened(path, settings) as store:
        store.initialize()
        assert store.stats()["listening_events"] == 1
        assert store.stats()["eligible_listening_events"] == 0


def test_current_artist_id_exclusion_rechecks_known_identity(tmp_path):
    path = tmp_path / "history.sqlite3"
    artist_id = "C" * 22
    with opened(path) as store:
        store.initialize()
        store.import_history([source(event())])
    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE artists SET spotify_artist_id = ?", (artist_id,))
    with opened(path, Settings(excluded_artist_ids=frozenset({artist_id}))) as store:
        store.initialize()
        assert store.stats()["eligible_listening_events"] == 0


def test_late_generator_error_rolls_back_all_files_in_batch(tmp_path):
    path = tmp_path / "history.sqlite3"

    def broken_batch():
        yield source(event(ended_at="2025-01-01T00:01:00.000000Z"), seed="new")
        raise HistoryError("Malformed history record at index 3.")

    with opened(path) as store:
        store.initialize()
        store.import_history([source(event(), seed="original")])
        before = store.stats()
        with pytest.raises(HistoryError):
            store.import_history(broken_batch())
        assert store.stats() == before
    with opened(path) as store:
        store.initialize()
        assert store.stats() == before


def test_invalid_later_event_rolls_back_earlier_files(tmp_path):
    with opened(tmp_path / "history.sqlite3") as store:
        store.initialize()
        with pytest.raises(HistoryError):
            store.import_history(
                [source(event()), source(event(ms_played=-1), seed="invalid-duration")]
            )
        assert store.stats()["listening_events"] == 0
        assert store.stats()["imported_files"] == 0
        assert store.stats()["artists"] == 0


def test_mixed_formats_in_one_batch_are_rejected_and_rolled_back(tmp_path):
    with opened(tmp_path / "history.sqlite3") as store:
        store.initialize()
        with pytest.raises(HistoryError, match="format|separate|mix"):
            store.import_history(
                [source(event()), source(event(source_format="extended"), seed="extended")]
            )
        assert store.stats()["listening_events"] == 0
        assert store.stats()["imported_files"] == 0


def test_mixed_format_attempt_does_not_modify_existing_database(tmp_path):
    path = tmp_path / "history.sqlite3"
    with opened(path) as store:
        store.initialize()
        store.import_history([source(event())])
        before = store.stats()
        with pytest.raises(HistoryError, match="format|separate|mix"):
            store.import_history([source(event(source_format="extended"), seed="extended")])
        assert store.stats() == before


def test_empty_non_music_and_excluded_files_do_not_lock_format(tmp_path):
    with opened(tmp_path / "history.sqlite3") as store:
        store.initialize()
        store.import_history(
            [
                source(source_format="extended", seed="empty"),
                source(source_format="extended", seed="podcast", skipped_non_music=3),
                source(
                    event(source_format="extended", artist_name="Blue October"), seed="excluded"
                ),
            ]
        )
        assert store.import_history([source(event())]).events_added == 1
        assert store.stats()["listening_events"] == 1


def test_empty_json_array_contract_is_accepted_without_locking_format(tmp_path):
    with opened(tmp_path / "history.sqlite3") as store:
        store.initialize()
        report = store.import_history([source(source_format="empty", seed="empty-array")])
        assert report.files_imported == 1
        assert report.records_total == report.events_added == 0
        assert store.stats()["listening_events"] == 0
        assert store.import_history([source(event(source_format="extended"))]).events_added == 1


def test_empty_format_cannot_claim_nonempty_record_counts(tmp_path):
    with opened(tmp_path / "history.sqlite3") as store:
        store.initialize()
        invalid = source(source_format="empty", skipped_non_music=1)
        with pytest.raises(HistoryError):
            store.import_history([invalid])
        assert store.stats()["imported_files"] == store.stats()["listening_events"] == 0


@pytest.mark.parametrize("interruption", [KeyboardInterrupt, SystemExit])
def test_interrupted_lazy_import_rolls_back_and_store_can_be_reused(tmp_path, interruption):
    def interrupted_batch():
        yield source(event(ended_at="2025-01-01T00:01:00.000000Z"), seed="interrupted")
        raise interruption("synthetic interruption")

    with opened(tmp_path / "history.sqlite3") as store:
        store.initialize()
        store.import_history([source(event(), seed="prior-commit")])
        before = store.stats()
        with pytest.raises(interruption):
            store.import_history(interrupted_batch())
        assert store.stats() == before
        report = store.import_history(
            [source(event(ended_at="2026-01-01T00:01:00.000000Z"), seed="after-interruption")]
        )
        assert report.events_added == 1
        assert store.stats()["listening_events"] == 2
        assert store.stats()["imported_files"] == 2


@pytest.mark.parametrize("artist_name", ["Synthetic Band", "Renamed Synthetic Band"])
def test_known_artist_id_exclusion_blocks_new_events_and_track_aliases(tmp_path, artist_name):
    path = tmp_path / "history.sqlite3"
    artist_id = "C" * 22
    track_id = "A" * 22
    initial = event(source_format="extended", spotify_track_id=track_id)
    with opened(path) as store:
        store.initialize()
        store.import_history([source(initial)])
    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE artists SET spotify_artist_id = ?", (artist_id,))
    settings = Settings(excluded_artist_ids=frozenset({artist_id}))
    with opened(path, settings) as store:
        store.initialize()
        new_event = replace(
            initial, artist_name=artist_name, ended_at="2025-01-01T00:01:00.000000Z"
        )
        report = store.import_history([source(new_event, seed="blocked-known-id")])
        assert report.events_added == 0
        assert report.skipped_excluded == 1
        stats = store.stats()
        assert stats["listening_events"] == stats["artists"] == stats["tracks"] == 1
        assert stats["eligible_listening_events"] == 0


def test_chaos_appearances_are_separate_from_listening_evidence(tmp_path):
    path = tmp_path / "history.sqlite3"
    with opened(path) as store:
        store.initialize()
        store.import_history([source(event())])
    with sqlite3.connect(path) as connection:
        track_id = connection.execute("SELECT id FROM tracks").fetchone()[0]
        cursor = connection.execute(
            "INSERT INTO playlist_runs (playlist_date, status, created_at) VALUES (?, ?, ?)",
            ("2026-11-16", "planned", "2026-11-16T12:00:00.000000Z"),
        )
        connection.execute(
            "INSERT INTO chaos_appearances (playlist_run_id, track_id, position) VALUES (?, ?, ?)",
            (cursor.lastrowid, track_id, 1),
        )
    with opened(path) as store:
        store.initialize()
        stats = store.stats()
        assert stats["listening_events"] == stats["eligible_listening_events"] == 1
        assert stats["playlist_runs"] == stats["chaos_appearances"] == 1


def test_schema_enforces_foreign_keys_and_unique_playlist_dates(tmp_path):
    path = tmp_path / "history.sqlite3"
    with opened(path) as store:
        store.initialize()
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            connection.execute(
                "INSERT INTO tracks (identity_key, name, artist_id) VALUES (?, ?, ?)",
                ("invented", "Invented Track", 9999),
            )
        values = ("2026-11-16", "planned", "2026-11-16T12:00:00.000000Z")
        connection.execute(
            "INSERT INTO playlist_runs (playlist_date, status, created_at) VALUES (?, ?, ?)", values
        )
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            connection.execute(
                "INSERT INTO playlist_runs (playlist_date, status, created_at) VALUES (?, ?, ?)",
                values,
            )


def test_future_schema_version_is_not_modified(tmp_path):
    path = tmp_path / "history.sqlite3"
    with opened(path) as store:
        store.initialize()
        store.import_history([source(event())])
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA user_version = 999")
    with pytest.raises(HistoryError, match="schema|version|newer"):
        with opened(path) as store:
            store.initialize()
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 999
        assert connection.execute("SELECT COUNT(*) FROM listening_events").fetchone()[0] == 1


def test_future_migration_upgrades_existing_data_once_transactionally(tmp_path, monkeypatch):
    path = tmp_path / "history.sqlite3"
    with opened(path) as store:
        store.initialize()
        store.import_history([source(event())])
    migrations = {
        **history_module._MIGRATIONS,
        3: ("CREATE INDEX synthetic_v3_index ON listening_events (ms_played)",),
    }
    monkeypatch.setattr(history_module, "SCHEMA_VERSION", 3)
    monkeypatch.setattr(history_module, "_MIGRATIONS", migrations)
    with opened(path) as store:
        store.initialize()
        assert store.stats()["schema_version"] == 3
        assert store.stats()["listening_events"] == store.stats()["imported_files"] == 1
        store.initialize()
        assert store.stats()["listening_events"] == 1
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 3
        assert connection.execute(
            "SELECT version, checksum FROM schema_migrations ORDER BY version"
        ).fetchall() == [
            (1, history_module._migration_checksum(1)),
            (2, history_module._migration_checksum(2)),
            (3, history_module._migration_checksum(3)),
        ]
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type = 'index' AND name = 'synthetic_v3_index'"
            ).fetchone()[0]
            == 1
        )


def test_failed_future_migration_rolls_back_ddl_metadata_and_version(tmp_path, monkeypatch):
    path = tmp_path / "history.sqlite3"
    with opened(path) as store:
        store.initialize()
        store.import_history([source(event())])
    with sqlite3.connect(path) as connection:
        original_schema = connection.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall()
        original_events = connection.execute("SELECT * FROM listening_events").fetchall()
        original_migrations = connection.execute("SELECT * FROM schema_migrations").fetchall()
    migrations = {
        **history_module._MIGRATIONS,
        3: (
            "CREATE INDEX synthetic_v3_partial_index ON listening_events (ms_played)",
            "THIS IS INTENTIONALLY INVALID SQL",
        ),
    }
    monkeypatch.setattr(history_module, "SCHEMA_VERSION", 3)
    monkeypatch.setattr(history_module, "_MIGRATIONS", migrations)
    with pytest.raises(HistoryError):
        with opened(path) as store:
            store.initialize()
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 2
        assert connection.execute("PRAGMA application_id").fetchone()[0] == (
            history_module.APPLICATION_ID
        )
        assert connection.execute("SELECT * FROM listening_events").fetchall() == original_events
        assert (
            connection.execute("SELECT * FROM schema_migrations").fetchall() == original_migrations
        )
        assert (
            connection.execute(
                "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
            ).fetchall()
            == original_schema
        )
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE name = 'synthetic_v3_partial_index'"
            ).fetchone()[0]
            == 0
        )


def test_unrelated_database_is_rejected_without_taking_it_over(tmp_path):
    path = tmp_path / "unrelated.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE unrelated (value TEXT)")
        connection.execute("INSERT INTO unrelated VALUES ('preserve-me')")
    with pytest.raises(HistoryError):
        with opened(path) as store:
            store.initialize()
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT value FROM unrelated").fetchone()[0] == "preserve-me"
        assert connection.execute("PRAGMA application_id").fetchone()[0] == 0
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 0
        assert connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall() == [("unrelated",)]


def test_unrelated_view_only_database_is_rejected_unchanged(tmp_path):
    path = tmp_path / "unrelated-view.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE VIEW unrelated_view AS SELECT 42 AS value")
        before = connection.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall()
    with pytest.raises(HistoryError):
        with opened(path) as store:
            store.initialize()
    with sqlite3.connect(path) as connection:
        assert connection.execute("SELECT value FROM unrelated_view").fetchone()[0] == 42
        assert connection.execute("PRAGMA application_id").fetchone()[0] == 0
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 0
        assert (
            connection.execute(
                "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
            ).fetchall()
            == before
        )


@pytest.mark.parametrize(
    ("required_constraint", "weakened_column"),
    [
        ("artist_id INTEGER NOT NULL REFERENCES artists(id)", "artist_id INTEGER NOT NULL"),
        ("playlist_date TEXT NOT NULL UNIQUE", "playlist_date TEXT NOT NULL"),
    ],
)
def test_missing_schema_constraint_is_rejected_despite_valid_metadata(
    tmp_path, required_constraint, weakened_column
):
    path = tmp_path / "weakened-schema.sqlite3"
    # Simulate an old/manual rebuild that retained migration metadata but lost
    # a required constraint. No writable_schema edits are used.
    assert sum(required_constraint in statement for statement in history_module._V1) == 1
    with sqlite3.connect(path) as connection:
        for statement in history_module._V1:
            connection.execute(statement.replace(required_constraint, weakened_column))
        connection.execute(
            "INSERT INTO schema_migrations (version, checksum) VALUES (?, ?)",
            (1, history_module._migration_checksum(1)),
        )
        connection.execute(f"PRAGMA application_id = {history_module.APPLICATION_ID}")
        connection.execute("PRAGMA user_version = 1")
        before = connection.execute(
            "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
        ).fetchall()
    with pytest.raises(HistoryError, match="schema|unrecognized"):
        with opened(path) as store:
            store.initialize()
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA application_id").fetchone()[0] == (
            history_module.APPLICATION_ID
        )
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 1
        assert connection.execute("SELECT checksum FROM schema_migrations").fetchone()[0] == (
            history_module._migration_checksum(1)
        )
        assert (
            connection.execute(
                "SELECT type, name, sql FROM sqlite_master ORDER BY type, name"
            ).fetchall()
            == before
        )


@pytest.mark.skipif(os.name != "posix", reason="POSIX modes do not establish Windows ACL security")
def test_new_posix_database_has_owner_only_file_permissions(tmp_path):
    path = tmp_path / "history.sqlite3"
    with opened(path) as store:
        store.initialize()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.skipif(os.name != "posix", reason="POSIX modes do not establish Windows ACL security")
def test_existing_posix_database_permissions_are_preserved(tmp_path):
    path = tmp_path / "history.sqlite3"
    with opened(path) as store:
        store.initialize()
    path.chmod(0o640)
    with opened(path) as store:
        store.initialize()
        store.import_history([source(event())])
    assert stat.S_IMODE(path.stat().st_mode) == 0o640


def test_invalid_record_errors_and_stats_do_not_echo_private_data(tmp_path):
    private = "do-not-print-this-history-value"
    with opened(tmp_path / "history.sqlite3") as store:
        store.initialize()
        with pytest.raises(HistoryError) as error:
            store.import_history([source(event(ended_at=private), name=private)])
        assert private not in str(error.value)
        store.import_history([source(event(artist_name=private, track_name=private))])
        assert private not in json.dumps(store.stats())


def database_snapshot(path):
    return path.read_bytes(), path.stat().st_mtime_ns


def test_read_only_missing_database_does_not_create_directories_or_files(tmp_path):
    path = tmp_path / "missing" / "nested" / "history.sqlite3"
    with pytest.raises(HistoryError):
        with opened(path, read_only=True) as store:
            store.initialize()
    assert not (tmp_path / "missing").exists()


def test_read_only_evidence_and_stats_leave_database_bytes_and_mtime_unchanged(tmp_path):
    path = tmp_path / "history # private.sqlite3"
    with opened(path) as store:
        store.initialize()
        store.import_history([source(event(source_format="extended", spotify_track_id="A" * 22))])
    before = database_snapshot(path)
    entries_before = sorted(item.name for item in tmp_path.iterdir())
    with opened(path, read_only=True) as store:
        store.initialize()
        assert store.stats()["listening_events"] == 1
        evidence = list(store.iter_listening_evidence())
        assert len(evidence) == 1
        row = evidence[0]
        assert isinstance(row, ListeningEvidence)
        assert row.artist_name == "Synthetic Band"
        assert row.track_name == "Invented Track"
        assert row.spotify_track_id == "A" * 22
        assert row.catalog_verified is False
        assert row.source_format == "extended"
        assert row.ended_at == "2024-01-01T00:01:00.000000Z"
    assert database_snapshot(path) == before
    assert sorted(item.name for item in tmp_path.iterdir()) == entries_before


def test_read_only_import_refusal_preserves_data_and_does_not_consume_batch(tmp_path):
    path = tmp_path / "history.sqlite3"
    with opened(path) as store:
        store.initialize()
        store.import_history([source(event())])
    before = database_snapshot(path)
    consumed = False

    def pending_import():
        nonlocal consumed
        consumed = True
        yield source(event(ended_at="2025-01-01T00:01:00.000000Z"), seed="must-not-import")

    with opened(path, read_only=True) as store:
        store.initialize()
        with pytest.raises(HistoryError, match="read.only"):
            store.import_history(pending_import())
        assert not consumed
        assert store.stats()["listening_events"] == 1
        assert len(list(store.iter_listening_evidence())) == 1
    assert database_snapshot(path) == before


@pytest.mark.parametrize("change", ["older", "newer", "wrong-application", "missing-index"])
def test_read_only_refuses_incompatible_schema_without_changing_database(tmp_path, change):
    path = tmp_path / "history.sqlite3"
    with opened(path) as store:
        store.initialize()
        store.import_history([source(event())])
    with closing(sqlite3.connect(path)) as connection:
        if change == "older":
            connection.execute("PRAGMA user_version = 0")
        elif change == "newer":
            connection.execute("PRAGMA user_version = 999")
        elif change == "wrong-application":
            connection.execute("PRAGMA application_id = 0")
        else:
            connection.execute("DROP INDEX tracks_artist")
        connection.commit()
    before = database_snapshot(path)
    with pytest.raises(HistoryError):
        with opened(path, read_only=True) as store:
            store.initialize()
    assert database_snapshot(path) == before


def test_read_only_malformed_database_error_does_not_echo_path_or_contents(tmp_path):
    private = "synthetic-private-record-not-for-errors"
    path = tmp_path / "private-source-name.sqlite3"
    path.write_bytes(b"not a SQLite database\0" + private.encode())
    before = database_snapshot(path)
    with pytest.raises(HistoryError) as error:
        with opened(path, read_only=True) as store:
            store.initialize()
    assert str(path) not in str(error.value)
    assert path.name not in str(error.value)
    assert private not in str(error.value)
    assert database_snapshot(path) == before


def test_read_only_refuses_closed_wal_database_without_creating_sidecars(tmp_path):
    path = tmp_path / "history.sqlite3"
    with opened(path) as store:
        store.initialize()
        store.import_history([source(event())])
    with closing(sqlite3.connect(path, isolation_level=None)) as writer:
        assert writer.execute("PRAGMA journal_mode = WAL").fetchone()[0] == "wal"
        writer.execute("UPDATE artists SET name = 'Synthetic Band after checkpoint'")
    assert not path.with_name(path.name + "-wal").exists()
    assert not path.with_name(path.name + "-shm").exists()
    assert path.read_bytes()[18:20] == b"\x02\x02"
    before = database_snapshot(path)
    entries_before = sorted(item.name for item in tmp_path.iterdir())
    with pytest.raises(HistoryError, match="WAL"):
        with opened(path, read_only=True) as store:
            store.initialize()
    assert database_snapshot(path) == before
    assert sorted(item.name for item in tmp_path.iterdir()) == entries_before


def test_read_only_snapshot_blocks_writer_commit_until_context_closes(tmp_path):
    path = tmp_path / "history.sqlite3"
    with opened(path) as store:
        store.initialize()
        store.import_history([source(event())])
    with closing(sqlite3.connect(path, timeout=0, isolation_level=None)) as writer:
        with opened(path, read_only=True) as reader:
            reader.initialize()
            assert list(reader.iter_listening_evidence())[0].artist_name == "Synthetic Band"
            writer.execute("BEGIN IMMEDIATE")
            writer.execute("UPDATE artists SET name = 'Changed by concurrent writer'")
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                writer.commit()
            reader.initialize()
            assert reader.stats()["listening_events"] == 1
            assert list(reader.iter_listening_evidence())[0].artist_name == "Synthetic Band"
        writer.commit()
    with opened(path, read_only=True) as reader:
        reader.initialize()
        assert (
            list(reader.iter_listening_evidence())[0].artist_name == "Changed by concurrent writer"
        )


def test_listening_evidence_excludes_generated_only_tracks_and_extra_appearances(tmp_path):
    path = tmp_path / "history.sqlite3"
    with opened(path) as store:
        store.initialize()
        store.import_history([source(event(source_format="extended", spotify_track_id="A" * 22))])
    with closing(sqlite3.connect(path)) as connection:
        listened_track_id, artist_id = connection.execute(
            "SELECT id, artist_id FROM tracks"
        ).fetchone()
        generated_track_id = connection.execute(
            "INSERT INTO tracks (identity_key, name, artist_id, spotify_track_id) VALUES (?, ?, ?, ?)",
            ("spotify:" + "B" * 22, "Generated Only Track", artist_id, "B" * 22),
        ).lastrowid
        playlist_id = connection.execute(
            "INSERT INTO playlist_runs (playlist_date) VALUES ('2026-11-17')"
        ).lastrowid
        connection.executemany(
            "INSERT INTO chaos_appearances (playlist_run_id, track_id, position) VALUES (?, ?, ?)",
            [(playlist_id, generated_track_id, 1), (playlist_id, listened_track_id, 2)],
        )
        connection.commit()
    with opened(path, read_only=True) as reader:
        reader.initialize()
        assert reader.stats()["chaos_appearances"] == 2
        evidence = list(reader.iter_listening_evidence())
        assert len(evidence) == 1
        assert evidence[0].track_id == listened_track_id
        assert evidence[0].spotify_track_id == "A" * 22


@pytest.mark.parametrize("exclusion", ["name", "known-id", "absolute-name"])
def test_listening_evidence_keeps_excluded_records_for_profile_layer(tmp_path, exclusion):
    path = tmp_path / "history.sqlite3"
    with opened(path) as store:
        store.initialize()
        store.import_history([source(event())])
    if exclusion == "name":
        settings = Settings(excluded_artist_names=frozenset({"synthetic band"}))
        expected_name = "Synthetic Band"
    elif exclusion == "known-id":
        artist_id = "C" * 22
        with closing(sqlite3.connect(path)) as connection:
            connection.execute("UPDATE artists SET spotify_artist_id = ?", (artist_id,))
            connection.commit()
        settings = Settings(excluded_artist_ids=frozenset({artist_id}))
        expected_name = "Synthetic Band"
    else:
        # Simulate corrected/legacy metadata. Application imports themselves
        # already reject Blue October before any positive evidence is stored.
        with closing(sqlite3.connect(path)) as connection:
            connection.execute(
                "UPDATE artists SET name = 'Blue October', identity_key = 'blue october'"
            )
            connection.commit()
        settings = Settings()
        expected_name = "Blue October"
    with opened(path, settings, read_only=True) as reader:
        reader.initialize()
        assert reader.stats()["eligible_listening_events"] == 0
        evidence = list(reader.iter_listening_evidence())
        assert len(evidence) == 1
        assert evidence[0].artist_name == expected_name
        if exclusion == "known-id":
            assert evidence[0].spotify_artist_id == "C" * 22


@pytest.mark.parametrize("invalid_flag", [2, b"synthetic-private-verification-flag"])
def test_read_only_evidence_rejects_invalid_catalog_flag_without_echoing_it(tmp_path, invalid_flag):
    path = tmp_path / "history.sqlite3"
    with opened(path) as store:
        store.initialize()
        store.import_history([source(event())])
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA ignore_check_constraints = ON")
        connection.execute("UPDATE tracks SET catalog_verified = ?", (invalid_flag,))
        connection.commit()
    before = database_snapshot(path)
    with opened(path, read_only=True) as reader:
        reader.initialize()
        with pytest.raises(HistoryError) as error:
            list(reader.iter_listening_evidence())
    assert "synthetic-private-verification-flag" not in str(error.value)
    assert str(path) not in str(error.value)
    assert database_snapshot(path) == before


@pytest.mark.parametrize("orphan", ["event-track", "track-artist"])
def test_read_only_evidence_rejects_orphaned_identities_without_silently_dropping_rows(
    tmp_path, orphan
):
    path = tmp_path / "history.sqlite3"
    with opened(path) as store:
        store.initialize()
        store.import_history([source(event())])
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA foreign_keys = OFF")
        if orphan == "event-track":
            connection.execute("UPDATE listening_events SET track_id = 9999")
        else:
            connection.execute("UPDATE tracks SET artist_id = 9999")
        connection.commit()
    before = database_snapshot(path)
    with opened(path, read_only=True) as reader:
        reader.initialize()
        with pytest.raises(HistoryError):
            list(reader.iter_listening_evidence())
    assert database_snapshot(path) == before


def test_read_only_path_resolution_runtime_error_is_sanitized(tmp_path, monkeypatch):
    path = tmp_path / "never-created" / "history.sqlite3"

    def fail_resolve(self, *args, **kwargs):
        raise RuntimeError("PRIVATE-PATH")

    # Python 3.12 raises RuntimeError for a symlink loop. Simulate that behavior
    # without requiring symlink creation privileges on Windows.
    with monkeypatch.context() as patch:
        patch.setattr(type(path), "resolve", fail_resolve)
        with pytest.raises(HistoryError) as error:
            with opened(path, read_only=True):
                pytest.fail("A failed path resolution must prevent opening the database.")
    assert str(error.value) == "Cannot open local history database; check its path and permissions."
    assert "PRIVATE-PATH" not in str(error.value)
    assert error.value.__suppress_context__ is True
    assert error.value.__cause__ is None
    assert not path.parent.exists()


def seed_synthetic_appearance(path, *, catalog_verified=0):
    """Create local invented data only; no Spotify playlist operations exist here."""
    with opened(path) as store:
        store.initialize()
        store.import_history([source(event(source_format="extended", spotify_track_id="A" * 22))])
    with closing(sqlite3.connect(path)) as connection:
        track_id, artist_id = connection.execute("SELECT id, artist_id FROM tracks").fetchone()
        connection.execute("UPDATE artists SET spotify_artist_id = ?", ("C" * 22,))
        connection.execute("UPDATE tracks SET catalog_verified = ?", (catalog_verified,))
        run_id = connection.execute(
            "INSERT INTO playlist_runs (playlist_date, status) VALUES ('2026-11-17', 'verified')"
        ).lastrowid
        connection.execute(
            "INSERT INTO chaos_appearances (playlist_run_id, track_id, position) VALUES (?, ?, 1)",
            (run_id, track_id),
        )
        connection.commit()
    return run_id, track_id, artist_id


def add_credit_snapshot(connection, run_id, track_id, artist_ids, *, verified):
    connection.execute(
        "INSERT INTO chaos_credit_sets (playlist_run_id, track_id, credits_verified) VALUES (?, ?, ?)",
        (run_id, track_id, verified),
    )
    connection.executemany(
        "INSERT INTO chaos_artist_credits (playlist_run_id, track_id, artist_id) VALUES (?, ?, ?)",
        [(run_id, track_id, artist_id) for artist_id in artist_ids],
    )


def assert_appearance_read_error_is_safe(path):
    before = database_snapshot(path)
    with opened(path, read_only=True) as reader:
        reader.initialize()
        with pytest.raises(HistoryError) as error:
            list(reader.iter_chaos_appearances())
    assert "PRIVATE" not in str(error.value)
    assert str(path) not in str(error.value)
    assert database_snapshot(path) == before


def test_v1_migration_sql_remains_compatible_with_existing_databases():
    assert history_module._migration_checksum(1) == (
        "0e49568efcd6c23f96b4284bbfee6693b81c16f81f0d56566dbef5912843721f"
    )


def test_actual_v1_upgrade_backfills_legacy_credits_without_changing_history(tmp_path, monkeypatch):
    path = tmp_path / "legacy-v1.sqlite3"
    with monkeypatch.context() as patch:
        patch.setattr(history_module, "SCHEMA_VERSION", 1)
        patch.setattr(history_module, "_MIGRATIONS", {1: history_module._V1})
        with opened(path) as store:
            store.initialize()
            store.import_history(
                [
                    source(
                        event(source_format="extended", spotify_track_id="A" * 22),
                        event(source_format="extended", spotify_track_id="B" * 22),
                    )
                ]
            )
        with closing(sqlite3.connect(path)) as connection:
            track_ids = [row[0] for row in connection.execute("SELECT id FROM tracks ORDER BY id")]
            run_id = connection.execute(
                "INSERT INTO playlist_runs (playlist_date, status) VALUES ('2020-01-01', 'partial')"
            ).lastrowid
            connection.executemany(
                "INSERT INTO chaos_appearances (playlist_run_id, track_id, position) VALUES (?, ?, ?)",
                [(run_id, track_id, position) for position, track_id in enumerate(track_ids, 1)],
            )
            connection.commit()
        with opened(path) as store:
            store.initialize()
            old_counts = store.stats()
    before = database_snapshot(path)
    with pytest.raises(HistoryError):
        with opened(path, read_only=True) as reader:
            reader.initialize()
    assert database_snapshot(path) == before
    with opened(path) as store:
        store.initialize()
        assert store.stats() == {**old_counts, "schema_version": 2}
        appearances = list(store.iter_chaos_appearances())
        assert len(appearances) == 2
        assert all(row.track.credits_verified is False for row in appearances)
        assert all(len(row.track.artists) == 1 for row in appearances)
        assert len(list(store.iter_listening_evidence())) == 2
    with closing(sqlite3.connect(path)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 2
        assert connection.execute("SELECT COUNT(*) FROM chaos_credit_sets").fetchone()[0] == 2
        assert connection.execute("SELECT COUNT(*) FROM chaos_artist_credits").fetchone()[0] == 2
        assert connection.execute(
            "SELECT DISTINCT credits_verified FROM chaos_credit_sets"
        ).fetchall() == [(0,)]
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


@pytest.mark.parametrize("catalog_verified", [0, 1])
def test_verified_credit_snapshots_include_primary_and_collaborating_artists(
    tmp_path, catalog_verified
):
    path = tmp_path / "history.sqlite3"
    run_id, track_id, primary_id = seed_synthetic_appearance(
        path, catalog_verified=catalog_verified
    )
    with closing(sqlite3.connect(path)) as connection:
        featured_id = connection.execute(
            "INSERT INTO artists (identity_key, name, spotify_artist_id) VALUES (?, ?, ?)",
            ("synthetic collaborator", "Synthetic Collaborator", "D" * 22),
        ).lastrowid
        add_credit_snapshot(connection, run_id, track_id, [primary_id, featured_id], verified=1)
        connection.commit()
    before = database_snapshot(path)
    with opened(path, read_only=True) as reader:
        reader.initialize()
        appearances = list(reader.iter_chaos_appearances())
    assert database_snapshot(path) == before
    assert len(appearances) == 1
    appearance = appearances[0]
    assert isinstance(appearance, ChaosAppearance)
    assert appearance.playlist_run_id == run_id
    assert appearance.playlist_date == date(2026, 11, 17)
    assert appearance.run_status == "verified"
    assert appearance.track.track_id == track_id
    assert appearance.track.spotify_track_id == "A" * 22
    assert appearance.track.catalog_verified is bool(catalog_verified)
    assert appearance.track.credits_verified is True
    assert {artist.artist_id for artist in appearance.track.artists} == {primary_id, featured_id}
    assert {artist.spotify_artist_id for artist in appearance.track.artists} == {"C" * 22, "D" * 22}


def test_verified_playlist_preserves_imported_album_artist_with_distinct_catalog_credits(tmp_path):
    path = tmp_path / "history.sqlite3"
    spotify_track_id = "A" * 22
    with opened(path) as store:
        store.initialize()
        store.import_history(
            [
                source(
                    event(
                        artist_name="Imported Album Artist",
                        source_format="extended",
                        spotify_track_id=spotify_track_id,
                    )
                )
            ]
        )
        (listening,) = store.iter_listening_evidence()

    with closing(sqlite3.connect(path)) as connection:
        run_id = connection.execute(
            "INSERT INTO playlist_runs (playlist_date, status) VALUES ('2026-10-01', 'partial')"
        ).lastrowid
        connection.execute(
            "INSERT INTO chaos_appearances (playlist_run_id, track_id, position) VALUES (?, ?, 1)",
            (run_id, listening.track_id),
        )
        add_credit_snapshot(
            connection, run_id, listening.track_id, [listening.artist_id], verified=0
        )
        connection.commit()

    track = TrackIdentity(
        track_id=listening.track_id,
        track_name=listening.track_name,
        spotify_track_id=spotify_track_id,
        artists=(
            ArtistIdentity(None, "Catalog Track Artist", "C" * 22),
            ArtistIdentity(None, "Catalog Collaborator", "D" * 22),
        ),
        catalog_verified=True,
        credits_verified=True,
    )
    day = date(2026, 11, 20)
    with opened(path) as store:
        store.initialize()
        store.record_verified_playlist(day, "P" * 22, (track,))
    with opened(path) as store:
        store.initialize()
        store.record_verified_playlist(day, "P" * 22, (track,))

    with opened(path, read_only=True) as reader:
        reader.initialize()
        assert list(reader.iter_listening_evidence()) == [replace(listening, catalog_verified=True)]
        legacy, verified = reader.iter_chaos_appearances()
    assert legacy.playlist_run_id == run_id
    assert legacy.track.credits_verified is False
    assert legacy.track.artists == (ArtistIdentity(listening.artist_id, listening.artist_name),)
    assert verified.playlist_date == day
    assert verified.track.track_id == listening.track_id
    assert verified.track.spotify_track_id == spotify_track_id
    assert verified.track.credits_verified is True
    assert verified.track.catalog_verified is True
    assert {
        (artist.artist_name, artist.spotify_artist_id) for artist in verified.track.artists
    } == {(artist.artist_name, artist.spotify_artist_id) for artist in track.artists}


def test_missing_credit_marker_falls_back_to_primary_without_claiming_full_credits(tmp_path):
    path = tmp_path / "history.sqlite3"
    _, _, primary_id = seed_synthetic_appearance(path, catalog_verified=1)
    with opened(path, read_only=True) as reader:
        reader.initialize()
        appearance = list(reader.iter_chaos_appearances())[0]
    assert appearance.track.catalog_verified is True
    assert appearance.track.credits_verified is False
    assert [artist.artist_id for artist in appearance.track.artists] == [primary_id]


def test_unverified_partial_snapshot_emits_known_credits_without_inventing_completeness(tmp_path):
    path = tmp_path / "history.sqlite3"
    run_id, track_id, primary_id = seed_synthetic_appearance(path)
    with closing(sqlite3.connect(path)) as connection:
        featured_id = connection.execute(
            "INSERT INTO artists (identity_key, name, spotify_artist_id) VALUES (?, ?, ?)",
            ("partial collaborator", "Partial Collaborator", "D" * 22),
        ).lastrowid
        add_credit_snapshot(connection, run_id, track_id, [featured_id], verified=0)
        connection.commit()
    with opened(path, read_only=True) as reader:
        reader.initialize()
        appearance = list(reader.iter_chaos_appearances())[0]
    assert appearance.track.credits_verified is False
    assert {artist.artist_id for artist in appearance.track.artists} == {primary_id, featured_id}


@pytest.mark.parametrize(
    ("problem", "catalog_verified"),
    [("empty", 0), ("missing-id", 0), ("missing-primary", 0), ("missing-primary", 1)],
)
def test_claimed_complete_credit_snapshot_requires_complete_valid_primary_credits(
    tmp_path, problem, catalog_verified
):
    path = tmp_path / "history.sqlite3"
    run_id, track_id, primary_id = seed_synthetic_appearance(
        path, catalog_verified=catalog_verified
    )
    with closing(sqlite3.connect(path)) as connection:
        if problem == "empty":
            artist_ids = []
        elif problem == "missing-id":
            connection.execute("UPDATE artists SET spotify_artist_id = NULL")
            artist_ids = [primary_id]
        else:
            featured_id = connection.execute(
                "INSERT INTO artists (identity_key, name, spotify_artist_id) VALUES (?, ?, ?)",
                ("other artist", "Other Artist", "D" * 22),
            ).lastrowid
            artist_ids = [featured_id]
        add_credit_snapshot(connection, run_id, track_id, artist_ids, verified=1)
        connection.commit()
    assert_appearance_read_error_is_safe(path)


def test_appearance_reader_keeps_all_statuses_future_dates_and_same_date_tracks(tmp_path):
    path = tmp_path / "history.sqlite3"
    _, track_id, artist_id = seed_synthetic_appearance(path)
    statuses = ("planned", "publishing", "verified", "partial", "blocked", "failed", "unverified")
    expected = [(date(2026, 11, 17), "verified", track_id)]
    with closing(sqlite3.connect(path)) as connection:
        second_track_id = connection.execute(
            "INSERT INTO tracks (identity_key, name, artist_id) VALUES (?, ?, ?)",
            ("text:generated-second", "Generated Second Track", artist_id),
        ).lastrowid
        for index, status in enumerate(statuses, 1):
            day = date(2010, 1, 1) if index == 1 else date(2030, 1, index)
            run_id = connection.execute(
                "INSERT INTO playlist_runs (playlist_date, status) VALUES (?, ?)",
                (day.isoformat(), status),
            ).lastrowid
            connection.execute(
                "INSERT INTO chaos_appearances (playlist_run_id, track_id, position) VALUES (?, ?, 1)",
                (run_id, track_id),
            )
            expected.append((day, status, track_id))
            if status == "verified":
                connection.execute(
                    "INSERT INTO chaos_appearances (playlist_run_id, track_id, position) VALUES (?, ?, 2)",
                    (run_id, second_track_id),
                )
                expected.append((day, status, second_track_id))
        connection.commit()
    with opened(path, read_only=True) as reader:
        reader.initialize()
        rows = list(reader.iter_chaos_appearances())
    assert Counter(
        (row.playlist_date, row.run_status, row.track.track_id) for row in rows
    ) == Counter(expected)
    assert {row.run_status for row in rows} == set(statuses)
    assert len([row for row in rows if row.playlist_date == date(2030, 1, 3)]) == 2


@pytest.mark.parametrize(
    ("statement", "invalid_value"),
    [
        ("UPDATE playlist_runs SET playlist_date = ?", "PRIVATE-invalid-date"),
        ("UPDATE playlist_runs SET playlist_date = ?", "2026-02-30"),
        ("UPDATE playlist_runs SET playlist_date = ?", b"PRIVATE-date-bytes"),
        ("UPDATE playlist_runs SET status = ?", "PRIVATE-invalid-status"),
        ("UPDATE playlist_runs SET status = ?", b"PRIVATE-status-bytes"),
        ("UPDATE tracks SET spotify_track_id = ?", "PRIVATE-track-id"),
        ("UPDATE tracks SET spotify_track_id = ?", b"PRIVATE-track-id-bytes"),
        ("UPDATE artists SET spotify_artist_id = ?", "PRIVATE-artist-id"),
        ("UPDATE artists SET spotify_artist_id = ?", b"PRIVATE-artist-id-bytes"),
        ("UPDATE tracks SET name = ?", "   "),
        ("UPDATE tracks SET name = ?", b"PRIVATE-track-name"),
        ("UPDATE artists SET name = ?", "   "),
        ("UPDATE artists SET name = ?", b"PRIVATE-artist-name"),
        ("UPDATE tracks SET catalog_verified = ?", 2),
        ("UPDATE tracks SET catalog_verified = ?", b"PRIVATE-catalog-flag"),
        ("UPDATE chaos_credit_sets SET credits_verified = ?", 2),
        ("UPDATE chaos_credit_sets SET credits_verified = ?", b"PRIVATE-credit-flag"),
    ],
)
def test_appearance_reader_rejects_invalid_raw_metadata_safely(tmp_path, statement, invalid_value):
    path = tmp_path / "history.sqlite3"
    run_id, track_id, artist_id = seed_synthetic_appearance(path)
    with closing(sqlite3.connect(path)) as connection:
        add_credit_snapshot(connection, run_id, track_id, [artist_id], verified=0)
        connection.execute("PRAGMA ignore_check_constraints = ON")
        connection.execute(statement, (invalid_value,))
        connection.commit()
    assert_appearance_read_error_is_safe(path)


@pytest.mark.parametrize("orphan", ["appearance-run", "appearance-track", "primary", "credit"])
def test_appearance_reader_rejects_orphaned_references_instead_of_dropping_rows(tmp_path, orphan):
    path = tmp_path / "history.sqlite3"
    run_id, track_id, artist_id = seed_synthetic_appearance(path)
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA foreign_keys = OFF")
        add_credit_snapshot(connection, run_id, track_id, [artist_id], verified=0)
        if orphan == "appearance-run":
            connection.execute("UPDATE chaos_appearances SET playlist_run_id = 9999")
        elif orphan == "appearance-track":
            connection.execute("UPDATE chaos_appearances SET track_id = 9999")
        elif orphan == "primary":
            connection.execute("UPDATE tracks SET artist_id = 9999")
        else:
            connection.execute("UPDATE chaos_artist_credits SET artist_id = 9999")
        connection.commit()
    assert_appearance_read_error_is_safe(path)


def test_credit_snapshot_schema_enforces_parent_foreign_keys_and_unique_credits(tmp_path):
    path = tmp_path / "history.sqlite3"
    run_id, track_id, artist_id = seed_synthetic_appearance(path)
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            connection.execute(
                "INSERT INTO chaos_credit_sets (playlist_run_id, track_id, credits_verified) VALUES (?, ?, 0)",
                (9999, track_id),
            )
        add_credit_snapshot(connection, run_id, track_id, [artist_id], verified=0)
        with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
            connection.execute(
                "INSERT INTO chaos_artist_credits (playlist_run_id, track_id, artist_id) VALUES (?, ?, ?)",
                (run_id, track_id, artist_id),
            )
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            connection.execute(
                "INSERT INTO chaos_artist_credits (playlist_run_id, track_id, artist_id) VALUES (?, ?, ?)",
                (run_id, track_id, 9999),
            )


def test_v1_backup_preserves_source_and_stays_v1_until_explicit_upgrade(tmp_path, monkeypatch):
    source_path = tmp_path / "source" / "history-v1.sqlite3"
    destination = tmp_path / "backups" / "history-v1-backup.sqlite3"
    with monkeypatch.context() as patch:
        patch.setattr(history_module, "SCHEMA_VERSION", 1)
        patch.setattr(history_module, "_MIGRATIONS", {1: history_module._V1})
        seed_synthetic_appearance(source_path)
    before = database_snapshot(source_path)
    entries_before = sorted(item.name for item in source_path.parent.iterdir())
    report = history_module.backup_history_database(source_path, destination, Settings())
    assert report == {"backup_created": True, "schema_version": 1}
    assert database_snapshot(source_path) == before
    assert sorted(item.name for item in source_path.parent.iterdir()) == entries_before
    with closing(sqlite3.connect(destination)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM listening_events").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM chaos_appearances").fetchone()[0] == 1
        assert connection.execute("PRAGMA quick_check").fetchall() == [("ok",)]
    with opened(destination) as store:
        store.initialize()
        assert store.stats()["schema_version"] == 2
        assert store.stats()["listening_events"] == 1
        appearance = list(store.iter_chaos_appearances())[0]
        assert appearance.track.credits_verified is False
    assert database_snapshot(source_path) == before


def test_current_schema_backup_preserves_verified_credit_snapshot(tmp_path):
    source_path = tmp_path / "source" / "history.sqlite3"
    destination = tmp_path / "backup" / "history.sqlite3"
    run_id, track_id, artist_id = seed_synthetic_appearance(source_path)
    with closing(sqlite3.connect(source_path)) as connection:
        add_credit_snapshot(connection, run_id, track_id, [artist_id], verified=1)
        connection.commit()
    before = database_snapshot(source_path)
    report = history_module.backup_history_database(source_path, destination, Settings())
    assert report == {"backup_created": True, "schema_version": 2}
    assert database_snapshot(source_path) == before
    with opened(destination, read_only=True) as reader:
        reader.initialize()
        assert reader.stats()["listening_events"] == 1
        appearance = list(reader.iter_chaos_appearances())[0]
        assert appearance.track.credits_verified is True
        assert appearance.track.catalog_verified is False


def test_backup_refuses_existing_destination_without_overwriting_it(tmp_path):
    source_path = tmp_path / "history.sqlite3"
    seed_synthetic_appearance(source_path)
    destination = tmp_path / "existing-backup.sqlite3"
    destination.write_bytes(b"PRIVATE-existing-backup-must-be-preserved")
    source_before = database_snapshot(source_path)
    destination_before = database_snapshot(destination)
    with pytest.raises(HistoryError) as error:
        history_module.backup_history_database(source_path, destination, Settings())
    assert "PRIVATE" not in str(error.value)
    assert database_snapshot(source_path) == source_before
    assert database_snapshot(destination) == destination_before


@pytest.mark.parametrize("source_kind", ["missing", "malformed", "unrelated", "future", "WAL"])
def test_backup_rejects_invalid_source_before_creating_destination_directories(
    tmp_path, source_kind
):
    source_path = tmp_path / "source.sqlite3"
    if source_kind == "malformed":
        source_path.write_bytes(b"PRIVATE-not-a-SQLite-database")
    elif source_kind == "unrelated":
        with closing(sqlite3.connect(source_path)) as connection:
            connection.execute("CREATE TABLE unrelated (value TEXT)")
            connection.execute("INSERT INTO unrelated VALUES ('PRIVATE-unrelated-value')")
            connection.commit()
    elif source_kind in {"future", "WAL"}:
        seed_synthetic_appearance(source_path)
        with closing(sqlite3.connect(source_path, isolation_level=None)) as connection:
            if source_kind == "future":
                connection.execute("PRAGMA user_version = 999")
            else:
                assert connection.execute("PRAGMA journal_mode = WAL").fetchone()[0] == "wal"
    source_before = database_snapshot(source_path) if source_path.exists() else None
    entries_before = sorted(item.name for item in tmp_path.iterdir())
    destination = tmp_path / "must-not-create" / "nested" / "backup.sqlite3"
    with pytest.raises(HistoryError) as error:
        history_module.backup_history_database(source_path, destination, Settings())
    assert "PRIVATE" not in str(error.value)
    assert str(source_path) not in str(error.value)
    assert not destination.parent.parent.exists()
    if source_before is not None:
        assert database_snapshot(source_path) == source_before
    else:
        assert not source_path.exists()
    assert sorted(item.name for item in tmp_path.iterdir()) == entries_before


@pytest.mark.skipif(os.name != "posix", reason="POSIX modes do not establish Windows ACL security")
def test_new_backup_file_has_owner_only_posix_permissions(tmp_path):
    source_path = tmp_path / "history.sqlite3"
    destination = tmp_path / "backup.sqlite3"
    seed_synthetic_appearance(source_path)
    history_module.backup_history_database(source_path, destination, Settings())
    assert stat.S_IMODE(destination.stat().st_mode) == 0o600


def test_failed_sqlite_backup_removes_only_its_new_partial_destination(tmp_path, monkeypatch):
    source_path = tmp_path / "source" / "history.sqlite3"
    destination = tmp_path / "backup" / "incomplete.sqlite3"
    seed_synthetic_appearance(source_path)
    before = database_snapshot(source_path)
    original_connect = sqlite3.connect

    class FailingBackupConnection(sqlite3.Connection):
        def backup(self, target, *args, **kwargs):
            target.execute("CREATE TABLE synthetic_partial_copy (value TEXT)")
            raise sqlite3.OperationalError("PRIVATE-simulated-backup-failure")

    def connect_with_failing_backup(*args, **kwargs):
        kwargs["factory"] = FailingBackupConnection
        return original_connect(*args, **kwargs)

    monkeypatch.setattr(history_module.sqlite3, "connect", connect_with_failing_backup)
    with pytest.raises(HistoryError) as error:
        history_module.backup_history_database(source_path, destination, Settings())
    assert "PRIVATE" not in str(error.value)
    assert not destination.exists()
    assert database_snapshot(source_path) == before


def test_backup_deadline_aborts_and_cleans_partial_copy_without_waiting(tmp_path, monkeypatch):
    source_path = tmp_path / "source" / "history.sqlite3"
    destination = tmp_path / "backup" / "timed-out.sqlite3"
    seed_synthetic_appearance(source_path)
    before = database_snapshot(source_path)
    original_connect = sqlite3.connect

    class DeadlineBackupConnection(sqlite3.Connection):
        def backup(self, target, *args, **kwargs):
            target.execute("CREATE TABLE synthetic_partial_copy (value TEXT)")
            kwargs["progress"](sqlite3.SQLITE_OK, 1, 2)
            pytest.fail("The expired deadline must abort backup progress.")

    def connect_with_progress_callback(*args, **kwargs):
        kwargs["factory"] = DeadlineBackupConnection
        return original_connect(*args, **kwargs)

    clock = iter((100.0, 131.0))
    monkeypatch.setattr(history_module, "time", SimpleNamespace(monotonic=lambda: next(clock)))
    monkeypatch.setattr(history_module.sqlite3, "connect", connect_with_progress_callback)
    with pytest.raises(HistoryError, match="timed out"):
        history_module.backup_history_database(source_path, destination, Settings())
    assert not destination.exists()
    assert database_snapshot(source_path) == before


def test_backup_does_not_overwrite_database_created_during_staging(tmp_path, monkeypatch):
    source_path = tmp_path / "source" / "history.sqlite3"
    destination = tmp_path / "backup" / "raced.sqlite3"
    seed_synthetic_appearance(source_path)
    source_before = database_snapshot(source_path)
    original_connect = sqlite3.connect
    raced_snapshots = []

    class RacingBackupConnection(sqlite3.Connection):
        def backup(self, target, *args, **kwargs):
            super().backup(target, *args, **kwargs)
            with closing(original_connect(destination)) as replacement:
                replacement.execute("CREATE TABLE sentinel (value TEXT NOT NULL)")
                replacement.execute(
                    "INSERT INTO sentinel VALUES ('PRIVATE-preserve-this-database')"
                )
                replacement.commit()
            raced_snapshots.append(database_snapshot(destination))

    def connect_with_race(*args, **kwargs):
        assert os.fspath(args[0]) != os.fspath(destination), (
            "The final destination must never be reopened through SQLite."
        )
        kwargs["factory"] = RacingBackupConnection
        return original_connect(*args, **kwargs)

    monkeypatch.setattr(history_module.sqlite3, "connect", connect_with_race)
    with pytest.raises(HistoryError, match="already exists") as error:
        history_module.backup_history_database(source_path, destination, Settings())
    assert "PRIVATE" not in str(error.value)
    assert len(raced_snapshots) == 1
    assert database_snapshot(destination) == raced_snapshots[0]
    with closing(original_connect(destination)) as replacement:
        assert replacement.execute("SELECT value FROM sentinel").fetchone() == (
            "PRIVATE-preserve-this-database",
        )
    assert database_snapshot(source_path) == source_before
    assert list(destination.parent.iterdir()) == [destination]


def test_failed_backup_cleanup_never_removes_final_path_created_by_another_actor(
    tmp_path, monkeypatch
):
    source_path = tmp_path / "source" / "history.sqlite3"
    destination = tmp_path / "backup" / "concurrent-file.sqlite3"
    seed_synthetic_appearance(source_path)
    source_before = database_snapshot(source_path)
    original_connect = sqlite3.connect
    replacement = b"PRIVATE-concurrent-file-must-survive-cleanup"

    class ReplacingFailureConnection(sqlite3.Connection):
        def backup(self, target, *args, **kwargs):
            target.execute("CREATE TABLE incomplete_private_stage (value TEXT)")
            destination.write_bytes(replacement)
            raise sqlite3.OperationalError("PRIVATE-injected-backup-failure")

    def connect_with_failure(*args, **kwargs):
        kwargs["factory"] = ReplacingFailureConnection
        return original_connect(*args, **kwargs)

    monkeypatch.setattr(history_module.sqlite3, "connect", connect_with_failure)
    with pytest.raises(HistoryError) as error:
        history_module.backup_history_database(source_path, destination, Settings())
    assert "PRIVATE" not in str(error.value)
    assert destination.read_bytes() == replacement
    assert list(destination.parent.iterdir()) == [destination]
    assert database_snapshot(source_path) == source_before


def test_backup_refuses_unsupported_safe_publication_without_copy_fallback(tmp_path, monkeypatch):
    source_path = tmp_path / "source" / "history.sqlite3"
    destination = tmp_path / "backup" / "unsupported.sqlite3"
    seed_synthetic_appearance(source_path)
    source_before = database_snapshot(source_path)

    def refuse_link(*args, **kwargs):
        raise OSError("PRIVATE-filesystem-does-not-support-links")

    monkeypatch.setattr(history_module.os, "link", refuse_link)
    with pytest.raises(HistoryError, match="supports hard links") as error:
        history_module.backup_history_database(source_path, destination, Settings())
    assert "PRIVATE" not in str(error.value)
    assert not destination.exists()
    assert list(destination.parent.iterdir()) == []
    assert database_snapshot(source_path) == source_before


def test_backup_publishes_only_completed_private_stage_after_releasing_source(
    tmp_path, monkeypatch
):
    source_path = tmp_path / "source" / "history.sqlite3"
    destination = tmp_path / "backup" / "completed.sqlite3"
    seed_synthetic_appearance(source_path)
    source_before = database_snapshot(source_path)
    original_link = os.link
    publication_checks = []

    def check_then_link(stage_path, final_path):
        assert final_path == destination
        assert not destination.exists()
        assert stage_path.parent.parent == destination.parent
        if os.name != "nt":
            assert stat.S_IMODE(stage_path.parent.stat().st_mode) == 0o700
            assert stat.S_IMODE(stage_path.stat().st_mode) == 0o600
        with closing(sqlite3.connect(stage_path)) as staged:
            assert staged.execute("PRAGMA quick_check").fetchall() == [("ok",)]
            assert staged.execute("SELECT COUNT(*) FROM listening_events").fetchone()[0] == 1
            assert staged.execute("PRAGMA user_version").fetchone()[0] == 2
        # A deterministic exclusive transaction proves the backup has released
        # its source read snapshot before final publication, without timing.
        with closing(sqlite3.connect(source_path, timeout=0, isolation_level=None)) as writer:
            writer.execute("BEGIN EXCLUSIVE")
            writer.rollback()
        publication_checks.append(True)
        return original_link(stage_path, final_path)

    monkeypatch.setattr(history_module.os, "link", check_then_link)
    report = history_module.backup_history_database(source_path, destination, Settings())
    assert report == {"backup_created": True, "schema_version": 2}
    assert publication_checks == [True]
    assert list(destination.parent.iterdir()) == [destination]
    assert database_snapshot(source_path) == source_before
