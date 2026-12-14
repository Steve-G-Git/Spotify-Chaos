"""Synthetic response fixtures exercise the adapter without contacting Spotify."""

from unittest.mock import Mock

import pytest
import requests

from spotify_chaos.catalog import CatalogClient, SpotifyAPIError
from spotify_chaos.config import Settings


def track(letter="A", artists=None, **changes):
    value = {
        "id": letter * 22,
        "uri": "spotify:track:" + letter * 22,
        "name": "Synthetic fixture, not a real Spotify track",
        "type": "track",
        "artists": artists or [{"id": "Z" * 22, "name": "Fixture artist"}],
    }
    value.update(changes)
    return value


def response(status=200, items=None, next_url=None, headers=None, body=None):
    return Mock(
        status_code=status,
        headers=headers or {},
        json=Mock(
            return_value=(
                body if body is not None else {"tracks": {"items": items or [], "next": next_url}}
            )
        ),
    )


def client(responses, settings=None, **kwargs):
    session = Mock()
    session.get.side_effect = responses
    auth = Mock()
    auth.get_access_token.return_value = "fixture-access-token"
    sleep = Mock()
    obj = CatalogClient(
        settings or Settings(), auth, session=session, sleep=sleep, jitter=lambda: 0, **kwargs
    )
    return obj, session, auth, sleep


def test_search_paginates_at_current_ten_result_maximum():
    first = [track(chr(65 + i)) for i in range(10)]
    c, session, _, _ = client(
        [
            response(items=first, next_url="https://api.spotify.com/v1/search?offset=10"),
            response(items=[track("K"), track("L")]),
        ]
    )
    actual = c.search_tracks("test", limit=12)
    assert [t.id for t in actual] == [chr(65 + i) * 22 for i in range(12)]
    assert [x.kwargs["params"]["limit"] for x in session.get.call_args_list] == [10, 2]
    assert [x.kwargs["params"]["offset"] for x in session.get.call_args_list] == [0, 10]
    assert all(x.kwargs["allow_redirects"] is False for x in session.get.call_args_list)


def test_excluded_featured_artist_is_filtered_even_with_other_primary():
    c, _, _, _ = client(
        [
            response(
                items=[
                    track(
                        artists=[
                            {"id": "X" * 22, "name": "Allowed fixture"},
                            {"id": "Y" * 22, "name": "  BLUE October "},
                        ]
                    )
                ]
            )
        ]
    )
    assert c.search_tracks("test") == []


def test_id_exclusion_and_invalid_catalog_entries():
    c, _, _, _ = client(
        [
            response(
                items=[
                    track("A"),
                    track("B", is_playable=False),
                    track("C", uri="invented"),
                    track("D", artists=[{"id": "W" * 22, "name": "Allowed fixture"}]),
                    track("E", artists=[{"id": "V" * 22, "name": "Allowed fixture"}]),
                    track("E", artists=[{"id": "V" * 22, "name": "Allowed fixture"}]),
                    None,
                    track("F", is_local=True),
                    track("G", restrictions={"reason": "market"}),
                ]
            )
        ],
        Settings(excluded_artist_ids=frozenset({"Z" * 22, "W" * 22})),
    )
    assert [t.id for t in c.search_tracks("test")] == ["E" * 22]


def test_rate_limit_respects_retry_after():
    c, session, _, sleep = client(
        [response(429, headers={"Retry-After": "8"}), response(items=[track()])]
    )
    assert len(c.search_tracks("test")) == 1
    sleep.assert_called_once_with(8)
    assert session.get.call_count == 2


def test_long_rate_limit_stops_without_early_retry():
    c, session, _, sleep = client([response(429, headers={"Retry-After": "600"})])
    with pytest.raises(SpotifyAPIError, match="longer wait"):
        c.search_tracks("test")
    assert session.get.call_count == 1
    sleep.assert_not_called()


def test_shared_quota_exhaustion_is_not_retried():
    c, session, _, sleep = client([response(429, body={"error": {"reason": "QUOTA_EXCEEDED"}})])
    with pytest.raises(SpotifyAPIError, match="quota") as error:
        c.search_tracks("test")
    assert error.value.blocked
    assert session.get.call_count == 1
    sleep.assert_not_called()


@pytest.mark.parametrize("status", [400, 403, 404])
def test_permanent_failures_are_not_retried(status):
    c, session, _, sleep = client([response(status)])
    with pytest.raises(SpotifyAPIError) as error:
        c.search_tracks("test")
    assert error.value.status == status
    assert session.get.call_count == 1
    sleep.assert_not_called()


def test_unauthorized_refreshes_once_then_stops():
    c, session, auth, _ = client([response(401), response(401)])
    with pytest.raises(SpotifyAPIError) as error:
        c.search_tracks("test")
    assert error.value.status == 401
    assert session.get.call_count == 2
    assert (
        sum(
            call.kwargs.get("force_refresh", False) for call in auth.get_access_token.call_args_list
        )
        == 1
    )


def test_transient_failures_have_bounded_exponential_backoff():
    c, session, _, sleep = client(
        [requests.Timeout("secret"), response(503), response(503), response(503)]
    )
    with pytest.raises(SpotifyAPIError, match="budget"):
        c.search_tracks("test")
    assert session.get.call_count == 4
    assert [call.args[0] for call in sleep.call_args_list] == [1, 2, 4]


def test_hostile_pagination_cannot_receive_access_token():
    c, session, _, _ = client([response(items=[track()], next_url="https://example.org/steal")])
    with pytest.raises(SpotifyAPIError, match="untrusted"):
        c.search_tracks("test", limit=2)
    assert session.get.call_count == 1


def test_response_and_error_body_are_not_dumped():
    c, _, _, _ = client([response(403, body={"secret": "PRIVATE-TOKEN"})])
    with pytest.raises(SpotifyAPIError) as error:
        c.search_tracks("test")
    assert "PRIVATE" not in str(error.value)


@pytest.mark.parametrize("query,limit", [("", 5), ("x", 0), ("x", 101)])
def test_invalid_query_is_rejected_before_network(query, limit):
    c, session, _, _ = client([])
    with pytest.raises(ValueError):
        c.search_tracks(query, limit=limit)
    session.get.assert_not_called()


def test_json_or_shape_errors_fail_clearly():
    invalid_json = response()
    invalid_json.json.side_effect = ValueError("response contains private data")
    for value in [invalid_json, response(body={"tracks": None}), response(body=[1])]:
        c, _, _, _ = client([value])
        with pytest.raises(SpotifyAPIError):
            c.search_tracks("test")
