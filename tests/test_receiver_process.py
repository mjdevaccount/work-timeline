"""One unit per process run: exit codes are outcomes, a missing factory runs unrecorded, SIGTERM closes."""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest
from receiver_fakes import calls, fake_factory, receiver, reset

from work_timeline.receiver import Work, exit_outcome, instrumented, run_sync_instrumented, term_guard


@pytest.fixture(autouse=True)
def _clean() -> None:
    reset()


@pytest.mark.parametrize(
    ("code", "status"),
    [(None, None), (0, None), (True, None), ("x", "failed"), (1, "failed"), (3, "failed"), ([1], None)],
)
def test_exit_codes_are_outcomes(code: Any, status: str | None) -> None:
    w = Work(1, None)
    exit_outcome(w, code)
    assert w.outcome == status


async def test_a_run_is_one_unit_and_its_exit_code_decides() -> None:
    async def main() -> int:
        return 3

    assert await instrumented(receiver(), "daemon", "poller", main, get_factory=lambda: fake_factory) == 3
    opened, closed = calls()
    assert (opened[0]["kind"], opened[0]["layer"]) == ("daemon", "process")
    assert (closed[0]["status"], closed[0]["error"]) == ("failed", "exit 3")


async def test_system_exit_closes_then_propagates() -> None:
    async def main() -> None:
        raise SystemExit(0)

    with pytest.raises(SystemExit):
        await instrumented(receiver(), "daemon", "cli", main, get_factory=lambda: fake_factory)
    assert calls()[1][0]["status"] == "ok"


async def test_no_factory_runs_unrecorded_and_ready_is_awaited_only_with_one() -> None:
    readied: list[int] = []

    async def ready() -> None:
        readied.append(1)

    def boom() -> Any:
        raise RuntimeError("not configured")

    async def main() -> str:
        return "ran"

    assert await instrumented(receiver(), "daemon", "x", main, get_factory=boom, ready=ready) == "ran"
    assert calls() == ([], []) and readied == []
    await instrumented(receiver(), "daemon", "y", main, get_factory=lambda: fake_factory, ready=ready)
    assert readied == [1]


def test_a_sync_body_runs_under_the_same_unit() -> None:
    run_sync_instrumented(receiver(), "stream", "consumer", lambda: 0, get_factory=lambda: fake_factory)
    assert [c["status"] for c in calls()[1]] == ["ok"]


def test_no_loop_means_no_guard() -> None:
    assert term_guard() == "no_loop"


async def test_a_process_with_its_own_handler_is_left_alone() -> None:
    if sys.platform == "win32":
        pytest.skip("loop signal handlers are POSIX-only")
    prev = signal.signal(signal.SIGTERM, lambda *_: None)
    try:
        assert term_guard() == "claimed"
    finally:
        signal.signal(signal.SIGTERM, prev)


@pytest.mark.skipif(sys.platform == "win32", reason="SIGTERM delivery to a child is POSIX-only")
def test_sigterm_closes_the_open_unit_cancelled(tmp_path: Path) -> None:
    script = tmp_path / "run.py"
    script.write_text(
        textwrap.dedent(
            """
            import asyncio, sys
            sys.path.insert(0, sys.argv[1])
            from receiver_fakes import FakeSession, FakeStore, calls, receiver
            from work_timeline.receiver import instrumented

            async def main():
                print("READY", flush=True)
                await asyncio.sleep(60)

            try:
                asyncio.run(instrumented(receiver(), "daemon", "d", main, get_factory=lambda: FakeSession))
            except BaseException:
                pass
            print("CLOSED", [c["status"] for c in calls()[1]], flush=True)
            """
        )
    )
    tests_dir = str(Path(__file__).parent)
    proc = subprocess.Popen(
        [sys.executable, str(script), tests_dir], stdout=subprocess.PIPE, text=True, env={**os.environ}
    )
    assert proc.stdout is not None
    assert proc.stdout.readline().strip() == "READY"
    proc.send_signal(signal.SIGTERM)
    out, _ = proc.communicate(timeout=20)
    assert "CLOSED ['cancelled']" in out


async def test_the_open_guard_is_cached_per_loop() -> None:
    first = term_guard()
    assert term_guard() == first
    await asyncio.sleep(0)
