# Schedule a daily mix on Windows

Spotify Chaos uses Windows Task Scheduler to attempt one public mix
per Denver date, beginning at 04:20 America/Denver. It uses the Python virtual
environment, listening history, curation, and Spotify authorization on
your PC. Complete [Windows setup](windows-setup.md) first. Run the commands
below from your project folder. If you already use a different curation
file, set `$curation` to its path.

## Preview an unattended run

```powershell
$curation = '.\private\playlist-curation.public-labeled.toml'
$tomorrow = & .\.venv\Scripts\python.exe -c 'from datetime import timedelta; from spotify_chaos.clock import playlist_date; print(playlist_date() + timedelta(days=1))'
.\.venv\Scripts\python.exe -m spotify_chaos playlist-scheduled-run --preview --target-date $tomorrow --curation $curation
```

The preview warms the local catalog cache in bounded batches and validates
all 90 to 100 tracks. It leaves Spotify playlists alone. The
`--request-budget 0` option uses the existing catalog cache associated with
your saved catalog authorization. If the run reports `BLOCKED`, check
`diagnostic` and `stop_reason`.

| Result | First check |
| --- | --- |
| `diagnostic` asks for `SPOTIFY_CLIENT_ID` | [Set the client ID](windows-setup.md#3-register-your-spotify-app-if-using-catalog-commands) in the project’s `.env`. |
| `diagnostic` says the curation TOML cannot be read | Check that `$curation` points to the [curation file you prepared](windows-setup.md#5-prepare-curation-for-daily-mixes) and review its permissions and TOML syntax. |
| `diagnostic` lists the allowed curation tables | Compare the names of your top-level tables with the [curation template](../examples/playlist-curation.example.toml). |
| `diagnostic` says the history database cannot be opened | Run `history-status` and check the configured data directory and database permissions. |
| The stop reason reports a category or track shortfall | Use the eligible counts and category outcomes to find slots that need more verified tracks or genre labels. |

## Register the daily task

Once the preview reports `VALIDATED`, authorize public playlist publishing
on the same Spotify account. Run the authorization command on first setup
or when the existing public grant needs renewal.

```powershell
.\.venv\Scripts\python.exe -m spotify_chaos playlist-test-auth --public
```

Register the task with the same `$curation` used for preview.

```powershell
.\scripts\Install-ChaosDailyTask.ps1 -Curation $curation
```

The installer uses your current Windows account. It schedules the two UTC
times that correspond to 04:20 Denver in standard and daylight time. An
early trigger skips Spotify work, and the saved date key prevents a duplicate
playlist when a later trigger or a manual run checks the same date. Task
Scheduler can wake supported hardware and run missed triggers when available.
Keep Windows signed in. A locked screen is fine. A powered-off PC cannot run
the task while it is off. For signed-out operation, open the task's General
properties and choose **Run whether user is logged on or not**. Use your
Windows account password in Task Scheduler and keep **Do not store password**
unchecked so the task can use its network and local files.

```powershell
Get-ScheduledTaskInfo -TaskName 'Spotify Chaos Daily' |
    Select-Object NextRunTime, LastRunTime, LastTaskResult
```

`NextRunTime` is in Windows local time and can include the earlier UTC
trigger. The runner evaluates the Denver time itself. Each actual invocation
appends a summary to `data/scheduled-runs/YYYY-MM-DD.jsonl`, under the
configured data directory. `VERIFIED` with `profile_public: true`, `library_saved: true`, and
`verified_tracks` matching the planned count confirms the result. A journaled run is checked via
the existing recovery path. Explicit upload resumption stays manual.

Starting with Spotify Chaos 0.21.1, `started_at` and `finished_at` record
Denver timestamps for each run. When catalog refresh fails, the report can
include a Spotify error or another diagnostic. If the failed batch may have
filled part of the cache, the runner checks once more for a valid plan before
stopping. It makes no further catalog requests in that run.

Starting with 0.22.0, each batch targets categories with a shortfall and uses
cache entries across all categories. The default cap is 40 Spotify catalog
attempts per batch, with at most seven batches. The runner checks again for a
valid plan after each batch. Exact discovery recordings already on cooldown
skip catalog lookup. Spotify quota errors end the run. Spotify does not
publish a fixed development quota reset time in its quota documentation.

Starting with 0.23.0, scheduled runs prioritize likely cooldown-clear
favorites and rediscoveries before limiting the history candidates. The
ranking uses imported artist identities as a hint. Eligibility and the
final playlist check still use verified Spotify credits.

Starting with 0.24.0, exact discovery IDs on cooldown are skipped before
scanning a fixed-size candidate window. Curation can hold up to 4,096 seeds
per discovery category, giving the runner more options over multiple days.

Starting with 0.25.0, refresh batches account for distinct primary artists
when measuring how many choices each category has. When the counts meet
their targets and selection still fails, the runner tries categories with
the least room to spare first and records the planner's reason in the log.

Starting with 0.26.0, playable catalog results stay fresh for 48 hours and
other results expire in 24 hours. The discovery shortlist skips exact tracks
on cooldown, cached tracks known to be unavailable, and tracks with verified
credits that are blocked by an artist cooldown or exclusion. The refresh
targets jointly deficient categories when they share too few distinct
primary artists to reach their combined targets.

Starting with 0.27.0, the daily runner searches across the full local listening
history and the curated discovery seeds for fresh verified tracks with genre
labels. It favors distinct primary artists and keeps room in the shortlist
for uncached candidates. If exactly one category is tight and the planner
needs alternatives, its refresh batch can spend up to 12 of the existing
request allowance there. The runner still verifies each published mix.

Check the local reserve for the next seven Denver dates with a cache-only
forecast. The forecast carries forward the artist credits and tracks from
every simulated mix and stops at the first blocked date. It uses the cache
that is fresh at the time of the check.

```powershell
$tomorrow = & .\.venv\Scripts\python.exe -c 'from datetime import timedelta; from spotify_chaos.clock import playlist_date; print(playlist_date() + timedelta(days=1))'
.\.venv\Scripts\python.exe -m spotify_chaos playlist-daily-dry-run --target-date $tomorrow --days 7 --curation $curation --depth 3 --history-depth 12 --diversify-history --skip-blocked-discovery-tracks --prioritize-history-by-cooldown --use-catalog-reserve
```

Starting with 0.28.0, a reserve preview can warm extra choices after its
90-track mix validates. Set `--reserve-headroom 5` to aim for five extra
distinct eligible primary artists in each category. A total request budget
caps the sum across batches. The report shows whether the mix validates and
which categories still fall short of the reserve targets. The extra choices
are measured per category. The normal planner checks every artist credit and
genre sequence when it builds a full mix.

```powershell
.\.venv\Scripts\python.exe -m spotify_chaos playlist-scheduled-run --preview --target-date $tomorrow --curation $curation --reserve-headroom 5 --request-budget 12 --total-request-budget 32
```

The reserve uses previously verified credits and known genres to prioritize
expired results for rechecks. A track still needs a fresh playable result
to count as eligible. Set the total budget to zero to measure headroom using
only the current cache. Any positive budget stops on quota errors.

Starting with 0.29.0, the selector can switch from the ranked search to a
search that fills the most constrained categories first. Both searches
share the same candidate-check budget. Full artist credits, minimum category
counts, and genre sequencing still apply. If the selector exhausts the
shared budget, the scheduled run logs the stop reason and ends catalog
refresh for that run.

Starting with 0.30.0, the reserve gives unverified history tracks with genre
clues earlier catalog lookup slots. The morning report's
`unlabeled_primary_artist_counts` shows how many distinct new primary
artists in each category already have playable, cooldown-clear tracks
awaiting a genre label.

Starting with 0.31.0, a scheduled preview for tomorrow counts playable
entries only if they will still be fresh at 4:20 a.m. Denver time. The
preview prints this deadline as `catalog_fresh_through`. When cached
metadata suggests a mix that meets the category, artist, and genre rules,
the reserve prioritizes rechecking expired tracks in that mix. A track
must have a fresh playable result before it can enter the final plan.

Starting with 0.32.0, the preview also measures reserve targets across
combinations of categories. Overlapping primary artists count once toward
the combined targets, and `reserve_primary_artist_shortfalls` identifies
groups that still need distinct artists. The warmup can spend its existing
budget on those groups. During required preparation, a batch stops making
catalog requests as soon as fresh rechecks validate its proposed mix.
The morning run still checks the full plan before publication. A blocked
run that reaches a local request or batch limit also reports
`refresh_stop_reason` in the scheduled-run report.

## Rotation and reserve capacity in 0.41.0

After a December 1 mix, a credited artist can return on December 5.
The exact recording can return on December 8 if all its artists are clear.
A later appearance of the same artist can move that date. Existing
`--config` cooldown overrides still take precedence. Check the effective
values with `python -m spotify_chaos check` using the same config.

The 90-track base requires at least 360 distinct primary artists over four
consecutive mixes and 630 distinct recordings over seven. Shared credits,
genre conflicts, extra tracks and category minimums can increase these needs.
An offline audit never observes new listens. It can temporarily run short
while it simulates the first several days of cooldowns against the same bank.
Actual listening enters via [history imports](history-import.md#scheduled-history-inbox).
New qualifying plays can move a rediscovery to favorites. An exact ID seen
in history leaves discovery eligibility even if it has too few qualifying
plays to be familiar. Keep adding new discovery seeds to replace those IDs.

## Audit the candidate bank

Starting with 0.33.0, the reserve audit tests the local candidate bank
over seven Denver dates by default. This spans the default track cooldown.
Use `--days 30` for a longer projection. Every simulated mix carries its selected tracks and artist
credits into the next day's cooldown calculation. The audit uses the
previously playable entries in the local cache and makes zero Spotify
requests.

```powershell
.\.venv\Scripts\python.exe -m spotify_chaos playlist-reserve-audit --curation $curation --days 7
```

Each day reports `distinct_primary_artist_count` across all categories and
`minimum_artist_shortfall`, the remaining gap to 90 unique primary artists.
The latter is a lower bound. For example, 28, 14, 26 and 12 disjoint artists
give 80 overall, but the mix still needs 12 more rediscovery artists and 9
more adjacent artists. Check `primary_artist_shortfalls` for category gaps.

`projected_days` reports how many mixes the audit could construct.
`first_blocked_date` and that day's category counts show where to expand
the bank. `track_rechecks_needed` counts selected tracks whose stored
playable results would expire by their morning deadlines or have already
expired. Future dates use the current listening and catalog evidence.
The projection follows one sequence of mixes and cannot guarantee future
availability, alternate sequences, or Spotify quota. The daily publisher
requires fresh catalog evidence for each actual mix.

## Rank and refill adjacent discoveries

Starting with 0.34.0, Chaos uses qualifying plays in the imported history
and the local genre labels to prioritize unchecked adjacent-discovery
tracks. It gives each artist a bounded contribution and uses a small map
of related genres, such as alternative rock and grunge. It keeps room for
other styles in the shortlist. The ranking runs locally, and it draws
candidates from the existing curation lists. The publisher verifies
availability and artist credits before an actual mix can use a candidate.

The refill helper checks up to 10 untried candidates at a time in the
categories that lack distinct artists. It recomputes the week after each
batch and moves to the next shortage. Each run defaults to **40 catalog
attempts total**, including retries. It can refresh the catalog cache and
OAuth token. It never creates playlists. Use the same curation file and
optional `--config` as the morning task.

```powershell
.\.venv\Scripts\python.exe .\scripts\Refill-DiscoveryReserve.py --curation $curation --batch-size 10 --request-budget 40
```

`WEEK_PROJECTED` means all seven dates have a plan or matching verified
history. `REQUEST_BUDGET_REACHED` leaves the new results in the cache.
`NO_UNCHECKED_CANDIDATES` means more retries on that pool would waste
requests. Check `unlabeled_primary_artist_counts`, add missing genre labels,
import listening history or expand the relevant discovery list.
`NO_TARGETED_ARTIST_SHORTFALL` means the stop has another cause.
An authorization or Spotify error stops the loop. Respect quota stops.
The scheduled runner also rechecks each refresh batch and continues through
new candidates even when the current shortlist alone cannot cover the gap.

## Warm the reserve on demand

Use the same curation file as the daily task. This preview targets tomorrow's
Denver date and uses up to 32 catalog attempts to validate the mix and look
for up to five spare artists per category.

```powershell
$tomorrow = & .\.venv\Scripts\python.exe -c 'from datetime import timedelta; from spotify_chaos.clock import playlist_date; print(playlist_date() + timedelta(days=1))'
.\.venv\Scripts\python.exe -m spotify_chaos playlist-scheduled-run --preview --target-date $tomorrow --curation $curation --reserve-headroom 5 --request-budget 12 --total-request-budget 32
```

For automatic reserve growth from a fresh checkout, use the supported
[Windows growth task](automatic-growth.md). It can coexist with an existing
evening warmup installation.

When the eligible pool is short, the runner records `BLOCKED` and publishes
only after a later validated plan. The cache refresh checks existing
candidates. For recurring mixes, keep adding discovery seeds and filling
missing artist genres as cooldowns use up the current pool. Spotify
authorization can also expire. Use `auth` for catalog access and
`playlist-test-auth --public` for public publication access when either needs
renewal. Tokens and history stay in the local project.

To pause scheduled runs, use `Disable-ScheduledTask -TaskName 'Spotify Chaos Daily'`.
