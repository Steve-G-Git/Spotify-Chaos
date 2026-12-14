# Mock publication recovery

Version 0.9.0 adds a local SQLite journal to the mocked publication workflow.
Callers pass a stable run key and a `PublicationJournal` with a local path.
The journal binds that key to the playlist name, exact ordered track IDs,
the Spotify user ID used for ownership checks, and the immutable account ID.
The journal is a separate file from the listening-history database.

Before each create, upload, or library save, the workflow commits the write
intent. Only the invocation that claims a new key may write. It stores the
playlist ID before attempting to upload tracks. A repeated key with a different
account, name, or order is blocked.

A retry with the original plan uses read-back requests only. When the playlist
ID is available, the retry verifies that ID. If the creation response was
lost, it searches the account's playlist listing for a unique, owned playlist
with the run's description marker. Missing, ambiguous, or incomplete listings
remain unverified. With an identified playlist, the normal checks verify its
owner and privacy, every track in order, a stable item snapshot, and saved
library membership. Interrupted runs with incomplete remote state remain
unverified and require review. The workflow never resumes a write on retry.

The journal contains track IDs and account identifiers. Keep it local under a
private or ignored directory. A live entry point will need to retain this
journal and consistently reuse the same key for the same intended publication.
The publication workflow still has no live transport or publication CLI.
