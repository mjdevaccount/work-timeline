"""What units said about their own health, read back from their attributes.

Rationale: ADR-0009.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from typing import Any

from work_timeline.reads._table import TableReads

__all__ = ["VerdictReads"]


class VerdictReads(TableReads):
    """States a unit noted onto its own `attrs` while it ran.

    `degraded_between` reads the keys `work_timeline.receiver.degraded()` writes. `verdicts` and
    `verdict_counts` read any key a unit notes a status under; the key is the caller's, bound as a
    value, never spliced into the statement.

    Args:
        session: An open async session; never committed or closed here.
        table: The unit table, `name` or `schema.name`.

    Raises:
        ValueError: `table` is not a plain identifier.
    """

    async def degraded_between(self, lo: dt.datetime, hi: dt.datetime, *, limit: int = 50) -> list[dict[str, Any]]:
        """Per `(kind, name)`: units started in `[lo, hi)` that finished while absorbing an error.

        Grouped by identity because the question is what keeps absorbing errors, not when.

        Args:
            lo: The first instant included.
            hi: The first instant excluded.
            limit: The most identities returned.

        Returns:
            Rows with `kind, name, n_units, n_errors, last_at, reasons`, the most errors first.
            `reasons` is the first five distinct reasons in sort order; a unit that noted no
            reason list contributes a null to it. A unit marked degraded without a count counts
            one error.

        Invariants:
            `n_units` and `n_errors` count each unit once, however many reasons it noted: the
            reasons are aggregated apart from the counts, because expanding a unit into one row
            per reason would multiply both by its number of reasons.
        """
        return await self._rows(
            f"""
                WITH u AS (
                    SELECT kind, name, started_at, attrs
                      FROM {self.table}
                     WHERE started_at >= :lo AND started_at < :hi
                       AND attrs->>'degraded' = 'true'
                ),
                counts AS (
                    SELECT kind, name,
                           COUNT(*)::int AS n_units,
                           SUM(COALESCE((attrs->>'swallowed_errors')::int, 1))::int AS n_errors,
                           MAX(started_at) AS last_at
                      FROM u
                     GROUP BY kind, name
                ),
                why AS (
                    SELECT u.kind, u.name, (ARRAY_AGG(DISTINCT r.reason))[1:5] AS reasons
                      FROM u
                      LEFT JOIN LATERAL jsonb_array_elements_text(
                               CASE WHEN jsonb_typeof(u.attrs->'degraded_reasons') = 'array'
                                    THEN u.attrs->'degraded_reasons' ELSE '[]'::jsonb END
                           ) AS r(reason) ON TRUE
                     GROUP BY u.kind, u.name
                )
                SELECT c.kind, c.name, c.n_units, c.n_errors, c.last_at, why.reasons
                  FROM counts c
                  JOIN why ON why.kind IS NOT DISTINCT FROM c.kind AND why.name IS NOT DISTINCT FROM c.name
                 ORDER BY c.n_errors DESC, c.last_at DESC
                 LIMIT :limit
            """,
            lo=lo,
            hi=hi,
            limit=int(limit),
        )

    async def verdicts(
        self,
        *,
        since: dt.datetime,
        key: str,
        exclude: Sequence[str] = (),
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """The newest units started since `since` that noted a status under `attrs[key]`.

        Args:
            since: The first `started_at` included.
            key: The attribute the status is noted under.
            exclude: Status values left out of the list, such as a routine healthy pass that
                would otherwise fill the limit and push an unhealthy one out. Count those with
                `verdict_counts` instead.
            limit: The most rows returned.

        Returns:
            Rows with `name, ended_at, status` (the noted value, as text; a JSON null is not a
            status and is left out) and the row's `attrs`, newest first.
        """
        return await self._rows(
            f"""
            SELECT name, ended_at,
                   attrs->>CAST(:key AS text) AS status,
                   attrs
              FROM {self.table}
             WHERE started_at >= :since
               AND attrs ? CAST(:key AS text)
               AND attrs->>CAST(:key AS text) IS NOT NULL
               AND attrs->>CAST(:key AS text) <> ALL(CAST(:exclude AS text[]))
             ORDER BY started_at DESC
             LIMIT :limit
            """,
            since=since,
            key=key,
            exclude=list(exclude),
            limit=int(limit),
        )

    async def verdict_counts(self, *, since: dt.datetime, key: str) -> dict[str, int]:
        """How many units started since `since` noted each status under `attrs[key]`.

        Args:
            since: The first `started_at` included.
            key: The attribute the status is noted under.

        Returns:
            `{status: n}` over every status (a JSON null is not one), with no limit. An empty dict means no unit noted a
            status at all: a silent writer, which is not the same as a healthy one.
        """
        rows = await self._rows(
            f"""
            SELECT attrs->>CAST(:key AS text) AS status, count(*) AS n
              FROM {self.table}
             WHERE started_at >= :since
               AND attrs ? CAST(:key AS text)
               AND attrs->>CAST(:key AS text) IS NOT NULL
             GROUP BY 1
            """,
            since=since,
            key=key,
        )
        return {str(r["status"]): int(r["n"]) for r in rows}
