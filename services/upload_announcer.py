"""Announces uploads to connected clients once their thumbnail can be loaded."""

import asyncio
import contextvars
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Literal

from routers.utils.cdn_client import probe_cdn_image
from utils import metrics

logger = logging.getLogger(__name__)

type AnnounceOutcome = Literal["ready", "timeout", "check_failed", "full", "shutdown"]
type Emit = Callable[[], Awaitable[object]]

# The limits come from 60 days of production uploads made through this adapter.
# Thumbnails that had to be generated took a median of 7 s (videos) and 11 s
# (images), and at most about 250 s, in large imports.
_MAX_WAIT_SECONDS = 300.0
# Checks come at 0, 1, 2.5, 4.8, 8, 13, 21, 32, 49 and 75 s, then every 30 s: at
# most 18 per upload, and an announcement is at most about 30 s late.
_FIRST_DELAY_SECONDS = 1.0
_DELAY_GROWTH = 1.5
_MAX_DELAY_SECONDS = 30.0
# Only "not found" means "not ready yet". Give up soon on any other failure, so
# an image-host outage doesn't hold every announcement for the full wait.
_MAX_FAILED_CHECKS = 3
# Leaves most of the 100 image-host connections to clients.
_MAX_CONCURRENT_CHECKS = 10
# A fast import reaches about 3 uploads a second; over the full wait that is 900.
_MAX_PENDING = 1000


class UploadAnnouncer:
    """Runs each upload's announcement exactly once, in the background.

    An upload is announced when its thumbnail answers, at a limit above, or when
    the process is asked to stop. Waiting uploads are held in memory only.
    """

    def __init__(self) -> None:
        self._check_slots = asyncio.Semaphore(_MAX_CONCURRENT_CHECKS)
        # Waiting uploads. Whoever removes an entry announces it.
        self._pending: dict[asyncio.Task[None] | None, Emit] = {}
        # asyncio keeps only weak references to tasks.
        self._tasks: set[asyncio.Task[None]] = set()
        self._stopping = False

    def announce(self, asset_id: str, thumbnail_url: str | None, emit: Emit) -> None:
        """Schedule ``emit`` and return at once."""
        if thumbnail_url is None or self._stopping:
            self._spawn(emit)
        elif len(self._pending) >= _MAX_PENDING:
            self._record("full", 0)
            self._spawn(emit)
        else:
            url = thumbnail_url
            task = self._spawn(lambda: self._announce_when_ready(asset_id, url))
            self._pending[task] = emit

    def announce_pending_now(self) -> None:
        """Announce every waiting upload, and don't wait for later ones."""
        self._stopping = True
        pending, self._pending = self._pending, {}
        for task, emit in pending.items():
            if task is not None:
                task.cancel()
            self._record("shutdown", 0)
            self._spawn(emit)

    async def close(self) -> None:
        self.announce_pending_now()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _announce_when_ready(self, asset_id: str, url: str) -> None:
        started = time.monotonic()
        outcome: AnnounceOutcome
        try:
            async with asyncio.timeout(_MAX_WAIT_SECONDS):
                outcome = await self._wait_until_ready(url)
        except TimeoutError:
            outcome = "timeout"
        except Exception:
            logger.exception("Thumbnail check failed", extra={"asset_id": asset_id})
            outcome = "check_failed"
        emit = self._pending.pop(asyncio.current_task(), None)
        if emit is None:
            return
        self._record(outcome, time.monotonic() - started)
        if outcome != "ready":
            logger.warning(
                "Announcing an upload whose thumbnail is not ready",
                extra={"asset_id": asset_id, "outcome": outcome},
            )
        await emit()

    async def _wait_until_ready(self, url: str) -> AnnounceOutcome:
        delay = _FIRST_DELAY_SECONDS
        failed_checks = 0
        while True:
            async with self._check_slots:
                status = await probe_cdn_image(url)
            if status == 200:
                return "ready"
            if status != 404:
                failed_checks += 1
                if failed_checks >= _MAX_FAILED_CHECKS:
                    return "check_failed"
            await asyncio.sleep(delay)
            delay = min(delay * _DELAY_GROWTH, _MAX_DELAY_SECONDS)

    def _spawn(self, work: Emit) -> asyncio.Task[None]:
        async def run() -> None:
            await work()

        # The empty context keeps a wait from holding the upload request's
        # state and trace in memory.
        task = asyncio.create_task(run(), context=contextvars.Context())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    @staticmethod
    def _record(outcome: AnnounceOutcome, waited_seconds: float) -> None:
        metrics.distribution(
            "upload.announcement.wait",
            waited_seconds,
            attributes={"announcement.outcome": outcome},
            unit="second",
        )


_announcer: UploadAnnouncer | None = None


def get_upload_announcer() -> UploadAnnouncer:
    global _announcer
    if _announcer is None:
        _announcer = UploadAnnouncer()
    return _announcer


async def close_upload_announcer() -> None:
    global _announcer
    if _announcer is not None:
        await _announcer.close()
        _announcer = None
