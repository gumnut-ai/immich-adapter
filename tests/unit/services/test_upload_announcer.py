"""When uploads are announced to connected clients, and that each one is once."""

import asyncio
import inspect
import os
import signal
from collections.abc import AsyncGenerator, Iterator
from itertools import pairwise
from unittest.mock import AsyncMock, Mock, patch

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


def _upload(announcer: UploadAnnouncer, count: int) -> list[AsyncMock]:
    """Wait for ``count`` uploads and return the mocks that announce them."""
    emits = [AsyncMock() for _ in range(count)]
    for number, emit in enumerate(emits):
        announcer.announce_when_ready(f"asset_{number}", URL, emit)
    return emits


async def _finish(announcer: UploadAnnouncer) -> None:
    await asyncio.gather(*announcer._tasks)


async def test_ready_thumbnail_is_announced_after_one_check(announcer, monkeypatch):
    probe = _probe(monkeypatch, 200)
    [emit] = _upload(announcer, 1)
    emit.assert_not_called()
    await _finish(announcer)
    emit.assert_awaited_once_with()
    probe.assert_awaited_once_with(URL)


async def test_waits_while_the_thumbnail_is_not_found(announcer, monkeypatch):
    seen_at_check: list[int] = []
    answers = iter([404, 404, 404, 404, 200])

    async def probe(url: str) -> int:
        seen_at_check.append(emit.await_count)
        return next(answers)

    monkeypatch.setattr(upload_announcer, "probe_cdn_image", probe)
    [emit] = _upload(announcer, 1)
    await _finish(announcer)
    assert seen_at_check == [0] * 5
    emit.assert_awaited_once()


async def test_never_ready_is_announced_at_the_limit(announcer, monkeypatch):
    monkeypatch.setattr(upload_announcer, "MAX_WAIT_SECONDS", 0.05)
    _probe(monkeypatch, 404)
    [emit] = _upload(announcer, 1)
    await asyncio.sleep(0.02)
    emit.assert_not_called()
    await _finish(announcer)
    emit.assert_awaited_once()


async def test_limit_also_ends_a_wait_for_a_free_check_slot(announcer, monkeypatch):
    monkeypatch.setattr(upload_announcer, "MAX_WAIT_SECONDS", 0.05)
    announcer._check_slots = asyncio.Semaphore(0)
    [emit] = _upload(announcer, 1)
    await _finish(announcer)
    emit.assert_awaited_once()


@pytest.mark.parametrize("answer", [None, 403, 502])
async def test_failing_checks_stop_after_three(announcer, monkeypatch, answer):
    probe = _probe(monkeypatch, answer)
    [emit] = _upload(announcer, 1)
    await _finish(announcer)
    assert probe.await_count == 3
    emit.assert_awaited_once()


async def test_unexpected_check_error_still_announces(announcer, monkeypatch):
    _probe(monkeypatch, None).side_effect = ValueError
    [emit] = _upload(announcer, 1)
    await _finish(announcer)
    emit.assert_awaited_once()


async def test_missing_thumbnail_url_is_announced_at_once(announcer, monkeypatch):
    probe = _probe(monkeypatch, 404)
    emit = AsyncMock()
    announcer.announce_when_ready("asset_1", None, emit)
    await _finish(announcer)
    emit.assert_awaited_once()
    probe.assert_not_called()


async def test_one_upload_makes_17_checks_in_a_full_wait(announcer, monkeypatch):
    """Runs the real schedule against a fake clock."""
    monkeypatch.setattr(upload_announcer, "_FIRST_DELAY_SECONDS", 1.0)
    clock = 0.0
    checked_at: list[float] = []

    class LimitReached(Exception):
        pass

    async def sleep(delay: float) -> None:
        nonlocal clock
        clock += delay
        if clock >= upload_announcer.MAX_WAIT_SECONDS:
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
    assert len(checked_at) == 17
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
    emits = _upload(announcer, 100)
    await _finish(announcer)
    assert peak == 10
    assert [emit.await_count for emit in emits] == [1] * 100


