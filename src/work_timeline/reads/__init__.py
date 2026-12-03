"""The read side of the receiver's unit table: what ran, what it said, how long it took, what changed.

Install with the `receiver` extra (`work-timeline[receiver]`, adds SQLAlchemy). Every class takes
one caller-owned session and the table as arguments, never commits, and never writes. The time
zone of a calendar day is the caller's, so a range is a pair of instants; the two `PhaseReads`
look-backs alone are a number of days on the database's clock.

Modules:
    timeline: `TimelineReads`: the units of a range in order, a page with its total, one unit,
        its children.
    verdict: `VerdictReads`: degraded units per identity, and statuses units noted on themselves.
    perf: `PerfReads`: usual-duration baselines, p50 drift with declared workload changes
        (`WorkloadChange`), and slow-run outliers.
    change: `ChangeReads`: deploy units, the nearest build boundary, a per-range profile, the
        dominant root-row stamp.
    phases: `PhaseReads`: per-step timing history, and the median of a noted error.

Rationale: ADR-0009.
"""

from work_timeline.reads._table import TableReads
from work_timeline.reads.change import ChangeReads
from work_timeline.reads.perf import PerfReads, WorkloadChange
from work_timeline.reads.phases import PhaseReads
from work_timeline.reads.timeline import TimelineReads
from work_timeline.reads.verdict import VerdictReads

__all__ = [
    "ChangeReads",
    "PerfReads",
    "PhaseReads",
    "TableReads",
    "TimelineReads",
    "VerdictReads",
    "WorkloadChange",
]
