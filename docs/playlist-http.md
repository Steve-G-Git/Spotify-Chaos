# Spotify publication transport

Version 0.10.0 connects the validated playlist workflow and local publication
journal to Spotify's Web API. The workflow uses only a fixed set of method and
path pairs under `https://api.spotify.com/v1`. Each invocation takes its bearer
token once and uses it for all requests, so a change in stored authorization
cannot switch accounts partway through that invocation. Requests have bounded
timeouts. The adapter neither follows redirects nor retries playlist requests.
Unexpected transport errors produce a fixed diagnostic without including the
request details, response text, or token. An empty or non-JSON response still
carries the actual HTTP status into the publication workflow.

The supported entry point is the Python function `publish_spotify_plan`.
It requires a validated candidate pool, OAuth token provider, durable journal,
and stable run key. The wrapper constructs a fresh transport for each call.
There is no publication command in the CLI in this release. Tests supply
mocked HTTP responses and do not use a Spotify account.

Spotify documents separate private-playlist and library scopes. The first
live test will use an explicit local entry point and verify which documented
scopes the account and library calls require for this private-playlist flow.

- [Current account and immutable account ID](https://developer.spotify.com/documentation/web-api/reference/get-current-users-profile)
- [Private playlist creation](https://developer.spotify.com/documentation/web-api/reference/create-playlist)
- [Ordered upload and read-back](https://developer.spotify.com/documentation/web-api/reference/add-items-to-playlist) and [paginated items](https://developer.spotify.com/documentation/web-api/reference/get-playlists-items)
- [Save to library](https://developer.spotify.com/documentation/web-api/reference/save-library-items) and [verify library membership](https://developer.spotify.com/documentation/web-api/reference/check-library-contains)
