"""Publication protocol exercised with an injected transport in offline tests."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import partial

from .catalog import SPOTIFY_ID
from .cooldowns import CooldownIndex
from .decision_models import TrackIdentity
from .errors import ChaosError
from .playlist_plan import MAX_PLAYLIST_SIZE, PLAYLIST_SIZE, Candidate, validate_plan
from .publication_journal import Intent, JournalError, PublicationJournal, StoredPlan


@dataclass(frozen=True)
class Reply:
    status: int
    body: object = None


Transport = Callable[[str, str, Mapping[str, object] | None, dict | None], Reply]


class TransportFailure(ChaosError):
    """The transport could not obtain a reliable HTTP response."""


@dataclass(frozen=True)
class Publication:
    status: str
    stage: str
    playlist_id: str | None = None
    verified_tracks: int = 0
    profile_public: bool | None = None
    library_saved: bool | None = None


def _object(body: object) -> dict:
    return body if isinstance(body, dict) else {}


def publish_and_verify(
    ordered_ids: tuple[str, ...],
    pool: tuple[Candidate, ...],
    cooldowns: CooldownIndex,
    name: str,
    transport: Transport,
    *,
    journal: PublicationJournal | None = None,
    run_key: str | None = None,
    require_unpublished: bool = False,
    profile_public: bool = False,
    reconcile_profile_and_library: bool = False,
    track_identities: tuple[TrackIdentity, ...] | None = None,
) -> Publication:
    """Validate before writing and reconcile supported outcomes without replaying writes."""
    if (journal is None) != (run_key is None) or (run_key is not None and not run_key.strip()):
        raise ValueError("Supply a journal and a nonempty stable run key together.")
    if require_unpublished and profile_public:
        raise ValueError("Choose one expected playlist visibility.")
    check_profile = require_unpublished or profile_public
    if check_profile and journal is None:
        raise ValueError("The playlist visibility check requires a publication journal.")
    if reconcile_profile_and_library and not check_profile:
        raise ValueError("Profile correction requires the journaled visibility check.")
    if track_identities is not None and journal is None:
        raise ValueError("Persisting track identities requires a publication journal.")
    validate_plan(ordered_ids, pool, cooldowns)
    expected_uris = [f"spotify:track:{track_id}" for track_id in ordered_ids]

    send = partial(_send, transport)

    account = send("GET", "/me")
    owner_id = _object(account.body).get("id")
    if account.status != 200 or not isinstance(owner_id, str) or not owner_id:
        return Publication("BLOCKED", "account")

    intent = None
    fresh = True
    description = None
    if journal is not None:
        account_id = _object(account.body).get("account_id")
        if not isinstance(account_id, str) or not account_id:
            return Publication("BLOCKED", "account")
        try:
            intent, fresh = journal.claim(
                run_key,
                name,
                owner_id,
                account_id,
                ordered_ids,
                track_identities=track_identities,
                profile_public=profile_public,
            )
        except JournalError:
            return Publication("BLOCKED", "journal")
        if intent is None:
            return Publication("BLOCKED", "intent")
        description = intent.description

    if fresh:
        body = {"name": name, "public": profile_public}
        if description is not None:
            body["description"] = description
        created = send("POST", "/me/playlists", body=body)
        playlist_id = _object(created.body).get("id")
        if (
            created.status != 201
            or not isinstance(playlist_id, str)
            or not SPOTIFY_ID.fullmatch(playlist_id)
        ):
            status = "BLOCKED" if created.status in (400, 401, 403, 429) else "UNVERIFIED"
            return Publication(status, "create")

        if check_profile:
            try:
                intent = journal.advance(intent, "created", playlist_id)
            except JournalError:
                return Publication("PARTIAL", "journal", playlist_id)
            if reconcile_profile_and_library:
                return _finish_created_publication(
                    send,
                    playlist_id,
                    owner_id,
                    name,
                    expected_uris,
                    journal,
                    intent,
                    expected_profile_public=profile_public,
                )
            metadata = _read_metadata(send, playlist_id, owner_id, name, description)
            if metadata is None:
                return Publication("UNVERIFIED", "metadata", playlist_id)
            _, observed_public = metadata
            if observed_public is not profile_public:
                return Publication(
                    "UNVERIFIED", "profile", playlist_id, profile_public=observed_public
                )

        return _upload_and_verify(
            send,
            playlist_id,
            owner_id,
            name,
            expected_uris,
            journal,
            intent,
            expected_profile_public=profile_public,
        )
    else:
        playlist_id = intent.playlist_id
        if playlist_id is None:
            playlist_id = _find_created_playlist(send, owner_id, description)
        if not isinstance(playlist_id, str) or not SPOTIFY_ID.fullmatch(playlist_id):
            return Publication("UNVERIFIED", "recovery")

    return _verify(
        send,
        playlist_id,
        owner_id,
        name,
        description,
        expected_uris,
        expected_profile_public=profile_public,
    )


def _upload_and_verify(
    send,
    playlist_id: str,
    owner_id: str,
    name: str,
    expected_uris: list[str],
    journal: PublicationJournal | None,
    intent: Intent | None,
    *,
    expected_profile_public: bool = False,
    verify_after_save_failure: bool = False,
) -> Publication:
    if intent is not None:
        try:
            intent = journal.advance(intent, "upload_requested", playlist_id)
        except JournalError:
            return Publication("PARTIAL", "journal", playlist_id)
    upload = send("POST", f"/playlists/{playlist_id}/items", body={"uris": expected_uris.copy()})
    if upload.status != 201:
        return Publication("PARTIAL", "upload", playlist_id)
    if intent is not None:
        try:
            intent = journal.advance(intent, "save_requested", playlist_id)
        except JournalError:
            return Publication("PARTIAL", "journal", playlist_id)
    saved = send("PUT", "/me/library", params={"uris": f"spotify:playlist:{playlist_id}"})
    if saved.status not in (200, 204) and not verify_after_save_failure:
        return Publication("PARTIAL", "save", playlist_id)
    description = intent.description if intent is not None else None
    return _verify(
        send,
        playlist_id,
        owner_id,
        name,
        description,
        expected_uris,
        expected_profile_public=expected_profile_public,
    )


def _send(transport, method, path, *, params=None, body=None):
    try:
        return transport(method, path, params, body)
    except TransportFailure:
        return Reply(0)


def recover_publication(
    transport: Transport, journal: PublicationJournal, run_key: str
) -> Publication:
    """Recheck saved intent without needing history, cache, or a regenerated plan."""
    try:
        saved = journal.load(run_key)
    except JournalError:
        return Publication("BLOCKED", "journal")
    if saved is None or not _valid_saved_ids(saved):
        return Publication("BLOCKED", "intent")
    send = partial(_send, transport)
    if not _same_account(send, saved):
        return Publication("BLOCKED", "account")
    description = saved.intent.description
    playlist_id = saved.intent.playlist_id
    if playlist_id is None:
        playlist_id = _find_created_playlist(send, saved.owner_id, description)
    if not isinstance(playlist_id, str) or not SPOTIFY_ID.fullmatch(playlist_id):
        return Publication("UNVERIFIED", "recovery")
    expected = [f"spotify:track:{track_id}" for track_id in saved.ordered_ids]
    return _verify(
        send,
        playlist_id,
        saved.owner_id,
        saved.name,
        description,
        expected,
        expected_profile_public=saved.profile_public,
    )


def _valid_saved_ids(saved: StoredPlan) -> bool:
    size = len(saved.ordered_ids)
    return (
        PLAYLIST_SIZE <= size <= MAX_PLAYLIST_SIZE
        and len(set(saved.ordered_ids)) == size
        and all(SPOTIFY_ID.fullmatch(track_id) for track_id in saved.ordered_ids)
    )


def _same_account(send, saved: StoredPlan) -> bool:
    account = send("GET", "/me")
    body = _object(account.body)
    return account.status == 200 and (body.get("id"), body.get("account_id")) == (
        saved.owner_id,
        saved.account_id,
    )


def _playlist_is_empty(send, path: str) -> bool:
    items = send("GET", f"{path}/items", params={"limit": 1, "offset": 0})
    page = _object(items.body)
    return (
        items.status == 200
        and type(page.get("total")) is int
        and page["total"] == 0
        and page.get("items") == []
        and page.get("offset") == 0
        and "next" in page
        and page["next"] is None
    )


def resume_created_publication(
    transport: Transport, journal: PublicationJournal, saved: StoredPlan
) -> Publication:
    """Finish only a confirmed empty playlist with no prior upload attempt."""
    intent = saved.intent
    playlist_id = intent.playlist_id
    if intent.stage != "created" or not playlist_id or not SPOTIFY_ID.fullmatch(playlist_id):
        return Publication("BLOCKED", "resume", playlist_id)
    if not _valid_saved_ids(saved):
        return Publication("BLOCKED", "intent", playlist_id)
    send = partial(_send, transport)
    if not _same_account(send, saved):
        return Publication("BLOCKED", "account", playlist_id)

    expected = [f"spotify:track:{track_id}" for track_id in saved.ordered_ids]
    return _finish_created_publication(
        send,
        playlist_id,
        saved.owner_id,
        saved.name,
        expected,
        journal,
        intent,
        expected_profile_public=saved.profile_public,
    )


def _finish_created_publication(
    send,
    playlist_id: str,
    owner_id: str,
    name: str,
    expected: list[str],
    journal: PublicationJournal,
    intent: Intent,
    *,
    expected_profile_public: bool,
) -> Publication:
    path = f"/playlists/{playlist_id}"
    metadata = _read_metadata(send, playlist_id, owner_id, name, intent.description)
    if metadata is None:
        return Publication("UNVERIFIED", "metadata", playlist_id)
    snapshot, profile_public = metadata
    if not _playlist_is_empty(send, path):
        return Publication("UNVERIFIED", "items", playlist_id, profile_public=profile_public)

    if profile_public is not expected_profile_public:
        send("PUT", path, body={"public": expected_profile_public})
        metadata = _read_metadata(send, playlist_id, owner_id, name, intent.description)
        if metadata is None or metadata[1] is not expected_profile_public:
            public = metadata[1] if metadata is not None else None
            return Publication("UNVERIFIED", "profile", playlist_id, profile_public=public)
        snapshot = metadata[0]
        if not _playlist_is_empty(send, path):
            return Publication("UNVERIFIED", "items", playlist_id, profile_public=metadata[1])
    latest = _read_metadata(send, playlist_id, owner_id, name, intent.description)
    if latest is None or latest[0] != snapshot:
        return Publication("UNVERIFIED", "snapshot", playlist_id)
    if latest[1] is not expected_profile_public:
        return Publication("UNVERIFIED", "profile", playlist_id, profile_public=latest[1])
    return _upload_and_verify(
        send,
        playlist_id,
        owner_id,
        name,
        expected,
        journal,
        intent,
        expected_profile_public=expected_profile_public,
        verify_after_save_failure=True,
    )


def _read_metadata(
    send, playlist_id: str, owner_id: str, name: str, description: str | None
) -> tuple[str, bool | None] | None:
    response = send("GET", f"/playlists/{playlist_id}")
    obj = _object(response.body)
    snapshot = obj.get("snapshot_id")
    if (
        response.status != 200
        or obj.get("id") != playlist_id
        or obj.get("name") != name
        or (description is not None and obj.get("description") != description)
        or _object(obj.get("owner")).get("id") != owner_id
        or not isinstance(snapshot, str)
        or not snapshot
    ):
        return None
    public = obj.get("public")
    return snapshot, public if isinstance(public, bool) else None


def _verify(
    send,
    playlist_id: str,
    owner_id: str,
    name: str,
    description: str | None,
    expected_uris: list[str],
    *,
    expected_profile_public: bool = False,
) -> Publication:
    path = f"/playlists/{playlist_id}"
    playlist_uri = f"spotify:playlist:{playlist_id}"
    metadata = _read_metadata(send, playlist_id, owner_id, name, description)
    if metadata is None:
        return Publication("UNVERIFIED", "metadata", playlist_id)
    snapshot, profile_public = metadata

    expected_total = len(expected_uris)
    observed_uris = []
    for offset in range(0, expected_total, 50):
        response = send("GET", f"{path}/items", params={"limit": 50, "offset": offset})
        page = _object(response.body)
        items = page.get("items")
        more = offset + 50 < expected_total
        if (
            response.status != 200
            or type(page.get("total")) is not int
            or page["total"] != expected_total
            or type(page.get("offset")) is not int
            or page.get("offset") != offset
            or "next" not in page
            or (more and not isinstance(page["next"], str))
            or (not more and page["next"] is not None)
            or not isinstance(items, list)
            or len(items) != min(50, expected_total - offset)
        ):
            return Publication("UNVERIFIED", "items", playlist_id, profile_public=profile_public)
        for row in items:
            wrapper = _object(row)
            item = _object(wrapper.get("item"))
            if (
                wrapper.get("is_local") is True
                or item.get("is_local") is True
                or item.get("type") != "track"
                or not isinstance(item.get("uri"), str)
            ):
                return Publication(
                    "UNVERIFIED", "items", playlist_id, profile_public=profile_public
                )
            observed_uris.append(item["uri"])

    if observed_uris != expected_uris:
        return Publication("UNVERIFIED", "order", playlist_id, profile_public=profile_public)
    latest = _read_metadata(send, playlist_id, owner_id, name, description)
    if latest is None or latest[0] != snapshot:
        return Publication("UNVERIFIED", "snapshot", playlist_id, profile_public=profile_public)
    _, profile_public = latest
    membership = send("GET", "/me/library/contains", params={"uris": playlist_uri})
    library_saved = None
    if (
        membership.status == 200
        and isinstance(membership.body, list)
        and len(membership.body) == 1
        and isinstance(membership.body[0], bool)
    ):
        library_saved = membership.body[0]
    stage = "complete"
    if library_saved is not True:
        stage = "library"
    elif profile_public is not expected_profile_public:
        stage = "profile"
    status = "VERIFIED" if stage == "complete" else "UNVERIFIED"
    return Publication(
        status, stage, playlist_id, len(observed_uris), profile_public, library_saved
    )


def _find_created_playlist(send, owner_id: str, description: str) -> str | None:
    """Find a unique owner/marker match after inspecting the complete listing."""
    match = None
    listing_total = None
    for offset in range(0, 5000, 50):
        response = send("GET", "/me/playlists", params={"limit": 50, "offset": offset})
        page = _object(response.body)
        total = page.get("total")
        items = page.get("items")
        if (
            response.status != 200
            or type(total) is not int
            or not 0 <= total <= 5000
            or page.get("offset") != offset
            or "next" not in page
            or not isinstance(items, list)
            or len(items) != min(50, total - offset)
        ):
            return None
        if listing_total is not None and total != listing_total:
            return None
        listing_total = total
        for raw in items:
            row = _object(raw)
            if row.get("description") != description:
                continue
            if _object(row.get("owner")).get("id") != owner_id:
                continue
            item_id = row.get("id")
            if (
                match is not None
                or not isinstance(item_id, str)
                or not SPOTIFY_ID.fullmatch(item_id)
            ):
                return None
            match = item_id
        if offset + len(items) == total:
            return match if page["next"] is None else None
        if not isinstance(page["next"], str) or not page["next"]:
            return None
    return None
