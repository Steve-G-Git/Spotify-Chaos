"""Cover next-morning catalog freshness even when the whole week projects."""

import json
from dataclasses import asdict
from datetime import date
from functools import partial
from unittest.mock import Mock

import pytest
from test_catalog import response
from test_history_import import extended, write_history

from spotify_chaos import cli, growth
from spotify_chaos.catalog import Artist, CatalogTrack, TrackLookup
from spotify_chaos.catalog_verification import CatalogCache
from spotify_chaos.config import Settings
from spotify_chaos.history import HistoryStore
from spotify_chaos.playlist_plan import CATEGORY_TARGETS
from spotify_chaos.playlist_schedule import scheduled_publish_at


@pytest.mark.parametrize(("favorite_spares", "priority"), [(0, "MORNING"), (5, "SPARES")])
def test_projected_week_refreshes_expiring_favorite(
    tmp_path, monkeypatch, favorite_spares, priority
):
    start = date(2026, 12, 16)
    deadline = scheduled_publish_at(start).timestamp()
    settings = Settings(client_id="fixture", data_dir=tmp_path)
    auth = Mock()
    auth.authorization_generation.return_value = 123
    monkeypatch.setattr(cli, "AuthManager", lambda _: auth)
    # The first favorite is fresh now but will expire an hour before publication.
    cache_factory = partial(CatalogCache, clock=lambda: deadline - 8 * 3600)
    for module in (cli, growth):
        monkeypatch.setattr(module, "CatalogCache", cache_factory)
    fresh = cache_factory(settings, 123)
    expiring = CatalogCache(settings, 123, clock=lambda: deadline - 49 * 3600)
    morning = cache_factory(settings, 123, fresh_through=deadline)

    genres = []
    discoveries = {"adjacent_discoveries": [], "wildcards": []}
    history = []
    for category, target in CATEGORY_TARGETS.items():
        spares = favorite_spares if category == "favorites" else 5
        for position in range(target + spares):
            index = len(genres)
            key = f"T{index:021}"
            artist = Artist(f"A{index:021}", f"Artist {index}")
            track = CatalogTrack(key, f"spotify:track:{key}", f"Track {index}", (artist,))
            genres.append(f'{key} = "genre{index % 4}"')
            if category == "favorites" and position == 0:
                first = track
                expiring.write(key, TrackLookup("PLAYABLE", track))
            else:
                fresh.write(key, TrackLookup("PLAYABLE", track))
            if category in discoveries:
                discoveries[category].append(key)
            else:
                month = 11 if category == "favorites" else 1
                history.extend(
                    extended(
                        ts=f"2026-{month:02}-{day:02}T18:20:35Z",
                        master_metadata_track_name=track.name,
                        master_metadata_album_artist_name=artist.name,
                        spotify_track_uri=track.uri,
                    )
                    for day in (5, 6, 7)
                )
    path = tmp_path / "curation.toml"
    path.write_text(
        "[discoveries]\n"
        + "\n".join(f"{key} = {json.dumps(ids)}" for key, ids in discoveries.items())
        + "\n[track_genres]\n"
        + "\n".join(genres),
        encoding="utf-8",
    )
    with HistoryStore(tmp_path / "history.sqlite3", settings) as store:
        store.initialize()
        store.import_history([cli.parse_history_file(write_history(tmp_path, history), settings)])

    assert fresh.read(first.id) is not None
    assert morning.read(first.id) is None
    get = Mock(
        return_value=response(
            body=asdict(first)
            | {"type": "track", "is_playable": True, "artists": [asdict(first.artists[0])]}
        )
    )
    monkeypatch.setattr("requests.Session.get", get)
    options = cli.parser().parse_args(["playlist-reserve-audit", "--curation", str(path)])

    def evaluate(args, settings, day, simulated):
        # Use the real audit and strict planner on the first date only.
        if day == start:
            return cli._evaluate_daily_dry_run(args, settings, day, simulated)
        assert args.command == "playlist-reserve-audit"
        return {"status": "VALIDATED"}, ()

    report = growth.grow(
        settings,
        options,
        start,
        auth=auth,
        budget=1,
        sync=False,
        evaluate=evaluate,
        verified_count=cli._forecast_verified_count,
    )

    assert report["projected_days_before"] == report["projected_days"] == 7
    assert report["priority"] == priority
    assert report["artist_gaps"] == {"favorites": 1}
    assert report["catalog_http_attempts"] == get.call_count == 1
    assert get.call_args.args[0].endswith(f"/tracks/{first.id}")
    assert morning.read(first.id) == TrackLookup("PLAYABLE", first)
    assert report["playlist_created"] is False
