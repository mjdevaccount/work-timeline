"""A per-step timing breakdown attached to a unit that already has a row, without a row per step.

A unit of work earns a row because it can fail, be retried, nest, and parent other units. A step
timing is a measurement about a unit, not a unit: it is collected in memory with a monotonic clock
and attached to the enclosing unit's attributes when that unit closes (for example
`unit["phase_ms"] = phases.ms` inside `TimelineClient.recorded()`). Zero extra rows, zero extra
requests.

The code being timed does not need to know it is observed: it times itself and returns `ms` as
ordinary data, and the recording site decides what to do with it.

Rationale: ADR-0007.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager

__all__ = ["Phases"]


class Phases:
    """Named wall-clock durations accumulated in memory.

    Example:
        phases = Phases()
        with phases("fetch"):
            rows = fetch()
        with phases("transform"):
            out = transform(rows)
        unit["phase_ms"] = phases.ms

    Attributes:
        ms: Milliseconds per phase name, rounded to two decimals.

    Invariants:
        No IO, no globals, no clock injection: a dict and `time.perf_counter`.
        Durations come from a monotonic clock, so a phase is never negative.
        Re-entering a name adds to its total, so a step inside a loop reports its whole share.
        A phase whose block raised still records the time it took.
    """

    __slots__ = ("ms",)

    def __init__(self) -> None:
        self.ms: dict[str, float] = {}

    @contextmanager
    def __call__(self, name: str) -> Iterator[None]:
        """Time the block under `name`, adding to any earlier total for that name.

        Args:
            name: The phase's key in `ms`.

        Yields:
            Nothing; the block runs while the clock does.

        Raises:
            Whatever the block raises, unchanged, after its time is recorded.
        """
        t0 = time.perf_counter()
        try:
            yield
        finally:
            dt_ms = (time.perf_counter() - t0) * 1000.0
            self.ms[name] = round(self.ms.get(name, 0.0) + dt_ms, 2)

    def total(self) -> float:
        """Sum of the named phases.

        Compared against the enclosing unit's duration, it sizes the remainder no phase covers.

        Returns:
            The total in milliseconds, rounded to two decimals. Never raises.
        """
        return round(sum(self.ms.values()), 2)

    def top(self, n: int = 3) -> list[tuple[str, float]]:
        """The `n` slowest phases, slowest first.

        Args:
            n: How many to return.

        Returns:
            `(name, ms)` pairs, descending by `ms`. Never raises.
        """
        return sorted(self.ms.items(), key=lambda kv: kv[1], reverse=True)[:n]
