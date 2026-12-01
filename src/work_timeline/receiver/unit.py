"""The in-process unit of work: a span, a durable row, and an outcome, as one context manager.

A `Receiver` is configured once by the process that owns the unit table: how to build a store
over a session, how to open a span, which attributes stamp a root row, how to bind log context.
Each `unit()` then opens a `running` row before the body runs, nests under the unit already on
this task's stack, and closes the row `ok`, `failed` or `cancelled` when the body ends.

Rationale: ADR-0001 (write on entry), ADR-0003 (cancelled is not failed), ADR-0008.
"""

from __future__ import annotations

import contextlib
import contextvars
import datetime as dt
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractContextManager, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from work_timeline import vocab
from work_timeline.receiver import writes
from work_timeline.receiver.process import term_guard

__all__ = ["Receiver", "Work", "current_work", "degraded"]

log = logging.getLogger(__name__)

#: The unit on this task's stack. A ContextVar, so concurrent tasks never adopt each other's
#: children and a task started inside a unit inherits it.
_CURRENT: contextvars.ContextVar[Work | None] = contextvars.ContextVar("work_timeline_current", default=None)


class Work:
    """Handle for an in-flight unit; `attrs` noted here are merged into the row on close.

    Args:
        work_id: The row id, or None when the open has not confirmed one.
        trace_id: The trace the unit runs in, if any.
        kind: The unit's kind.
        name: The unit's name.
        started_at: When it started; the close falls back to it when the id never came back.
    """

    __slots__ = ("attrs", "error", "id", "kind", "name", "outcome", "started_at", "trace_id")

    def __init__(
        self,
        work_id: int | None,
        trace_id: str | None,
        kind: str = "",
        name: str = "",
        started_at: dt.datetime | None = None,
    ) -> None:
        self.id = work_id
        self.trace_id = trace_id
        self.kind = kind
        self.name = name
        self.started_at = started_at
        self.attrs: dict[str, Any] = {}
        self.outcome: str | None = None
        self.error: str | None = None

    def fail(self, error: str) -> None:
        """Close this unit `failed` although no exception will leave the block.

        Args:
            error: The error text for the row.
        """
        self.outcome, self.error = "failed", error

    def cancelled(self) -> None:
        """Close this unit `cancelled` although no exception will leave the block."""
        self.outcome = "cancelled"

    def note(self, **attrs: Any) -> None:
        """Record attributes learned while running; they ride the single close write.

        Args:
            **attrs: Attributes to merge.
        """
        self.attrs.update(attrs)


def current_work() -> Work | None:
    """The innermost unit on this task's stack.

    Returns:
        Its handle, or None outside any unit. Never raises.
    """
    return _CURRENT.get()


def degraded(reason: str) -> bool:
    """Mark the current unit as having continued past a failure it absorbed.

    The unit still closes with its own status; the row gains `degraded`, a `swallowed_errors`
    count and the distinct `degraded_reasons`.

    Args:
        reason: Why; each distinct reason is listed once.

    Returns:
        Whether a unit was there to mark. Never raises.
    """
    w = current_work()
    if w is None:
        return False
    reasons = w.attrs.get("degraded_reasons")
    if not isinstance(reasons, list):
        reasons = []
    if reason not in reasons:
        reasons.append(reason)
    w.note(degraded=True, swallowed_errors=int(w.attrs.get("swallowed_errors") or 0) + 1, degraded_reasons=reasons)
    return True


def _no_span(kind: str, attrs: dict[str, Any]) -> AbstractContextManager[Any]:
    return contextlib.nullcontext()


def _no_ids() -> tuple[str | None, str | None]:
    return None, None


def _no_bind(work: Work) -> AbstractContextManager[Any]:
    return contextlib.nullcontext()


def _is_cancel(exc: BaseException) -> bool:
    return isinstance(exc, vocab.CANCEL_EXCEPTIONS)


