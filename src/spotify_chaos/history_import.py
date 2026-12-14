"""Parse private Spotify exports locally, without contacting Spotify.

Standard ``endTime`` values have minute precision and are interpreted as UTC.
Extended timestamps must include an offset; that offset is converted to UTC.
Names retain version text and punctuation. Imports do not establish that a
recording is available in Spotify's current catalog.
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path

from .config import Settings
from .history_models import HistoryError, ListeningEvent, ParsedImport

MAX_HISTORY_BYTES = 64 * 1024 * 1024
MAX_TEXT_LENGTH = 4096
MAX_MS_PLAYED = 2**63 - 1
_STANDARD_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}\Z")
_EXTENDED_TIME = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?P<fraction>\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])\Z"
)
_TRACK_URI = re.compile(r"spotify:track:([A-Za-z0-9]{22})\Z")
_OTHER_URI = re.compile(r"spotify:(?:episode|audiobook|chapter):[A-Za-z0-9]{22}\Z")
_OTHER_FIELDS = (
    "episodeName",
    "showName",
    "episode_name",
    "episode_show_name",
    "spotify_episode_uri",
    "audiobook_title",
    "audiobook_chapter_title",
    "audiobook_uri",
    "audiobook_chapter_uri",
)


def _row_error(index: int, reason: str) -> HistoryError:
    return HistoryError(f"History record {index}: {reason} No records were imported.")


def _text(value: object, index: int, label: str) -> str:
    if not isinstance(value, str) or not value or len(value) > MAX_TEXT_LENGTH:
        raise _row_error(
            index, f"{label} must be a nonempty text value of at most {MAX_TEXT_LENGTH} characters."
        )
    normalized = " ".join(unicodedata.normalize("NFKC", value).split())
    if not normalized or len(normalized) > MAX_TEXT_LENGTH:
        raise _row_error(index, f"{label} is empty or too long after normalization.")
    if any(unicodedata.category(character) == "Cc" for character in normalized):
        raise _row_error(index, f"{label} contains unsupported control characters.")
    try:
        normalized.encode("utf-8")
    except UnicodeEncodeError:
        raise _row_error(index, f"{label} contains invalid Unicode.") from None
    return normalized


def _milliseconds(value: object, index: int) -> int:
    if type(value) is not int or not 0 <= value <= MAX_MS_PLAYED:
        raise _row_error(index, "Listening duration must be a nonnegative 64-bit integer.")
    return value


def _timestamp(value: object, index: int, source_format: str) -> tuple[str, str]:
    if not isinstance(value, str) or len(value) > 64:
        raise _row_error(index, "The listening timestamp is missing or invalid.")
    try:
        if source_format == "standard":
            if _STANDARD_TIME.fullmatch(value) is None:
                raise ValueError
            timestamp = datetime.strptime(value, "%Y-%m-%d %H:%M").replace(tzinfo=UTC)
            precision = "minute"
        else:
            match = _EXTENDED_TIME.fullmatch(value)
            if match is None:
                raise ValueError
            timestamp = datetime.fromisoformat(value).astimezone(UTC)
            precision = "subsecond" if match.group("fraction") else "second"
        return timestamp.isoformat(timespec="microseconds").replace("+00:00", "Z"), precision
    except (ValueError, OverflowError):
        raise _row_error(
            index, "The listening timestamp is invalid or lacks its required offset."
        ) from None


def _other_media(row: dict, index: int) -> bool:
    other = False
    for name in _OTHER_FIELDS:
        value = row.get(name)
        if value is not None:
            _text(value, index, "Non-music metadata")
            other = True
    return other


def _format(row: dict, index: int) -> str:
    standard = bool({"endTime", "artistName", "trackName", "msPlayed"} & row.keys())
    extended = bool(
        {"ts", "ms_played", "master_metadata_track_name", "spotify_track_uri"} & row.keys()
    )
    if standard == extended:
        raise _row_error(index, "Record format is unsupported or ambiguous.")
    return "standard" if standard else "extended"


def _parse_row(row: dict, index: int, source_format: str) -> ListeningEvent | None:
    if source_format == "standard":
        timestamp_key, duration_key = "endTime", "msPlayed"
        artist_key, track_key = "artistName", "trackName"
    else:
        timestamp_key, duration_key = "ts", "ms_played"
        artist_key = "master_metadata_album_artist_name"
        track_key = "master_metadata_track_name"
    timestamp, precision = _timestamp(row.get(timestamp_key), index, source_format)
    duration = _milliseconds(row.get(duration_key), index)
    other = _other_media(row, index)

    track_id = None
    uri = row.get("spotify_track_uri")
    if uri is not None:
        if not isinstance(uri, str) or len(uri) > 128:
            raise _row_error(index, "The Spotify track URI is invalid.")
        match = _TRACK_URI.fullmatch(uri)
        if match:
            track_id = match.group(1)
        elif _OTHER_URI.fullmatch(uri):
            other = True
        else:
            raise _row_error(index, "The Spotify track URI is invalid.")

    artist, track = row.get(artist_key), row.get(track_key)
    if other:
        if artist is not None or track is not None or track_id is not None:
            raise _row_error(index, "A record contains conflicting music and non-music metadata.")
        return None
    # Spotify can retain unavailable/removed entries with both names null.
    # Missing keys or only one null name are incomplete music records, not skips.
    if artist_key in row and track_key in row and artist is None and track is None:
        return None
    return ListeningEvent(
        artist_name=_text(artist, index, "Artist name"),
        track_name=_text(track, index, "Track name"),
        ended_at=timestamp,
        ms_played=duration,
        timestamp_precision=precision,
        spotify_track_id=track_id,
        source_format=source_format,
    )


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result: dict = {}
    for name, value in pairs:
        if name in result:
            raise HistoryError(
                "History JSON contains duplicate object keys. No records were imported."
            )
        result[name] = value
    return result


def _reject_constant(value: str) -> None:
    raise HistoryError(
        "History JSON contains an invalid numeric constant. No records were imported."
    )


def parse_history_file(path: Path, settings: Settings) -> ParsedImport:
    """Read one bounded JSON file and validate every row before returning events.

    ``skipped_non_music`` includes explicit non-music rows and unavailable rows
    whose artist and title are both null. No raw records or absolute paths are
    included in error messages.
    """
    path = Path(path)
    try:
        with path.open("rb") as handle:
            data = handle.read(MAX_HISTORY_BYTES + 1)
    except OSError:
        raise HistoryError(
            "Cannot read the history file. Check its path and permissions."
        ) from None
    if len(data) > MAX_HISTORY_BYTES:
        raise HistoryError(
            "History files must be at most 64 MiB. Import the original split JSON files."
        )
    try:
        records = json.loads(
            data.decode("utf-8-sig"),
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
    except (UnicodeError, ValueError, RecursionError):
        raise HistoryError(
            "History file must contain valid UTF-8 JSON. No records were imported."
        ) from None
    if not isinstance(records, list):
        raise HistoryError(
            "History JSON must contain an array of records. No records were imported."
        )
    events: list[ListeningEvent] = []
    source_format = "empty"
    skipped_non_music = skipped_excluded = 0
    for index, row in enumerate(records, start=1):
        if not isinstance(row, dict):
            raise _row_error(index, "Each history record must be an object.")
        row_format = _format(row, index)
        if source_format != "empty" and row_format != source_format:
            raise _row_error(index, "Standard and extended records must be in separate files.")
        source_format = row_format
        event = _parse_row(row, index, source_format)
        if event is None:
            skipped_non_music += 1
        elif settings.is_excluded_artist(event.artist_name):
            skipped_excluded += 1
        else:
            events.append(event)
    return ParsedImport(
        source_name=path.name,
        sha256=hashlib.sha256(data).hexdigest(),
        source_format=source_format,
        records_total=len(records),
        skipped_non_music=skipped_non_music,
        skipped_excluded=skipped_excluded,
        events=tuple(events),
    )


def discover_history_files(paths: Iterable[Path]) -> tuple[Path, ...]:
    """Resolve explicit JSON files or known Spotify music filenames in folders."""
    found: set[Path] = set()
    try:
        for supplied in paths:
            path = Path(supplied)
            if path.is_file():
                if path.suffix.casefold() != ".json":
                    raise HistoryError(
                        "History imports require JSON files, not archives or other formats."
                    )
                found.add(path.resolve(strict=True))
            elif path.is_dir():
                for candidate in path.rglob("*"):
                    name = candidate.name.casefold()
                    if (
                        candidate.is_file()
                        and name.endswith(".json")
                        and (
                            name.startswith("streaminghistory")
                            or name.startswith("streaming_history_audio")
                        )
                    ):
                        found.add(candidate.resolve(strict=True))
            else:
                raise HistoryError("A history import path does not exist or is not readable.")
    except (OSError, RuntimeError):
        raise HistoryError("Cannot inspect a history import path. Check its permissions.") from None
    if not found:
        raise HistoryError("No matching Spotify music-history JSON files were found.")
    return tuple(sorted(found, key=lambda path: str(path).casefold()))
