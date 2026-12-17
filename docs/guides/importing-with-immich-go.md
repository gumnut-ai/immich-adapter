---
title: "Importing with immich-go"
last-updated: 2026-12-17
---

# Importing with immich-go

[immich-go](https://github.com/simulot/immich-go) is a standalone CLI that pushes
a photo/video library into an Immich server directly over the REST API — no web
or mobile app involved. It works against the adapter, so it can bulk-import a
local folder (or a Google Photos Takeout archive) into the Gumnut API.

## Authentication: use a Gumnut API key

immich-go authenticates with the `x-api-key` header on every request. The adapter
accepts that header and forwards its value to the Gumnut API as the caller's
credential (see `routers/middleware/auth_middleware.py`). The value must be a
**Gumnut API key** (an `apikey_...` string), which the Gumnut backend validates
directly — the adapter does not mint, store, or verify keys itself.

**Get a key from the Gumnut app, not from Immich.** Mint a Gumnut API key with
**write** access from your Gumnut account, then pass it to immich-go. Minting a
key is a credential-management operation that the Gumnut API only allows from a
first-party (browser) session, so the adapter's own Immich "API Keys" settings
page cannot create one — the adapter authenticates to the Gumnut API with a
delegated OAuth token, which is not permitted to mint keys. That Immich-side page
is therefore a non-functional stub; ignore it and use the key from your Gumnut
account.

A key needs **write** scope to upload; add **delete** scope too if you plan to use
immich-go subcommands that remove or replace assets.

The key must cover the library selected in the **Immich** section of your
Gumnut web settings. For a key limited to selected libraries, select a specific
library covered by the key; **Default** is not supported and returns `403`.
You must be an owner or collaborator in the selected library. All-libraries
keys can use **Default**, which resolves to the oldest live library you own.
A key covering only another library receives `403` rather than sending the
import there. See [Library scope](../architecture/adapter-architecture.md#library-scope)
for unavailable choices and when setting changes take effect.

## Running an import

Point immich-go at a running adapter and pass your key:

```bash
immich-go upload from-folder \
  --server http://localhost:3001 \
  --api-key apikey_your_key_here \
  /path/to/photos
```

immich-go prefixes every request with `/api`, so `--server` is the adapter's base
URL (no `/api` suffix). Against a deployed adapter, use its public URL instead of
`localhost:3001`.

## What immich-go does under the hood

For a `upload from-folder` run, immich-go:

1. Handshakes: `GET /api/server/ping` (expects `{"res":"pong"}`), `GET /api/users/me`,
   `GET /api/server/media-types`, then `GET /api/server/about` — whose `version`
   must be a valid semver string (the adapter reports the Immich version from
   `.immich-container-tag`, which satisfies this).
2. Builds a client-side index of what the server already has via paginated
   `POST /api/search/metadata`, and skips assets whose checksum (base64 SHA-1) or
   filename+size already match. Modern immich-go does **not** call
   `/api/assets/bulk-upload-check`.
3. Uploads each remaining asset with `POST /api/assets` (multipart `assetData`,
   plus `sidecarData` when an XMP sidecar exists, which the adapter ignores).
   immich-go v0.32.0 streams the multipart body without a known
   `Content-Length`; with a nonzero streaming threshold, the adapter buffers
   that request and rejects it with 413 above 1 GiB. Later immich-go versions
   may use different request framing.
   immich-go sends an `x-immich-checksum` header, but the adapter does not use
   that header for upload-time duplicate detection. It forwards the file to the
   Gumnut API, which may report a duplicate; the adapter then returns Immich's
   duplicate status. This applies to both buffered and streaming uploads.
4. Optionally creates albums with their initial asset membership
   (`POST /api/albums` with `assetIds`). Other album updates can add assets
   through `PUT /api/albums/{id}/assets`.

## Troubleshooting

- **409 after moving or permanently deleting a file.** An asset exclusion can
  prevent the same original from returning to that library. Retrying the
  import may transfer the bytes again. To add the file back deliberately,
  open the intended library in the Gumnut web app. On **Photos**, open **⋯**
  and choose **Upload to [library name]…** to select the original file.
- **401 on every call after the ping succeeds**: the `x-api-key` value isn't a
  valid Gumnut API key, or it lacks write scope. The unauthenticated ping/version
  endpoints answer without a key, so a bad key first surfaces at `GET /api/users/me`.
- **"invalid semantic version" at connect time**: `.immich-container-tag` must hold
  a semver value (e.g. `v3.1.0`); immich-go parses `/api/server/about`'s `version`
  and aborts if it can't.
- **413 on a large video**: the adapter selects the upload path from the headers
  it receives, not the client name. With a nonzero
  `STREAMING_UPLOAD_THRESHOLD_BYTES`, a valid `Content-Length` above that
  threshold uses streaming; a request without a valid length is buffered and
  rejected above 1 GiB. Immich web and mobile v3.2.0 build multipart uploads
  from known-size files, but in a proxied or hosted deployment verify that a
  valid `Content-Length` reaches the adapter before relying on a particular
  client. See [upload forwarding](../architecture/adapter-architecture.md#upload-forwarding-and-cancellation)
  for the threshold and streaming-path behavior.
