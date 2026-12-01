"""Shared fakes for the receiver tests: a session that counts commits and a store that records calls."""

from __future__ import annotations

from typing import Any, ClassVar

from work_timeline.receiver import Receiver


class FakeSession:
    commits: ClassVar[list[bool]] = []

    async def __aenter__(self) -> FakeSession:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def commit(self) -> None:
        FakeSession.commits.append(True)


def fake_factory() -> FakeSession:
    return FakeSession()


class FakeStore:
    instances: ClassVar[list[FakeStore]] = []

    def __init__(self, session: Any) -> None:
        self.session = session
        self.opened: list[dict[str, Any]] = []
        self.closed: list[dict[str, Any]] = []
        FakeStore.instances.append(self)

    async def open(self, **kw: Any) -> int:
        self.opened.append(kw)
        return 4242

    async def close(self, work_id: int, **kw: Any) -> bool:
        self.closed.append({"id": work_id, **kw})
        return True

    async def close_by_key(self, **kw: Any) -> bool:
        self.closed.append({"id": None, **kw})
        return True


def reset() -> None:
    FakeStore.instances = []
    FakeSession.commits = []


def calls() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    opened = [c for i in FakeStore.instances for c in i.opened]
    closed = [c for i in FakeStore.instances for c in i.closed]
    return opened, closed


def receiver(**kw: Any) -> Receiver:
    kw.setdefault("guard_signals", False)
    return Receiver(store=lambda s: FakeStore(s), **kw)
