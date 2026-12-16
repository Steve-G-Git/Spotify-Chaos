"""Private SQLite history, with atomic imports and conservative identities.

No method contacts Spotify. A Spotify ID in an export is imported metadata, not
catalog verification. Titles retain version/remaster text. Repeated equal rows
within a file retain their multiplicity; overlapping files retain the maximum
observed multiplicity, because those exports provide no durable event ID.

Minute-resolution standard exports cannot safely be reconciled with extended
exports. A database therefore accepts listening events from only one format.
Chaos appearances are separate records and never count as listening evidence.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
import unicodedata
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import asdict
from datetime import UTC, date, datetime
from itertools import groupby
from pathlib import Path
from tempfile import TemporaryDirectory

from .config import Settings, normalize_artist_name
from .decision_models import ArtistIdentity, ChaosAppearance, TrackIdentity
from .history_models import (
    HistoryError,
    ImportReport,
    ListeningEvent,
    ListeningEvidence,
    ParsedImport,
)

SCHEMA_VERSION = 2
APPLICATION_ID = 0x53434832
UNREADABLE_HISTORY_DATABASE = "Cannot open local history database; check its path and permissions."

_V1 = (
    """CREATE TABLE schema_migrations (
        version INTEGER PRIMARY KEY,
        checksum TEXT NOT NULL,
        applied_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
    )""",
    """CREATE TABLE artists (
        id INTEGER PRIMARY KEY,
        identity_key TEXT NOT NULL UNIQUE,
        name TEXT NOT NULL,
        spotify_artist_id TEXT UNIQUE
    )""",
    """CREATE TABLE tracks (
        id INTEGER PRIMARY KEY,
        identity_key TEXT NOT NULL UNIQUE,
        name TEXT NOT NULL,
        artist_id INTEGER NOT NULL REFERENCES artists(id),
        spotify_track_id TEXT UNIQUE,
        catalog_verified INTEGER NOT NULL DEFAULT 0 CHECK (catalog_verified IN (0, 1))
    )""",
    """CREATE TABLE imports (
        id INTEGER PRIMARY KEY,
        sha256 TEXT NOT NULL,
        policy_sha256 TEXT NOT NULL,
        source_name TEXT NOT NULL,
        source_format TEXT NOT NULL CHECK (source_format IN ('standard', 'extended', 'empty')),
        records_total INTEGER NOT NULL CHECK (records_total >= 0),
        records_accepted INTEGER NOT NULL CHECK (records_accepted >= 0),
        skipped_non_music INTEGER NOT NULL CHECK (skipped_non_music >= 0),
        skipped_excluded INTEGER NOT NULL CHECK (skipped_excluded >= 0),
        imported_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
        UNIQUE (sha256, policy_sha256)
    )""",
    """CREATE TABLE listening_events (
        id INTEGER PRIMARY KEY,
        fingerprint TEXT NOT NULL,
        occurrence INTEGER NOT NULL CHECK (occurrence >= 0),
        track_id INTEGER NOT NULL REFERENCES tracks(id),
        ended_at TEXT NOT NULL,
        timestamp_precision TEXT NOT NULL
            CHECK (timestamp_precision IN ('minute', 'second', 'subsecond')),
        ms_played INTEGER NOT NULL CHECK (ms_played >= 0),
        source_format TEXT NOT NULL CHECK (source_format IN ('standard', 'extended')),
        evidence_kind TEXT NOT NULL DEFAULT 'spotify_history'
            CHECK (evidence_kind = 'spotify_history'),
        first_import_id INTEGER NOT NULL REFERENCES imports(id),
        UNIQUE (fingerprint, occurrence)
    )""",
    """CREATE TABLE event_imports (
        import_id INTEGER NOT NULL REFERENCES imports(id),
        event_id INTEGER NOT NULL REFERENCES listening_events(id),
        accepted_index INTEGER NOT NULL CHECK (accepted_index >= 0),
        PRIMARY KEY (import_id, accepted_index),
        UNIQUE (import_id, event_id)
    )""",
    """CREATE TABLE playlist_runs (
        id INTEGER PRIMARY KEY,
        playlist_date TEXT NOT NULL UNIQUE,
        spotify_playlist_id TEXT UNIQUE,
        status TEXT NOT NULL DEFAULT 'planned' CHECK (status IN (
            'planned', 'publishing', 'verified', 'partial', 'blocked', 'failed', 'unverified'
        )),
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
    )""",
    """CREATE TABLE chaos_appearances (
        playlist_run_id INTEGER NOT NULL REFERENCES playlist_runs(id),
        track_id INTEGER NOT NULL REFERENCES tracks(id),
        position INTEGER NOT NULL CHECK (position >= 1),
        PRIMARY KEY (playlist_run_id, position),
        UNIQUE (playlist_run_id, track_id)
    )""",
    "CREATE INDEX listening_events_ended_at ON listening_events (ended_at)",
    "CREATE INDEX listening_events_track_date ON listening_events (track_id, ended_at)",
    "CREATE INDEX tracks_artist ON tracks (artist_id)",
)
_V2 = (
    """CREATE TABLE chaos_credit_sets (
        playlist_run_id INTEGER NOT NULL,
        track_id INTEGER NOT NULL,
        credits_verified INTEGER NOT NULL DEFAULT 0 CHECK (credits_verified IN (0, 1)),
        PRIMARY KEY (playlist_run_id, track_id),
        FOREIGN KEY (playlist_run_id, track_id)
            REFERENCES chaos_appearances (playlist_run_id, track_id)
    )""",
    """CREATE TABLE chaos_artist_credits (
        playlist_run_id INTEGER NOT NULL,
        track_id INTEGER NOT NULL,
        artist_id INTEGER NOT NULL REFERENCES artists(id),
        PRIMARY KEY (playlist_run_id, track_id, artist_id),
        FOREIGN KEY (playlist_run_id, track_id)
            REFERENCES chaos_credit_sets (playlist_run_id, track_id)
    )""",
    """INSERT INTO chaos_credit_sets (playlist_run_id, track_id, credits_verified)
        SELECT playlist_run_id, track_id, 0 FROM chaos_appearances""",
    """INSERT INTO chaos_artist_credits (playlist_run_id, track_id, artist_id)
        SELECT ca.playlist_run_id, ca.track_id, t.artist_id
        FROM chaos_appearances AS ca LEFT JOIN tracks AS t ON t.id = ca.track_id""",
)
_MIGRATIONS = {1: _V1, 2: _V2}
_RUN_STATUSES = frozenset(
    {"planned", "publishing", "verified", "partial", "blocked", "failed", "unverified"}
)


def _digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _migration_checksum(version: int) -> str:
    return _digest(_MIGRATIONS[version])


def _schema_objects(db: sqlite3.Connection) -> list[tuple[str, str, str, str]]:
    return db.execute(
        """SELECT type, name, tbl_name, sql FROM sqlite_master
            WHERE name NOT GLOB 'sqlite_*' ORDER BY type, name"""
    ).fetchall()


def _expected_schema_objects(version: int) -> list[tuple[str, str, str, str]]:
    # Comparing actual DDL checks constraints, indexes, and unexpected objects,
    # not just column names or a migration checksum stored in the same database.
    reference = sqlite3.connect(":memory:")
    try:
        for target_version in range(1, version + 1):
            for statement in _MIGRATIONS[target_version]:
                reference.execute(statement)
        return _schema_objects(reference)
    finally:
        reference.close()


def _valid_text(value: object, limit: int = 4096) -> bool:
    return (
        isinstance(value, str) and bool(value.strip()) and len(value) <= limit and "\0" not in value
    )


def _count(value: object) -> bool:
    return type(value) is int and 0 <= value <= 2**63 - 1


def _appearance_error() -> HistoryError:
    return HistoryError("Chaos appearance metadata or artist credits are invalid or incomplete.")


def _positive_identity(value: object) -> bool:
    return type(value) is int and 0 < value <= 2**63 - 1


def _spotify_identity(value: object) -> bool:
    return value is None or (
        isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9]{22}", value) is not None
    )


def _identity_name(value: object) -> bool:
    if not _valid_text(value):
        return False
    if any(unicodedata.category(character) == "Cc" for character in value):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _artist_identity(artist_id: object, name: object, spotify_id: object) -> ArtistIdentity:
    if (
        not _positive_identity(artist_id)
        or not _identity_name(name)
        or not _spotify_identity(spotify_id)
    ):
        raise _appearance_error()
    return ArtistIdentity(artist_id, name, spotify_id)


def _chaos_appearance(rows: list[tuple]) -> ChaosAppearance:
    row = rows[0]
    run_id, raw_date, status, track_id, position = row[:5]
    track_name, spotify_track_id, catalog_verified = row[5:8]
    primary = _artist_identity(*row[8:11])
    if (
        not _positive_identity(run_id)
        or not _positive_identity(track_id)
        or not _positive_identity(position)
        or not isinstance(raw_date, str)
        or re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", raw_date) is None
        or not isinstance(status, str)
        or status not in _RUN_STATUSES
        or not _identity_name(track_name)
        or not _spotify_identity(spotify_track_id)
        or type(catalog_verified) is not int
        or catalog_verified not in (0, 1)
    ):
        raise _appearance_error()
    try:
        playlist_date = date.fromisoformat(raw_date)
    except ValueError:
        raise _appearance_error() from None

    marker_run_id, marker_track_id, marker = row[11:14]
    has_marker = marker_run_id is not None or marker_track_id is not None
    if has_marker:
        if (
            type(marker_run_id) is not int
            or marker_run_id != run_id
            or type(marker_track_id) is not int
            or marker_track_id != track_id
            or type(marker) is not int
            or marker not in (0, 1)
        ):
            raise _appearance_error()
    elif marker is not None:
        raise _appearance_error()
    verified = has_marker and marker == 1
    credits: dict[int, ArtistIdentity] = {}
    spotify_ids: set[str] = set()
    for credit_row in rows:
        credit_id, credit_name, spotify_id = credit_row[14:17]
        if credit_id is None:
            if credit_name is not None or spotify_id is not None:
                raise _appearance_error()
            continue
        artist = _artist_identity(credit_id, credit_name, spotify_id)
        if credit_id in credits or (spotify_id is not None and spotify_id in spotify_ids):
            raise _appearance_error()
        if verified and spotify_id is None:
            raise _appearance_error()
        credits[credit_id] = artist
        if spotify_id is not None:
            spotify_ids.add(spotify_id)
    if verified and primary.artist_id not in credits:
        # A verified exact recording may still carry an imported album artist
        # in listening history. The verified snapshot supplies its credits.
        if (
            not credits
            or primary.spotify_artist_id is not None
            or not catalog_verified
            or spotify_track_id is None
        ):
            raise _appearance_error()
        artists = tuple(credits.values())
    else:
        if primary.artist_id not in credits:
            if primary.spotify_artist_id is not None and primary.spotify_artist_id in spotify_ids:
                raise _appearance_error()
            credits[primary.artist_id] = primary
        artists = (credits.pop(primary.artist_id), *credits.values())
    return ChaosAppearance(
        playlist_run_id=run_id,
        playlist_date=playlist_date,
        run_status=status,
        track=TrackIdentity(
            track_id=track_id,
            track_name=track_name,
            spotify_track_id=spotify_track_id,
            artists=artists,
            catalog_verified=bool(catalog_verified),
            credits_verified=verified,
        ),
    )


def _appearance_rows(db: sqlite3.Connection, run_id: int | None = None) -> sqlite3.Cursor:
    condition = "WHERE ca.playlist_run_id = ?" if run_id is not None else ""
    params = (run_id,) if run_id is not None else ()
    return db.execute(
        f"""SELECT ca.playlist_run_id, pr.playlist_date, pr.status,
            ca.track_id, ca.position, t.name, t.spotify_track_id,
            t.catalog_verified, t.artist_id, primary_artist.name,
            primary_artist.spotify_artist_id,
            cs.playlist_run_id, cs.track_id, cs.credits_verified,
            ac.artist_id, credit_artist.name, credit_artist.spotify_artist_id
            FROM chaos_appearances AS ca
            LEFT JOIN playlist_runs AS pr ON pr.id = ca.playlist_run_id
            LEFT JOIN tracks AS t ON t.id = ca.track_id
            LEFT JOIN artists AS primary_artist ON primary_artist.id = t.artist_id
            LEFT JOIN chaos_credit_sets AS cs
                ON cs.playlist_run_id = ca.playlist_run_id AND cs.track_id = ca.track_id
            LEFT JOIN chaos_artist_credits AS ac
                ON ac.playlist_run_id = cs.playlist_run_id AND ac.track_id = cs.track_id
            LEFT JOIN artists AS credit_artist ON credit_artist.id = ac.artist_id
            {condition}
            ORDER BY ca.playlist_run_id, ca.position, ac.artist_id""",
        params,
    )


def validate_verified_tracks(tracks: tuple[TrackIdentity, ...], settings: Settings) -> None:
    """Check that track identities and full credits can be recorded in history."""
    if not isinstance(tracks, tuple) or not tracks:
        raise _appearance_error()
    seen_tracks = set()
    for track in tracks:
        if (
            not isinstance(track, TrackIdentity)
            or (track.track_id is not None and not _positive_identity(track.track_id))
            or not _identity_name(track.track_name)
            or track.spotify_track_id is None
            or not _spotify_identity(track.spotify_track_id)
            or track.spotify_track_id in seen_tracks
            or track.catalog_verified is not True
            or track.credits_verified is not True
            or not isinstance(track.artists, tuple)
            or not track.artists
        ):
            raise _appearance_error()
        seen_tracks.add(track.spotify_track_id)
        seen_artists = set()
        for artist in track.artists:
            if (
                not isinstance(artist, ArtistIdentity)
                or (artist.artist_id is not None and not _positive_identity(artist.artist_id))
                or not _identity_name(artist.artist_name)
                or artist.spotify_artist_id is None
                or not _spotify_identity(artist.spotify_artist_id)
                or artist.spotify_artist_id in seen_artists
                or settings.is_excluded_artist(artist.artist_name, artist.spotify_artist_id)
            ):
                raise _appearance_error()
            seen_artists.add(artist.spotify_artist_id)


def _match_existing_run(
    db: sqlite3.Connection, run_id: int, tracks: tuple[TrackIdentity, ...]
) -> None:
    groups = [
        list(group)
        for _, group in groupby(_appearance_rows(db, run_id), key=lambda row: (row[0], row[3]))
    ]
    if len(groups) != len(tracks):
        raise _appearance_error()
    for position, (rows, track) in enumerate(zip(groups, tracks, strict=True), 1):
        existing = _chaos_appearance(rows).track
        credits = {artist.spotify_artist_id: artist.artist_id for artist in existing.artists}
        if (
            rows[0][4] != position
            or not existing.catalog_verified
            or not existing.credits_verified
            or existing.spotify_track_id != track.spotify_track_id
            or (track.track_id is not None and track.track_id != existing.track_id)
            or set(credits) != {artist.spotify_artist_id for artist in track.artists}
            or any(
                artist.artist_id is not None
                and credits[artist.spotify_artist_id] != artist.artist_id
                for artist in track.artists
            )
        ):
            raise _appearance_error()


def _validate_event(event: ListeningEvent, source_format: str) -> None:
    if not isinstance(event, ListeningEvent):
        raise HistoryError("Invalid normalized listening event; no batch records were committed.")
    if (
        not _valid_text(event.artist_name)
        or not _valid_text(event.track_name)
        or not _count(event.ms_played)
        or event.source_format != source_format
        or event.timestamp_precision not in {"minute", "second", "subsecond"}
        or (
            event.spotify_track_id is not None
            and (
                not isinstance(event.spotify_track_id, str)
                or re.fullmatch(r"[A-Za-z0-9]{22}", event.spotify_track_id) is None
            )
        )
    ):
        raise HistoryError("Invalid normalized listening event; no batch records were committed.")
    try:
        if not isinstance(event.ended_at, str):
            raise ValueError
        ended = datetime.fromisoformat(event.ended_at)
        canonical = ended.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
        if ended.tzinfo is None or event.ended_at != canonical:
            raise ValueError
        if event.timestamp_precision == "minute" and (ended.second or ended.microsecond):
            raise ValueError
        if event.timestamp_precision == "second" and ended.microsecond:
            raise ValueError
    except (ValueError, OverflowError):
        raise HistoryError(
            "Invalid normalized listening timestamp; no batch records were committed."
        ) from None


def _validate_import(parsed: ParsedImport) -> None:
    if (
        not isinstance(parsed, ParsedImport)
        or not _valid_text(parsed.source_name, 1024)
        or not isinstance(parsed.sha256, str)
        or re.fullmatch(r"[0-9a-f]{64}", parsed.sha256) is None
        or parsed.source_format not in {"standard", "extended", "empty"}
        or not isinstance(parsed.events, tuple)
        or not all(
            _count(value)
            for value in (parsed.records_total, parsed.skipped_non_music, parsed.skipped_excluded)
        )
        or parsed.records_total
        != len(parsed.events) + parsed.skipped_non_music + parsed.skipped_excluded
        or (parsed.source_format == "empty" and parsed.records_total != 0)
    ):
        raise HistoryError("Invalid normalized history import; no batch records were committed.")
    for event in parsed.events:
        _validate_event(event, parsed.source_format)


class HistoryStore:
    """Local history storage, optionally opened as a read-only snapshot.

    Strict read-only mode supports rollback-journal databases created by this
    application. WAL databases are refused before SQLite opens them, because a
    SQLite read-only WAL connection can still create shared-memory sidecars.
    """

    def __init__(
        self,
        path: Path,
        settings: Settings,
        *,
        read_only: bool = False,
        require_existing: bool = False,
    ):
        self.path = Path(path)
        self.settings = settings
        self.read_only = read_only
        self._require_existing = require_existing
        self._connection: sqlite3.Connection | None = None
        self._initialized = False

    def __enter__(self) -> HistoryStore:
        if self._connection is not None:
            raise HistoryError("History database is already open.")
        try:
            if self.read_only:
                path = self.path.resolve(strict=True)
                with path.open("rb") as handle:
                    header = handle.read(20)
                if header.startswith(b"SQLite format 3\0") and (
                    header[18:19] == b"\x02" or header[19:20] == b"\x02"
                ):
                    raise HistoryError(
                        "Read-only history access does not support WAL databases. "
                        "Use a database with the application's default rollback journaling."
                    )
                # as_uri escapes spaces, '#' and '?' while handling Windows drive paths.
                self._connection = sqlite3.connect(
                    path.as_uri() + "?mode=ro", uri=True, timeout=5, isolation_level=None
                )
                self._connection.execute("PRAGMA query_only = ON")
            elif self._require_existing:
                path = self.path.resolve(strict=True)
                self._connection = sqlite3.connect(
                    path.as_uri() + "?mode=rw", uri=True, timeout=5, isolation_level=None
                )
            else:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                try:
                    # Exclusivity preserves every existing file's permissions. On
                    # Windows these mode bits do not replace inherited NTFS ACLs.
                    descriptor = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                except FileExistsError:
                    pass
                else:
                    os.close(descriptor)
                self._connection = sqlite3.connect(
                    self.path.resolve(), timeout=5, isolation_level=None
                )
            self._connection.execute("PRAGMA foreign_keys = ON")
            self._connection.execute("PRAGMA busy_timeout = 5000")
        except (OSError, RuntimeError, sqlite3.Error):
            if self._connection is not None:
                self._connection.close()
                self._connection = None
            raise HistoryError(UNREADABLE_HISTORY_DATABASE) from None
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        if self._connection is not None:
            if self._connection.in_transaction:
                self._connection.rollback()
            self._connection.close()
        self._connection = None
        self._initialized = False

    def _db(self, *, initialized: bool = True) -> sqlite3.Connection:
        if self._connection is None or (initialized and not self._initialized):
            raise HistoryError("Open and initialize the history database before using it.")
        return self._connection

    def _validate_schema(self, db: sqlite3.Connection, version: int) -> None:
        if _schema_objects(db) != _expected_schema_objects(version):
            raise HistoryError("History schema is unrecognized; use an intact database or backup.")
        migrations = dict(db.execute("SELECT version, checksum FROM schema_migrations"))
        if migrations != {target: _migration_checksum(target) for target in range(1, version + 1)}:
            raise HistoryError(
                "History migration metadata does not match this application version."
            )

    def initialize(self, *, allow_migration: bool = True) -> None:
        db = self._db(initialized=False)
        if self.read_only:
            self._initialize_read_only(db)
            return
        self._initialized = False
        try:
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            application_id = db.execute("PRAGMA application_id").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise HistoryError(
                    "History database is newer than this application; upgrade the application."
                )
            if version < 0:
                raise HistoryError(
                    "History schema version is unrecognized; use an intact database or backup."
                )
            if version == 0:
                if self._require_existing:
                    raise HistoryError("An initialized history database is required.")
                if application_id != 0 or _schema_objects(db):
                    raise HistoryError(
                        "Refusing to initialize an unrelated or unrecognized database."
                    )
            elif application_id != APPLICATION_ID:
                raise HistoryError("Refusing to open an unrelated or unrecognized database.")
            else:
                self._validate_schema(db, version)
            if 0 < version < SCHEMA_VERSION and not allow_migration:
                raise HistoryError(
                    "History schema upgrade required. Create a local history-backup, "
                    "then run history-init before importing."
                )
            for target_version in range(version + 1, SCHEMA_VERSION + 1):
                for statement in _MIGRATIONS[target_version]:
                    db.execute(statement)
                db.execute(
                    "INSERT INTO schema_migrations (version, checksum) VALUES (?, ?)",
                    (target_version, _migration_checksum(target_version)),
                )
                db.execute(f"PRAGMA user_version = {target_version}")
            db.execute(f"PRAGMA application_id = {APPLICATION_ID}")
            self._validate_schema(db, SCHEMA_VERSION)
            db.commit()
            self._initialized = True
        except HistoryError:
            db.rollback()
            raise
        except sqlite3.Error:
            db.rollback()
            raise HistoryError(
                "Cannot initialize history database; it may be locked or damaged."
            ) from None
        except BaseException:
            db.rollback()
            raise

    def _initialize_read_only(self, db: sqlite3.Connection, *, allow_older: bool = False) -> None:
        if self._initialized:
            return  # Reinitializing must not discard the existing snapshot.
        try:
            db.execute("BEGIN")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            application_id = db.execute("PRAGMA application_id").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise HistoryError(
                    "History database is newer than this application; upgrade the application."
                )
            if application_id != APPLICATION_ID or version < 0:
                raise HistoryError("Refusing to open an unrelated or unrecognized database.")
            if version != SCHEMA_VERSION and not (
                allow_older and 1 <= version < SCHEMA_VERSION and version in _MIGRATIONS
            ):
                raise HistoryError(
                    "Read-only access requires the current history schema. "
                    "Create a local history-backup, then run history-init to apply supported migrations."
                )
            self._validate_schema(db, version)
            self._initialized = True
        except HistoryError:
            db.rollback()
            raise
        except sqlite3.Error:
            db.rollback()
            raise HistoryError(
                "Cannot read history database; it may be locked, damaged, or need recovery."
            ) from None
        except BaseException:
            db.rollback()
            raise

    def _excluded_event(self, db: sqlite3.Connection, event: ListeningEvent) -> bool:
        if self.settings.is_excluded_artist(event.artist_name):
            return True
        known_artist = db.execute(
            "SELECT name, spotify_artist_id FROM artists WHERE identity_key = ?",
            (normalize_artist_name(event.artist_name),),
        ).fetchone()
        if known_artist and self.settings.is_excluded_artist(*known_artist):
            return True
        if event.spotify_track_id is not None:
            known_artist = db.execute(
                """SELECT a.name, a.spotify_artist_id FROM tracks AS t
                    JOIN artists AS a ON a.id = t.artist_id WHERE t.spotify_track_id = ?""",
                (event.spotify_track_id,),
            ).fetchone()
            if known_artist and self.settings.is_excluded_artist(*known_artist):
                return True
        return False

    def _track_id(self, db: sqlite3.Connection, event: ListeningEvent) -> tuple[int, str]:
        artist_key = normalize_artist_name(event.artist_name)
        db.execute(
            "INSERT INTO artists (identity_key, name) VALUES (?, ?) ON CONFLICT DO NOTHING",
            (artist_key, event.artist_name.strip()),
        )
        artist_id = db.execute(
            "SELECT id FROM artists WHERE identity_key = ?", (artist_key,)
        ).fetchone()[0]
        identity_key = (
            "spotify:" + event.spotify_track_id
            if event.spotify_track_id is not None
            else "text:" + _digest([artist_key, normalize_artist_name(event.track_name)])
        )
        db.execute(
            """INSERT INTO tracks
                (identity_key, name, artist_id, spotify_track_id, catalog_verified)
                VALUES (?, ?, ?, ?, 0) ON CONFLICT DO NOTHING""",
            (identity_key, event.track_name.strip(), artist_id, event.spotify_track_id),
        )
        track_id = db.execute(
            "SELECT id FROM tracks WHERE identity_key = ?", (identity_key,)
        ).fetchone()[0]
        return track_id, identity_key

    def import_history(self, imports: Iterable[ParsedImport]) -> ImportReport:
        """Commit a whole batch, or roll it back, including late parsing failures.

        A file's digest and exclusion-policy digest identify a completed import.
        Policy changes permit reconsidering the file without inflating events.
        Already imported files increment files_seen/records_total only; their
        row-level counters are not re-added to the report.
        """
        if self.read_only:
            raise HistoryError("Cannot import history through a read-only database connection.")
        db = self._db()
        counters = asdict(ImportReport())
        policy_sha256 = _digest(
            [sorted(self.settings.excluded_artist_names), sorted(self.settings.excluded_artist_ids)]
        )
        try:
            db.execute("BEGIN IMMEDIATE")
            formats = {
                row[0] for row in db.execute("SELECT DISTINCT source_format FROM listening_events")
            }
            if len(formats) > 1:
                raise HistoryError(
                    "History contains mixed export formats; use separate databases until reconciliation exists."
                )
            for parsed in imports:
                _validate_import(parsed)
                counters["files_seen"] += 1
                counters["records_total"] += parsed.records_total
                if db.execute(
                    "SELECT 1 FROM imports WHERE sha256 = ? AND policy_sha256 = ?",
                    (parsed.sha256, policy_sha256),
                ).fetchone():
                    counters["files_already_imported"] += 1
                    continue
                events = tuple(
                    event for event in parsed.events if not self._excluded_event(db, event)
                )
                boundary_exclusions = len(parsed.events) - len(events)
                if events and formats and parsed.source_format not in formats:
                    raise HistoryError(
                        "Cannot mix standard and extended listening history; use separate databases until reconciliation exists."
                    )
                if events:
                    formats.add(parsed.source_format)
                cursor = db.execute(
                    """INSERT INTO imports (
                        sha256, policy_sha256, source_name, source_format, records_total,
                        records_accepted, skipped_non_music, skipped_excluded
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        parsed.sha256,
                        policy_sha256,
                        parsed.source_name,
                        parsed.source_format,
                        parsed.records_total,
                        len(events),
                        parsed.skipped_non_music,
                        parsed.skipped_excluded + boundary_exclusions,
                    ),
                )
                import_id = cursor.lastrowid
                occurrences: Counter[str] = Counter()
                for accepted_index, event in enumerate(events):
                    track_id, track_key = self._track_id(db, event)
                    fingerprint = _digest(
                        [
                            event.source_format,
                            event.ended_at,
                            track_key,
                            event.ms_played,
                        ]
                    )
                    occurrence = occurrences[fingerprint]
                    occurrences[fingerprint] += 1
                    cursor = db.execute(
                        """INSERT INTO listening_events (
                            fingerprint, occurrence, track_id, ended_at, timestamp_precision,
                            ms_played, source_format, first_import_id
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING""",
                        (
                            fingerprint,
                            occurrence,
                            track_id,
                            event.ended_at,
                            event.timestamp_precision,
                            event.ms_played,
                            event.source_format,
                            import_id,
                        ),
                    )
                    counters["events_added" if cursor.rowcount else "duplicate_events"] += 1
                    event_id = db.execute(
                        "SELECT id FROM listening_events WHERE fingerprint = ? AND occurrence = ?",
                        (fingerprint, occurrence),
                    ).fetchone()[0]
                    db.execute(
                        "INSERT INTO event_imports (import_id, event_id, accepted_index) VALUES (?, ?, ?)",
                        (import_id, event_id, accepted_index),
                    )
                counters["files_imported"] += 1
                counters["skipped_non_music"] += parsed.skipped_non_music
                counters["skipped_excluded"] += parsed.skipped_excluded + boundary_exclusions
            db.commit()
            return ImportReport(**counters)
        except HistoryError:
            db.rollback()
            raise
        except Exception:
            # A lazy parser may fail after earlier files have been processed.
            # Roll back and never include its raw data or SQLite message in CLI output.
            db.rollback()
            raise HistoryError(
                "History import failed; no records from this batch were committed."
            ) from None
        except BaseException:
            db.rollback()
            raise

    def iter_listening_evidence(self) -> Iterator[ListeningEvidence]:
        """Yield genuine listening rows without applying profile eligibility rules.

        The profile layer owns exclusion and as-of filtering, so it can report
        their counts. Imported catalog-verification flags remain unchanged;
        generated appearances are never queried or promoted into evidence.
        """
        db = self._db()
        try:
            rows = db.execute(
                """SELECT e.id, a.id, a.name, a.spotify_artist_id,
                    t.id, t.name, t.spotify_track_id, t.catalog_verified,
                    e.ended_at, e.timestamp_precision, e.ms_played, e.source_format
                    FROM listening_events AS e
                    LEFT JOIN tracks AS t ON t.id = e.track_id
                    LEFT JOIN artists AS a ON a.id = t.artist_id
                    ORDER BY e.id"""
            )
            for row in rows:
                if row[1] is None or row[4] is None:
                    raise HistoryError(
                        "Listening evidence contains an invalid artist or track reference."
                    )
                if type(row[7]) is not int or row[7] not in (0, 1):
                    raise HistoryError("Listening evidence contains an invalid verification flag.")
                yield ListeningEvidence(
                    event_id=row[0],
                    artist_id=row[1],
                    artist_name=row[2],
                    spotify_artist_id=row[3],
                    track_id=row[4],
                    track_name=row[5],
                    spotify_track_id=row[6],
                    catalog_verified=bool(row[7]),
                    ended_at=row[8],
                    timestamp_precision=row[9],
                    ms_played=row[10],
                    source_format=row[11],
                )
        except sqlite3.Error:
            raise HistoryError(
                "Cannot read listening evidence; the database may be locked or damaged."
            ) from None

    def _verified_artist_id(self, db: sqlite3.Connection, artist: ArtistIdentity) -> int:
        spotify_id = artist.spotify_artist_id
        row = db.execute(
            "SELECT id, name FROM artists WHERE spotify_artist_id = ?", (spotify_id,)
        ).fetchone()
        if row is None:
            if artist.artist_id is not None:
                raise _appearance_error()
            return db.execute(
                "INSERT INTO artists (identity_key, name, spotify_artist_id) VALUES (?, ?, ?)",
                (f"spotify:{spotify_id}", artist.artist_name, spotify_id),
            ).lastrowid
        artist_id, name = row
        if (
            not _positive_identity(artist_id)
            or not _identity_name(name)
            or self.settings.is_excluded_artist(name, spotify_id)
            or (artist.artist_id is not None and artist.artist_id != artist_id)
        ):
            raise _appearance_error()
        return artist_id

    def _verified_track_id(
        self, db: sqlite3.Connection, track: TrackIdentity, credits: dict[str, int]
    ) -> int:
        spotify_id = track.spotify_track_id
        row = db.execute(
            """SELECT t.id, t.name, a.id, a.name, a.spotify_artist_id
                FROM tracks AS t LEFT JOIN artists AS a ON a.id = t.artist_id
                WHERE t.spotify_track_id = ?""",
            (spotify_id,),
        ).fetchone()
        if row is None:
            if track.track_id is not None:
                raise _appearance_error()
            return db.execute(
                """INSERT INTO tracks
                    (identity_key, name, artist_id, spotify_track_id, catalog_verified)
                    VALUES (?, ?, ?, ?, 1)""",
                (
                    f"spotify:{spotify_id}",
                    track.track_name,
                    credits[track.artists[0].spotify_artist_id],
                    spotify_id,
                ),
            ).lastrowid

        track_id, name = row[:2]
        primary = _artist_identity(*row[2:])
        if (
            not _positive_identity(track_id)
            or not _identity_name(name)
            or (track.track_id is not None and track.track_id != track_id)
            or self.settings.is_excluded_artist(primary.artist_name, primary.spotify_artist_id)
        ):
            raise _appearance_error()
        primary_id = primary.artist_id
        if primary.spotify_artist_id is None:
            # An exact track may have been imported with a provisional artist.
            # Keep its listening attribution when the album artist differs or
            # earlier appearance snapshots already refer to the stored artist.
            matches = [
                artist.spotify_artist_id
                for artist in track.artists
                if normalize_artist_name(artist.artist_name)
                == normalize_artist_name(primary.artist_name)
            ]
            if (
                len(matches) == 1
                and not db.execute(
                    "SELECT 1 FROM chaos_appearances WHERE track_id = ? LIMIT 1", (track_id,)
                ).fetchone()
            ):
                primary_id = credits[matches[0]]
        elif credits.get(primary.spotify_artist_id) != primary_id:
            raise _appearance_error()
        db.execute(
            "UPDATE tracks SET artist_id = ?, catalog_verified = 1 WHERE id = ?",
            (primary_id, track_id),
        )
        return track_id

    def record_verified_playlist(
        self, day: date, playlist_id: str, tracks: tuple[TrackIdentity, ...]
    ) -> None:
        """Persist an independently verified playlist and full artist credit sets."""
        if self.read_only:
            raise HistoryError("Cannot record a playlist through a read-only database connection.")
        if type(day) is not date or playlist_id is None or not _spotify_identity(playlist_id):
            raise _appearance_error()
        db = self._db()
        validate_verified_tracks(tracks, self.settings)
        playlist_date = day.isoformat()
        try:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                """SELECT id, playlist_date, spotify_playlist_id, status FROM playlist_runs
                    WHERE playlist_date = ? OR spotify_playlist_id = ?""",
                (playlist_date, playlist_id),
            ).fetchall()
            if existing:
                if len(existing) != 1 or existing[0][1:] != (
                    playlist_date,
                    playlist_id,
                    "verified",
                ):
                    raise HistoryError("Playlist history conflicts with the verified playlist.")
                _match_existing_run(db, existing[0][0], tracks)
            else:
                run_id = db.execute(
                    """INSERT INTO playlist_runs (playlist_date, spotify_playlist_id, status)
                        VALUES (?, ?, 'verified')""",
                    (playlist_date, playlist_id),
                ).lastrowid
                for position, track in enumerate(tracks, 1):
                    credits = {
                        artist.spotify_artist_id: self._verified_artist_id(db, artist)
                        for artist in track.artists
                    }
                    track_id = self._verified_track_id(db, track, credits)
                    db.execute(
                        "INSERT INTO chaos_appearances VALUES (?, ?, ?)",
                        (run_id, track_id, position),
                    )
                    db.execute("INSERT INTO chaos_credit_sets VALUES (?, ?, 1)", (run_id, track_id))
                    db.executemany(
                        "INSERT INTO chaos_artist_credits VALUES (?, ?, ?)",
                        ((run_id, track_id, artist_id) for artist_id in credits.values()),
                    )
            db.commit()
        except sqlite3.Error:
            db.rollback()
            raise HistoryError(
                "Cannot record verified playlist history; no records were committed."
            ) from None
        except BaseException:
            db.rollback()
            raise

    def iter_chaos_appearances(self) -> Iterator[ChaosAppearance]:
        """Read all persisted appearances and their artist-credit snapshots.

        The consumer owns date/status filtering. Legacy or missing snapshots
        retain the known primary artist with incomplete credits. A verified
        marker requires a nonempty snapshot with distinct Spotify identities.
        The snapshot must contain the stored primary artist when that artist
        has a Spotify ID. For a catalog-verified recording, a provisional
        album artist can stay in listening history while the appearance uses
        the verified credits.
        """
        db = self._db()
        try:
            rows = _appearance_rows(db)
            for _, group in groupby(rows, key=lambda row: (row[0], row[3])):
                yield _chaos_appearance(list(group))
        except sqlite3.Error:
            raise HistoryError(
                "Cannot read Chaos appearances; the database may be locked or damaged."
            ) from None

    def has_playlist_run(self, day: date) -> bool:
        """Check whether any run has reserved the Denver calendar date."""
        if type(day) is not date:
            raise HistoryError("A playlist run requires a Denver calendar date.")
        db = self._db()
        try:
            return (
                db.execute(
                    "SELECT 1 FROM playlist_runs WHERE playlist_date = ?", (day.isoformat(),)
                ).fetchone()
                is not None
            )
        except sqlite3.Error:
            raise HistoryError(
                "Cannot read playlist history; the database may be locked or damaged."
            ) from None

    def stats(self) -> dict[str, int]:
        """Return counts only; reapply the current exclusions to listening evidence."""
        db = self._db()
        try:
            result = {"schema_version": SCHEMA_VERSION}
            for key, table in (
                ("artists", "artists"),
                ("tracks", "tracks"),
                ("listening_events", "listening_events"),
                ("imported_files", "imports"),
                ("playlist_runs", "playlist_runs"),
                ("chaos_appearances", "chaos_appearances"),
            ):
                result[key] = db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            eligible = 0
            for name, spotify_id, count in db.execute(
                """SELECT a.name, a.spotify_artist_id, count(*) FROM listening_events AS e
                    JOIN tracks AS t ON t.id = e.track_id
                    JOIN artists AS a ON a.id = t.artist_id GROUP BY a.id"""
            ):
                if not self.settings.is_excluded_artist(name, spotify_id):
                    eligible += count
            result["eligible_listening_events"] = eligible
            return result
        except sqlite3.Error:
            raise HistoryError(
                "Cannot read history counts; the database may be locked or damaged."
            ) from None


