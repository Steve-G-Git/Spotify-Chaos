"""Evidence summaries use synthetic records and never contact Spotify."""

import hashlib
import json
import sqlite3
from datetime import date, datetime

import pytest

from spotify_chaos.config import Settings
from spotify_chaos.history import HistoryStore
from spotify_chaos.history_models import (
    HistoryError,
    ListeningEvent,
    ListeningEvidence,
    ParsedImport,
)
from spotify_chaos.history_profile import build_history_profile

AS_OF = date(2026, 11, 16)
RECENT = "2026-11-16T12:00:00.000000Z"
OLDER = "2026-06-01T12:00:00.000000Z"
RANKING_KEYS = {
    "top_artists",
    "top_tracks",
    "recent_artists",
    "recent_tracks",
    "older_only_artists",
    "older_only_tracks",
}


class EvidenceStore:
    def __init__(self, rows=()):
        self.rows = tuple(rows)

    def iter_listening_evidence(self):
        return iter(self.rows)


def evidence(**changes):
    defaults = {
        "event_id": 1,
        "artist_id": 1,
        "artist_name": "Invented Artist",
        "spotify_artist_id": None,
        "track_id": 1,
        "track_name": "Invented Recording",
        "spotify_track_id": None,
        "catalog_verified": False,
        "ended_at": RECENT,
        "timestamp_precision": "second",
        "ms_played": 30000,
        "source_format": "extended",
    }
    return ListeningEvidence(**(defaults | changes))


def profile(rows=(), *, settings=None, **options):
    return build_history_profile(
        EvidenceStore(rows), settings or Settings(), as_of=options.pop("as_of", AS_OF), **options
    )


def test_empty_profile_has_counts_and_options_but_no_private_detail_fields():
    result = profile()
    assert result["options"]["as_of"] == "2026-11-16"
    assert result["options"]["timezone"] == "America/Denver"
    assert result["options"]["recent_days"] == 90
    assert result["options"]["recent_start_date"] == "2026-08-19"
    assert result["options"]["recent_start_utc"] == "2026-08-19T06:00:00.000000Z"
    assert result["options"]["as_of_cutoff_utc"] == "2026-11-17T07:00:00.000000Z"
    assert result["options"]["min_listen_seconds"] == 30
    assert result["options"]["details_included"] is False
    assert result["options"]["limit"] == 10
    assert set(result["counts"].values()) == {0}
    assert set(result["listening_ms"].values()) == {0}
    assert RANKING_KEYS.isdisjoint(result)
    assert result["notes"]
    assert json.loads(json.dumps(result)) == result


@pytest.mark.parametrize(
    ("as_of", "before_start", "at_start", "before_cutoff", "at_cutoff", "hours"),
    [
        (
            date(2026, 3, 8),
            "2026-03-08T06:59:59.000000Z",
            "2026-03-08T07:00:00.000000Z",
            "2026-03-09T05:59:59.000000Z",
            "2026-03-09T06:00:00.000000Z",
            23,
        ),
        (
            date(2026, 11, 1),
            "2026-11-01T05:59:59.000000Z",
            "2026-11-01T06:00:00.000000Z",
            "2026-11-02T06:59:59.000000Z",
            "2026-11-02T07:00:00.000000Z",
            25,
        ),
    ],
)
def test_denver_day_bounds_are_inclusive_then_exclusive_across_dst(
    as_of, before_start, at_start, before_cutoff, at_cutoff, hours
):
    rows = [
        evidence(event_id=index, ended_at=instant)
        for index, instant in enumerate((before_start, at_start, before_cutoff, at_cutoff), 1)
    ]
    result = profile(rows, as_of=as_of, recent_days=1)
    assert result["options"]["recent_start_date"] == as_of.isoformat()
    assert result["options"]["recent_start_utc"] == at_start
    assert result["options"]["as_of_cutoff_utc"] == at_cutoff
    elapsed = datetime.fromisoformat(at_cutoff) - datetime.fromisoformat(at_start)
    assert elapsed.total_seconds() == hours * 3600
    assert result["counts"]["total_stored_events"] == 4
    assert result["counts"]["events_after_as_of"] == 1
    assert result["counts"]["eligible_events"] == 3
    assert result["counts"]["recent_qualifying_events"] == 2
    assert result["counts"]["older_qualifying_events"] == 1
    assert result["listening_ms"] == {
        "eligible": 90000,
        "qualifying": 90000,
        "recent_qualifying": 60000,
        "older_qualifying": 30000,
        "short": 0,
    }


