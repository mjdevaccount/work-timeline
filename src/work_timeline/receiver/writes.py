"""The two row writes behind an in-process unit: a bounded open, a bounded close, and their recovery.

Each write runs in its own short transaction from a session factory, under a timeout, and never
raises (cancellation excepted). Two recoveries keep an abandoned write from leaving a row
`running`:

1. An open whose id never came back closes by the row's natural key, `(kind, name, started_at)`.
   The writer computed `started_at` itself, so it already holds the only identity it needs.
2. A close that did not land is retried in the background on `RETRY_WAITS_S`, with the original
   `ended_at`, so a recovered row carries the duration it really ran.

Both are safe to repeat because the store only closes rows still `running`. Every recovered row
says so in `attrs.timeline_recovered`. A recovery that never lands leaves the row `running` for
the receiver's own reaper and stuck-unit alert, which watch that spot from outside.

Rationale: ADR-0008.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from work_timeline.receiver.unit import Work

__all__ = [
    "MAX_PENDING",
    "RETRY_WAITS_S",
    "Store",
    "StoreFactory",
    "close_row",
    "guarded",
    "open_row",
    "pending",
    "schedule_retry",
]

log = logging.getLogger(__name__)

#: Waits between background close retries, after the inline attempt failed.
RETRY_WAITS_S: tuple[float, ...] = (5.0, 30.0, 120.0)

#: Retries in flight at once. Past it a close is dropped with a warning and the row stays `running`.
MAX_PENDING = 256

#: Strong references to retry tasks: the event loop holds tasks only weakly.
_PENDING: set[asyncio.Task[None]] = set()


class Store(Protocol):
    """The writes `open_row` and `close_row` need; `store.WorkStore` is the implementation."""

    async def open(self, **kw: Any) -> int:
        """Insert a running row; see `WorkStore.open`."""
        ...

    async def close(self, work_id: int, **kw: Any) -> bool:
        """Close by id; see `WorkStore.close`."""
        ...

    async def close_by_key(self, **kw: Any) -> bool:
        """Close by natural key; see `WorkStore.close_by_key`."""
        ...


#: Builds a store over an open session: `lambda s: WorkStore(s, table="ops.work")`.
StoreFactory = Callable[[Any], Store]


def pending() -> set[asyncio.Task[None]]:
    """The close retries currently in flight.

    Returns:
        The live set of retry tasks; await them to drain the queue. Never raises.
    """
    return _PENDING


async def guarded(action: Callable[[], Awaitable[Any]], *, what: str, name: str, timeout_s: float) -> Any:
    """Run one timeline write under a timeout, absorbing every failure but cancellation.

    Args:
        action: The write.
        what: `open` or `close`, for the log line.
        name: The unit, for the log line.
        timeout_s: The bound on the write.

    Returns:
        The write's result, or None when it timed out or raised.

    Raises:
        asyncio.CancelledError: An outer cancel keeps propagating, so a shutdown never waits on
            telemetry.
    """
    try:
        async with asyncio.timeout(timeout_s):
            return await action()
    except TimeoutError:
        log.warning(
            "unit_of_work: %s timed out after %ss (%s) — timeline entry skipped, work continues",
            what,
            timeout_s,
            name,
        )
        return None
    except Exception:
        log.warning("unit_of_work: could not %s work row (%s) — timeline entry skipped", what, name, exc_info=True)
        return None


async def open_row(factory: Any, store: StoreFactory, *, timeout_s: float, **kw: Any) -> int | None:
    """Open a unit's row in its own short transaction.

    Args:
        factory: A session factory (`async with factory() as s`), or None to record nothing.
        store: Builds the store over the session.
        timeout_s: The bound on the write.
        **kw: `WorkStore.open`'s keyword arguments.

    Returns:
        The row id, or None when there is no factory or the write did not complete. Never raises
        but for cancellation.
    """
    if factory is None:
        return None

    async def _do() -> int | None:
        async with factory() as s:
            work_id = await store(s).open(**kw)
            await s.commit()
            return work_id

    result: int | None = await guarded(_do, what="open", name=str(kw.get("name")), timeout_s=timeout_s)
    return result


async def close_row(
    factory: Any, store: StoreFactory, handle: Work, *, status: str, error: str | None, timeout_s: float
) -> None:
    """Close a unit's row by id, or by natural key when its open never confirmed one.

    Args:
        factory: A session factory, or None to record nothing.
        store: Builds the store over the session.
        handle: The unit; its `attrs` are merged into the row.
        status: The terminal status.
        error: The error text, cut to 2000 characters.
        timeout_s: The bound on the inline attempt.

    Raises:
        asyncio.CancelledError: A cancel that lands mid-close; the close finishes on the retry
            queue and the cancel keeps propagating.

    Invariants:
        `ended_at` is fixed before the first attempt, so a retry never stretches the duration.
    """
    if factory is None:
        return
    ended = dt.datetime.now(dt.UTC)
    by_key = handle.id is None
    if by_key:
        handle.note(timeline_recovered="open_unconfirmed")
    label = f"{handle.kind}:{handle.name}" if by_key else str(handle.id)

    async def _do() -> bool:
        async with factory() as s:
            st = store(s)
            kw: dict[str, Any] = {
                "ended_at": ended,
                "status": status,
                "error": (error or "")[:2000] or None,
                "attrs": handle.attrs,
            }
            if by_key:
                closed = await st.close_by_key(kind=handle.kind, name=handle.name, started_at=handle.started_at, **kw)
            else:
                closed = await st.close(int(handle.id or 0), **kw)
            await s.commit()
            return bool(closed)

    def settled(result: bool | None) -> bool:
        # None: the write did not complete. False by id: already closed, done. False by key: no
        # such row yet, a late commit may still land it.
        return result is not None and (result or not by_key)

    def retry() -> Awaitable[bool | None]:
        return guarded(_do, what="close retry", name=label, timeout_s=timeout_s)

    try:
        result = await guarded(_do, what="close", name=label, timeout_s=timeout_s)
    except asyncio.CancelledError:
        if not by_key:
            handle.note(timeline_recovered="close_detached")
        schedule_retry(retry, settled, label=label)
        raise
    if settled(result):
        return
    if not by_key:
        handle.note(timeline_recovered="close_retried")
    schedule_retry(retry, settled, label=label)


def schedule_retry(
    write: Callable[[], Awaitable[bool | None]], settled: Callable[[bool | None], bool], *, label: str
) -> bool:
    """Retry `write` in the background on `RETRY_WAITS_S` until `settled(result)`.

    Args:
        write: The bounded write; returns None when it did not complete.
        settled: Whether a result ends the retries.
        label: The unit, for the log lines.

    Returns:
        Whether a retry was scheduled: False past `MAX_PENDING` (logged) or with no running loop.
    """
    if len(_PENDING) >= MAX_PENDING:
        log.warning(
            "unit_of_work: close retry DROPPED (%s) — %d already pending; the row stays running for the reaper",
            label,
            len(_PENDING),
        )
        return False
    try:
        task = asyncio.get_running_loop().create_task(_retry(write, settled, label=label))
    except RuntimeError:
        return False
    _PENDING.add(task)
    task.add_done_callback(_PENDING.discard)
    return True


async def _retry(
    write: Callable[[], Awaitable[bool | None]], settled: Callable[[bool | None], bool], *, label: str
) -> None:
    for wait_s in RETRY_WAITS_S:
        await asyncio.sleep(wait_s)
        if settled(await write()):
            log.info("unit_of_work: close recovered (%s)", label)
            return
    log.warning(
        "unit_of_work: close retries EXHAUSTED (%s) after %d attempts — the row stays running for the reaper",
        label,
        len(RETRY_WAITS_S),
    )
