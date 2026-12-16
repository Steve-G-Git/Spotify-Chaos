# Grow the playlist reserve on Windows

Version 0.42.0 adds an optional read-only Spotify task. It collects recent
playback, finds discovery candidates, and checks the reserve for the next
seven Denver dates. It never creates a playlist or changes either existing
task. The default artist and exact recording cooldowns remain four and
seven Denver dates.

## Try one pass

Use PowerShell in the project directory. These steps assume your daily
publisher already has a working catalog authorization, history database,
and curation file. Substitute the same curation file as the daily publisher
if your path differs.

```powershell
git pull --ff-only origin main
.\.venv\Scripts\python.exe -m pip install --no-deps -e .
.\.venv\Scripts\python.exe -m spotify_chaos --version
.\.venv\Scripts\python.exe -m pytest -q
```

Check for version `0.42.0` and passing tests. The following forecast uses
local files only and leaves them unchanged.

```powershell
$curation = '.\private\playlist-curation.public-labeled.toml'
.\.venv\Scripts\python.exe -m spotify_chaos playlist-grow --curation $curation --request-budget 0
```

To include recent playback, authorize the **same Spotify account** you use
for the daily playlist. The browser asks for `user-read-recently-played`.
This grant has a separate local token. Existing catalog and playlist tokens
stay in place.

```powershell
.\.venv\Scripts\python.exe -m spotify_chaos recent-auth
.\.venv\Scripts\python.exe -m spotify_chaos playlist-grow --curation $curation --request-budget 10
```

The growth command already includes a sync. To collect observations alone,
run `.\.venv\Scripts\python.exe -m spotify_chaos history-sync`. To expand
using only existing listening evidence, add `--skip-sync` to a growth pass.
That option still allows catalog requests within the chosen budget.

## Read the result

| Field | Meaning |
| --- | --- |
| `observations.observations_added` | New playback records. Replaying the same response adds zero. |
| `seeds_added` | New discovery candidates found by genre search. They must still pass exact verification. |
| `artist_labels_added` | Newly inferred artist labels from your own tagged tracks with verified primary credits. |
| `priority` | `MORNING` covers expiring evidence, `WEEK` targets a projected shortage, `SPARES` aims for five extra artists per category, and `DISCOVERY` adds variety when those needs are met. |
| `artist_gaps` | Number of additional artists sought in the targeted categories. |
| `projected_days` and `first_blocked_date` | How far the forecast reached and the first date it could not cover. Seven and `null` mean a full week of coverage in this simulation. |
| `track_rechecks_needed` | Projected tracks that still need fresh evidence before their scheduled morning. |
| `playlist_created` | Always `false` for this command. |

`COMPLETED` means one batch ran. A shortage can remain. The next pass starts
from the saved results, so it can try more candidates. `NO_TARGETS` means
there were no usable checks for the current priority. A history shortage
may require another [extended listening export](history-import.md#scheduled-history-inbox).
A discovery shortage may need more genre labels in your curation file.
`BLOCKED`, `JOURNAL_BLOCKED` and `SPOTIFY_STOPPED` return exit code 2.
Check the report before retrying. Wait for quota recovery after HTTP 429.
Use `recent-auth` to renew recent playback access and `auth` for the catalog.

The default budget permits **10 catalog HTTP attempts** per pass, including
one optional genre search and any authorization retries. Playback sync
uses **up to five additional Spotify API reads**, including a profile
check on the first sync of each grant. OAuth token exchanges are separate.
A budget of zero disables both sync and catalog requests.

## Enable the optional task

The installer defaults to `private/playlist-curation.public-labeled.toml`,
the same file used in daily setup. Pass `-Curation` if you use another file.

After a successful manual pass, preview and register the task.

```powershell
.\scripts\Install-ChaosGrowthTask.ps1 -Curation $curation -WhatIf
.\scripts\Install-ChaosGrowthTask.ps1 -Curation $curation
Get-ScheduledTaskInfo -TaskName 'Spotify Chaos Growth' |
    Select-Object LastRunTime, NextRunTime, LastTaskResult
```

The task starts at the next odd hour at 35 minutes past local time and
repeats every two hours while signed in and awake. It skips missed runs
and avoids overlapping itself. It uses the project's .env settings, the
curation path passed to the installer, and a catalog budget of 10.
The existing evening warmup and 04:20 Denver publisher keep their schedules.

Check the last result under the configured data directory, which defaults
to `data`. To remove just the growth task, run the last command below
separately.

```powershell
Get-ChildItem .\data\growth-runs\*.jsonl |
    Sort-Object Name -Descending |
    Select-Object -First 1 |
    Get-Content -Tail 1 |
    ConvertFrom-Json
```

```powershell
.\scripts\Install-ChaosGrowthTask.ps1 -Curation $curation -Uninstall
```

## How the pool changes

- [Recently played](https://developer.spotify.com/documentation/web-api/reference/get-recently-played)
  supplies a timestamp and recording metadata. The duration field is the
  length of the song. Spotify omits the number of seconds actually heard.
  Each sync reads up to four pages of 50 items and stops at the previous
  observation boundary. Spotify may expose a shorter window. Long gaps
  between runs can leave missing plays.
- Chaos keeps each account's observations separate and deduplicates by
  timestamp and recording. A heard recording leaves the discovery pool
  through the applicable Denver cutoff. Known genres from recent plays
  guide adjacent searches. Adding a track to a Chaos mix starts cooldowns
  only. It contributes zero listens.
- Favorites and rediscoveries continue to use [imported history](history-import.md).
  The defaults require three qualifying plays across two dates with at
  least 30 seconds played each time. A qualifying play in the last 90 days
  places familiar tracks in favorites. Older familiar tracks can become
  rediscoveries.
- A [genre search](https://developer.spotify.com/documentation/web-api/reference/search)
  rotates through known styles and pages. Wildcards use genres from
  existing wildcard examples. The search filter is a genre hint for that
  recording only and requires a matching verified primary artist. Manual
  track and artist labels take priority. Conflicting manual track genres
  prevent automatic artist labeling. The task keeps up to 4,096 additional
  candidates per discovery category. It never rewrites the TOML file.
- Every selected recording still needs verified credits, playability,
  known genre, spacing, cooldowns, artist uniqueness and exclusions.
  A seven-day projection can use older playable results. The publisher
  checks fresh evidence before creating the actual mix. Daily eligibility
  can fall when cooldowns start, tracks move between categories, or
  cached verification expires.

Keep `recent-token.json`, `recent.sqlite3`, `discovery-v1` and `growth-runs`
private under the data directory. Use a separate data directory and token
paths for each account. Disabling the task stops automatic collection.
Existing local observations and candidates remain available to the planner.