def test_repeated_fall_back_local_hour_preserves_both_real_instants():
    result = profile(
        [
            evidence(event_id=1, ended_at="2026-11-01T07:30:00.000000Z"),
            evidence(event_id=2, ended_at="2026-11-01T08:30:00.000000Z"),
        ],
        as_of=date(2026, 11, 1),
        recent_days=1,
    )
    assert result["counts"]["recent_qualifying_events"] == 2


def test_zero_short_and_exact_threshold_records_form_disjoint_buckets():
    rows = [
        evidence(event_id=index, ms_played=duration)
        for index, duration in enumerate((0, 1, 29999, 30000, 60000), 1)
    ]
    result = profile(rows)
    counts = result["counts"]
    assert counts["eligible_events"] == 5
    assert counts["zero_duration_events"] == 1
    assert counts["short_events"] == 2
    assert counts["qualifying_events"] == 2
    assert counts["eligible_events"] == (
        counts["zero_duration_events"] + counts["short_events"] + counts["qualifying_events"]
    )
    assert result["listening_ms"]["eligible"] == 120000
    assert result["listening_ms"]["short"] == 30000
    assert result["listening_ms"]["qualifying"] == 90000


def test_threshold_is_configurable_without_favorite_or_completion_claims():
    result = profile([evidence(ms_played=45000)], min_listen_seconds=60, details=True)
    assert result["counts"]["short_events"] == 1
    assert result["counts"]["qualifying_events"] == 0
    assert result["top_artists"] == result["top_tracks"] == []
    assert result["options"]["min_listen_seconds"] == 60
    notes = " ".join(result["notes"]).casefold()
    assert "duration" in notes
    assert "intent" in notes or "skip" in notes


def test_exclusions_precede_date_buckets_and_all_listening_aggregates():
    denied_id = "E" * 22
    settings = Settings(
        excluded_artist_names=frozenset({"Invented Excluded Artist"}),
        excluded_artist_ids=frozenset({denied_id}),
    )
    rows = [
        evidence(event_id=1, artist_name=" ＢＬＵＥ  October "),
        evidence(event_id=2, artist_name="Invented Excluded Artist"),
        evidence(event_id=3, artist_name="Invented Renamed Artist", spotify_artist_id=denied_id),
        evidence(
            event_id=4,
            artist_name="Invented Excluded Artist",
            ended_at="2027-01-01T12:00:00.000000Z",
        ),
        evidence(
            event_id=5,
            artist_name="Invented Future Artist",
            ended_at="2027-01-01T12:00:00.000000Z",
        ),
        evidence(event_id=6),
    ]
    result = profile(rows, settings=settings, details=True)
    counts = result["counts"]
    assert counts["total_stored_events"] == 6
    assert counts["excluded_events"] == 4
    assert counts["events_after_as_of"] == counts["eligible_events"] == 1
    assert counts["total_stored_events"] == (
        counts["excluded_events"] + counts["events_after_as_of"] + counts["eligible_events"]
    )
    assert result["listening_ms"]["eligible"] == 30000
    assert counts["distinct_eligible_artists"] == 1
    output = json.dumps(result)
    assert "Invented Excluded Artist" not in output
    assert "Invented Renamed Artist" not in output
    assert "Invented Future Artist" not in output
    assert denied_id not in output


def test_default_profile_does_not_disclose_names_or_spotify_ids():
    row = evidence(
        artist_name="Private Invented Artist",
        track_name="Private Invented Recording",
        spotify_artist_id="A" * 22,
        spotify_track_id="T" * 22,
    )
    result = profile([row])
    output = json.dumps(result)
    for private_value in (
        row.artist_name,
        row.track_name,
        row.spotify_artist_id,
        row.spotify_track_id,
    ):
        assert private_value not in output
    assert RANKING_KEYS.isdisjoint(result)


def test_recent_short_play_updates_last_any_without_erasing_older_only_evidence():
    rows = [evidence(ended_at=OLDER), evidence(event_id=2, ms_played=1000)]
    result = profile(rows, details=True)
    assert result["recent_artists"] == result["recent_tracks"] == []
    for key in ("top_artists", "top_tracks", "older_only_artists", "older_only_tracks"):
        (detail,) = result[key]
        assert detail["last_any_listened"] == RECENT
        assert detail["last_qualifying"] == OLDER
        assert detail["last_older_qualifying"] == OLDER
        assert detail["last_recent_qualifying"] is None
        assert detail["eligible_count"] == 2
        assert detail["qualifying_count"] == detail["older_qualifying_count"] == 1
        assert detail["recent_qualifying_count"] == 0
        assert detail["eligible_ms"] == 31000
        assert detail["short_ms"] == 1000
    assert result["counts"]["distinct_older_only_qualifying_artists"] == 1
    assert result["counts"]["distinct_older_only_qualifying_tracks"] == 1


