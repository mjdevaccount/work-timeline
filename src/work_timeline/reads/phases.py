"""Per-step timings and noted estimate errors, read back from the units that carried them.

A `work_timeline.phases.Phases` breakdown is attached to its unit's attributes, not written as a
row per step; these reads turn those attributes into a history and a summary.

Rationale: ADR-0007 (a timing is a measurement, not a unit), ADR-0009.
"""

from __future__ import annotations

import json
from typing import Any

from work_timeline.reads._table import TableReads

__all__ = ["PhaseReads"]


def _as_dict(v: Any) -> dict[str, Any] | None:
    if isinstance(v, str):
        v = json.loads(v)
    return v if isinstance(v, dict) else None


class PhaseReads(TableReads):
    """Reads over attributes a unit noted about its own steps.

    Args:
        session: An open async session; never committed or closed here.
        table: The unit table, `name` or `schema.name`.

    Raises:
        ValueError: `table` is not a plain identifier.
    """

    async def breakdowns(
        self,
        *,
        kind: str,
        name: str,
        key: str = "phase_ms",
        days: int = 30,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """The step breakdowns of the newest `limit` `ok` runs of one identity, newest first.

        Args:
            kind: The identity's kind.
            name: The identity's name.
            key: The attribute the breakdown is attached under.
            days: How far back, from the database's clock.
            limit: The most runs returned.

        Returns:
            One `{step: ms}` dict per run; a run whose value is not an object is skipped.

        Invariants:
            Only `ok` runs: a failed or stopped run ended part-way, so its step totals would teach
            a model that steps are shorter than they are.
        """
        rows = await self._rows(
            f"""
            SELECT attrs->CAST(:key AS text) AS phase_ms
              FROM {self.table}
             WHERE kind = :kind AND name = :name AND status = 'ok'
               AND attrs ? CAST(:key AS text)
               AND started_at >= now() - make_interval(days => :d)
             ORDER BY started_at DESC
             LIMIT :lim
            """,
            kind=kind,
            name=name,
            key=key,
            d=int(days),
            lim=int(limit),
        )
        out: list[dict[str, Any]] = []
        for r in rows:
            p = _as_dict(r["phase_ms"])
            if p:
                out.append(p)
        return out

    async def noted_median(self, *, kind: str, key: str, field: str, days: int = 14) -> tuple[int, float | None]:
        """How many units of `kind` noted `attrs[key]` in the last `days`, and the median of its `field`.

        Args:
            kind: The units' kind.
            key: The attribute holding an object.
            field: The numeric member of that object to take the median of.
            days: How far back, from the database's clock.

        Returns:
            `(runs, median)`. With no runs the median is None, never 0, which would read as a
            perfect score.
        """
        rows = await self._rows(
            f"""
            SELECT count(*) AS runs,
                   percentile_cont(0.5) WITHIN GROUP (
                       ORDER BY (attrs->CAST(:key AS text)->>CAST(:field AS text))::float8) AS median
              FROM {self.table}
             WHERE kind = :kind AND attrs ? CAST(:key AS text)
               AND started_at >= now() - make_interval(days => :d)
            """,
            kind=kind,
            key=key,
            field=field,
            d=int(days),
        )
        row = rows[0] if rows else {}
        med = row.get("median")
        return int(row.get("runs") or 0), (float(med) if med is not None else None)
