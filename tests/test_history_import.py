import hashlib
import json

import pytest

from spotify_chaos.config import Settings
from spotify_chaos.history_import import (
    MAX_TEXT_LENGTH,
    discover_history_files,
    parse_history_file,
)
from spotify_chaos.history_models import HistoryError

TRACK_ID = "0" * 22


def standard(**changes):
    row = {
        "endTime": "2026-11-14 18:20",
        "artistName": "Test Artist",
        "trackName": "Test Song (Live)",
        "msPlayed": 123456,
    }
    return row | changes


def extended(**changes):
    row = {
        "ts": "2026-11-14T18:20:35Z",
        "ms_played": 123456,
        "master_metadata_track_name": "Test Song (Live)",
        "master_metadata_album_artist_name": "Test Artist",
        "spotify_track_uri": f"spotify:track:{TRACK_ID}",
        "episode_name": None,
        "episode_show_name": None,
        "spotify_episode_uri": None,
        # Unused private export fields must never be persisted or echoed.
        "ip_addr": "192.0.2.42",
        "platform": "example-device",
    }
    return row | changes


def write_history(tmp_path, records, filename="history.json", *, bom=False):
    path = tmp_path / filename
    text = json.dumps(records, ensure_ascii=False)
    path.write_text(text, encoding="utf-8-sig" if bom else "utf-8")
    return path


def test_standard_music_utc_normalization_digest_and_private_provenance(tmp_path):
    path = write_history(
        tmp_path,
        [standard(artistName="  Test\tArtist ", trackName="Test Song (Live)")],
        bom=True,
    )
    parsed = parse_history_file(path, Settings())
    assert parsed.source_format == "standard"
    assert parsed.source_name == "history.json"
    assert parsed.sha256 == hashlib.sha256(path.read_bytes()).hexdigest()
    assert parsed.records_total == 1
    (event,) = parsed.events
    assert event.artist_name == "Test Artist"
    assert event.track_name == "Test Song (Live)"
    assert event.ended_at == "2026-11-14T18:20:00.000000Z"
    assert event.timestamp_precision == "minute"
    assert event.spotify_track_id is None


def test_extended_offset_and_multi_year_history(tmp_path):
    path = write_history(
        tmp_path,
        [
            extended(ts="2011-12-31T23:45:35-07:00"),
            extended(ts="2026-11-14T19:20:35.120000+01:00"),
        ],
    )
    parsed = parse_history_file(path, Settings())
    assert parsed.source_format == "extended"
    assert [event.ended_at for event in parsed.events] == [
        "2012-01-01T06:45:35.000000Z",
        "2026-11-14T18:20:35.120000Z",
    ]
    assert [event.timestamp_precision for event in parsed.events] == ["second", "subsecond"]
    assert all(event.spotify_track_id == TRACK_ID for event in parsed.events)
    assert not hasattr(parsed.events[0], "ip_addr")


def test_names_preserve_version_and_punctuation(tmp_path):
    path = write_history(
        tmp_path,
        [
            standard(trackName="  Ｓｏｎｇ  (Live) "),
            standard(trackName="Song (2026 Remaster)"),
            standard(trackName="Song!"),
        ],
    )
    parsed = parse_history_file(path, Settings())
    assert [event.track_name for event in parsed.events] == [
        "Song (Live)",
        "Song (2026 Remaster)",
        "Song!",
    ]


@pytest.mark.parametrize("source_format", ["standard", "extended"])
@pytest.mark.parametrize("length", [1274, MAX_TEXT_LENGTH])
def test_long_music_titles_are_preserved_in_full(tmp_path, source_format, length):
    prefix = "Invented Title: "
    title = prefix + "x" * (length - len(prefix))
    row = (
        standard(trackName=title)
        if source_format == "standard"
        else extended(master_metadata_track_name=title)
    )
    parsed = parse_history_file(write_history(tmp_path, [row]), Settings())
    (event,) = parsed.events
    assert len(event.track_name) == length
    assert event.track_name == title


@pytest.mark.parametrize("source_format", ["standard", "extended"])
def test_music_titles_above_bound_fail_without_exposing_contents(tmp_path, source_format):
    title = "Invented private metadata " + "x" * MAX_TEXT_LENGTH
    row = (
        standard(trackName=title)
        if source_format == "standard"
        else extended(master_metadata_track_name=title)
    )
    path = write_history(tmp_path, [row])
    with pytest.raises(HistoryError, match=str(MAX_TEXT_LENGTH)) as raised:
        parse_history_file(path, Settings())
    assert "Invented private metadata" not in str(raised.value)
    assert str(path) not in str(raised.value)


