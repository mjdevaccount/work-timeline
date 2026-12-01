"""Every write statement against the receiver's unit table: open, close, close by key, record, prune.

The table is an argument, so the statements carry no deployment name. Its schema (one row per
unit: `id`, `kind`, `name`, `layer`, `started_at`, `ended_at`, `status`, `parent_id`, `trace_id`,
`span_id`, `ref`, `attrs` as JSONB, `error`, and a generated `duration_ms`) belongs to the
receiver's own migrations; this module never creates or alters it. The statements are
PostgreSQL.

Rationale: ADR-0008.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

__all__ = ["WorkStore", "check_table"]

_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)?$")


def check_table(table: str) -> str:
    """Validate a table name before it is placed in a statement.

    Args:
        table: `name` or `schema.name`, unquoted identifiers only.

    Returns:
        `table`, unchanged.

    Raises:
        ValueError: The name is not one or two plain identifiers.
    """
    if not _IDENT.match(table):
        raise ValueError(f"not a plain table identifier: {table!r}")
    return table


class WorkStore:
    """The write side of the unit table, over one caller-owned session.

    The caller commits. Every close only touches a row still `running`, so a retry or a second
    close is a no-op: the first close wins and a recorded outcome is never rewritten.

    Args:
        session: An open async session; the store never commits or closes it.
        table: The unit table, `name` or `schema.name`.

    Raises:
        ValueError: `table` is not a plain identifier.
    """

    def __init__(self, session: AsyncSession, *, table: str) -> None:
        self._session = session
        self.table = check_table(table)

    async def open(
        self,
        *,
        kind: str,
        name: str,
        started_at: dt.datetime,
        layer: str = "process",
        parent_id: int | None = None,
        trace_id: str | None = None,
        span_id: str | None = None,
        ref: str | None = None,
        attrs: dict[str, Any] | None = None,
    ) -> int:
        """Insert a `running` row for a unit that has started.

        Args:
            kind: The unit's kind.
            name: The unit's name.
            started_at: When it started; with `kind` and `name`, the row's natural key.
            layer: Which tier spent the time.
            parent_id: The enclosing unit's row, if any.
            trace_id: The trace the unit ran in, if any.
            span_id: The unit's span, if any.
            ref: A pointer to the thing the unit acted on.
            attrs: Attributes known at the start.

        Returns:
            The new row's id.
        """
        row = await self._session.execute(
            text(f"""
                INSERT INTO {self.table} (kind, name, started_at, layer, parent_id,
                                          trace_id, span_id, ref, attrs, status)
                VALUES (:kind, :name, :started_at, :layer, :parent_id,
                        :trace_id, :span_id, :ref, CAST(:attrs AS jsonb), 'running')
                RETURNING id
            """),
            {
                "kind": kind,
                "name": name,
                "started_at": started_at,
                "layer": layer,
                "parent_id": parent_id,
                "trace_id": trace_id,
                "span_id": span_id,
                "ref": ref,
                "attrs": json.dumps(attrs or {}),
            },
        )
        return int(row.scalar_one())

    async def close(
        self,
        work_id: int,
        *,
        ended_at: dt.datetime,
        status: str,
        error: str | None = None,
        attrs: dict[str, Any] | None = None,
    ) -> bool:
        """Close a running row by id, merging `attrs` into what it already holds.

        Args:
            work_id: The row to close.
            ended_at: When the unit ended.
            status: Its terminal status.
            error: Its error text, if any.
            attrs: Attributes learned while running; merged, not replaced.

        Returns:
            Whether a row was closed. False for a row that is gone or already closed.
        """
        res = await self._session.execute(
            text(f"""
                UPDATE {self.table}
                   SET ended_at = :ended_at,
                       status   = :status,
                       error    = :error,
                       attrs    = attrs || CAST(:attrs AS jsonb)
                 WHERE id = :id AND status = 'running'
            """),
            {
                "id": int(work_id),
                "ended_at": ended_at,
                "status": status,
                "error": (error or None),
                "attrs": json.dumps(attrs or {}),
            },
        )
        return bool(getattr(res, "rowcount", 0))

    async def close_by_key(
        self,
        *,
        kind: str,
        name: str,
        started_at: dt.datetime,
        ended_at: dt.datetime,
        status: str,
        error: str | None = None,
        attrs: dict[str, Any] | None = None,
    ) -> bool:
        """Close a running row by its natural key, for a writer whose open never returned an id.

        Args:
            kind: The unit's kind.
            name: The unit's name.
            started_at: The exact start the open wrote.
            ended_at: When the unit ended.
            status: Its terminal status.
            error: Its error text, if any.
            attrs: Attributes learned while running; merged, not replaced.

        Returns:
            Whether a row was closed. False means no such open row yet: the insert never landed,
            or its commit has not.
        """
        res = await self._session.execute(
            text(f"""
                UPDATE {self.table}
                   SET ended_at = :ended_at,
                       status   = :status,
                       error    = :error,
                       attrs    = attrs || CAST(:attrs AS jsonb)
                 WHERE kind = :kind AND name = :name AND started_at = :started_at
                   AND status = 'running'
            """),
            {
                "kind": kind,
                "name": name,
                "started_at": started_at,
                "ended_at": ended_at,
                "status": status,
                "error": (error or None),
                "attrs": json.dumps(attrs or {}),
            },
        )
        return bool(getattr(res, "rowcount", 0))

    async def record(
        self,
        *,
        kind: str,
        name: str,
        started_at: dt.datetime,
        ended_at: dt.datetime,
        status: str,
        ref: str | None,
        attrs: dict[str, Any],
        error: str | None = None,
        layer: str = "process",
        trace_id: str | None = None,
        span_id: str | None = None,
    ) -> int | None:
        """Insert an already-finished unit in one statement, always as a root.

        Args:
            kind: The unit's kind.
            name: The unit's name.
            started_at: When it started.
            ended_at: When it ended.
            status: Its terminal status.
            ref: A pointer to the thing the unit acted on.
            attrs: Its attributes.
            error: Its error text, if any.
            layer: Which tier spent the time.
            trace_id: The trace it ran in, if any.
            span_id: Its span, if any.

        Returns:
            The new row's id, or None when the insert returned no row.
        """
        res = await self._session.execute(
            text(f"""
                INSERT INTO {self.table}
                    (kind, name, layer, started_at, ended_at, status, ref, attrs, error,
                     trace_id, span_id)
                VALUES
                    (:kind, :name, :layer, :started_at, :ended_at, :status, :ref,
                     CAST(:attrs AS jsonb), :error, :trace_id, :span_id)
                RETURNING id
            """),
            {
                "kind": kind,
                "name": name,
                "started_at": started_at,
                "ended_at": ended_at,
                "status": status,
                "ref": ref,
                "attrs": json.dumps(attrs or {}),
                "error": (error or None),
                "layer": layer,
                "trace_id": trace_id,
                "span_id": span_id,
            },
        )
        row = res.first()
        return int(row[0]) if row else None

    async def cancel_running(self, *, row_id: int, ended_at: dt.datetime, reason: str) -> dict[str, Any] | None:
        """Close one still-open row as `cancelled`, for a recovery that has proved it is over.

        Args:
            row_id: The row to close.
            ended_at: The end to record.
            reason: The error text, cut to 500 characters.

        Returns:
            The row's `attrs` after the close, or None when it was no longer open.
        """
        res = await self._session.execute(
            text(f"""
                UPDATE {self.table}
                   SET ended_at = :ended_at, status = 'cancelled', error = :reason
                 WHERE id = :id AND ended_at IS NULL
             RETURNING attrs
            """),
            {"id": int(row_id), "ended_at": ended_at, "reason": reason[:500]},
        )
        row = res.first()
        if row is None:
            return None
        attrs = row[0]
        return dict(attrs) if isinstance(attrs, dict) else {}

    async def prune(self, *, older_than: dt.datetime, batch: int = 5000) -> int:
        """Delete up to `batch` finished rows started before `older_than`, oldest first.

        Args:
            older_than: The cutoff on `started_at`.
            batch: The most rows one call removes; the caller loops until it returns 0.

        Returns:
            Rows removed.

        Invariants:
            A `running` row is never pruned: its writer is still going to close it.
        """
        res = await self._session.execute(
            text(f"""
                DELETE FROM {self.table}
                 WHERE id IN (
                     SELECT id FROM {self.table}
                      WHERE started_at < :cutoff AND status <> 'running'
                      ORDER BY started_at
                      LIMIT :batch
                 )
            """),
            {"cutoff": older_than, "batch": int(batch)},
        )
        return int(getattr(res, "rowcount", 0) or 0)
