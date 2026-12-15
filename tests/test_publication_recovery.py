import re
from copy import deepcopy
from dataclasses import replace
from datetime import date
from unittest.mock import Mock, call

import pytest

from spotify_chaos.config import Settings
from spotify_chaos.cooldowns import CooldownIndex
from spotify_chaos.playlist_plan import demo_pool, select_plan, validate_plan
from spotify_chaos.playlist_publication import (
    Reply,
    TransportFailure,
    publish_and_verify,
    recover_publication,
)
from spotify_chaos.publication_journal import PublicationJournal

PLAYLIST_ID = "P" * 22
PATH = f"/playlists/{PLAYLIST_ID}"
PLAYLIST_URI = f"spotify:playlist:{PLAYLIST_ID}"
RUN_KEY = "fixture-2026-11-19"
NAME = "Spotify Chaos fixture"


class SpotifyFixture:
    """Keep remote effects visible across local publication attempts."""

    def __init__(self, name=NAME):
        self.name = name
        self.account = {"id": "fixture-user", "account_id": "fixture-account"}
        self.playlists = []
        self.uris = []
        self.saved = False
        self.lose_create_reply = False
        self.lose_save_reply = False
        self.client = Mock(side_effect=self.request)

    def request(self, method, path, params, body):
        match method, path:
            case "GET", "/me":
                return Reply(200, self.account.copy())
            case "POST", "/me/playlists":
                assert body["name"] == self.name
                assert body["public"] is False
                assert re.fullmatch(r"Spotify Chaos run: [0-9a-f]{32}", body["description"])
                self.playlists.append(
                    {
                        **body,
                        "id": PLAYLIST_ID,
                        "owner": {"id": self.account["id"]},
                        "snapshot_id": "fixture-snapshot",
                    }
                )
                if self.lose_create_reply:
                    raise TransportFailure("create committed, response lost")
                return Reply(201, {"id": PLAYLIST_ID})
            case "PUT", "/me/library":
                assert params == {"uris": PLAYLIST_URI}
                self.saved = True
                if self.lose_save_reply:
                    raise TransportFailure("save committed, response lost")
                return Reply(200)
            case "GET", "/me/playlists":
                limit, offset = params["limit"], params["offset"]
                return Reply(
                    200,
                    {
                        "offset": offset,
                        "limit": limit,
                        "total": len(self.playlists),
                        "items": deepcopy(self.playlists[offset : offset + limit]),
                        "next": (
                            f"https://api.spotify.com/v1/me/playlists?limit={limit}&offset={offset + limit}"
                            if offset + limit < len(self.playlists)
                            else None
                        ),
                    },
                )
            case "GET", "/me/library/contains":
                assert params == {"uris": PLAYLIST_URI}
                return Reply(200, [self.saved])
        if (method, path) == ("POST", f"{PATH}/items"):
            self.uris = body["uris"].copy()
            return Reply(201, {"snapshot_id": "upload-response"})
        if (method, path) == ("GET", PATH):
            return Reply(200, deepcopy(self.playlists[0]))
        if (method, path) == ("GET", f"{PATH}/items"):
            limit, offset = params["limit"], params["offset"]
            return Reply(
                200,
                {
                    "total": len(self.uris),
                    "offset": offset,
                    "next": (
                        f"https://api.spotify.com/v1{PATH}/items?limit={limit}&offset={offset + limit}"
                        if offset + limit < len(self.uris)
                        else None
                    ),
                    "items": [
                        {"item": {"type": "track", "uri": uri}}
                        for uri in self.uris[offset : offset + limit]
                    ],
                },
            )
        raise AssertionError(f"Unexpected transport call: {method} {path}")


@pytest.fixture
def plan_inputs():
    settings = Settings()
    cooldowns = CooldownIndex(
        (), settings, target_date=date(2026, 11, 19), policy=settings.cooldowns
    )
    pool = demo_pool()
    return select_plan(pool, cooldowns), pool, cooldowns