async def test_uploads_past_the_pending_limit_do_not_wait(announcer, monkeypatch):
    monkeypatch.setattr(upload_announcer, "_MAX_PENDING", 2)
    _probe(monkeypatch, 404)
    emits = _upload(announcer, 3)
    await asyncio.sleep(0.01)
    assert [emit.await_count for emit in emits] == [0, 0, 1]


async def test_forgotten_upload_is_never_announced(announcer, monkeypatch):
    probe = _probe(monkeypatch, 404)
    forgotten, kept = _upload(announcer, 2)
    await asyncio.sleep(0.01)
    announcer.forget(["asset_0", "asset_unknown"])
    probe.return_value = 200
    await asyncio.gather(*announcer._tasks, return_exceptions=True)
    forgotten.assert_not_called()
    kept.assert_awaited_once()


async def test_closing_announces_every_waiting_upload_once(announcer, monkeypatch):
    _probe(monkeypatch, 404)
    emits = _upload(announcer, 20)
    await asyncio.sleep(0.01)
    await announcer.close()
    assert [emit.await_count for emit in emits] == [1] * 20
    assert not announcer._waiting
    assert not announcer._tasks

    [late] = _upload(announcer, 1)
    await _finish(announcer)
    late.assert_awaited_once()


@pytest.fixture
def order(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """What happened, in order. Records "stopped" when uvicorn's handler runs."""
    _probe(monkeypatch, 404)
    for name in vars(main):
        if name == "check_redis_connection" or (
            name.startswith("close_") and name != "close_upload_announcer"
        ):
            is_async = inspect.iscoroutinefunction(getattr(main, name))
            monkeypatch.setattr(main, name, AsyncMock() if is_async else Mock())
    order: list[str] = []
    original = signal.signal(signal.SIGTERM, lambda *_: order.append("stopped"))
    yield order
    signal.signal(signal.SIGTERM, original)


async def _sigterm_and_wait(order: list[str]) -> None:
    os.kill(os.getpid(), signal.SIGTERM)
    async with asyncio.timeout(5):
        while "stopped" not in order:
            await asyncio.sleep(0.01)


async def test_sigterm_announces_before_the_server_stops(order):
    async def announce() -> None:
        order.append("announced")

    async with main.lifespan(main.app):
        get_upload_announcer().announce_when_ready("asset_1", URL, announce)
        await _sigterm_and_wait(order)
    assert order == ["announced", "stopped"]


async def test_shutdown_without_a_signal_announces_waiting_uploads(order):
    announce = AsyncMock()
    async with main.lifespan(main.app):
        get_upload_announcer().announce_when_ready("asset_1", URL, announce)
    announce.assert_awaited_once()


async def test_sigterm_waits_to_announce_a_running_upload(order):
    async def announce() -> None:
        await asyncio.sleep(0.3)
        order.append("announced")

    async def upload() -> None:
        with get_upload_announcer().upload_running():
            await asyncio.sleep(0.3)
            get_upload_announcer().announce_when_ready("asset_1", URL, announce)

    main._announce_waiting_uploads_on_sigterm()
    uploading = asyncio.create_task(upload())
    await asyncio.sleep(0)
    await _sigterm_and_wait(order)
    await uploading
    assert order == ["announced", "stopped"]


async def test_sigterm_stops_the_server_when_an_upload_does_not_finish(
    order, monkeypatch
):
    monkeypatch.setattr(main, "_UPLOADS_BEFORE_STOP_SECONDS", 0.01)
    main._announce_waiting_uploads_on_sigterm()
    with get_upload_announcer().upload_running():
        await _sigterm_and_wait(order)


async def test_sigterm_stops_the_server_when_announcing_hangs(order, monkeypatch):
    monkeypatch.setattr(main, "_ANNOUNCE_BEFORE_STOP_SECONDS", 0.01)
    main._announce_waiting_uploads_on_sigterm()
    get_upload_announcer().announce_now(asyncio.Event().wait)
    await _sigterm_and_wait(order)
