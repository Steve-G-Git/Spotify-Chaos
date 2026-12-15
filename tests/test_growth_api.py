"""Offline contract for the optional Spotify playback and discovery reads."""

import pytest
from test_catalog import client, response, track

from spotify_chaos.catalog import API_ROOT, CatalogBudgetExhausted, SpotifyAPIError
from spotify_chaos.config import Settings


@pytest.mark.parametrize(
    ("profile", "expected"),
    [
        ({"account_id": "immutable", "id": "legacy"}, "immutable"),
        ({"id": "legacy"}, "legacy"),
    ],
)
def test_playback_account_uses_stable_identity_when_available(profile, expected):
    catalog, session, _, _ = client([response(body=profile)])
    assert catalog.current_user_id() == expected
    request = session.get.call_args
    assert request.args == (API_ROOT + "/me",)
    assert request.kwargs["params"] == {}
    assert request.kwargs["allow_redirects"] is False


@pytest.mark.parametrize("profile", [{}, {"account_id": 123}, {"id": "   "}, {"id": None}])
def test_invalid_playback_account_stops_without_disclosing_profile(profile):
    catalog, _, _, _ = client([response(body=profile | {"display_name": "PRIVATE"})])
    with pytest.raises(SpotifyAPIError) as error:
        catalog.current_user_id()
    assert "PRIVATE" not in str(error.value)


def test_recent_playback_requests_one_page_per_call_with_fixed_url_and_cursor():
    page = {"items": [], "next": "https://example.org/untrusted"}
    catalog, session, _, _ = client([response(body=page), response(body={"items": []})])
    assert catalog.recently_played() == page
    assert catalog.recently_played(before=1780000000123) == {"items": []}
    requests = session.get.call_args_list
    assert [r.kwargs["params"] for r in requests] == [
        {"limit": 50},
        {"limit": 50, "before": 1780000000123},
    ]
    assert all(r.args == (API_ROOT + "/me/player/recently-played",) for r in requests)
    assert all(r.kwargs["allow_redirects"] is False for r in requests)


@pytest.mark.parametrize("before", [0, -1, True, "123"])
def test_invalid_playback_cursor_stops_before_network(before):
    catalog, session, _, _ = client([])
    with pytest.raises(ValueError):
        catalog.recently_played(before=before)
    session.get.assert_not_called()


def test_genre_search_only_keeps_distinct_usable_tracks_from_requested_page():
    settings = Settings(market="US", excluded_artist_ids=frozenset({"X" * 22}))
    items = [
        track("A"),
        track("A"),
        track("B", uri="malformed"),
        track("C", artists=[{"id": "X" * 22, "name": "Excluded by ID"}]),
        track(
            "D",
            artists=[
                {"id": "Y" * 22, "name": "Allowed"},
                {"id": "W" * 22, "name": " BLUE OCTOBER "},
            ],
        ),
        track("E", is_playable=False),
        track("F", is_local=True),
        None,
        track("G", artists=[{"id": "V" * 22, "name": "Another artist"}]),
    ]
    catalog, session, _, _ = client(
        [response(items=items, next_url="https://api.spotify.com/v1/search?offset=1000")],
        settings,
    )
    results = catalog.search_genre("indie rock", offset=990)
    assert [item.id for item in results] == ["A" * 22, "G" * 22]
    assert session.get.call_count == 1
    request = session.get.call_args
    assert request.args == (API_ROOT + "/search",)
    assert request.kwargs["params"] == {
        "q": 'genre:"indie rock"',
        "type": "track",
        "limit": 10,
        "offset": 990,
        "market": "US",
    }


@pytest.mark.parametrize(
    ("genre", "offset"),
    [
        ("", 0),
        ("   ", 0),
        ("UNKNOWN", 0),
        ("x" * 81, 0),
        ('rock" artist:"injected', 0),
        ("rock\nmetal", 0),
        ("folk", -10),
        ("folk", 1),
        ("folk", 1000),
        ("folk", False),
    ],
)
def test_invalid_genre_search_stops_before_network(genre, offset):
    catalog, session, _, _ = client([])
    with pytest.raises(ValueError):
        catalog.search_genre(genre, offset=offset)
    session.get.assert_not_called()


def test_growth_reads_and_retries_consume_one_client_budget():
    catalog, session, _, _ = client(
        [response(body={"id": "test"}), response(body={"items": []}), response(503), response()],
        request_budget=4,
    )
    assert catalog.current_user_id() == "test"
    assert catalog.recently_played() == {"items": []}
    assert catalog.search_genre("folk") == []
    assert session.get.call_args.kwargs["params"] == {
        "q": 'genre:"folk"',
        "type": "track",
        "limit": 10,
        "offset": 0,
    }
    with pytest.raises(CatalogBudgetExhausted):
        catalog.recently_played()
    assert catalog.requests_sent == session.get.call_count == 4


@pytest.mark.parametrize("path", ["/me/playlists", "/me/player", "/me/player/recently-played/"])
def test_new_read_paths_do_not_allow_arbitrary_account_requests(path):
    catalog, session, auth, _ = client([])
    with pytest.raises(ValueError):
        catalog._get(path, {})
    auth.get_access_token.assert_not_called()
    session.get.assert_not_called()