def test_committed_create_with_lost_response_is_reconciled_without_replay(tmp_path, plan_inputs):
    db = tmp_path / "private" / "publication.sqlite3"
    spotify = SpotifyFixture()
    spotify.lose_create_reply = True

    first = publish_and_verify(
        *plan_inputs, NAME, spotify.client, journal=PublicationJournal(db), run_key=RUN_KEY
    )
    assert (first.status, first.stage) == ("UNVERIFIED", "create")
    assert len(spotify.playlists) == 1
    assert spotify.client.call_count == 2
    spotify.client.reset_mock()

    recovered = publish_and_verify(
        *plan_inputs, NAME, spotify.client, journal=PublicationJournal(db), run_key=RUN_KEY
    )

    assert (recovered.status, recovered.stage, recovered.playlist_id) == (
        "UNVERIFIED",
        "items",
        PLAYLIST_ID,
    )
    assert spotify.client.call_args_list[0] == call("GET", "/me", None, None)
    assert spotify.client.call_args_list[1].args[:2] == ("GET", "/me/playlists")
    assert call("GET", PATH, None, None) in spotify.client.call_args_list
    assert all(entry.args[0] == "GET" for entry in spotify.client.call_args_list)


def test_committed_save_with_lost_response_recovers_by_full_readback(tmp_path, plan_inputs):
    db = tmp_path / "publication.sqlite3"
    spotify = SpotifyFixture()
    spotify.lose_save_reply = True

    first = publish_and_verify(
        *plan_inputs, NAME, spotify.client, journal=PublicationJournal(db), run_key=RUN_KEY
    )
    assert (first.status, first.stage, first.playlist_id) == ("PARTIAL", "save", PLAYLIST_ID)
    assert spotify.saved
    assert spotify.client.call_count == 4
    spotify.client.reset_mock()

    for _ in range(2):
        recovered = publish_and_verify(
            *plan_inputs, NAME, spotify.client, journal=PublicationJournal(db), run_key=RUN_KEY
        )

        assert (
            recovered.status,
            recovered.stage,
            recovered.playlist_id,
            recovered.verified_tracks,
        ) == (
            "VERIFIED",
            "complete",
            PLAYLIST_ID,
            90,
        )
        assert spotify.client.call_args_list == [
            call("GET", "/me", None, None),
            call("GET", PATH, None, None),
            call("GET", f"{PATH}/items", {"limit": 50, "offset": 0}, None),
            call("GET", f"{PATH}/items", {"limit": 50, "offset": 50}, None),
            call("GET", PATH, None, None),
            call("GET", "/me/library/contains", {"uris": PLAYLIST_URI}, None),
        ]
        spotify.client.reset_mock()


@pytest.mark.parametrize("mismatch", ["name", "order", "account"])
def test_existing_intent_rejects_mismatch_before_any_playlist_request(
    tmp_path, plan_inputs, mismatch
):
    db = tmp_path / "publication.sqlite3"
    spotify = SpotifyFixture()
    plan, pool, cooldowns = plan_inputs
    first = publish_and_verify(
        *plan_inputs, NAME, spotify.client, journal=PublicationJournal(db), run_key=RUN_KEY
    )
    assert first.status == "VERIFIED"
    spotify.client.reset_mock()

    name = NAME
    if mismatch == "name":
        name = "Different name"
    elif mismatch == "order":
        plan = tuple(reversed(plan))
        validate_plan(plan, pool, cooldowns)
    else:
        # An unchanged profile ID cannot stand in for the immutable account ID.
        spotify.account["account_id"] = "different-account"

    result = publish_and_verify(
        plan, pool, cooldowns, name, spotify.client, journal=PublicationJournal(db), run_key=RUN_KEY
    )

    assert (result.status, result.stage) == ("BLOCKED", "intent")
    assert spotify.client.call_args_list == [call("GET", "/me", None, None)]


