# First live private playlist test

Version 0.11.0 adds a manual Windows-compatible test command. It creates one
private playlist named **Spotify Chaos 2.0 Live Test** and attempts to save it
to the account's library. The command validates the complete plan from the
same history, curation, and fresh catalog cache used for the offline check.
It verifies Spotify ownership, privacy, an unchanged snapshot during item
read-back, all planned track URIs in order, and library membership before it reports
`VERIFIED`.

## Authorize the test

From the project directory in PowerShell, use the same Spotify account you
used for the catalog cache.

```powershell
.\.venv\Scripts\python.exe -m spotify_chaos playlist-test-auth
```

The command uses the existing OAuth application and stores the scoped
authorization separately in `data/playlist-test-token.json`. The regular
catalog authorization and cache remain usable. Keep both tokens private.
This stage only authorizes the application. The test requests private playlist
read/write, user profile, and library access. Spotify lists scopes per endpoint
and some depend on the URI type. The private library-save endpoint is a live
compatibility check.

## Run once with the offline plan's dates

Use the same curation file and dates as your validated offline plan. The
dates below are examples.

```powershell
.\.venv\Scripts\python.exe -m spotify_chaos playlist-live-test --curation .\private\playlist-curation.public-labeled.toml --as-of 2026-11-18 --target-date 2026-11-19
```

The first invocation that starts publication commits the run to
`data/playlist-test-publication.sqlite3`. Preserve this private journal,
including after a timeout or a partial result. A repeat invocation consults the
journal and reads back Spotify state only. Recovery does not rebuild the plan
or require the catalog cache. You can rerun the command as shown or omit the
three plan inputs after the intent is recorded.

Report the status, stage, and verified track count. If catalog entries have
expired before the first invocation, the command stops locally before
publication. Use the catalog inventory workflow with the same dates and
curation to recheck the pool and validate it offline before retrying.

## Profile visibility and access

Spotify's API `public` field describes profile and search visibility. Access to
the playlist itself is controlled in the Spotify desktop app through **Make private**.
The Web API cannot verify that access setting.

Version 0.12.0 reports `verified_tracks`, `profile_public`, and `library_saved`
separately. If the playlist contains the entire intended track list and is saved,
a profile flag of true or unknown still yields `UNVERIFIED` at stage `profile`,
with all planned tracks counted as verified. After a fresh test creates its empty
playlist, the command independently reads the profile flag before uploading.
If it cannot confirm `public: false`, it records the playlist ID and stops
before uploading. The existing journal from earlier releases works as-is.
There is no scheduled or recurring command.

- [Spotify Web API playlist visibility](https://developer.spotify.com/documentation/web-api/concepts/playlists)
- [Spotify desktop privacy and access](https://support.spotify.com/us/article/playlist-privacy-and-access/)

