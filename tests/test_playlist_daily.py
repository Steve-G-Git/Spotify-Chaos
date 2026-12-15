from dataclasses import replace
from datetime import date, timedelta

import pytest
from test_publication_recovery import PATH, PLAYLIST_ID, SpotifyFixture

from spotify_chaos.clock import playlist_name
from spotify_chaos.config import Settings
from spotify_chaos.cooldowns import CooldownIndex
from spotify_chaos.decision_models import ArtistIdentity
from spotify_chaos.history import HistoryStore
from spotify_chaos.history_models import HistoryError
from spotify_chaos.playlist_daily import daily_run_key, publish_daily_plan
from spotify_chaos.playlist_plan import PlanError, demo_pool, select_plan
from spotify_chaos.playlist_publication import Reply, TransportFailure, publish_and_verify
from spotify_chaos.publication_journal import PublicationJournal

TARGET = date(2026, 11, 19)


@pytest.fixture
def profile_blocked_daily_playlist(tmp_path):
    spotify = SpotifyFixture(playlist_name(TARGET))
    journal = PublicationJournal(tmp_path / "daily.sqlite3")
    history_path = tmp_path / "history.sqlite3"
    profile_update_allowed = False

    def transport(method, path, params, body):
        if (method, path) == ("PUT", PATH):
            assert params is None
            assert body == {"public": False}
            if profile_update_allowed:
                spotify.playlists[0]["public"] = False
                spotify.playlists[0]["snapshot_id"] = "visibility-update"
            return Reply(200)
        if (method, path) == ("POST", f"{PATH}/items"):
            assert journal.load(daily_run_key(TARGET)).intent.stage == "upload_requested"
        reply = spotify.request(method, path, params, body)
        if (method, path) == ("POST", "/me/playlists"):
            spotify.playlists[0]["public"] = True
        return reply

    spotify.client.side_effect = transport
    with HistoryStore(history_path, Settings()) as store:
        store.initialize(allow_migration=False)
        result = publish_daily_plan(TARGET, demo_pool(), store, journal, spotify.client)
        assert (result.status, result.stage, result.verified_tracks) == ("UNVERIFIED", "profile", 0)
        assert not store.has_playlist_run(TARGET)

    intent = journal.load(daily_run_key(TARGET)).intent
    assert (intent.stage, intent.playlist_id) == ("created", PLAYLIST_ID)
    assert not spotify.uris
    spotify.client.reset_mock()
    profile_update_allowed = True
    return spotify, journal, history_path


def test_daily_mock_publishes_once_and_next_day_respects_recorded_cooldowns(tmp_path):
    spotify = SpotifyFixture(playlist_name(TARGET))
    journal = PublicationJournal(tmp_path / "daily.sqlite3")
    pool = demo_pool()
    settings = Settings()
    path = tmp_path / "history.sqlite3"

    with HistoryStore(path, settings) as store:
        store.initialize(allow_migration=False)
        result = publish_daily_plan(TARGET, pool, store, journal, spotify.client)
        assert (result.status, result.verified_tracks) == ("VERIFIED", 90)
        assert journal.load(daily_run_key(TARGET)).intent.playlist_id == PLAYLIST_ID
        appearances = list(store.iter_chaos_appearances())
        assert len(appearances) == 90
        assert all(
            item.playlist_date == TARGET and item.run_status == "verified" for item in appearances
        )
        assert all(item.track.credits_verified for item in appearances)
        assert [
            f"spotify:track:{item.track.spotify_track_id}" for item in appearances
        ] == spotify.uris
        assert not list(store.iter_listening_evidence())

    with HistoryStore(path, settings) as store:
        store.initialize(allow_migration=False)
        spotify.client.reset_mock()
        repeated = publish_daily_plan(TARGET, pool, store, journal, spotify.client)
        assert repeated == result
        assert all(call.args[0] == "GET" for call in spotify.client.call_args_list)
        assert list(store.iter_chaos_appearances()) == appearances
        assert len(spotify.playlists) == 1

        spotify.client.reset_mock()
        with pytest.raises(PlanError, match="falls short"):
            publish_daily_plan(TARGET + timedelta(days=1), pool, store, journal, spotify.client)
        spotify.client.assert_not_called()
        assert journal.load(daily_run_key(TARGET + timedelta(days=1))) is None

        replacement_journal = PublicationJournal(tmp_path / "missing-journal.sqlite3")
        assert (
            publish_daily_plan(TARGET, pool, store, replacement_journal, spotify.client).stage
            == "history"
        )
        spotify.client.assert_not_called()