def test_excluded_artists_cannot_become_positive_evidence(tmp_path):
    path = write_history(
        tmp_path,
        [
            standard(artistName=" ＢＬＵＥ\tOctober "),
            standard(artistName="Other Exclusion"),
            standard(),
        ],
    )
    settings = Settings(excluded_artist_names=frozenset({"other exclusion"}))
    parsed = parse_history_file(path, settings)
    assert parsed.records_total == 3
    assert parsed.skipped_excluded == 2
    assert len(parsed.events) == 1
    assert parsed.events[0].artist_name == "Test Artist"


def test_excluded_but_corrupt_music_fails_instead_of_being_hidden(tmp_path):
    path = write_history(tmp_path, [standard(artistName="Blue October", msPlayed=True)])
    with pytest.raises(HistoryError, match="duration"):
        parse_history_file(path, Settings())


def test_podcasts_audiobooks_and_unavailable_tracks_are_counted_separately(tmp_path):
    podcast = extended(
        master_metadata_track_name=None,
        master_metadata_album_artist_name=None,
        spotify_track_uri=None,
        episode_name="Example Episode",
        spotify_episode_uri=f"spotify:episode:{TRACK_ID}",
    )
    audiobook = extended(
        master_metadata_track_name=None,
        master_metadata_album_artist_name=None,
        spotify_track_uri=None,
        audiobook_title="Example Audiobook",
    )
    unavailable = extended(
        master_metadata_track_name=None,
        master_metadata_album_artist_name=None,
    )
    path = write_history(tmp_path, [podcast, audiobook, unavailable, extended()])
    parsed = parse_history_file(path, Settings())
    assert parsed.skipped_non_music == 3
    assert len(parsed.events) == 1


def test_explicit_episode_in_uri_is_not_music(tmp_path):
    path = write_history(
        tmp_path,
        [
            extended(
                master_metadata_track_name=None,
                master_metadata_album_artist_name=None,
                spotify_track_uri=f"spotify:episode:{TRACK_ID}",
            )
        ],
    )
    assert parse_history_file(path, Settings()).skipped_non_music == 1


def test_missing_uri_does_not_invent_catalog_identity(tmp_path):
    row = extended()
    del row["spotify_track_uri"]
    path = write_history(tmp_path, [row, extended(spotify_track_uri=None)])
    assert all(
        event.spotify_track_id is None for event in parse_history_file(path, Settings()).events
    )


def test_empty_array_is_an_explicit_empty_import(tmp_path):
    parsed = parse_history_file(write_history(tmp_path, []), Settings())
    assert parsed.source_format == "empty"
    assert parsed.records_total == 0
    assert parsed.events == ()


@pytest.mark.parametrize("duration", [-1, True, False, None, 1.2, "123", 2**63])
def test_bad_durations_fail(tmp_path, duration):
    path = write_history(tmp_path, [standard(msPlayed=duration)])
    with pytest.raises(HistoryError, match="duration"):
        parse_history_file(path, Settings())


@pytest.mark.parametrize(
    "timestamp",
    [
        "2026-11-14T18:20:35",
        "2026-02-30T18:20:35Z",
        "not-a-date",
        "2026-11-14T18:20:35.1234567Z",
        "2026-11-14T18:20:35+25:00",
        "2026-11-14T18:20:35+00:60",
        "2026-11-14T18:20:35+01:99",
        None,
    ],
)
def test_bad_extended_timestamps_fail(tmp_path, timestamp):
    path = write_history(tmp_path, [extended(ts=timestamp)])
    with pytest.raises(HistoryError, match="timestamp"):
        parse_history_file(path, Settings())


@pytest.mark.parametrize(
    "timestamp",
    [
        "2026-11-14T18:20:00Z",
        "2026-02-30 18:20",
        "2026-11-14 18:20:01",
        True,
    ],
)
def test_bad_standard_timestamps_fail(tmp_path, timestamp):
    path = write_history(tmp_path, [standard(endTime=timestamp)])
    with pytest.raises(HistoryError, match="timestamp"):
        parse_history_file(path, Settings())


@pytest.mark.parametrize(
    "uri",
    [
        "",
        "spotify:track:short",
        "spotify:artist:" + TRACK_ID,
        "https://open.spotify.com/track/" + TRACK_ID,
        True,
        "spotify:track:" + "!" * 22,
    ],
)
def test_invalid_track_uris_fail(tmp_path, uri):
    path = write_history(tmp_path, [extended(spotify_track_uri=uri)])
    with pytest.raises(HistoryError, match="URI"):
        parse_history_file(path, Settings())


@pytest.mark.parametrize(
    "changes",
    [
        {"artistName": ""},
        {"trackName": "  "},
        {"artistName": 123},
        {"artistName": None},
        {"trackName": "bad\x00name"},
        {"trackName": "x" * (MAX_TEXT_LENGTH + 1)},
    ],
)
def test_invalid_music_metadata_fails(tmp_path, changes):
    with pytest.raises(HistoryError):
        parse_history_file(write_history(tmp_path, [standard(**changes)]), Settings())


