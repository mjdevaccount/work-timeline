"""What changed: the deploy units of a range, the nearest build boundary, a per-range profile.

Rationale: ADR-0009.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Sequence
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from work_timeline.reads._table import TableReads
from work_timeline.receiver.views import UNTIMED_KINDS

__all__ = ["ChangeReads"]


class ChangeReads(TableReads):
    """Change attribution over the unit table: which deploys landed, and how each range behaved.

    A `deploy` unit may record any change to what was running (a deploy, a rollback, a pause). Only
    the ones whose `attrs[op_key]` is in `build_ops` ship a build, and only those mark a build
    boundary.

    Args:
        session: An open async session; never committed or closed here.
        table: The unit table, `name` or `schema.name`.
        op_key: The attribute a deploy unit names its operation under.
        build_ops: The operations that ship (or re-ship) a build.
        untimed: Kinds left out of `window_profile`, as in the performance reads.

    Raises:
        ValueError: `table` is not a plain identifier.
    """

    def __init__(
        self,
        session: AsyncSession,
        *,
        table: str,
        op_key: str = "op",
        build_ops: Sequence[str] = ("deploy", "rollback"),
        untimed: Sequence[str] = UNTIMED_KINDS,
    ) -> None:
        super().__init__(session, table=table)
        self.op_key = op_key
        self.build_ops = tuple(build_ops)
        self.untimed = tuple(untimed)

    async def deploys_between(self, *, since: dt.datetime, until: dt.datetime, limit: int = 50) -> list[dict[str, Any]]:
        """Every `deploy` unit started in `[since, until)`, oldest first, whatever its operation.

        Args:
            since: The first instant included.
            until: The first instant excluded.
            limit: The most rows returned.

        Returns:
            Rows with `id, name, started_at, ended_at, status, error, ref, attrs`.
        """
        return await self._rows(
            f"""
            SELECT id, name, started_at, ended_at, status, error, ref, attrs
              FROM {self.table}
             WHERE kind = 'deploy' AND started_at >= :since AND started_at < :until
             ORDER BY started_at ASC, id ASC
             LIMIT :lim
            """,
            since=since,
            until=until,
            lim=int(limit),
        )

    async def neighbor_deploy(
        self, *, name: str, at: dt.datetime, direction: str = "previous"
    ) -> dict[str, Any] | None:
        """The nearest build-shipping deploy of the same `name` before or after `at`.

        Same name because each deployed thing ships independently: the previous build of one is
        not whatever else deployed last.

        Args:
            name: The deployed thing's unit name.
            at: The instant to search from (excluded).
            direction: `previous` or `next`.

        Returns:
            The row (`id, name, started_at, ended_at, status, attrs`), or None.

        Raises:
            ValueError: `direction` is neither `previous` nor `next`.
        """
        if direction not in ("previous", "next"):
            raise ValueError(f"direction must be previous|next, got {direction!r}")
        params: dict[str, Any] = {"name": name, "at": at, "ops": list(self.build_ops), "op_key": self.op_key}
        if direction == "previous":
            rows = await self._rows(
                f"""
                SELECT id, name, started_at, ended_at, status, attrs
                  FROM {self.table}
                 WHERE kind = 'deploy' AND name = :name AND started_at < :at
                   AND attrs->>CAST(:op_key AS text) = ANY(:ops)
                 ORDER BY started_at DESC, id DESC
                 LIMIT 1
                """,
                **params,
            )
        else:
            rows = await self._rows(
                f"""
                SELECT id, name, started_at, ended_at, status, attrs
                  FROM {self.table}
                 WHERE kind = 'deploy' AND name = :name AND started_at > :at
                   AND attrs->>CAST(:op_key AS text) = ANY(:ops)
                 ORDER BY started_at ASC, id ASC
                 LIMIT 1
                """,
                **params,
            )
        return rows[0] if rows else None

    async def window_profile(self, *, since: dt.datetime, until: dt.datetime) -> list[dict[str, Any]]:
        """Per `(kind, name)` over `[since, until)`: runs, failures, and the p95 of `ok` runs.

        Args:
            since: The first instant included.
            until: The first instant excluded.

        Returns:
            Rows with `kind, name, runs, failed, p95_ms`, ordered by identity.

        Invariants:
            `cancelled` units are out entirely: a deploy cancels what it stops, so counting them
            would make every deploy degrade its own profile. `deploy` units and the untimed kinds
            are out too.
        """
        return await self._rows(
            f"""
            SELECT kind, name,
                   COUNT(*)::int                                    AS runs,
                   COUNT(*) FILTER (WHERE status = 'failed')::int   AS failed,
                   PERCENTILE_CONT(0.95) WITHIN GROUP (ORDER BY duration_ms)
                       FILTER (WHERE status = 'ok' AND duration_ms IS NOT NULL)::int AS p95_ms
              FROM {self.table}
             WHERE started_at >= :since AND started_at < :until
               AND status IN ('ok', 'failed')
               AND kind <> ALL(:untimed) AND kind <> 'deploy'
             GROUP BY kind, name
             ORDER BY kind, name
            """,
            since=since,
            until=until,
            untimed=list(self.untimed),
        )

    async def dominant_stamp(self, key: str, *, since: dt.datetime, until: dt.datetime) -> str | None:
        """The most common value of a root-row stamp over `[since, until)`.

        The mode rather than the latest value, so one straggler row from an old build cannot
        claim a range the new build served.

        Args:
            key: The root-row attribute (a build id, a commit).
            since: The first instant included.
            until: The first instant excluded.

        Returns:
            That value, or None when no root row in the range carries `key`.
        """
        value: str | None = await self._scalar(
            f"""
            SELECT mode() WITHIN GROUP (ORDER BY attrs->>CAST(:key AS text))
              FROM {self.table}
             WHERE started_at >= :since AND started_at < :until
               AND parent_id IS NULL AND attrs ? CAST(:key AS text)
            """,
            key=key,
            since=since,
            until=until,
        )
        return value
