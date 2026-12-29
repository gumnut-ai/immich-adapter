---
title: "WebSocket Implementation"
last-updated: 2026-12-29
---

# WebSocket Implementation

The adapter mounts a Socket.IO ASGI application at `/api/socket.io`. It provides best-effort realtime hints alongside the authoritative HTTP and sync-stream paths.

For event names, payloads, client consumers, and exact triggers, read the [WebSocket Events Reference](../references/websocket-events-reference.md). `services/websockets.py::WebSocketEvent` and router emit call sites remain the code authority.

## Topology

`main.py` mounts the Socket.IO application created in `services/websockets.py`. Every accepted socket joins two rooms:

```text
user room:    one user, all connected sessions
session room: one adapter session, all sockets for that session
```

User-scoped events update every connected device owned by the user. Session-scoped events target one login, which lets session revocation reach only the affected client's sockets (see [Session revocation](#session-revocation)). python-socketio logs room names at INFO, so the session room is named `session:<telemetry id>` (`config/telemetry.py::session_telemetry_id`) rather than the session's bearer token.

`services/websockets.py` keeps a socket-ID-to-user-ID map so the disconnect handler can include the user ID in its log. python-socketio owns room membership and removes disconnected sockets from their rooms. The service runs in the application's asyncio event loop.

The WebSocket transport underneath Socket.IO is selected by Uvicorn. See [Uvicorn Runtime Settings](../references/uvicorn-settings.md) for the protocol choice and deployment owners.

Socket.IO applies its own origin check independently of FastAPI HTTP CORS. The
server is configured with `cors_allowed_origins="*"` in
`services/websockets.py`, so the Socket.IO handshake's origin policy is not a
statement about ordinary HTTP routes. The connect handler still requires a
session token from one of the supported credential locations below. A
deployment that needs credentialed cross-origin browser sockets should replace
the wildcard with an explicit origin allowlist.

## Authentication

Immich clients send the same adapter session token used by HTTP requests:

| Client path | Credential location |
|-------------|---------------------|
| Web | `immich_access_token` cookie |
| Mobile | `x-immich-user-token` header |
| Alternate mobile/client | Bearer token |

The connect handler:

1. extracts a session token from the supported header/cookie precedence;
2. rejects a missing or malformed token;
3. loads the session from Redis and rejects an expired or unknown session;
4. joins the socket to the user and session rooms;
5. records the socket mapping;
6. loads the session again and rejects the socket if it was deleted in the meantime (see [Session revocation](#session-revocation));
7. emits the current server version to the connecting client.

The client never sends the encrypted backend JWT to Socket.IO. Session custody and refresh are described in [Session and Checkpoint Implementation](session-checkpoint-implementation.md).

## Emission interface

Callers use the public wrappers in `services/websockets.py`:

- `emit_user_event` — one event to a user's room;
- `emit_user_event_per_id` — concurrent one-ID events for wire contracts that require them;
- `emit_session_event` — one event to a session room;
- `close_session_sockets` — `on_session_delete` to a session room, carrying the session's public id rather than its token, then a server disconnect of every socket in that room.

Pydantic payloads are serialized with `model_dump(mode="json")`, so UUIDs, datetimes, and enums use their JSON forms. Callers should pass typed DTOs or the explicitly supported scalar/list shapes instead of pre-serializing arbitrary JSON.

Event payload and trigger details deliberately live in the [event reference](../references/websocket-events-reference.md). That reference and the affected router call site must move together when an event's timing changes.

## Session revocation

After a session-store delete returns, logout and the session-delete routes call
`close_session_sockets`. It sends `on_session_delete` to the session room, then
disconnects its sockets. A disconnect removes the socket from all of its rooms,
including the user room, so a deleted session stops receiving the user's events
even if its client ignores `on_session_delete`; leaving only the session room
would not.

The routes handle store errors differently. Logout logs a delete error but
still calls `close_session_sockets`, clears its cookies, and returns success.
Bulk session deletion logs a failed per-session delete and continues without
closing that session's sockets; deleting one session propagates the store error.
A successful logout response or socket disconnect therefore does not prove
server-side token revocation when the store delete failed. If Redis still has
the session record, a later socket connection with that token can be accepted.

Neither Immich client retries a server-initiated disconnect: web reconnects
after the next login, and mobile builds a new socket when it next connects. A
reconnect with a token whose session record was deleted is rejected by the
connect handler. Deleting all other sessions never targets the caller's own
session, so the caller's sockets stay connected.

OAuth login creates sessions without a Redis TTL, so a session does not expire on its own while a socket is connected; a session created with an expiry would need its own disconnect.

The connect handler reads the session again after joining its rooms, so a socket
that connects while its session is being deleted is either closed with the
session room or refused. Socket.IO 5.18 treats these handshakes as pending until
authentication finishes. Revoking a pending socket immediately removes it from
the user and session rooms and marks the handshake for refusal. If the
transport drops during the handshake, the adapter clears its tracking and
Socket.IO room membership.

The server uses an in-memory client manager, so revocation and emits reach only
sockets on the process that handled the request.

## Delivery and failure semantics

Realtime emission is best-effort relative to the HTTP mutation: the emit helpers are awaited by their caller — at nearly all call sites this happens inside the request, so emission precedes the HTTP response, though uploads are announced from a background task (see the event reference) — but `emit_user_event` and `emit_session_event` catch `SocketIOError`, log at warning with exception context, and return normally.

This boundary is load-bearing: a photo mutation that committed in the Gumnut API must not be reported as failed merely because a client disconnected during notification. Call sites must not add duplicate `try/except SocketIOError` wrappers.

A user with no connected sockets is a successful no-op. Payload construction errors occur before transport emission and remain ordinary adapter failures; they are not swallowed by the transport boundary.

### Uploads waiting at shutdown

`on_upload_success` events that wait for a thumbnail are held in process memory
only. Uvicorn closes every socket before the application's shutdown code runs,
so on SIGTERM the adapter first tries to send the waiting events. If that wait
completes, it keeps the sockets open while uploads still running finish
announcing, subject to a second bounded wait. If either wait expires, it logs
and lets Uvicorn stop; some upload events may not be delivered. A thumbnail
announced this way may show as broken in Immich web until a reload.

A crash, a forced kill, or a web client disconnected during shutdown can also
miss the event. The upload itself is safe, and web shows it after a reload.

## Client convergence

Web clients use realtime events for immediate UI refresh. Mobile clients also consume supported realtime sync payloads, but the normal sync stream and checkpoints remain the durable convergence path. A missed Socket.IO event therefore delays visibility; it does not change the source of truth.

Bulk writes that return no updated asset payload normally skip an extra read solely to manufacture a realtime DTO. Mobile sync and web optimistic updates cover those flows unless observed client behavior proves otherwise. The rationale and caller rules live in [Asset and Media Handling](../references/asset-websocket-emission.md#websocket-emission).

## Verification

`tests/unit/api/test_websockets.py` covers credential precedence, connection rejection/acceptance, room membership, disconnect cleanup, serialization, targeting, and swallowed transport failures. `tests/unit/api/test_session_ids.py` drives each revocation route against the real Socket.IO room manager and checks that a deleted session's sockets receive no later user events while the caller's do. Runtime protocol configuration is pinned separately by `tests/unit/config/test_uvicorn_ws_config.py`.
