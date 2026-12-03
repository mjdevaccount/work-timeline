"""How long each identity usually takes, whether that is drifting, and which runs were far slower.

`baselines`, `p50_drift` and `outliers_between` share one yardstick: an identity is
`(kind, name)` (with `layer` where reported), only `ok` runs with a duration count, and the
untimed kinds (`work_timeline.receiver.views.UNTIMED_KINDS` by default) are out, because their
duration is a process lifetime and not a performance number.

Rationale: ADR-0009.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable, Sequence
from typing import Any, Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from work_timeline.reads._table import TableReads
from work_timeline.receiver.views import UNTIMED_KINDS, OutlierPage

__all__ = ["PerfReads", "WorkloadChange"]


class WorkloadChange(Protocol):
    """A declared change in what one identity does, which makes its earlier runs incomparable.

    Attributes:
        kind: The identity's kind.
        name: The identity's name.
        since: The first comparable instant after the change (timezone-aware).
        excluded_from: None for a new workload (every run before `since` is excluded); set for a
            fixed regression (only `[excluded_from, since)` is excluded).
    """

    @property
    def kind(self) -> str:
        """The identity's kind."""
        ...

    @property
    def name(self) -> str:
        """The identity's name."""
        ...

    @property
    def since(self) -> dt.datetime:
        """The first comparable instant after the change."""
        ...

    @property
    def excluded_from(self) -> dt.datetime | None:
        """The start of the excluded interval, or None for every run before `since`."""
        ...


