from unittest.mock import Mock, call

import pytest
from test_publication_recovery import (
    NAME,
    PATH,
    PLAYLIST_ID,
    PLAYLIST_URI,
    RUN_KEY,
    SpotifyFixture,
)
from test_publication_recovery import plan_inputs as plan_inputs

from spotify_chaos.playlist_publication import Reply, recover_publication
from spotify_chaos.publication_journal import PublicationJournal


@pytest.fixture
def recovery(tmp_path, plan_inputs):
    plan, _, _ = plan_inputs
    spotify = SpotifyFixture()
    journal = PublicationJournal(tmp_path / "publication.sqlite3")
    intent, created = journal.claim(
        RUN_KEY, NAME, spotify.account["id"], spotify.account["account_id"], plan
    )
    assert created and intent is not None
    upload_intent = journal.advance(intent, "upload_requested", PLAYLIST_ID)
    journal.advance(upload_intent, "save_requested", PLAYLIST_ID)
    spotify.playlists.append(
        {
            "id": PLAYLIST_ID,
            "name": NAME,
            "description": intent.description,
            "public": False,
            "owner": {"id": spotify.account["id"]},
            "snapshot_id": "fixture-snapshot",
        }
    )
    spotify.uris = [f"spotify:track:{track_id}" for track_id in plan]
    spotify.saved = True
    return journal, spotify


@pytest.mark.parametrize(
    ("profile_public", "status", "stage"),
    [
        (True, "UNVERIFIED", "profile"),
        (None, "UNVERIFIED", "profile"),
        (False, "VERIFIED", "complete"),
    ],
)
def test_recovery_verifies_exact_contents_and_library_despite_profile_setting(
    recovery, profile_public, status, stage
):
    journal, spotify = recovery
    spotify.playlists[0]["public"] = profile_public

    result = recover_publication(spotify.client, journal, RUN_KEY)

    assert (result.status, result.stage, result.playlist_id, result.verified_tracks) == (
        status,
        stage,
        PLAYLIST_ID,
        90,
    )
    assert result.profile_public is profile_public
    assert result.library_saved is True
    assert spotify.client.call_args_list == [
        call("GET", "/me", None, None),
        call("GET", PATH, None, None),
        call("GET", f"{PATH}/items", {"limit": 50, "offset": 0}, None),
        call("GET", f"{PATH}/items", {"limit": 50, "offset": 50}, None),
        call("GET", PATH, None, None),
        call("GET", "/me/library/contains", {"uris": PLAYLIST_URI}, None),
    ]


@pytest.mark.parametrize(
    ("library_reply", "library_saved"),
    [(Reply(200, [False]), False), (Reply(503), None)],
)
def test_private_profile_does_not_establish_library_membership(
    recovery, library_reply, library_saved
):
    journal, spotify = recovery

    def request(method, path, params, body):
        if (method, path) == ("GET", "/me/library/contains"):
            return library_reply
        return spotify.request(method, path, params, body)

    client = Mock(side_effect=request)
    result = recover_publication(client, journal, RUN_KEY)

    assert (result.status, result.stage) == ("UNVERIFIED", "library")
    assert result.profile_public is False
    assert result.library_saved is library_saved
    assert all(entry.args[0] == "GET" for entry in client.call_args_list)


def test_public_profile_does_not_mask_incorrect_track_order(recovery):
    journal, spotify = recovery
    spotify.playlists[0]["public"] = True
    spotify.uris[0], spotify.uris[1] = spotify.uris[1], spotify.uris[0]

    result = recover_publication(spotify.client, journal, RUN_KEY)

    assert (result.status, result.stage, result.verified_tracks) == ("UNVERIFIED", "order", 0)
    assert all(entry.args[0] == "GET" for entry in spotify.client.call_args_list)
