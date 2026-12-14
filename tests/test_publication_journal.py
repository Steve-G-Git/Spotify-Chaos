import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict

import pytest

from spotify_chaos.decision_models import ArtistIdentity, TrackIdentity
from spotify_chaos.publication_journal import JournalError, PublicationJournal


@pytest.fixture
def track_identities():
    return (
        TrackIdentity(
            None,
            "Mock track",
            "A" * 22,
            (ArtistIdentity(None, "Mock artist", "B" * 22),),
            catalog_verified=True,
            credits_verified=True,
        ),
    )


def test_concurrent_claim_has_exactly_one_writer(tmp_path):
    path = tmp_path / "data" / "publication.sqlite3"

    def claim(_):
        journal = PublicationJournal(path)
        return journal.claim("one-run", "mock name", "user", "stable-account", ("A" * 22,))

    with ThreadPoolExecutor(max_workers=8) as pool:
        claims = list(pool.map(claim, range(16)))
    original = next(intent for intent, fresh in claims if fresh)
    assert original.stage == "create_requested"
    assert sum(fresh for _, fresh in claims) == 1
    assert all(intent == original for intent, _ in claims)


def test_journal_persists_playlist_id_and_fences_a_stale_transition(tmp_path):
    path = tmp_path / "publication.sqlite3"
    journal = PublicationJournal(path)
    args = ("one-run", "mock name", "user", "stable-account", ("A" * 22,))
    intent, created = journal.claim(*args)
    assert created
    upload = journal.advance(intent, "upload_requested", "P" * 22)
    assert PublicationJournal(path).claim(*args) == (upload, False)
    with pytest.raises(JournalError, match="changed"):
        journal.advance(intent, "upload_requested", "Q" * 22)
    assert PublicationJournal(path).claim(*args) == (upload, False)
    assert PublicationJournal(path).claim(*args[:-1], ("B" * 22,)) == (None, False)


def test_invalid_journal_fails_closed(tmp_path):
    path = tmp_path / "publication.sqlite3"
    path.write_bytes(b"not a database")
    journal = PublicationJournal(path)
    with pytest.raises(JournalError, match="local publication journal"):
        journal.claim("one-run", "mock name", "user", "stable-account", ("A" * 22,))
    assert path.read_bytes() == b"not a database"


def test_public_intent_round_trips_and_rejects_a_hidden_claim(tmp_path, track_identities):
    path = tmp_path / "publication.sqlite3"
    journal = PublicationJournal(path)
    args = ("one-run", "mock name", "user", "stable-account", ("A" * 22,))

    intent, created = journal.claim(*args, track_identities=track_identities, profile_public=True)
    assert created
    with closing(sqlite3.connect(path)) as database:
        (stored_plan,) = database.execute("SELECT plan FROM publication_intents").fetchone()
    fields = json.loads(stored_plan)
    assert len(fields) == 6 and fields[-1] is True
    upload = journal.advance(intent, "upload_requested", "P" * 22)

    reopened = PublicationJournal(path)
    saved = reopened.load(args[0])
    assert saved.intent == upload
    assert saved.ordered_ids == args[-1]
    assert saved.track_identities == track_identities
    assert saved.profile_public is True
    assert reopened.claim(*args, track_identities=track_identities, profile_public=True) == (
        upload,
        False,
    )
    assert reopened.claim(*args, track_identities=track_identities) == (None, False)
    assert reopened.load(args[0]) == saved


@pytest.mark.parametrize("include_identities", [False, True])
def test_hidden_intents_keep_the_legacy_layout(tmp_path, track_identities, include_identities):
    path = tmp_path / "publication.sqlite3"
    journal = PublicationJournal(path)
    args = ("one-run", "mock name", "user", "stable-account", ("A" * 22,))
    identities = track_identities if include_identities else None
    fields = list(args[1:])
    if identities is not None:
        fields.append([asdict(track) for track in identities])
    legacy_plan = json.dumps(fields, separators=(",", ":"))

    intent, created = journal.claim(*args, track_identities=identities)
    assert created
    with closing(sqlite3.connect(path)) as database:
        (stored_plan,) = database.execute("SELECT plan FROM publication_intents").fetchone()
    assert stored_plan == legacy_plan
    saved = journal.load(args[0])
    assert saved.profile_public is False
    assert saved.track_identities == identities
    assert journal.claim(*args, track_identities=identities, profile_public=False) == (
        intent,
        False,
    )
    assert journal.claim(*args, track_identities=track_identities, profile_public=True) == (
        None,
        False,
    )


@pytest.mark.parametrize("profile_public", [False, 1])
def test_journal_rejects_other_values_in_the_public_layout(
    tmp_path, track_identities, profile_public
):
    path = tmp_path / "publication.sqlite3"
    journal = PublicationJournal(path)
    args = ("one-run", "mock name", "user", "stable-account", ("A" * 22,))
    journal.claim(*args, track_identities=track_identities)
    plan = [*args[1:], [asdict(track) for track in track_identities], profile_public]

    with closing(sqlite3.connect(path)) as database, database:
        database.execute("UPDATE publication_intents SET plan = ?", (json.dumps(plan),))
    with pytest.raises(JournalError, match="Cannot read"):
        journal.load(args[0])


def test_journal_requires_a_boolean_and_identities_for_public_claims(tmp_path):
    path = tmp_path / "publication.sqlite3"
    journal = PublicationJournal(path)
    args = ("one-run", "mock name", "user", "stable-account", ("A" * 22,))

    with pytest.raises(JournalError, match="boolean"):
        journal.claim(*args, profile_public=1)
    with pytest.raises(JournalError, match="requires stored track identities"):
        journal.claim(*args, profile_public=True)
    assert not path.exists()
