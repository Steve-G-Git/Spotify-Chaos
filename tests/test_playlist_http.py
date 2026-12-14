import json
from datetime import date
from unittest.mock import Mock

import pytest
import requests

from spotify_chaos.config import Settings
from spotify_chaos.cooldowns import CooldownIndex
from spotify_chaos.playlist_http import PlaylistHTTP, publish_spotify_plan
from spotify_chaos.playlist_plan import demo_pool, select_plan
from spotify_chaos.playlist_publication import Reply, TransportFailure
from spotify_chaos.publication_journal import PublicationJournal

ROOT = "https://api.spotify.com/v1"
PLAYLIST_ID = "P" * 22
PATH = f"/playlists/{PLAYLIST_ID}"
PLAYLIST_URI = f"spotify:playlist:{PLAYLIST_ID}"


def http_response(status, content=b"", *, headers=None):
    response = requests.Response()
    response.status_code = status
    response._content = content
    response.headers.update(headers or {})
    return response


@pytest.fixture
def http():
    auth = Mock()
    auth.get_access_token.return_value = "fixture-access-token"
    session = Mock()
    return auth, session, PlaylistHTTP(auth, session=session)


@pytest.mark.parametrize(
    ("method", "path", "params", "body"),
    [
        ("GET", "/me", None, None),
        ("GET", "/me/playlists", {"limit": 50, "offset": 50}, None),
        ("GET", "/me/library/contains", {"uris": PLAYLIST_URI}, None),
        ("GET", PATH, None, None),
        ("GET", f"{PATH}/items", {"limit": 50, "offset": 0}, None),
        ("POST", "/me/playlists", None, {"name": "Fixture", "public": False}),
        ("POST", f"{PATH}/items", None, {"uris": [f"spotify:track:{'T' * 22}"]}),
        ("PUT", "/me/library", {"uris": PLAYLIST_URI}, None),
        ("PUT", PATH, None, {"public": False}),
    ],
)
def test_exact_allowed_requests_use_fixed_host_and_send_credentials_once(
    http, method, path, params, body
):
    auth, session, transport = http
    session.request.return_value = http_response(200, b'{"fixture": true}')

    assert transport(method, path, params, body) == Reply(200, {"fixture": True})

    auth.get_access_token.assert_called_once_with()
    session.request.assert_called_once_with(
        method,
        ROOT + path,
        params=params,
        json=body,
        headers={"Authorization": "Bearer fixture-access-token"},
        timeout=(5, 20),
        allow_redirects=False,
    )


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "https://example.invalid/v1/me"),
        ("GET", "//example.invalid/v1/me"),
        ("GET", "/me?offset=50"),
        ("GET", "/me#fragment"),
        ("GET", "/me/playlists/"),
        ("GET", f"{PATH}/items?offset=50"),
        ("GET", f"{PATH}/items/"),
        ("GET", f"{PATH}/tracks"),
        ("GET", f"/playlists/{'P' * 21}"),
        ("GET", f"/playlists/{'P' * 21}_"),
        ("GET", "/playlists/%2e%2e/items"),
        ("GET", "/playlists/../../me"),
        ("POST", PATH),
        ("PUT", f"{PATH}/items"),
        ("DELETE", "/me/library"),
        ("PATCH", "/me"),
    ],
)
def test_other_routes_are_rejected_before_authentication_or_http(http, method, path):
    auth, session, transport = http

    with pytest.raises(ValueError):
        transport(method, path, None, None)

    auth.get_access_token.assert_not_called()
    session.request.assert_not_called()


def test_public_transport_enforces_the_chosen_profile_setting(http):
    auth, session, hidden_transport = http
    public_transport = PlaylistHTTP(auth, session=session, profile_public=True)
    for method, path in (("POST", "/me/playlists"), ("PUT", PATH)):
        with pytest.raises(ValueError):
            hidden_transport(method, path, None, {"public": True})
        with pytest.raises(ValueError):
            public_transport(method, path, None, {"public": False})
    auth.get_access_token.assert_not_called()
    session.request.assert_not_called()

    session.request.return_value = http_response(200)
    assert public_transport("POST", "/me/playlists", None, {"name": "Fixture", "public": True}) == (
        Reply(200)
    )
    assert public_transport("PUT", PATH, None, {"public": True}) == Reply(200)
    auth.get_access_token.assert_called_once_with()


@pytest.mark.parametrize("body", [{"public": True}, {"public": 0}, {"public": False, "name": "x"}])
def test_profile_mutation_only_accepts_public_false(http, body):
    auth, session, transport = http
    with pytest.raises(ValueError):
        transport("PUT", PATH, None, body)
    auth.get_access_token.assert_not_called()
    session.request.assert_not_called()


@pytest.mark.parametrize(
    ("status", "content", "headers", "expected_body"),
    [
        (204, b"", {}, None),
        (401, b'{"error":"unauthorized"}', {}, {"error": "unauthorized"}),
        (502, b"<html>temporary failure</html>", {}, None),
        (429, b'{"retry":"later"}', {"Retry-After": "1"}, {"retry": "later"}),
        (302, b"", {"Location": "https://example.invalid/capture"}, None),
    ],
)
def test_status_is_preserved_without_retrying_or_following_redirects(
    http, status, content, headers, expected_body
):
    auth, session, transport = http
    session.request.return_value = http_response(status, content, headers=headers)

    reply = transport("POST", "/me/playlists", None, {"name": "Fixture", "public": False})

    assert reply == Reply(status, expected_body)
    assert session.request.call_count == auth.get_access_token.call_count == 1
    assert session.request.call_args.kwargs["allow_redirects"] is False


