"""Announces uploads to connected clients once their thumbnail can be loaded."""

import asyncio
import contextvars
import logging
import time
from collections.abc import Callable, Coroutine, Iterable, Iterator
from contextlib import contextmanager
from typing import Any, Literal, NamedTuple

from routers.utils.cdn_client import probe_cdn_image
from utils import metrics

logger = logging.getLogger(__name__)

type Outcome = Literal["ready", "timeout", "check_failed", "full", "shutdown"]
type Work = Coroutine[Any, Any, object]
type Emit = Callable[[], Work]

# The limits come from 60 days of production uploads made through this adapter.
# Thumbnails that had to be generated took a median of 7 s (videos) and 11 s
# (photos). 99% were ready within 255 s, and all of them within 300 s.
MAX_WAIT_SECONDS = 300.0
# Checks slow down from 1 s apart to 30 s apart: 17 in a full wait.
_FIRST_DELAY_SECONDS = 1.0
_DELAY_GROWTH = 1.5
_MAX_DELAY_SECONDS = 30.0
# Only "not found" means "not ready yet". Give up soon on any other failure, so
# a CDN outage doesn't hold every announcement for the full wait.
_MAX_FAILED_CHECKS = 3
# Leaves most of the 100 CDN connections to clients.
_MAX_CONCURRENT_CHECKS = 10
# A fast import reaches about 3 uploads a second; over the full wait that is 900.
_MAX_PENDING = 1000


class _Waiting(NamedTuple):
    task: asyncio.Task[object]
    emit: Emit
    started: float


class UploadAnnouncer:
    """Runs each upload's announcement exactly once, in the background.

    An upload is announced when its thumbnail answers, at a limit above, or when
    the process is asked to stop. Waiting uploads are held in memory only.
    """

    def __init__(self) -> None:
        self._check_slots = asyncio.Semaphore(_MAX_CONCURRENT_CHECKS)
        # By asset ID. Whoever removes an entry announces it.
        self._waiting: dict[str, _Waiting] = {}
        # asyncio keeps only weak references to tasks.
        self._tasks: set[asyncio.Task[object]] = set()
        self._stopping = False
        self._uploads_running = 0

    def announce_now(self, emit: Emit) -> None:
        """Run ``emit`` in the background."""
        self._spawn(emit())

    def announce_when_ready(
        self, asset_id: str, thumbnail_url: str | None, emit: Emit
    ) -> None:
        """Run ``emit`` in the background once the thumbnail can be loaded."""
        if asset_id in self._waiting:
            return
        if thumbnail_url is None or self._stopping:
            self.announce_now(emit)
        elif len(self._waiting) >= _MAX_PENDING:
            self._record("full", 0)
            self.announce_now(emit)
        else:
            task = self._spawn(self._wait_then_announce(asset_id, thumbnail_url))
            self._waiting[asset_id] = _Waiting(task, emit, time.monotonic())

    def forget(self, asset_ids: Iterable[str]) -> None:
        """Drop waiting uploads that were trashed or deleted."""
        for asset_id in asset_ids:
            if waiting := self._waiting.pop(asset_id, None):
                waiting.task.cancel()

    async def close(self) -> None:
        """Announce every waiting upload, and stop waiting for later ones."""
        self._stopping = True
        all_waiting, self._waiting = self._waiting, {}
        for waiting in all_waiting.values():
            waiting.task.cancel()
            self._record("shutdown", time.monotonic() - waiting.started)
            self.announce_now(waiting.emit)
        await asyncio.gather(*self._tasks, return_exceptions=True)

    @contextmanager
    def upload_running(self) -> Iterator[None]:
        """Mark an upload request, for ``wait_for_uploads``."""
        self._uploads_running += 1
        try:
            yield
        finally:
            self._uploads_running -= 1

    async def wait_for_uploads(self) -> None:
        """Return once no upload is running and every announcement was sent."""
        while self._uploads_running or self._tasks:
            await asyncio.sleep(0.1)

    async def _wait_then_announce(self, asset_id: str, url: str) -> None:
        outcome: Outcome
        try:
            async with asyncio.timeout(MAX_WAIT_SECONDS):
                outcome = await self._wait_until_ready(url)
        except TimeoutError:
            outcome = "timeout"
        except Exception:
            logger.exception("Thumbnail check failed", extra={"asset_id": asset_id})
            outcome = "check_failed"
        waiting = self._waiting.pop(asset_id, None)
        if waiting is None:
            return
        self._record(outcome, time.monotonic() - waiting.started)
        if outcome != "ready":
            logger.warning(
                "Announcing an upload whose thumbnail is not ready",
                extra={"asset_id": asset_id, "outcome": outcome},
            )
        await waiting.emit()

    async def _wait_until_ready(self, url: str) -> Outcome:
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

    def _spawn(self, work: Work) -> asyncio.Task[object]:
        # The empty context keeps a wait from holding the upload request's
        # state and trace in memory.
        task = asyncio.create_task(work, context=contextvars.Context())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    @staticmethod
    def _record(outcome: Outcome, waited_seconds: float) -> None:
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
