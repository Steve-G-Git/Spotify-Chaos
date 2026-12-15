"""Synthetic checks for conservative, date-based Chaos cooldown decisions."""

from dataclasses import FrozenInstanceError, replace
from datetime import date, datetime, timedelta

import pytest

from spotify_chaos.config import Settings
from spotify_chaos.cooldowns import CooldownIndex, CooldownResult
from spotify_chaos.decision_models import ArtistIdentity, ChaosAppearance, TrackIdentity
from spotify_chaos.decision_rules import CooldownPolicy
from spotify_chaos.history_models import HistoryError

TARGET = date(2026, 11, 17)


def spotify_id(prefix, number):
    return f"{prefix}{number:021d}"


def artist(number=1, name=None, *, local=True, spotify=True):
    return ArtistIdentity(
        number if local else None,
        name or f"Invented Artist {number}",
        spotify_id("A", number) if spotify else None,
    )


def track(number=1, *, artists=None, local=True, spotify=True, complete=True, name=None):
    return TrackIdentity(
        number if local else None,
        name or f"Invented Track {number}",
        spotify_id("T", number) if spotify else None,
        (artist(),) if artists is None else artists,
        catalog_verified=False,
        credits_verified=complete,
    )


def appearance(day=TARGET, item=None, *, status="verified", run=1):
    return ChaosAppearance(run, day, status, track() if item is None else item)


def checked(candidate=None, appearances=(), *, target=TARGET, settings=None, **windows):
    index = CooldownIndex(
        appearances,
        Settings() if settings is None else settings,
        target_date=target,
        policy=CooldownPolicy(**windows),
    )
    return index.check(track() if candidate is None else candidate)


def test_verified_identity_with_empty_history_is_only_cooldown_clear():
    result = checked()
    assert isinstance(result, CooldownResult)
    assert result.status == "CLEAR"
    assert result.known_history_clear is True
    assert result.blocking_reasons == result.uncertainty_reasons == result.matches == ()
    assert result.not_before is None
    with pytest.raises(FrozenInstanceError):
        result.status = "BLOCKED"


@pytest.mark.parametrize("age", [0, 1])
def test_same_day_and_yesterday_exact_track_guards_survive_disabled_windows(age):
    played = TARGET - timedelta(days=age)
    result = checked(appearances=[appearance(played)], artist_days=0, track_days=0)
    reason = "SAME_DAY_TRACK" if age == 0 else "YESTERDAY_TRACK"
    assert result.status == "BLOCKED"
    assert result.known_history_clear is False
    assert result.blocking_reasons == (reason,)
    assert result.not_before == played + timedelta(days=2)


def test_disabled_windows_allow_two_days_old_track():
    result = checked(
        appearances=[appearance(TARGET - timedelta(days=2))], artist_days=0, track_days=0
    )
    assert result.status == "CLEAR"
    assert result.blocking_reasons == ()


def test_exact_track_precheck_only_uses_active_spotify_ids():
    index = CooldownIndex(
        [
            appearance(TARGET - timedelta(days=1), track(1)),
            appearance(TARGET - timedelta(days=2), track(2)),
            appearance(TARGET + timedelta(days=1), track(3)),
            appearance(TARGET, track(4, spotify=False)),
        ],
        Settings(),
        target_date=TARGET,
        policy=CooldownPolicy(artist_days=7, track_days=0),
    )
    assert index.is_track_blocked(spotify_id("T", 1))
    assert not any(index.is_track_blocked(spotify_id("T", number)) for number in (2, 3, 4))


@pytest.mark.parametrize("age,blocked", [(4, True), (6, True), (7, False), (8, False)])
def test_exact_track_window_has_inclusive_release_date(age, blocked):
    played = TARGET - timedelta(days=age)
    result = checked(appearances=[appearance(played)])
    assert result.status == ("BLOCKED" if blocked else "CLEAR")
    assert result.blocking_reasons == (("TRACK_COOLDOWN",) if blocked else ())
    assert result.not_before == (played + timedelta(days=7) if blocked else None)


