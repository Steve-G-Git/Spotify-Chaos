# Daily playlist dry run

The daily dry run validates a cached plan of 90 to 100 tracks for one date without making
Spotify requests. The default target is today's date in America/Denver. The
evidence cutoff is the preceding Denver calendar date. Run the command from
the project directory:

```powershell
.\.venv\Scripts\python.exe -m spotify_chaos playlist-daily-dry-run --curation .\private\playlist-curation.toml --target-date 2026-11-19
```

The default date applies when `--target-date` is omitted. The explicit date
above reproduces the previously verified November 19 plan if the cache is
still fresh. If the cache has expired, first refresh it with the existing
read-only `playlist-pool` catalog inventory command, then run this check again.

Use `--days 2` to simulate the target date and the following Denver date. Each
date uses evidence through the preceding Denver date. A validated first plan
contributes its complete track and artist appearances to the second day's
cooldown checks in memory. The simulation stops if a date is already recorded
in daily history or the journal, or if selection is blocked. Use
`--diversify-history` to test a pool that prioritizes more distinct imported
artists in the familiar categories. Warm the catalog cache for both dates with
matching pool options before testing.

On 0.27.0 and newer, use `--days 7` to check a full week against the cache
that is fresh now. The forecast carries all earlier simulated tracks and
their full artist credits into each date. The counts report how many dates
validated and identify the first blocked date. A leading date that already
has matching verified history counts as a recorded date. Future catalog
availability and actual Windows task starts need live verification.

On 0.20.0 and newer, set `--history-depth` to widen the favorites and
rediscoveries search. Pass the same value to `playlist-pool`, the dry run,
and `playlist-daily-publish` so they consider the same candidate window.

The report contains the proposed playlist name and journal key, such as
`daily:2026-11-19`. Changing the time or machine timezone does not change the
key for the same target Denver date. The command checks a separate local daily
journal. It reports `ALREADY_JOURNALED` for any existing intent for that date,
including partial or uncertain runs. The dry run does not reserve the key,
create the journal, change listening history, or publish anything.

Before live daily operation, the publisher must claim this same key and journal
before writing and record verified playlist appearances for cooldowns across
days. Catalog refresh and enough eligible discovery candidates are prerequisites
for repeated runs. See [Windows daily scheduling](windows-daily-schedule.md)
for recurring runs. Spotify's API profile visibility and desktop playlist
access remain separate checks.
