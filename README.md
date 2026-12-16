# Spotify Chaos

[![Offline tests](https://github.com/Steve-G-Git/Spotify-Chaos/actions/workflows/tests.yml/badge.svg)](https://github.com/Steve-G-Git/Spotify-Chaos/actions/workflows/tests.yml)

Spotify Chaos is a Python CLI that builds a daily Spotify mix from your listening history and a curated discovery pool. It combines familiar tracks, rediscoveries, and new music while rotating artists and alternating genres. The optional Windows publisher targets **4:20 a.m. Mountain Time** and verifies the saved playlist on Spotify.

**Current version:** 0.42.0. You can try the planner offline with synthetic tracks. Daily publication uses local history, a curation file, and your Spotify authorization.

## A verified Windows run

When Windows Task Scheduler showed 3:20 a.m. as the next trigger, I checked the run log to see what the task actually did. The installer uses two triggers to handle daylight saving time, and the runner checks Denver time before publishing.

| Dec 16, 2026 (Mountain Time) | Log result |
| --- | --- |
| 3:20 a.m. | `SKIPPED`. The early trigger exited before doing Spotify work. |
| 4:20 a.m. | `VERIFIED`. The runner verified all 90 tracks and confirmed the playlist was saved to my library. |

The playlist ID in the 4:20 a.m. log matches the [Dec 16 Chaos Mix](https://open.spotify.com/playlist/2bSRIxOtT0Tu6GDIEWMrBG), where a separate Spotify readback confirmed 90 tracks. Task Scheduler's exit code alone could not tell me whether a run had skipped or published.

## Try it offline

Clone the repository and use Python 3.12 or 3.13, the versions covered by CI.

```sh
git clone https://github.com/Steve-G-Git/Spotify-Chaos.git
cd Spotify-Chaos
python -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.lock
.venv/bin/python -m pip install --no-deps -e .
.venv/bin/python -m spotify_chaos check
.venv/bin/python -m spotify_chaos playlist-dry-run
.venv/bin/python -m pytest -q
```

On Windows use `.\.venv\Scripts\python.exe` in place of `.venv/bin/python`. The synthetic dry run should report `VALIDATED`, at least 90 tracks, and `spotify_access: NOT_CONTACTED`. Tests use temporary data and mock Spotify responses.

## How it works

1. Import Spotify listening exports into local SQLite. Extended exports provide listening duration for familiarity scoring. The optional recent-playback sync supplements the history with observations.
2. Build a pool from favorites, rediscoveries, and curated discovery candidates. Verify track availability and full artist credits against Spotify. Apply exclusions, genre labels, and cooldowns.
3. Fill 90 required slots with 20 favorites, 26 rediscoveries, 35 adjacent discoveries, and 9 wildcards. Add up to 10 bonus tracks when the reserve can support them. Every credited artist can appear only once per mix, and neighboring tracks use different genres. By default, artists can return after four Denver dates and exact tracks after seven.
4. Save the ordered plan in a local publication journal before any Spotify playlist write. Read back the exact track order, playlist ownership, visibility, and library membership before reporting `VERIFIED`. The Denver date key supports recovery after interruption.

See [architecture](docs/architecture.md) for the code paths and [decision rules](docs/decision-rules.md) for scoring, exclusions, and cooldowns.

## Set up daily mixes

Follow [Windows setup](docs/windows-setup.md) to import your history and authorize catalog access. Then use [daily scheduling](docs/windows-daily-schedule.md) to preview with your own curation, register the publisher, and read its logs. The first live playlist test requires the owner's explicit approval. [Automatic growth](docs/automatic-growth.md) covers an optional background task for recent playback and catalog checks.

The Windows task runs on your PC. [GitHub Actions](https://github.com/Steve-G-Git/Spotify-Chaos/actions/workflows/tests.yml) runs offline tests and lint on Windows and Ubuntu with Python 3.12 and 3.13. See the [validation record](docs/validation.md) for release-specific results and Windows checks still to perform.

## Back up and restore

GitHub holds the source, installer scripts, example config, dependency lock, and tests. Keep the listening database, publication journal, curation, exports, and tokens in protected storage. The [backup and restore guide](docs/backup-and-restore.md) shows how to verify a Git backup and recover the Windows installation without losing the daily journal. See [security and private data](docs/security.md) before sharing logs or moving state.