def backup_history_database(source: Path, destination: Path, settings: Settings) -> dict:
    """Create a private, validated SQLite snapshot without changing the source.

    Known older schemas may be backed up before migration. Build the complete
    copy in a private directory on the destination filesystem, then publish it
    with one atomic, no-clobber hard link. The final destination is never opened
    for writing or removed, including on failure. No row data or filesystem path
    is included in the returned report or application errors.
    """
    destination = Path(destination)
    target: sqlite3.Connection | None = None
    staging: TemporaryDirectory | None = None
    published = False
    try:
        with HistoryStore(source, settings, read_only=True) as store:
            source_db = store._db(initialized=False)
            store._initialize_read_only(source_db, allow_older=True)
            version = source_db.execute("PRAGMA user_version").fetchone()[0]
            if (
                source_db.execute("PRAGMA quick_check").fetchall() != [("ok",)]
                or source_db.execute("PRAGMA foreign_key_check").fetchone() is not None
            ):
                raise HistoryError("History backup requires an intact source database.")

            destination.parent.mkdir(parents=True, exist_ok=True)
            staging = TemporaryDirectory(prefix=".spotify-chaos-backup-", dir=destination.parent)
            stage_path = Path(staging.name) / "snapshot.sqlite3"
            descriptor = os.open(stage_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(descriptor)
            target = sqlite3.connect(stage_path, timeout=0, isolation_level=None)
            source_db.execute("PRAGMA busy_timeout = 0")
            target.execute("PRAGMA busy_timeout = 0")
            deadline = time.monotonic() + 30

            def check_progress(status: int, remaining: int, total: int) -> None:
                if time.monotonic() >= deadline:
                    raise HistoryError("History backup timed out; no completed backup was kept.")

            source_db.backup(target, pages=256, progress=check_progress, sleep=0.05)
            if (
                target.execute("PRAGMA application_id").fetchone()[0] != APPLICATION_ID
                or target.execute("PRAGMA user_version").fetchone()[0] != version
                or target.execute("PRAGMA quick_check").fetchall() != [("ok",)]
                or target.execute("PRAGMA foreign_key_check").fetchone() is not None
            ):
                raise HistoryError(
                    "History backup validation failed; no completed backup was kept."
                )
            store._validate_schema(target, version)
            target.close()
            target = None
            # Flush and close the private snapshot before publication. Open it
            # writable so fsync also works with Windows file-handle permissions.
            with stage_path.open("r+b") as handle:
                os.fsync(handle.fileno())

        # The source and destination SQLite connections are both closed. link()
        # atomically refuses any existing final path, including a substituted
        # symlink, instead of reopening a replaceable pathname for writing.
        try:
            os.link(stage_path, destination)
        except FileExistsError:
            raise HistoryError(
                "History backup destination already exists; choose a new destination."
            ) from None
        except OSError:
            raise HistoryError(
                "Cannot publish history backup safely. Use a writable destination on a "
                "filesystem that supports hard links."
            ) from None
        published = True
        return {"backup_created": True, "schema_version": version}
    except HistoryError:
        raise
    except (OSError, RuntimeError, sqlite3.Error):
        raise HistoryError(
            "Cannot create history backup; check database access and destination permissions."
        ) from None
    finally:
        if target is not None:
            try:
                target.close()
            except sqlite3.Error:
                pass
        if staging is not None:
            try:
                staging.cleanup()
            except OSError:
                raise HistoryError(
                    "History backup was published, but private staging cleanup failed."
                    if published
                    else "History backup failed and its private staging directory could not be removed."
                ) from None
