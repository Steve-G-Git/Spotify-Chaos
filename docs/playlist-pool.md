# Prepare a real candidate pool

The base mix requires 20 favorites, 26 rediscoveries, 35 adjacent discoveries
and 9 wildcards. The planner first finds these 90 tracks. It attempts
to set aside additional complete mixes from the eligible pool using
disjoint artist credits. If it cannot protect at least one more full mix,
or its bonus search exceeds its budget, it keeps the base 90. Otherwise
it can add up to 10 surplus tracks, favoring categories with the fewest
extras relative to their base counts. Every bonus must pass the usual
artist, genre and catalog checks. The order is rebuilt for the final size.
This protects current alternatives without reserving future dates.

Favorites use recent familiar listening evidence.
Rediscoveries use older familiar evidence with zero recent qualifying plays.
Discovery candidates are explicitly curated. Add tracks close to your tastes
under adjacent discoveries and departures under wildcards. Exact IDs already
seen in imported history by the cutoff are skipped for both discovery groups.
An unheard alternate recording can still be a separate exact ID.

The default depth is two candidate slots per required track. With enough input
that allows up to 180 tracks across the four categories. Use `--depth 3` to
increase the limit to 270 if repeated artist credits, missing genres, or other
constraints leave a shortfall. History ranks use the existing familiarity
score and discovery lists keep their supplied order.

Use `--diversify-history` to consider the highest-ranked qualifying track from
each imported artist before repeats within each history category. At depth 3,
the favorites and rediscovery windows still contain up to 60 and 78 tracks.
The imported artist only guides ranking. Catalog credits still determine
cooldowns and exclusions. Use the same flag and depth for catalog inventory
and for cached selection.

Use `--history-depth 12` to give favorites up to 240 candidates and
rediscoveries up to 312. The history depth accepts values from 1 through 18
and defaults to the value of `--depth`. The discovery categories still use
`--depth`. With an explicit history depth, the history categories skip a
catalog lookup for exact Spotify recordings with active track cooldowns.
Remaining candidates need fresh catalog evidence and complete artist credits,
including featured artists. The same request budget applies to each inventory
batch.

Use `--prioritize-history-by-cooldown` to rank likely clear favorites and
rediscoveries ahead of other history tracks before applying the candidate
limit. The imported artist is provisional and only affects the order of the
search. Final eligibility uses the complete verified Spotify credits and
the same cooldown rules. Pass the same option to inventory, preview, and
publication when running these steps separately.

Genre labels are keyed by Spotify track or artist ID. A track's label takes
priority over its primary artist's label. Missing labels and explicit
`unknown` labels are ineligible. Keep curation files and `--details` output
in `private/`. Default output contains counts by category and verification
outcome. `eligible_primary_artist_counts` counts distinct primary Spotify
artists among eligible tracks in each category. A plan must also satisfy
constraints on all credited artists and the genre sequence. `CACHE_MISS`
includes expired cache entries. `UNKNOWN_GENRE` means
the exact track was reported playable and passed the cooldown check, and
still needs a label. Each credited artist participates in exclusions and
cooldowns.

## First Windows inventory

After installing 0.7.0, run this stage to verify up to five catalog requests.
This command uses your existing OAuth authorization and starts with ranked
history candidates. Share only the default counts.

```powershell
Set-Location -LiteralPath "$env:USERPROFILE\Music\SpotifyChaos\spotify-chaos"
.\.venv\Scripts\python.exe -m spotify_chaos playlist-pool --as-of 2026-11-18 --target-date 2026-11-19 --request-budget 5
```

## Edit local labels and seeds

```powershell
Set-Location -LiteralPath "$env:USERPROFILE\Music\SpotifyChaos\spotify-chaos"
Copy-Item -LiteralPath .\examples\playlist-curation.example.toml -Destination .\private\playlist-curation.toml
.\.venv\Scripts\python.exe -m spotify_chaos playlist-pool --curation .\private\playlist-curation.toml --as-of 2026-11-18 --target-date 2026-11-19 --details
```

Copy the template once and keep the details on your computer. Use the printed
IDs to add labels, then add discovery track IDs from Spotify track URLs. Add
extra discovery seeds so the selector has alternatives if credits collide
or genre labels do not interleave. Spotify track URLs contain the ID after
`/track/`, before any `?` query string.

Once curation is saved, run inventory again with a positive
`--request-budget` to fill cache misses. Retries count toward the budget.
Reuse the same cutoff, target date, depths, ranking options, and seed order
across batches. Use `--verify-offset` to skip earlier cache misses for a batch
if unverified responses repeatedly spend the budget. Playable cache entries
expire after 48 hours. Unavailable, missing or availability-unknown entries expire after 24 hours. Inconclusive identity, credit or response checks are skipped for 15 minutes so the next batch can reach other songs. The history
database is opened read-only.

For a targeted inventory, pass `--refresh-category adjacent_discoveries`
with the request budget. You can repeat the option for other categories.
Fresh cache entries still count across the whole pool. Use
`--skip-blocked-discovery-tracks` to skip exact discovery IDs on cooldown,
cached unavailable tracks, and cached tracks with blocked artist credits
before applying the candidate limit. Later seeds can then be checked.
Pass the same switch to the dry run and publication. Curation supports up to
4,096 seeds per discovery category. Daily candidate and request limits stay
in effect as the seed lists grow.

Use `--use-catalog-reserve` to bring eligible cached tracks from deeper in
your history rankings or discovery lists into the shortlist. This uses your
current cache, genre labels, and cooldowns. Keep the flag consistent across
inventory, dry run, and publication. The scheduled runner uses it by default.
Previously verified, labeled tracks whose cached availability has expired
can move forward for a fresh lookup. Eligibility still uses the current
catalog result and all credited artists.
Starting with 0.30.0, unverified history candidates with an existing track
label or a consistent artist genre clue also get earlier lookup slots. They
alternate with unclassified tracks. Availability, credits, and cooldowns
still use the verified response. `unlabeled_primary_artist_counts` counts
distinct primary artists among cached playable, cooldown-clear tracks that
need a genre and have no eligible labeled track in the same category.

Use the refill script to add a curated seed file while preserving existing
labels and saving a backup of the current curation:

```powershell
.\.venv\Scripts\python.exe .\scripts\Apply-DiscoveryRefill.py .\examples\nov27-discovery-seeds.json --curation .\private\playlist-curation.public-index.toml
```

## Validate from cache only

```powershell
Set-Location -LiteralPath "$env:USERPROFILE\Music\SpotifyChaos\spotify-chaos"
.\.venv\Scripts\python.exe -m spotify_chaos playlist-pool --curation .\private\playlist-curation.toml --as-of 2026-11-18 --target-date 2026-11-19 --select
```

`--select` requires a zero request budget and uses only fresh cache entries
associated with the saved authorization. A successful result reports
`VALIDATED`, the actual category counts, and zero catalog HTTP attempts.
If the pool cannot satisfy the requirements, the report includes the
category counts and a stop reason. No playlist is created.
