"""Collect playback observations separately from duration-qualified listening history.

Spotify does not supply the played duration here. These IDs still need normal
catalog verification before selection. A grant is bound to its Spotify account
once, so a token refresh or a new grant for the same account preserves the pool.
"""

import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

from .auth import AuthError, AuthManager
from .catalog import SPOTIFY_ID, CatalogClient, SpotifyAPIError
from .clock import DENVER
from .config import Settings
from .errors import ChaosError

_DATABASE = "recent.sqlite3"
_APPLICATION_ID = 0x53524354
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MICROSECOND = timedelta(microseconds=1)
_MAX_PAGES = 4
_HTTP_BUDGET = 5


def recent_auth(settings: Settings) -> AuthManager:
    """Keep the read grant isolated from catalog and publication credentials."""
    token = settings.data_dir / "recent-token.json"
    try:
        protected = {
            settings.token_path.resolve(),
            (settings.data_dir / "playlist-public-token.json").resolve(),
            (settings.data_dir / "playlist-test-token.json").resolve(),
        }
        for path in (token, settings.data_dir / _DATABASE):
            if (
                path.is_symlink()
                or path.resolve() in protected
                or (path.exists() and path.stat().st_nlink > 1)
            ):
                raise AuthError("Recent listening requires separate local data and token files.")
    except (OSError, RuntimeError):
        raise AuthError("Cannot check local recent listening paths.") from None
    return AuthManager(replace(settings, token_path=token), scopes=("user-read-recently-played",))


def _digest(*parts) -> str:
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def _grant(auth: AuthManager) -> str:
    return _digest(auth.settings.client_id, auth.authorization_generation())


@contextmanager
def _database(path: Path, *, write: bool = False):
    try:
        if write:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                path.touch(mode=0o600, exist_ok=False)
            except FileExistsError:
                pass
        # A read of a WAL database can create sidecars, even with mode=ro.
        with path.open("rb") as handle:
            header = handle.read(20)
        if header and header[18:20] != b"\x01\x01":
            raise ChaosError("Unsupported recent listening database format.")
        uri = path.resolve().as_uri() + ("?mode=rw" if write else "?mode=ro")
        with closing(sqlite3.connect(uri, uri=True)) as db, db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            app = db.execute("PRAGMA application_id").fetchone()[0]
            if write and not header and app == 0:
                db.execute(f"PRAGMA application_id = {_APPLICATION_ID}")
                db.execute("CREATE TABLE grants (grant_id TEXT PRIMARY KEY, account TEXT NOT NULL)")
                db.execute(
                    """CREATE TABLE observations (
                       account TEXT NOT NULL, played_us INTEGER NOT NULL,
                       track_id TEXT NOT NULL, credits TEXT NOT NULL,
                       PRIMARY KEY (account, played_us, track_id)) WITHOUT ROWID"""
                )
            elif app != _APPLICATION_ID:
                raise ChaosError("Unrecognized recent listening database.")
            yield db
    except (OSError, RuntimeError, sqlite3.Error):
        raise ChaosError("Cannot access the local recent listening database.") from None


def _has_data(path: Path) -> bool:
    # An interrupted first sync may leave only the empty private file.
    try:
        return path.stat().st_size > 0
    except FileNotFoundError:
        return False
    except OSError:
        raise ChaosError("Cannot inspect the local recent listening database.") from None


def _account(db: sqlite3.Connection, grant: str) -> str | None:
    row = db.execute("SELECT account FROM grants WHERE grant_id = ?", (grant,)).fetchone()
    return row[0] if row else None


def _timestamp(value: object) -> int | None:
    if not isinstance(value, str):
        return None
    try:
        instant = datetime.fromisoformat(value)
        if instant.tzinfo is not None and instant > _EPOCH:
            return (instant - _EPOCH) // _MICROSECOND
    except (ValueError, OverflowError):
        pass
    return None


def _primary(settings: Settings, credits: object) -> str | None:
    """Recheck all credits against current exclusions even when reading offline."""
    if not isinstance(credits, list) or not credits:
        return None
    seen = set()
    for credit in credits:
        if not isinstance(credit, list) or len(credit) != 2:
            return None
        artist_id, name = credit
        if (
            not isinstance(artist_id, str)
            or not SPOTIFY_ID.fullmatch(artist_id)
            or artist_id in seen
            or not isinstance(name, str)
            or not name.strip()
            or settings.is_excluded_artist(name, artist_id)
        ):
            return None
        seen.add(artist_id)
    return credits[0][0]