def test_daily_repairs_history_after_remote_verification_without_duplicate(tmp_path, monkeypatch):
    spotify = SpotifyFixture(playlist_name(TARGET))
    journal_path = tmp_path / "daily.sqlite3"
    history_path = tmp_path / "history.sqlite3"
    settings = Settings()
    pool = demo_pool()
    candidate = pool[0]
    featured = ArtistIdentity(None, "Fixture recovery featured artist", "F" * 22)
    original = replace(candidate.identity, artists=(*candidate.identity.artists, featured))
    pool = (replace(candidate, identity=original), *pool[1:])

    def check_committed_intent(method, path, params, body):
        if (method, path) == ("POST", "/me/playlists"):
            saved = PublicationJournal(journal_path).load(daily_run_key(TARGET))
            assert saved.intent.stage == "create_requested"
            assert len(saved.track_identities) == 90
            assert tuple(track.spotify_track_id for track in saved.track_identities) == (
                saved.ordered_ids
            )
            assert original in saved.track_identities
        return spotify.request(method, path, params, body)

    spotify.client.side_effect = check_committed_intent
    with HistoryStore(history_path, settings) as store:
        store.initialize(allow_migration=False)

        def unavailable(*args):
            raise HistoryError("Synthetic local persistence interruption.")

        with monkeypatch.context() as temporary:
            temporary.setattr(store, "record_verified_playlist", unavailable)
            partial = publish_daily_plan(
                TARGET, pool, store, PublicationJournal(journal_path), spotify.client
            )
        assert (partial.status, partial.stage, partial.verified_tracks) == (
            "PARTIAL",
            "history",
            90,
        )
        assert not store.has_playlist_run(TARGET)

    with HistoryStore(history_path, settings) as store:
        store.initialize(allow_migration=False)
        journal = PublicationJournal(journal_path)
        spotify.client.reset_mock()
        recovered = publish_daily_plan(TARGET, (), store, journal, spotify.client)
        assert (recovered.status, recovered.playlist_id, recovered.verified_tracks) == (
            "VERIFIED",
            partial.playlist_id,
            90,
        )
        assert len(spotify.playlists) == 1
        assert spotify.client.call_args_list
        assert all(call.args[0] == "GET" for call in spotify.client.call_args_list)

        appearances = list(store.iter_chaos_appearances())
        assert len(appearances) == 90
        assert all(appearance.track.credits_verified for appearance in appearances)
        assert [
            f"spotify:track:{appearance.track.spotify_track_id}" for appearance in appearances
        ] == spotify.uris
        recovered_track = next(
            item.track
            for item in appearances
            if item.track.spotify_track_id == original.spotify_track_id
        )
        assert {
            (artist.artist_name, artist.spotify_artist_id) for artist in recovered_track.artists
        } == {(artist.artist_name, artist.spotify_artist_id) for artist in original.artists}
        assert not list(store.iter_listening_evidence())

        spotify.client.reset_mock()
        assert publish_daily_plan(TARGET, (), store, journal, spotify.client) == recovered
        assert list(store.iter_chaos_appearances()) == appearances
        assert all(call.args[0] == "GET" for call in spotify.client.call_args_list)


