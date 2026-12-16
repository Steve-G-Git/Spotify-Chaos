# Security and private data

The application runs locally with a private SQLite database and local Spotify
authorization. On Windows, the optional scheduled task uses the same local
state and the public playlist permission already authorized by the user.

## Authentication

Authorization Code with PKCE needs the app's client ID, a short-lived verifier, and a checked callback state. It does not require a client secret. The initial browser callback uses `http://127.0.0.1:8765/callback` because Spotify allows HTTP for numeric loopback addresses. External redirects must not be substituted for this local flow.

The application stores access and refresh tokens in an ignored local JSON file. Writes use a temporary file and atomic replacement to reduce corruption risk. On POSIX systems the token file uses mode 0600. On Windows, file mode bits do not provide the same protection: keep the project inside your Windows user profile and use NTFS permissions to restrict token-file access to your account and necessary system administrators. Do not place `data/` in a broadly shared or automatically published folder.

The local cache is not encrypted storage. Anyone who can read the file may be able to use its credentials. Use full-disk encryption and protect your Windows account as appropriate.

Spotify may rotate a refresh token. A refresh response's new token must replace the stored token atomically; if the response omits it, keep the existing token. Rotation does not extend the current documented six-month authorization lifetime. Reauthorization is required when that lifetime ends or authorization is revoked.

## Repository hygiene

Keep `.env`, token caches, logs, SQLite files and backups, and private Spotify exports out of Git. The example environment file contains placeholders only. Review `git status` before committing or publishing, especially after importing data.

Do not publish credentials in issue descriptions, screenshots, shell command arguments, workflow artifacts, or test output. Enter configuration in your local editor or an appropriate secret-management interface. Never paste secrets into chat. Redacted logging is a second defense, not permission to log request bodies or raw OAuth responses.

If a token is exposed, revoke the application's access from your Spotify account and authorize again. Removing a committed token from the latest file does not remove it from Git history.

## Listening-history privacy

History exports can contain detailed timestamps, device or platform information, and other private account metadata. Import processing reads files locally and stores only the music identities, timestamps, durations, source provenance, and related application records needed by the history layer. It does not send exports to Spotify or any other service. Keep original exports in `private/` or another protected local directory, and keep the database under the ignored `data/` directory unless a deliberately private alternative is configured.

The SQLite database is not encrypted by the application. Protect it with the same Windows account and filesystem permissions used for tokens. Database sidecar files, backups, and copies are private too. Close application processes before making a plain file copy of the database. Use the [backup and restore guide](backup-and-restore.md) to preserve the history and publication journal together.

CLI import reports contain counts and safe errors. Do not attach raw records, the database, token files, `.env`, authorization URLs, or callback URLs to chat or public issues. Filenames and imported source names are kept locally for provenance; they are not an invitation to publish exports. A source hash identifies file content but does not prove the data is trustworthy or catalog-verified.

Blue October and configured exclusions are checked during parsing and again at storage entry. Export metadata can omit collaborators, and a Spotify track URI can be stale or forged. Imported rows are not independent catalog verification. Before future selection or publication, fetch complete catalog credits and enforce absolute exclusions again.

Phase 2 source update ZIPs contain public application files only. Preserve existing `.env`, `data/`, `private/`, exports, and `.venv/` when applying an update. Do not replace them with empty folders or include them in a shared source archive. Any backup containing private files must remain private.

## Future GitHub Actions boundary

Before automation is enabled, private SQLite history and refresh-token updates need durable storage with concurrency controls. A public source repository is not that storage. Workflow logs and uploaded artifacts must not contain the database, private exports, or token cache. Treat all music-history data as private by default.

GitHub Actions secrets can provide initial credentials, but a rotated refresh token cannot remain only on an ephemeral runner. The durable secure update mechanism must be implemented and tested before scheduling. No workflow should grant broad repository or account permissions merely to avoid designing this step.

The first live playlist integration test remains gated on explicit owner approval. That test will request only the additional scopes required by the supported playlist and library endpoints after another review of the current Spotify documentation.
