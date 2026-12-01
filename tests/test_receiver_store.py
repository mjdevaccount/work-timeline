"""WorkStore: the table is a checked argument, every close is guarded on `running`, prune spares open rows."""

from __future__ import annotations

import datetime as dt
from typing import Any

import pytest

from work_timeline import vocab
from work_timeline.receiver import OutlierPage, WorkPage, WorkStore, note_status
from work_timeline.receiver.store import check_table

T0 = dt.datetime(2026, 1, 1, tzinfo=dt.UTC)


class Result:
    def __init__(self, rowcount: int = 1, first: Any = (9,)) -> None:
        self.rowcount = rowcount
        self._first = first

    def scalar_one(self) -> int:
        return 42

    def first(self) -> Any:
        return self._first


class Session:
    def __init__(self, result: Result | None = None) -> None:
        self.sql: list[str] = []
        self.params: list[dict[str, Any]] = []
        self.result = result or Result()

    async def execute(self, stmt: Any, params: dict[str, Any]) -> Result:
        self.sql.append(" ".join(str(stmt).split()))
        self.params.append(params)
        return self.result


@pytest.mark.parametrize("bad", ["", "ops.work; drop", "a.b.c", "1work", 'ops."work"', "ops work"])
def test_a_table_name_must_be_a_plain_identifier(bad: str) -> None:
    with pytest.raises(ValueError, match="plain table identifier"):
        check_table(bad)


async def test_open_inserts_running_into_the_named_table() -> None:
    s = Session()
    wid = await WorkStore(s, table="audit.units").open(kind="job", name="n", started_at=T0, attrs={"a": 1})  # type: ignore[arg-type]
    assert wid == 42
    assert s.sql[0].startswith("INSERT INTO audit.units") and "'running'" in s.sql[0]
    assert s.params[0]["attrs"] == '{"a": 1}'


async def test_closes_only_touch_running_rows_and_merge_attrs() -> None:
    s = Session(Result(rowcount=0))
    store = WorkStore(s, table="units")  # type: ignore[arg-type]
    assert await store.close(5, ended_at=T0, status="ok") is False
    assert (
        await store.close_by_key(kind="job", name="n", started_at=T0, ended_at=T0, status="failed", error="") is False
    )
    for sql in s.sql:
        assert sql.startswith("UPDATE units") and "status = 'running'" in sql
        assert "attrs = attrs || CAST(:attrs AS jsonb)" in sql
    assert s.params[1]["error"] is None


async def test_record_inserts_a_finished_root() -> None:
    s = Session()
    rid = await WorkStore(s, table="units").record(  # type: ignore[arg-type]
        kind="deploy", name="api", started_at=T0, ended_at=T0, status="ok", ref=None, attrs={}
    )
    assert rid == 9 and "parent_id" not in s.sql[0]


async def test_cancel_running_returns_attrs_or_none() -> None:
    s = Session(Result(first=({"term_guard": "installed"},)))
    store = WorkStore(s, table="units")  # type: ignore[arg-type]
    assert await store.cancel_running(row_id=1, ended_at=T0, reason="x" * 900) == {"term_guard": "installed"}
    assert "ended_at IS NULL" in s.sql[0] and len(s.params[0]["reason"]) == 500
    s.result = Result(first=None)
    assert await store.cancel_running(row_id=1, ended_at=T0, reason="x") is None


async def test_prune_never_deletes_a_running_row() -> None:
    s = Session(Result(rowcount=3))
    assert await WorkStore(s, table="units").prune(older_than=T0, batch=10) == 3  # type: ignore[arg-type]
    assert "status <> 'running'" in s.sql[0] and s.params[0]["batch"] == 10


def test_status_partitions() -> None:
    assert vocab.OK == "ok" and vocab.NOT_DELIVERED == ("failed", "cancelled")
    assert set(vocab.TERMINAL) == {vocab.OK, *vocab.NOT_DELIVERED}


def test_pages_carry_their_totals() -> None:
    assert OutlierPage([], 0, False).total == 0
    assert WorkPage([{"id": 1}], 5, True).truncated


@pytest.mark.parametrize(
    ("code", "outcome"), [(200, None), (409, None), (None, None), (500, "failed"), (503, "failed")]
)
def test_the_http_status_rule(code: int | None, outcome: str | None) -> None:
    from work_timeline.receiver import Work

    w = Work(1, None)
    note_status(w, code)
    assert w.attrs == {"http.status": code} and w.outcome == outcome
