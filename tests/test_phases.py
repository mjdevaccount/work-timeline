"""Phases: a per-step timing that attaches to a unit's row instead of adding rows."""

from __future__ import annotations

import inspect
import time

import pytest

from work_timeline import TimelineClient
from work_timeline.phases import Phases


def test_it_times_what_it_wraps() -> None:
    ph = Phases()
    with ph("slow"):
        time.sleep(0.02)
    with ph("fast"):
        pass

    assert ph.ms["slow"] >= 18, "a 20ms sleep must register (allowing timer granularity)"
    assert ph.ms["fast"] < 5
    assert set(ph.ms) == {"slow", "fast"}


def test_re_entering_a_name_accumulates() -> None:
    """A step inside a loop reports its total share, not its last pass (the shape of an N+1)."""
    ph = Phases()
    for _ in range(3):
        with ph("repeated"):
            time.sleep(0.005)

    assert ph.ms["repeated"] >= 12, "three 5ms passes must sum, not overwrite"


def test_a_phase_that_raised_still_reports_its_time() -> None:
    ph = Phases()

    def _failing_step() -> None:
        with ph("boom"):
            time.sleep(0.01)
            raise RuntimeError("upstream said no")

    with pytest.raises(RuntimeError, match="upstream said no"):
        _failing_step()

    assert ph.ms["boom"] >= 8


def test_total_and_top_describe_the_shape() -> None:
    ph = Phases()
    ph.ms.update({"a": 10.0, "b": 500.0, "c": 3.0})

    assert ph.total() == 513.0
    assert ph.top(2) == [("b", 500.0), ("a", 10.0)]
    assert ph.top() == [("b", 500.0), ("a", 10.0), ("c", 3.0)]


def test_an_empty_breakdown() -> None:
    ph = Phases()
    assert ph.ms == {}
    assert ph.total() == 0
    assert ph.top() == []


def test_it_does_no_io_and_holds_no_state_beyond_a_dict() -> None:
    """It runs inside the work it times; it must not be one more thing that can fail or block."""
    src = inspect.getsource(Phases)
    for forbidden in ("await", "session", "execute", "commit", "urlopen", "open(", "global "):
        assert forbidden not in src, f"Phases reached for {forbidden!r}; it must stay pure"

    assert Phases.__slots__ == ("ms",), "no per-instance __dict__; one is allocated per unit"


def test_the_breakdown_rides_the_units_close_not_extra_writes() -> None:
    """One unit with three phases is still exactly one open and one close."""
    sent: list[tuple[str, bytes]] = []

    def transport(url: str, body: bytes, headers: dict[str, str], timeout_s: float) -> tuple[int, bytes]:
        sent.append((url.rsplit("/", 1)[1], body))
        return 200, b'{"id": 7}'

    timeline = TimelineClient("https://timeline.example.com", "test-key", service="etl-worker", transport=transport)
    ph = Phases()
    with timeline.recorded("nightly-etl") as unit:
        for step in ("extract", "transform", "load"):
            with ph(step):
                pass
        unit["phase_ms"] = ph.ms

    assert [path for path, _ in sent] == ["open", "close"]
    assert b'"phase_ms"' in sent[1][1]
    assert b'"extract"' in sent[1][1]