@pytest.mark.parametrize("age,blocked", [(3, True), (4, False), (5, False)])
def test_artist_window_applies_across_distinct_recordings(age, blocked):
    played = TARGET - timedelta(days=age)
    result = checked(track(2), [appearance(played)])
    assert result.status == ("BLOCKED" if blocked else "CLEAR")
    assert ("ARTIST_COOLDOWN" in result.blocking_reasons) is blocked
    assert result.not_before == (played + timedelta(days=4) if blocked else None)


def test_artist_probe_respects_exact_ids_names_and_active_window():
    recent = appearance(TARGET - timedelta(days=1), track(1, artists=(artist(1),)))
    expired = appearance(TARGET - timedelta(days=7), track(2, artists=(artist(2),)))
    index = CooldownIndex(
        (recent, expired),
        Settings(),
        target_date=TARGET,
        policy=CooldownPolicy(artist_days=7, track_days=30),
    )
    assert index.is_artist_on_cooldown(artist(1, name="Different display name"))
    assert index.is_artist_on_cooldown(artist(1, local=False, spotify=False))
    assert not index.is_artist_on_cooldown(artist(3, name="Invented Artist 1"))
    assert not index.is_artist_on_cooldown(artist(2))


@pytest.mark.parametrize(
    "target,played",
    [
        (date(2025, 3, 10), date(2025, 3, 9)),
        (date(2025, 11, 3), date(2025, 11, 2)),
    ],
)
def test_hard_guard_uses_denver_calendar_dates_across_dst(target, played):
    result = checked(appearances=[appearance(played)], target=target, artist_days=0, track_days=0)
    assert result.blocking_reasons == ("YESTERDAY_TRACK",)
    assert result.not_before == played + timedelta(days=2)


def test_maximum_known_release_accounts_for_all_active_blocks():
    recent = appearance(TARGET - timedelta(days=1), run=1)
    older = appearance(TARGET - timedelta(days=6), track(2), run=2)
    result = checked(appearances=[recent, older], artist_days=40, track_days=30)
    assert result.blocking_reasons == ("YESTERDAY_TRACK", "TRACK_COOLDOWN", "ARTIST_COOLDOWN")
    assert result.not_before == TARGET - timedelta(days=1) + timedelta(days=40)


@pytest.mark.parametrize(
    "status", ["planned", "publishing", "verified", "partial", "blocked", "failed", "unverified"]
)
def test_every_persisted_run_status_counts_conservatively(status):
    result = checked(appearances=[appearance(status=status)], artist_days=0, track_days=0)
    assert result.status == "BLOCKED"
    assert result.blocking_reasons == ("SAME_DAY_TRACK",)
    assert any(match["run_status"] == status for match in result.matches)


def test_future_appearances_do_not_block_or_create_historical_credit_uncertainty():
    future = appearance(TARGET + timedelta(days=1), track(complete=False))
    result = checked(appearances=[future])
    assert result.status == "CLEAR"
    assert result.matches == ()
    assert result.uncertainty_reasons == ()


def test_future_appearance_is_still_validated_before_it_is_ignored():
    future = appearance(TARGET + timedelta(days=1), status="private-invalid-status")
    with pytest.raises(HistoryError) as error:
        checked(appearances=[future])
    assert "private-invalid-status" not in str(error.value)


@pytest.mark.parametrize(
    "candidate_artists,historical_artists",
    [
        ((artist(1), artist(2)), (artist(2),)),
        ((artist(1),), (artist(2), artist(1))),
    ],
)
def test_artist_cooldown_covers_primary_and_featured_credits(candidate_artists, historical_artists):
    candidate = track(2, artists=candidate_artists)
    past = track(1, artists=historical_artists)
    result = checked(candidate, [appearance(TARGET - timedelta(days=1), past)], track_days=0)
    assert result.blocking_reasons == ("ARTIST_COOLDOWN",)