@dataclass(frozen=True)
class Receiver:
    """How this process records units: the store, the span, and the stamps. Configure once.

    Attributes:
        store: Builds a store over a session, e.g. `lambda s: WorkStore(s, table="ops.work")`.
        span: Opens the unit's span: `span(kind, attrs)` returns a context manager.
        ids: The current `(trace_id, span_id)`, read inside the span.
        on_failure: Called with the exception before a failed or cancelled unit closes.
        root_attrs: Attributes stamped on a root unit only (a build id, a host); children reach
            them through the parent.
        bind: Binds log context for the body: `bind(work)` returns a context manager.
        is_cancel: Whether an exception means the unit was stopped rather than broken.
        timeout_s: The default bound on each row write.
        guard_signals: Whether a root open installs `process.term_guard`, so a termination signal
            closes open units `cancelled` instead of orphaning them. Its state is stamped as
            `attrs.term_guard`.
    """

    store: writes.StoreFactory
    span: Callable[[str, dict[str, Any]], AbstractContextManager[Any]] = _no_span
    ids: Callable[[], tuple[str | None, str | None]] = _no_ids
    on_failure: Callable[[BaseException], None] = field(default=lambda exc: None)
    root_attrs: Callable[[], dict[str, Any]] = field(default=dict)
    bind: Callable[[Work], AbstractContextManager[Any]] = _no_bind
    is_cancel: Callable[[BaseException], bool] = _is_cancel
    timeout_s: float = 2.0
    guard_signals: bool = True

    @asynccontextmanager
    async def unit(
        self,
        session_factory: Any,
        kind: str,
        name: str,
        *,
        layer: str = "process",
        ref: str | None = None,
        timeout_s: float | None = None,
        **attrs: Any,
    ) -> AsyncIterator[Work]:
        """Open a span, record a `running` row, run the body, and close the row with its outcome.

        Args:
            session_factory: `async with session_factory() as s`; None records no row but still
                spans and runs the body.
            kind: One of `vocab.KINDS`; another value is logged and recorded anyway.
            name: The unit's name.
            layer: One of `vocab.LAYERS`; another value is logged and recorded as `process`.
            ref: A pointer to the thing the unit acted on.
            timeout_s: The bound on each row write; defaults to `self.timeout_s`.
            **attrs: Attributes recorded on the open row and the span.

        Yields:
            The unit's handle.

        Raises:
            Whatever the body raises, unchanged, after the row is closed `failed` or `cancelled`.

        Invariants:
            The row is opened before the body runs. Each write is its own short transaction and
            is bounded; a write that fails or times out costs the row, never the body. When the
            open did not confirm a row, the enclosing unit stays current, so children attach to
            the nearest ancestor that has one.
        """
        bound = self.timeout_s if timeout_s is None else timeout_s
        if kind not in vocab.KINDS:
            log.warning(
                "unit_of_work: unknown kind %r (allowed: %s) — recording anyway", kind, ", ".join(sorted(vocab.KINDS))
            )
        if layer not in vocab.LAYERS:
            log.warning(
                "unit_of_work: unknown layer %r (allowed: %s) — recording as 'process'", layer, ", ".join(vocab.LAYERS)
            )
            layer = "process"

        started = dt.datetime.now(dt.UTC)
        handle = Work(None, None, kind=kind, name=name, started_at=started)
        parent = _CURRENT.get()
        parent_id = parent.id if parent is not None else None
        if parent_id is None:
            attrs = {**self.root_attrs(), **attrs}

        with self.span(kind, {"work.kind": kind, "work.name": name, "work.layer": layer, **attrs}):
            handle.trace_id, span_id = self.ids()
            row_attrs = dict(attrs)
            if parent_id is None and self.guard_signals and session_factory is not None:
                row_attrs["term_guard"] = term_guard()
            handle.id = await writes.open_row(
                session_factory,
                self.store,
                timeout_s=bound,
                kind=kind,
                name=name,
                started_at=started,
                layer=layer,
                parent_id=parent_id,
                trace_id=handle.trace_id,
                span_id=span_id,
                ref=ref,
                attrs=row_attrs,
            )
            token = _CURRENT.set(handle if handle.id is not None else parent)
            bind = self.bind(handle) if handle.id is not None else contextlib.nullcontext()
            try:
                with bind:
                    yield handle
            except BaseException as exc:
                self.on_failure(exc)
                status = "cancelled" if self.is_cancel(exc) else "failed"
                await writes.close_row(
                    session_factory, self.store, handle, timeout_s=bound, status=status, error=str(exc)
                )
                raise
            else:
                await writes.close_row(
                    session_factory,
                    self.store,
                    handle,
                    timeout_s=bound,
                    status=handle.outcome or "ok",
                    error=handle.error,
                )
            finally:
                _CURRENT.reset(token)

    @asynccontextmanager
    async def step(
        self,
        parent: Work | None,
        session_factory: Any,
        name: str,
        *,
        kind: str = "scan",
        layer: str = "usecase",
        **attrs: Any,
    ) -> AsyncIterator[Work | None]:
        """A nested unit inside `parent`, or nothing at all when `parent` is None.

        Args:
            parent: The enclosing unit; None makes the step dormant (no span, no row).
            session_factory: As for `unit`.
            name: The step's name.
            kind: The step's kind.
            layer: The step's layer.
            **attrs: Attributes for the step.

        Yields:
            The step's handle, or None when dormant.
        """
        if parent is None:
            yield None
            return
        async with self.unit(session_factory, kind, name, layer=layer, **attrs) as w:
            yield w
