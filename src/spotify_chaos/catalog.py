"""Small, read-only adapter for the current Spotify Web API.

No recommendation, audio-features, related-artists, or playlist writes are used.
Transport errors and response bodies are never included in public error messages.
"""

from __future__ import annotations

import math
import random
import re
import time
import unicodedata
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Callable, Protocol
from urllib.parse import urlsplit

import requests

from .config import Settings
from .errors import ChaosError

API_ROOT = "https://api.spotify.com/v1"
SPOTIFY_ID = re.compile(r"^[A-Za-z0-9]{22}$")


class CatalogBudgetExhausted(ChaosError):
    """The command used its allowed number of catalog HTTP attempts."""


def _catalog_name(value: object) -> bool:
    if not isinstance(value, str) or not value.strip() or len(value) > 4096:
        return False
    normalized = " ".join(unicodedata.normalize("NFKC", value).split())
    return bool(normalized) and not any(
        unicodedata.category(character) in {"Cc", "Cs"} for character in normalized
    )


def valid_search_genre(genre: str) -> bool:
    return (
        isinstance(genre, str)
        and 1 <= len(genre) <= 80
        and genre.strip().casefold() not in {"", "unknown"}
        and genre.isprintable()
        and re.fullmatch(r"[\w &.'()+/-]+", genre) is not None
    )


class TokenProvider(Protocol):
    def get_access_token(self, force_refresh: bool = False) -> str: ...


class SpotifyAPIError(ChaosError):
    def __init__(self, message: str, *, status: int | None = None, blocked: bool = False):
        super().__init__(message)
        self.status = status
        self.blocked = blocked


@dataclass(frozen=True)
class Artist:
    id: str
    name: str


@dataclass(frozen=True)
class CatalogTrack:
    id: str
    uri: str
    name: str
    artists: tuple[Artist, ...]


@dataclass(frozen=True)
class TrackLookup:
    status: str
    track: CatalogTrack | None = None


