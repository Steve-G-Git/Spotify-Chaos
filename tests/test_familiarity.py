"""Synthetic, offline checks for explicit familiarity-evidence rules."""

import hashlib
import json
import re
import sqlite3
from dataclasses import FrozenInstanceError, is_dataclass
from datetime import date, datetime

import pytest

from spotify_chaos.config import Settings
from spotify_chaos.decision_rules import FamiliarityPolicy
from spotify_chaos.familiarity import score_history
from spotify_chaos.history import HistoryStore
from spotify_chaos.history_models import (
    HistoryError,
    ListeningEvent,
    ListeningEvidence,
    ParsedImport,
)

AS_OF = date(2026, 11, 16)
BUCKETS = {
    "no_qualifying_evidence",
    "limited_evidence",
    "recent_familiar_evidence",
    "older_familiar_evidence",
    "familiar_below_recent_minimum",
}


class EvidenceStore:
    def __init__(self, rows=()):
        self.rows = tuple(rows)

    def iter_listening_evidence(self):
        return iter(self.rows)


def evidence(**changes):
    values = {
        "event_id": 1,
        "artist_id": 1,
        "artist_name": "Invented Evidence Artist",
        "spotify_artist_id": None,
        "track_id": 1,
        "track_name": "Invented Evidence Recording",
        "spotify_track_id": None,
        "catalog_verified": False,
        "ended_at": "2026-11-16T12:00:00.000000Z",
        "timestamp_precision": "second",
        "ms_played": 30000,
        "source_format": "extended",
    }
    return ListeningEvidence(**(values | changes))


def scored(rows=(), *, settings=None, policy=None, as_of=AS_OF):
    return score_history(
        EvidenceStore(rows),
        settings or Settings(),
        as_of=as_of,
        policy=policy or FamiliarityPolicy(),
    )


def three_plays(**changes):
    return [
        evidence(event_id=index, ended_at=timestamp, **changes)
        for index, timestamp in enumerate(
            (
                "2026-11-15T12:00:00.000000Z",
                "2026-11-16T12:00:00.000000Z",
                "2026-11-16T13:00:00.000000Z",
            ),
            1,
        )
    ]


def test_empty_history_has_zero_bucket_counts_and_explicit_policy_options():
    result = scored()
    assert is_dataclass(result)
    assert result.artists == result.tracks == ()
    assert set(result.counts["artist_buckets"]) == BUCKETS
    assert set(result.counts["track_buckets"]) == BUCKETS
    assert set(result.counts["artist_buckets"].values()) == {0}
    assert set(result.counts["track_buckets"].values()) == {0}
    assert result.counts["total_stored_events"] == 0
    assert result.options["as_of"] == "2026-11-16"
    assert result.options["timezone"] == "America/Denver"
    assert result.options["min_listen_seconds"] == 30
    assert result.options["recent_days"] == 90
    assert result.options["min_qualifying_plays"] == 3
    assert result.options["min_qualifying_days"] == 2
    assert result.options["min_recent_plays"] == 1
    assert "details_included" not in result.options
    assert "limit" not in result.options


def test_exact_default_thresholds_produce_explainable_score_and_frozen_models():
    result = scored(
        three_plays(catalog_verified=True, spotify_artist_id="A" * 22, spotify_track_id="T" * 22)
    )
    (artist,) = result.artists
    (track,) = result.tracks
    for identity in (artist, track):
        assert is_dataclass(identity)
        assert identity.identity_id == 1
        assert identity.qualifying_plays == 3
        assert identity.qualifying_days == 2
        assert identity.recent_qualifying_plays == 3
        assert identity.recent_qualifying_days == 2
        assert identity.components == {"repeat_points": 12, "day_points": 12, "recent_points": 18}
        assert identity.score == 42
        assert identity.bucket == "recent_familiar_evidence"
        assert isinstance(identity.reasons, tuple)
        assert identity.reasons
        assert re.search(r"\d", " ".join(identity.reasons))
        assert identity.artist_name not in " ".join(identity.reasons)
        assert "Invented Evidence Recording" not in " ".join(identity.reasons)
        assert "A" * 22 not in " ".join(identity.reasons)
        assert "T" * 22 not in " ".join(identity.reasons)
    assert artist.kind == "artist"
    assert artist.artist_id == artist.identity_id
    assert artist.track_id is artist.track_name is artist.spotify_track_id is None
    assert artist.catalog_verified is False
    assert track.kind == "track"
    assert track.track_id == track.identity_id
    assert track.catalog_verified is True
    assert result.counts["artist_buckets"]["recent_familiar_evidence"] == 1
    assert result.counts["track_buckets"]["recent_familiar_evidence"] == 1
    with pytest.raises(FrozenInstanceError):
        track.score = 0
    with pytest.raises(FrozenInstanceError):
        result.artists = ()


