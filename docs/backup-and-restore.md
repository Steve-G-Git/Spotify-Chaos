# Back up and restore Spotify Chaos

A complete recovery uses the Git source and a private snapshot of the Windows runtime. Keep the snapshot in protected storage with access restricted to your Windows account and authorized admins.

## Verify the Git backup

Run these commands from the local clone. `git status` reveals local edits and untracked files. `git log origin/main..HEAD` lists local commits absent from the remote branch after fetching.

```powershell
git fetch origin --tags
git status --short --branch
git log --oneline origin/main..HEAD
git fsck --full
```

Review any source changes before committing and pushing them to GitHub. Check the commit on GitHub after pushing. For an independent, portable copy of the committed history, store a Git bundle on a separate protected drive. Run the following from a verified checkout and use a new destination filename for each snapshot.

```powershell
git bundle create 'E:\Backups\Spotify-Chaos.bundle' --all
git bundle verify 'E:\Backups\Spotify-Chaos.bundle'
```

A clean clone can be recovered from GitHub or with `git clone -b main 'E:\Backups\Spotify-Chaos.bundle' Spotify-Chaos`. Bundles contain Git refs and committed objects. Save any uncommitted source and private Windows state separately.

## Capture the private Windows state

1. Record the deployed commit with `git rev-parse HEAD`. In Task Scheduler, record which Chaos tasks are enabled, their actions and working directories, the curation path, and any custom trigger or sign-in settings. The repository can recreate the daily and optional growth tasks.
2. Pause the Chaos tasks and wait for active runs and manual Chaos commands to finish. Copy the configured data directory and private inputs as one snapshot. The data directory normally contains `history.sqlite3`, `daily-publication.sqlite3`, catalog and growth data, and token files. Include the active curation, local `.env` and TOML configuration, private exports, and any paths configured outside the project. Keep the journal with the history from the same snapshot so same-date recovery has the original playlist ID and track order.
3. For a consistent standalone copy of the listening database before a migration or while other processes may be using it, use the SQLite backup command below. It copies the history database only. Use a new destination for each backup and add `--database PATH` if you use a custom history database.

```powershell
.\.venv\Scripts\python.exe -m spotify_chaos history-backup 'E:\Private-Backups\chaos-history.sqlite3'
```

Check for `backup_created: true`. Resume the tasks you paused after the full snapshot finishes. Keep both kinds of state backup out of the public repository.

## Restore and verify

1. Restore the recorded source revision from GitHub or the bundle. Recreate the virtual environment using the [locked install steps](windows-setup.md#1-install-and-check-locally).
2. With the tasks stopped, restore the data directory and private inputs to the configured locations. If a drive, username, or project path changed, update the local configuration and reinstall the applicable tasks with the restored curation path. Keep any newer journal backed up before replacing files. An older snapshot may lack a playlist that already exists on Spotify, so reconcile dates since the snapshot before enabling publication.
3. Run `check`, `history-status`, and the synthetic `playlist-dry-run` before using the recovered state for scheduling. Use the [daily preview](windows-daily-schedule.md#preview-an-unattended-run) with `--request-budget 0` to check the current pool against the restored cache. A blocked preview can signal expired catalog entries or a shortage in the curation. Renew expired authorization locally if needed.
4. Re-register or enable the [daily task](windows-daily-schedule.md#register-the-daily-task) and optional [growth task](automatic-growth.md) after checking the paths and the recovery state. For the first live verification, check the Denver-dated scheduled log for `VERIFIED`, `profile_public: true`, `library_saved: true`, and a verified count matching the plan. Open the reported playlist in Spotify to confirm it appears in your library.
