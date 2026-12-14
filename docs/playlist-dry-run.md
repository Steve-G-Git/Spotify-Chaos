# Offline playlist dry run

Version 0.6.0 selects and independently validates a 90-track order from a
synthetic candidate pool. The targets are 20 favorites, 26 rediscoveries,
35 adjacent discoveries, and 9 wildcards. Every candidate carries a prepared
category, genre, ranking score, and track and artist identities. Real category
assignment, genre curation, and discovery pool assembly remain separate work.

Selection requires confirmed playability and complete catalog credits.
Existing cooldown logic applies the exclusions and date windows. A Spotify
track ID appears once, and each credited artist ID appears on at most one
track, even as a featured artist. Unknown genre labels are ineligible. Adjacent
tracks must have different genre labels. Selection prefers higher scores
within each category and uses a bounded search to resolve conflicts. The
validator reads the ordered IDs back against the original candidate pool and
checks all rules again. A short pool or exhausted search produces an error.

The command uses invented tracks and an empty appearance history. It runs
without credentials, history database access, or Spotify requests.

## Windows source update

Save the source ZIP alongside the project directory and run this stage.

```powershell
Set-Location -LiteralPath "$env:USERPROFILE\Music\SpotifyChaos\spotify-chaos"
Expand-Archive -LiteralPath '..\spotify-chaos-0.6.0.zip' -DestinationPath .. -Force
.\.venv\Scripts\python.exe -m pip install --no-deps -e .
```

## Smoke test

```powershell
Set-Location -LiteralPath "$env:USERPROFILE\Music\SpotifyChaos\spotify-chaos"
.\.venv\Scripts\python.exe -m spotify_chaos playlist-dry-run
```

The report should show `VALIDATED`, 90 tracks, the exact four category counts,
Spotify access `NOT_CONTACTED`, and `playlist_created: false`.