def test_repeated_plays_on_one_denver_day_remain_limited_despite_high_score():
    rows = [
        evidence(event_id=index, ended_at=f"2026-11-16T12:{index:02d}:00.000000Z")
        for index in range(1, 31)
    ]
    result = scored(rows)
    for identity in (*result.artists, *result.tracks):
        assert identity.qualifying_plays == 30
        assert identity.qualifying_days == 1
        assert identity.score == 76
        assert identity.bucket == "limited_evidence"


def test_policy_thresholds_do_not_add_a_hidden_numeric_score_gate():
    policy = FamiliarityPolicy(min_qualifying_plays=1, min_qualifying_days=1)
    result = scored([evidence()], policy=policy)
    for identity in (*result.artists, *result.tracks):
        assert identity.score == 16
        assert identity.bucket == "recent_familiar_evidence"


@pytest.mark.parametrize(
    ("as_of", "timestamps", "plays", "recent_plays", "expected_score"),
    [
        (
            date(2026, 3, 8),
            (
                "2026-03-08T06:59:59.000000Z",
                "2026-03-08T07:00:00.000000Z",
                "2026-03-08T09:00:00.000000Z",
            ),
            3,
            2,
            36,
        ),
        (
            date(2026, 11, 1),
            (
                "2026-11-01T05:59:59.000000Z",
                "2026-11-01T06:00:00.000000Z",
                "2026-11-01T07:30:00.000000Z",
                "2026-11-01T08:30:00.000000Z",
            ),
            4,
            3,
            46,
        ),
    ],
)
def test_distinct_qualifying_days_use_denver_dates_across_dst(
    as_of, timestamps, plays, recent_plays, expected_score
):
    rows = [
        evidence(event_id=index, ended_at=timestamp)
        for index, timestamp in enumerate(timestamps, 1)
    ]
    result = scored(rows, as_of=as_of, policy=FamiliarityPolicy(recent_days=1))
    for identity in (*result.artists, *result.tracks):
        assert identity.qualifying_plays == plays
        assert identity.qualifying_days == 2
        assert identity.recent_qualifying_plays == recent_plays
        assert identity.recent_qualifying_days == 1
        assert identity.score == expected_score
        assert identity.bucket == "recent_familiar_evidence"


def test_recent_start_is_inclusive_and_next_denver_midnight_is_exclusive():
    rows = [
        evidence(event_id=index, ended_at=timestamp)
        for index, timestamp in enumerate(
            (
                "2026-08-19T05:59:59.000000Z",
                "2026-08-19T06:00:00.000000Z",
                "2026-11-17T06:59:59.000000Z",
                "2026-11-17T07:00:00.000000Z",
            ),
            1,
        )
    ]
    result = scored(rows)
    for identity in (*result.artists, *result.tracks):
        assert identity.qualifying_plays == identity.qualifying_days == 3
        assert identity.recent_qualifying_plays == identity.recent_qualifying_days == 2
        assert identity.score == 42
    assert result.counts["events_after_as_of"] == 1
    assert result.options["recent_start_utc"] == "2026-08-19T06:00:00.000000Z"
    assert result.options["as_of_cutoff_utc"] == "2026-11-17T07:00:00.000000Z"


def test_older_familiar_evidence_uses_all_qualifying_history():
    rows = [
        evidence(event_id=index, ended_at=timestamp)
        for index, timestamp in enumerate(
            (
                "2010-01-01T12:00:00.000000Z",
                "2010-01-02T12:00:00.000000Z",
                "2020-01-03T12:00:00.000000Z",
            ),
            1,
        )
    ]
    result = scored(rows, policy=FamiliarityPolicy(min_recent_plays=5))
    for identity in (*result.artists, *result.tracks):
        assert identity.qualifying_plays == identity.qualifying_days == 3
        assert identity.recent_qualifying_plays == identity.recent_qualifying_days == 0
        assert identity.components == {"repeat_points": 12, "day_points": 18, "recent_points": 0}
        assert identity.score == 30
        assert identity.bucket == "older_familiar_evidence"


