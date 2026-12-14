# Profile existing listening history

Introduced in version 0.3.0, the history profile reports duration-qualified and recent listening already stored in SQLite. In the current 0.4.0 release it remains an offline inspection command; the separate [Decision rules](decision-rules.md) assessment adds evidence buckets and cooldown checks.

The command opens an existing database through a read-only snapshot. It does not create or migrate a database, change stored history or tokens, construct an OAuth flow, or contact Spotify. The current release requires schema version 2. Back up an existing schema version 1 database locally before migrating it with `history-init`, as described in [Windows setup](windows-setup.md). A missing, unrelated, older, or newer database is blocked instead of silently initialized or changed.

## Run a counts-only profile

In PowerShell, enter the project folder containing `pyproject.toml` and your existing `.venv`. Then run:

```powershell
.\.venv\Scripts\python.exe -m spotify_chaos history-profile
```

The default database is `CHAOS_DATA_DIR/history.sqlite3`, normally `data/history.sqlite3`. Use `--database PATH` after `history-profile` for a different existing database. Relative paths use the current PowerShell directory.

Default output contains aggregate counts and settings, with no artist or track names or IDs. This is the form intended for troubleshooting. The CLI reports `mode: HISTORY_PROFILE`, `spotify_access: NOT_CONTACTED`, and `playlist_created: false`.

## Options

| Option | Default | Meaning |
| --- | --- | --- |
| `--database PATH` | `CHAOS_DATA_DIR/history.sqlite3` | Select an existing application database |
| `--as-of YYYY-MM-DD` | Today in America/Denver | Include listening through the end of this local date |
| `--recent-days N` | Configured value, otherwise `90` | Number of local calendar days in the recent window; allowed range 1 through 36500 |
| `--min-listen-seconds N` | Configured value, otherwise `30` | Inclusive minimum played duration for a qualifying listen; allowed range 1 through 86400 |
| `--details` | Off | Include private artist and track metadata; keep this output local |
| `--limit N` | `10` | Bound detailed result lists; allowed range 1 through 100 |

To inherit `[familiarity].recent_days` and `[familiarity].min_listen_seconds`, pass `--config config.toml` before `history-profile`. The file is not loaded automatically. Explicit profile flags override these configured values. Other familiarity bucket thresholds and cooldown settings are used by `history-assess`, not by the counts-only profile.

For a reproducible historical view, choose a date and window explicitly:

```powershell
.\.venv\Scripts\python.exe -m spotify_chaos history-profile --as-of 2026-01-15 --recent-days 30 --min-listen-seconds 30
```

This example selects dates only; it does not imply that any particular listening records exist.

## Duration and recency

A qualifying listen has `ms_played` at or above the configured duration threshold. Without a configuration override, the default 30-second threshold is inclusive. Shorter positive-duration records and zero-duration records remain visible in separate counts; they do not become qualifying listens.

This threshold is a transparent analysis setting, not proof that a track finished, was liked, or belongs in a favorites or rediscovery category. Imported metadata does not provide a reliable completion or preference judgment on its own. Familiarity confidence remains later work.

The profile keeps two recency concepts separate:

- **Any-play recency** uses all accepted listening events through the selected date, including short and zero-duration events.
- **Qualifying recency** uses only events meeting the duration threshold.

An artist or track is **older-only** when it has qualifying evidence before the recent window and no qualifying evidence inside that window. A recent short or zero-duration record can update its any-play recency without making it recently qualifying. Inspect the separate last-any and last-qualifying values when using detailed output.

## Read the counts

The `counts` object describes stored listening events, rather than the original export's full record total:

| Field | Meaning |
| --- | --- |
| `total_stored_events` | All stored listening events examined by the profile |
| `excluded_events` | Stored events removed by the current artist exclusions |
| `events_after_as_of` | Nonexcluded events after the selected Denver day |
| `eligible_events` | Nonexcluded events through the selected day, including short and zero-duration records |
| `zero_duration_events` | Eligible events with exactly zero milliseconds played |
| `short_events` | Eligible events with positive duration below the qualifying threshold |
| `qualifying_events` | Eligible events meeting the duration threshold |
| `recent_qualifying_events` | Qualifying events inside the recent calendar window |
| `older_qualifying_events` | Qualifying events before the recent window |

Exclusions are applied before date classification, so an excluded event is not counted again as after the selected date. Events skipped during import are absent from stored listening events entirely. The report partitions its counts as follows:

