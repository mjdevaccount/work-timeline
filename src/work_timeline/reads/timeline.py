"""What ran: the units of a span of time, in order; one unit; its children.

Rationale: ADR-0009.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from work_timeline.reads._table import TableReads
from work_timeline.receiver.views import WorkPage

__all__ = ["TimelineReads"]

#: The columns a timeline row carries.
_COLUMNS = (
    "id, parent_id, kind, name, layer, started_at, ended_at, duration_ms, status, error, trace_id, span_id, ref, attrs"
)


class TimelineReads(TableReads):
    """Which units ran, in start order.

    Two range shapes, deliberately different. `between`, `count_between` and `page` are half-open,
    `[lo, hi)`, so consecutive ranges (calendar days) tile without overlap. `window` is inclusive
    on both ends, `[lo, hi]`, because a window around an instant is not a tile and an in-memory
    `lo <= t <= hi` filter over its rows must not lose a row landing exactly on `hi`.

    Args:
        session: An open async session; never committed or closed here.
        table: The unit table, `name` or `schema.name`.

    Raises:
        ValueError: `table` is not a plain identifier.
    """

    async def between(self, lo: dt.datetime, hi: dt.datetime, *, limit: int = 500) -> list[dict[str, Any]]:
        """The first `limit` units started in `[lo, hi)`, oldest first.

        Prefer `page`, which also says how many there were: a timeline is read forwards, so the
        cap drops the end of the range.

        Args:
            lo: The first instant included.
            hi: The first instant excluded.
            limit: The most rows returned.

        Returns:
            Full rows, ordered by `started_at` then `id`.
        """
        return await self._rows(
            f"""
                SELECT {_COLUMNS}
                  FROM {self.table}
                 WHERE started_at >= :d AND started_at < :d_end
                 ORDER BY started_at ASC, id ASC
                 LIMIT :lim
            """,
            d=lo,
            d_end=hi,
            lim=int(limit),
        )

    async def count_between(self, lo: dt.datetime, hi: dt.datetime) -> int:
        """How many units started in `[lo, hi)`: the range, never the length of a capped list.

        A statement of its own rather than a window function on the row query: the row query is
        an ordered index scan that stops at its limit, and a window function would make it read
        and spool the whole range.

        Args:
            lo: The first instant included.
            hi: The first instant excluded.

        Returns:
            The count.
        """
        n = await self._scalar(
            f"SELECT COUNT(*) FROM {self.table} WHERE started_at >= :d AND started_at < :d_end",
            d=lo,
            d_end=hi,
        )
        return int(n)

    async def page(self, lo: dt.datetime, hi: dt.datetime, *, limit: int = 5000) -> WorkPage:
        """The first `limit` units of `[lo, hi)`, how many the range holds, and whether the list is short.

        Args:
            lo: The first instant included.
            hi: The first instant excluded.
            limit: The most rows returned.

        Returns:
            A `WorkPage`.

        Invariants:
            `truncated` comes from a one-extra-row probe on the row read, never from
            `total > len(rows)`. The two statements take separate snapshots, so on a range still
            being written a row landing between them would announce a truncation that did not
            happen. The probe is exact for the rows returned; `total` answers how big the range was.
        """
        rows = await self.between(lo, hi, limit=limit + 1)
        truncated = len(rows) > limit
        return WorkPage(rows[:limit], await self.count_between(lo, hi), truncated)

    async def window(self, lo: dt.datetime, hi: dt.datetime, *, limit: int = 5000) -> tuple[list[dict[str, Any]], bool]:
        """The units started in `[lo, hi]`, inclusive on both ends, and whether they fit.

        Fetch the window itself rather than the calendar day(s) it falls in and filter: a window
        that crosses a day boundary reaches rows a date-keyed fetch never loads.

        Args:
            lo: The first instant included.
            hi: The last instant included.
            limit: The most rows returned.

        Returns:
            `(rows, truncated)`, rows oldest first; `truncated` from a one-extra-row probe.
        """
        rows = await self._rows(
            f"""
                SELECT {_COLUMNS}
                  FROM {self.table}
                 WHERE started_at >= :lo AND started_at <= :hi
                 ORDER BY started_at ASC, id ASC
                 LIMIT :lim
            """,
            lo=lo,
            hi=hi,
            lim=int(limit) + 1,
        )
        if len(rows) > limit:
            return rows[:limit], True
        return rows, False

    async def unit(self, work_id: int) -> dict[str, Any] | None:
        """One unit by id.

        Args:
            work_id: The row id.

        Returns:
            The full row, or None when it is absent (pruned or never written): a state of its
            own, not an empty unit.
        """
        rows = await self._rows(
            f"""
                SELECT {_COLUMNS}
                  FROM {self.table}
                 WHERE id = :id
            """,
            id=int(work_id),
        )
        return rows[0] if rows else None

    async def children(self, work_id: int, *, limit: int = 100) -> list[dict[str, Any]]:
        """The direct children of one unit, oldest first: what its time was spent on.

        Args:
            work_id: The parent's row id.
            limit: The most rows returned.

        Returns:
            Rows with `id, kind, name, layer, started_at, duration_ms, status, error`.
        """
        return await self._rows(
            f"""
                SELECT id, kind, name, layer, started_at, duration_ms, status, error
                  FROM {self.table}
                 WHERE parent_id = :id
                 ORDER BY started_at ASC, id ASC
                 LIMIT :lim
            """,
            id=int(work_id),
            lim=int(limit),
        )

    async def step_start_containing(self, *, kind: str, name: str, layer: str, at: dt.datetime) -> dt.datetime | None:
        """When the closed `(kind, name, layer)` unit that was running at `at` began.

        Args:
            kind: The unit's kind.
            name: The unit's name.
            layer: The unit's layer.
            at: The instant the unit must contain.

        Returns:
            The earliest `started_at` among closed matching rows whose interval contains `at`, or
            None when there is none.

        Invariants:
            With two candidates the earlier start is returned: a caller reads it as "nothing
            written before this instant was written by that unit", the claim that cannot be wrong.
            A row never closed is evidence of nothing and is ignored.
        """
        value: dt.datetime | None = await self._scalar(
            f"""
            SELECT min(started_at) FROM {self.table}
            WHERE kind = :kind AND name = :name AND layer = :layer
              AND started_at <= :at AND ended_at >= :at
            """,
            kind=kind,
            name=name,
            layer=layer,
            at=at,
        )
        return value
