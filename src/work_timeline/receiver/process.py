"""A long-running process as one unit per run, and the signal guard that closes its row on a stop.

A poller on a few-second cadence would write thousands of rows a day if each tick were a unit, so
the unit is the run: when it started, whether it stopped, and whether it stopped cleanly.

The default disposition of SIGTERM and SIGHUP ends the interpreter without unwinding, so no
`finally` runs and an open row is orphaned. `term_guard` turns the first such signal into a cancel,
which closes every open unit `cancelled`; a second signal restores the default and re-sends it.

Rationale: ADR-0003 (cancelled is not failed), ADR-0008.
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import weakref
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from work_timeline.receiver.unit import Receiver, Work

__all__ = [
    "TERM_SIGNALS",
    "exit_outcome",
    "instrumented",
    "run_instrumented",
    "run_sync_instrumented",
    "term_guard",
]

log = logging.getLogger(__name__)

#: Signals whose default disposition ends the interpreter without unwinding. SIGINT is absent:
#: `asyncio.run` already turns it into a cancel of the main task.
TERM_SIGNALS: tuple[int, ...] = tuple(
    s for s in (getattr(signal, "SIGTERM", None), getattr(signal, "SIGHUP", None)) if s is not None
)

_GUARDS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, str] = weakref.WeakKeyDictionary()


def term_guard(target: asyncio.Task[Any] | None = None) -> str:
    """Turn a termination signal into a cancel, so open units close instead of being orphaned.

    Args:
        target: Cancel this task on every signal in `TERM_SIGNALS`, whoever held it. None takes
            only signals still at their default and cancels every task on the loop; a process
            that installed its own SIGTERM handler is left alone (`claimed`).

    Returns:
        The guard state: `instrumented` (a target), `installed`, `claimed`, `unavailable` (no
        handler could be installed, e.g. on Windows or off the main thread) or `no_loop`. With no
        target the state is cached per loop. Never raises.
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return "no_loop"
    if target is None and (have := _GUARDS.get(loop)) is not None:
        return have
    take = [s for s in TERM_SIGNALS if target is not None or signal.getsignal(s) in (signal.SIG_DFL, None)]
    if target is None and getattr(signal, "SIGTERM", None) not in take:
        _GUARDS[loop] = "claimed"
        return "claimed"
    fired: list[int] = []

    def _on_term(sig: int) -> None:
        if fired:
            loop.remove_signal_handler(sig)
            os.kill(os.getpid(), sig)
            return
        fired.append(sig)
        log.warning(
            "timeline: %s — cancelling %s so open work rows close `cancelled`",
            signal.Signals(sig).name,
            "the run" if target is not None else "every task",
        )
        for task in [target] if target is not None else asyncio.all_tasks(loop):
            if not task.done() and not task.cancelling():
                task.cancel()

    state = "instrumented" if target is not None else "installed"
    try:
        for sig in take:
            loop.add_signal_handler(sig, _on_term, sig)
    except (NotImplementedError, RuntimeError, ValueError, AttributeError):
        log.debug("timeline: signal handler unavailable — a stop will orphan this row")
        state = "unavailable"
    _GUARDS[loop] = state
    return state


def exit_outcome(w: Work, code: Any) -> None:
    """Map a command's exit code onto its unit.

    Args:
        w: The unit.
        code: The return value or `SystemExit.code`. A non-zero int, or a string, marks the unit
            `failed`; 0, None, a bool or anything else changes nothing.
    """
    if code is None or isinstance(code, bool) or code == 0:
        return
    if isinstance(code, int | str):
        w.fail(f"exit {code}")


async def instrumented(
    receiver: Receiver,
    kind: str,
    name: str,
    main: Callable[[], Awaitable[Any]],
    *,
    get_factory: Callable[[], Any],
    ready: Callable[[], Awaitable[Any]] | None = None,
    **attrs: Any,
) -> Any:
    """Run `main()` as one unit covering the whole process run.

    Args:
        receiver: How units are recorded.
        kind: The unit's kind, usually `daemon` or `stream`.
        name: The unit's name.
        main: The process body.
        get_factory: Returns the session factory. If it raises, the run is logged and continues
            unrecorded.
        ready: Awaited before the row opens when there is a factory (a bounded wait for the
            database); must not raise.
        **attrs: Attributes for the unit.

    Returns:
        What `main()` returned, or the `SystemExit` code it raised.

    Raises:
        SystemExit: Re-raised after the row closes; its code is the unit's outcome.
        Whatever `main()` raises, after the row closes.
    """
    try:
        factory = get_factory()
    except Exception:
        log.warning("timeline: no session factory for %s/%s — running unrecorded", kind, name, exc_info=True)
        factory = None
    if factory is not None and ready is not None:
        await ready()

    exiting: SystemExit | None = None
    term_guard(asyncio.current_task())
    async with receiver.unit(factory, kind, name, layer="process", **attrs) as w:
        try:
            result = await main()
        except SystemExit as exc:
            exiting, result = exc, exc.code
        exit_outcome(w, result)
    if exiting is not None:
        raise exiting
    return result


def run_instrumented(receiver: Receiver, kind: str, name: str, main: Callable[[], Awaitable[Any]], **kw: Any) -> None:
    """`asyncio.run(instrumented(...))`, for a synchronous entry point.

    Args:
        receiver: How units are recorded.
        kind: The unit's kind.
        name: The unit's name.
        main: The async process body.
        **kw: `instrumented`'s keyword arguments.
    """
    asyncio.run(instrumented(receiver, kind, name, main, **kw))


def run_sync_instrumented(receiver: Receiver, kind: str, name: str, main: Callable[[], Any], **kw: Any) -> None:
    """Run a synchronous process body as one unit, in a worker thread under the event loop.

    The signal guard lives on the loop in the main thread. A worker thread cannot be cancelled,
    so on a stop the row closes `cancelled` while the thread is still unwinding.

    Args:
        receiver: How units are recorded.
        kind: The unit's kind.
        name: The unit's name.
        main: The synchronous process body; it must install no signal handlers of its own.
        **kw: `instrumented`'s keyword arguments.
    """

    async def _bridge() -> Any:
        return await asyncio.to_thread(main)

    asyncio.run(instrumented(receiver, kind, name, _bridge, **kw))