@pytest.mark.parametrize("matches", ["none", "duplicate"])
def test_unknown_create_id_requires_unique_owned_marker_across_pages(
    tmp_path, plan_inputs, matches
):
    db = tmp_path / "publication.sqlite3"
    spotify = SpotifyFixture()
    spotify.lose_create_reply = True
    first = publish_and_verify(
        *plan_inputs, NAME, spotify.client, journal=PublicationJournal(db), run_key=RUN_KEY
    )
    assert (first.status, first.stage) == ("UNVERIFIED", "create")
    original = deepcopy(spotify.playlists[0])
    if matches == "none":
        # This matches every field except ownership.
        spotify.playlists[0]["owner"]["id"] = "another-user"
    else:
        spotify.playlists.extend(
            {**original, "id": f"D{index:021}", "description": "decoy"} for index in range(101)
        )
        spotify.playlists.append({**original, "id": "Q" * 22})
    spotify.client.reset_mock()

    result = publish_and_verify(
        *plan_inputs, NAME, spotify.client, journal=PublicationJournal(db), run_key=RUN_KEY
    )

    assert (result.status, result.stage, result.playlist_id) == ("UNVERIFIED", "recovery", None)
    calls = [entry.args[:2] for entry in spotify.client.call_args_list]
    assert calls[0] == ("GET", "/me")
    assert calls[1:] == [("GET", "/me/playlists")] * (len(calls) - 1)
    assert len(calls) >= (3 if matches == "duplicate" else 2)


def test_intent_is_durable_before_create_and_second_caller_cannot_write(tmp_path, plan_inputs):
    db = tmp_path / "publication.sqlite3"
    spotify = SpotifyFixture()
    concurrent_calls = []

    def transport(method, path, params, body):
        if (method, path) == ("POST", "/me/playlists"):
            # Re-enter using a fresh journal connection before the first create commits.
            concurrent = Mock(side_effect=spotify.request)
            result = publish_and_verify(
                *plan_inputs, NAME, concurrent, journal=PublicationJournal(db), run_key=RUN_KEY
            )
            assert (result.status, result.stage) == ("UNVERIFIED", "recovery")
            concurrent_calls.extend(concurrent.call_args_list)
        return spotify.client(method, path, params, body)

    result = publish_and_verify(
        *plan_inputs, NAME, transport, journal=PublicationJournal(db), run_key=RUN_KEY
    )

    assert result.status == "VERIFIED"
    assert concurrent_calls
    assert all(entry.args[0] == "GET" for entry in concurrent_calls)
    assert len(spotify.playlists) == 1


def test_process_interruption_after_remote_create_preserves_intent(tmp_path, plan_inputs):
    db = tmp_path / "publication.sqlite3"
    spotify = SpotifyFixture()

    class Interrupted(BaseException):
        """Exit without returning a transport result or running recovery code."""

    def terminate_after_create(method, path, params, body):
        reply = spotify.client(method, path, params, body)
        if (method, path) == ("POST", "/me/playlists"):
            raise Interrupted
        return reply

    with pytest.raises(Interrupted):
        publish_and_verify(
            *plan_inputs,
            NAME,
            terminate_after_create,
            journal=PublicationJournal(db),
            run_key=RUN_KEY,
        )
    assert len(spotify.playlists) == 1
    assert spotify.client.call_count == 2
    spotify.client.reset_mock()

    recovered = publish_and_verify(
        *plan_inputs, NAME, spotify.client, journal=PublicationJournal(db), run_key=RUN_KEY
    )

    assert (recovered.status, recovered.stage, recovered.playlist_id) == (
        "UNVERIFIED",
        "items",
        PLAYLIST_ID,
    )
    assert spotify.client.call_args_list[1].args[:2] == ("GET", "/me/playlists")
    assert all(entry.args[0] == "GET" for entry in spotify.client.call_args_list)
    assert len(spotify.playlists) == 1


