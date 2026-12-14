from copy import deepcopy
from datetime import date
from unittest.mock import Mock, call

import pytest

from spotify_chaos.config import Settings
from spotify_chaos.cooldowns import CooldownIndex
from spotify_chaos.playlist_plan import PlanError, demo_pool, select_plan
from spotify_chaos.playlist_publication import Reply, TransportFailure, publish_and_verify

PLAYLIST_ID = "P" * 22
PATH = f"/playlists/{PLAYLIST_ID}"
NAME = "Spotify Chaos mock"


@pytest.fixture
def scenario():
    settings = Settings()
    cooldowns = CooldownIndex(
        (), settings, target_date=date(2026, 11, 19), policy=settings.cooldowns
    )
    pool = demo_pool()
    plan = select_plan(pool, cooldowns)
    uris = [f"spotify:track:{track_id}" for track_id in plan]
    metadata = {
        "id": PLAYLIST_ID,
        "snapshot_id": "snapshot-v1",
        "name": NAME,
        "public": False,
        "owner": {"id": "fixture-user"},
    }

    def page(offset):
        return {
            "total": 90,
            "offset": offset,
            "next": "https://example.invalid/ignored" if offset == 0 else None,
            "items": [
                {"item": {"type": "track", "uri": uri}} for uri in uris[offset : offset + 50]
            ],
        }

    replies = [
        Reply(200, {"id": "fixture-user"}),
        Reply(201, {"id": PLAYLIST_ID}),
        Reply(201, {"snapshot_id": "response-is-not-proof"}),
        Reply(200),
        Reply(200, metadata),
        Reply(200, page(0)),
        Reply(200, page(50)),
        Reply(200, deepcopy(metadata)),
        Reply(200, [True]),
    ]
    return plan, pool, cooldowns, uris, replies


def test_mock_publication_verifies_private_owner_exact_order_stable_snapshot_and_save(scenario):
    plan, pool, cooldowns, uris, replies = scenario
    transport = Mock(side_effect=replies)
    result = publish_and_verify(plan, pool, cooldowns, NAME, transport)
    assert (result.status, result.playlist_id, result.verified_tracks) == (
        "VERIFIED",
        PLAYLIST_ID,
        90,
    )
    playlist_uris = {"uris": f"spotify:playlist:{PLAYLIST_ID}"}
    assert transport.call_args_list == [
        call("GET", "/me", None, None),
        call("POST", "/me/playlists", None, {"name": NAME, "public": False}),
        call("POST", f"{PATH}/items", None, {"uris": uris}),
        call("PUT", "/me/library", playlist_uris, None),
        call("GET", PATH, None, None),
        call("GET", f"{PATH}/items", {"limit": 50, "offset": 0}, None),
        call("GET", f"{PATH}/items", {"limit": 50, "offset": 50}, None),
        call("GET", PATH, None, None),
        call("GET", "/me/library/contains", playlist_uris, None),
    ]


@pytest.mark.parametrize(
    ("index", "failed_reply", "status", "stage"),
    [
        (0, Reply(401), "BLOCKED", "account"),
        (1, Reply(403), "BLOCKED", "create"),
        (1, TransportFailure("synthetic timeout"), "UNVERIFIED", "create"),
        (1, Reply(201, {"id": "../me"}), "UNVERIFIED", "create"),
        (2, TransportFailure("synthetic timeout"), "PARTIAL", "upload"),
        (3, Reply(503), "PARTIAL", "save"),
        (4, Reply(403), "UNVERIFIED", "metadata"),
        (5, Reply(429), "UNVERIFIED", "items"),
        (6, Reply(200, {"total": 89}), "UNVERIFIED", "items"),
        (8, Reply(200, [False]), "UNVERIFIED", "library"),
    ],
)
def test_failure_stops_without_replaying_a_write(scenario, index, failed_reply, status, stage):
    plan, pool, cooldowns, _, replies = scenario
    replies[index] = failed_reply
    transport = Mock(side_effect=replies)
    result = publish_and_verify(plan, pool, cooldowns, NAME, transport)
    assert (result.status, result.stage, result.verified_tracks) == (
        status,
        stage,
        90 if stage == "library" else 0,
    )
    assert transport.call_count == index + 1


@pytest.mark.parametrize(
    ("mutation", "stage"),
    [
        ("reorder", "order"),
        ("duplicate", "order"),
        ("local", "items"),
        ("truncated", "items"),
        ("owner", "metadata"),
        ("public", "profile"),
        ("snapshot", "snapshot"),
    ],
)
def test_successful_writes_do_not_mask_mismatches(scenario, mutation, stage):
    plan, pool, cooldowns, _, replies = scenario
    first_items = replies[5].body["items"]
    if mutation == "reorder":
        first_items[0], first_items[1] = first_items[1], first_items[0]
    elif mutation == "duplicate":
        first_items[1] = first_items[0]
    elif mutation == "local":
        first_items[0]["is_local"] = True
    elif mutation == "truncated":
        replies[6].body["items"].pop()
    elif mutation == "owner":
        replies[4].body["owner"]["id"] = "somebody-else"
    elif mutation == "public":
        replies[4].body["public"] = True
        replies[7].body["public"] = True
    else:
        replies[7].body["snapshot_id"] = "snapshot-v2"
    result = publish_and_verify(plan, pool, cooldowns, NAME, Mock(side_effect=replies))
    assert (result.status, result.stage, result.verified_tracks) == (
        "UNVERIFIED",
        stage,
        90 if stage == "profile" else 0,
    )


def test_invalid_plan_stops_before_transport(scenario):
    plan, pool, cooldowns, _, _ = scenario
    transport = Mock()
    with pytest.raises(PlanError):
        publish_and_verify(plan[:-1], pool, cooldowns, NAME, transport)
    transport.assert_not_called()
