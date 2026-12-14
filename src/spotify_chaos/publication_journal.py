"""Local SQLite write intents. A run key can be claimed only once."""

import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import uuid4

from .decision_models import ArtistIdentity, TrackIdentity
from .errors import ChaosError


class JournalError(ChaosError):
    """Publication state could not be locked, read, or durably recorded."""


@contextmanager
def daily_publish_lock(data_dir: Path) -> Iterator[None]:
    """Hold a single writer across daily publication requests and history commits."""
    try:
        # The lock lives in a separate database so journal and history commits can proceed.
        lock = sqlite3.connect(
            data_dir / "daily-publish-lock.sqlite3", timeout=0, isolation_level=None
        )
    except sqlite3.Error:
        raise JournalError(
            "Cannot open the daily publication lock in the data directory."
        ) from None
    with closing(lock):
        try:
            lock.execute("BEGIN IMMEDIATE")
        except sqlite3.Error as error:
            code = getattr(error, "sqlite_errorcode", 0) & 0xFF
            if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise JournalError(
                    "Another daily publication is using this data directory."
                ) from None
            raise JournalError("Cannot acquire the daily publication lock.") from None
        yield


@dataclass(frozen=True)
class Intent:
    run_key: str
    description: str
    stage: str
    playlist_id: str | None


@dataclass(frozen=True)
class StoredPlan:
    intent: Intent
    name: str
    owner_id: str
    account_id: str
    ordered_ids: tuple[str, ...]
    track_identities: tuple[TrackIdentity, ...] | None = None
    profile_public: bool = False


def _decode_track_identities(
    values: object, ordered_ids: tuple[str, ...]
) -> tuple[TrackIdentity, ...]:
    if not isinstance(values, list) or len(values) != len(ordered_ids):
        raise ValueError
    tracks = []
    for value, track_id in zip(values, ordered_ids, strict=True):
        if not isinstance(value, dict) or value.get("spotify_track_id") != track_id:
            raise ValueError
        if not isinstance(value.get("artists"), list):
            raise ValueError
        value["artists"] = tuple(ArtistIdentity(**artist) for artist in value["artists"])
        tracks.append(TrackIdentity(**value))
    return tuple(tracks)


class PublicationJournal:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            try:
                descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(descriptor)
            with closing(sqlite3.connect(self.path, timeout=5)) as database, database:
                database.execute("PRAGMA synchronous = FULL")
                database.execute("BEGIN IMMEDIATE")
                database.execute(
                    """CREATE TABLE IF NOT EXISTS publication_intents (
                           run_key TEXT PRIMARY KEY,
                           plan TEXT NOT NULL,
                           description TEXT NOT NULL UNIQUE,
                           stage TEXT NOT NULL,
                           playlist_id TEXT
                       )"""
                )
                yield database
        except (OSError, sqlite3.Error):
            raise JournalError("Cannot commit or read the local publication journal.") from None

    def load(self, run_key: str) -> StoredPlan | None:
        """Read an existing intent without opening the database for writes."""
        try:
            path = self.path.resolve(strict=True)
        except FileNotFoundError:
            return None
        except OSError:
            raise JournalError("Cannot read the local publication journal.") from None
        try:
            with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as database:
                row = database.execute(
                    "SELECT plan, description, stage, playlist_id FROM publication_intents "
                    "WHERE run_key = ?",
                    (run_key,),
                ).fetchone()
            if row is None:
                return None
            raw_plan, description, stage, playlist_id = row
            plan = json.loads(raw_plan)
            if not isinstance(plan, list) or len(plan) not in (4, 5, 6):
                raise ValueError
            name, owner_id, account_id, ordered_ids = plan[:4]
            if not isinstance(ordered_ids, list) or not all(
                isinstance(value, str) and value
                for value in (name, owner_id, account_id, description, stage, *ordered_ids)
            ):
                raise ValueError
            ordered_ids = tuple(ordered_ids)
            track_identities = (
                _decode_track_identities(plan[4], ordered_ids) if len(plan) >= 5 else None
            )
            profile_public = len(plan) == 6
            if profile_public and (plan[5] is not True or not track_identities):
                raise ValueError
            return StoredPlan(
                Intent(run_key, description, stage, playlist_id),
                name,
                owner_id,
                account_id,
                ordered_ids,
                track_identities,
                profile_public,
            )
        except (OSError, sqlite3.Error, ValueError, TypeError):
            raise JournalError("Cannot read the local publication journal.") from None

    def claim(
        self,
        run_key: str,
        name: str,
        owner_id: str,
        account_id: str,
        ordered_ids: tuple[str, ...],
        *,
        track_identities: tuple[TrackIdentity, ...] | None = None,
        profile_public: bool = False,
    ) -> tuple[Intent | None, bool]:
        """Return the existing matching intent or commit a new create intent."""
        if type(profile_public) is not bool:
            raise JournalError("Publication profile visibility must be a boolean.")
        if profile_public and not track_identities:
            raise JournalError("Public profile visibility requires stored track identities.")
        fields = [name, owner_id, account_id, ordered_ids]
        if track_identities is not None:
            if tuple(track.spotify_track_id for track in track_identities) != ordered_ids:
                raise JournalError("The publication identities do not match the plan.")
            fields.append([asdict(track) for track in track_identities])
        if profile_public:
            fields.append(True)
        plan = json.dumps(fields, separators=(",", ":"))
        with self._transaction() as database:
            row = database.execute(
                "SELECT plan, description, stage, playlist_id FROM publication_intents "
                "WHERE run_key = ?",
                (run_key,),
            ).fetchone()
            if row is not None:
                stored_plan, description, stage, playlist_id = row
                if stored_plan != plan:
                    return None, False
                return Intent(run_key, description, stage, playlist_id), False
            description = f"Spotify Chaos run: {uuid4().hex}"
            intent = Intent(run_key, description, "create_requested", None)
            database.execute(
                "INSERT INTO publication_intents VALUES (?, ?, ?, ?, ?)",
                (run_key, plan, description, intent.stage, None),
            )
        return intent, True

    def advance(self, intent: Intent, stage: str, playlist_id: str) -> Intent:
        """Persist the observed playlist ID and the next write's intent before sending it."""
        with self._transaction() as database:
            updated = database.execute(
                "UPDATE publication_intents SET stage = ?, playlist_id = ? "
                "WHERE run_key = ? AND description = ? AND stage = ?",
                (stage, playlist_id, intent.run_key, intent.description, intent.stage),
            )
            if updated.rowcount != 1:
                raise JournalError("The local publication intent changed.")
        return Intent(intent.run_key, intent.description, stage, playlist_id)