@pytest.mark.parametrize("failure", [requests.Timeout, requests.ConnectionError])
def test_transport_failure_does_not_retry_or_expose_exception_details(http, failure):
    auth, session, transport = http
    session.request.side_effect = failure("private request details, fixture-access-token")

    with pytest.raises(TransportFailure) as error:
        transport("POST", "/me/playlists", None, {"name": "Fixture", "public": False})

    assert str(error.value)
    assert "private request details" not in str(error.value)
    assert "fixture-access-token" not in str(error.value)
    assert session.request.call_count == auth.get_access_token.call_count == 1


def test_journalled_publish_and_readback_use_the_http_adapter(http, tmp_path):
    auth, session, _ = http
    settings = Settings()
    cooldowns = CooldownIndex(
        (), settings, target_date=date(2026, 11, 19), policy=settings.cooldowns
    )
    pool = demo_pool()
    plan = select_plan(pool, cooldowns)
    expected_uris = [f"spotify:track:{track_id}" for track_id in plan]
    metadata = {
        "id": PLAYLIST_ID,
        "owner": {"id": "fixture-user"},
        "snapshot_id": "fixture-snapshot",
    }

    def receive(method, url, *, params, json, **kwargs):
        assert url.startswith(ROOT + "/")
        path = url.removeprefix(ROOT)
        if (method, path) == ("POST", "/me/playlists"):
            metadata.update(json)
            return reply(201, {"id": PLAYLIST_ID})
        if (method, path) == ("POST", f"{PATH}/items"):
            assert json == {"uris": expected_uris}
            return reply(201, {"snapshot_id": "upload-reply"})
        if (method, path) == ("PUT", "/me/library"):
            assert params == {"uris": PLAYLIST_URI}
            return http_response(204)
        if (method, path) == ("GET", "/me"):
            return reply(200, {"id": "fixture-user", "account_id": "fixture-account"})
        if (method, path) == ("GET", PATH):
            return reply(200, metadata)
        if (method, path) == ("GET", f"{PATH}/items"):
            offset = params["offset"]
            assert params["limit"] == 50
            payload = {
                "total": 90,
                "offset": offset,
                "next": f"{ROOT}{PATH}/items?offset=50" if offset == 0 else None,
                "items": [
                    {"item": {"uri": uri, "type": "track"}}
                    for uri in expected_uris[offset : offset + 50]
                ],
            }
            return reply(200, payload)
        assert (method, path, params) == (
            "GET",
            "/me/library/contains",
            {"uris": PLAYLIST_URI},
        )
        return reply(200, [True])

    def reply(status, body):
        return http_response(status, json.dumps(body).encode("utf-8"))

    session.request.side_effect = receive
    journal_path = tmp_path / "publication.sqlite3"
    for expected_methods in (
        "GET POST GET POST PUT GET GET GET GET GET",
        "GET GET GET GET GET GET",
    ):
        publication = publish_spotify_plan(
            plan,
            pool,
            cooldowns,
            "Fixture",
            auth=auth,
            journal=PublicationJournal(journal_path),
            run_key="fixture-2026-11-19",
            session=session,
        )
        assert (
            publication.status,
            publication.stage,
            publication.playlist_id,
            publication.verified_tracks,
        ) == ("VERIFIED", "complete", PLAYLIST_ID, 90)
        assert [request.args[0] for request in session.request.call_args_list] == (
            expected_methods.split()
        )
        auth.get_access_token.assert_called_once_with()
        auth.get_access_token.reset_mock()
        session.request.reset_mock()


@pytest.mark.parametrize("public", [True, None])
def test_http_publication_preserves_created_id_and_stops_before_track_upload(
    http, tmp_path, public
):
    auth, session, _ = http
    settings = Settings()
    cooldowns = CooldownIndex(
        (), settings, target_date=date(2026, 11, 19), policy=settings.cooldowns
    )
    pool = demo_pool()
    plan = select_plan(pool, cooldowns)
    journal = PublicationJournal(tmp_path / "publication.sqlite3")

    def receive(method, url, *, json, **kwargs):
        if url == ROOT + "/me":
            return http_response(200, b'{"id":"owner","account_id":"account"}')
        if url == ROOT + "/me/playlists":
            persisted = journal.load("test")
            assert persisted.intent.stage == "create_requested"
            assert json["public"] is False
            return http_response(201, ('{"id": "' + PLAYLIST_ID + '"}').encode())
        if method == "GET" and url == ROOT + PATH:
            saved = journal.load("test")
            assert saved.intent.playlist_id == PLAYLIST_ID
            return http_response(200, metadata_body(saved))
        raise AssertionError("Unexpected upload or save")

    def metadata_body(saved):
        return json.dumps(
            {
                "id": PLAYLIST_ID,
                "owner": {"id": "owner"},
                "name": "Fixture",
                "description": saved.intent.description,
                "snapshot_id": "fixture-snapshot",
                "public": public,
            }
        ).encode()

    session.request.side_effect = receive
    result = publish_spotify_plan(
        plan,
        pool,
        cooldowns,
        "Fixture",
        auth=auth,
        journal=journal,
        run_key="test",
        session=session,
    )
    assert (result.status, result.stage, result.profile_public) == ("UNVERIFIED", "profile", public)
    assert journal.load("test").intent.stage == "created"
    assert [call.args[0] for call in session.request.call_args_list] == ["GET", "POST", "GET"]