def _collect(client: CatalogClient, latest: int) -> tuple[list[tuple[int, str, str]], int]:
    rows = []
    skipped = 0
    before = None
    for _ in range(_MAX_PAGES):
        if client.requests_sent >= _HTTP_BUDGET:
            break
        page = client.recently_played(before=before)
        items = page.get("items")
        if not isinstance(items, list) or len(items) > 50:
            raise SpotifyAPIError("Spotify returned an invalid recently played page.")
        oldest = None
        for item in items:
            played = _timestamp(item.get("played_at")) if isinstance(item, dict) else None
            if played is None:
                skipped += 1
                continue
            oldest = played if oldest is None else min(played, oldest)
            raw = item.get("track")
            track = CatalogClient._track(raw)
            if track is None or raw.get("linked_from") or raw.get("is_local", False) is not False:
                skipped += 1
                continue
            credits = [[artist.id, artist.name] for artist in track.artists]
            if _primary(client.settings, credits) is None:
                skipped += 1
                continue
            rows.append((played, track.id, json.dumps(credits)))
        # Always overlap the newest saved observation. Never forward Spotify's
        # next URL or any response-supplied URL to the authenticated client.
        if oldest is None or oldest <= latest or not page.get("next"):
            break
        cursor = oldest // 1000
        if cursor <= 0 or (before is not None and cursor >= before):
            break
        before = cursor
    return rows, skipped


def sync_recent(settings: Settings) -> dict:
    """Read at most 200 recent items, then commit the entire batch atomically."""
    try:
        return _sync_recent(settings)
    except AuthError as error:
        raise AuthError(
            str(error).replace("spotify-chaos auth", "spotify-chaos recent-auth")
        ) from None


def _sync_recent(settings: Settings) -> dict:
    auth = recent_auth(settings)
    grant = _grant(auth)
    path = settings.data_dir / _DATABASE
    account = None
    latest = 0
    if _has_data(path):
        with _database(path) as db:
            account = _account(db, grant)
            if account:
                latest = db.execute(
                    "SELECT coalesce(max(played_us), 0) FROM observations WHERE account = ?",
                    (account,),
                ).fetchone()[0]
    # Identity checks and forced refresh retries share the same budget. No 429 retries.
    client = CatalogClient(settings, auth, max_retries=0, request_budget=_HTTP_BUDGET)
    if account is None:
        account = _digest(settings.client_id, client.current_user_id())
    rows, skipped = _collect(client, latest)
    if grant != _grant(auth):
        raise AuthError("Recent listening authorization changed during collection. Retry sync.")
    with _database(path, write=True) as db:
        db.execute("INSERT OR IGNORE INTO grants VALUES (?, ?)", (grant, account))
        if _account(db, grant) != account:
            raise AuthError("Recent listening account changed during collection. Retry sync.")
        added = db.executemany(
            "INSERT OR IGNORE INTO observations VALUES (?, ?, ?, ?)",
            ((account, *row) for row in rows),
        ).rowcount
        tracks = db.execute(
            "SELECT count(DISTINCT track_id) FROM observations WHERE account = ?", (account,)
        ).fetchone()[0]
    return {
        "status": "SYNCED",
        "http_attempts": client.requests_sent,
        "observations_added": added,
        "duplicates": len(rows) - added,
        "skipped": skipped,
        "tracks": tracks,
    }


def recent_tracks(settings: Settings, as_of: date) -> dict[str, str]:
    """Read unique IDs, newest first through the selected Denver date, without HTTP."""
    path = settings.data_dir / _DATABASE
    if not _has_data(path):
        return {}
    try:
        grant = _grant(recent_auth(settings))
    except AuthError:
        return {}
    cutoff = (datetime.combine(as_of, time.max, DENVER) - _EPOCH) // _MICROSECOND
    with _database(path) as db:
        account = _account(db, grant)
        if account is None:
            return {}
        result = {}
        # SQLite takes credits from the row containing the unique per-track maximum.
        for track_id, credits, _ in db.execute(
            """SELECT track_id, credits, max(played_us) AS last_play
               FROM observations WHERE account = ? AND played_us <= ?
               GROUP BY track_id ORDER BY last_play DESC, track_id""",
            (account, cutoff),
        ):
            if not isinstance(track_id, str) or not SPOTIFY_ID.fullmatch(track_id):
                continue
            try:
                primary = _primary(settings, json.loads(credits))
            except (TypeError, ValueError, RecursionError):
                continue
            if primary:
                result[track_id] = primary
        return result