def test_daily_legacy_intent_requires_the_original_pool_for_history_repair(tmp_path):
    name = playlist_name(TARGET)
    spotify = SpotifyFixture(name)
    journal = PublicationJournal(tmp_path / "daily.sqlite3")
    settings = Settings()
    pool = demo_pool()
    cooldowns = CooldownIndex((), settings, target_date=TARGET, policy=settings.cooldowns)
    published = publish_and_verify(
        select_plan(pool, cooldowns),
        pool,
        cooldowns,
        name,
        spotify.client,
        journal=journal,
        run_key=daily_run_key(TARGET),
        require_unpublished=True,
    )
    assert (published.status, published.playlist_id) == ("VERIFIED", PLAYLIST_ID)

    with HistoryStore(tmp_path / "history.sqlite3", settings) as store:
        store.initialize(allow_migration=False)
        spotify.client.reset_mock()
        partial = publish_daily_plan(TARGET, (), store, journal, spotify.client)
        assert (partial.status, partial.stage, partial.playlist_id, partial.verified_tracks) == (
            "PARTIAL",
            "history",
            PLAYLIST_ID,
            90,
        )
        assert not store.has_playlist_run(TARGET)
        assert spotify.client.call_args_list
        assert all(call.args[0] == "GET" for call in spotify.client.call_args_list)

        spotify.client.reset_mock()
        assert publish_daily_plan(TARGET, pool, store, journal, spotify.client) == published
        assert len(list(store.iter_chaos_appearances())) == 90
        assert len(spotify.playlists) == 1
        assert spotify.client.call_args_list
        assert all(call.args[0] == "GET" for call in spotify.client.call_args_list)


def test_daily_uses_verified_catalog_credits_for_next_day(tmp_path):
    spotify = SpotifyFixture(playlist_name(TARGET))
    journal = PublicationJournal(tmp_path / "daily.sqlite3")
    settings = Settings()
    standalone = ArtistIdentity(None, "Fixture featured artist", "F" * 22)
    pool = tuple(
        replace(
            candidate,
            identity=replace(candidate.identity, artists=(*candidate.identity.artists, standalone)),
        )
        if index == 0
        else candidate
        for index, candidate in enumerate(demo_pool())
    )
    with HistoryStore(tmp_path / "history.sqlite3", settings) as store:
        store.initialize(allow_migration=False)
        result = publish_daily_plan(TARGET, pool, store, journal, spotify.client)
        assert result.status == "VERIFIED"
        appearances = list(store.iter_chaos_appearances())
        assert any(
            artist.spotify_artist_id == standalone.spotify_artist_id
            for hit in appearances
            for artist in hit.track.artists
        )
        index = CooldownIndex(
            appearances, settings, target_date=TARGET + timedelta(days=1), policy=settings.cooldowns
        )
        new_track = replace(pool[0].identity, spotify_track_id="Z" * 22, artists=(standalone,))
        assert "ARTIST_COOLDOWN" in index.check(new_track).blocking_reasons


def test_daily_profile_mismatch_stops_before_upload_and_history(tmp_path):
    spotify = SpotifyFixture(playlist_name(TARGET))
    journal = PublicationJournal(tmp_path / "daily.sqlite3")

    def public_playlist(method, path, params, body):
        if (method, path) == ("PUT", PATH):
            assert body == {"public": False}
            return Reply(200)
        reply = spotify.request(method, path, params, body)
        if (method, path) == ("GET", PATH):
            reply.body["public"] = True
        return reply

    spotify.client.side_effect = public_playlist
    with HistoryStore(tmp_path / "history.sqlite3", Settings()) as store:
        store.initialize(allow_migration=False)
        result = publish_daily_plan(TARGET, demo_pool(), store, journal, spotify.client)
        assert (result.status, result.stage, result.verified_tracks) == ("UNVERIFIED", "profile", 0)
        assert not store.has_playlist_run(TARGET)
        assert [
            call.args[:2] for call in spotify.client.call_args_list if call.args[0] != "GET"
        ] == [("POST", "/me/playlists"), ("PUT", PATH)]
        intent = journal.load(daily_run_key(TARGET)).intent
        assert (intent.stage, intent.playlist_id) == ("created", PLAYLIST_ID)
        assert not spotify.uris


