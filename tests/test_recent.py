"""Recently played observations from synthetic HTTP responses only."""

import json
import os
import sqlite3
import time
from contextlib import closing
from dataclasses import replace
from datetime import date, datetime
from unittest.mock import Mock

import pytest
import requests

from spotify_chaos.auth import AuthError
from spotify_chaos.catalog import SpotifyAPIError
from spotify_chaos.config import Settings
from spotify_chaos.errors import ChaosError
from spotify_chaos.recent import recent_auth, recent_tracks, sync_recent

DAY = date(2026, 3, 8)  # Denver switches to daylight saving time.
PROFILE = {"account_id": "private-account", "id": "legacy-id"}
ENDPOINT = "https://api.spotify.com/v1/me/player/recently-played"


def item(letter="A", when="2026-03-08T18:00:00Z", artist="Z", **overrides):
    return {
        "played_at": when,
        "context": {"uri": "private-playlist"},
        "track": {
            "type": "track",
            "id": letter * 22,
            "uri": f"spotify:track:{letter * 22}",
            "name": "Private title",
            "artists": [{"id": artist * 22, "name": "Synthetic artist"}],
            **overrides,
        },
    }


def response(body, status=200):
    return Mock(status_code=status, json=Mock(return_value=body))


def grant(settings, age=120, scope="user-read-recently-played"):
    token = {
        "schema_version": 1,
        "client_id": settings.client_id,
        "access_token": "private-access",
        "refresh_token": "private-refresh",
        "authorized_at": time.time() - age,
        "expires_at": time.time() + 3600,
        "scope": scope,
    }
    recent_auth(settings).settings.token_path.write_text(json.dumps(token), encoding="utf-8")


@pytest.fixture
def settings(tmp_path):
    s = Settings(client_id="private-app", data_dir=tmp_path, token_path=tmp_path / "token.json")
    s.token_path.write_text("untouched", encoding="utf-8")
    grant(s)
    return s


@pytest.fixture
def get(monkeypatch):
    method = Mock()
    monkeypatch.setattr(requests.Session, "get", method)
    return method


def test_separate_scope_deduplication_during_pagination_and_repeat_sync(settings, get):
    auth = recent_auth(settings)
    assert auth.scopes == ("user-read-recently-played",)
    assert auth.settings.token_path == settings.data_dir / "recent-token.json"
    first = item()
    overlap = item(when="2026-03-08T12:00:00-06:00")
    earlier = item(when="2026-03-08T17:00:00Z")
    page = {"items": [first], "next": "https://example.org/steal"}
    get.side_effect = [
        response(PROFILE),
        response(page),
        response({"items": [overlap, earlier, item("B")]}),
        response(page),
    ]
    summary = sync_recent(settings)
    assert summary == {
        "status": "SYNCED",
        "http_attempts": 3,
        "observations_added": 3,
        "duplicates": 1,
        "skipped": 0,
        "tracks": 2,
    }
    assert "private" not in json.dumps(summary)
    assert [call.args[0] for call in get.call_args_list] == [
        "https://api.spotify.com/v1/me",
        ENDPOINT,
        ENDPOINT,
    ]
    assert all(call.kwargs["allow_redirects"] is False for call in get.call_args_list)
    assert get.call_args_list[1].kwargs["params"] == {"limit": 50}
    assert get.call_args_list[2].kwargs["params"] == {
        "limit": 50,
        "before": int(datetime.fromisoformat(first["played_at"]).timestamp()) * 1000,
    }
    second = sync_recent(settings)
    assert second["http_attempts"] == 1
    assert second["observations_added"] == 0 and second["duplicates"] == 1
    assert get.call_count == 4
    assert settings.token_path.read_text(encoding="utf-8") == "untouched"
    assert not (settings.data_dir / "history.sqlite3").exists()
    db = settings.data_dir / "recent.sqlite3"
    assert b"private" not in db.read_bytes().lower()
    if os.name == "posix":
        assert db.stat().st_mode & 0o077 == 0


