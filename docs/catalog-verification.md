# Catalog verification in version 0.5.0

`catalog-verify` ranks history with existing familiarity scores and checks one
window of up to 100 ranked tracks. Tracks must have at least one qualifying
listen. Ties use qualifying plays, then distinct qualifying dates, then the local
identity ID. The default is the first 10 candidates and at most 10 catalog HTTP
attempts. Retries count against the budget. The first uncached candidate that
cannot be checked stops the run. Earlier successful lookups persist for a rerun.
Use `--offset` to inspect another window of the first 1,000 ranks.

Each lookup requires an exact Spotify track ID. Separate original and remaster
IDs stay separate. History rows without IDs stay unresolved. Replacements,
invalid credits, missing tracks, and availability uncertainty appear as
separate outcomes. A market restriction or explicit `is_playable: false` counts
as unavailable. Spotify can omit that field, in which case availability stays
unknown. Exact matches with well-formed credits can still be evaluated for
cooldowns. A cooldown status of `CLEAR` describes the known Chaos appearance
history for that date. Blue October is excluded by name across all Spotify track
artist credits, including featured artists. Configured exclusion IDs and names
also apply on cache hits. Verification covers credits supplied by Spotify's track
endpoint.

The disposable cache lives under `data/catalog-cache-v1/` and stores Spotify
track IDs, track names, artist IDs and names, lookup outcomes, and timestamps.
Keep this folder private. Playable results can be reused for 48 hours. Unavailable, missing and unknown-availability results expire after 24 hours.
Inconclusive response, identity and credit checks expire after 15 minutes. Cache reuse requires the same authorization,
app, token location, and market. Reauthorizing or changing the configured
market uses a different cache directory. Remove the
cache folder locally to force a fresh check. The history database is opened
read-only and remains at schema 2. Normal OAuth refresh may update the local
token file. Output contains only counts, dates, options, and sanitized errors.

## Windows installation

Save `spotify-chaos-0.5.0.zip` in
`$env:USERPROFILE\Music\SpotifyChaos`. Run this stage in PowerShell.

```powershell
Set-Location -LiteralPath "$env:USERPROFILE\Music\SpotifyChaos\spotify-chaos"
Expand-Archive -LiteralPath '..\spotify-chaos-0.5.0.zip' -DestinationPath .. -Force
.\.venv\Scripts\python.exe -m pip install --no-deps -e .
```

## First live read-only probe

Once installation succeeds, run this stage. It uses the existing authorization
and makes at most five catalog HTTP attempts.

```powershell
Set-Location -LiteralPath "$env:USERPROFILE\Music\SpotifyChaos\spotify-chaos"
.\.venv\Scripts\python.exe -m spotify_chaos catalog-verify --as-of 2026-11-18 --target-date 2026-11-19 --limit 5 --request-budget 5
```

Share the counts-only JSON to verify the command's results. An `INCOMPLETE` status
includes a stop reason. After a successful probe, rerun the same command within
24 hours to check cache reuse. If all five answers were cacheable, the rerun
should report the applicable cache hits and zero catalog HTTP attempts.