def test_fresh_daily_verifies_applied_profile_change_after_lost_reply(tmp_path):
    spotify = SpotifyFixture(playlist_name(TARGET))
    journal = PublicationJournal(tmp_path / "daily.sqlite3")

    def lose_profile_reply(method, path, params, body):
        if (method, path) == ("PUT", PATH):
            assert body == {"public": False}
            spotify.playlists[0]["public"] = False
            spotify.playlists[0]["snapshot_id"] = "visibility-update"
            raise TransportFailure("Profile changed but the response was lost.")
        reply = spotify.request(method, path, params, body)
        if (method, path) == ("POST", "/me/playlists"):
            spotify.playlists[0]["public"] = True
        return reply

    spotify.client.side_effect = lose_profile_reply
    with HistoryStore(tmp_path / "history.sqlite3", Settings()) as store:
        store.initialize(allow_migration=False)
        result = publish_daily_plan(TARGET, demo_pool(), store, journal, spotify.client)
        assert (result.status, result.playlist_id, result.verified_tracks) == (
            "VERIFIED",
            PLAYLIST_ID,
            90,
        )
        assert result.profile_public is False
        assert result.library_saved is True
        assert [
            call.args[:2] for call in spotify.client.call_args_list if call.args[0] != "GET"
        ] == [
            ("POST", "/me/playlists"),
            ("PUT", PATH),
            ("POST", f"{PATH}/items"),
            ("PUT", "/me/library"),
        ]
        saved = journal.load(daily_run_key(TARGET))
        appearances = list(store.iter_chaos_appearances())
        assert len(appearances) == 90
        assert tuple(item.track.spotify_track_id for item in appearances) == saved.ordered_ids
        assert len(spotify.playlists) == 1


@pytest.mark.parametrize(
    ("already_saved", "status", "stage", "appearance_count"),
    [(True, "VERIFIED", "complete", 90), (False, "UNVERIFIED", "library", 0)],
)
def test_fresh_daily_checks_library_membership_after_save_rejection(
    tmp_path, already_saved, status, stage, appearance_count
):
    spotify = SpotifyFixture(playlist_name(TARGET))
    journal = PublicationJournal(tmp_path / "daily.sqlite3")

    def reject_redundant_save(method, path, params, body):
        if (method, path) == ("PUT", "/me/library"):
            return Reply(403)
        reply = spotify.request(method, path, params, body)
        if (method, path) == ("POST", "/me/playlists"):
            spotify.saved = already_saved
        return reply

    spotify.client.side_effect = reject_redundant_save
    with HistoryStore(tmp_path / "history.sqlite3", Settings()) as store:
        store.initialize(allow_migration=False)
        result = publish_daily_plan(TARGET, demo_pool(), store, journal, spotify.client)
        assert (result.status, result.stage, result.playlist_id, result.verified_tracks) == (
            status,
            stage,
            PLAYLIST_ID,
            90,
        )
        assert result.profile_public is False
        assert result.library_saved is already_saved
        assert [
            call.args[:2] for call in spotify.client.call_args_list if call.args[0] != "GET"
        ] == [
            ("POST", "/me/playlists"),
            ("POST", f"{PATH}/items"),
            ("PUT", "/me/library"),
        ]
        appearances = list(store.iter_chaos_appearances())
        assert len(appearances) == appearance_count
        assert store.has_playlist_run(TARGET) is already_saved

        spotify.client.reset_mock()
        recovered = publish_daily_plan(TARGET, (), store, journal, spotify.client)
        assert (recovered.status, recovered.stage, recovered.playlist_id) == (
            status,
            stage,
            PLAYLIST_ID,
        )
        assert all(call.args[0] == "GET" for call in spotify.client.call_args_list)
        assert len(spotify.playlists) == 1
        assert list(store.iter_chaos_appearances()) == appearances


