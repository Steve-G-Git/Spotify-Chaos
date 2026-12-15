# Spotify Web API capability review

Reviewed **November 14, 2026**, against Spotify's official documentation. This is a documentation review, not evidence of a successful request using your application. Phase 1 implements authentication and read-only catalog access. Playlist writes and scheduling remain future work.

## Account requirements

Development mode supports personal applications. The app owner must keep an active Spotify Premium subscription. New apps allow up to five authorized users; add the intended account in Developer Dashboard user management. A user can finish OAuth yet receive HTTP 403 when not allowlisted. Extended quota access is not a practical dependency for an individual project. [Quota modes](https://developer.spotify.com/documentation/web-api/concepts/quota-modes)

The July update raised the limit to **25 Client IDs per developer** and made development quotas shared across that developer's apps. The February migration page still contains the older one-app limit, so use the newer announcement. [July 2026 update](https://developer.spotify.com/blog/2026-07-23-web-api-quota-updates)

For new development apps, use the restricted endpoint set introduced February 11, 2026. Spotify postponed endpoint changes for existing integrations on March 9; an older app's behavior therefore does not prove a new app's capabilities. [Developer access announcement and update](https://developer.spotify.com/blog/2026-02-06-update-on-developer-access-and-platform-security)

## OAuth and unattended operation

Authorization Code with PKCE is supported and avoids distributing a client secret with this installed Python application. Generate a cryptographically random verifier, use its SHA-256 challenge, and validate an unpredictable OAuth state before exchanging the code. [PKCE flow](https://developer.spotify.com/documentation/web-api/tutorials/code-pkce-flow), [authorization code flow](https://developer.spotify.com/documentation/web-api/tutorials/code-flow)

Use `http://127.0.0.1:8765/callback` for the local browser callback and register that exact URI. HTTP is allowed for explicit loopback IP addresses; `localhost` is not allowed. HTTPS is required otherwise. [Redirect URIs](https://developer.spotify.com/documentation/web-api/concepts/redirect_uri)

Access tokens normally last one hour. **Refresh tokens last six months from initial user authorization. Refreshing does not extend that lifetime.** Persist the original authorization timestamp across refreshes and any token replacement. Calendar months are not a fixed 180-day interval; an expiry estimate must use calendar-month arithmetic. Spotify remains authoritative about token validity. Phase 1 blocks use at the estimated boundary; advance expiry warnings are planned. Require browser reauthorization when needed. An `invalid_grant` response means stop refreshing and reauthorize. Persist a replacement refresh token when returned; retain the existing one when omitted. [Refreshing tokens](https://developer.spotify.com/documentation/web-api/tutorials/refreshing-tokens)

Later GitHub Actions execution must securely persist any rotated token before ending the run. A static secret cannot update itself. Do not assume a refresh token is permanent or store it beside a public source repository. Phase 1 keeps local tokens outside version control; cloud token persistence must be implemented and tested before scheduling.

## Endpoint plan

All paths below are relative to `https://api.spotify.com/v1`.

| Purpose | Supported path and limit | Phase |
| --- | --- | --- |
| Catalog discovery | `GET /search`, maximum 10 results per type, default 5; offset at most 1000 | 1 |
| Verify a track | `GET /tracks/{id}` | Catalog verification (0.5.0) |
| Current account | `GET /me` | Publication and recent playback account binding |
| Recent playback observations | `GET /me/player/recently-played` | Optional [automatic growth](automatic-growth.md), 0.42.0 |
| Find owned playlists | `GET /me/playlists`, paginate all results | Later |
| Create playlist | `POST /me/playlists` | Later, requires live-test approval |
| Upload ordered tracks | `POST /playlists/{id}/items`, at most 100 items | Later |
| Read back uploaded tracks | `GET /playlists/{id}/items`, at most 50 per page | Later |
| Save playlist to library | `PUT /me/library`, at most 40 URIs | Later |
| Verify saved state | `GET /me/library/contains`, at most 40 URIs | Later |

Search supports artist, track, genre, year, and ISRC filters. Optionally configure a market; a valid user token's country takes priority. [Search reference](https://developer.spotify.com/documentation/web-api/reference/search)

Playlist names need not be unique. Creation must explicitly set `public: false` for the intended unpublished behavior. Ownership and a successful write do not prove the playlist has the desired library state. Phase 4 must explicitly save the created playlist through the new library endpoint and independently check the result. Test the account's actual creation/saved-state behavior during the approved live integration test. [Create playlist](https://developer.spotify.com/documentation/web-api/reference/create-playlist), [save library items](https://developer.spotify.com/documentation/web-api/reference/save-library-items), [check saved items](https://developer.spotify.com/documentation/web-api/reference/check-library-contains)

Only owned or collaborative playlists expose their items; other playlists can return HTTP 403. The new response uses `items` and nested `item`, replacing older `tracks` and `track` names. Upload order follows the supplied URI order. [Get playlist items](https://developer.spotify.com/documentation/web-api/reference/get-playlists-items), [add playlist items](https://developer.spotify.com/documentation/web-api/reference/add-items-to-playlist)


## Catalog verification follow-up

Reviewed Spotify's endpoint, migration, and rate-limit documentation on November 18, 2026. The command uses the individual Get Track endpoint with the saved user authorization. Spotify gives the user token's market priority over an explicit market. The endpoint describes `is_playable` as conditional when track relinking applies. An exact ID response may therefore establish identity and Spotify's artist credits with availability still unknown. The command rejects replacement IDs even when Spotify supplies a relinking object. The February migration guide removes bulk track lookups for development mode and lists `available_markets` and `linked_from` among the fields that can be absent. Retries count against the same per-run catalog HTTP attempt budget. [Get Track](https://developer.spotify.com/documentation/web-api/reference/get-track), [February migration guide](https://developer.spotify.com/documentation/web-api/tutorials/february-2026-migration-guide), [rate limits](https://developer.spotify.com/documentation/web-api/concepts/rate-limits), [July changelog](https://developer.spotify.com/documentation/web-api/references/changes/july-2026)

## Scopes

Request only scopes used by implemented commands. Read-only Phase 1 needs no playlist modification permissions. Later private-playlist creation and inspection need `playlist-modify-private` and `playlist-read-private`. Add `user-top-read` or `user-read-recently-played` only when consuming those sources. Public publishing requires `playlist-modify-public`. Email and playback control are unnecessary. [Scopes](https://developer.spotify.com/documentation/web-api/concepts/scopes)

There are documentation inconsistencies: the central scope index associates `user-read-private` with Search, while the Search reference does not list it as required; the generic library references list multiple entity-dependent scopes. Probe the actual new app with minimal scopes and document any required addition instead of requesting every scope in advance. Playlist library save/check scope behavior is a Phase 4 integration-test item.

## Discovery limitations and metadata

Do not depend on Recommendations, Related Artists, Audio Features, Audio Analysis, featured/category playlists, or Spotify editorial/algorithmic playlist contents for a new application. Those were restricted in 2024. Use explicit genre labels, imported listening evidence, curated seeds, and catalog searches. [November 2024 restrictions](https://developer.spotify.com/blog/2024-11-27-changes-to-the-web-api)

New development apps also lose bulk track/artist/album fetches, artist top tracks, browse categories/new releases, other-user profiles/playlists, and markets enumeration. Use individual track lookups and the current-user paths. Do not assume popularity, linked-from, available-markets, or user subscription fields are returned. [February migration guide](https://developer.spotify.com/documentation/web-api/tutorials/february-2026-migration-guide)

Track and album `external_ids` remain available after the March reversal, so use ISRC when present without requiring it. The May update adds immutable `account_id` for durable account binding; playlist ownership still needs comparison with the current user ID returned by Spotify. [March changelog](https://developer.spotify.com/documentation/web-api/references/changes/march-2026), [May changelog](https://developer.spotify.com/documentation/web-api/references/changes/may-2026)

## Rate limits and truthful results

Rate limiting uses a rolling 30-second window. Spotify does not publish one universal request count; endpoint-specific limits also exist. Respect `Retry-After`, use bounded backoff, and stop if waiting exceeds the configured retry budget. Generic advice to use bulk endpoints does not override their removal for new development apps. [Rate limits](https://developer.spotify.com/documentation/web-api/concepts/rate-limits)

Development quota exhaustion is different: HTTP 429 can contain `error.reason: "QUOTA_EXCEEDED"`. Stop and report the quota block instead of repeatedly retrying. Exact quota buckets and reset limits are not promised. [July changelog](https://developer.spotify.com/documentation/web-api/references/changes/july-2026)

A mocked test proves local behavior only. The first live read probe still needs the user's configured app and authorization. No real playlist should be reported successful until independent reads verify all required checks.
