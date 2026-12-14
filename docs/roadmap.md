# Staged delivery and evidence

## Phase 1: local foundation

Implemented configuration, safe diagnostics, America/Denver date handling, PKCE authorization, a read-only catalog check, and offline automated tests. The owner subsequently supplied Windows/Python 3.13.17 results: 81 tests passed, local PKCE authorization succeeded, and a read-only catalog query returned three tracks. See the validation record for the distinction between those results and Phase 2 validation.

No real Spotify authentication, catalog response, playlist creation, upload, or verification is claimed by the offline test suite. Test fixtures represent invented test objects and are never presented as real catalog entries.

## Phase 2: data and history

Implemented a versioned SQLite schema; conservative artist and track identities; separate listening evidence and Chaos appearances; and repeatable standard or extended Spotify JSON imports. Source digests and event occurrence keys prevent repeated and overlapping files from inflating history. A malformed file rolls back the entire requested batch. Parsing and storage both enforce exclusions.

Each database accepts one music export format because standard minute timestamps cannot yet be reconciled safely with extended records. Extended history is preferred when available. Empty or skipped-only imports do not lock the format. Imported Spotify IDs remain unverified metadata, and omitted collaborators must be checked through the catalog before later selection or publication.

Version 0.2.1 was validated on Windows/Python 3.13.17 with 197 passing tests and two expected POSIX-permission skips. The owner also verified a private import persisted and that repeating it added no events. These results belong to 0.2.1; new releases need their own validation. Private history values and files are not part of the public source. See [History imports](history-import.md) and [validation](validation.md).

## Phase 3: playlist intelligence

**First step in version 0.3.0:** `history-profile` reads an existing database snapshot without writing or migrating it, using OAuth, or contacting Spotify. It separates qualifying listens from short and zero-duration records, reports recent and older evidence using America/Denver calendar days, and keeps any-play recency separate from qualifying recency. Default output contains counts; optional private details remain local. Current exclusions apply, and Chaos appearances never become listening evidence. See [History profiles](history-profile.md).

The 0.3.0 release kept schema version 1 and the existing dependencies. The owner subsequently verified it on Windows/Python 3.13.17 with 299 passing tests, two expected POSIX-permission skips, and a working local private-history profile. Those results remain separate from new-release validation.

**Next step in version 0.4.0:** `history-assess` adds explainable familiarity evidence scores and conservative indexed cooldown checks. Scores use fixed capped repeat/day/recent components; bucket rules use configured plays, distinct dates, and recency. Artist and track evidence remain independent, and Chaos appearances never increase familiarity. Cooldowns use persisted appearances across all run statuses, with hard same-day/yesterday exact-track bans and absolute artist exclusions. Incomplete artist credits produce `UNKNOWN` unless a known block already requires `BLOCKED`; `CLEAR` covers cooldowns only. See [Decision rules](decision-rules.md).

This release moves to schema version 2 for per-appearance artist-credit snapshots. A required local SQLite backup precedes migration with `history-init`; listening history remains intact and old primary-only appearance credits stay unverified. Dependencies are unchanged. [Windows setup](windows-setup.md) stages source update, installation/tests, backup, migration, and read-only assessment. New 0.4.0 Windows execution remains unverified until actual results are supplied; [validation](validation.md) records checks actually run.

The owner verified a five-track catalog probe on Windows in version 0.5.0. The repeat run used five cache hits and zero catalog HTTP requests.

Version 0.6.0 adds [offline selection and validation](playlist-dry-run.md) for 20 favorites, 26 rediscoveries, 35 adjacent discoveries, and 9 wildcards. The CLI exercises the selector with synthetic candidates. Real candidate preparation still needs curated genre labels, discovery evidence, and an expanded catalog-verified pool.

Version 0.7.0 adds [playlist pool preparation](playlist-pool.md). It ranks recent and older favorites from history, accepts curated discovery track IDs and genre labels, and supports offline validation from cached metadata. The first real 90-track validation requires the owner's local history, cache, and curation.

Selection must record every permitted relaxation with its reason. Never relax absolute exclusions, within-playlist track uniqueness, or same-day/yesterday exact-track bans. Validate the complete intended order before any upload. A later end-to-end dry run must produce the complete plan and report while making no Spotify writes.

## Phase 4: Spotify publication and verification

Implement reconciliation, duplicate prevention, persisted write intent, upload, and independent verification with mocks first. Request explicit approval before the first real playlist test. A write response alone cannot produce a success report.

Exercise partial uploads, interrupted runs, ambiguous network failures, pagination, permissions, unavailable endpoints, and verification mismatches. The final report must distinguish `SUCCESS`, `PARTIAL`, `BLOCKED`, `UNVERIFIED`, and `FAILED` accurately.

## Phase 5: durable automation

Version 0.21.0 adds [daily Windows scheduling](windows-daily-schedule.md).
The task runs against the existing local history, curation, and authorization.

Implement secure durable database and token persistence with serialized ownership and recovery. Test conflicts and crashes before using an ephemeral runner. Add a manually triggered GitHub Actions workflow, validate it, and only then enable a daily schedule with daylight-saving handling and a safe date guard. Exact 04:20 execution cannot be guaranteed by GitHub's scheduler.

The local application and its tests must work before deployment or scheduling is attempted. CI checks and manual recovery are separate from enabling daily playlist generation.

## Phase 6: refinement

Review real output with the owner, tune discovery and scoring, expand curated metadata, and measure rotation against inspectable history. Report when data scarcity prevents meeting a target instead of silently calling fallback selections familiar or new.