@pytest.mark.parametrize("name", ["Blue October", "bLuE oCtObEr", "Ｂｌｕｅ　Ｏｃｔｏｂｅｒ"])
def test_absolute_exclusion_applies_to_featured_credits_and_normalized_names(name):
    candidate = track(2, artists=(artist(1), artist(2, name)))
    result = checked(
        candidate, artist_days=0, track_days=0, settings=Settings(excluded_artist_names=frozenset())
    )
    assert result.status == "BLOCKED"
    assert result.blocking_reasons == ("ABSOLUTE_EXCLUSION",)
    assert result.not_before is None


def test_current_artist_id_exclusion_applies_to_featured_credit():
    candidate = track(2, artists=(artist(1), artist(2)))
    settings = Settings(excluded_artist_ids=frozenset({spotify_id("A", 2)}))
    assert checked(candidate, settings=settings).blocking_reasons == ("ABSOLUTE_EXCLUSION",)


def test_distinct_known_artist_ids_do_not_merge_merely_because_names_match():
    candidate = track(2, artists=(artist(2, "Identical Artist Name"),))
    past = track(1, artists=(artist(1, "Identical Artist Name"),))
    assert checked(candidate, [appearance(TARGET, past)], track_days=0).status == "CLEAR"


def test_same_spotify_artist_matches_despite_different_local_id_and_name():
    historical_artist = artist(1, "Earlier Label")
    current_artist = replace(historical_artist, artist_id=2, artist_name="Current Label")
    candidate = track(2, artists=(current_artist,))
    past = track(1, artists=(historical_artist,))
    assert checked(candidate, [appearance(TARGET, past)], track_days=0).blocking_reasons == (
        "ARTIST_COOLDOWN",
    )


def test_missing_stable_artist_id_uses_conservative_normalized_name_match():
    candidate = track(
        2, artists=(artist(2, "  Ｓｙｎｔｈｅｔｉｃ   NAME ", spotify=False),), complete=False
    )
    past = track(1, artists=(artist(1, "synthetic name"),))
    result = checked(candidate, [appearance(TARGET, past)], track_days=0)
    assert result.status == "BLOCKED"
    assert result.blocking_reasons == ("ARTIST_COOLDOWN",)
    assert result.uncertainty_reasons == ("CANDIDATE_CREDITS_UNVERIFIED",)
    assert result.not_before is None


def test_shared_local_artist_id_matches_when_one_spotify_id_is_unknown():
    candidate = track(2, artists=(artist(1, "Current Alias", spotify=False),), complete=False)
    past = track(1, artists=(artist(1, "Earlier Alias"),))
    assert (
        "ARTIST_COOLDOWN"
        in checked(candidate, [appearance(TARGET, past)], track_days=0).blocking_reasons
    )


@pytest.mark.parametrize(
    "candidate",
    [
        track(2, name="Same Display Title"),
        track(2, name="Same Display Title - Remastered"),
    ],
)
def test_track_titles_do_not_merge_distinct_recordings(candidate):
    past = track(1, name="Same Display Title")
    assert checked(candidate, [appearance(TARGET, past)], artist_days=0).status == "CLEAR"


def test_same_spotify_track_matches_despite_different_local_identity():
    candidate = replace(track(), track_id=2, track_name="Renamed Recording")
    result = checked(candidate, [appearance()], artist_days=0, track_days=0)
    assert result.blocking_reasons == ("SAME_DAY_TRACK",)


def test_same_local_track_matches_when_spotify_id_is_unknown():
    candidate = track(spotify=False)
    result = checked(candidate, [appearance()], artist_days=0, track_days=0)
    assert result.blocking_reasons == ("SAME_DAY_TRACK",)


def test_unresolved_track_identity_is_unknown_without_title_based_exact_matches():
    candidate = track(local=False, spotify=False, name="Identical Display Title")
    past = track(name="Identical Display Title")
    result = checked(candidate, [appearance(TARGET, past)], artist_days=0, track_days=0)
    assert result.status == "UNKNOWN"
    assert result.known_history_clear is True
    assert result.blocking_reasons == ()
    assert result.uncertainty_reasons == ("TRACK_IDENTITY_UNRESOLVED",)
    assert result.not_before is None