def test_daily_resumes_profile_blocked_upload_once_with_journaled_tracks(
    profile_blocked_daily_playlist,
):
    spotify, journal, history_path = profile_blocked_daily_playlist
    with HistoryStore(history_path, Settings()) as store:
        store.initialize(allow_migration=False)
        recovered = publish_daily_plan(TARGET, (), store, journal, spotify.client)
        assert recovered.status == "UNVERIFIED"
        assert spotify.client.call_args_list
        assert all(call.args[0] == "GET" for call in spotify.client.call_args_list)
        assert not store.has_playlist_run(TARGET)

        spotify.client.reset_mock()
        spotify.lose_save_reply = True
        resumed = publish_daily_plan(TARGET, (), store, journal, spotify.client, resume_upload=True)
        assert (resumed.status, resumed.playlist_id, resumed.verified_tracks) == (
            "VERIFIED",
            PLAYLIST_ID,
            90,
        )
        assert resumed.profile_public is False
        assert resumed.library_saved is True
        assert [
            call.args[:2] for call in spotify.client.call_args_list if call.args[0] != "GET"
        ] == [("PUT", PATH), ("POST", f"{PATH}/items"), ("PUT", "/me/library")]
        saved = journal.load(daily_run_key(TARGET))
        assert spotify.uris == [f"spotify:track:{track_id}" for track_id in saved.ordered_ids]
        assert len(spotify.playlists) == 1
        appearances = list(store.iter_chaos_appearances())
        assert len(appearances) == 90
        assert tuple(item.track.spotify_track_id for item in appearances) == saved.ordered_ids
        assert all(item.track.credits_verified for item in appearances)

        spotify.client.reset_mock()
        repeated = publish_daily_plan(
            TARGET, (), store, journal, spotify.client, resume_upload=True
        )
        assert (repeated.status, repeated.stage) == ("BLOCKED", "resume")
        assert all(call.args[0] == "GET" for call in spotify.client.call_args_list)
        assert list(store.iter_chaos_appearances()) == appearances


def test_daily_resume_stops_without_writes_if_playlist_is_not_empty(profile_blocked_daily_playlist):
    spotify, journal, history_path = profile_blocked_daily_playlist
    existing = f"spotify:track:{'X' * 22}"
    spotify.uris = [existing]

    with HistoryStore(history_path, Settings()) as store:
        store.initialize(allow_migration=False)
        result = publish_daily_plan(TARGET, (), store, journal, spotify.client, resume_upload=True)
        assert result.status != "VERIFIED"
        assert spotify.client.call_args_list
        assert all(call.args[0] == "GET" for call in spotify.client.call_args_list)
        assert spotify.uris == [existing]
        assert not store.has_playlist_run(TARGET)

    assert journal.load(daily_run_key(TARGET)).intent.stage == "created"


def test_daily_resume_requires_profile_flag_readback(profile_blocked_daily_playlist):
    spotify, journal, history_path = profile_blocked_daily_playlist
    transport = spotify.client.side_effect

    def ignore_profile_update(method, path, params, body):
        if (method, path) == ("PUT", PATH):
            return Reply(200)
        return transport(method, path, params, body)

    spotify.client.side_effect = ignore_profile_update
    with HistoryStore(history_path, Settings()) as store:
        store.initialize(allow_migration=False)
        result = publish_daily_plan(TARGET, (), store, journal, spotify.client, resume_upload=True)
        assert (result.status, result.stage, result.profile_public) == (
            "UNVERIFIED",
            "profile",
            True,
        )
        assert [
            call.args[:2] for call in spotify.client.call_args_list if call.args[0] != "GET"
        ] == [("PUT", PATH)]
        assert not store.has_playlist_run(TARGET)
    assert journal.load(daily_run_key(TARGET)).intent.stage == "created"


