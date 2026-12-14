"""HTTP transport for the journaled Spotify playlist publication workflow."""

import re
from collections.abc import Mapping

import requests

from .catalog import API_ROOT, TokenProvider
from .cooldowns import CooldownIndex
from .playlist_plan import Candidate
from .playlist_publication import (
    Publication,
    Reply,
    TransportFailure,
    publish_and_verify,
    recover_publication,
)
from .publication_journal import PublicationJournal

_GET_PATHS = frozenset({"/me", "/me/playlists", "/me/library/contains"})
_PLAYLIST_PATH = re.compile(r"/playlists/[A-Za-z0-9]{22}(/items)?")


class PlaylistHTTP:
    """Send each allowed request once to Spotify using one account token per run."""

    def __init__(
        self, auth: TokenProvider, *, session: requests.Session, profile_public: bool = False
    ) -> None:
        self._auth = auth
        self._session = session
        self._profile_public = profile_public
        self._token: str | None = None

    def __call__(
        self, method: str, path: str, params: Mapping[str, object] | None, body: dict | None
    ) -> Reply:
        playlist_path = _PLAYLIST_PATH.fullmatch(path)
        allowed = (
            (method == "GET" and (path in _GET_PATHS or playlist_path is not None))
            or (
                method == "POST"
                and (
                    (
                        path == "/me/playlists"
                        and body is not None
                        and body.get("public") is self._profile_public
                    )
                    or (playlist_path is not None and playlist_path.group(1) == "/items")
                )
            )
            or (
                method == "PUT"
                and (
                    path == "/me/library"
                    or (
                        playlist_path is not None
                        and playlist_path.group(1) is None
                        and params is None
                        and body is not None
                        and body.keys() == {"public"}
                        and body["public"] is self._profile_public
                    )
                )
            )
        )
        if not allowed:
            raise ValueError("Unsupported Spotify playlist request.")

        if self._token is None:
            self._token = self._auth.get_access_token()
        try:
            response = self._session.request(
                method,
                API_ROOT + path,
                params=params,
                json=body,
                headers={"Authorization": f"Bearer {self._token}"},
                timeout=(5, 20),
                allow_redirects=False,
            )
        except requests.RequestException:
            raise TransportFailure("Could not obtain a Spotify playlist response.") from None

        try:
            payload = response.json()
        except ValueError:
            payload = None
        return Reply(response.status_code, payload)


def publish_spotify_plan(
    ordered_ids: tuple[str, ...],
    pool: tuple[Candidate, ...],
    cooldowns: CooldownIndex,
    name: str,
    *,
    auth: TokenProvider,
    journal: PublicationJournal,
    run_key: str,
    session: requests.Session | None = None,
) -> Publication:
    """Connect a validated plan to HTTP with a fresh transport and mandatory journal."""
    if journal is None or not run_key.strip():
        raise ValueError("Publication requires a journal and stable run key.")

    def run(http_session: requests.Session) -> Publication:
        return publish_and_verify(
            ordered_ids,
            pool,
            cooldowns,
            name,
            PlaylistHTTP(auth, session=http_session),
            journal=journal,
            run_key=run_key,
            require_unpublished=True,
        )

    if session is not None:
        return run(session)
    with requests.Session() as http_session:
        return run(http_session)


def recover_spotify_plan(
    *,
    auth: TokenProvider,
    journal: PublicationJournal,
    run_key: str,
    session: requests.Session | None = None,
) -> Publication:
    """Read back the journaled publication using the existing transport."""
    if session is not None:
        return recover_publication(PlaylistHTTP(auth, session=session), journal, run_key)
    with requests.Session() as http_session:
        return recover_publication(PlaylistHTTP(auth, session=http_session), journal, run_key)
