import asyncio
import logging
import signal
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from types import FrameType

from fastapi import FastAPI

from config.exceptions import configure_exception_handlers
from config.logging import init_logging
from config.sentry import init_sentry
from config.settings import get_settings
from routers import static, well_known
from routers.api import (
    activities,
    admin,
    albums,
    api_keys,
    assets,
    auth,
    download,
    duplicates,
    faces,
    jobs,
    libraries,
    map,
    memories,
    notifications,
    oauth,
    partners,
    people,
    public,
    search,
    server,
    sessions,
    shared_links,
    stacks,
    system_config,
    system_metadata,
    tags,
    timeline,
    trash,
    users,
    view,
)
from routers.api.download import close_archive_zip_executor
from routers.api.sync import routes as sync_routes
from routers.middleware.auth_middleware import AuthMiddleware
from routers.middleware.observability_middleware import ObservabilityTagsMiddleware
from routers.middleware.stream_metrics_middleware import StreamMetricsMiddleware
from routers.utils.cdn_client import close_cdn_http_client
from routers.utils.gumnut_client import close_shared_http_client
from routers.utils.spa_static_files import SPAStaticFiles
from services import websockets
from services.streaming_upload import close_streaming_http_client
from services.thumbnail_cache import close_thumbnail_cache
from services.upload_announcer import close_upload_announcer, get_upload_announcer
from services.video_cache import close_video_cache
from utils.redis_client import check_redis_connection, close_redis_client

init_logging()
init_sentry()

logger = logging.getLogger(__name__)


def _warn_on_web_bundle_drift() -> None:
    # The marker is written by scripts/extract-immich-web.py. It only exists
    # on developer machines that have run the extraction; CI and fresh
    # clones silently skip this check.
    tag_file = Path(".immich-container-tag")
    marker_file = Path("static/.extracted-tag")
    if not (tag_file.exists() and marker_file.exists()):
        return
    expected = tag_file.read_text().strip()
    actual = marker_file.read_text().strip()
    if expected != actual:
        bar = "=" * 72
        logger.warning(
            "\n%s\n"
            "  IMMICH WEB BUNDLE IS STALE\n"
            "  .immich-container-tag: %s\n"
            "  static/.extracted-tag: %s\n"
            "  Run: ./scripts/extract-immich-web.py -f ./static\n"
            "%s",
            bar,
            expected,
            actual,
            bar,
        )


# Bounds how long announcing can hold up a stop. Sending 1,000 events takes under
# a second.
_ANNOUNCE_BEFORE_STOP_SECONDS = 2.0
# How long uploads that are still running keep the WebSockets open, so they can
# be announced too. Hosts commonly kill the process within this time anyway.
_UPLOADS_BEFORE_STOP_SECONDS = 30.0


def _announce_waiting_uploads_on_sigterm() -> None:
    """Announce waiting uploads when the process is asked to stop.

    Uvicorn closes every WebSocket before it runs the lifespan shutdown, which
    is too late to tell anyone. So this runs first, then uvicorn's own handler.
    Requests are served as usual until then.
    """
    if threading.current_thread() is not threading.main_thread():
        return
    stop_server = signal.getsignal(signal.SIGTERM)
    if not callable(stop_server):
        return
    loop = asyncio.get_running_loop()
    tasks: set[asyncio.Task[None]] = set()

    async def announce_then_stop(signum: int) -> None:
        announcer = get_upload_announcer()
        try:
            async with asyncio.timeout(_ANNOUNCE_BEFORE_STOP_SECONDS):
                await announcer.close()
            async with asyncio.timeout(_UPLOADS_BEFORE_STOP_SECONDS):
                await announcer.wait_for_uploads()
            # Lets the sockets send what was just queued.
            await asyncio.sleep(0.1)
        except TimeoutError:
            logger.warning("Stopping before every upload was announced")
        finally:
            stop_server(signum, None)

    def handle_sigterm(signum: int, _frame: FrameType | None) -> None:
        loop.call_soon_threadsafe(
            lambda: tasks.add(loop.create_task(announce_then_stop(signum)))
        )

    signal.signal(signal.SIGTERM, handle_sigterm)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Lifespan context manager to handle startup and shutdown tasks.
    Code before yield runs on startup, code after yield runs on shutdown.
    """
    # Startup: verify required services are available
    await check_redis_connection()

    settings = get_settings()
    if settings.streaming_upload_threshold_bytes == 0:
        logger.warning(
            "streaming_upload_threshold_bytes=0: all uploads use streaming path, "
            "which skips iOS live photo .MOV detection"
        )

    _warn_on_web_bundle_drift()
    _announce_waiting_uploads_on_sigterm()

    yield
    await close_upload_announcer()
    await close_thumbnail_cache()
    await close_video_cache()
    # Ensure singleton HTTP clients are closed on shutdown
    await close_shared_http_client()
    await close_cdn_http_client()
    close_streaming_http_client()
    await close_archive_zip_executor()
    # Close Redis client
    await close_redis_client()


app = FastAPI(
    title="Immich Adapter for Gumnut",
    version="0.1.0",
    description="Adapts the Immich API to the Gumnut API",
    lifespan=lifespan,
)

configure_exception_handlers(app)

# Add authentication middleware
app.add_middleware(AuthMiddleware)

# Attach `user_agent.original` to Sentry spans. Added last so it wraps
# outermost in the Starlette stack and runs before auth — guarantees the
# attribute is attached even on 401s from `AuthMiddleware`.
# See routers/middleware/observability_middleware.py.
app.add_middleware(ObservabilityTagsMiddleware)
# Outside the BaseHTTPMiddleware layers: observe the actual final ASGI send.
app.add_middleware(StreamMetricsMiddleware)

# Mount Socket.IO app first
app.mount("/api/socket.io", websockets.socket_app)

# Then include other routers
app.include_router(activities.router)
app.include_router(admin.router)
app.include_router(albums.router)
app.include_router(api_keys.router)
app.include_router(assets.router)
app.include_router(auth.router)
app.include_router(download.router)
app.include_router(duplicates.router)
app.include_router(faces.router)
app.include_router(jobs.router)
app.include_router(libraries.router)
app.include_router(map.router)
app.include_router(memories.router)
app.include_router(oauth.router)
app.include_router(notifications.router)
app.include_router(partners.router)
app.include_router(people.router)
app.include_router(public.router)
app.include_router(search.router)
app.include_router(server.router)
app.include_router(sessions.router)
app.include_router(shared_links.router)
app.include_router(static.router)
app.include_router(well_known.router)
app.include_router(stacks.router)
app.include_router(sync_routes.router)
app.include_router(system_config.router)
app.include_router(system_metadata.router)
app.include_router(tags.router)
app.include_router(timeline.router)
app.include_router(trash.router)
app.include_router(users.router)
app.include_router(view.router)

# Mount static files at root - must be last to avoid conflicts with API routes
# Use SPAStaticFiles to serve index.html for SPA routes (e.g., /auth/login)
app.mount("/", SPAStaticFiles(directory="static", html=True), name="staticFileHosting")