class CatalogClient:
    """Retry safe GETs only, with a fixed request budget and bounded waits."""

    def __init__(
        self,
        settings: Settings,
        auth: TokenProvider,
        *,
        session: requests.Session | None = None,
        sleep: Callable[[float], None] = time.sleep,
        jitter: Callable[[], float] = random.random,
        max_retries: int = 3,
        max_wait: float = 60,
        request_budget: int | None = None,
    ):
        self.settings = settings
        self.auth = auth
        self.session = session if session is not None else requests.Session()
        self.sleep = sleep
        self.jitter = jitter
        if not 0 <= max_retries <= 5 or not 0 <= max_wait <= 60:
            raise ValueError("Retries must be 0..5 and maximum wait 0..60 seconds.")
        self.max_retries = max_retries
        self.max_wait = max_wait
        if request_budget is not None and (
            type(request_budget) is not int or not 1 <= request_budget <= 100
        ):
            raise ValueError("Catalog request budget must be 1..100.")
        self.request_budget = request_budget
        self.requests_sent = 0

    def _check_budget(self) -> None:
        if self.request_budget is not None and self.requests_sent >= self.request_budget:
            raise CatalogBudgetExhausted("Catalog HTTP attempt budget exhausted.")

    def _pause(self, retry: int, retry_after: str | None = None) -> None:
        self._check_budget()
        delay = (2**retry) + self.jitter()
        if retry_after is not None:
            try:
                delay = float(retry_after)
            except ValueError:
                try:
                    instant = parsedate_to_datetime(retry_after)
                    delay = (instant - datetime.now(UTC)).total_seconds()
                except (ValueError, TypeError, OverflowError):
                    delay = (2**retry) + self.jitter()
            if not math.isfinite(delay):
                raise SpotifyAPIError("Spotify returned an invalid retry delay.")
            delay = max(0, delay)
        if delay > self.max_wait:
            raise SpotifyAPIError(
                "Spotify requires a longer wait. Try again later; no early retry was sent.",
                status=429,
                blocked=True,
            )
        self.sleep(delay)

    def _get(self, path: str, params: dict) -> dict:
        # A caller can never redirect a bearer token to a response-provided URL.
        if path not in {"/search", "/me", "/me/player/recently-played"} and not (
            path.startswith("/tracks/") and SPOTIFY_ID.fullmatch(path.removeprefix("/tracks/"))
        ):
            raise ValueError("Unsupported catalog endpoint.")
        refreshed = False
        retry = 0
        while True:
            self._check_budget()
            token = self.auth.get_access_token()
            self.requests_sent += 1
            try:
                response = self.session.get(
                    API_ROOT + path,
                    params=params,
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=(5, 20),
                    allow_redirects=False,
                )
            except (requests.Timeout, requests.ConnectionError):
                if retry >= self.max_retries:
                    raise SpotifyAPIError(
                        "Spotify catalog request failed after bounded retries."
                    ) from None
                self._pause(retry)
                retry += 1
                continue
            except requests.RequestException:
                raise SpotifyAPIError("Spotify catalog request could not be sent.") from None

            status = response.status_code
            if status == 401 and not refreshed:
                self._check_budget()
                self.auth.get_access_token(force_refresh=True)
                refreshed = True
                continue
            if status in (401, 403):
                raise SpotifyAPIError(
                    "Spotify denied catalog access. Check authorization, app allowlist, "
                    "Premium eligibility, and current endpoint permissions.",
                    status=status,
                    blocked=True,
                )
            if status == 429:
                try:
                    body = response.json()
                    error = body.get("error", {}) if isinstance(body, dict) else {}
                    quota = isinstance(error, dict) and error.get("reason") == "QUOTA_EXCEEDED"
                except ValueError:
                    quota = False
                if quota:
                    raise SpotifyAPIError(
                        "Spotify development quota is exhausted. Stop and retry later.",
                        status=status,
                        blocked=True,
                    )
            if status in (429, 500, 502, 503, 504):
                if retry >= self.max_retries:
                    raise SpotifyAPIError(
                        "Spotify catalog retry budget exhausted.",
                        status=status,
                        blocked=status == 429,
                    )
                self._pause(retry, response.headers.get("Retry-After"))
                retry += 1
                continue
            if status != 200:
                raise SpotifyAPIError(
                    f"Spotify catalog returned HTTP {status}; request was not retried.",
                    status=status,
                )
            try:
                result = response.json()
            except ValueError:
                raise SpotifyAPIError("Spotify returned invalid JSON.") from None
            if not isinstance(result, dict):
                raise SpotifyAPIError("Spotify returned an invalid catalog response.")
            return result

    @staticmethod
    def _track(item: object) -> CatalogTrack | None:
        if not isinstance(item, dict) or item.get("is_local") or item.get("type") != "track":
            return None
        track_id = item.get("id")
        if not isinstance(track_id, str) or not SPOTIFY_ID.fullmatch(track_id):
            return None
        if item.get("uri") != f"spotify:track:{track_id}" or not _catalog_name(item.get("name")):
            return None
        if item.get("is_playable") is False or item.get("restrictions"):
            return None
        raw_artists = item.get("artists")
        if not isinstance(raw_artists, list) or not raw_artists:
            return None
        artists = []
        for artist in raw_artists:
            if not isinstance(artist, dict):
                return None
            artist_id = artist.get("id")
            name = artist.get("name")
            if not isinstance(artist_id, str) or not SPOTIFY_ID.fullmatch(artist_id):
                return None
            if not _catalog_name(name):
                return None
            artists.append(Artist(artist_id, name))
        return CatalogTrack(track_id, item["uri"], item["name"], tuple(artists))

    def current_user_id(self) -> str:
        """Bind read-only playback observations to the consenting account."""
        profile = self._get("/me", {})
        value = profile.get("account_id", profile.get("id"))
        if (
            not isinstance(value, str)
            or not 1 <= len(value) <= 256
            or not value.isprintable()
            or any(char.isspace() for char in value)
        ):
            raise SpotifyAPIError("Spotify did not return a valid account identifier.")
        return value

    def recently_played(self, *, before: int | None = None) -> dict:
        """Read a single page. Never follow a response-provided URL."""
        params = {"limit": 50}
        if before is not None:
            if type(before) is not int or before <= 0:
                raise ValueError("Expected a positive playback cursor.")
            params["before"] = before
        return self._get("/me/player/recently-played", params)

    def search_genre(self, genre: str, *, offset: int = 0) -> list[CatalogTrack]:
        """Get one page of discovery leads. Each still needs an exact lookup."""
        if not valid_search_genre(genre):
            raise ValueError("Expected a valid genre label.")
        if type(offset) is not int or not 0 <= offset <= 990 or offset % 10:
            raise ValueError("Expected a page offset of 0, 10, ..., 990.")
        return self._search_tracks(f'genre:"{genre}"', limit=10, offset=offset, pages=1)

    def lookup_track(self, track_id: str) -> TrackLookup:
        """Look up one exact recording in the authorized user's market."""
        if not isinstance(track_id, str) or not SPOTIFY_ID.fullmatch(track_id):
            raise ValueError("Expected a Spotify track ID.")
        params = {"market": self.settings.market} if self.settings.market else {}
        try:
            item = self._get(f"/tracks/{track_id}", params)
        except SpotifyAPIError as error:
            if error.status == 404:
                return TrackLookup("NOT_FOUND")
            raise

        if item.get("id") != track_id or item.get("linked_from"):
            # Do not attach replacement credits or availability to the requested ID.
            return TrackLookup("IDENTITY_UNVERIFIED")
        if item.get("is_local") is not False and "is_local" in item:
            return TrackLookup("IDENTITY_UNVERIFIED")

        availability = item.get("is_playable")
        restrictions = item.get("restrictions", {})
        if (availability is not None and type(availability) is not bool) or not isinstance(
            restrictions, dict
        ):
            return TrackLookup("RESPONSE_UNVERIFIED")
        # Parse credits even for a restricted recording so hard exclusions still apply.
        track = self._track({**item, "is_playable": True, "restrictions": {}})
        if track is None or len({artist.id for artist in track.artists}) != len(track.artists):
            return TrackLookup("CREDITS_UNVERIFIED")
        if restrictions or availability is False:
            status = "UNAVAILABLE"
        elif availability is True:
            status = "PLAYABLE"
        else:
            status = "AVAILABILITY_UNKNOWN"
        return TrackLookup(status, track)

    def search_tracks(self, query: str, *, limit: int = 5) -> list[CatalogTrack]:
        """Return up to limit usable, nonexcluded catalog results, at most 20 pages.

        Search presence is catalog evidence only, not proof of playback or familiarity.
        Spotify's current 10-result maximum is applied to each request.
        """
        return self._search_tracks(query, limit=limit, offset=0, pages=20)

    def _search_tracks(
        self, query: str, *, limit: int, offset: int, pages: int
    ) -> list[CatalogTrack]:
        if not query.strip() or len(query) > 500:
            raise ValueError("Search query must contain 1..500 characters.")
        if not 1 <= limit <= 100:
            raise ValueError("Result limit must be 1..100.")
        tracks: list[CatalogTrack] = []
        seen: set[str] = set()
        for page_number in range(pages):
            params = {
                "q": query,
                "type": "track",
                "limit": min(10, limit - len(tracks)),
                "offset": offset,
            }
            if self.settings.market:
                params["market"] = self.settings.market
            data = self._get("/search", params)
            page = data.get("tracks")
            if not isinstance(page, dict) or not isinstance(page.get("items"), list):
                raise SpotifyAPIError("Spotify catalog response is missing the track page.")
            items = page["items"]
            for item in items:
                track = self._track(item)
                if track is None or track.id in seen:
                    continue
                seen.add(track.id)
                if any(self.settings.is_excluded(a.name, a.id) for a in track.artists):
                    continue
                tracks.append(track)
                if len(tracks) == limit:
                    return tracks
            if page_number + 1 == pages:
                break
            next_url = page.get("next")
            if not next_url or not items:
                break
            if not isinstance(next_url, str):
                raise SpotifyAPIError("Spotify returned invalid pagination metadata.")
            parsed = urlsplit(next_url)
            if (
                parsed.scheme != "https"
                or parsed.netloc != "api.spotify.com"
                or parsed.path != "/v1/search"
            ):
                raise SpotifyAPIError("Spotify returned an untrusted pagination URL.")
            offset += len(items)
        return tracks
