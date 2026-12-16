# Spotify Chaos

[![Offline tests](https://github.com/Steve-G-Git/Spotify-Chaos/actions/workflows/tests.yml/badge.svg)](https://github.com/Steve-G-Git/Spotify-Chaos/actions/workflows/tests.yml)

Spotify Chaos is a Python CLI that builds a daily Spotify mix from your listening history and a curated discovery pool. It combines familiar tracks, rediscoveries, and new music while rotating artists and alternating genres. The optional Windows publisher targets **4:20 a.m. Mountain Time** and verifies the saved playlist on Spotify.

**Latest release:** [v0.42.0](https://github.com/Steve-G-Git/Spotify-Chaos/releases/tag/v0.42.0). You can try the planner offline with synthetic tracks. Daily publication uses local history, a curation file, and your Spotify authorization.

## A verified Windows run

I noticed that Task Scheduler listed 3:20 a.m. as the next run, even though I expected the daily mix at 4:20 a.m. I checked the task with `Get-ScheduledTaskInfo`, then read the Denver-dated log in `data/scheduled-runs/`. The task returned exit code 0, so I used the log to tell a normal skip from a successful publish.

| Dec 16, 2026 (Mountain Time) | What the log showed |
| --- | --- |
| 3:20 a.m. | `SKIPPED`. The early trigger exited before contacting Spotify. |
| 4:20 a.m. | `VERIFIED`. The runner verified all 90 tracks and reported `library_saved: true`. |

The installer uses two UTC triggers for daylight saving time. The runner checks the Denver clock before publishing. The logged playlist ID matched the [Dec 16 Chaos Mix](https://open.spotify.com/playlist/2bSRIxOtT0Tu6GDIEWMrBG), and a separate Spotify readback confirmed the 90 tracks. The [scheduler tests](tests/test_playlist_schedule.py) cover both the early skip and rejection of a track count that does not match the plan.

### Reproduce a recovery offline

The [recovery test](tests/test_publication_recovery.py#L148) simulates Spotify saving a playlist and the save response getting lost. The first run reports `PARTIAL`. On retry, the journal identifies the existing playlist and read-only requests confirm its 90 tracks and library membership. The test checks that recovery sends only read requests.

After [setting up the offline demo](#run-the-demo-locally), run this in PowerShell.

```powershell
& $chaosPython -m pytest -q tests/test_publication_recovery.py::test_committed_save_with_lost_response_recovers_by_full_readback
```

## See the offline demo

This is the output of `playlist-dry-run` on a fresh checkout. It validates a synthetic mix with no Spotify account or listening export required.

```json
{
  "mode": "SYNTHETIC_PLAYLIST_DRY_RUN",
  "status": "VALIDATED",
  "track_count": 90,
  "category_counts": {
    "favorites": 20,
    "rediscoveries": 26,
    "adjacent_discoveries": 35,
    "wildcards": 9
  },
  "spotify_access": "NOT_CONTACTED",
  "playlist_created": false
}
```

## Run the demo locally

Use Git and Python 3.12 or 3.13. On Windows, run this in PowerShell.

```powershell
git clone https://github.com/Steve-G-Git/Spotify-Chaos.git
Set-Location Spotify-Chaos
py -3.13 -m venv .venv
$chaosPython = '.\.venv\Scripts\python.exe'
& $chaosPython -m pip install -r requirements-dev.lock
& $chaosPython -m pip install --no-deps -e .
& $chaosPython -m spotify_chaos playlist-dry-run
```

Use `py -3.12` if you have Python 3.12. To run the full offline test suite, use `& $chaosPython -m pytest -q`.

<details>
<summary>Linux and macOS commands</summary>

```sh
git clone https://github.com/Steve-G-Git/Spotify-Chaos.git
cd Spotify-Chaos
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.lock
.venv/bin/python -m pip install --no-deps -e .
.venv/bin/python -m spotify_chaos playlist-dry-run
```

To run the full offline test suite, use `.venv/bin/python -m pytest -q`.

</details>

## How it works

1. Import Spotify listening exports into local SQLite. Extended exports provide listening duration for familiarity scoring. The optional recent-playback sync supplements the history with observations.
2. Build a pool from favorites, rediscoveries, and curated discovery candidates. Verify track availability and full artist credits against Spotify. Apply exclusions, genre labels, and cooldowns.
3. Fill 90 required slots with 20 favorites, 26 rediscoveries, 35 adjacent discoveries, and 9 wildcards. Add up to 10 bonus tracks when the reserve can support them. Every credited artist can appear only once per mix, and neighboring tracks use different genres. By default, artists can return after four Denver dates and exact tracks after seven.
4. Save the ordered plan in a local publication journal before any Spotify playlist write. Read back the exact track order, playlist ownership, visibility, and library membership before reporting `VERIFIED`. The Denver date key supports recovery after interruption.

See [architecture](docs/architecture.md) for the code paths and [decision rules](docs/decision-rules.md) for scoring, exclusions, and cooldowns.

## Set up daily mixes

Follow [Windows setup](docs/windows-setup.md) to import your history, authorize catalog access, and create your private curation file from the example. Then follow [daily scheduling](docs/windows-daily-schedule.md) to preview with that file, authorize public playlist publishing, register the task, and check its run log. [Automatic growth](docs/automatic-growth.md) covers an optional background task for recent playback and catalog checks.

The Windows task runs on your PC. [GitHub Actions](https://github.com/Steve-G-Git/Spotify-Chaos/actions/workflows/tests.yml) runs offline tests and lint on Windows and Ubuntu with Python 3.12 and 3.13. See the [validation record](docs/validation.md) for release-specific results and Windows checks still to perform.

## Back up and restore

GitHub holds the source, installer scripts, example config, dependency lock, and tests. Keep the listening database, publication journal, curation, exports, and tokens in protected storage. The [backup and restore guide](docs/backup-and-restore.md) shows how to verify a Git backup and recover the Windows installation without losing the daily journal. See [security and private data](docs/security.md) before sharing logs or moving state.
