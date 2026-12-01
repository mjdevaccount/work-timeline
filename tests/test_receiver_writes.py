"""The background close retry: settles, gives up loudly, has a ceiling, survives a mid-close cancel."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from typing import Any

import pytest
from receiver_fakes import FakeSession

from work_timeline.receiver import Work, writes


@pytest.fixture(autouse=True)
def _fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(writes, "RETRY_WAITS_S", (0.0, 0.0, 0.0), raising=True)


async def test_a_retry_stops_once_the_write_settles() -> None:
    attempts: list[int] = []

    async def write() -> bool:
        attempts.append(1)
        return len(attempts) >= 2

    assert writes.schedule_retry(write, bool, label="x")
    await asyncio.gather(*list(writes.pending()))
    assert len(attempts) == 2


async def test_exhausted_retries_say_so(caplog: pytest.LogCaptureFixture) -> None:
    async def never() -> None:
        return None

    caplog.set_level(logging.WARNING, logger=writes.__name__)
    assert writes.schedule_retry(never, lambda r: r is not None, label="job:x")
    await asyncio.gather(*list(writes.pending()))
    assert "close retries EXHAUSTED (job:x)" in caplog.text


async def test_a_full_queue_drops_loudly(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setattr(writes, "MAX_PENDING", 0, raising=True)
    caplog.set_level(logging.WARNING, logger=writes.__name__)

    async def write() -> bool:
        return True

    assert not writes.schedule_retry(write, bool, label="job:y")
    assert "close retry DROPPED (job:y)" in caplog.text


def test_without_a_running_loop_nothing_is_scheduled() -> None:
    async def write() -> bool:
        return True

    assert not writes.schedule_retry(write, bool, label="z")


async def test_a_failed_close_is_retried_and_marked() -> None:
    results = [None, True]

    class Flaky:
        def __init__(self, _s: Any) -> None:
            pass

        async def close(self, work_id: int, **kw: Any) -> bool:
            r = results.pop(0)
            if r is None:
                raise RuntimeError("pool exhausted")
            return r

    handle = Work(7, None, kind="job", name="x", started_at=dt.datetime.now(dt.UTC))
    await writes.close_row(FakeSession, Flaky, handle, status="ok", error=None, timeout_s=1.0)
    await asyncio.gather(*list(writes.pending()))
    assert results == [] and handle.attrs["timeline_recovered"] == "close_retried"


async def test_a_cancel_mid_close_hands_the_write_to_the_retry_queue() -> None:
    closes: list[dict[str, Any]] = []
    entered = asyncio.Event()

    class Store:
        def __init__(self, _s: Any) -> None:
            pass

        async def close(self, work_id: int, **kw: Any) -> bool:
            entered.set()
            await asyncio.sleep(0)
            closes.append({"id": work_id, **kw})
            return True

    handle = Work(7, None, kind="job", name="chat", started_at=dt.datetime.now(dt.UTC))
    task = asyncio.create_task(
        writes.close_row(FakeSession, Store, handle, status="cancelled", error="client gone", timeout_s=2.0)
    )
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closes == []
    await asyncio.gather(*list(writes.pending()))
    assert [(c["id"], c["status"]) for c in closes] == [(7, "cancelled")]
    assert handle.attrs["timeline_recovered"] == "close_detached"


async def test_the_retry_keeps_the_original_end_time() -> None:
    ends: list[dt.datetime] = []

    class Late:
        def __init__(self, _s: Any) -> None:
            pass

        async def close_by_key(self, **kw: Any) -> bool:
            ends.append(kw["ended_at"])
            return len(ends) >= 2

    handle = Work(None, None, kind="job", name="x", started_at=dt.datetime.now(dt.UTC))
    await writes.close_row(FakeSession, Late, handle, status="ok", error=None, timeout_s=1.0)
    await asyncio.gather(*list(writes.pending()))
    assert len(ends) == 2 and ends[0] == ends[1]