def test_recovery_uses_committed_plan_after_cache_and_history_are_unavailable(
    tmp_path, plan_inputs
):
    db = tmp_path / "publication.sqlite3"
    spotify = SpotifyFixture()
    spotify.lose_save_reply = True
    first = publish_and_verify(
        *plan_inputs, NAME, spotify.client, journal=PublicationJournal(db), run_key=RUN_KEY
    )
    assert first.status == "PARTIAL"
    before = db.read_bytes()
    spotify.client.reset_mock()
    recovered = recover_publication(spotify.client, PublicationJournal(db), RUN_KEY)
    assert (recovered.status, recovered.verified_tracks) == ("VERIFIED", 90)
    assert len(spotify.client.call_args_list) == 6
    assert all(entry.args[0] == "GET" for entry in spotify.client.call_args_list)
    assert db.read_bytes() == before

    spotify.account["account_id"] = "wrong-account"
    spotify.client.reset_mock()
    result = recover_publication(spotify.client, PublicationJournal(db), RUN_KEY)
    assert (result.status, result.stage) == ("BLOCKED", "account")
    assert spotify.client.call_args_list == [call("GET", "/me", None, None)]


def test_recovery_with_no_intent_never_opens_transport(tmp_path):
    path = tmp_path / "missing.sqlite3"
    client = Mock()
    result = recover_publication(client, PublicationJournal(path), RUN_KEY)
    assert (result.status, result.stage) == ("BLOCKED", "intent")
    client.assert_not_called()
    assert not path.exists()


@pytest.mark.parametrize("size", [91, 100])
def test_publication_and_recovery_check_exact_length_and_order_past_90(tmp_path, plan_inputs, size):
    base, pool, cooldowns = plan_inputs
    extras = [item for item in pool if item.identity.spotify_track_id not in base]
    extras = [
        replace(item, genre=("jazz", "folk")[index % 2])
        for index, item in enumerate(extras[: size - len(base)])
    ]
    pool = (*[item for item in pool if item.identity.spotify_track_id in base], *extras)
    plan = (*base, *(item.identity.spotify_track_id for item in extras))
    spotify = SpotifyFixture()
    journal = PublicationJournal(tmp_path / "publication.sqlite3")
    first = publish_and_verify(
        plan, pool, cooldowns, NAME, spotify.client, journal=journal, run_key=RUN_KEY
    )
    assert (first.status, first.verified_tracks) == ("VERIFIED", size)
    assert spotify.uris == [f"spotify:track:{track_id}" for track_id in plan]
    assert journal.load(RUN_KEY).ordered_ids == plan

    spotify.client.reset_mock()
    assert recover_publication(spotify.client, journal, RUN_KEY) == first
    spotify.uris[-1], spotify.uris[-2] = spotify.uris[-2], spotify.uris[-1]
    reordered = recover_publication(spotify.client, journal, RUN_KEY)
    assert (reordered.status, reordered.stage) == ("UNVERIFIED", "order")
    spotify.uris.pop()
    truncated = recover_publication(spotify.client, journal, RUN_KEY)
    assert (truncated.status, truncated.stage) == ("UNVERIFIED", "items")
    assert all(entry.args[0] == "GET" for entry in spotify.client.call_args_list)


@pytest.mark.parametrize(("size", "duplicate"), [(89, False), (101, False), (91, True)])
def test_recovery_rejects_invalid_saved_size_or_repeated_id(tmp_path, size, duplicate):
    plan = [f"T{index:021}" for index in range(size)]
    if duplicate:
        plan[-1] = plan[0]
    journal = PublicationJournal(tmp_path / "publication.sqlite3")
    journal.claim(RUN_KEY, NAME, "owner", "account", tuple(plan))
    client = Mock()
    result = recover_publication(client, journal, RUN_KEY)
    assert (result.status, result.stage) == ("BLOCKED", "intent")
    client.assert_not_called()