def test_denver_cutoff_latest_first_and_no_writes_or_refresh_offline(settings, get):
    get.side_effect = [
        response(PROFILE),
        response(
            {
                "items": [
                    item("A", "2026-03-09T05:59:59.999999Z"),
                    item("B", "2026-03-08T07:00:00Z", artist="Y"),
                    item("A", "2026-03-08T06:59:59.999999Z"),
                    item("C", "2026-03-09T06:00:00Z"),
                ]
            }
        ),
    ]
    sync_recent(settings)
    token = recent_auth(settings).settings.token_path
    token.write_text(json.dumps({**json.loads(token.read_text()), "expires_at": 0}))
    before = {
        path: (path.stat().st_mtime_ns, path.read_bytes()) for path in settings.data_dir.iterdir()
    }
    assert list(recent_tracks(settings, DAY).items()) == [
        ("A" * 22, "Z" * 22),
        ("B" * 22, "Y" * 22),
    ]
    assert recent_tracks(settings, date(2026, 3, 7)) == {"A" * 22: "Z" * 22}
    assert list(recent_tracks(settings, date(2026, 3, 9))) == ["C" * 22, "A" * 22, "B" * 22]
    assert get.call_count == 2
    assert before == {
        path: (path.stat().st_mtime_ns, path.read_bytes()) for path in settings.data_dir.iterdir()
    }


def test_missing_optional_data_is_offline_and_empty(tmp_path, get):
    settings = Settings(data_dir=tmp_path / "absent")
    assert recent_tracks(settings, DAY) == {}
    assert not settings.data_dir.exists()
    get.assert_not_called()


def test_exclusions_all_credits_invalid_items_and_changed_configuration(settings, get):
    allowed = {"id": "A" * 22, "name": "Allowed"}
    featured = {"id": "B" * 22, "name": "Featured"}
    settings = replace(settings, excluded_artist_ids=frozenset({"C" * 22}))
    bad = [
        item(artists=[allowed, {**featured, "name": "  BLUE   October "}]),
        item(artists=[allowed, {**featured, "id": "C" * 22}]),
        item(artists=[allowed, allowed]),
        item(artists=[allowed, {**featured, "id": "wrong"}]),
        item(artists=[]),
        item(type="episode"),
        item(is_local=True),
        item(linked_from={"id": "T" * 22}),
        item(id="not-an-id"),
        item(uri="spotify:track:" + "T" * 22),
        item(when="invalid"),
        item(when="2026-03-07T08:00:00"),
        {"track": None, "played_at": "2026-03-08T00:00:00Z"},
        None,
    ]
    get.side_effect = [
        response(PROFILE),
        response({"items": [*bad, item("V", artists=[allowed, featured])]}),
    ]
    result = sync_recent(settings)
    assert result["skipped"] == len(bad)
    assert result["observations_added"] == 1
    assert recent_tracks(settings, DAY) == {"V" * 22: "A" * 22}
    assert recent_tracks(replace(settings, excluded_artist_ids=frozenset({"B" * 22})), DAY) == {}
    assert (
        recent_tracks(replace(settings, excluded_artist_names=frozenset({"FEATURED"})), DAY) == {}
    )


def test_grant_rotation_reauthorization_and_account_isolation(settings, get):
    get.side_effect = [
        response(PROFILE),
        response({"items": [item()]}),
        response({"items": [item("B")]}),
        response({"account_id": "other-account", "id": "legacy-id"}),
        response({"items": [item("C")]}),
        response(PROFILE),
        response({"items": []}),
    ]
    sync_recent(settings)
    token = recent_auth(settings).settings.token_path
    token.write_text(json.dumps({**json.loads(token.read_text()), "refresh_token": "rotated"}))
    assert sync_recent(settings)["tracks"] == 2
    assert set(recent_tracks(settings, DAY)) == {"A" * 22, "B" * 22}
    assert recent_tracks(replace(settings, client_id="different-app"), DAY) == {}
    grant(settings, age=90)
    assert recent_tracks(settings, DAY) == {}
    assert sync_recent(settings)["tracks"] == 1
    assert recent_tracks(settings, DAY) == {"C" * 22: "Z" * 22}
    grant(settings, age=75)
    assert sync_recent(settings)["tracks"] == 2
    assert set(recent_tracks(settings, DAY)) == {"A" * 22, "B" * 22}
    grant(settings, scope="playlist-modify-public")
    with pytest.raises(AuthError):
        sync_recent(settings)
    assert recent_tracks(settings, DAY) == {}
    token.unlink()
    assert recent_tracks(settings, DAY) == {}
    assert get.call_count == 7


