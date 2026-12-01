"""The receiver side of the timeline: record in-process units into the receiver's own table.

Install with the `receiver` extra (`work-timeline[receiver]`, adds SQLAlchemy). The table, the
session factory and the span are the caller's: configure one `Receiver` and open units with it.

Modules:
    unit: `Receiver`, `Work`, `current_work`, `degraded`: the span, the row and the outcome.
    writes: the bounded open and close, and the background close retry.
    store: `WorkStore`, every write statement against the unit table.
    process: one unit per long-running process run, and the signal guard.
    views: read shapes, `WorkPage` and `OutlierPage`.
    http: `note_status`, the status rule for a unit wrapping an HTTP request.

Rationale: ADR-0008.
"""

from work_timeline.receiver.http import note_status
from work_timeline.receiver.process import (
    exit_outcome,
    instrumented,
    run_instrumented,
    run_sync_instrumented,
    term_guard,
)
from work_timeline.receiver.store import WorkStore
from work_timeline.receiver.unit import Receiver, Work, current_work, degraded
from work_timeline.receiver.views import UNTIMED_KINDS, OutlierPage, WorkPage

__all__ = [
    "UNTIMED_KINDS",
    "OutlierPage",
    "Receiver",
    "Work",
    "WorkPage",
    "WorkStore",
    "current_work",
    "degraded",
    "exit_outcome",
    "instrumented",
    "note_status",
    "run_instrumented",
    "run_sync_instrumented",
    "term_guard",
]
