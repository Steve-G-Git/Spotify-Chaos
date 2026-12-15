"""Grow the private candidate pool without modifying any playlist or listening evidence."""

from argparse import Namespace
from collections import Counter, defaultdict
from datetime import date, timedelta

from .auth import AuthError, AuthManager
from .catalog import CatalogBudgetExhausted, CatalogClient, SpotifyAPIError, valid_search_genre
from .catalog_verification import CatalogCache, CatalogProjection
from .config import Settings
from .familiarity import IdentityScore, score_history
from .growth_store import DISCOVERY_GROUPS, MAX_LEADS, DiscoveryBank, load_bank, save_bank
from .history import HistoryStore
from .playlist_pool import Curation, PoolEntry, prepare_pool, read_curation
from .playlist_schedule import scheduled_publish_at
from .recent import recent_tracks, sync_recent
from .reserve import artist_gaps, find_gap, prepare_refresh


def infer_artist_genres(manual: Curation, cache: CatalogProjection) -> dict[str, str]:
    """Derive a label only from consistent manual tags with verified primary credits."""
    labels = defaultdict(set)
    for key, genre in manual.tracks.items():
        lookup = cache.read(key)
        if lookup and lookup.status == "PLAYABLE" and lookup.track:
            primary = lookup.track.artists[0].id
            if primary not in manual.artists:
                labels[primary].add(genre)
    return {
        primary: next(iter(genres))
        for primary, genres in labels.items()
        if len(genres) == 1 and "unknown" not in genres
    }


def search_labels(
    manual: Curation,
    bank: DiscoveryBank,
    recent: dict[str, str],
    tracks: tuple[IdentityScore, ...],
    cache: CatalogProjection,
) -> dict[str, list[str]]:
    """Use recent observations for genre choice only. Wildcards follow curated examples."""
    artists = bank.artists | manual.artists

    def label(key, primary=None):
        if key in manual.tracks:
            return manual.tracks[key]
        if primary is None and key:
            lookup = cache.read(key)
            if lookup and lookup.status == "PLAYABLE" and lookup.track:
                primary = lookup.track.artists[0].id
        return artists.get(primary)

    def distinct(values):
        return list(dict.fromkeys(value for value in values if valid_search_genre(value)))

    adjacent, wild = DISCOVERY_GROUPS
    recent_labels = distinct(label(key, artist) for key, artist in recent.items())
    familiar = distinct(
        label(item.spotify_track_id, item.spotify_artist_id)
        for item in sorted(tracks, key=lambda item: -item.score)
        if item.qualifying_plays and item.spotify_track_id
    )
    curated = {
        category: distinct(label(key) for key in manual.discoveries.get(category, ()))
        for category in DISCOVERY_GROUPS
    }
    curated[adjacent] = distinct(recent_labels + familiar + curated[adjacent])
    return curated


