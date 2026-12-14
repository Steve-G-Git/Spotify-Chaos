"""Deterministic evidence scores for genuine imported listening history.

Scores measure repeat counts, spread across Denver dates, and recent qualifying
plays. They are not probabilities, liking scores, or proof of completed songs.
Artist evidence and recording evidence are assessed independently. A caller
should hold the store's read-only snapshot across this assessment.

Points are min(40, 4 * qualifying plays), min(30, 6 * qualifying Denver dates),
and min(30, 6 * recent qualifying plays). The sum ranks evidence on a 0..100
scale. Configured count/day/recent requirements assign buckets independently
of that score; there is no hidden score threshold.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime

from .clock import DENVER
from .config import Settings
from .decision_rules import FamiliarityPolicy
from .errors import ConfigError
from .history import HistoryStore
from .history_models import HistoryError, ListeningEvidence
from .history_profile import build_history_profile, validate_listening_evidence

BUCKETS = (
    "no_qualifying_evidence",
    "limited_evidence",
    "recent_familiar_evidence",
    "older_familiar_evidence",
    "familiar_below_recent_minimum",
)


@dataclass(frozen=True)
class IdentityScore:
    identity_id: int
    kind: str
    artist_id: int
    artist_name: str
    spotify_artist_id: str | None
    track_id: int | None
    track_name: str | None
    spotify_track_id: str | None
    catalog_verified: bool
    score: int
    bucket: str
    qualifying_plays: int
    qualifying_days: int
    recent_qualifying_plays: int
    recent_qualifying_days: int
    short_events: int
    zero_duration_events: int
    last_any_listened: str | None
    last_qualifying: str | None
    components: dict[str, int]
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class ScoredHistory:
    options: dict
    counts: dict
    artists: tuple[IdentityScore, ...]
    tracks: tuple[IdentityScore, ...]


def _validated_policy(policy: FamiliarityPolicy) -> FamiliarityPolicy:
    if not isinstance(policy, FamiliarityPolicy):
        raise HistoryError("Familiarity scoring requires a valid evidence policy.")
    try:
        # Revalidate into an independent immutable value, rather than trusting
        # a caller who may have bypassed the frozen dataclass's constructor.
        return FamiliarityPolicy(
            min_listen_seconds=policy.min_listen_seconds,
            recent_days=policy.recent_days,
            min_qualifying_plays=policy.min_qualifying_plays,
            min_qualifying_days=policy.min_qualifying_days,
            min_recent_plays=policy.min_recent_plays,
        )
    except ConfigError:
        raise HistoryError("Familiarity scoring requires a valid evidence policy.") from None


@dataclass
class _Evidence:
    first: ListeningEvidence
    qualifying_plays: int = 0
    qualifying_dates: set[date] = field(default_factory=set)
    recent_qualifying_plays: int = 0
    recent_qualifying_dates: set[date] = field(default_factory=set)
    short_events: int = 0
    zero_duration_events: int = 0
    last_any_listened: str | None = None
    last_qualifying: str | None = None

    def record(self, row: ListeningEvidence, *, qualifying_date: date | None, recent: bool) -> None:
        if self.last_any_listened is None or row.ended_at > self.last_any_listened:
            self.last_any_listened = row.ended_at
        if qualifying_date is None:
            if row.ms_played == 0:
                self.zero_duration_events += 1
            else:
                self.short_events += 1
            return
        self.qualifying_plays += 1
        self.qualifying_dates.add(qualifying_date)
        if self.last_qualifying is None or row.ended_at > self.last_qualifying:
            self.last_qualifying = row.ended_at
        if recent:
            self.recent_qualifying_plays += 1
            self.recent_qualifying_dates.add(qualifying_date)


def _bucket(item: _Evidence, policy: FamiliarityPolicy) -> str:
    if item.qualifying_plays == 0:
        return "no_qualifying_evidence"
    if (
        item.qualifying_plays < policy.min_qualifying_plays
        or len(item.qualifying_dates) < policy.min_qualifying_days
    ):
        return "limited_evidence"
    if item.recent_qualifying_plays >= policy.min_recent_plays:
        return "recent_familiar_evidence"
    if item.recent_qualifying_plays == 0:
        return "older_familiar_evidence"
    return "familiar_below_recent_minimum"


def _reasons(
    item: _Evidence, policy: FamiliarityPolicy, bucket: str, components: dict[str, int]
) -> tuple[str, ...]:
    result = [
        f"Qualifying plays: {item.qualifying_plays}; qualifying Denver dates: "
        f"{len(item.qualifying_dates)}.",
        f"Recent qualifying plays: {item.recent_qualifying_plays}; recent qualifying Denver dates: "
        f"{len(item.recent_qualifying_dates)}.",
        f"Short events: {item.short_events}; zero-duration events: {item.zero_duration_events}. "
        f"Only durations of at least {policy.min_listen_seconds} seconds qualify.",
        f"Score components: repeat {components['repeat_points']}/40, "
        f"days {components['day_points']}/30, recent {components['recent_points']}/30.",
    ]
    if bucket == "no_qualifying_evidence":
        result.append("No stored event for this identity reached the duration threshold.")
    elif bucket == "limited_evidence":
        if item.qualifying_plays < policy.min_qualifying_plays:
            result.append(
                f"Qualifying plays are below the configured minimum of {policy.min_qualifying_plays}."
            )
        if len(item.qualifying_dates) < policy.min_qualifying_days:
            result.append(
                "Distinct qualifying Denver dates are below the configured minimum of "
                f"{policy.min_qualifying_days}."
            )
    elif bucket == "recent_familiar_evidence":
        result.append("Repeat, distinct-day, and recent-play evidence requirements are met.")
    elif bucket == "older_familiar_evidence":
        result.append(
            "Repeat and distinct-day requirements are met; there are no recent qualifying plays."
        )
    else:
        result.append(
            "Repeat and distinct-day requirements are met; recent qualifying plays are below "
            f"the configured minimum of {policy.min_recent_plays}."
        )
    result.append("This evidence score is not a probability, liking, or song-completion measure.")
    return tuple(result)


def _score(item: _Evidence, *, kind: str, policy: FamiliarityPolicy) -> IdentityScore:
    row = item.first
    components = {
        "repeat_points": min(40, 4 * item.qualifying_plays),
        "day_points": min(30, 6 * len(item.qualifying_dates)),
        "recent_points": min(30, 6 * item.recent_qualifying_plays),
    }
    bucket = _bucket(item, policy)
    artist = kind == "artist"
    return IdentityScore(
        identity_id=row.artist_id if artist else row.track_id,
        kind=kind,
        artist_id=row.artist_id,
        artist_name=row.artist_name,
        spotify_artist_id=row.spotify_artist_id,
        track_id=None if artist else row.track_id,
        track_name=None if artist else row.track_name,
        spotify_track_id=None if artist else row.spotify_track_id,
        catalog_verified=False if artist else row.catalog_verified,
        score=sum(components.values()),
        bucket=bucket,
        qualifying_plays=item.qualifying_plays,
        qualifying_days=len(item.qualifying_dates),
        recent_qualifying_plays=item.recent_qualifying_plays,
        recent_qualifying_days=len(item.recent_qualifying_dates),
        short_events=item.short_events,
        zero_duration_events=item.zero_duration_events,
        last_any_listened=item.last_any_listened,
        last_qualifying=item.last_qualifying,
        components=components,
        reasons=_reasons(item, policy, bucket, components),
    )


def score_history(
    store: HistoryStore,
    settings: Settings,
    *,
    as_of: date,
    policy: FamiliarityPolicy,
) -> ScoredHistory:
    """Score artist and track evidence independently within a held store snapshot.

    Profile validation and bounds are shared with ``history-profile``. A second
    scan counts distinct Denver dates, without treating repeated plays on one
    date as independent days or generated playlist appearances as listening.
    Names and Spotify IDs exist only in the returned typed identity details;
    callers can emit just ``options`` and ``counts`` for private summaries.
    """
    policy = _validated_policy(policy)
    profile = build_history_profile(
        store,
        settings,
        as_of=as_of,
        recent_days=policy.recent_days,
        min_listen_seconds=policy.min_listen_seconds,
    )
    options = {
        name: value
        for name, value in profile["options"].items()
        if name not in {"details_included", "limit"}
    }
    options.update(
        min_qualifying_plays=policy.min_qualifying_plays,
        min_qualifying_days=policy.min_qualifying_days,
        min_recent_plays=policy.min_recent_plays,
    )
    cutoff = datetime.fromisoformat(options["as_of_cutoff_utc"])
    recent_start = datetime.fromisoformat(options["recent_start_utc"])
    threshold_ms = policy.min_listen_seconds * 1000
    artists: dict[int, _Evidence] = {}
    tracks: dict[int, _Evidence] = {}
    for row in store.iter_listening_evidence():
        instant = validate_listening_evidence(row)
        if settings.is_excluded_artist(row.artist_name, row.spotify_artist_id) or instant >= cutoff:
            continue
        qualifying_date = None
        if row.ms_played >= threshold_ms:
            try:
                qualifying_date = instant.astimezone(DENVER).date()
            except (ValueError, OverflowError):
                raise HistoryError(
                    "Stored listening timestamps exceed the supported Denver calendar range."
                ) from None
        for local_id, identities in ((row.artist_id, artists), (row.track_id, tracks)):
            item = identities.get(local_id)
            if item is None:
                item = identities[local_id] = _Evidence(row)
            item.record(row, qualifying_date=qualifying_date, recent=instant >= recent_start)
    artist_scores = tuple(
        _score(artists[key], kind="artist", policy=policy) for key in sorted(artists)
    )
    track_scores = tuple(_score(tracks[key], kind="track", policy=policy) for key in sorted(tracks))
    counts = dict(profile["counts"])
    for kind, scores in (("artist", artist_scores), ("track", track_scores)):
        bucket_counts = dict.fromkeys(BUCKETS, 0)
        for score in scores:
            bucket_counts[score.bucket] += 1
        counts[f"{kind}_buckets"] = bucket_counts
    return ScoredHistory(options=options, counts=counts, artists=artist_scores, tracks=track_scores)