def test_daily_resume_does_not_replay_upload_after_response_is_lost(profile_blocked_daily_playlist):
    spotify, journal, history_path = profile_blocked_daily_playlist
    transport = spotify.client.side_effect

    def lose_upload_response(method, path, params, body):
        reply = transport(method, path, params, body)
        if (method, path) == ("POST", f"{PATH}/items"):
            raise TransportFailure("Upload committed but the response was lost.")
        return reply

    spotify.client.side_effect = lose_upload_response
    with HistoryStore(history_path, Settings()) as store:
        store.initialize(allow_migration=False)
        result = publish_daily_plan(TARGET, (), store, journal, spotify.client, resume_upload=True)
        assert (result.status, result.stage) == ("PARTIAL", "upload")
        assert len(spotify.uris) == 90
        assert journal.load(daily_run_key(TARGET)).intent.stage == "upload_requested"

        spotify.client.reset_mock()
        repeated = publish_daily_plan(
            TARGET, (), store, journal, spotify.client, resume_upload=True
        )
        assert (repeated.status, repeated.stage) == ("BLOCKED", "resume")
        assert all(call.args[0] == "GET" for call in spotify.client.call_args_list)
        assert len(spotify.uris) == 90
        assert not store.has_playlist_run(TARGET)


def test_daily_records_exact_imported_tracks_without_adding_listening_events(tmp_path):
    from test_history import event, source

    spotify = SpotifyFixture(playlist_name(TARGET))
    journal = PublicationJournal(tmp_path / "daily.sqlite3")
    pool = demo_pool()
    selected = pool[0].identity
    imported = source(
        event(
            track_name=selected.track_name,
            artist_name=selected.artists[0].artist_name,
            spotify_track_id=selected.spotify_track_id,
            source_format="extended",
        )
    )
    with HistoryStore(tmp_path / "history.sqlite3", Settings()) as store:
        store.initialize(allow_migration=False)
        store.import_history([imported])
        assert publish_daily_plan(TARGET, pool, store, journal, spotify.client).status == "VERIFIED"
        (play,) = tuple(store.iter_listening_evidence())
        assert play.spotify_track_id == selected.spotify_track_id
        assert play.spotify_artist_id == selected.artists[0].spotify_artist_id
        recorded = next(
            appearance
            for appearance in store.iter_chaos_appearances()
            if appearance.track.spotify_track_id == selected.spotify_track_id
        )
        assert recorded.track.track_id == play.track_id
        assert recorded.track.credits_verified
        assert store.import_history([imported]).events_added == 0


