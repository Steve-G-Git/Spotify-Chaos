# Local listening-history imports

Phase 2 imports Spotify JSON exports into a local SQLite database. These commands do not contact Spotify, open a browser, use tokens, or create playlists. Keep the exports and database on your own computer.

## Choose an export

The importer supports these music record shapes:

| Export | Required music fields | Time handling |
| --- | --- | --- |
| Standard listening history | `endTime`, `artistName`, `trackName`, `msPlayed` | `endTime` is interpreted as UTC, with minute precision |
| Extended streaming history | `ts`, `ms_played`, `master_metadata_track_name`, `master_metadata_album_artist_name` | An explicit UTC or numeric offset is required; times are converted to UTC |

Extended records retain a valid `spotify:track:...` identity when present. Missing track IDs remain unresolved local identities. Imported metadata, including a valid Spotify URI, is **not independent catalog verification**. The importer makes no lookup to resolve names, verify availability, or retrieve full artist credits. Exports can omit collaborators; future selection and publication must verify complete artist credits and absolute exclusions through the catalog.

Prefer extended history if available. Each database permits **standard or extended music events**, rather than both. Standard timestamps omit seconds, so merging the formats automatically could merge separate plays or count one play twice. A mixed-format batch is blocked and rolled back. Use a separate `--database` path to inspect the other format. Empty arrays and files containing only skipped records do not choose a format for the database.

Files must contain a JSON array encoded as UTF-8; a UTF-8 byte order mark is accepted. Each file is limited to 64 MiB. There is no restriction to a particular year. Extract ZIP downloads locally before importing their JSON files.

The long-title compatibility fix introduced in 0.2.1 accepts valid metadata text up to 4096 characters, matching storage without truncation. Oversized or otherwise invalid values remain errors. The current 0.4.0 release uses schema version 2 with unchanged dependencies. Before using an existing schema-1 database, create a local `history-backup` and explicitly migrate it with `history-init`; `history-import` will not silently upgrade an existing old database. Keep original exports unchanged. See [Windows setup](windows-setup.md).

## Create and inspect the database

Open PowerShell in the project folder containing `pyproject.toml`. Confirm that location before using the commands. Then run:

```powershell
.\.venv\Scripts\python.exe -m spotify_chaos history-init
.\.venv\Scripts\python.exe -m spotify_chaos history-status
```

The default path is `data/history.sqlite3`. Setting `CHAOS_DATA_DIR` changes the parent directory. Paths are relative to the current PowerShell directory unless you supply an absolute path.

Status shows counts, including artists, tracks, listening events, imported files, and separate Chaos appearances. It does not print listening records or tokens. A missing database is reported as blocked; `history-status` does not silently create a new one. `spotify_access: NOT_CONTACTED` and `playlist_created: false` are expected.

## Optional synthetic demonstration

The source includes `examples/synthetic-extended-history.json` with two explicitly invented events spanning 2020 and 2026. These names are test data, not real catalog results or your listening evidence. Use the separate demo database below so the example does not enter the default real-history database.

Run these three commands from the project folder:

```powershell
.\.venv\Scripts\python.exe -m spotify_chaos history-import --database .\data\demo-history.sqlite3 .\examples\synthetic-extended-history.json
.\.venv\Scripts\python.exe -m spotify_chaos history-import --database .\data\demo-history.sqlite3 .\examples\synthetic-extended-history.json
.\.venv\Scripts\python.exe -m spotify_chaos history-status --database .\data\demo-history.sqlite3
```

For a new demo database, the first import should report `events_added: 2`. The repeated import should report `events_added: 0` and `files_already_imported: 1`. Status should still report `listening_events: 2`. This demonstrates local persistence and repeat-import behavior; it does not verify a private export or Spotify access.

## Import a file or folder

For one file, replace the example path with the address of your own JSON file:

```powershell
.\.venv\Scripts\python.exe -m spotify_chaos history-import 'C:\path\to\Streaming_History_Audio_0.json'
```

For a folder of history files:

```powershell
.\.venv\Scripts\python.exe -m spotify_chaos history-import 'C:\path\to\Spotify export'
```

Folder discovery recursively selects names matching `StreamingHistory*.json` or `Streaming_History_Audio*.json`. It does not import unrelated account JSON files. Explicit file arguments may have other names if their contents use a supported record format. Multiple file and folder paths can be supplied in one command; repeated paths are processed once in deterministic order.

To keep another format or experiment separate:

```powershell
.\.venv\Scripts\python.exe -m spotify_chaos history-import --database data\other-history.sqlite3 'C:\path\to\StreamingHistory_music_0.json'
```

