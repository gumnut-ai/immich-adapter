---
title: "Running with Immich Web"
last-updated: 2026-12-21
---

# Running with Immich Web

There are two ways to run the Immich web UI locally: using pre-built static files (simpler) or running the Vite dev server from source (needed for frontend changes).

Both approaches require the adapter to be running — see the [README](../../README.md) for setup instructions.

Before starting the adapter, copy `.env.example` to `.env`, generate and set
the required `SESSION_ENCRYPTION_KEY`, and start Redis at the configured
`REDIS_URL` (default: `redis://localhost:6379/1`). The adapter pings Redis
during startup, so it will not start until that service is reachable. Keep the
encryption key stable across restarts so existing sessions remain usable.

## Option 1: Static Files

The simplest way to run the Immich web UI locally is to extract the pre-built static files from the Immich Docker image. The adapter serves them directly on port 3001 — no separate web server needed.

```
Browser (localhost:3001)
  → immich-adapter (serves static files + API)
    → the Gumnut API (localhost:8000)
      → Clerk (OAuth provider)
```

For details on how the adapter handles requests in this setup, see the [adapter architecture doc](../architecture/adapter-architecture.md).

### Prerequisites

1. **Docker** running locally
2. **Gumnut API backend** running on `localhost:8000` (refer to the Gumnut API's own setup instructions)
3. **Clerk OAuth configured** on the Gumnut API backend (the backend's `CLERK_OAUTH_CLIENT_ID` set to a real value, not the placeholder)
4. **Redis** running at the `REDIS_URL` configured for the adapter
5. **immich-adapter** running on `localhost:3001`

### Extract Immich web files

Run the extraction script to pull the web files from the Immich Docker image into `static/`:

```bash
./scripts/extract-immich-web.py -f ./static
```

The script reads the Immich version from `.immich-container-tag`, pulls `ghcr.io/immich-app/immich-server:<tag>`, and copies the pre-built web files into `static/`. The `-f` flag overwrites any existing files.

The script also writes a marker file `static/.extracted-tag` recording which tag it extracted. The adapter reads this marker at startup and logs a loud warning if it no longer matches `.immich-container-tag` — your cue to re-run the extraction. CI and fresh clones (no marker present) are unaffected.

Other useful options:

```bash
./scripts/extract-immich-web.py -f -s ./static   # Skip pull if image already exists locally
```

To try a different Immich image, enter its tag when prompted. This replaces
any static files from the previous extraction.

```bash
printf 'Immich image tag: '
IFS= read -r immich_tag
./scripts/extract-immich-web.py -f -t "${immich_tag:?Enter an Immich image tag}" ./static
```

### Verify the setup

1. Open http://localhost:3001 in your browser
2. The app should redirect to Clerk for OAuth authentication
3. After signing in, you should be redirected back to the Immich web UI

### Troubleshooting

- **Docker extraction errors** (`Failed to pull image`, `Failed to create container`, or `Failed to extract web files from container`): The script prints Docker's own diagnostic after the generic error, which identifies whether the daemon, registry/image, or container operation needs attention. If `--skip-pull` reports that the image is not found locally, remove that flag to allow the script to pull it.
- **OAuth `invalid_client` error**: Check that `CLERK_OAUTH_CLIENT_ID` in the Gumnut API backend's `.env` is set to a real value (not the placeholder)
- **OAuth `redirect_uri` mismatch**: Add `http://localhost:3001/auth/login` as an allowed redirect URI in the Clerk OAuth application settings
- **OAuth `invalid_scope` error**: Enable the `openid`, `email`, and `profile` scopes on the Clerk OAuth application

## Option 2: Dev Server

If you need to modify the Immich web UI or debug frontend behavior, you can run the Immich web dev server from source instead. This uses Vite's hot-reload on port 3000 and proxies API requests to the adapter.

```
Browser (localhost:3000)
  → Vite dev server proxy (/api/*)
    → immich-adapter (localhost:3001)
      → the Gumnut API (localhost:8000)
        → Clerk (OAuth provider)
```

### Prerequisites

1. **Gumnut API backend** running on `localhost:8000` (refer to the Gumnut API's own setup instructions)
2. **Clerk OAuth configured** on the Gumnut API backend (the backend's `CLERK_OAUTH_CLIENT_ID` set to a real value, not the placeholder)
3. **Redis** running at the `REDIS_URL` configured for the adapter
4. **immich-adapter** running on `localhost:3001`
5. The [Immich repository](https://github.com/immich-app/immich) checked out
   at the version in `.immich-container-tag` and cloned as a sibling directory
   (`../immich/`)

### Build and run Immich web

Start in the `immich-adapter` repository root. Run these steps in the same
shell so each command starts from the directory left by the previous step.

1. **Install the Immich workspace and build its TypeScript SDK** (shared by
   the web app):

```bash
cd ../immich
pnpm install
pnpm --filter @immich/sdk build
```

2. **Start the Immich web dev server**, pointing it at the adapter:

```bash
cd web
IMMICH_SERVER_URL=http://localhost:3001/ pnpm run dev
```

The web app will be available at http://localhost:3000. The Vite dev server proxies all `/api` requests to the immich-adapter via the `IMMICH_SERVER_URL` environment variable.

### Verify the setup

1. Open http://localhost:3000 in your browser
2. The app should redirect to Clerk for OAuth authentication
3. After signing in, you should be redirected back to the Immich web UI

### Troubleshooting

- **404 errors from the proxy**: Ensure the immich-adapter is actually running on port 3001 and no other service is using that port
- **OAuth `invalid_client` error**: Check that `CLERK_OAUTH_CLIENT_ID` in the Gumnut API backend's `.env` is set to a real value (not the placeholder)
- **OAuth `redirect_uri` mismatch**: Add `http://localhost:3000/auth/login` as an allowed redirect URI in the Clerk OAuth application settings
- **OAuth `invalid_scope` error**: Enable the `openid`, `email`, and `profile` scopes on the Clerk OAuth application

## Monitoring Traffic

Use the developer tools in your web browser to inspect API requests and responses between the Immich web client and the adapter.
