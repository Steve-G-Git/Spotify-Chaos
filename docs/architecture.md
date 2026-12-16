# Architecture

Spotify Chaos runs as a local Python CLI. Windows Task Scheduler can
start the publisher at 04:20 America/Denver. GitHub Actions exercises the
offline paths with synthetic data and mocked HTTP.

## Daily runtime

| Stage | Modules | Responsibility |
| --- | --- | --- |
| Listening evidence | `history_import.py`, `history.py`, `familiarity.py` | Import plays, store them in SQLite, and score familiarity using duration and recency. |
| Candidate pool | `playlist_pool.py`, `catalog_verification.py`, `growth.py` | Combine history and discovery seeds, verify credits and availability, and refresh the reserve within request budgets. |
| Planning | `playlist_plan.py`, `cooldowns.py` | Fill the category quotas while enforcing full-credit cooldowns and genre sequencing. |
| Publication | `playlist_daily.py`, `publication_journal.py`, `playlist_publication.py`, `playlist_http.py` | Persist a date-keyed intent, publish, read back the exact playlist, and record appearances for subsequent cooldowns. |
| Scheduling | `playlist_schedule.py`, `scripts/Install-ChaosDailyTask.ps1` | Gate runs on Denver time, warm a bounded catalog cache, and log a verified, skipped, blocked, or unresolved result. |

## Implemented foundation

Configuration loads environment variables and optional TOML without printing credentials. Date handling uses Python's `zoneinfo` and the IANA `America/Denver` timezone. The `tzdata` dependency makes that timezone available on Windows. Playlist names use explicit English month abbreviations so a Windows language setting cannot change the naming format.

OAuth uses Authorization Code with PKCE and a callback listener on the numeric loopback address. Token caching is local and atomic. Catalog requests use a thin HTTP adapter with bounded retry behavior. A direct adapter makes Spotify's current paths and request limits visible and avoids accidentally calling a legacy client method.

The CLI is the composition boundary. `check` works offline, `auth` opens the initial authorization flow, and `catalog-check` performs a read-only request using the cached or refreshed token. History commands are handled before authorization validation and never construct the authentication manager. Playlist publication uses its own OAuth grant and the daily journal.

## Implemented local history

`history_models.py` defines immutable parsed records and safe history errors. `history_import.py` reads standard and extended JSON locally, validates record shapes and times, normalizes supported metadata, and removes excluded artists before producing events. `history.py` owns database identity, versioned schema initialization, transactions, identities, provenance, and aggregate counts. Storage independently rechecks exclusions so bypassing the parser does not bypass the rule.

The default database is `CHAOS_DATA_DIR/history.sqlite3`. `history-init` creates or migrates an application database, `history-status` reports counts through a read-only connection, and `history-import` imports selected files in one transaction. Status, profiling, and assessment require the current schema version 2 and refuse missing or outdated schemas instead of creating or migrating them. Database identity and schema checks block unrelated or newer databases instead of replacing them. Schema initialization is committed separately from import data; a failed first import may leave a valid empty database.

The schema stores artists, tracks, import sources, listening events, playlist identities, and Chaos appearances. Schema version 2 adds `chaos_credit_sets` and `chaos_artist_credits` for per-appearance artist-credit snapshots. Migrating legacy appearances retains their known primary artist with unverified credits, rather than inventing complete collaborators. Existing listening history and import provenance remain intact. The publisher records verified playlist appearances separately from listening events. An appearance alone cannot add listening evidence.

Source hashes together with exclusion-policy hashes prevent reimporting byte-identical files under different names and the same policy. A changed optional exclusion policy permits reconsidering a source without adding stored events again. Event fingerprints use format, canonical UTC timestamp, conservative track identity, and duration; timestamp precision remains metadata. Per-file occurrence numbers prevent overlapping files from adding the same evidence repeatedly while preserving repeated identical rows within a source. The accepted multiplicity is the maximum observed across overlapping files, rather than the sum. This rule cannot recover distinctions absent from minute-precision exports.

Standard timestamps are treated as UTC minutes; extended timestamps retain their supplied precision and normalize explicit offsets to UTC. Each database accepts one music format until cross-format reconciliation exists. Attempting to mix standard and extended music events rolls back the batch. Empty or skipped-only files do not choose a format. Files are parsed lazily inside the transaction, so the whole batch does not have to remain in memory; a late validation failure rolls back earlier source and event inserts in the same command.

