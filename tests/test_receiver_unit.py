"""Receiver.unit: a row opened on entry, closed with its outcome, nested by context, never fatal."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Iterator
from typing import Any

import pytest
from receiver_fakes import FakeSession, FakeStore, calls, fake_factory, receiver, reset

from work_timeline.receiver import Receiver, current_work, degraded


@pytest.fixture(autouse=True)
def _clean() -> None:
    reset()


R = receiver()


async def test_a_clean_unit_opens_then_closes_ok() -> None:
    async with R.unit(fake_factory, "scan", "nightly-etl") as w:
        w.note(rows=7)
    opened, closed = calls()
    assert [o["kind"] for o in opened] == ["scan"] and opened[0]["started_at"] is not None
    assert [c["status"] for c in closed] == ["ok"]
    assert closed[0]["attrs"] == {"rows": 7}


async def test_the_row_is_opened_before_the_body_runs() -> None:
    seen = []
    async with R.unit(fake_factory, "job", "slow"):
        opened, closed = calls()
        seen.append((len(opened), len(closed)))
    assert seen == [(1, 0)]


async def test_a_failure_is_recorded_and_still_raises() -> None:
    class Custom(RuntimeError):
        pass

    with pytest.raises(Custom, match="specific"):
        async with R.unit(fake_factory, "job", "boom"):
            raise Custom("specific")
    _, closed = calls()
    assert closed[0]["status"] == "failed" and "specific" in closed[0]["error"]


async def test_a_cancel_is_not_a_failure() -> None:
    with pytest.raises(asyncio.CancelledError):
        async with R.unit(fake_factory, "job", "stopped"):
            raise asyncio.CancelledError()
    assert calls()[1][0]["status"] == "cancelled"


async def test_a_custom_cancel_predicate() -> None:
    class JobCanceled(Exception):
        pass

    r = receiver(is_cancel=lambda e: isinstance(e, JobCanceled | asyncio.CancelledError))
    with pytest.raises(JobCanceled):
        async with r.unit(fake_factory, "job", "x"):
            raise JobCanceled()
    assert calls()[1][0]["status"] == "cancelled"


async def test_a_dead_database_costs_the_row_not_the_work() -> None:
    class Broken:
        def __init__(self, session: Any) -> None:
            pass

        async def open(self, **kw: Any) -> int:
            raise RuntimeError("db down")

        async def close(self, *a: Any, **kw: Any) -> bool:
            raise RuntimeError("db down")

        async def close_by_key(self, **kw: Any) -> bool:
            raise RuntimeError("db down")

    ran = []
    async with Receiver(store=Broken, guard_signals=False).unit(fake_factory, "scan", "x"):
        ran.append(True)
    assert ran == [True]


async def test_no_session_factory_still_runs_and_writes_nothing() -> None:
    async with R.unit(None, "stream", "consumer") as w:
        assert w.id is None
    assert calls() == ([], [])


async def test_unknown_kind_warns_but_records_and_unknown_layer_falls_back(caplog: pytest.LogCaptureFixture) -> None:
    async with R.unit(fake_factory, "not_a_kind", "x", layer="middleware"):
        pass
    opened, _ = calls()
    assert opened[0]["kind"] == "not_a_kind" and opened[0]["layer"] == "process"
    assert "unknown kind" in caplog.text and "unknown layer" in caplog.text


async def test_nesting_parents_by_context_and_unwinds_after_a_failed_child() -> None:
    async with R.unit(fake_factory, "job", "outer"):
        with contextlib.suppress(ValueError):
            async with R.unit(fake_factory, "job", "doomed", layer="repo"):
                raise ValueError("nope")
        async with R.unit(fake_factory, "job", "sibling", layer="repo"):
            pass
    by = {o["name"]: o for o in calls()[0]}
    assert by["outer"]["parent_id"] is None
    assert by["doomed"]["parent_id"] == by["sibling"]["parent_id"] == 4242


async def test_sibling_tasks_do_not_adopt_each_other() -> None:
    async def leaf(name: str) -> None:
        async with R.unit(fake_factory, "scan", name):
            await asyncio.sleep(0)
            async with R.unit(fake_factory, "scan", f"{name}-child", layer="repo"):
                await asyncio.sleep(0)

    await asyncio.gather(leaf("a"), leaf("b"))
    assert {o["name"] for o in calls()[0] if o["parent_id"] is None} == {"a", "b"}


async def test_an_unconfirmed_open_keeps_the_parent_current() -> None:
    class NoIdForMiddle(FakeStore):
        async def open(self, **kw: Any) -> int:
            self.opened.append(kw)
            return None if kw["name"] == "middle" else 4242  # type: ignore[return-value]

    r = Receiver(store=NoIdForMiddle, guard_signals=False)
    async with r.unit(fake_factory, "job", "outer") as outer:
        async with r.unit(fake_factory, "job", "middle"):
            assert current_work() is outer
            async with r.unit(fake_factory, "job", "inner"):
                pass
    opened, closed = calls()
    assert {o["name"]: o["parent_id"] for o in opened} == {"outer": None, "middle": 4242, "inner": 4242}
    middle = [c for c in closed if c["id"] is None]
    assert len(middle) == 1 and middle[0]["name"] == "middle", "only the unconfirmed one closes by key"
    assert middle[0]["attrs"]["timeline_recovered"] == "open_unconfirmed"


async def test_a_unit_costs_two_writes_each_in_its_own_transaction() -> None:
    async with R.unit(fake_factory, "job", "long"):
        pass
    assert len(FakeSession.commits) == 2
    assert len({id(i.session) for i in FakeStore.instances}) == 2


async def test_fail_and_cancelled_declared_without_raising() -> None:
    async with R.unit(fake_factory, "job", "a") as w:
        w.fail("handler blew up")
    async with R.unit(fake_factory, "job", "b") as w:
        w.cancelled()
    assert [(c["status"], c["error"]) for c in calls()[1]] == [("failed", "handler blew up"), ("cancelled", None)]


async def test_degraded_marks_the_current_unit_and_is_a_noop_outside() -> None:
    assert degraded("outside") is False
    async with R.unit(fake_factory, "job", "x"):
        degraded("notify down")
        degraded("notify down")
        degraded("cache cold")
    attrs = calls()[1][0]["attrs"]
    assert attrs == {"degraded": True, "swallowed_errors": 3, "degraded_reasons": ["notify down", "cache cold"]}


async def test_hooks_root_attrs_span_ids_failure_and_bind() -> None:
    spans: list[tuple[str, dict[str, Any]]] = []
    failures: list[BaseException] = []
    bound: list[int | None] = []

    @contextlib.contextmanager
    def span(kind: str, attrs: dict[str, Any]) -> Iterator[None]:
        spans.append((kind, attrs))
        yield

    @contextlib.contextmanager
    def bind(w: Any) -> Iterator[None]:
        bound.append(w.id)
        yield

    r = receiver(
        span=span, ids=lambda: ("t1", "s1"), on_failure=failures.append, root_attrs=lambda: {"build": "abc"}, bind=bind
    )
    with pytest.raises(KeyError):
        async with r.unit(fake_factory, "job", "outer", ref="queue:1"):
            async with r.unit(fake_factory, "job", "inner", layer="repo"):
                raise KeyError("k")
    opened, _ = calls()
    assert opened[0]["attrs"] == {"build": "abc"} and opened[1]["attrs"] == {}, "root stamp on the root only"
    assert (opened[0]["trace_id"], opened[0]["span_id"], opened[0]["ref"]) == ("t1", "s1", "queue:1")
    assert spans[0] == ("job", {"work.kind": "job", "work.name": "outer", "work.layer": "process", "build": "abc"})
    assert len(failures) == 2 and bound == [4242, 4242]


async def test_the_root_row_carries_the_signal_guard_state() -> None:
    r = Receiver(store=FakeStore)
    async with r.unit(fake_factory, "job", "root"):
        async with r.unit(fake_factory, "job", "child"):
            pass
    opened, _ = calls()
    assert opened[0]["attrs"]["term_guard"] in {"installed", "claimed", "unavailable"}
    assert "term_guard" not in opened[1]["attrs"]


async def test_hanging_writes_do_not_stall_the_work() -> None:
    class Hangs(FakeStore):
        async def open(self, **kw: Any) -> int:
            await asyncio.sleep(3600)
            return 1

    ran = []
    r = Receiver(store=Hangs, guard_signals=False, timeout_s=0.05)
    async with asyncio.timeout(2):
        async with r.unit(fake_factory, "job", "x"):
            ran.append(1)
    assert ran == [1]


async def test_step_is_dormant_without_a_parent_and_nests_with_one() -> None:
    async with R.step(None, fake_factory, "gate") as w:
        assert w is None
    assert calls() == ([], [])
    async with R.unit(fake_factory, "scan", "outer") as outer:
        async with R.step(outer, fake_factory, "gate") as w:
            assert w is not None
    opened, _ = calls()
    assert [(o["name"], o["layer"], o["parent_id"]) for o in opened] == [
        ("outer", "process", None),
        ("gate", "usecase", 4242),
    ]