def test_positive_recent_evidence_below_configured_minimum_has_its_own_bucket():
    rows = [
        evidence(event_id=1, ended_at="2026-01-01T12:00:00.000000Z"),
        evidence(event_id=2, ended_at="2026-01-02T12:00:00.000000Z"),
        evidence(event_id=3),
    ]
    result = scored(rows, policy=FamiliarityPolicy(min_recent_plays=2))
    for identity in (*result.artists, *result.tracks):
        assert identity.qualifying_plays == identity.qualifying_days == 3
        assert identity.recent_qualifying_plays == 1
        assert identity.score == 36
        assert identity.bucket == "familiar_below_recent_minimum"


def test_configured_duration_threshold_controls_qualifying_days_and_buckets():
    rows = [
        evidence(event_id=1, ended_at="2026-11-15T12:00:00.000000Z", ms_played=59999),
        evidence(event_id=2, ms_played=60000),
        evidence(event_id=3, ms_played=0),
    ]
    policy = FamiliarityPolicy(min_listen_seconds=60, min_qualifying_plays=1, min_qualifying_days=1)
    result = scored(rows, policy=policy)
    for identity in (*result.artists, *result.tracks):
        assert identity.qualifying_plays == identity.qualifying_days == 1
        assert identity.short_events == identity.zero_duration_events == 1
        assert identity.score == 16
        assert identity.bucket == "recent_familiar_evidence"


def test_last_any_retains_short_and_zero_events_without_changing_last_qualifying():
    rows = three_plays() + [
        evidence(event_id=4, ended_at="2026-11-16T15:00:00.000000Z", ms_played=1000),
        evidence(event_id=5, ended_at="2026-11-16T16:00:00.000000Z", ms_played=0),
    ]
    result = scored(rows)
    for identity in (*result.artists, *result.tracks):
        assert identity.qualifying_plays == 3
        assert identity.short_events == identity.zero_duration_events == 1
        assert identity.last_any_listened == "2026-11-16T16:00:00.000000Z"
        assert identity.last_qualifying == "2026-11-16T13:00:00.000000Z"
        assert identity.score == 42


def test_short_and_zero_only_identities_keep_no_qualifying_evidence_bucket():
    result = scored([evidence(ms_played=0), evidence(event_id=2, ms_played=29999)])
    for identity in (*result.artists, *result.tracks):
        assert identity.score == 0
        assert identity.components == {"repeat_points": 0, "day_points": 0, "recent_points": 0}
        assert identity.qualifying_plays == identity.qualifying_days == 0
        assert identity.recent_qualifying_plays == identity.recent_qualifying_days == 0
        assert identity.short_events == identity.zero_duration_events == 1
        assert identity.last_qualifying is None
        assert identity.bucket == "no_qualifying_evidence"
    assert result.counts["artist_buckets"]["no_qualifying_evidence"] == 1
    assert result.counts["track_buckets"]["no_qualifying_evidence"] == 1


@pytest.mark.parametrize("second_duration", [0, 1000, 30000])
def test_artist_familiarity_does_not_transfer_to_an_unqualified_or_limited_recording(
    second_duration,
):
    rows = three_plays() + [
        evidence(
            event_id=4, track_id=2, track_name="Invented Other Recording", ms_played=second_duration
        )
    ]
    result = scored(rows)
    (artist,) = result.artists
    first, second = result.tracks
    assert artist.bucket == first.bucket == "recent_familiar_evidence"
    assert second.track_id == second.identity_id == 2
    assert second.artist_id == artist.artist_id
    assert second.qualifying_plays == (1 if second_duration >= 30000 else 0)
    assert second.bucket == (
        "limited_evidence" if second_duration >= 30000 else "no_qualifying_evidence"
    )


def test_repeat_day_and_recent_score_components_cap_independently():
    rows = [
        evidence(
            event_id=index,
            ended_at=f"2026-11-{12 + index % 5:02d}T12:{index:02d}:00.000000Z",
        )
        for index in range(1, 13)
    ]
    result = scored(rows)
    for identity in (*result.artists, *result.tracks):
        assert identity.qualifying_plays == identity.recent_qualifying_plays == 12
        assert identity.qualifying_days == identity.recent_qualifying_days == 5
        assert identity.components == {"repeat_points": 40, "day_points": 30, "recent_points": 30}
        assert identity.score == 100


@pytest.mark.parametrize("reverse", [False, True])
def test_output_identity_order_is_stable_local_id_order_not_score_order(reverse):
    rows = three_plays(artist_id=8, track_id=9)
    rows.append(evidence(event_id=4, artist_id=2, track_id=3))
    if reverse:
        rows.reverse()
    result = scored(rows)
    assert isinstance(result.artists, tuple) and isinstance(result.tracks, tuple)
    assert [identity.identity_id for identity in result.artists] == [2, 8]
    assert [identity.identity_id for identity in result.tracks] == [3, 9]
    assert result.artists[0].score < result.artists[1].score
    assert sum(result.counts["artist_buckets"].values()) == len(result.artists)
    assert sum(result.counts["track_buckets"].values()) == len(result.tracks)