def expand(
    bank: DiscoveryBank,
    manual: Curation,
    labels: dict[str, list[str]],
    heard: set[str],
    gaps: dict[str, int],
    client: CatalogClient,
) -> list[PoolEntry]:
    """Rotate one genre search per pass, then put new artist leads into exact verification."""
    counts = Counter(category for category, _, _ in bank.leads.values())
    choices = [
        group
        for group in DISCOVERY_GROUPS
        if labels[group] and counts[group] < MAX_LEADS and (not gaps or group in gaps)
    ]
    if not choices:
        return []
    choices.sort(key=lambda name: -gaps.get(name, 0))
    group = choices[bank.searches % len(choices)]
    genres = labels[group]
    # Rotate through genres and advance pages for each, even across restarts.
    genre = genres[(bank.searches // len(choices)) % len(genres)]
    offset = bank.offsets.get(genre, 0)
    results = client.search_genre(genre, offset=offset)
    bank.offsets[genre] = (offset + 10) % 1000 if results else 0
    bank.searches += 1
    existing = {key for ids in manual.discoveries.values() for key in ids}
    primaries = {primary for _, primary, _ in bank.leads.values()}
    added = []
    for track in results:
        primary = track.artists[0].id
        if (
            track.id in existing
            or track.id in heard
            or track.id in bank.leads
            or primary in primaries
            or manual.tracks.get(track.id, manual.artists.get(primary)) == "unknown"
        ):
            continue
        primaries.add(primary)
        bank.leads[track.id] = (group, primary, genre)
        added.append(PoolEntry(group, track.id))
        if counts[group] + len(added) >= MAX_LEADS:
            break
    return added


def _priority(options, settings, evaluate, day, reports):
    """Cover the next publication before a later shortage or optional spares."""
    if day and reports[day]["status"] != "BLOCKED":
        return "JOURNAL_BLOCKED", day, {}
    first = next((d for d, row in reports.items() if row["status"] == "VALIDATED"), None)
    if first is not None:
        # A capacity projection can use stale positives. The next real mix cannot.
        strict = Namespace(**vars(options))
        strict.command = "playlist-daily-dry-run"
        strict.fresh_through_morning = True
        strict.reserve_headroom_check = 5
        morning, _ = evaluate(strict, settings, first, ())
        if morning["status"] == "ALREADY_JOURNALED":
            return "JOURNAL_BLOCKED", first, {}
        if gaps := artist_gaps(morning):
            return "MORNING", first, gaps
        if not day:
            spares = artist_gaps(
                {"primary_artist_shortfalls": morning["reserve_primary_artist_shortfalls"]}
            )
            return ("SPARES" if spares else "DISCOVERY"), first, spares
    if day:
        return "WEEK", day, artist_gaps(reports[day])
    return "WEEK_RECORDED", None, {}


def grow(
    settings: Settings,
    options: Namespace,
    start: date,
    *,
    auth: AuthManager,
    budget: int,
    sync: bool,
    evaluate,
    verified_count,
) -> dict:
    """Run one bounded batch, checking both future capacity and morning freshness."""
    manual = read_curation(options.curation)
    bank = load_bank(settings, options.curation)
    generation = auth.authorization_generation()
    cache = CatalogCache(
        settings, generation, fresh_through=scheduled_publish_at(start).timestamp()
    )
    projection = CatalogProjection(cache)

    def confirm():
        if auth.authorization_generation() != generation:
            raise AuthError("Saved authorization changed during discovery growth.")

    def forecast():
        return find_gap(options, settings, start, evaluate=evaluate, verified_count=verified_count)

    result = {
        "mode": "PLAYLIST_GROWTH",
        "playlist_created": False,
        "start_date": start.isoformat(),
        "catalog_request_budget": budget,
        "catalog_http_attempts": 0,
        "observations": {"status": "SKIPPED"},
        "seeds_added": 0,
        "artist_labels_added": 0,
    }
    if budget:
        with HistoryStore(settings.data_dir / "history.sqlite3", settings, read_only=True) as store:
            store.initialize(allow_migration=False)
            cutoff = start - timedelta(days=1)
            tracks = score_history(
                store, settings, as_of=cutoff, policy=settings.familiarity
            ).tracks
        if sync:
            result["observations"] = sync_recent(settings)
        recent = recent_tracks(settings, cutoff)
        heard = set(recent) | {item.spotify_track_id for item in tracks if item.spotify_track_id}
        bank.leads = {key: row for key, row in bank.leads.items() if key not in heard}
        labels = infer_artist_genres(manual, projection)
        result["artist_labels_added"] = len(labels.keys() - bank.artists.keys())
        bank.artists = labels
        confirm()
        save_bank(settings, options.curation, bank)

    day, reports, simulated = forecast()
    result["first_blocked_date_before"] = day.isoformat() if day else None
    result["projected_days_before"] = len(reports) - int(day is not None)
    basis, target, gaps = (
        _priority(options, settings, evaluate, day, reports) if budget else ("OFFLINE", None, {})
    )
    if basis in {"OFFLINE", "JOURNAL_BLOCKED", "WEEK_RECORDED"}:
        result["status"] = basis
    else:
        result.update(target_date=target.isoformat(), priority=basis, artist_gaps=gaps)
        if basis != "WEEK":
            cache = CatalogCache(
                settings, generation, fresh_through=scheduled_publish_at(target).timestamp()
            )
            simulated = ()
        client = CatalogClient(settings, auth, request_budget=budget, max_retries=0)

        def shortlist():
            return prepare_refresh(
                options, settings, target, simulated, projection if basis == "WEEK" else cache, gaps
            )

        try:
            new = []
            # A one-attempt pass must be able to verify an existing lead. Otherwise
            # it would spend every pass searching and never make a track eligible.
            pending = shortlist() if budget == 1 and gaps else None
            # Optional history headroom can be unattainable until the next export.
            # Keep building discovery choices when all seven mixes already fit.
            search_gaps = gaps
            if basis == "SPARES" and not gaps.keys() & set(DISCOVERY_GROUPS):
                search_gaps = {}
            if not (pending and pending[0]) and (
                not search_gaps or search_gaps.keys() & set(DISCOVERY_GROUPS)
            ):
                genres = search_labels(manual, bank, recent, tracks, projection)
                new = expand(bank, manual, genres, heard, search_gaps, client)
                confirm()
                save_bank(settings, options.curation, bank)
                result["seeds_added"] = len(new)
            if (gaps or new) and client.requests_sent < budget:
                missing, curation, cooldowns = pending or shortlist()
                # Preserve proportional checks across short categories, including history.
                entries = {entry.track_id: entry for entry in missing}
                for entry in new:
                    entries.setdefault(entry.track_id, entry)
                batch = tuple(entries.values())[: budget - client.requests_sent]
                _, inventory = prepare_pool(
                    batch,
                    curation,
                    cooldowns,
                    cache,
                    client=client,
                    confirm_authorization=confirm,
                    skip_recent_history_tracks=True,
                    skip_recent_discovery_tracks=True,
                )
                result["batch_eligible_counts"] = inventory["eligible_counts"]
            result["status"] = "COMPLETED" if client.requests_sent else "NO_TARGETS"
        except CatalogBudgetExhausted:
            result["status"] = "BUDGET_REACHED"
        except SpotifyAPIError as error:
            result.update(
                status="SPOTIFY_STOPPED", spotify_http_status=error.status, reason=str(error)
            )
        result["catalog_http_attempts"] = client.requests_sent
        if client.requests_sent:
            day, reports, _ = forecast()
    result.update(
        projected_days=len(reports) - int(day is not None),
        first_blocked_date=day.isoformat() if day else None,
        next_artist_gaps=artist_gaps(reports[day]) if day else {},
        track_rechecks_needed=sum(
            report.get("track_rechecks_needed", 0) for report in reports.values()
        ),
    )
    return result