def test_missing_music_metadata_is_not_treated_as_removed(tmp_path):
    row = standard(artistName=None)
    del row["trackName"]
    with pytest.raises(HistoryError):
        parse_history_file(write_history(tmp_path, [row]), Settings())


def test_conflicting_music_and_podcast_metadata_fails(tmp_path):
    with pytest.raises(HistoryError, match="conflicting"):
        parse_history_file(write_history(tmp_path, [extended(episode_name="Episode")]), Settings())


@pytest.mark.parametrize("records", [{}, "private-value", [None], [42], [[]], [{}]])
def test_invalid_json_shapes_fail(tmp_path, records):
    with pytest.raises(HistoryError):
        parse_history_file(write_history(tmp_path, records), Settings())


def test_mixed_source_formats_fail(tmp_path):
    with pytest.raises(HistoryError, match="separate files"):
        parse_history_file(write_history(tmp_path, [standard(), extended()]), Settings())


def test_ambiguous_row_formats_fail(tmp_path):
    with pytest.raises(HistoryError, match="ambiguous"):
        parse_history_file(write_history(tmp_path, [standard() | extended()]), Settings())


@pytest.mark.parametrize(
    "contents",
    [
        b"not-json",
        b"\xff",
        b'[{"endTime":"x","endTime":"y"}]',
        b'[{"msPlayed":NaN}]',
        b'[{"msPlayed":Infinity}]',
        b'[{"msPlayed":-Infinity}]',
    ],
)
def test_corrupt_json_never_echoes_raw_contents(tmp_path, contents):
    path = tmp_path / "private-file-name.json"
    path.write_bytes(contents)
    with pytest.raises(HistoryError) as raised:
        parse_history_file(path, Settings())
    message = str(raised.value)
    assert "private-file-name" not in message
    assert str(tmp_path) not in message
    assert "endTime" not in message
    assert "msPlayed" not in message


def test_private_values_and_paths_do_not_appear_in_row_errors(tmp_path):
    secret = "private-listening-metadata-value"
    path = write_history(
        tmp_path, [standard(artistName=secret, msPlayed=secret)], filename=secret + ".json"
    )
    with pytest.raises(HistoryError) as raised:
        parse_history_file(path, Settings())
    assert secret not in str(raised.value)
    assert str(tmp_path) not in str(raised.value)
    assert "record 1" in str(raised.value)


def test_invalid_unicode_is_sanitized(tmp_path):
    path = tmp_path / "history.json"
    row = standard(trackName="\ud800")
    path.write_text(json.dumps([row]), encoding="utf-8")
    with pytest.raises(HistoryError, match="Unicode"):
        parse_history_file(path, Settings())


def test_oversized_file_is_bounded_before_json_decoding(tmp_path, monkeypatch):
    monkeypatch.setattr("spotify_chaos.history_import.MAX_HISTORY_BYTES", 32)
    path = tmp_path / "large.json"
    path.write_bytes(b" " * 33)
    with pytest.raises(HistoryError, match="64 MiB"):
        parse_history_file(path, Settings())


def test_missing_file_error_does_not_echo_path(tmp_path):
    missing = tmp_path / "private-name.json"
    with pytest.raises(HistoryError) as raised:
        parse_history_file(missing, Settings())
    assert "private-name" not in str(raised.value)
    assert str(tmp_path) not in str(raised.value)


def test_discovery_is_deterministic_recursive_and_deduplicates_paths(tmp_path):
    nested = tmp_path / "nested"
    nested.mkdir()
    a = write_history(tmp_path, [], filename="StreamingHistory_music_0.json")
    b = write_history(nested, [], filename="Streaming_History_Audio_2024_0.json")
    write_history(tmp_path, [], filename="account-private-data.json")
    write_history(tmp_path, [], filename="Streaming_History_Video_2024_0.json")
    expected = tuple(sorted([a.resolve(), b.resolve()], key=lambda path: str(path).casefold()))
    assert discover_history_files([tmp_path, a]) == expected


def test_explicit_nonstandard_json_filename_is_allowed(tmp_path):
    path = write_history(tmp_path, [], filename="my-history.json")
    assert discover_history_files([path]) == (path.resolve(),)


@pytest.mark.parametrize("name", ["missing", "history.zip", "history.txt"])
def test_invalid_discovery_paths_fail_without_exposing_path(tmp_path, name):
    path = tmp_path / name
    if name != "missing":
        path.write_text("[]", encoding="utf-8")
    with pytest.raises(HistoryError) as raised:
        discover_history_files([path])
    assert str(tmp_path) not in str(raised.value)


def test_empty_directory_or_no_supplied_paths_fails(tmp_path):
    with pytest.raises(HistoryError, match="No matching"):
        discover_history_files([tmp_path])
    with pytest.raises(HistoryError, match="No matching"):
        discover_history_files([])
