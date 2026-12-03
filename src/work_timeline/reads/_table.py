"""The shared base of every read: one caller-owned session, one checked table, two execute seams.

Rationale: ADR-0009.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from work_timeline.receiver.store import check_table

__all__ = ["TableReads"]


class TableReads:
    """A read-only view of the unit table over one caller-owned session.

    Every statement goes through `_rows` or `_scalar`. They are the seams: a subclass may replace
    them, and a test may patch them to drive the post-processing without a database. To combine a
    read class with a repository base of the caller's own that defines the same two methods, list
    the read class FIRST: its `__init__` takes the `table` keyword and sets the attributes the
    statements read.

    Args:
        session: An open async session; a read never commits, closes or writes.
        table: The unit table, `name` or `schema.name`.

    Raises:
        ValueError: `table` is not a plain identifier.
    """

    def __init__(self, session: AsyncSession, *, table: str) -> None:
        self._session = session
        self.table = check_table(table)

    async def _rows(self, sql: str, **p: Any) -> list[dict[str, Any]]:
        """Run one statement and return every row as a dict.

        Args:
            sql: The statement, with `:name` binds.
            **p: The bind values.

        Returns:
            Every row, as a dict keyed by column name.
        """
        res = await self._session.execute(text(sql), p)
        return [dict(r._mapping) for r in res]

    async def _scalar(self, sql: str, **p: Any) -> Any:
        """Run one statement and return the first column of its first row.

        Args:
            sql: The statement, with `:name` binds.
            **p: The bind values.

        Returns:
            That value, or None when the statement returned no row.
        """
        res = await self._session.execute(text(sql), p)
        return res.scalar()