def test_local_identity_counts_keep_distinct_recordings_and_short_only_artists():
    rows = [
        evidence(event_id=1, ended_at=OLDER),
        evidence(event_id=2, track_id=2),
        evidence(event_id=3, artist_id=3, track_id=3, ms_played=100),
    ]
    result = profile(rows)
    counts = result["counts"]
    assert counts["distinct_eligible_artists"] == 2
    assert counts["distinct_eligible_tracks"] == 3
    assert counts["distinct_qualifying_artists"] == 1
    assert counts["distinct_qualifying_tracks"] == 2
    assert counts["distinct_recent_qualifying_artists"] == 1
    assert counts["distinct_recent_qualifying_tracks"] == 1
    assert counts["distinct_older_qualifying_artists"] == 1
    assert counts["distinct_older_qualifying_tracks"] == 1
    assert counts["distinct_older_only_qualifying_artists"] == 0
    assert counts["distinct_older_only_qualifying_tracks"] == 1


@pytest.mark.parametrize("reverse", [False, True])
def test_detail_ranking_and_limits_are_deterministic_and_do_not_limit_summary(reverse):
    rows = []
    for identity, duration, last_second, count in (
        (4, 40000, 1, 2),
        (7, 30000, 3, 2),
        (9, 30000, 4, 2),
        (8, 30000, 4, 2),
        (6, 999999, 5, 1),
    ):
        for offset in range(count):
            rows.append(
                evidence(
                    event_id=len(rows) + 1,
                    artist_id=identity,
                    artist_name=f"Invented Artist {identity}",
                    track_id=identity,
                    track_name=f"Invented Recording {identity}",
                    ms_played=duration,
                    ended_at=f"2026-11-16T12:00:{last_second - offset:02d}.000000Z",
                )
            )
    if reverse:
        rows.reverse()
    result = profile(rows, details=True, limit=4)
    assert [item["artist_id"] for item in result["top_artists"]] == [4, 8, 9, 7]
    assert [item["track_id"] for item in result["top_tracks"]] == [4, 8, 9, 7]
    assert result["counts"]["qualifying_events"] == 9
    assert result["counts"]["distinct_qualifying_artists"] == 5
    assert all(len(result[key]) <= 4 for key in RANKING_KEYS)


def test_recent_rankings_use_recent_evidence_instead_of_lifetime_totals():
    rows = [evidence(event_id=index, ended_at=OLDER) for index in range(1, 11)]
    rows += [
        evidence(event_id=11),
        evidence(event_id=12, artist_id=2, track_id=2),
        evidence(event_id=13, artist_id=2, track_id=2),
    ]
    result = profile(rows, details=True)
    assert [item["artist_id"] for item in result["top_artists"]] == [1, 2]
    assert [item["artist_id"] for item in result["recent_artists"]] == [2, 1]
    assert [item["track_id"] for item in result["recent_tracks"]] == [2, 1]


def test_source_and_precision_counts_exclude_future_and_excluded_rows():
    rows = [
        evidence(source_format="standard", timestamp_precision="minute"),
        evidence(event_id=2),
        evidence(
            event_id=3,
            timestamp_precision="subsecond",
            ended_at="2026-11-16T12:00:00.100000Z",
        ),
        evidence(event_id=4, artist_name="Blue October"),
        evidence(event_id=5, ended_at="2027-01-01T00:00:00.000000Z"),
    ]
    result = profile(rows)
    assert result["eligible_events_by_source_format"] == {"standard": 1, "extended": 2}
    assert result["eligible_events_by_timestamp_precision"] == {
        "minute": 1,
        "second": 1,
        "subsecond": 1,
    }


def test_duration_totals_use_python_integers_above_sqlite_sum_limit():
    duration = 2**63 - 1
    result = profile([evidence(ms_played=duration), evidence(event_id=2, ms_played=duration)])
    assert result["listening_ms"]["eligible"] == duration * 2
    assert result["listening_ms"]["qualifying"] == duration * 2
    assert result["listening_ms"]["recent_qualifying"] == duration * 2
    assert json.loads(json.dumps(result))["listening_ms"]["qualifying"] == duration * 2


@pytest.mark.parametrize(
    "options",
    [
        {"as_of": datetime(2026, 11, 16)},
        {"as_of": "private-invalid-date"},
        {"as_of": None},
        {"as_of": date.max},
        {"as_of": date.min, "recent_days": 2},
        {"recent_days": 0},
        {"recent_days": 36501},
        {"recent_days": True},
        {"recent_days": 1.0},
        {"min_listen_seconds": 0},
        {"min_listen_seconds": 86401},
        {"min_listen_seconds": True},
        {"min_listen_seconds": "private-threshold"},
        {"limit": 0},
        {"limit": 101},
        {"limit": True},
        {"details": 1},
        {"details": "private-details"},
    ],
)
def test_invalid_options_fail_safely(options):
    with pytest.raises(HistoryError) as raised:
        profile(**options)
    assert "private-" not in str(raised.value)


