"""Compose evidence scores and cooldown checks without selecting or publishing."""

from collections import Counter
from dataclasses import asdict
from datetime import date

from .config import Settings
from .cooldowns import CooldownIndex
from .decision_models import ArtistIdentity, TrackIdentity
from .decision_rules import CooldownPolicy, FamiliarityPolicy
from .familiarity import score_history
from .history import HistoryStore
from .history_models import HistoryError

_NOTES = (
    "Scores rank observed listening evidence; they are not probabilities, liking, "
    "completed-play judgments, or final playlist categories.",
    "Artist and track familiarity are scored independently. Chaos appearances never "
    "increase either score.",
    "Cooldowns use recorded Chaos appearances, including plans and uncertain outcomes, "
    "not ordinary listening. Windows use Denver date differences.",
    "Same-day and yesterday exact-track bans remain active even when configurable "
    "cooldown windows are zero. Artist exclusions cannot be relaxed.",
    "Stored history tracks currently provide provisional primary credits only. "
    "Complete catalog artist credits are required before cooldown checks can be fully resolved.",
    "Known-history-clear counts do not imply complete metadata, catalog availability, "
    "selection eligibility, or publication approval.",
    "This report does not select 90 tracks, sequence genres, publish a playlist, "
    "or enable scheduling.",
)


def assess_history(
    store: HistoryStore,
    settings: Settings,
    *,
    as_of: date,
    target_date: date,
    familiarity: FamiliarityPolicy,
    cooldowns: CooldownPolicy,
    details: bool = False,
    limit: int = 10,
) -> dict:
    """Return shareable counts by default; private identities require details=True."""
    if type(as_of) is not date or type(target_date) is not date or target_date <= as_of:
        raise HistoryError("Assessment target-date must be a calendar date after as-of.")
    if type(details) is not bool or type(limit) is not int or not 1 <= limit <= 100:
        raise HistoryError("Assessment details must be boolean and limit an integer from 1 to 100.")
    if not isinstance(familiarity, FamiliarityPolicy) or not isinstance(cooldowns, CooldownPolicy):
        raise HistoryError("Assessment requires validated familiarity and cooldown policies.")
    scored = score_history(store, settings, as_of=as_of, policy=familiarity)
    appearances = tuple(store.iter_chaos_appearances())
    index = CooldownIndex(appearances, settings, target_date=target_date, policy=cooldowns)
    results = {}
    status_counts = {"CLEAR": 0, "BLOCKED": 0, "UNKNOWN": 0}
    block_reasons: Counter[str] = Counter()
    uncertainty_reasons: Counter[str] = Counter()
    known_clear = 0
    for track in scored.tracks:
        candidate = TrackIdentity(
            track_id=track.track_id,
            track_name=track.track_name,
            spotify_track_id=track.spotify_track_id,
            artists=(ArtistIdentity(track.artist_id, track.artist_name, track.spotify_artist_id),),
            catalog_verified=track.catalog_verified,
            # Exported album-artist metadata never establishes complete credits.
            credits_verified=False,
        )
        result = index.check(candidate)
        results[track.identity_id] = result
        status_counts[result.status] += 1
        known_clear += result.known_history_clear
        block_reasons.update(result.blocking_reasons)
        uncertainty_reasons.update(result.uncertainty_reasons)
    report = {
        "options": {
            "as_of": as_of.isoformat(),
            "target_date": target_date.isoformat(),
            "timezone": "America/Denver",
            "familiarity_policy": asdict(familiarity),
            "cooldown_policy": asdict(cooldowns),
            "details_included": details,
            "limit": limit,
        },
        "counts": scored.counts,
        "cooldowns": {
            "recorded_appearances": len(appearances),
            "appearances_after_target": sum(
                item.playlist_date > target_date for item in appearances
            ),
            "candidate_tracks_checked": len(scored.tracks),
            "status_counts": status_counts,
            "known_history_clear_tracks": known_clear,
            "known_blocked_tracks": len(scored.tracks) - known_clear,
            "blocking_reason_counts": dict(sorted(block_reasons.items())),
            "uncertainty_reason_counts": dict(sorted(uncertainty_reasons.items())),
        },
        "notes": list(_NOTES),
    }
    if details:

        def ranked(items):
            return sorted(
                items,
                key=lambda item: (
                    -item.score,
                    -item.qualifying_plays,
                    -item.qualifying_days,
                    item.identity_id,
                ),
            )[:limit]

        report["artist_evidence"] = [asdict(item) for item in ranked(scored.artists)]
        report["track_evidence"] = []
        for item in ranked(scored.tracks):
            result = results[item.identity_id]
            entry = asdict(item)
            entry["cooldown"] = {
                "status": result.status,
                "known_history_clear": result.known_history_clear,
                "blocking_reasons": list(result.blocking_reasons),
                "uncertainty_reasons": list(result.uncertainty_reasons),
                "not_before": result.not_before.isoformat() if result.not_before else None,
                "matches": list(result.matches),
            }
            report["track_evidence"].append(entry)
    return report
