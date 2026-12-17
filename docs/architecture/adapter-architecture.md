---
title: "Immich Adapter Architecture"
last-updated: 2026-12-17
---

# Immich Adapter Architecture

## System boundary

`immich-adapter` presents the Immich v3 HTTP and Socket.IO contracts to unmodified Immich web, mobile, and integration clients, then translates supported operations to the Gumnut API.

```text
Immich clients
  -> FastAPI routes and Socket.IO
    -> authentication/session custody, DTO and ID translation
      -> Gumnut SDK and Gumnut API
```

The adapter owns protocol compatibility and short-lived translation state. It does not own photo storage, search indexes, user identity, or background media processing. Redis stores adapter sessions and per-session sync checkpoints; durable photo data remains in the Gumnut API.

Each request acts on exactly one Gumnut library, chosen by the adapter rather
than the client (see [Library scope](#library-scope)). Immich
library-management routes are compatibility stubs rather than a second library
model.

## Compatibility invariants

The adapter cannot add Gumnut-specific endpoints or require client changes. A Gumnut capability with no Immich-shaped home therefore has to be represented by an existing Immich contract, an explicit compatibility stub, or a documented translation compromise.

The one-library-per-request rule is more specific than a generic compatibility
stub. Immich does not expose a library selector that the adapter can map to
Gumnut, and `/api/libraries` is therefore an empty compatibility surface. The
adapter makes one selection shared across every route, because fixing
individual routes would create inconsistent authorization and data visibility.

### Library scope

A Gumnut user can own several libraries, and the Gumnut API refuses a call that
omits `library_id` when more than one is live. The adapter resolves a library
per request and scopes every Gumnut call to it:

- **Choice when library listing is permitted.** The user's stored Immich library (`immich_library_id` on
  `GET /api/users/me`, set from the Gumnut web settings) when it is usable:
  listed by `GET /api/libraries` with the caller's `role` as `owner` or
  `collaborator`. Otherwise the fallback: the oldest live library the user
  owns, so every session and device lands on the same one regardless of client
  state. Only `owner` rows are fallback candidates, so joining an older library
  never redirects uploads; a `collaborator` library is reached only by
  choosing it. A user with no usable choice and shared libraries but none of their own
  gets a `403` pointing at the web setting, because an unscoped call would let
  the Gumnut API default to a lone shared library.
- **Binding.** `get_authenticated_gumnut_client` sets the resolved id as the
  SDK client's default query parameter, so query-scoped endpoints carry it
  without the call site knowing. The calls that take `library_id` in a body or
  form get it from `get_current_library_id`. By-id routes take no library: the
  Gumnut API finds the record's own and ignores the parameter.
- **Assets that change library.** A Gumnut asset can move to another library
  and keep its id, so a by-id call reaches it wherever it is now, on a bound
  client as much as an unscoped one. Until the sync stream removes it, an
  Immich client holding the id can still read the asset, and edit its metadata
  or versions, in its new library; the Gumnut API authorizes each call against
  that library. Nothing by-id decides what the bound library contains: every
  list, count, search, event read, trash, restore, delete and face call carries
  the bound library and omits or skips a moved asset, and adding one to an
  album or stack, or drawing a face on it, is refused or reports it not
  found. A stack the asset joined elsewhere is left out, because its members
  are listed in the bound library. Responses carry no library id, so new code
  must take membership from a scoped list, never from a by-id read. The
  clients built without a library make no asset call: library resolution,
  logout and OAuth sign-in.
- **Caching and re-check.** Session-token clients cache the id on the session
  record with when it was resolved and whether it was the stored choice;
  API-key clients, which have no session, under a hashed-key Redis entry. Both
  are trusted for `LIBRARY_RECHECK_SECONDS` (five minutes; the API-key entry's
  TTL), then resolved again, so a changed choice reaches connected clients
  within minutes without a per-request Gumnut call or a push channel. A
  normal resolution costs `GET /api/libraries` then `GET /api/users/me` on an
  unscoped client. Parallel requests with the same credential, session token,
  observed library and choice provenance share one in-flight lookup and its
  conditional Redis write. Different sessions or observations resolve
  independently, so they cannot share a write's success or fallback result.
  Completed outcomes are not retained. The request originating a lookup can consume
  its successful current-user response once, before opening a sync stream or
  during the initial upload user dependency. Ordinary GET/HEAD user reads can
  also consume it. Other waiters and subsequent requests still read the user
  live. Reuse requires the same credential and a known unexpired session JWT
  (or an API key), and is discarded if credential refresh occurred. The user
  response is account-wide, so resolving a library does not change its scope.
  Mutations other than the initial upload dependency keep their live read.
  A user with no live library stays unscoped and uncached; the Gumnut API
  provisions one on first use. When the credential cannot list libraries,
  the adapter reads the existing `immich_library_id` from `GET /api/users/me`
  and requires an explicit selection. **Default** produces an actionable `403`:
  selected-library keys cannot discover the oldest owned library. The adapter
  fetches the chosen library by ID to verify key access and owner/collaborator
  eligibility, then binds and caches it normally. An inaccessible selection or
  viewer role produces `403`; granting a different library never redirects
  Immich. Owned library metadata can include trashed libraries, so subsequent
  scoped operations still enforce liveness. This path uses existing API fields
  and endpoints and needs no separate API deployment or SDK update.
- **Switching.** When a session's re-check resolves a different library — the
  choice changed, became unusable, or became usable again — the session moves
  to it; one whose library can no longer be resolved at all (the `403` above,
  or no live library) drops it. Either way its sync resets: the session's
  sync epoch advances in the same conditional write, which holds only while
  the session still records the library the request observed, so a request
  that read stale state changes nothing. Checkpoints are stored per epoch and
  acks carry the epoch they were issued for, so an ack from a stream of the
  previous library is dropped rather than resuming the new one (see
  [Session & checkpoint implementation](session-checkpoint-implementation.md)).
  A request serves only a library its session records: when its write does not
  leave the session holding the resolved library, it stays on the library it
  observed, and with none to stay on — a first resolution, or a library it
  could not drop — gets a `503` to retry. A sync stream whose session no
  longer records the library it bound sends a reset instead of streaming.
  Without a stored choice, a session that fell back stays on its library while
  the user still owns it, so restoring an older trashed library does not move
  it; new sessions pick the oldest.
- **Invalidation.** Another client can trash the chosen library mid-session.
  The Gumnut API answers a scoped call with a `404` naming that library; the
  shared HTTP client's response hook drops the cached id, so the next request
  re-resolves without waiting for the re-check (the streaming upload, on its
  own HTTP client, forwards the error explicitly). The request that discovers
  the trash still fails, and a session's sync resets, since its checkpoints
  belong to the vanished library.

## Request path

1. `AuthMiddleware` accepts an adapter session token or a Gumnut API key.
2. Session-token requests load the encrypted backend JWT from Redis; API-key requests bypass session lookup.
3. FastAPI validates generated Immich request models and route parameters.
4. The route calls typed Gumnut SDK methods when available and translates identifiers, filters, pagination, and response DTOs.
5. Global exception handling maps supported upstream failures into Immich's error envelope.
6. Asset/session mutations may emit Socket.IO events after the backend operation succeeds.

For credential custody, JWT refresh, epoch isolation, and session lifecycle, read [Session and Checkpoint Implementation](session-checkpoint-implementation.md). For room membership and realtime failure behavior, read [WebSocket Implementation](websocket-implementation.md).

### Public login configuration

The unauthenticated login page loads `GET /api/public/config` before it has a
credential. `GET /api/public/config/defaults` exposes the same payload because
the adapter's login configuration is fixed rather than admin-editable. Both
routes are implemented in `routers/api/public.py` and return a `PublicConfigDto`
projected from `FIXED_LOGIN_CONFIG` in `routers/api/constants.py`: OAuth is
enabled and auto-launched with the button text `Sign in with Gumnut`, password
login is disabled, and the login message and custom CSS are empty.

The two exact paths are listed in `AuthMiddleware.UNAUTHENTICATED_PATHS`; the
middleware does not automatically allow every route under `/api/public`.
`/api/server/config`, `/api/server/features`, and the system-config response
reuse the shared login values where their DTOs expose them, so changes to the
login contract belong in `FIXED_LOGIN_CONFIG` and its projections together.

### Security decisions not visible in route behavior

The adapter has no FastAPI CORS middleware because it serves the web bundle
from its own origin. Socket.IO has a separate origin policy: the server in
`services/websockets.py` sets `cors_allowed_origins="*"` for its handshake.
That wildcard does not bypass the connect handler's session-token check, which
accepts a mobile header, a bearer token, or the `immich_access_token` cookie.
Deployments that need credentialed cross-origin browser sockets should replace
the wildcard with an explicit origin allowlist; do not rely on this setting as
a general HTTP CORS policy.

Mobile OAuth has a deliberate security gap: providers that cannot redirect to `app.immich:///oauth-callback` are sent to the adapter's HTTPS `/api/oauth/mobile-redirect`, which then redirects to the custom scheme. Custom schemes have no OS-enforced app ownership, so another installed app could register the scheme and receive the authorization code. PKCE reduces the usefulness of an intercepted code but does not prevent interception. Universal Links or Android App Links would require publishing the mobile app's signing identity, making the hardening a mobile distribution decision rather than an adapter-only change.

The Gumnut API owns the OAuth client credentials and performs authorization URL creation and code exchange; the adapter passes its web and mobile redirect URIs through the SDK. Moving OAuth client registration to the adapter would require a coordinated backend and redirect-allowlist decision.

### Request observability

Sentry request context attaches the adapter session, public user identifier,
route, and upstream failure metadata where available. The
`ObservabilityTagsMiddleware` also classifies recognized Immich traffic as
`immich-mobile-ios`, `immich-mobile-android`, or `immich-web`. Mobile
classification prefers the `deviceType` header and falls back to the native
Immich User-Agent for transfers that omit it; browser User-Agents identify web
traffic. Uptime probes and other unknown callers remain untagged. The raw
User-Agent is recorded as the high-cardinality `user_agent.original` span
attribute, not as a Sentry tag.

The Sentry event and log hooks redact signed CDN credentials and filenames from
error event values and from log bodies and attributes. HTTP client transaction
spans likewise redact CDN query strings,
URLs, and descriptions, and add `server.address` (and a valid
`server.port`) for upstream correlation. Error, transaction and log hooks
also replace session tokens with a non-reversible session telemetry id and drop
the stack locals of library frames and session-handling modules; see
[Logging § Session tokens](../references/logging.md#session-tokens). Never put
JWTs, API keys, session tokens, or captured customer payloads in structured
fields. Upstream response severity and
aggregate degradation logging live in [Logging](../references/logging.md).

### Native request and stream metrics

The shared [`GumnutHTTPClient`](../../services/gumnut_http_client.py) emits
`gumnut.http.attempt` and `gumnut.http.attempt.duration` for every HTTP attempt,
including each SDK retry and redirect hop. This covers metadata refreshes after
cached CDN failures. The separate CDN client and direct synchronous streaming
upload client are outside this series. Bounded attributes are `http.operation`
(resource family or `other`), `http.status_class` (`1xx` through `5xx`, `none`
or `other`) and `http.outcome` (`response`, `timeout`, `error`, `cancelled`).
No raw paths, URLs, credentials or entity identifiers are added.

Timing starts in the last request hook and ends in the first response hook,
at headers, or on a terminal exception/cancellation before headers. It includes
pool/connection wait and request upload; it excludes response-body reads,
subsequent token/library hooks and SDK retry backoff. A body or later hook
failure retains one response observation; it does not add a second attempt.
These durations do not isolate pool, DNS, connect or scheduling time. The
existing credential-refresh and vanished-library hooks retain their ordering
and behavior. Native metric emission is best-effort and cannot fail requests.

The outer [`StreamMetricsMiddleware`](../../routers/middleware/stream_metrics_middleware.py)
observes the final ASGI body send outside the response-buffering middleware.
For streams that started with a 2xx response, `thumbnail.delivery` counts
`stream.outcome=complete/abort`; `sync.stream` counts `complete/abort/reset`.
Sync completion additionally requires the generator's `SyncCompleteV1` marker;
a swallowed upstream error that truncates a 200 stream counts as an abort.
Auth/metadata failures before a successful response starts are outside these
stream denominators. Completion means the adapter handed the full body to
ASGI, not proof of client receipt, application or sync acknowledgement.

Sum counter values for completed deliveries and actual attempts within matched
environment/release/configuration and workload cohorts. All API operation
families include other route traffic, so their aggregate divided by thumbnail
deliveries is a workload ratio, not a causal per-thumbnail cost. Use the
[cache counters](../references/media-variant-selection.md#cache-observability)
alongside latency, errors, sync outcomes and verified native metric retention
and drop coverage before drawing cache-capacity conclusions.

## Translation boundaries

### Identifiers

The Gumnut API uses typed string identifiers; Immich exposes UUIDs. Helpers in `routers/utils/gumnut_id_conversion.py` perform the reversible encoding/decoding. Route and converter code must use those helpers rather than casting strings ad hoc.

A client-visible UUID in a mobile log therefore needs conversion before it can be looked up through the Gumnut API. The [sync architecture debugging note](sync-stream-architecture.md#debugging-immich-mobile-logs) gives the routing rule.

### Generated DTOs and upstream compatibility

`routers/immich_models.py` is generated from the pinned Immich OpenAPI spec. Hand-built response DTOs still require behavioral verification against the tagged upstream source because schemas cannot express ordering, client feature gates, or field consumption.

Route parameter, error-envelope, generated-model, upstream-source, and version-bump rules live in [Routes, DTOs, and Upstream Compatibility](../references/routes-dtos-and-upstream-compatibility.md).

### Asset and media translation

Asset converters translate Gumnut metadata, timestamps, checksums, media variants, dimensions, ratings, and visibility into Immich response models. Several fields are not identity mappings:

- favorite and rating are one dial: rating 5 is favorite, favorite writes 5/0, and explicit rating wins when both write fields are present;
- capture-time and modified-time fallbacks differ;
- Immich's local datetime transport can carry local wall-clock components with a fictitious UTC marker;
- outgoing checksums are base64 SHA-1 even though stronger hashes exist internally;
- thumbnail selection depends on the requested/display aspect ratio;
- video upload events may wait for a renderable derived image.

The canonical rules and source anchors are in [Asset and Media Handling](../references/asset-and-media-handling.md).

### Upload forwarding and cancellation

`routers/api/assets.py::upload_asset` selects between the buffered and streaming
paths from `streaming_upload_threshold_bytes`. The streaming path is used when the
threshold is zero or a valid `Content-Length` exceeds it. With a nonzero
threshold, missing or invalid lengths, including incoming chunked transfers,
use the buffered path; this preserves multipart handling that needs a seekable
upload file.

Every upload forwarded to the Gumnut API requests `respect_exclusions=true`.
Immich requests do not reliably distinguish automatic backups from manual
selections, so this applies to both, including retries and third-party tools.
When the original matches an asset exclusion in the destination library,
the API can reject it at finalization with HTTP 409. The adapter reports a
failed upload without an asset ID or success event. A retry must preserve the
same protection.

The SHA-1 bulk check only identifies duplicates with an existing asset ID.
An asset exclusion has no such ID. Inventing a match could lead a client to
discard the only copy during cleanup. To skip transfers, an upstream client
would need to check original SHA-256 digests against the destination library
before queueing, persist a separate skipped state, keep skipped files out of
cleanup and recheck after library changes. The server must still enforce asset
exclusions at upload time in case a removal races the check.

Both paths cap the number and size of non-file fields, with limits in
`services/streaming_form_parser.py`; the streaming path also caps their total.
Streaming accepts one file part, `assetData`. The buffered path also accepts
the `sidecarData` file part that immich-go sends, and ignores it. The threshold
bounds a buffered body that has a `Content-Length`. A body without one, such as
immich-go's chunked uploads, is counted as it arrives and rejected with 413
past a fixed limit.

The buffered path also inspects seekable video files and drops iOS Live Photo
`.MOV` companions because the Gumnut API does not support live photos. The
streaming path cannot perform that seek-based detection, so setting the
threshold to `0` forwards every upload through a path that skips this check.

`services/streaming_upload.py::StreamingUploadPipeline` forwards the multipart
body through a bounded `StreamingPipe`, so the parser and upstream request apply
backpressure without buffering the complete asset. If the client disconnects
during streaming, the pipeline propagates cancellation through the pipe and
upstream request. The route handles disconnects from either path and represents
the aborted request internally as HTTP 499 (`ClientDisconnect`). The adapter
does not impose a fixed total upload deadline. Once the Gumnut API has answered
a streamed upload, the pipeline reads the rest of the body for only a short,
fixed time before it stops and returns the result.
Resumable uploads are unimplemented.

### Batch downloads

`POST /api/download/info` accepts an asset, album, or current-user selector and
returns archive groups based on original file sizes. When more than one selector
is present, the adapter gives precedence to `assetIds`, then `albumId`, then
`userId`; the default grouping target is `512 MiB`, unless the request supplies
another positive `archiveSize`. The asset that crosses the target remains in the
current group, so one large asset can form an archive larger than the target. A
group also closes once it holds 5,000 assets, the most one archive request
accepts, so every returned group is a valid archive request. Repeated asset IDs
count once, matching upstream.

`POST /api/download/archive` rejects a list of more than 5,000 asset IDs before
any backend call, and streams one member per distinct asset. Upstream instead
writes a suffixed member for each repeated ID. The adapter preflights every
requested asset before returning a response. The preflight requests the file
metadata, asset metadata, and variants needed to verify an accessible URL for
the requested rendering, a non-null file size, and a usable modified-time
fallback; one missing or inaccessible item rejects the whole archive. Successful
requests stream the signed URL selected for each member into an on-the-fly ZIP
in first-seen request order without taking custody of complete assets or
archives. CDN bodies are consumed in bounded chunks, ZIP generation uses a
dedicated bounded executor, and cancellation closes the active CDN response and
pending archive work.

Archive member names are flattened, sanitized, kept unique under
case-insensitive and Unicode-equivalent comparisons, and bounded to a filesystem
component's UTF-8 size limit. ZIP timestamps are clamped to the DOS header range.
Immich's `edited` flag selects a rung of the asset's version chain: `edited=true`
serves the current rendering; `edited=false` serves the edit base for display
variants and the position-0 uploaded bytes for `/original` and batch archives.
`POST /api/download/info` reports the position-0 upload sizes, matching the
default `edited=false` archive request. Selection rules and the `/edits` routes
that append, replace, and remove `edit` versions are in
[Asset and Media Handling](../references/asset-and-media-handling.md).

The optional `archiveName` request field controls the UTF-8-safe outer ZIP
filename through `Content-Disposition`; absent or empty names use `assets.zip`.

## Collection translation

The Gumnut API is cursor-paginated while several Immich routes expose numeric pages, full arrays, or aggregate counts. Routes use one of four shapes:

- exhaust and shape a bounded entity listing when the Immich response requires global sorting or totals;
- walk a cursor stream only to the requested numeric page plus lookahead;
- constrain an asset listing by a half-open date range;
- fetch one entity directly.

The exact patterns, caps, failure propagation, fan-out bounds, and bulk-write semantics live in [Pagination, Bulk Operations, and Concurrency](../references/pagination-bulk-and-concurrency.md). `routers/api/constants.py` owns mutable request caps.

### Album creation and retries

The Gumnut API returns `201` for a new album or `200` for an existing album
whose name matches within the library after trimming and ignoring case, and
whose other provided fields match. Conflicting provided fields return `409`.
An omitted description stays omitted in the Gumnut request; explicit null is
forwarded.

Initial asset associations are separate, chunked writes. On association
failure, the album and successful memberships remain intact for a retry,
including an album just created by this request. A `201` response cannot prove
exclusive ownership: another request may reuse the album and save memberships
before the creator's associations fail. Deleting the album would erase that
other request's saved data. Every requested asset must be reported as
added or already present before the adapter returns success. Albums
are retrieved after association succeeds to return their current total member
count, cover, and date range. The Immich create route retains its `201`
response status for both outcomes.

Deploy this handling before enabling album reuse in the Gumnut API. It also
works with an API that always returns `201` for successful album creation.

### Person filters

The Gumnut API's person filter also matches photos where the person appears
only as a body. Immich models people through faces, and its person-page actions
(feature photo, reassign, move to a new person) need the person's face on the
photo. So every person-filtered asset read the adapter makes (timeline counts
and buckets, the person's photo count, search, filter-only listings, and random
samples) passes the SDK's typed `person_link="face"` argument alongside the
required `person_ids` filter.
The people list still sorts by the person's `asset_count`, which includes body
links: a faces-only sort key would cost a counts call per person.

### Offset translation limitation

A numeric page cannot preserve the stability of an opaque cursor when entities change between requests. Duplicate or skipped rows across page boundaries are therefore possible on offset-shaped Immich routes. This is a protocol mismatch, not a condition the adapter can fully remove.

## Timeline stack collapse

Immich expects the server to collapse a stack to one tile and attach the stack summary to that survivor. The adapter implements both halves for `GET /api/timeline/bucket` when `withStacked` is enabled:

1. read stack rows, with each stack's live member IDs, in bounded chunks;
2. resolve a live timeline cover;
3. retain that cover and remove other members;
4. emit the stack UUID and live-member count on the surviving row.

### Timeline cover vs. effective primary

`routers/utils/stack_conversion.py::resolve_effective_primary` owns the selection policy for stack listings, which run it across all members. Timeline collapse applies the same order to live members only, through `select_timeline_cover`: the pinned primary when it is live, otherwise the earliest live member. It reads the live member IDs that `list_stacks` returns on each row, so collapse costs no per-stack member read however many of a stack's frames the bucket holds.

The divergence is deliberate. A trashed pinned primary can remain on a stack during the retention window. A stack listing can still show that user choice alongside live members, but using the trashed asset as the destructive timeline cover would remove every live member from the grid. The timeline therefore chooses a visible frame.

Failures degrade toward showing more photos: an unresolved stack leaves its frames uncollapsed and its summary absent. Whole-resource failure degrades the bucket the same way rather than turning the primary timeline into a 5xx.

Monthly bucket counts are not stack-collapsed because the Gumnut aggregate API has no stack-aware count. The count can overstate a month with bursts until the real bucket layout loads; fixing that requires backend aggregate support.

## Trash and restore

The adapter translates Immich soft-delete, restore, empty-trash, and permanent-delete operations into Gumnut API trash primitives.

- `DELETE /api/assets` selects soft or permanent deletion from `force`.
- Restore-all and empty-trash enumerate the entire trashed cohort before mutating it so cursor pagination does not move under the walk.
- Returned counts can be approximate because backend bulk acknowledgements do not report per-row transitions.
- Timeline/statistics requests select trashed state explicitly.
- Sync sends trash state in `deletedAt`; Socket.IO distinguishes trash, restore, and permanent delete.
- `DELETE /api/albums/{id}` moves the album to the Gumnut trash, so other
  Gumnut clients can restore it. Immich has no album trash: sync reports a
  trashed album as deleted, and the by-ID album open, update, map-marker and
  download routes return `404` for it. While the album is in trash its name
  stays reserved: creating or renaming an album to that name returns `409`,
  and Immich clients cannot restore or permanently delete the album.

`TRASH_RETENTION_DAYS` is a shared deployment contract surfaced to Immich clients. The adapter cannot discover the backend retention dynamically, so deployments must configure the same value on both sides.

## Sync and realtime

`POST /api/sync/stream` consumes the Gumnut events API, hydrates current entities, converts them to generated Immich sync models, and resumes independently per entity type. Parent-first upserts and child-first deletes protect the mobile client's local foreign keys. Details, derived streams, and recovery tradeoffs live in [Sync Stream Architecture](sync-stream-architecture.md); wire shapes live in [Immich Sync Wire Reference](../references/immich-sync-communication.md).

Socket.IO complements sync for immediate UI updates. It is best-effort: transport errors are logged and swallowed centrally so a successful backend mutation is not turned into a failed HTTP request. See [WebSocket Implementation](websocket-implementation.md) and [WebSocket Events Reference](../references/websocket-events-reference.md).

## Static web assets

The production image extracts the pinned Immich web build from the upstream server image and the FastAPI application serves it as a fallback outside `/api`. `.immich-container-tag`, `Dockerfile`, and `scripts/extract-immich-web.py` own the mechanics. Local extraction and Vite workflows live in [Running with Immich Web](../guides/running-with-immich-web.md).

This keeps the client and generated API target aligned without adding a separate production web service.

## Failure behavior

- Authentication failures reject the request before a Gumnut client is created.
- Generated DTO validation failures are adapter bugs and must not be converted into plausible fake data.
- Typed Gumnut errors are mapped centrally; rate limits are retried by the SDK and never forwarded as HTTP 429 to Immich clients.
- Per-item response endpoints translate failures only where the Immich wire contract requires per-ID results. Atomic bulk writes otherwise propagate upstream failure.
- Sync hydration failures that would advance past missing data terminate the stream without completion so the client cannot acknowledge a corrupt position.
- Realtime emit failures are non-fatal after a successful mutation.

Feature-area classifications belong in [Feature Compatibility](../references/feature-compatibility.md), not in this architecture overview. This document owns the current translation and failure behavior.
