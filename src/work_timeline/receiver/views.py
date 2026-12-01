"""Read shapes for the receiver's timeline: pages that carry the size of what they were cut from.

A capped list is only honest when it says how much it was cut from, so a page carries the total
beside its rows. Zero I/O.

Rationale: ADR-0008.
"""

from __future__ import annotations

from typing import Any, NamedTuple

__all__ = ["UNTIMED_KINDS", "OutlierPage", "WorkPage"]

#: Kinds whose duration is a process lifetime, not a performance number: they get no baseline and
#: are never outliers.
UNTIMED_KINDS: tuple[str, ...] = ("daemon", "stream")


class OutlierPage(NamedTuple):
    """The slowest `len(rows)` runs, how many matched, and whether the list is the short one.

    Attributes:
        rows: The runs returned.
        total: How many matched before the cap.
        truncated: `total > len(rows)`; derived from the same read as `total`.
    """

    rows: list[dict[str, Any]]
    total: int
    truncated: bool


class WorkPage(NamedTuple):
    """`len(rows)` units of a window's `total`, and whether the list is the short one.

    Attributes:
        rows: The units returned.
        total: How many units the window holds, from its own count.
        truncated: Whether the capped read itself found more rows (a one-extra-row probe), exact
            for the rows returned. Not derived from `total`, which may be read at a later
            snapshot.
    """

    rows: list[dict[str, Any]]
    total: int
    truncated: bool
