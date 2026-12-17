---
title: "Running with Immich Mobile"
last-updated: 2026-12-17
---

# Running with Immich Mobile

The Immich mobile app requires HTTPS to complete the OAuth login flow. For local development, use [mkcert](https://github.com/FiloSottile/mkcert) to generate a locally-trusted certificate.

Before starting the adapter, follow the [README setup](../../README.md): copy
`.env.example` to `.env`, set the required `SESSION_ENCRYPTION_KEY`, and make
sure Redis is reachable at the configured `REDIS_URL` (default:
`redis://localhost:6379/1`). The adapter pings Redis during startup, so the
service must be running before the HTTPS command below. Keep the encryption key
stable across restarts so existing sessions remain usable.

## 1. Install mkcert and set up the local CA

```bash
# macOS
brew install mkcert

# Linux — see https://github.com/FiloSottile/mkcert#installation
```

Install the local CA into your system trust store (one-time setup):

```bash
mkcert -install
```

## 2. Generate a certificate for your local IP

Mobile devices connect over your local network, so `localhost` won't work — use your machine's IP.

```bash
# Find your local IP
# macOS
ipconfig getifaddr en0
# Linux
hostname -I | awk '{print $1}'
```

Generate the certificate (replace `192.168.1.100` with your IP):

```bash
mkcert -key-file key.pem -cert-file cert.pem 192.168.1.100
```

This creates `key.pem` and `cert.pem` in the current directory.

## 3. Start the adapter with HTTPS

```bash
uv run uvicorn main:app --reload --port 3001 \
  --host 192.168.1.100 \
  --ws websockets-sansio \
  --ssl-keyfile=key.pem \
  --ssl-certfile=cert.pem
```

This uses `uvicorn` directly because the `fastapi` CLI doesn't expose SSL options. `--ws websockets-sansio` matches what production runs — see `docs/references/uvicorn-settings.md` § "WebSocket implementation" for why the default is wrong for our Socket.IO transport. `--host` is set to your machine's IP (the same one from step 2) because the default (`127.0.0.1`) only accepts connections from the local machine. Using the specific IP rather than `0.0.0.0` limits access to your LAN interface instead of exposing the server on all network interfaces.

The server will now be available at `https://192.168.1.100:3001`.

## 4. Trust the local CA on your mobile device

The mkcert root CA must be installed on your mobile device so it trusts certificates you generate. This is a one-time step — any future certs from `mkcert` will be trusted automatically.

Find the CA certificate:

```bash
mkcert -CAROOT
# e.g. /Users/you/Library/Application Support/mkcert
```

The file you need is `rootCA.pem` in that directory.

**iOS:**

1. Transfer `rootCA.pem` to your device (AirDrop, email, or host it on a local HTTP server)
2. Open the file on the device — it will prompt you to install a configuration profile
3. Go to **Settings > General > VPN & Device Management** and install the profile
4. Go to **Settings > General > About > Certificate Trust Settings** and enable full trust for the certificate

**Android:**

1. Transfer `rootCA.pem` to your device
2. Go to **Settings > Security > Encryption & Credentials > Install a certificate > CA certificate**
3. Select the file and install it

## 5. Connect the Immich mobile app

**On Android, leave Sync remote deletions off** if your Immich version offers
it under Advanced settings. With permission to manage media, Immich can move
matching phone files to Trash when it sees a remote deletion. Moving a photo
out of a Gumnut library looks like a deletion to that library's sync session.
Server upload checks cannot protect a file from deletion on the phone.

1. Open the Immich app
2. Set the server URL to `https://192.168.1.100:3001` (your machine's IP)
3. Log in — the app will redirect to Clerk for OAuth, then back to the app

Before enabling backup, keep a separate copy of any irreplaceable originals.
Immich may still show a local photo after you move it to another library or
permanently delete it from Gumnut. If an asset exclusion applies, automatic
and manual Immich uploads of those same bytes to the original library fail.

## Troubleshooting

- **A removed photo keeps uploading or shows a backup error.** Immich can
  send the entire file before the server rejects it with HTTP 409. Retries can
  consume bandwidth. To stop repeated attempts, exclude the file's album from
  backup if appropriate for the other files in it. To deliberately add the
  original again, open the intended library in the Gumnut web app. On
  **Photos**, open **⋯** and choose **Upload to [library name]…** to select
  the original file. Let Immich sync afterward. Check that you can open the cloud copy
  before using Free Up Space, especially if the phone has been offline.
- **"Certificate not trusted" or connection refused**: Verify the certificate is installed _and_ trusted on the device (on iOS, both steps — install and enable trust — are required)
- **"Hostname mismatch"**: The IP in the server URL must match the SAN in the certificate. Regenerate the cert if your IP has changed
- **OAuth callback fails**: Ensure `OAUTH_MOBILE_REDIRECT_URI` is set correctly in your `.env` (default: `app.immich:///oauth-callback`)
- **Can't reach server**: Ensure your mobile device and dev machine are on the same network, and that no firewall is blocking port 3001

## Checking backup safety on Android

Use a test library and disposable files with independent copies. On builds
that offer [Sync remote deletions](https://github.com/immich-app/immich/blob/v3.4.2/mobile/lib/widgets/settings/advanced_settings.dart#L76-L89),
test first with it off. Then try enabling it and deny the request to manage
media. Verify the setting remains off. In each case, move one backed-up photo
to another library and permanently delete a second one from Gumnut. Sync and
verify both phone files remain readable and outside Trash. Check Free Up Space
before and after sync without confirming deletion.

With fresh test files, repeat with permission granted and the setting enabled
only on an isolated test device. Record any files moved to phone Trash, then
turn the setting off again. For surviving excluded files, check automatic and
manual uploads, retry counts and bytes transferred. Verify the source library
stays unchanged and an unrelated new photo finishes backing up.

## Monitoring Traffic

To inspect traffic from the Immich mobile client, you need a reverse proxy between the mobile client and the server. Immich uses the Flutter framework, which bypasses system proxy settings — a standard forward proxy won't see the traffic.

Set up a reverse proxy so the mobile client connects to your dev machine (which logs the traffic), and the proxy forwards requests to the actual server.

### Generic Reverse Proxy Setup

The mobile app must reach an HTTPS listener to complete OAuth. Set its server
URL to the proxy's HTTPS local endpoint. An HTTP listener can forward
already-authenticated API traffic, but it cannot complete mobile OAuth.

* Choose local listen endpoint: `https://<dev-machine-ip>:<port>`
* Configure the upstream to forward to the immich-adapter host and port
* Set Immich mobile "Server Endpoint URL" to the HTTPS local endpoint
* Ensure device can reach dev machine IP (same Wi-Fi/VPN)
* If the proxy terminates HTTPS and forwards HTTP to the adapter, forward
  `X-Forwarded-Proto: https` and preserve the original `Host` header, including
  the device-facing port. The adapter changes only the callback scheme; its
  host and port come from `Host` (`rewrite_redirect_uri` in
  [`routers/api/oauth.py`](../../routers/api/oauth.py)).
* To inspect request and response contents, terminate TLS at the proxy. The
  certificate presented to the device must be trusted there; for a local CA,
  install it on the device and enable "Allow self-signed SSL certificates" in
  the mobile client's Advanced settings.
* HTTPS pass-through can preserve OAuth, but the proxy cannot inspect the
  encrypted HTTP traffic.

### Proxyman Setup

[Proxyman's reverse-proxy setup](https://proxyman.com/docs/advanced-features/reverse-proxy)
documents an HTTP local listener. Its "Force Using SSL when connecting to
Remote Port" option enables TLS to the upstream server; it does not create an
HTTPS listener for the mobile app. Use the direct HTTPS adapter setup in
steps 1–5 above for mobile OAuth. The controls below configure the proxy
listener; they do not provide an OAuth traffic-capture workflow.

* Select "Reverse Proxy..." from the "Tools Menu"
* Check "Enable Reverse Proxy Tool" if not already checked
* Click "+" in the lower left to create a new reverse proxy
* Specify a name, a local port, and the adapter's host and port
* If the adapter uses HTTPS on a remote port other than `443`, enable
  "Force Using SSL when connecting to Remote Port". This option is available
  in Proxyman 5.17.0 or later. Proxyman uses TLS automatically when the remote
  port is `443`.
* Enable "Preserve Host in Header" so the adapter receives the device-facing host and port
* Click "Add" to create and start the reverse proxy

Proxyman's instructions show the client connecting to
`http://localhost:<local-port>`; they do not establish phone-to-Mac LAN access.
Verify that the phone can reach the configured listener before relying on these
steps. The Remote Port SSL setting applies to the Proxyman-to-adapter
connection. Use a trusted device-facing HTTPS listener for mobile OAuth as
described above.