```text
total_stored_events = excluded_events + events_after_as_of + eligible_events
eligible_events = zero_duration_events + short_events + qualifying_events
qualifying_events = recent_qualifying_events + older_qualifying_events
```

Distinct artist and track counts use stored local identities. The keys follow `distinct_<group>_artists` and `distinct_<group>_tracks`, where the groups are `eligible`, `qualifying`, `recent_qualifying`, `older_qualifying`, and `older_only_qualifying`. An identity can have both recent and older qualifying events. The older-only group excludes identities with any recent qualifying event.

`listening_ms` reports duration totals for `eligible`, `qualifying`, `recent_qualifying`, `older_qualifying`, and `short`. The two provenance objects, `eligible_events_by_source_format` and `eligible_events_by_timestamp_precision`, count eligible events only. The `options` object records the selected date, timezone, threshold, recent-window boundaries, detail setting, and display limit. Fixed explanatory `notes` describe the evidence limits.

## Calendar dates and daylight saving

`--as-of` is an America/Denver date, regardless of the computer's timezone. The profile includes the entire selected local day. The recent window includes that day and the preceding `N - 1` local dates.

For example, a three-day window ending January 15 covers January 13, 14, and 15. Its start is January 13 at local midnight, and its exclusive end is January 16 at local midnight. Events exactly at the start are recent; events exactly at the exclusive end belong to the next day and are outside the profile.

The application converts each local boundary to UTC independently. Calendar windows crossing a daylight-saving change therefore have the correct 23-hour or 25-hour local day instead of assuming that every day is 24 elapsed hours. Standard export times still have only their original minute precision; profiling does not invent missing seconds.

## Private details

Use detailed output only when inspecting results locally:

```powershell
.\.venv\Scripts\python.exe -m spotify_chaos history-profile --details --limit 10
```

Detailed lists contain private artist and track names or IDs, and listening recency. Keep that output, screenshots of it, the database, and raw exports out of chat and public issues. Share the default counts-only result or a safe error instead. The detail limit bounds displayed lists; it does not change the counts computed from eligible history.

The six optional lists are `top_artists`, `top_tracks`, `recent_artists`, `recent_tracks`, `older_only_artists`, and `older_only_tracks`. Each list contains only identities with qualifying events in its respective group and has its own `--limit` bound. These keys are absent entirely from the default response.

Rankings sort by qualifying event count, then qualifying milliseconds, then the latest qualifying instant, all descending, with the stable local identity ID as the final ascending tie-breaker. Top lists use all qualifying evidence through the selected date; recent lists use recent qualifying metrics; older-only lists use older qualifying metrics and exclude identities with recent qualifying evidence.

Detail recency fields such as `last_any_listened`, `last_qualifying`, `last_recent_qualifying`, and `last_older_qualifying` are canonical UTC timestamps, not Denver-formatted dates. A recent short play can update `last_any_listened` while leaving `last_qualifying` and older-only membership unchanged.

## Exclusions and evidence limits

The current configured exclusions are applied when building the profile. Blue October remains an absolute exclusion even if omitted from custom configuration. Chaos playlist appearances are stored separately and never contribute listening evidence.

Artist credits in exported history can omit collaborators. Imported Spotify IDs and titles are not independent catalog verification. Before future candidate selection or publication, the application must retrieve complete artist credits and recheck the hard exclusions through supported catalog endpoints.

Track identities remain conservative. Distinct IDs and unresolved artist/title identities are not silently merged, and remasters are not guessed to be the same recording. This profile command does not check cooldowns. The separate `history-assess` command now reports evidence scores and conservative Chaos cooldown results. Verified candidate discovery, genre classification, playlist selection, sequencing, publishing, and scheduling remain future work.

## Troubleshooting and validation

If the database is missing, check the project directory and `--database` path before creating anything. A profile never initializes or upgrades a database automatically. Use the matching application/database version; deliberate creation or migration belongs to `history-init` and is a separate write operation.

If recent counts are empty, inspect the selected date, window, duration threshold, and current exclusions. A recent short play can affect any-play recency while leaving qualifying counts empty. An empty result does not, by itself, show that the import failed.

See [validation](validation.md) for executed checks. Previous Windows validation of version 0.3.0 does not establish that the 0.4.0 migration and assessment passed on Windows, and synthetic tests do not establish the contents of a private profile.
