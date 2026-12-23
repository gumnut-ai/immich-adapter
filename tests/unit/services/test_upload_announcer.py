"""When uploads are announced to connected clients, and that each one is once."""

import asyncio
import os
import signal
from collections.abc import AsyncGenerator
from itertools import pairwise
from unittest.mock import AsyncMock, patch

import pytest

import main
from services import upload_announcer
from services.upload_announcer import UploadAnnouncer, get_upload_announcer

pytestmark = pytest.mark.anyio

URL = "https://cdn.example.com/thumb.webp"


@pytest.fixture
async def announcer(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[UploadAnnouncer]:
    monkeypatch.setattr(upload_announcer, "_FIRST_DELAY_SECONDS", 0.001)
    announcer = UploadAnnouncer()
    async with asyncio.timeout(10):
        yield announcer
        await announcer.close()


def _probe(monkeypatch: pytest.MonkeyPatch, answer: int | None) -> AsyncMock:
    """Make every thumbnail check give ``answer``."""
    probe = AsyncMock(return_value=answer)
    monkeypatch.setattr(upload_announcer, "probe_cdn_image", probe)
    return probe


async def _finish(announcer: UploadAnnouncer) -> None:
    await asyncio.gather(*announcer._tasks)


async def test_ready_thumbnail_is_announced_after_one_check(announcer, monkeypatch):
    probe = _probe(monkeypatch, 200)
    emit = AsyncMock()
    announcer.announce("asset_1", URL, emit)
    emit.assert_not_called()
    await _finish(announcer)
    emit.assert_awaited_once_with()
    probe.assert_awaited_once_with(URL)


async def test_waits_while_the_thumbnail_is_not_found(announcer, monkeypatch):
    seen_at_check: list[int] = []
    emit = AsyncMock()
    answers = iter([404, 404, 404, 404, 200])

    async def probe(url: str) -> int:
        seen_at_check.append(emit.await_count)
        return next(answers)

    monkeypatch.setattr(upload_announcer, "probe_cdn_image", probe)
    announcer.announce("asset_1", URL, emit)
    await _finish(announcer)
    assert seen_at_check == [0] * 5
    emit.assert_awaited_once()


async def test_never_ready_is_announced_at_the_limit(announcer, monkeypatch):
    monkeypatch.setattr(upload_announcer, "_MAX_WAIT_SECONDS", 0.05)
    _probe(monkeypatch, 404)
    emit = AsyncMock()
    announcer.announce("asset_1", URL, emit)
    await asyncio.sleep(0.02)
    emit.assert_not_called()
    await _finish(announcer)
    emit.assert_awaited_once()


async def test_limit_also_ends_a_wait_for_a_free_check_slot(announcer, monkeypatch):
    monkeypatch.setattr(upload_announcer, "_MAX_WAIT_SECONDS", 0.05)
    announcer._check_slots = asyncio.Semaphore(0)
    emit = AsyncMock()
    announcer.announce("asset_1", URL, emit)
    await _finish(announcer)
    emit.assert_awaited_once()


@pytest.mark.parametrize("answer", [None, 403, 502])
async def test_failing_checks_stop_after_three(announcer, monkeypatch, answer):
    probe = _probe(monkeypatch, answer)
    emit = AsyncMock()
    announcer.announce("asset_1", URL, emit)
    await _finish(announcer)
    assert probe.await_count == 3
    emit.assert_awaited_once()


async def test_unexpected_check_error_still_announces(announcer, monkeypatch):
    monkeypatch.setattr(
        upload_announcer, "probe_cdn_image", AsyncMock(side_effect=ValueError)
    )
    emit = AsyncMock()
    announcer.announce("asset_1", URL, emit)
    await _finish(announcer)
    emit.assert_awaited_once()


async def test_missing_thumbnail_url_is_announced_at_once(announcer, monkeypatch):
    probe = _probe(monkeypatch, 404)
    emit = AsyncMock()
    announcer.announce("asset_1", None, emit)
    await _finish(announcer)
    emit.assert_awaited_once()
    probe.assert_not_called()


async def test_one_upload_makes_at_most_18_checks(announcer, monkeypatch):
    """Runs the real schedule against a fake clock."""
    monkeypatch.setattr(upload_announcer, "_FIRST_DELAY_SECONDS", 1.0)
    clock = 0.0
    checked_at: list[float] = []

    class LimitReached(Exception):
        pass

    async def sleep(delay: float) -> None:
        nonlocal clock
        clock += delay
        if clock >= upload_announcer._MAX_WAIT_SECONDS:
            raise LimitReached

    async def probe(url: str) -> int:
        checked_at.append(clock)
        return 404

    monkeypatch.setattr(upload_announcer, "probe_cdn_image", probe)
    with (
        patch("services.upload_announcer.asyncio.sleep", sleep),
        pytest.raises(LimitReached),
    ):
        await announcer._wait_until_ready(URL)
    assert len(checked_at) <= 18
    assert checked_at[:4] == [0, 1, 2.5, 4.75]
    gaps = [b - a for a, b in pairwise(checked_at)]
    assert max(gaps) == 30


async def test_large_import_runs_ten_checks_at_once(announcer, monkeypatch):
    active = peak = 0

    async def probe(url: str) -> int:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.001)
        active -= 1
        return 200

    monkeypatch.setattr(upload_announcer, "probe_cdn_image", probe)
    emits = [AsyncMock() for _ in range(100)]
    for emit in emits:
        announcer.announce("asset_1", URL, emit)
    await _finish(announcer)
    assert peak == 10
    assert [emit.await_count for emit in emits] == [1] * 100