Known Spotify track IDs remain separate from unresolved artist/title identities. Unicode, case, and whitespace normalization support conservative comparisons while retaining punctuation and version labels. Distinct track IDs and remasters are not merged by guesswork. Imported metadata and Spotify URIs are not independent catalog verification. Exports can omit collaborators, so the candidate pool verifies complete credits and reapplies the hard exclusions before accepting a candidate.

Imports retain raw play evidence, including valid zero-duration records. Profiling applies a duration threshold and local calendar windows; familiarity assessment adds explicit repeat/day/recent evidence scores. These are not measures of liking or completed playback. Reliable preference interpretation, recording reconciliation, and catalog availability checks remain later work.

## Local backup and migration

An existing database must be backed up locally before writable migration. `history-backup` opens an intact supported source read-only, including known schema version 1, then uses SQLite's consistent backup operation to create and validate a new destination. It does not migrate or alter the source and never overwrites an existing destination. New backup files use POSIX mode 0600 where supported; Windows protection relies on inherited NTFS permissions in a private directory. Backups must remain local and outside public source artifacts.

After backup succeeds, `history-init` applies supported migrations transactionally and checks the resulting schema and foreign keys. Schema version 2 extends the appearance-credit model without changing listening-event identities or counts. The source ZIP preserves `.env`, `data/`, `.venv/`, and `private/`; copying source files is separate from migrating data.

## Implemented history profile

`history_profile.py` analyzes an existing schema version 2 database snapshot without changing history. The CLI's `history-profile` command does not construct OAuth or contact Spotify, and dependencies are unchanged. The read-only storage boundary validates database identity and the current schema, blocking unsupported older or newer versions rather than silently migrating them. Default application databases use rollback journaling; read-only inspection blocks unsupported WAL databases before opening them so it does not create WAL shared-memory sidecars. It does not use immutable reads to bypass that check.

The selected `as-of` date is interpreted in America/Denver. Its exclusive upper bound is the following local midnight. A recent window of `N` days starts at local midnight `N - 1` dates before the selected date. Both bounds are converted separately to UTC, preserving calendar semantics across 23-hour and 25-hour daylight-saving days. Events after the selected local day do not contribute to that profile.

By default a qualifying listen has at least 30 seconds played. An explicitly selected `[familiarity]` table can configure this threshold and the recent window, and command flags take precedence. Short positive-duration and zero-duration events are counted separately. Any-play recency and qualifying-listen recency remain separate at artist and track level. Older-only evidence requires qualifying plays before the recent window and no qualifying plays inside it; a recent short play does not change that classification.

The analysis reapplies current artist exclusions, including the absolute Blue October rule, and reads listening events rather than Chaos appearances. Default output contains counts and settings. Explicit detailed output adds private artist/track metadata and bounded lists, which must stay local. A duration threshold is not proof of completion, liking, or a familiarity category. The profile does not verify catalog identities, infer omitted collaborators, or establish genre labels. Those checks remain necessary before later selection or publication.

## Familiarity and cooldown assessment

`decision_rules.py` defines validated immutable familiarity and cooldown policies. Explicit TOML rule sections reject unknown keys and invalid integer types/ranges. CLI overrides take priority over TOML, which takes priority over defaults. No new third-party dependency is required.

`familiarity.py` scores imported artist and track evidence independently, with capped components for qualifying plays, distinct qualifying Denver dates, and recent qualifying plays. The fixed component caps are 40, 30, and 30 points. Five buckets follow configured play/day/recent requirements independently of the numeric score. A familiar artist does not make an unplayed recording familiar; short-play recency and Chaos appearances cannot promote a qualifying bucket. Exact rules are in [Decision rules](decision-rules.md).

`cooldowns.py` builds indexes from persisted Chaos appearances once, then checks candidates against known track identities and every supplied artist credit. Ordinary listening is not a cooldown input. All stored run statuses reserve appearances conservatively, including plans, failed runs, and uncertain outcomes. Windows use Denver date differences: a gap below `N` is blocked, and the boundary at `N` is allowed by that window. Zero disables only a configurable window; same-day/yesterday exact-track bans and absolute artist exclusions remain hard rules.

The engine reports `BLOCKED` for a known block, `UNKNOWN` for unresolved track identity or incomplete candidate/historical credits, and `CLEAR` only when the cooldown check has neither. A known block takes priority over uncertainty. Unverified historical credits create uncertainty while their artist window is active. Featured artists participate through per-appearance credit snapshots. `CLEAR` does not establish current catalog availability or final selection eligibility.

