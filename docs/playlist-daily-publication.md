# Manual daily publication

The daily workflow connects selection, the journal, the publication verifier,
and the listening-history database. It uses the same
`daily:YYYY-MM-DD` key and Denver calendar date as the daily dry run. A new
run checks the history for an existing playlist for that date, selects against
the latest recorded cooldowns, and commits its intent before creating a
playlist. Since 0.15.0, the same journal transaction saves the ordered track
identities and full artist credits. Recovery with that key only reads Spotify.

After exact read-back and verification of the profile flag and library
membership, the workflow records all planned appearances in order with their
complete artist credit snapshots. The history commit uses the existing
schema version 2 and adds no listening events. Repeating an identical commit
is safe. Starting in 0.18.1, a verified exact recording can retain its
provisional album artist in listening history when that name differs from
its catalog credits. Cooldowns read the verified credit snapshot for the
playlist appearance.

To repair an interrupted history commit after a restart, the
coordinator reads the saved credits and verifies the existing Spotify
playlist even if the candidate pool is empty. Older journal entries still
require the original verified candidates for history repair. If those
candidates are missing, or the identities conflict with stored history, the
result reports a partial local history stage.

The tests prove the next day's cooldown window recognizes the recorded
tracks and credits, including featured artists. With an insufficient pool,
the next day's selection stops before creating another playlist.

`playlist-daily-publish` is available starting in 0.17.0. Run it manually from
the project directory using the existing initialized history database and
daily journal in the configured data directory. The first run requires
today's Denver date and a curation file, and uses the preceding Denver date
as the listening cutoff. Use the same curation, depth, and ranking options
as the daily dry run. It builds the plan from the fresh local catalog cache
and uses the separate Spotify authorization saved by `playlist-test-auth`.

```powershell
$chaosPython = '.\.venv\Scripts\python.exe'
$chaosDate = ((& $chaosPython -m spotify_chaos check) | ConvertFrom-Json).playlist_date
& $chaosPython -m spotify_chaos playlist-daily-dry-run --target-date $chaosDate --curation .\private\playlist-curation.labeled.toml --depth 3 --diversify-history
if ($LASTEXITCODE -eq 0) {
    & $chaosPython -m spotify_chaos playlist-daily-publish --target-date $chaosDate --curation .\private\playlist-curation.labeled.toml --depth 3 --diversify-history
}
```

For a hidden run, use `VERIFIED`, the planned number of verified tracks, `profile_public: false`, and
`library_saved: true` as the API success criteria. Check playlist access
separately in Spotify desktop. Starting in 0.18.0, a new run with a profile
visibility mismatch attempts one correction on the empty playlist and reads
the flag back before uploading. After the library save request, independent
read-back checks membership even when the save response fails. History is
recorded after the exact track order, profile flag, and library all verify.
Preserve the journal in the data directory for recovery.

Repeat the publish command with just the original `--target-date` to check a
saved intent, even after the date changes. Recovery uses Spotify playlist
and account reads, and repairs local history when the complete remote
playlist verifies. If an upload or save never completed, the report shows
the unresolved stage. Commands in the same data directory share the SQLite
lock file `daily-publish-lock.sqlite3` across dates. A competing command
reports that the directory is in use before it contacts Spotify. SQLite
releases the lock when the process exits.

## Publish a shareable mix on your Spotify profile

Starting in 0.19.0, authorize public publication once with
`playlist-test-auth --public`. It requests `playlist-modify-public` and
the account and library scopes, then stores authorization in
`playlist-public-token.json` in the configured data directory.

For a new playlist, add `--public` to the daily publish command. The
command creates it with `public: true` and verifies the setting alongside
the full track order and library membership. The journal remembers the
setting and selects the corresponding authorization on recovery. Keep
version 0.19.0 or newer to recover a public run. An existing date uses the
visibility setting already recorded in its journal.

```powershell
.\.venv\Scripts\python.exe -m spotify_chaos playlist-test-auth --public
```

Use the current Denver date and same curation and ranking options that
validated in the daily dry run. A verified public run reports both
`expected_profile_public: true` and `profile_public: true`. Its
`playlist_id` can be opened or shared in Spotify.

## Resume an empty playlist after a visibility stop

Starting in 0.17.1, `--resume-upload` explicitly continues a journaled
playlist that stopped before upload. Check playlist access in Spotify
desktop and select **Make private** if offered. Keep the existing Spotify
playlist and its local journal. Run the command with the date of that
playlist.

```powershell
.\.venv\Scripts\python.exe -m spotify_chaos playlist-daily-publish --target-date 2026-11-20 --resume-upload
```

The command checks the saved account, exact playlist identity, and
empty contents. If needed, it sends Spotify's profile visibility update
and reads it back. Once the profile flag matches the journal and the
playlist is still empty, it commits the upload intent and sends the original saved
track order. It saves and verifies the playlist before recording
appearances. If a track upload may already have been sent, use the
standard read-back recovery by omitting `--resume-upload`.