class PerfReads(TableReads):
    """Usual durations, p50 drift and slow-run outliers, each measured against its own identity.

    Args:
        session: An open async session; never committed or closed here.
        table: The unit table, `name` or `schema.name`.
        untimed: Kinds with no baseline that are never outliers.

    Raises:
        ValueError: `table` is not a plain identifier.
    """

    def __init__(self, session: AsyncSession, *, table: str, untimed: Sequence[str] = UNTIMED_KINDS) -> None:
        super().__init__(session, table=table)
        self.untimed = tuple(untimed)

    async def baselines(self, *, since: dt.datetime, min_runs: int = 5) -> list[dict[str, Any]]:
        """How long each `(kind, name, layer)` usually takes, over `ok` runs started since `since`.

        Args:
            since: The first `started_at` included.
            min_runs: The run count at which an identity is `measurable`.

        Returns:
            Rows with `kind, name, layer, runs, measurable, mean_ms, p50_ms, p95_ms, max_ms`,
            slowest p95 first.

        Invariants:
            Every identity is returned, thin ones with `measurable` false: dropping them would
            make "could not be checked" read as "nothing was slow". p50 and p95, not the mean,
            carry the judgement, because durations are right-skewed. A failed run measures how
            long it took to break, a different distribution, so it is not counted.
        """
        return await self._rows(
            f"""
                SELECT kind, name, layer,
                       COUNT(*)::int                                                  AS runs,
                       COUNT(*)::int >= :min_runs                                     AS measurable,
                       ROUND(AVG(duration_ms))::int                                   AS mean_ms,
                       PERCENTILE_CONT(0.5)  WITHIN GROUP (ORDER BY duration_ms)::int AS p50_ms,
                       PERCENTILE_CONT(0.95) WITHIN GROUP (ORDER BY duration_ms)::int AS p95_ms,
                       MAX(duration_ms)                                               AS max_ms
                  FROM {self.table}
                 WHERE started_at >= :since AND status = 'ok' AND duration_ms IS NOT NULL
                   AND kind <> ALL(:untimed)
                 GROUP BY kind, name, layer
                 ORDER BY p95_ms DESC NULLS LAST
            """,
            since=since,
            min_runs=int(min_runs),
            untimed=list(self.untimed),
        )

    async def p50_drift(
        self,
        *,
        now: dt.datetime,
        window_days: int = 7,
        min_runs: int = 3,
        rebaselines: Iterable[WorkloadChange] = (),
    ) -> list[dict[str, Any]]:
        """Each identity's p50 over the trailing window against the window before it.

        Args:
            now: The end of the recent window (excluded).
            window_days: The length of each window.
            min_runs: The fewest runs each window needs before a median means anything.
            rebaselines: Declared workload changes. Each identity's runs in the excluded interval
                leave both windows; with two declarations for one identity the latest `since`
                wins, so a run is never counted twice.

        Returns:
            Rows with `kind, name, layer, recent_runs, prior_runs, recent_p50, prior_p50,
            prior_p90`, plus `ratio` (recent p50 / prior p50) and `spread` (prior p90 / prior p50),
            each rounded to three places, ordered by identity. Only identities measurable in both
            windows are returned.

        Invariants:
            The dispersion comes from the prior window only: over both, a drifting identity
            raises its own noise floor with the drift. `ratio` and `spread` are None, never 1.0 or
            a division, when the prior p50 is missing or 0. What ratio counts as drift is the
            caller's judgement; this reports the measurement.
        """
        mid = now - dt.timedelta(days=int(window_days))
        start = now - dt.timedelta(days=2 * int(window_days))
        decl: dict[tuple[str, str], WorkloadChange] = {}
        for c in rebaselines:
            prev = decl.get((c.kind, c.name))
            if prev is None or c.since > prev.since:
                decl[(c.kind, c.name)] = c
        rows = await self._rows(
            f"""
            SELECT kind, name, layer,
                   COUNT(*) FILTER (WHERE started_at >= :mid)::int AS recent_runs,
                   COUNT(*) FILTER (WHERE started_at <  :mid)::int AS prior_runs,
                   PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY duration_ms)
                       FILTER (WHERE started_at >= :mid)::int      AS recent_p50,
                   PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY duration_ms)
                       FILTER (WHERE started_at <  :mid)::int      AS prior_p50,
                   PERCENTILE_CONT(0.9) WITHIN GROUP (ORDER BY duration_ms)
                       FILTER (WHERE started_at <  :mid)::int      AS prior_p90
              FROM {self.table}
              LEFT JOIN unnest(CAST(:rb_kinds AS text[]), CAST(:rb_names AS text[]),
                               CAST(:rb_from AS timestamptz[]), CAST(:rb_since AS timestamptz[]))
                        AS rb(rb_kind, rb_name, rb_from, rb_since)
                     ON rb.rb_kind = kind AND rb.rb_name = name
             WHERE started_at >= :start AND started_at < :now
               -- excluded = [rb_from, rb_since); a NULL rb_from is open-ended (every run before the
               -- change), and `started_at < NULL` is NULL, so the OR drops those runs as intended.
               AND (rb.rb_since IS NULL OR started_at >= rb.rb_since OR started_at < rb.rb_from)
               AND status = 'ok' AND duration_ms IS NOT NULL
               AND kind <> ALL(:untimed)
             GROUP BY kind, name, layer
            HAVING COUNT(*) FILTER (WHERE started_at >= :mid) >= :min_runs
               AND COUNT(*) FILTER (WHERE started_at <  :mid) >= :min_runs
             ORDER BY kind, name, layer
            """,
            now=now,
            mid=mid,
            start=start,
            min_runs=int(min_runs),
            untimed=list(self.untimed),
            rb_kinds=[c.kind for c in decl.values()],
            rb_names=[c.name for c in decl.values()],
            rb_from=[c.excluded_from for c in decl.values()],
            rb_since=[c.since for c in decl.values()],
        )
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            prior = d.get("prior_p50")
            usable = prior is not None and prior > 0
            d["ratio"] = round(d["recent_p50"] / prior, 3) if usable and d.get("recent_p50") is not None else None
            p90 = d.get("prior_p90")
            d["spread"] = round(p90 / prior, 3) if usable and p90 is not None else None
            out.append(d)
        return out

    async def outliers_between(
        self,
        lo: dt.datetime,
        hi: dt.datetime,
        *,
        hi_inclusive: bool,
        since: dt.datetime,
        min_runs: int = 5,
        factor: float = 3.0,
        floor_ms: int = 250,
        limit: int = 50,
    ) -> OutlierPage:
        """Runs started in the range that took far longer than their own identity's p50.

        Args:
            lo: The first instant included.
            hi: The range's upper bound.
            hi_inclusive: Whether `hi` itself is included. A calendar range is half-open so each
                instant belongs to one range; a window around an instant is inclusive, to cover
                exactly what an inclusive window read returns.
            since: The first `started_at` of the baseline.
            min_runs: The fewest `ok` runs an identity needs before a run of it can be judged.
            factor: How many times its p50 a run must take.
            floor_ms: The fewest milliseconds a run must take, so a sub-millisecond identity
                that hiccups to a few milliseconds is not named.
            limit: The most rows returned.

        Returns:
            An `OutlierPage`: rows with `id, parent_id, kind, name, layer, started_at,
            duration_ms, trace_id, span_id, status, p50_ms, times_slower, baseline_runs`, the
            most times slower first, `id` breaking ties; `total` is how many matched before the
            cap, from the same statement.
        """
        # An inclusive `<= hi` is `< hi + 1us`: timestamptz and datetime both resolve to the
        # microsecond, so one constant statement serves both range shapes.
        hi_excl = hi + dt.timedelta(microseconds=1) if hi_inclusive else hi
        raw = await self._rows(
            f"""
                WITH base AS (
                    SELECT kind, name,
                           PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY duration_ms) AS p50,
                           COUNT(*) AS runs
                      FROM {self.table}
                     WHERE started_at >= :since AND status = 'ok' AND duration_ms IS NOT NULL
                       AND kind <> ALL(:untimed)
                     GROUP BY kind, name
                    HAVING COUNT(*) >= :min_runs
                )
                SELECT w.id, w.parent_id, w.kind, w.name, w.layer, w.started_at, w.duration_ms,
                       w.trace_id, w.span_id, w.status,
                       ROUND(b.p50)::int                        AS p50_ms,
                       ROUND(w.duration_ms / NULLIF(b.p50, 0))::int AS times_slower,
                       b.runs::int                              AS baseline_runs,
                       COUNT(*) OVER () AS n_matched
                  FROM {self.table} w
                  JOIN base b ON b.kind = w.kind AND b.name = w.name
                 WHERE w.started_at >= :lo AND w.started_at < :hi
                   AND w.duration_ms IS NOT NULL
                   AND w.duration_ms > GREATEST(b.p50 * :factor, :floor_ms)
                 ORDER BY (w.duration_ms / NULLIF(b.p50, 0)) DESC, w.id ASC
                 LIMIT :lim
            """,
            lo=lo,
            hi=hi_excl,
            since=since,
            lim=int(limit),
            min_runs=int(min_runs),
            factor=float(factor),
            floor_ms=int(floor_ms),
            untimed=list(self.untimed),
        )
        total = int(raw[0]["n_matched"]) if raw else 0
        rows = [{k: v for k, v in r.items() if k != "n_matched"} for r in raw]
        return OutlierPage(rows, total, total > len(rows))