`history_assessment.py` composes scores and cooldowns under one read-only snapshot. It requires a target date after the listening `as-of` date, defaulting to the following selected Denver date. The current imported-track adapter supplies provisional primary artist credits and marks them unverified, so real imported tracks can remain `UNKNOWN` even with no known history match. Known-history-clear totals are separate diagnostics. Complete catalog identities and artist credits are the next dependency before reliable candidate clearance. Default JSON contains policy and aggregate counts; private detailed identities and match records require an explicit flag.

## Planned component boundaries

| Component | Responsibility |
|---|---|
| History repository | Implemented: versioned SQLite schema, consistent backups, import provenance, listening evidence, and appearance-credit snapshots. Later: plan lifecycle and recovery/reconciliation |
| Listening-history import | Implemented: repeatable standard or extended JSON imports, normalization, exclusions, and transaction rollback |
| History profile | Implemented: read-only duration-qualified counts, Denver calendar windows, separate any/qualifying recency, and optional private details |
| Discovery | Combine verified catalog results, listening evidence, and a curated artist/genre library into a pool substantially larger than 90 |
| Familiarity | Implemented: independent artist/track evidence scores and buckets. Later: reliable preference interpretation and final playlist categories |
| Cooldowns | Implemented: conservative indexed checks against persisted appearances, hard bans, full-credit uncertainty, and explainable outcomes |
| Selection | Produce 90 to 100 eligible tracks with category minimums, exclusions, cooldowns, scoring, and recorded exceptions |
| Sequencing | Separate neighboring tracks with the same genre label |
| Publisher | Reconcile remote state, create or reuse one editable playlist, and upload the persisted intended order |
| Verifier | Fetch Spotify independently and compare the complete actual playlist against the persisted plan |
| Reporting | Produce readable and structured reports with explicit success, partial, blocked, unverified, or failed outcomes |

Spotify artist IDs provide stable identity where available. Primary and featured artists both participate in cooldown checks. Track IDs, relinking information, ISRC when present, and normalized artist/title/version information support repeat detection; uncertain version matches must retain their evidence rather than silently collapse unrelated recordings.

Genre labels come from a configurable taxonomy and curated metadata. The application will not depend on unavailable audio-feature, audio-analysis, recommendation, or related-artist endpoints.

## Planned persistence and recovery

SQLite now provides local history persistence and serializes import writes. Playlist identity constraints are groundwork for preventing ordinary local duplicate attempts; the full generation state machine is not implemented. The intended track order must be committed before future Spotify writes begin.

A future GitHub Actions runner cannot be the authoritative storage location because it disappears after execution. The proposed first durable backend is a dedicated **private** data repository with a single writer, a scoped credential, and branch protection suitable for the automation. Public source code must never contain listening history or tokens.

Before performing any remote side effect, the runner must acquire ownership by pushing a reservation and generation intent against the current data-repository commit. A conflicting push must cause a reload and reconciliation, not an unconditional force push. GitHub Actions concurrency is an additional guard; it is not sufficient by itself to coordinate manual local runs. Manual runs and scheduled runs must use the same reservation mechanism. Reservations need documented lease and recovery rules before automation is enabled.

A crash can occur after Spotify creates a playlist but before the database records its ID. Recovery therefore searches the account's editable playlists, compares the exact date/name and an application marker containing the full date, and reconciles the result with the saved intent. Multiple plausible matches must stop the run for review. The display name lacks a year, so matching only `Nov 14 Chaos Mix` is unsafe across years.

The API does not supply an application-wide transaction spanning Spotify and Git. Consequently, duplicate prevention depends on serialized ownership, durable intent, and remote reconciliation together. Ambiguous write responses must be reconciled before any create request is retried.

Refreshed tokens, including rotations, also need a secure durable destination before unattended execution is enabled. An initial GitHub secret alone is not a complete rotation strategy. The storage backend must preserve a new refresh token without exposing it in logs, artifacts, or the public repository.

## Scheduling

The [local Windows task](windows-daily-schedule.md) uses both UTC offsets that
correspond to 04:20 America/Denver. Its runner checks Denver time, refreshes
catalog entries within a budget, then uses the same journal and lock as the
manual publisher. A future GitHub workflow would need its own trigger and
durable storage. GitHub can delay scheduled work.

Manual recovery will accept an explicit target date, retain the original date's cooldown context, and avoid overwriting unrelated playlists. Durable state, concurrency behavior, recovery, and verification must be tested before any daily trigger is enabled.
