# Windows 11 setup and troubleshooting

Complete one stage at a time. These instructions use PowerShell and call the virtual environment's Python directly, so changing PowerShell's script execution policy is unnecessary.

Every new PowerShell window may start in your Windows user folder. First enter the actual project folder containing `pyproject.toml`. A virtual environment created in another folder is a separate environment and will not contain this installation.

## Update a schema-2 installation to version 0.5.0

Follow the three-command installation stage and then the two-command read-only
probe in [catalog verification](catalog-verification.md). The existing schema-2
history database and the saved Spotify authorization can be used for the probe.

## Historical instructions for upgrading to 0.4.0

The `spotify-chaos-0.4.0.zip` source ZIP has a top-level `spotify-chaos/` folder and contains public source files only, including a clearly labeled synthetic example. It excludes `.env`, `data/`, `private/`, `.venv/`, tokens, databases, logs, caches, and private listening-history exports. Preserve those existing local files and folders. Close any running application process before updating.

Extract the ZIP to the **parent** of your existing `spotify-chaos` directory so its public source files overlay the matching project folder. Do not extract it inside the existing folder, which would create a nested `spotify-chaos/spotify-chaos/` installation. Do not delete the existing project to apply this update.

For PowerShell extraction, replace both example paths below with your actual paths before running these commands:

```powershell
Set-Location -LiteralPath 'C:\path\to\spotify-chaos'
$chaosUpdateArchive = 'C:\path\to\spotify-chaos-0.4.0.zip'
Expand-Archive -LiteralPath $chaosUpdateArchive -DestinationPath (Split-Path -Parent (Get-Location).Path) -Force
```

Reinstall the updated application using its existing virtual environment:

```powershell
.\.venv\Scripts\python.exe -m pip install --no-deps -e .
```

Version 0.4.0 adds familiarity evidence and conservative cooldown assessments. It requires a migration from schema version 1 to 2, with a local backup first. It keeps the 4096-character import metadata limit and existing dependencies. The update does not require recreating history or editing a valid source export. Before migration, verify the application version, dependency health, and isolated tests:

```powershell
.\.venv\Scripts\python.exe -m spotify_chaos --version
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -m pytest -q
```

The application version should be `0.4.0`. Stop at an error and share the safe error or test summary. Tests use temporary data, so running them does not migrate your real history. Windows validation of the previous 0.3.0 release included 299 passing tests and two expected POSIX-permission skips; it does not establish that 0.4.0 passed on Windows. Existing authorization can remain local; updating source does not require rerunning OAuth.

### Back up existing history before migration

For an existing database, run this command before `history-init` or another writable history operation:

```powershell
.\.venv\Scripts\python.exe -m spotify_chaos history-backup .\private\backups\history-before-0.4.0.sqlite3
```

Continue only after it reports `backup_created: true`. The backup command can validate and copy the supported old schema version 1 without migrating it. It uses SQLite's consistent backup operation, leaves the source intact, and refuses to overwrite an existing destination. If that filename is already used, choose a new private filename. Keep the backup local and out of chat, source ZIPs, and Git. Windows protection comes from the private directory's inherited NTFS permissions.

If your database uses a custom path, include `--database 'C:\path\to\history.sqlite3'` consistently in the backup, migration, status, and assessment commands.

### Migrate after a successful backup

Run these one at a time, stopping at an error:

```powershell
.\.venv\Scripts\python.exe -m spotify_chaos history-init
.\.venv\Scripts\python.exe -m spotify_chaos history-status
```

Status should report schema version 2, with existing listening history preserved. The migration adds Chaos artist-credit snapshot tables. Old appearances receive their known primary credit marked unverified, rather than a guessed complete artist list. Read-only status, profile, and assessment commands cannot migrate an old schema automatically. Keep the pre-migration backup private for recovery.

### Run the assessment

After migration, run the counts-only command:

```powershell
.\.venv\Scripts\python.exe -m spotify_chaos history-assess
```

It reads the existing database without changing it or contacting Spotify. Default output is the form to share for troubleshooting. Optional `--details` output contains private names, IDs, and matching appearances and should stay local. Imported primary artist credits are provisional, so `UNKNOWN` cooldown results can be expected until complete catalog credits are verified. A known-history-clear total does not mean those tracks are approved for selection. See [Decision rules](decision-rules.md) for formulas, configuration, and limits. A new installation should first follow the local-history stage below.

## 1. Install and check locally