def test_reauthorization_mid_request_cannot_mix_accounts(settings, get):
    def changed(url, **kwargs):
        if url == ENDPOINT:
            grant(settings, age=60)
            return response({"items": [item()]})
        return response(PROFILE)

    get.side_effect = changed
    with pytest.raises(AuthError, match="authorization changed"):
        sync_recent(settings)
    assert not (settings.data_dir / "recent.sqlite3").exists()


def test_nonadvancing_cursor_stops_and_page_budget_is_hard(settings, get):
    def page(hour):
        return response({"items": [item(when=f"2026-03-08T{hour}:00:00Z")], "next": "ignored"})

    get.side_effect = [
        response(PROFILE),
        *(page(hour) for hour in range(17, 13, -1)),
        page(19),
        page(19),
    ]
    assert sync_recent(settings)["http_attempts"] == 5
    assert sync_recent(settings)["http_attempts"] == 2
    assert get.call_count == 7


@pytest.mark.parametrize("status", [403, 429, 503])
def test_failed_page_has_no_partial_write_retry_or_private_output(settings, get, status):
    get.side_effect = [
        response(PROFILE),
        response({"items": [item()], "next": "ignored"}),
        response({"error": {"reason": "QUOTA_EXCEEDED"}, "raw": "private"}, status=status),
    ]
    with pytest.raises(SpotifyAPIError) as error:
        sync_recent(settings)
    assert error.value.status == status
    assert "private" not in str(error.value)
    assert get.call_count == 3
    assert not (settings.data_dir / "recent.sqlite3").exists()


@pytest.mark.parametrize("body", [{"items": None}, {"items": [None] * 51}, {}])
def test_invalid_page_rejected_without_writes(settings, get, body):
    get.side_effect = [response(PROFILE), response(body)]
    with pytest.raises(SpotifyAPIError, match="invalid recently played page"):
        sync_recent(settings)
    assert not (settings.data_dir / "recent.sqlite3").exists()


def test_protect_existing_auth_and_unrelated_database(settings, get):
    for name in ("recent-token.json", "recent.sqlite3"):
        with pytest.raises(AuthError, match="separate"):
            recent_auth(replace(settings, token_path=settings.data_dir / name))
    unrelated = settings.data_dir / "recent.sqlite3"
    with closing(sqlite3.connect(unrelated)) as db:
        db.execute("CREATE TABLE listening_events (ms_played INTEGER)")
    before = unrelated.read_bytes()
    with pytest.raises(ChaosError, match="Unrecognized"):
        sync_recent(settings)
    assert unrelated.read_bytes() == before
    get.assert_not_called()


def test_interrupted_creation_and_automatic_token_refresh(settings, get, monkeypatch):
    sidecar = settings.data_dir / "recent.sqlite3"
    sidecar.touch(mode=0o600)
    assert recent_tracks(settings, DAY) == {}
    post = Mock(
        return_value=response(
            {
                "token_type": "Bearer",
                "access_token": "rotated-access",
                "refresh_token": "rotated-refresh",
                "expires_in": 3600,
            }
        )
    )
    monkeypatch.setattr(requests.Session, "post", post)
    get.side_effect = [
        response(PROFILE),
        response({}, status=401),
        *(
            response({"items": [item(when=f"2026-03-08T{hour}:00:00Z")], "next": "ignored"})
            for hour in range(17, 14, -1)
        ),
    ]
    result = sync_recent(settings)
    assert result["http_attempts"] == 5
    assert result["observations_added"] == 3
    assert get.call_count == 5
    assert post.call_count == 1
    assert recent_tracks(settings, DAY) == {"A" * 22: "Z" * 22}
    assert settings.token_path.read_text(encoding="utf-8") == "untouched"