def test_daily_recovers_exact_track_with_different_imported_album_artist(tmp_path):
    from test_history import event, source

    spotify = SpotifyFixture(playlist_name(TARGET))
    journal = PublicationJournal(tmp_path / "daily.sqlite3")
    history_path = tmp_path / "history.sqlite3"
    settings = Settings()
    pool = demo_pool()
    selected = pool[0].identity
    imported = source(
        event(
            track_name=selected.track_name,
            artist_name="Fixture album artist outside the recording credits",
            spotify_track_id=selected.spotify_track_id,
            source_format="extended",
        )
    )
    with HistoryStore(history_path, settings) as store:
        store.initialize(allow_migration=False)
        store.import_history([imported])
        (play,) = tuple(store.iter_listening_evidence())
        assert play.spotify_artist_id is None
        assert not play.catalog_verified

    featured = ArtistIdentity(None, "Fixture verified featured artist", "F" * 22)
    selected = replace(selected, track_id=play.track_id, artists=(*selected.artists, featured))
    pool = (replace(pool[0], identity=selected), *pool[1:])
    cooldowns = CooldownIndex((), settings, target_date=TARGET, policy=settings.cooldowns)
    ordered_ids = select_plan(pool, cooldowns)
    by_id = {candidate.identity.spotify_track_id: candidate.identity for candidate in pool}
    intent, fresh = journal.claim(
        daily_run_key(TARGET),
        spotify.name,
        spotify.account["id"],
        spotify.account["account_id"],
        ordered_ids,
        track_identities=tuple(by_id[track_id] for track_id in ordered_ids),
    )
    assert fresh
    journal.advance(intent, "save_requested", PLAYLIST_ID)
    spotify.playlists.append(
        {
            "id": PLAYLIST_ID,
            "name": spotify.name,
            "description": intent.description,
            "owner": {"id": spotify.account["id"]},
            "public": False,
            "snapshot_id": "verified-existing-playlist",
        }
    )
    spotify.uris = [f"spotify:track:{track_id}" for track_id in ordered_ids]
    spotify.saved = True

    with HistoryStore(history_path, settings) as store:
        store.initialize(allow_migration=False)
        verified = publish_daily_plan(TARGET, (), store, journal, spotify.client)
        assert (verified.status, verified.playlist_id, verified.verified_tracks) == (
            "VERIFIED",
            PLAYLIST_ID,
            90,
        )
        assert spotify.client.call_args_list
        assert all(call.args[0] == "GET" for call in spotify.client.call_args_list)
        appearances = list(store.iter_chaos_appearances())
        assert tuple(item.track.spotify_track_id for item in appearances) == ordered_ids
        track = next(item.track for item in appearances if item.track.track_id == play.track_id)
        assert track.catalog_verified and track.credits_verified
        assert {(artist.artist_name, artist.spotify_artist_id) for artist in track.artists} == {
            (artist.artist_name, artist.spotify_artist_id) for artist in selected.artists
        }
        assert tuple(store.iter_listening_evidence()) == (replace(play, catalog_verified=True),)

    index = CooldownIndex(
        appearances, settings, target_date=TARGET + timedelta(days=1), policy=settings.cooldowns
    )
    another_track = replace(track, track_id=None, spotify_track_id="Z" * 22)
    assert "ARTIST_COOLDOWN" in index.check(another_track).blocking_reasons
    only_album_artist = replace(
        another_track, artists=(ArtistIdentity(None, play.artist_name, "B" * 22),)
    )
    assert index.check(only_album_artist).status == "CLEAR"

    with HistoryStore(history_path, settings) as store:
        store.initialize(allow_migration=False)
        spotify.client.reset_mock()
        assert publish_daily_plan(TARGET, (), store, journal, spotify.client) == verified
        assert spotify.client.call_args_list
        assert all(call.args[0] == "GET" for call in spotify.client.call_args_list)
        assert list(store.iter_chaos_appearances()) == appearances
        assert tuple(store.iter_listening_evidence()) == (replace(play, catalog_verified=True),)


def test_daily_full_bonus_mix_is_journaled_verified_and_recovered(tmp_path):
    spotify = SpotifyFixture(playlist_name(TARGET))
    journal = PublicationJournal(tmp_path / "daily.sqlite3")
    pool = tuple(
        replace(
            item,
            identity=replace(
                item.identity,
                spotify_track_id=f"T{number:021}",
                artists=(ArtistIdentity(None, f"Bonus artist {number}", f"A{number:021}"),),
            ),
        )
        for number, item in enumerate(demo_pool() * 2)
    )
    with HistoryStore(tmp_path / "history.sqlite3", Settings()) as store:
        store.initialize()
        result = publish_daily_plan(TARGET, pool, store, journal, spotify.client)
        assert result.status == "VERIFIED"
        saved = journal.load(daily_run_key(TARGET))
        assert len(saved.ordered_ids) == result.verified_tracks == 100
        assert (
            tuple(item.track.spotify_track_id for item in store.iter_chaos_appearances())
            == saved.ordered_ids
        )
        assert not list(store.iter_listening_evidence())
        spotify.client.reset_mock()
        assert publish_daily_plan(TARGET, (), store, journal, spotify.client) == result
        assert all(call.args[0] == "GET" for call in spotify.client.call_args_list)
