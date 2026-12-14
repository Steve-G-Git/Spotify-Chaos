"""OAuth tests use synthetic credentials and mocked Spotify responses only."""

import base64
import hashlib
import json
import os
import socket
import threading
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
import requests

from spotify_chaos.auth import AuthError, AuthManager, refresh_deadline

NOW = datetime(2026, 11, 14, 12, tzinfo=timezone.utc).timestamp()


@pytest.fixture
def settings(tmp_path):
    return SimpleNamespace(
        client_id="synthetic-client-id",
        redirect_uri="http://127.0.0.1:8765/callback",
        token_path=tmp_path / "private" / "token.json",
        validate_for_auth=lambda: None,
    )


def saved_token(settings, **overrides):
    token = {
        "schema_version": 1,
        "client_id": settings.client_id,
        "access_token": "synthetic-access",
        "refresh_token": "synthetic-refresh",
        "authorized_at": NOW - 86400,
        "expires_at": NOW + 3600,
        "scope": "",
        **overrides,
    }
    settings.token_path.parent.mkdir(parents=True, exist_ok=True)
    settings.token_path.write_text(json.dumps(token), encoding="utf-8")
    return token


def response(status=200, **body):
    return Mock(
        status_code=status,
        json=Mock(
            return_value={
                "access_token": "synthetic-new-access",
                "expires_in": 3600,
                "token_type": "Bearer",
                **body,
            }
        ),
    )


def test_unexpired_cache_needs_no_network(settings):
    saved_token(settings)
    session = Mock()
    assert AuthManager(settings, session, lambda: NOW).get_access_token() == "synthetic-access"
    session.post.assert_not_called()


def test_rotated_refresh_token_saved_preserving_original_authorization(settings):
    old = saved_token(settings, expires_at=NOW)
    session = Mock(post=Mock(return_value=response(refresh_token="synthetic-rotated")))
    assert AuthManager(settings, session, lambda: NOW).get_access_token() == "synthetic-new-access"
    cached = json.loads(settings.token_path.read_text())
    assert cached["refresh_token"] == "synthetic-rotated"
    assert cached["authorized_at"] == old["authorized_at"]
    assert cached["expires_at"] == NOW + 3600
    payload = session.post.call_args.kwargs
    assert payload["data"] == {
        "grant_type": "refresh_token",
        "refresh_token": "synthetic-refresh",
        "client_id": settings.client_id,
    }
    assert payload["allow_redirects"] is False
    assert payload["timeout"] == (5, 30)
    if os.name == "posix":
        assert settings.token_path.stat().st_mode & 0o777 == 0o600


def test_refresh_response_without_rotation_preserves_previous_refresh(settings):
    saved_token(settings)
    session = Mock(post=Mock(return_value=response()))
    AuthManager(settings, session, lambda: NOW).get_access_token(force_refresh=True)
    assert json.loads(settings.token_path.read_text())["refresh_token"] == "synthetic-refresh"


def test_missing_cache_has_safe_actionable_error(settings):
    with pytest.raises(AuthError, match="No saved authorization"):
        AuthManager(settings, Mock(), lambda: NOW).get_access_token()


@pytest.mark.parametrize("contents", ["{", "[]", '{"schema_version": 8}'])
def test_invalid_cache_is_safe(settings, contents):
    settings.token_path.parent.mkdir(parents=True)
    settings.token_path.write_text(contents)
    with pytest.raises(AuthError):
        AuthManager(settings, Mock(), lambda: NOW).get_access_token()


def test_cache_cannot_be_used_for_another_client(settings):
    saved_token(settings, client_id="another-synthetic-app")
    session = Mock()
    with pytest.raises(AuthError, match="another app"):
        AuthManager(settings, session, lambda: NOW).get_access_token()
    session.post.assert_not_called()


@pytest.mark.parametrize(
    "field,value",
    [
        ("expires_at", float("nan")),
        ("authorized_at", True),
        ("authorized_at", 10**30),
        ("access_token", None),
        ("refresh_token", ""),
        ("scope", []),
    ],
)
def test_invalid_cache_fields_are_rejected(settings, field, value):
    saved_token(settings, **{field: value})
    with pytest.raises(AuthError):
        AuthManager(settings, Mock(), lambda: NOW).get_access_token()


def test_refresh_lifetime_is_calendar_months_with_end_of_month_clamp():
    start = datetime(2026, 8, 31, 12, tzinfo=timezone.utc)
    expected = datetime(2027, 2, 28, 12, tzinfo=timezone.utc)
    assert refresh_deadline(start.timestamp()) == expected.timestamp()


def test_six_month_old_cache_requires_reauthorization_even_with_valid_access(settings):
    saved_token(settings, authorized_at=datetime(2026, 5, 14, 12, tzinfo=timezone.utc).timestamp())
    session = Mock()
    auth = AuthManager(settings, session, lambda: NOW)
    original = settings.token_path.read_bytes()
    with pytest.raises(AuthError, match="six-month"):
        auth.authorization_generation()
    assert settings.token_path.read_bytes() == original
    with pytest.raises(AuthError, match="six-month"):
        auth.get_access_token()
    assert not settings.token_path.exists()
    session.post.assert_not_called()


def test_invalid_grant_discards_bad_refresh_and_does_not_retry(settings):
    saved_token(settings, expires_at=NOW)
    session = Mock(
        post=Mock(
            return_value=response(
                400, error="invalid_grant", error_description="SECRET-DO-NOT-PRINT"
            )
        )
    )
    with pytest.raises(AuthError, match="expired or was revoked") as caught:
        AuthManager(settings, session, lambda: NOW).get_access_token()
    assert "SECRET" not in str(caught.value)
    session.post.assert_called_once()
    assert not settings.token_path.exists()