For a new installation, install Python 3.12 or newer from [python.org](https://www.python.org/downloads/windows/), including the Python launcher. Extract or clone this repository, then open PowerShell in the `spotify-chaos` directory. These examples use Python 3.13; replace `-3.13` with your installed supported launcher version if needed.

Confirm the directory and filenames before creating an environment:

```powershell
Get-Item .\pyproject.toml, .\requirements-dev.lock
```

Create the environment and check its Python:

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe --version
```

Install the recorded dependencies and application:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.lock
.\.venv\Scripts\python.exe -m pip install --no-deps -e .
```

Then run the offline checks:

```powershell
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -m spotify_chaos check
.\.venv\Scripts\python.exe -m pytest -q
```

Stop at an error before continuing to the next stage. A pip upgrade notice is informational. The offline check and tests require no Spotify credentials. They do not prove Spotify authorization or the contents of a private history export.

## 2. Initialize local history

This stage works without setting up a Spotify app. From the project folder:

```powershell
.\.venv\Scripts\python.exe -m spotify_chaos history-init
.\.venv\Scripts\python.exe -m spotify_chaos history-status
```

The default database is `data/history.sqlite3`. A new database should show schema version 2, zero listening events, and zero Chaos appearances. Existing databases must follow the backup/migration update stages above first. `spotify_access: NOT_CONTACTED` and `playlist_created: false` are expected. Follow [History imports](history-import.md) to import an existing private JSON export. Keep the export and database out of chat and Git.

## 3. Register your Spotify app, if using catalog commands

Open the [Spotify Developer Dashboard](https://developer.spotify.com/dashboard) while signed into your own Spotify Premium account. Create an app for this personal project and select Web API access. In app settings, register this redirect URI exactly:

```text
http://127.0.0.1:8765/callback
```

Use the numeric address, not `localhost`. Scheme, port, path, case, and trailing slash must match the local configuration. In Users Management, ensure the Spotify account you will authorize is allowlisted. A browser login can succeed while later API calls return 403 if the account is not allowed.

Create the environment file only if one does not already exist, then edit it locally:

```powershell
if (-not (Test-Path -LiteralPath .env)) { Copy-Item -LiteralPath .env.example -Destination .env }
notepad .env
```

Set `SPOTIFY_CLIENT_ID` to the app's client ID. Save the existing `.env` with Ctrl+S; avoid creating `.env.txt` through Save As. PKCE does not use a client secret. Keep the client ID, tokens, and file contents local. `SPOTIFY_MARKET` is optional; set an appropriate two-letter country code only if needed. The `America/Denver` date calculation is independent of the market setting.

## 4. Authorize and check the catalog

Run these commands on your Windows computer, where both the Python callback listener and your browser can reach `127.0.0.1`:

```powershell
.\.venv\Scripts\python.exe -m spotify_chaos auth --timeout 600
.\.venv\Scripts\python.exe -m spotify_chaos catalog-check --query 'artist:Heilung' --limit 5
```

Keep PowerShell running while completing the browser flow. Read-only authorization requests no playlist-write scopes and does not create playlists. The callback is handled automatically. Do not copy the authorization URL or callback URL into chat. Share only the final success message or safe error. When authorization finishes successfully, the local token cache is saved under `data/token.json` unless configured otherwise.

A catalog response confirms read-only catalog access for this app at that time. It does not validate playlist creation permissions, the future generator, or daily scheduling.

Spotify's current policy requires initial authorization again after six months, and authorization can also be revoked earlier. Run `auth` again when the application requests it. An expired refresh token cannot be fixed by repeatedly rerunning a scheduled job.

## Troubleshooting

| Symptom | Check |
|---|---|
| `py` or Python is missing | Reopen PowerShell after installation; verify the Python launcher and installed version |
| `pyproject.toml` or the lock file is missing | Check `Get-Location` and `Get-ChildItem -Force -Name`; enable File Explorer filename extensions to spot an accidental name such as `pyproject.toml.toml` |
| Import or command not found | Run the editable install from the repository root using the same `.venv` Python |
| New history commands are missing | Confirm that the update overlaid the existing project, reinstall it, and check that `--version` reports `0.4.0` |
| History database missing | Check the project folder and the same `--database` path used during import; initialize only when deliberately creating a new database |
| Mixed history formats blocked | Use extended or standard records per database; use a separate `--database` path for the other format |
| Valid long titles were rejected by an earlier release | Update to `0.4.0`, which retains support for valid metadata up to 4096 characters without truncation, then retry the original export |
| History profile has no recent qualifying listens | Check the selected Denver date, recent-day window, minimum duration, and current exclusions; short plays remain separate from qualifying listens |
| History profile, assessment, or status blocks an old schema | Back up the correct existing database, then run `history-init` to migrate; read-only commands do not migrate it |
| History backup destination already exists | Choose a new private destination filename; the backup command never overwrites existing files |
| History backup cannot publish atomically on a filesystem | Choose a new private destination on a supported local filesystem such as NTFS; the command fails safely without an overwrite fallback |
| Assessment reports `UNKNOWN` cooldowns | Check uncertainty reasons; imported tracks have provisional primary credits, and no known block is not proof of complete metadata |
| Assessment rejects the target date | `--target-date` must be after `--as-of`; if omitted it is the following selected Denver date |
| Decision-rule configuration is blocked | Pass `--config` before the command and check exact table keys and integer ranges; flags override valid configured values |
| Read-only inspection blocks a WAL database | This release supports read-only inspection of the application's default rollback-journal database; do not delete sidecars or force immutable reads to bypass the block |
| History import blocked | Check the safe error and file format locally; a failed batch does not commit partial source or listening records |
| Newer or unrelated database blocked | Use the matching app/database pair or a fresh database path; do not rename private files over the database or reset it blindly |
| Client ID missing | Check the local `.env`; use `--env-file` before the subcommand for a different path |
| Redirect URI rejected | Compare the dashboard value and `.env` exactly; do not substitute `localhost` |
| Browser opens but callback times out | Run on your own computer, allow the local listener through applicable security software, and check port 8765 is available |
| Port already in use | Close the earlier auth process or choose another loopback port in both the dashboard and configuration |
| 401 or invalid authorization | Run `auth` again; verify that the client ID matches the token cache's app |
| 403 | Check Premium app-owner eligibility, user allowlisting, app status, and endpoint restrictions |
| 429 or quota exhausted | Stop repeated attempts; respect the application's backoff and check the API review for shared developer quota rules |
| No catalog results | Try a simpler artist or track search; check the optional market and spelling |
| Token cache cannot be read | Check the file's local permissions; rerun authorization instead of pasting token contents into a bug report |

Do not disable TLS verification or edit tokens to work around an error. Safe troubleshooting details are the command, sanitized error, Python version, and whether the offline tests pass. Token files and listening-history exports are not safe attachments for a public issue.