Use the same `--database` path with `history-status` when inspecting that database.

## What the report means

| Field | Meaning |
| --- | --- |
| `files_seen` | Files presented to this import operation |
| `files_imported` | New source-file/exclusion-policy import records |
| `files_already_imported` | Byte-identical sources already recorded under the current exclusion policy, including renamed copies |
| `records_total` | Source records counted for this operation |
| `events_added` | New, accepted music events stored |
| `duplicate_events` | Accepted events already represented by overlapping imports |
| `skipped_non_music` | Identifiable podcast, episode, audiobook, or unavailable music rows skipped |
| `skipped_excluded` | Records skipped because of artist exclusions |
| `database` | Counts after the whole import commits |

The importer validates fields and reports malformed music records instead of silently treating them as skipped. A row's zero play duration can be retained as raw history; the later familiarity classifier must decide what duration and other evidence qualify as meaningful listening. Counts alone are not a taste score.

Already imported files still contribute to `files_seen` and `records_total`, but their row-level counters are not added again. `database.imported_files` counts completed source-file/policy import records. `eligible_listening_events` reapplies the current exclusions to stored events; it is not a familiarity score.

## Repeated and overlapping imports

The database records each source file's SHA-256 digest together with a digest of the configured exclusion policy. Under the same policy, renaming or copying a file does not make it a new import. For different files, accepted events are compared using their format, canonical UTC timestamp, conservative track identity, and play duration. Timestamp precision is retained as metadata, rather than as part of the duplicate key: equivalent extended timestamps such as `...00Z` and `...00.000Z` describe the same instant.

Repeated identical rows within a file retain their multiplicity. Overlapping files retain the largest observed multiplicity for that identical event, rather than summing it again. For example, importing a file containing two identical rows and then an overlapping file containing those same two rows retains two events. If the second file contains three, only the third event is added.

This is conservative deduplication of available export evidence. Minute-precision standard records can make distinct plays indistinguishable; this milestone does not invent missing seconds. Artist and title normalization preserves versions and punctuation. Remasters and distinct Spotify track IDs are not silently collapsed. Catalog reconciliation and broader recording identity remain later work.

## Exclusions and transaction safety

Blue October is always excluded, regardless of TOML settings. Exclusions are enforced during parsing and again at storage entry. Skipped records do not become positive listening evidence. Name checks use Unicode and whitespace normalization. Export formats often lack Spotify artist IDs, so artist-name evidence is important; the importer does not guess unknown artist IDs.

Keep the original export private if you may need to process it again. Skipped records are not recoverable from the database alone. If optional configured exclusions change, the file can be reconsidered under the new policy; event deduplication still prevents already stored plays from being added again. Blue October remains excluded under every policy. Current exclusions are also reapplied when eligible listening counts are reported.

One command is one import transaction. If any selected file is invalid, no source markers or listening events from that batch are committed, including files processed before the failure. Previously committed history remains intact. If the first import creates a new database before a failure, its empty schema may remain.

The schema is versioned and database identity is checked before use. An unrelated database or a schema from a newer app version is blocked rather than replaced. There is no automatic destructive repair or database reset command.

## Validation limits

Automated tests use synthetic records and temporary databases. See [validation](validation.md) for executed checks. A successful synthetic test is not evidence that your private export was imported. When reporting a problem, share the command, final safe error, and counts only. Keep raw history, `.env`, authorization URLs, tokens, and the SQLite database out of chat and Git.

## Scheduled history inbox

To opt in, place new extracted Spotify audio history JSON files directly
in `data/history-inbox/` under the configured data directory. With the
default location, create the folder from the project root using PowerShell.

```powershell
New-Item -ItemType Directory -Force -Path .\data\history-inbox
```

The morning scheduled run checks for `Streaming_History_Audio*.json` or
`StreamingHistory_music*.json` before planning, after the Denver time gate.
Use the same history format as your database. Extended Spotify exports
include exact track IDs and playback durations. The inbox relies on files
you supply and does not poll Spotify or infer playback from playlist entries.
The previous Denver day remains the cutoff for a new mix.

Imports run in one transaction. Repeated files and overlapping events
retain the usual deduplication. No file is moved or deleted. A malformed
batch rolls back, records `history_inbox.status` as `IMPORT_FAILED` in
the scheduled report and leaves the last committed history available.
Previews, reserve audits and refills skip the inbox. To use the new files
before the next scheduled run, run `history-import .\data\history-inbox`
through the project CLI. Keep all listening files private.