@pytest.mark.parametrize("status", [400, 401, 403, 429, 500, 503])
def test_token_endpoint_failures_are_bounded_and_sanitized(settings, status):
    saved_token(settings, expires_at=NOW)
    session = Mock(
        post=Mock(return_value=response(status, error_description="SECRET-DO-NOT-PRINT"))
    )
    with pytest.raises(AuthError) as caught:
        AuthManager(settings, session, lambda: NOW).get_access_token()
    assert "SECRET" not in str(caught.value)
    session.post.assert_called_once()


def test_timeout_preserves_previous_cache_and_does_not_retry(settings):
    previous = saved_token(settings, expires_at=NOW)
    session = Mock(post=Mock(side_effect=requests.Timeout("SECRET-DO-NOT-PRINT")))
    with pytest.raises(AuthError) as caught:
        AuthManager(settings, session, lambda: NOW).get_access_token()
    assert "SECRET" not in str(caught.value)
    assert json.loads(settings.token_path.read_text()) == previous
    session.post.assert_called_once()


def test_cache_write_failure_preserves_existing_token(settings, monkeypatch):
    previous = saved_token(settings)
    monkeypatch.setattr("spotify_chaos.auth.os.replace", Mock(side_effect=OSError("SECRET")))
    manager = AuthManager(settings, Mock(), lambda: NOW)
    with pytest.raises(AuthError, match="securely save"):
        manager._save_token({"access_token": "new"})
    assert json.loads(settings.token_path.read_text()) == previous
    assert not list(settings.token_path.parent.glob(".oauth-*.tmp"))


def test_scope_upgrade_requires_authorization(settings):
    saved_token(settings)
    session = Mock()
    with pytest.raises(AuthError, match="required permissions"):
        AuthManager(settings, session, lambda: NOW, scopes=("user-top-read",)).get_access_token()
    session.post.assert_not_called()


def available_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def drive_browser(monkeypatch, callbacks):
    """Browser stub sends only loopback HTTP; Spotify token exchange stays mocked."""
    threads = []
    observed = {}

    def browser(url, new):
        observed["url"] = url
        query = parse_qs(urlsplit(url).query)
        observed["query"] = query

        def send():
            statuses = []
            for parameters in callbacks(query):
                callback = query["redirect_uri"][0] + "?" + urlencode(parameters)
                statuses.append(requests.get(callback, timeout=3).status_code)
            observed["statuses"] = statuses

        thread = threading.Thread(target=send, daemon=True)
        threads.append(thread)
        thread.start()
        return True

    monkeypatch.setattr("spotify_chaos.auth.webbrowser.open", browser)
    return observed, threads


def test_authorize_pkce_rejects_bad_state_then_accepts_valid_callback(
    settings, monkeypatch, capsys
):
    settings.redirect_uri = f"http://127.0.0.1:{available_port()}/callback"
    session = Mock(post=Mock(return_value=response(refresh_token="synthetic-initial-refresh")))
    observed, threads = drive_browser(
        monkeypatch,
        lambda query: [
            {"state": "wrong-state", "code": "must-not-exchange"},
            {"state": query["state"][0], "code": "synthetic-code"},
        ],
    )
    AuthManager(settings, session, lambda: NOW).authorize(timeout=5)
    for thread in threads:
        thread.join(3)
    assert observed["statuses"] == [400, 200]
    query = observed["query"]
    assert query["code_challenge_method"] == ["S256"]
    assert "scope" not in query
    payload = session.post.call_args.kwargs["data"]
    assert payload["code"] == "synthetic-code"
    verifier = payload["code_verifier"]
    assert 43 <= len(verifier) <= 128
    expected = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    )
    assert query["code_challenge"] == [expected]
    assert json.loads(settings.token_path.read_text())["authorized_at"] == NOW
    output = capsys.readouterr()
    assert "synthetic-code" not in output.out + output.err
    assert "synthetic-initial-refresh" not in output.out + output.err
    session.post.assert_called_once()


def test_authorize_denied_saves_nothing(settings, monkeypatch):
    settings.redirect_uri = f"http://127.0.0.1:{available_port()}/callback"
    session = Mock()
    _, threads = drive_browser(
        monkeypatch,
        lambda query: [
            {"state": query["state"][0], "error": "access_denied"},
        ],
    )
    with pytest.raises(AuthError, match="denied"):
        AuthManager(settings, session, lambda: NOW).authorize(timeout=5)
    for thread in threads:
        thread.join(3)
    session.post.assert_not_called()
    assert not settings.token_path.exists()


def test_timeout_closes_loopback_listener(settings):
    port = available_port()
    settings.redirect_uri = f"http://127.0.0.1:{port}/callback"
    session = Mock()
    with pytest.raises(AuthError, match="timed out"):
        AuthManager(settings, session, lambda: NOW).authorize(open_browser=False, timeout=0.01)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", port))
    session.post.assert_not_called()


def test_duplicate_callback_parameter_never_exchanges_code(settings, monkeypatch):
    settings.redirect_uri = f"http://127.0.0.1:{available_port()}/callback"
    session = Mock()
    _, threads = drive_browser(
        monkeypatch,
        lambda query: [
            [("state", query["state"][0]), ("code", "one"), ("code", "two")],
        ],
    )
    with pytest.raises(AuthError, match="timed out"):
        AuthManager(settings, session, lambda: NOW).authorize(timeout=0.5)
    for thread in threads:
        thread.join(3)
    session.post.assert_not_called()


def test_auth_repr_never_exposes_credentials(settings):
    assert "synthetic" not in repr(AuthManager(settings))