def test_unverified_candidate_credits_remain_unknown_even_when_history_is_empty():
    result = checked(track(complete=False))
    assert result.status == "UNKNOWN"
    assert result.known_history_clear is True
    assert result.uncertainty_reasons == ("CANDIDATE_CREDITS_UNVERIFIED",)


def test_candidate_with_no_known_credits_can_be_described_without_fake_completeness():
    result = checked(track(artists=(), complete=False))
    assert result.status == "UNKNOWN"
    assert result.known_history_clear is True
    assert result.blocking_reasons == ()
    assert result.uncertainty_reasons == ("CANDIDATE_CREDITS_UNVERIFIED",)


def test_unresolved_exact_track_identity_still_reports_a_known_artist_block():
    candidate = track(local=False, spotify=False)
    result = checked(candidate, [appearance(TARGET - timedelta(days=1))])
    assert result.status == "BLOCKED"
    assert result.blocking_reasons == ("ARTIST_COOLDOWN",)
    assert result.uncertainty_reasons == ("TRACK_IDENTITY_UNRESOLVED",)
    assert result.not_before is None


def test_persisted_appearance_without_any_exact_track_identity_is_corrupt():
    unresolved = track(local=False, spotify=False)
    with pytest.raises(HistoryError):
        checked(appearances=[appearance(TARGET, unresolved)])


@pytest.mark.parametrize(
    "age,artist_days,unknown", [(0, 7, True), (6, 7, True), (7, 7, False), (0, 0, False)]
)
def test_unverified_historical_credits_only_uncertain_within_active_artist_window(
    age, artist_days, unknown
):
    past = track(1, artists=(artist(1),), complete=False)
    candidate = track(2, artists=(artist(2),))
    result = checked(
        candidate,
        [appearance(TARGET - timedelta(days=age), past)],
        artist_days=artist_days,
        track_days=0,
    )
    assert result.status == ("UNKNOWN" if unknown else "CLEAR")
    assert ("HISTORICAL_CREDITS_UNVERIFIED" in result.uncertainty_reasons) is unknown
    assert result.known_history_clear is True


def test_known_hard_block_takes_precedence_over_both_credit_uncertainties():
    past = track(complete=False)
    candidate = track(complete=False)
    result = checked(candidate, [appearance(TARGET - timedelta(days=1), past)])
    assert result.status == "BLOCKED"
    assert result.known_history_clear is False
    assert "YESTERDAY_TRACK" in result.blocking_reasons
    assert set(result.uncertainty_reasons) == {
        "CANDIDATE_CREDITS_UNVERIFIED",
        "HISTORICAL_CREDITS_UNVERIFIED",
    }
    assert result.not_before is None


def test_reasons_are_stable_unique_and_match_details_retain_provenance():
    history = [appearance(TARGET, run=2), appearance(TARGET - timedelta(days=1), run=1)]
    result = checked(appearances=history)
    assert result.blocking_reasons == (
        "SAME_DAY_TRACK",
        "YESTERDAY_TRACK",
        "TRACK_COOLDOWN",
        "ARTIST_COOLDOWN",
    )
    assert all(
        match["playlist_date"] in {TARGET.isoformat(), (TARGET - timedelta(days=1)).isoformat()}
        for match in result.matches
    )
    assert all(match["matched_by"] for match in result.matches)
    assert {match["reason"] for match in result.matches} == set(result.blocking_reasons)


@pytest.mark.parametrize(
    "duplicate",
    [
        (artist(1), artist(1)),
        (artist(1), replace(artist(1), artist_id=2)),
        (artist(1, spotify=False), artist(2, "INVENTED ARTIST 1", spotify=False)),
    ],
)
def test_duplicate_artist_references_are_invalid_instead_of_double_counted(duplicate):
    candidate = track(artists=duplicate, complete=False)
    with pytest.raises(HistoryError):
        checked(candidate)


