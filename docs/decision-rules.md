# Familiarity evidence and Chaos cooldowns

Version 0.4.0 adds `history-assess`, an offline explanation of imported listening evidence and cooldowns against persisted Chaos appearances. It opens an existing schema version 2 database through a read-only snapshot. It does not use OAuth, contact Spotify, change history, select 90 tracks, publish a playlist, or enable scheduling.

An existing schema version 1 database must be backed up locally and migrated before assessment. Follow the staged [Windows update instructions](windows-setup.md). The backup and migration commands deliberately write local files; the assessment itself remains read-only.

## Run an assessment

From PowerShell in the project folder:

```powershell
.\.venv\Scripts\python.exe -m spotify_chaos history-assess
```

By default, listening evidence includes the whole current America/Denver date, and the target date is the following Denver date. With an explicit `--as-of`, an omitted target defaults to the date immediately after that selected date. `--target-date` must always be later than `--as-of`.

For reproducible dates, use both explicitly:

```powershell
.\.venv\Scripts\python.exe -m spotify_chaos history-assess --as-of 2026-01-15 --target-date 2026-01-16
```

The dates in this example are illustrative and do not imply that any listening or playlist records exist. Listening windows use the same Denver calendar boundaries and daylight-saving handling as [History profiles](history-profile.md).

Default output contains settings, counts, bucket totals, cooldown status totals, and reason counts. It reports `mode: HISTORY_ASSESS`, `spotify_access: NOT_CONTACTED`, and `playlist_created: false`. This is the form intended for troubleshooting. Optional `--details` output contains private names, IDs, timestamps, and matching past appearances; keep it local.

## Configure the policy explicitly

Pass a TOML file before the command name:

```powershell
.\.venv\Scripts\python.exe -m spotify_chaos --config config.toml history-assess
```

The file is loaded only when `--config` is supplied. These defaults can be placed in it without credentials:

```toml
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

Command flags override the selected TOML values, which override built-in defaults. `[familiarity]` and `[cooldowns]` accept only their documented keys and integer ranges. Unknown keys, booleans, strings, and invalid ranges are blocked instead of silently coerced. The score formula itself is fixed.

| Assessment option | Default | Allowed values or meaning |
| --- | --- | --- |
| `--database PATH` | `CHAOS_DATA_DIR/history.sqlite3` | Existing application database |
| `--as-of YYYY-MM-DD` | Today in Denver | Include the selected local date |
| `--target-date YYYY-MM-DD` | Date after `as-of` | Must be strictly later than `as-of` |
| `--recent-days N` | `90` | 1 through 36500 local calendar dates |
| `--min-listen-seconds N` | `30` | 1 through 86400 seconds; inclusive threshold |
| `--min-plays N` | `3` | 1 through 100000 qualifying plays |
| `--min-days N` | `2` | 1 through 36500 distinct qualifying Denver dates |
| `--min-recent-plays N` | `1` | 1 through 100000 recent qualifying plays |
| `--artist-days N` | `4` | 0 through 36500; zero disables this configurable window |
| `--track-days N` | `7` | 0 through 36500; zero disables this configurable window |
| `--details` | Off | Include private identity and match details |
| `--limit N` | `10` | 1 through 100 rows in each detailed evidence list |

`history-profile` also inherits `recent_days` and `min_listen_seconds` from the selected `[familiarity]` table unless its command flags override them.

## Fixed evidence score

A qualifying play meets the configured minimum duration. Short and zero-duration records remain separately reported, but they add no qualifying evidence. Distinct listening days are counted using America/Denver dates, so repeated plays on one date count as one qualifying day.

For each artist and each track independently:

```text
repeat_points = min(40, 4 * qualifying_plays)
day_points = min(30, 6 * distinct_qualifying_Denver_dates)
recent_points = min(30, 6 * recent_qualifying_plays)
score = repeat_points + day_points + recent_points
```

The result is an evidence score from 0 through 100. It is not a probability, a liking score, a favorite label, or proof of completed playback. Artist evidence does not transfer to an unplayed track, and a track does not inherit an artist's score. Chaos appearances never increase either score. Exported primary artist credits remain incomplete evidence about collaborators.

Buckets are assigned from explicit count and day requirements, independently of the numeric score:

| Bucket | Rule |
| --- | --- |
| `no_qualifying_evidence` | This stored identity has no play meeting the duration threshold |
| `limited_evidence` | There is a qualifying play, but the minimum plays or distinct dates requirement is unmet |
| `recent_familiar_evidence` | Minimum plays and dates are met, and recent qualifying plays meet the recent minimum |
| `older_familiar_evidence` | Minimum plays and dates are met, with zero recent qualifying plays |
| `familiar_below_recent_minimum` | Minimum plays and dates are met, with some recent qualifying plays below the configured recent minimum |

With the default recent minimum of one, the last bucket does not occur; it becomes useful when a higher recent minimum is configured. A high numeric score cannot bypass a missing distinct-day requirement. The planner draws favorites from recent familiar tracks and rediscoveries from older familiar tracks. Both discovery categories use curated track IDs absent from the imported history through the cutoff.

`last_any_listened` and `last_qualifying` remain separate. A recent short play can update the former without promoting qualifying recency or changing older familiar evidence. Dates after `as-of` do not contribute to the score. Current artist exclusions are reapplied before scoring.

## Cooldowns use Chaos appearances

Ordinary listening does not reset a Chaos cooldown. The cooldown index reads persisted playlist appearances, including every recorded run status: `planned`, `publishing`, `verified`, `partial`, `blocked`, `failed`, and `unverified`. This conservative reservation rule avoids treating an uncertain outcome as proof that nothing happened. Future recovery and reconciliation must resolve reservations explicitly.

The default cooldown is **4 Denver calendar days for each credited artist** and **7 for the exact track**. If a song appears on January 1, the same artist can return with another song on January 5. The exact song can return on January 8, provided all its artists are also eligible. An explicit `[cooldowns]` setting in a file passed via `--config` overrides the corresponding default. Existing files that specify longer windows retain them.

Adding a song to a mix records a playlist appearance. Only an imported listening event can add to the familiarity score. For example, a song on January 1's mix starts its cooldown even if you skip it. Listening to it for at least 30 seconds and importing that play adds evidence under the default rules, without extending the cooldown.

Setting `artist_days` or `track_days` to zero disables only that configurable window. These hard rules remain active:

- An exact track already appearing on the target date is blocked.
- An exact track appearing on the preceding date is blocked.
- Blue October and configured artist exclusions apply to every supplied credit, including featured artists and collaborations.

Track matching uses known Spotify or local identities. Artist matching prioritizes known Spotify identities, with conservative local-ID or normalized-name fallback when identities are unresolved. Distinct recordings and remasters are not merged by guesswork. Future appearances are validated but omitted from the target-date cooldown indexes.

## Credits and three result states

| Status | Meaning |
| --- | --- |
| `BLOCKED` | At least one known hard exclusion or cooldown block applies; a known block takes priority even when metadata is incomplete |
| `UNKNOWN` | No known block was found, but required track identity or artist credits are unresolved |
| `CLEAR` | The cooldown check found no block and no remaining identity or credit uncertainty for that check |

`CLEAR` refers only to cooldowns. It does not establish catalog availability, complete playback support, within-playlist diversity, genre sequencing, final selection eligibility, or publication approval.

Candidate credits must be complete and verified to rule out a missing excluded or cooling artist. Historical appearances with incomplete credits also create uncertainty while their artist window is active: an omitted collaborator might overlap a candidate. A known positive match still produces `BLOCKED` rather than being hidden by the uncertainty.

The current assessment adapter creates candidates from imported tracks with provisional primary credits only. It deliberately marks their credits unverified. Therefore, `UNKNOWN` is expected until the later catalog-credit verification step, even when the database contains no matching Chaos appearance. `known_history_clear_tracks` separately counts candidates with no known blocking reason; it must not be treated as full clearance.

The report includes blocking reasons such as `ABSOLUTE_EXCLUSION`, `SAME_DAY_TRACK`, `YESTERDAY_TRACK`, `TRACK_COOLDOWN`, and `ARTIST_COOLDOWN`. Uncertainty reasons are `CANDIDATE_CREDITS_UNVERIFIED`, `TRACK_IDENTITY_UNRESOLVED`, and `HISTORICAL_CREDITS_UNVERIFIED`.

Detailed results can include a `not_before` date, the latest expiry of known finite blocks when that estimate is safe to provide. The field is `null` when there is credit uncertainty, an absolute exclusion, or a date-range problem. Any later candidate still needs its own complete checks.

## Read the report safely

`options` records the two dates and effective policies. `counts.artist_buckets` and `counts.track_buckets` report the independent evidence bucket totals. The `cooldowns` object reports recorded appearances, appearances after the target, tracks checked, `status_counts`, known-history-clear and known-blocked totals, and blocking/uncertainty reason counts. Reason totals can overlap because a track can have several reasons.

`recorded_appearances` includes all persisted appearance rows; `appearances_after_target` identifies future rows omitted from active cooldown checks. `candidate_tracks_checked` counts imported track identities inspected by this adapter, not verified or approved playlist candidates.

Adding `--details --limit 10` produces `artist_evidence` and `track_evidence`. Each list is limited independently; aggregate totals still use all eligible stored identities. Lists rank by descending score, qualifying plays, and qualifying dates, followed by local identity ID for stable ties. Track entries include cooldown explanations and private matching appearance metadata. Keep these details and screenshots local; share the default summary or safe error instead.

## Schema 2, backups, and migration

Schema version 2 adds `chaos_credit_sets` and `chaos_artist_credits`. These tables preserve per-appearance artist-credit snapshots instead of assuming a track's primary artist is its full credit list. Existing appearances are backfilled with their known primary artist and `credits_verified: false`. Migration preserves existing listening events and import provenance and never promotes old metadata to verified credits.

Before migrating an existing database, make a new private backup:

```powershell
.\.venv\Scripts\python.exe -m spotify_chaos history-backup .\private\backups\history-before-0.4.0.sqlite3
```

The command uses SQLite's consistent backup operation and validates source and copy. It can read a supported old schema version 1 without migrating it. It leaves the source intact and refuses to overwrite any existing destination; choose a new private filename if that path is already used. On POSIX, the new file uses mode 0600. On Windows, inherited NTFS permissions protect it instead; use a private local directory. Never upload or commit a backup.

Only after backup succeeds, migrate and inspect:

```powershell
.\.venv\Scripts\python.exe -m spotify_chaos history-init
.\.venv\Scripts\python.exe -m spotify_chaos history-status
```

An existing database should now report schema version 2 with its listening history preserved. Read-only status, profile, and assessment commands do not migrate old schemas automatically. Use `--database PATH` consistently for a nondefault database. Keep the pre-migration backup private for recovery; older application releases cannot read schema version 2.

## Remaining work and validation

Catalog verification of complete artist credits and recording identities is the next dependency before reliable candidate clearance. Candidate discovery, curated genres, selection targets, sequencing, publishing, independent playlist verification, and scheduling remain future work. The first live playlist test still requires explicit owner approval.

See [validation](validation.md) for checks actually executed. Earlier 0.3.0 Windows results do not prove that the new migration or assessment passed on Windows. Synthetic tests demonstrate local rule behavior and do not reveal or verify private history totals.