def test_excluded_names_and_known_ids_and_future_events_never_add_familiarity():
    denied_id = "E" * 22
    settings = Settings(
        excluded_artist_names=frozenset({"Invented Exclusion"}),
        excluded_artist_ids=frozenset({denied_id}),
    )
    rows = [
        evidence(event_id=1, artist_id=2, track_id=2, artist_name=" ＢＬＵＥ  October "),
        evidence(event_id=2, artist_id=3, track_id=3, artist_name="Invented Exclusion"),
        evidence(event_id=3, artist_id=4, track_id=4, spotify_artist_id=denied_id),
        evidence(event_id=4, ended_at="2026-11-17T07:00:00.000000Z"),
        evidence(event_id=5),
    ]
    result = scored(rows, settings=settings)
    (artist,) = result.artists
    (track,) = result.tracks
    assert artist.qualifying_plays == track.qualifying_plays == 1
    assert result.counts["excluded_events"] == 3
    assert result.counts["events_after_as_of"] == 1
    assert result.counts["eligible_events"] == 1
    assert result.counts["artist_buckets"]["limited_evidence"] == 1
    assert result.counts["track_buckets"]["limited_evidence"] == 1
    assert denied_id not in json.dumps(result.options)
    assert denied_id not in " ".join((*artist.reasons, *track.reasons))


@pytest.mark.parametrize(
    "row",
    [
        evidence(artist_name="Blue October", ended_at="private-invalid-time"),
        evidence(ended_at="2027-01-01T12:00:00.000000Z", ms_played="private-duration"),
        evidence(timestamp_precision=[]),
        evidence(spotify_track_id="private-invalid-id"),
    ],
)
def test_invalid_persisted_evidence_fails_before_exclusions_or_future_filters(row):
    with pytest.raises(HistoryError) as raised:
        scored([row])
    message = str(raised.value)
    assert "private" not in message.casefold()
    assert "Blue October" not in message
    assert "Invented Evidence" not in message


@pytest.mark.parametrize("as_of", [datetime(2026, 11, 16), date.max, "private-invalid-date"])
def test_invalid_as_of_options_fail_without_echoing_values(as_of):
    with pytest.raises(HistoryError) as raised:
        scored(as_of=as_of)
    assert "private" not in str(raised.value).casefold()


def test_utc_instant_that_overflows_denver_calendar_conversion_fails_safely():
    with pytest.raises(HistoryError) as raised:
        scored([evidence(ended_at="0001-01-01T00:00:00.000000Z")])
    assert "0001" not in str(raised.value)
    assert "Invented Evidence" not in str(raised.value)


def test_large_duration_totals_do_not_overflow_or_change_per_play_weights():
    result = scored(three_plays(ms_played=2**63 - 1))
    for identity in (*result.artists, *result.tracks):
        assert identity.qualifying_plays == 3
        assert identity.qualifying_days == 2
        assert identity.score == 42
    assert result.counts["qualifying_events"] == 3


def test_real_store_chaos_only_recording_has_no_familiarity_and_large_sums_stay_safe(tmp_path):
    path = tmp_path / "history.sqlite3"
    events = tuple(
        ListeningEvent(
            artist_name=row.artist_name,
            track_name=row.track_name,
            ended_at=row.ended_at,
            ms_played=2**63 - 1,
            timestamp_precision="minute",
            spotify_track_id=None,
            source_format="standard",
        )
        for row in three_plays()
    )
    imported = ParsedImport(
        source_name="synthetic-history.json",
        sha256=hashlib.sha256(b"invented-familiarity-history").hexdigest(),
        source_format="standard",
        records_total=3,
        skipped_non_music=0,
        skipped_excluded=0,
        events=events,
    )
    with HistoryStore(path, Settings()) as store:
        store.initialize()
        assert store.import_history([imported]).events_added == 3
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
        result = score_history(store, Settings(), as_of=AS_OF, policy=FamiliarityPolicy())
    (artist,) = result.artists
    (track,) = result.tracks
    assert artist.artist_name == "Invented Evidence Artist"
    assert track.track_name == "Invented Evidence Recording"
    assert artist.qualifying_plays == track.qualifying_plays == 3
    assert artist.score == track.score == 42
    assert result.counts["total_stored_events"] == 3
