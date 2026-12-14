"""Date-keyed daily playlist publication and recovery."""

from dataclasses import replace
from datetime import date

from .clock import playlist_name
from .cooldowns import CooldownIndex
from .decision_models import TrackIdentity
from .history import HistoryStore, validate_verified_tracks
from .history_models import HistoryError
from .playlist_plan import Candidate, select_plan
from .playlist_publication import (
    Publication,
    Transport,
    publish_and_verify,
    recover_publication,
    resume_created_publication,
)
from .publication_journal import JournalError, PublicationJournal


def daily_run_key(target: date) -> str:
    return f"daily:{target.isoformat()}"


def _ordered_track_identities(
    ordered_ids: tuple[str, ...], candidates: tuple[Candidate, ...]
) -> tuple[TrackIdentity, ...]:
    selected_ids = set(ordered_ids)
    by_id = {}
    for candidate in candidates:
        identity = candidate.identity
        track_id = identity.spotify_track_id
        if track_id in selected_ids:
            if track_id in by_id:
                raise HistoryError("The supplied catalog identities are ambiguous.")
            by_id[track_id] = identity
    if len(by_id) != len(ordered_ids):
        raise HistoryError("Cannot record the verified playlist without its catalog identities.")
    return tuple(by_id[track_id] for track_id in ordered_ids)


def publish_daily_plan(
    target: date,
    candidates: tuple[Candidate, ...],
    store: HistoryStore,
    journal: PublicationJournal,
    transport: Transport,
    *,
    resume_upload: bool = False,
    profile_public: bool | None = None,
) -> Publication:
    """Publish once per date, then record verified appearances for later cooldowns."""
    if type(target) is not date:
        raise ValueError("Daily publication requires a Denver calendar date.")
    if store.read_only:
        return Publication("BLOCKED", "history")
    key = daily_run_key(target)
    try:
        saved = journal.load(key)
    except JournalError:
        return Publication("BLOCKED", "journal")

    if saved is not None and profile_public is not None and saved.profile_public != profile_public:
        return Publication("BLOCKED", "intent", saved.intent.playlist_id)
    if resume_upload and (saved is None or saved.intent.stage != "created"):
        return Publication("BLOCKED", "resume")

    if saved is None:
        publish_public = profile_public is True
        if store.has_playlist_run(target):
            return Publication("BLOCKED", "history")
        cooldowns = CooldownIndex(
            store.iter_chaos_appearances(),
            store.settings,
            target_date=target,
            policy=store.settings.cooldowns,
        )
        ordered_ids = select_plan(candidates, cooldowns)
        try:
            tracks = _ordered_track_identities(ordered_ids, candidates)
            validate_verified_tracks(tracks, store.settings)
        except HistoryError:
            return Publication("BLOCKED", "history")
        result = publish_and_verify(
            ordered_ids,
            candidates,
            cooldowns,
            playlist_name(target),
            transport,
            journal=journal,
            run_key=key,
            require_unpublished=not publish_public,
            profile_public=publish_public,
            reconcile_profile_and_library=True,
            track_identities=tracks,
        )
    else:
        ordered_ids = saved.ordered_ids
        tracks = saved.track_identities
        if resume_upload:
            if tracks is None or store.has_playlist_run(target):
                return Publication("BLOCKED", "history", saved.intent.playlist_id)
            try:
                validate_verified_tracks(tracks, store.settings)
                appearances = tuple(store.iter_chaos_appearances())
                if any(item.playlist_date > target for item in appearances):
                    return Publication("BLOCKED", "cooldowns", saved.intent.playlist_id)
                cooldowns = CooldownIndex(
                    appearances,
                    store.settings,
                    target_date=target,
                    policy=store.settings.cooldowns,
                )
                if any(cooldowns.check(track).status != "CLEAR" for track in tracks):
                    return Publication("BLOCKED", "cooldowns", saved.intent.playlist_id)
            except HistoryError:
                return Publication("BLOCKED", "history", saved.intent.playlist_id)
            result = resume_created_publication(transport, journal, saved)
        else:
            result = recover_publication(transport, journal, key)

    if result.status != "VERIFIED":
        return result

    try:
        if result.playlist_id is None:
            raise HistoryError("Cannot record a verified playlist without its Spotify ID.")
        if tracks is None:
            tracks = _ordered_track_identities(ordered_ids, candidates)
        store.record_verified_playlist(target, result.playlist_id, tracks)
    except HistoryError:
        return replace(result, status="PARTIAL", stage="history")
    return result