@pytest.mark.parametrize(
    "candidate",
    [
        replace(track(), track_id=True),
        replace(track(), spotify_track_id="private-invalid-track-id"),
        replace(track(), track_name="private\x00invalid-title"),
        replace(track(), artists=()),
        track(artists=(artist(1, spotify=False),)),
    ],
)
def test_invalid_candidate_identity_errors_do_not_echo_private_values(candidate):
    with pytest.raises(HistoryError) as error:
        checked(candidate)
    assert "private" not in str(error.value)
    assert "Invented" not in str(error.value)


def test_conflicting_local_track_with_two_known_spotify_ids_is_corrupt():
    candidate = replace(track(), spotify_track_id=spotify_id("T", 2))
    with pytest.raises(HistoryError):
        checked(candidate, [appearance()])


def test_conflicting_local_artist_with_two_known_spotify_ids_is_corrupt():
    candidate = track(2, artists=(replace(artist(), spotify_artist_id=spotify_id("A", 2)),))
    with pytest.raises(HistoryError):
        checked(candidate, [appearance()])


def test_conflicting_history_identity_is_rejected_during_index_construction():
    other = replace(track(), spotify_track_id=spotify_id("T", 2))
    with pytest.raises(HistoryError):
        checked(
            appearances=[appearance(run=1), appearance(TARGET - timedelta(days=1), other, run=2)]
        )


@pytest.mark.parametrize("age", [0, 1])
def test_release_date_overflow_never_crashes_or_claims_a_release(age):
    target = date.max
    result = checked(appearances=[appearance(target - timedelta(days=age))], target=target)
    assert result.status == "BLOCKED"
    assert result.not_before is None


@pytest.mark.parametrize("target", [datetime(2026, 11, 17), "private-invalid-date", None])
def test_target_date_must_be_a_date_and_errors_are_safe(target):
    with pytest.raises(HistoryError) as error:
        checked(target=target)
    assert "private-invalid-date" not in str(error.value)


def test_appearance_iterable_is_consumed_once_for_repeated_candidate_checks():
    class Once:
        iterations = 0

        def __iter__(self):
            self.iterations += 1
            if self.iterations > 1:
                raise AssertionError("History must not be rescanned for every candidate")
            for number in range(1, 1001):
                yield appearance(TARGET - timedelta(days=40), track(number), run=number)

    history = Once()
    index = CooldownIndex(
        history, Settings(), target_date=TARGET, policy=CooldownPolicy(artist_days=0, track_days=30)
    )
    assert history.iterations == 1
    for number in range(1001, 1101):
        assert index.check(track(number)).status == "CLEAR"
    assert history.iterations == 1


def test_unmatched_candidates_do_not_reinspect_materialized_appearance_records(monkeypatch):
    original = ChaosAppearance.__getattribute__
    reads = 0

    def counted(appearance, name):
        nonlocal reads
        if name in {"track", "playlist_date", "playlist_run_id", "run_status"}:
            reads += 1
        return original(appearance, name)

    monkeypatch.setattr(ChaosAppearance, "__getattribute__", counted)
    history = [
        appearance(TARGET - timedelta(days=2), track(number), run=number)
        for number in range(1, 1001)
    ]
    index = CooldownIndex(
        history,
        Settings(),
        target_date=TARGET,
        policy=CooldownPolicy(artist_days=0, track_days=30),
    )
    assert reads > 0
    reads = 0
    for number in range(1001, 1101):
        assert index.check(track(number)).status == "CLEAR"
    assert reads == 0


def test_late_history_source_failure_is_sanitized_without_echoing_its_message():
    def broken_source():
        yield appearance(TARGET - timedelta(days=1))
        raise RuntimeError("private-history-source-path-and-value")

    with pytest.raises(HistoryError) as error:
        checked(appearances=broken_source())
    assert "private-history-source-path-and-value" not in str(error.value)