@pytest.mark.parametrize(
    "changes",
    [
        {"event_id": 0},
        {"event_id": True},
        {"artist_id": "private-artist-id"},
        {"artist_id": -1},
        {"artist_name": None},
        {"artist_name": ""},
        {"artist_name": "private\x00artist"},
        {"artist_name": "x" * 4097},
        {"spotify_artist_id": "private-invalid-id"},
        {"spotify_artist_id": True},
        {"track_id": 0},
        {"track_id": 1.0},
        {"track_name": None},
        {"spotify_track_id": "private-invalid-id"},
        {"catalog_verified": 1},
        {"ended_at": "private-invalid-time"},
        {"ended_at": "2026-11-16T12:00:00"},
        {"ended_at": "2026-11-16T12:00:00.000000+00:00"},
        {"ended_at": "2026-02-30T12:00:00.000000Z"},
        {"ended_at": 1},
        {"timestamp_precision": "private-precision"},
        {"timestamp_precision": []},
        {"timestamp_precision": "minute", "ended_at": "2026-11-16T12:00:01.000000Z"},
        {"ended_at": "2026-11-16T12:00:00.000001Z"},
        {"ms_played": -1},
        {"ms_played": True},
        {"ms_played": 1.5},
        {"ms_played": 2**63},
        {"source_format": "private-source"},
        {"source_format": []},
    ],
)
def test_invalid_persisted_values_fail_safely(changes):
    with pytest.raises(HistoryError) as raised:
        profile([evidence(**changes)])
    assert "private" not in str(raised.value).casefold()
    assert "Invented" not in str(raised.value)


def test_non_evidence_object_fails_without_echoing_its_contents():
    with pytest.raises(HistoryError) as raised:
        profile([{"private-record": "private-value"}])
    assert "private" not in str(raised.value).casefold()


@pytest.mark.parametrize(
    "row",
    [
        evidence(artist_name="Blue October", ended_at="private-invalid-time"),
        evidence(ended_at="2027-01-01T00:00:00.000000Z", ms_played="private-duration"),
    ],
)
def test_even_excluded_and_future_records_are_validated_before_skipping(row):
    with pytest.raises(HistoryError) as raised:
        profile([row])
    assert "private" not in str(raised.value).casefold()
    assert "Blue October" not in str(raised.value)


def test_real_store_profile_ignores_chaos_appearances_and_uses_read_only_evidence(tmp_path):
    path = tmp_path / "history.sqlite3"
    event = ListeningEvent(
        artist_name="Invented Genuine Artist",
        track_name="Invented Genuine Recording",
        ended_at=RECENT,
        ms_played=45000,
        timestamp_precision="minute",
        spotify_track_id=None,
        source_format="standard",
    )
    imported = ParsedImport(
        source_name="synthetic-history.json",
        sha256=hashlib.sha256(b"invented-history").hexdigest(),
        source_format="standard",
        records_total=1,
        skipped_non_music=0,
        skipped_excluded=0,
        events=(event,),
    )
    with HistoryStore(path, Settings()) as store:
        store.initialize()
        assert store.import_history([imported]).events_added == 1
    with sqlite3.connect(path) as connection:
        artist_id = connection.execute(
            "INSERT INTO artists(identity_key, name) VALUES (?, ?)",
            ("synthetic-chaos-artist", "Invented Chaos Artist"),
        ).lastrowid
        track_id = connection.execute(
            "INSERT INTO tracks(identity_key, name, artist_id) VALUES (?, ?, ?)",
            ("synthetic-chaos-track", "Invented Chaos Recording", artist_id),
        ).lastrowid
        run_id = connection.execute(
            "INSERT INTO playlist_runs(playlist_date) VALUES (?)", ("2026-11-16",)
        ).lastrowid
        connection.execute(
            "INSERT INTO chaos_appearances(playlist_run_id, track_id, position) VALUES (?, ?, ?)",
            (run_id, track_id, 1),
        )
    with HistoryStore(path, Settings(), read_only=True) as store:
        store.initialize()
        result = build_history_profile(store, Settings(), as_of=AS_OF, details=True)
    assert result["counts"]["total_stored_events"] == 1
    assert result["counts"]["qualifying_events"] == 1
    assert result["listening_ms"]["qualifying"] == 45000
    assert result["top_artists"][0]["artist_name"] == "Invented Genuine Artist"
    assert "Invented Chaos" not in json.dumps(result)
