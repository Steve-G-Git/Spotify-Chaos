"""Personal Spotify OAuth using authorization code + PKCE, without a client secret.

Token POSTs deliberately have no automatic retries: a timed-out request may already
have consumed a code or rotated a refresh token. Reauthorization is the safe recovery.
"""

from __future__ import annotations

import base64
import calendar
import hashlib
import hmac
import json
import math
import os
import secrets
import tempfile
import time
import webbrowser
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Callable
from urllib.parse import parse_qs, urlencode, urlsplit

import requests

from .errors import ChaosError

if TYPE_CHECKING:
    from .config import Settings

AUTHORIZE_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"
TOKEN_TIMEOUT = (5, 30)


class AuthError(ChaosError):
    """A safe-to-display authentication failure containing no server response body."""


def refresh_deadline(authorized_at: float) -> float:
    """Spotify's six-calendar-month lifetime begins at original authorization."""
    start = datetime.fromtimestamp(authorized_at, timezone.utc)
    month_index = start.year * 12 + start.month - 1 + 6
    year, month0 = divmod(month_index, 12)
    month = month0 + 1
    return start.replace(
        year=year,
        month=month,
        day=min(start.day, calendar.monthrange(year, month)[1]),
    ).timestamp()


def _number(value: object) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


class AuthManager:
    def __init__(
        self,
        settings: Settings,
        session: requests.Session | None = None,
        clock: Callable[[], float] = time.time,
        scopes: tuple[str, ...] = (),
    ) -> None:
        self.settings = settings
        self.session = session if session is not None else requests.Session()
        self.clock = clock
        self.scopes = tuple(sorted(set(scopes)))

    def __repr__(self) -> str:
        return "AuthManager(<credentials hidden>)"

    def _read_token(self, *, discard_expired: bool = True) -> dict:
        try:
            token = json.loads(self.settings.token_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise AuthError(
                "No saved authorization. Run spotify-chaos auth on your computer."
            ) from None
        except (OSError, ValueError):
            raise AuthError(
                "Saved authorization is unreadable. Run spotify-chaos auth again."
            ) from None
        if not isinstance(token, dict) or token.get("schema_version") != 1:
            raise AuthError("Unsupported authorization cache. Run spotify-chaos auth again.")
        if token.get("client_id") != self.settings.client_id:
            raise AuthError(
                "Saved authorization belongs to another app. Run spotify-chaos auth again."
            )
        for key in ("access_token", "refresh_token"):
            if not isinstance(token.get(key), str) or not token[key]:
                raise AuthError("Saved authorization is incomplete. Run spotify-chaos auth again.")
        if not _number(token.get("expires_at")) or not _number(token.get("authorized_at")):
            raise AuthError("Saved authorization has invalid dates. Run spotify-chaos auth again.")
        if not isinstance(token.get("scope", ""), str):
            raise AuthError("Saved authorization has invalid scopes. Run spotify-chaos auth again.")
        try:
            deadline = refresh_deadline(token["authorized_at"])
        except (OverflowError, ValueError, OSError):
            raise AuthError(
                "Saved authorization has invalid dates. Run spotify-chaos auth again."
            ) from None
        if self.clock() >= deadline:
            if discard_expired:
                self._discard_token()
            raise AuthError(
                "Spotify's six-month authorization lifetime ended. Run spotify-chaos auth again."
            )
        if token["authorized_at"] > self.clock() + 60:
            raise AuthError("Saved authorization is dated in the future. Check the computer clock.")
        if not set(self.scopes).issubset(token.get("scope", "").split()):
            raise AuthError(
                "Saved authorization lacks required permissions. Run spotify-chaos auth again."
            )
        return token

    def _discard_token(self) -> None:
        try:
            self.settings.token_path.unlink(missing_ok=True)
        except OSError:
            raise AuthError(
                "Cannot remove expired authorization cache. Remove it locally and reauthorize."
            ) from None

    def _save_token(self, token: dict) -> None:
        """Replace the entire cache atomically, keeping interrupted writes recoverable."""
        path: Path = self.settings.token_path
        temporary = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd, temporary = tempfile.mkstemp(prefix=".oauth-", suffix=".tmp", dir=path.parent)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                if os.name == "posix":
                    os.fchmod(handle.fileno(), 0o600)
                json.dump(token, handle)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
            temporary = None
        except (OSError, ValueError, TypeError):
            raise AuthError(
                "Cannot securely save authorization. Check local data directory permissions."
            ) from None
        finally:
            if temporary is not None:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass

    def _request_token(self, payload: dict, *, refreshing: bool = False) -> dict:
        try:
            response = self.session.post(
                TOKEN_URL,
                data=payload,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=TOKEN_TIMEOUT,
                allow_redirects=False,
            )
        except requests.RequestException:
            raise AuthError(
                "Spotify authorization request failed or timed out. Reauthorize if refresh fails."
            ) from None
        try:
            body = response.json()
        except (ValueError, requests.exceptions.JSONDecodeError):
            raise AuthError("Spotify returned an unreadable authorization response.") from None
        if not isinstance(body, dict):
            raise AuthError("Spotify returned an invalid authorization response.")
        if response.status_code != 200:
            if body.get("error") == "invalid_grant":
                if refreshing:
                    self._discard_token()
                raise AuthError(
                    "Spotify authorization expired or was revoked. Run spotify-chaos auth again."
                )
            if response.status_code == 429:
                raise AuthError("Spotify authorization is rate limited. Try again later.")
            if response.status_code in (400, 401, 403):
                raise AuthError(
                    "Spotify rejected authorization. Check the app, redirect URI, and allowed user."
                )
            raise AuthError("Spotify authorization is temporarily unavailable. Try again later.")
        if (
            not isinstance(body.get("access_token"), str)
            or not body["access_token"]
            or not _number(body.get("expires_in"))
            or body["expires_in"] <= 0
            or str(body.get("token_type", "")).casefold() != "bearer"
        ):
            raise AuthError("Spotify returned an incomplete authorization response.")
        if "refresh_token" in body and (
            not isinstance(body["refresh_token"], str) or not body["refresh_token"]
        ):
            raise AuthError("Spotify returned an invalid refresh token.")
        if "scope" in body and not isinstance(body["scope"], str):
            raise AuthError("Spotify returned invalid authorization scopes.")
        return body

    def authorization_generation(self) -> float:
        """Read the original authorization time without modifying the token file."""
        return self._read_token(discard_expired=False)["authorized_at"]

    def get_access_token(self, force_refresh: bool = False) -> str:
        self.settings.validate_for_auth()
        previous = self._read_token()
        if not force_refresh and previous["expires_at"] > self.clock() + 60:
            return previous["access_token"]
        body = self._request_token(
            {
                "grant_type": "refresh_token",
                "refresh_token": previous["refresh_token"],
                "client_id": self.settings.client_id,
            },
            refreshing=True,
        )
        token = {
            **previous,
            "access_token": body["access_token"],
            "refresh_token": body.get("refresh_token", previous["refresh_token"]),
            "expires_at": self.clock() + body["expires_in"],
            "scope": body.get("scope", previous.get("scope", "")),
        }
        self._save_token(token)
        if not set(self.scopes).issubset(token["scope"].split()):
            raise AuthError(
                "Spotify did not grant required permissions. Run spotify-chaos auth again."
            )
        return token["access_token"]

    def authorize(self, open_browser: bool = True, timeout: float = 180) -> None:
        self.settings.validate_for_auth()
        if not _number(timeout) or timeout <= 0:
            raise AuthError("Authorization timeout must be a positive number of seconds.")
        verifier = secrets.token_urlsafe(64)
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
            .rstrip(b"=")
            .decode("ascii")
        )
        state = secrets.token_urlsafe(32)
        redirect = urlsplit(self.settings.redirect_uri)
        # The initial authorization listener is intentionally local IPv4 only.
        if redirect.scheme != "http" or redirect.hostname != "127.0.0.1" or not redirect.port:
            raise AuthError(
                "Initial authorization requires an http://127.0.0.1:PORT/callback redirect URI."
            )
        result: dict[str, str] = {}

        class CallbackHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                # Default HTTP logs expose the authorization code in the URL.
                pass

            def _respond(self, status: int, message: str) -> None:
                content = message.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)

            def do_GET(self) -> None:
                parsed = urlsplit(self.path)
                if parsed.path != (redirect.path or "/"):
                    self._respond(404, "Unknown authorization callback path.")
                    return
                try:
                    query = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True)
                except ValueError:
                    self._respond(400, "Invalid authorization callback.")
                    return
                received_state = query.get("state", [])
                if (
                    len(received_state) != 1
                    or not received_state[0].isascii()
                    or not hmac.compare_digest(received_state[0], state)
                ):
                    self._respond(
                        400, "Invalid authorization state. Return to Spotify and try again."
                    )
                    return
                if any(len(values) != 1 for values in query.values()):
                    self._respond(400, "Invalid authorization callback parameters.")
                    return
                if "error" in query and "code" not in query:
                    result["error"] = "denied"
                    self._respond(400, "Spotify authorization was denied. You may close this tab.")
                elif query.get("code", [""])[0] and "error" not in query:
                    result["code"] = query["code"][0]
                    self._respond(
                        200, "Authorization received. Return to the terminal for the result."
                    )
                else:
                    self._respond(400, "Invalid authorization callback.")

        class CallbackServer(HTTPServer):
            allow_reuse_address = False

            def get_request(self):
                connection, address = super().get_request()
                connection.settimeout(1)
                return connection, address

            def handle_error(self, request, client_address):
                # Never print callback request data, including on disconnects.
                pass

        try:
            server = CallbackServer(("127.0.0.1", redirect.port), CallbackHandler)
        except OSError:
            raise AuthError(
                "Cannot open local OAuth callback port. Close the other listener and retry."
            ) from None
        params = {
            "client_id": self.settings.client_id,
            "response_type": "code",
            "redirect_uri": self.settings.redirect_uri,
            "state": state,
            "code_challenge_method": "S256",
            "code_challenge": challenge,
        }
        if self.scopes:
            params["scope"] = " ".join(self.scopes)
        authorization_url = AUTHORIZE_URL + "?" + urlencode(params)
        with server:
            server.timeout = 0.25
            print("Open this Spotify authorization URL on this computer:")
            print(authorization_url)
            if open_browser:
                try:
                    webbrowser.open(authorization_url, new=1)
                except webbrowser.Error:
                    pass  # The URL above can be opened manually.
            deadline = time.monotonic() + timeout
            while not result and time.monotonic() < deadline:
                server.handle_request()
        if not result:
            raise AuthError("Spotify authorization timed out. Run spotify-chaos auth again.")
        if "error" in result:
            raise AuthError("Spotify authorization was denied. No tokens were saved.")
        body = self._request_token(
            {
                "grant_type": "authorization_code",
                "code": result["code"],
                "redirect_uri": self.settings.redirect_uri,
                "client_id": self.settings.client_id,
                "code_verifier": verifier,
            }
        )
        if not body.get("refresh_token"):
            raise AuthError("Spotify did not return a refresh token. Run spotify-chaos auth again.")
        token = {
            "schema_version": 1,
            "client_id": self.settings.client_id,
            "access_token": body["access_token"],
            "refresh_token": body["refresh_token"],
            "authorized_at": self.clock(),
            "expires_at": self.clock() + body["expires_in"],
            "scope": body.get("scope", ""),
        }
        self._save_token(token)
        if not set(self.scopes).issubset(token["scope"].split()):
            raise AuthError(
                "Spotify did not grant required permissions. Run spotify-chaos auth again."
            )
