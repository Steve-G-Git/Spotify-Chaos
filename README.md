# Spotify Chaos 2.0

Spotify Chaos builds a daily mix of **90 to 100 tracks** for 04:20 America/Denver.

**Current milestone (0.42.0).** The optional [automatic growth task](docs/automatic-growth.md) checks recent playback, finds additional songs by genre, and targets artist shortages before the next daily mix. Spotify reports when a track played. Extended exports still provide the listening duration required for favorites and rediscoveries.

Artists can return after four Denver dates and exact tracks after seven by default. The [reserve refill](docs/windows-daily-schedule.md#rank-and-refill-adjacent-discoveries) checks another batch when a category runs short. Scheduled runs can pick up [new listening exports](docs/history-import.md#scheduled-history-inbox) from a private folder.

The database is now **schema version 2**, adding artist-credit snapshots for Chaos appearances while preserving existing listening history. **Back up an existing database locally before running `history-init` to migrate it.** The new `history-backup` command creates a consistent SQLite backup without overwriting a destination or changing the source. Dependencies are unchanged. Profiles and assessments remain read-only and use no OAuth or Spotify requests.

The first live playlist test requires the owner's explicit approval. Automated tests use mocks and synthetic local history. Imported metadata, including a Spotify URI, is not independent catalog verification.

For 0.4.0, the owner reported 460 passing tests and three expected POSIX permission skips on Windows/Python 3.13.17. The backup, migration to schema 2, history status, and history assessment also completed on Windows. See the [validation record](docs/validation.md) for release-specific checks.

## Quick start

Python 3.12 or newer is required. From this directory:

```sh
python -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.lock
.venv/bin/python -m pip install --no-deps -e .
```

Then check the installation:

```sh
.venv/bin/python -m spotify_chaos check
.venv/bin/python -m pytest -q
```

Windows commands and dashboard setup are in [Windows setup](docs/windows-setup.md). The offline `check` command does not need Spotify credentials and does not contact Spotify.

`requirements-dev.lock` records the exact dependency versions tested for this milestone. To reproduce them, install it first with `python -m pip install -r requirements-dev.lock`, then run `python -m pip install --no-deps -e .`. Refresh and retest this file when upgrading dependencies.

To authorize and make a read-only catalog request after setting up your own Spotify app:

```sh
.venv/bin/python -m spotify_chaos auth
.venv/bin/python -m spotify_chaos catalog-check --query 'artist:Heilung' --limit 5
```

OAuth uses Authorization Code with PKCE. It needs a client ID and does not need a client secret. Read-only commands request no playlist-write scopes. Spotify currently limits new development-mode apps to a Premium app owner and allowlisted users; refresh tokens require reauthorization after six months. Read the [API review](docs/spotify-api-review.md) before API work.

## Local history

For a new installation, create and inspect the default database. Existing installations must first follow the backup and migration steps in [Windows setup](docs/windows-setup.md).

```sh
.venv/bin/python -m spotify_chaos history-init
.venv/bin/python -m spotify_chaos history-status
```

The database defaults to `data/history.sqlite3`, or `CHAOS_DATA_DIR/history.sqlite3` when configured. Every history command accepts `--database PATH` after its command name. SQLite comes with Python; Phase 2 adds no third-party dependency.

Import existing Spotify JSON files or a folder containing them:

```sh
.venv/bin/python -m spotify_chaos history-import '/path/to/Streaming_History_Audio_0.json'
```

History commands do not use authorization or contact Spotify. Imports skip excluded artists and identifiable non-music records, avoid adding the same events again, and roll back the whole requested batch if a file is malformed. Each database uses standard or extended music records until their different timestamp precision can be reconciled safely. Prefer extended history when available.

Read [History imports](docs/history-import.md) before importing private data. Imported plays are raw evidence. Evidence scoring is now available; collaborator verification, catalog reconciliation, and reliable preference interpretation remain separate requirements.

## Profile existing history

Run the default counts-only profile:

```sh
.venv/bin/python -m spotify_chaos history-profile
```

With default configuration, the profile uses today in America/Denver, a 90-day recent window ending on that local date, and a minimum duration of 30 seconds. An explicit configuration file can change the window and threshold; command flags override those settings. The selected date is included. Counts distinguish qualifying listens from shorter or zero-duration records. Current exclusions are reapplied, and Chaos appearances never become listening evidence.

Default output contains counts and settings suitable for troubleshooting. Optional `--details` output includes private artist and track metadata and should stay local. Duration alone does not prove track completion, liking, or a familiarity category. Read [History profiles](docs/history-profile.md) for date boundaries, options, and interpretation.

## Assess familiarity evidence and cooldowns

After backing up and migrating an existing database, run:

```sh
.venv/bin/python -m spotify_chaos history-assess
```

The default assessment includes listening through today in Denver and checks cooldowns for the following date. It reports bounded 0 through 100 evidence scores and five evidence buckets. Scores describe recorded plays, distinct listening dates, and recency; they are not probabilities or measures of liking.

Cooldowns use persisted Chaos appearances, including planned and uncertain outcomes. Ordinary listening does not reset them. Artist and track windows default to 4 and 7 Denver date boundaries. Same-day and yesterday exact-track bans and the absolute artist exclusion remain active even when configurable windows are zero.

Imported tracks currently have provisional primary artist credits only, so their assessment can report `UNKNOWN` even when no known history block exists. `known_history_clear_tracks` is a separate diagnostic count. A `CLEAR` cooldown result does not establish catalog availability or final selection eligibility. Read [Decision rules](docs/decision-rules.md) for formulas, configuration, credit uncertainty, and backup/migration details.

## Configuration

For API commands, copy `.env.example` to `.env` if one does not already exist, then edit your client ID locally. Keep `.env` local. History commands need no client ID. Existing Spotify and data environment settings override their TOML settings; the `.env` loader does not overwrite existing shell variables. Decision-rule flags override an explicitly selected TOML file, which overrides rule defaults.

```toml
# config.toml
[spotify]
redirect_uri = "http://127.0.0.1:8765/callback"
# market = "US" # Optional ISO country code, not inferred from your timezone.

[chaos]
data_dir = "data"
token_path = "data/token.json"
log_level = "INFO"

[exclusions]
artists = ["Blue October"]
artist_ids = []

[familiarity]
min_listen_seconds = 30
recent_days = 90
min_qualifying_plays = 3
min_qualifying_days = 2
min_recent_plays = 1

[cooldowns]
artist_days = 4
track_days = 7
```

Use a custom file explicitly:

```sh
python -m spotify_chaos --env-file .env --config config.toml check
```

The configuration file is not loaded automatically. Pass `--config config.toml` before `history-profile` or `history-assess` to use its rule settings. Rule sections reject unknown keys, booleans, strings, and values outside their allowed integer ranges.

Blue October is always excluded, even if omitted from this file. Additional excluded names and Spotify artist IDs can be configured. Both history parsing and storage enforce exclusions. The planner checks all verified artist credits, including collaborators omitted from exports. A Chaos appearance alone does not establish genuine listening familiarity.

## Project layout

- `src/spotify_chaos/`: configuration, dates, logging, authentication, catalog access, history imports, SQLite storage, profiles, evidence scores, cooldowns, and CLI.
- `tests/`: offline automated tests, including mocked HTTP behavior.
- `docs/`: setup, API evidence, security, architecture, and staged delivery plan.
- `data/`: local tokens and the private history database; ignored by Git.

## Daily mix rules

The first 90 seats require 20 favorites, 26 rediscoveries, 35 adjacent discoveries and 9 wildcards. The planner protects additional full mixes before adding up to 10 bonus tracks from the surplus. Spotify accepts at most 100 tracks in the single upload used here. All tracks need a known genre, verified credits and playability. A credited artist can appear only once and neighboring songs need different genres.

A new publication counts as verified only when Spotify returns the full intended sequence, expected visibility, ownership and library membership. The daily journal protects against duplicate uploads. See [daily scheduling](docs/windows-daily-schedule.md).

## Next steps

1. Apply the public source update and run the offline tests using [Windows setup](docs/windows-setup.md).
2. Back up and migrate existing history, then use [Decision rules](docs/decision-rules.md) to inspect evidence and cooldown uncertainty. For a new database, first follow [History imports](docs/history-import.md).
3. Run a [reserve audit](docs/windows-daily-schedule.md#audit-the-candidate-bank) and fill any gaps before scheduling a mix.

Troubleshooting is included in the setup guide. Read [security](docs/security.md) before placing credentials or listening history on another machine.