async def test_uploads_past_the_pending_limit_do_not_wait(announcer, monkeypatch):
    monkeypatch.setattr(upload_announcer, "_MAX_PENDING", 2)
    _probe(monkeypatch, 404)
    emits = [AsyncMock() for _ in range(3)]
    for emit in emits:
        announcer.announce("asset_1", URL, emit)
    await asyncio.sleep(0.01)
    assert [emit.await_count for emit in emits] == [0, 0, 1]


async def test_stopping_announces_every_waiting_upload_once(announcer, monkeypatch):
    _probe(monkeypatch, 404)
    emits = [AsyncMock() for _ in range(20)]
    for emit in emits:
        announcer.announce("asset_1", URL, emit)
    await asyncio.sleep(0.01)
    announcer.announce_pending_now()
    late = AsyncMock()
    announcer.announce("asset_2", URL, late)
    await asyncio.sleep(0.01)
    late.assert_awaited_once()
    await announcer.close()
    assert [emit.await_count for emit in [*emits, late]] == [1] * 21
    assert not announcer._pending
    assert not announcer._tasks


async def test_sigterm_announces_before_the_server_stops(monkeypatch):
    _probe(monkeypatch, 404)
    order: list[str] = []
    stopped = asyncio.Event()

    async def emit() -> None:
        order.append("announced")

    def stop_server(*_: object) -> None:
        order.append("server stopped")
        stopped.set()

    original = signal.signal(signal.SIGTERM, stop_server)
    try:
        main._announce_waiting_uploads_on_sigterm()
        get_upload_announcer().announce("asset_1", URL, emit)
        os.kill(os.getpid(), signal.SIGTERM)
        async with asyncio.timeout(5):
            await stopped.wait()
    finally:
        signal.signal(signal.SIGTERM, original)
    assert order == ["announced", "server stopped"]


async def test_sigterm_stops_the_server_when_announcing_hangs(monkeypatch):
    monkeypatch.setattr(main, "_ANNOUNCE_BEFORE_STOP_SECONDS", 0.01)
    stopped = asyncio.Event()
    original = signal.signal(signal.SIGTERM, lambda *_: stopped.set())
    try:
        main._announce_waiting_uploads_on_sigterm()
        get_upload_announcer().announce("asset_1", None, asyncio.Event().wait)
        os.kill(os.getpid(), signal.SIGTERM)
        async with asyncio.timeout(5):
            await stopped.wait()
    finally:
        signal.signal(signal.SIGTERM, original)
