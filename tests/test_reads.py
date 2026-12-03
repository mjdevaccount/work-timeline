"""The reads: each statement reaches the session with its binds, and the Python half derives correctly.

The SQL's semantics need PostgreSQL; a receiver's own integration suite runs these classes against
its table. These tests pin what a database is not needed for: the named table, the binds and
their types (a list, not a tuple, for `ANY`/`unnest`), the predicates the design rests on, and the
post-processing.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any

import pytest

from work_timeline.reads import (
    ChangeReads,
    PerfReads,
    PhaseReads,
    TableReads,
    TimelineReads,
    VerdictReads,
)
from work_timeline.receiver.views import UNTIMED_KINDS, OutlierPage, WorkPage

T0 = dt.datetime(2026, 1, 5, 14, 30, tzinfo=dt.UTC)
T1 = T0 + dt.timedelta(days=1)


class Row:
    def __init__(self, m: dict[str, Any]) -> None:
        self._mapping = m


class Result:
    def __init__(self, rows: list[dict[str, Any]], scalar: Any) -> None:
        self._rows = rows
        self._scalar = scalar

    def __iter__(self) -> Any:
        return iter(Row(r) for r in self._rows)

    def scalar(self) -> Any:
        return self._scalar


class Session:
    """Records every statement; answers each with the next queued (rows, scalar)."""

    def __init__(self, *answers: tuple[list[dict[str, Any]], Any]) -> None:
        self.sql: list[str] = []
        self.params: list[dict[str, Any]] = []
        self._answers = list(answers)

    async def execute(self, stmt: Any, params: dict[str, Any]) -> Result:
        self.sql.append(" ".join(str(stmt).split()))
        self.params.append(dict(params))
        rows, scalar = self._answers.pop(0) if self._answers else ([], None)
        return Result(rows, scalar)


def s(*answers: tuple[list[dict[str, Any]], Any]) -> Any:
    return Session(*answers)


@pytest.mark.parametrize("cls", [TimelineReads, VerdictReads, PerfReads, ChangeReads, PhaseReads])
def test_every_read_refuses_a_table_that_is_not_a_plain_identifier(cls: type[TableReads]) -> None:
    with pytest.raises(ValueError, match="plain table identifier"):
        cls(s(), table="audit.units; drop")


CALLS: list[tuple[str, Any]] = [
    ("between", lambda x: TimelineReads(x, table="audit.units").between(T0, T1)),
    ("count_between", lambda x: TimelineReads(x, table="audit.units").count_between(T0, T1)),
    ("window", lambda x: TimelineReads(x, table="audit.units").window(T0, T1)),
    ("unit", lambda x: TimelineReads(x, table="audit.units").unit(1)),
    ("children", lambda x: TimelineReads(x, table="audit.units").children(1)),
    (
        "step_start_containing",
        lambda x: TimelineReads(x, table="audit.units").step_start_containing(
            kind="job", name="n", layer="process", at=T0
        ),
    ),
    ("degraded_between", lambda x: VerdictReads(x, table="audit.units").degraded_between(T0, T1)),
    ("verdicts", lambda x: VerdictReads(x, table="audit.units").verdicts(since=T0, key="k")),
    ("verdict_counts", lambda x: VerdictReads(x, table="audit.units").verdict_counts(since=T0, key="k")),
    ("baselines", lambda x: PerfReads(x, table="audit.units").baselines(since=T0)),
    ("p50_drift", lambda x: PerfReads(x, table="audit.units").p50_drift(now=T1)),
    (
        "outliers_between",
        lambda x: PerfReads(x, table="audit.units").outliers_between(T0, T1, hi_inclusive=False, since=T0),
    ),
    ("deploys_between", lambda x: ChangeReads(x, table="audit.units").deploys_between(since=T0, until=T1)),
    ("neighbor_deploy", lambda x: ChangeReads(x, table="audit.units").neighbor_deploy(name="api", at=T0)),
    ("window_profile", lambda x: ChangeReads(x, table="audit.units").window_profile(since=T0, until=T1)),
    ("dominant_stamp", lambda x: ChangeReads(x, table="audit.units").dominant_stamp("b", since=T0, until=T1)),
    ("breakdowns", lambda x: PhaseReads(x, table="audit.units").breakdowns(kind="job", name="n")),
    ("noted_median", lambda x: PhaseReads(x, table="audit.units").noted_median(kind="job", key="k", field="f")),
]


@pytest.mark.parametrize(("label", "call"), CALLS, ids=[c[0] for c in CALLS])
async def test_every_statement_reads_only_the_callers_table(label: str, call: Any) -> None:
    """No read may name a table of its own: every FROM and JOIN target is the argument."""
    import re

    sess = s(([], 0))
    await call(sess)
    assert len(sess.sql) == 1, label
    targets = set(re.findall(r"(?<!DISTINCT )\b(?:FROM|JOIN)\s+([A-Za-z_][\w.]*)", sess.sql[0]))
    targets -= {"u", "counts", "why", "base", "unnest", "LATERAL"}
    assert targets == {"audit.units"}, f"{label} reads {targets}"


# ----------------------------------------------------------------------------- timeline


async def test_between_is_half_open_oldest_first_and_capped() -> None:
    sess = s()
    await TimelineReads(sess, table="t").between(T0, T1, limit=7)
    assert "started_at >= :d AND started_at < :d_end" in sess.sql[0]
    assert "ORDER BY started_at ASC, id ASC" in sess.sql[0]
    assert sess.params[0] == {"d": T0, "d_end": T1, "lim": 7}


async def test_count_between_is_its_own_statement() -> None:
    sess = s(([], 12))
    assert await TimelineReads(sess, table="t").count_between(T0, T1) == 12
    assert sess.sql[0].startswith("SELECT COUNT(*) FROM t")


async def test_page_takes_truncated_from_the_probe_not_from_the_count() -> None:
    """The count is read after the rows, on its own snapshot: a row landing in between must not
    make a range that fit announce a truncation."""
    rows = [{"id": i} for i in range(3)]
    sess = s((rows, None), ([], 4))
    page = await TimelineReads(sess, table="t").page(T0, T1, limit=3)
    assert isinstance(page, WorkPage)
    assert sess.params[0]["lim"] == 4, "one extra row is the probe"
    assert (len(page.rows), page.total, page.truncated) == (3, 4, False)


async def test_page_says_truncated_when_the_probe_found_more() -> None:
    sess = s(([{"id": i} for i in range(4)], None), ([], 900))
    page = await TimelineReads(sess, table="t").page(T0, T1, limit=3)
    assert (len(page.rows), page.total, page.truncated) == (3, 900, True)


async def test_window_is_inclusive_on_both_ends_with_a_probe() -> None:
    sess = s(([{"id": i} for i in range(3)], None))
    rows, truncated = await TimelineReads(sess, table="t").window(T0, T1, limit=2)
    assert "started_at >= :lo AND started_at <= :hi" in sess.sql[0]
    assert sess.params[0]["lim"] == 3
    assert (len(rows), truncated) == (2, True)


async def test_unit_is_none_when_absent_and_a_dict_when_present() -> None:
    assert await TimelineReads(s(), table="t").unit(9) is None
    assert await TimelineReads(s(([{"id": 9}], None)), table="t").unit(9) == {"id": 9}


async def test_children_binds_the_parent() -> None:
    sess = s()
    await TimelineReads(sess, table="t").children(9, limit=5)
    assert "WHERE parent_id = :id" in sess.sql[0]
    assert sess.params[0] == {"id": 9, "lim": 5}


async def test_step_start_containing_ignores_rows_never_closed() -> None:
    sess = s(([], T0))
    got = await TimelineReads(sess, table="t").step_start_containing(kind="job", name="n", layer="process", at=T1)
    assert got == T0
    assert "started_at <= :at AND ended_at >= :at" in sess.sql[0]
    assert "min(started_at)" in sess.sql[0]


# ----------------------------------------------------------------------------- verdict


async def test_degraded_reads_the_keys_the_receiver_writes() -> None:
    sess = s()
    await VerdictReads(sess, table="t").degraded_between(T0, T1, limit=4)
    sql = sess.sql[0]
    for key in ("'degraded'", "'swallowed_errors'", "'degraded_reasons'"):
        assert key in sql
    assert "ORDER BY c.n_errors DESC, c.last_at DESC" in sql
    assert sess.params[0] == {"lo": T0, "hi": T1, "limit": 4}


async def test_degraded_counts_each_unit_once_however_many_reasons() -> None:
    """The reasons are expanded one row per reason; the counts must never see that expansion, or a
    unit with two reasons counts as two units with twice its errors."""
    sess = s()
    await VerdictReads(sess, table="t").degraded_between(T0, T1)
    sql = sess.sql[0]
    counts = sql[sql.index("counts AS (") : sql.index("why AS (")]
    why = sql[sql.index("why AS (") : sql.index("SELECT c.kind")]
    assert "COUNT(*)" in counts and "swallowed_errors" in counts and "FROM u GROUP BY kind, name" in counts
    assert "jsonb_array_elements_text" not in counts
    assert "jsonb_array_elements_text" in why and "COUNT(" not in why and "SUM(" not in why


async def test_verdicts_bind_the_key_and_the_exclusions_as_values() -> None:
    sess = s(([{"name": "grade", "status": "jammed", "attrs": {"k": "jammed"}, "ended_at": None}], None))
    out = await VerdictReads(sess, table="t").verdicts(since=T0, key="k", exclude=("healthy",), limit=7)
    assert out[0]["status"] == "jammed"
    assert "attrs ? CAST(:key AS text)" in sess.sql[0]
    assert "attrs->>CAST(:key AS text) IS NOT NULL" in sess.sql[0], "a JSON null is not a status"
    assert "<> ALL(CAST(:exclude AS text[]))" in sess.sql[0]
    assert "ORDER BY started_at DESC" in sess.sql[0]
    assert sess.params[0] == {"since": T0, "key": "k", "exclude": ["healthy"], "limit": 7}


async def test_verdict_counts_cover_every_status_with_no_limit() -> None:
    sess = s(([{"status": "healthy", "n": 40}, {"status": "jammed", "n": 1}], None))
    out = await VerdictReads(sess, table="t").verdict_counts(since=T0, key="k")
    assert out == {"healthy": 40, "jammed": 1}
    assert "LIMIT" not in sess.sql[0] and "GROUP BY" in sess.sql[0]


async def test_no_verdict_at_all_is_an_empty_dict() -> None:
    assert await VerdictReads(s(), table="t").verdict_counts(since=T0, key="k") == {}


# ----------------------------------------------------------------------------- perf


async def test_baselines_count_ok_runs_and_skip_untimed_kinds() -> None:
    sess = s()
    await PerfReads(sess, table="t").baselines(since=T0, min_runs=4)
    sql = sess.sql[0]
    assert "status = 'ok'" in sql and "kind <> ALL(:untimed)" in sql
    assert "HAVING" not in sql, "thin identities are returned with measurable=false, not dropped"
    assert sess.params[0]["untimed"] == list(UNTIMED_KINDS)
    assert isinstance(sess.params[0]["untimed"], list)


async def test_the_untimed_kinds_are_an_argument() -> None:
    sess = s()
    await PerfReads(sess, table="t", untimed=("worker",)).baselines(since=T0)
    assert sess.params[0]["untimed"] == ["worker"]


async def test_p50_drift_windows_and_binds() -> None:
    sess = s()
    await PerfReads(sess, table="t").p50_drift(now=T1, window_days=7, min_runs=20)
    p = sess.params[0]
    assert (p["now"], p["mid"], p["start"]) == (T1, T1 - dt.timedelta(days=7), T1 - dt.timedelta(days=14))
    assert p["min_runs"] == 20
    assert all(isinstance(p[k], list) and p[k] == [] for k in ("rb_kinds", "rb_names", "rb_from", "rb_since"))


async def test_p50_drift_gates_both_windows_and_takes_dispersion_from_the_prior_only() -> None:
    sess = s()
    await PerfReads(sess, table="t").p50_drift(now=T1)
    sql = sess.sql[0]
    assert sql.count(">= :min_runs") == 2
    tail = sql[sql.index("PERCENTILE_CONT(0.9)") :][:200]
    assert "FILTER (WHERE started_at < :mid)" in tail
    assert sql.count("FILTER (WHERE started_at < :mid)") >= 2
    where = sql[sql.index("WHERE started_at >= :start") : sql.index("GROUP BY kind, name, layer")]
    assert "(rb.rb_since IS NULL OR started_at >= rb.rb_since OR started_at < rb.rb_from)" in where


@dataclass(frozen=True)
class Change:
    kind: str
    name: str
    since: dt.datetime
    excluded_from: dt.datetime | None = None


async def test_one_declaration_per_identity_the_latest_since_wins() -> None:
    t0, t1, t2 = T0, T0 + dt.timedelta(days=1), T0 + dt.timedelta(days=5)
    sess = s()
    await PerfReads(sess, table="t").p50_drift(
        now=T0 + dt.timedelta(days=6),
        rebaselines=(Change("job", "a", t1), Change("job", "a", t2, excluded_from=t0), Change("job", "b", t1)),
    )
    p = sess.params[0]
    assert p["rb_kinds"] == ["job", "job"] and p["rb_names"] == ["a", "b"]
    assert p["rb_since"] == [t2, t1] and p["rb_from"] == [t0, None]


async def test_ratio_and_spread_are_none_when_the_prior_cannot_divide() -> None:
    rows = [
        {"name": "ok", "recent_p50": 300, "prior_p50": 100, "prior_p90": 120},
        {"name": "no_p90", "recent_p50": 900, "prior_p50": 100, "prior_p90": None},
        {"name": "no_prior", "recent_p50": 900, "prior_p50": None, "prior_p90": 150},
        {"name": "zero", "recent_p50": 5000, "prior_p50": 0, "prior_p90": 0},
    ]
    out = {r["name"]: r for r in await PerfReads(s((rows, None)), table="t").p50_drift(now=T1)}
    assert (out["ok"]["ratio"], out["ok"]["spread"]) == (3.0, 1.2)
    assert out["no_p90"]["spread"] is None and out["no_p90"]["ratio"] == 9.0
    assert out["no_prior"]["ratio"] is None and out["no_prior"]["spread"] is None
    assert out["zero"]["ratio"] is None and out["zero"]["spread"] is None


async def test_outliers_count_what_matched_and_strip_the_count_from_rows() -> None:
    rows = [{"id": 1, "n_matched": 40}, {"id": 2, "n_matched": 40}]
    page = await PerfReads(s((rows, None)), table="t").outliers_between(T0, T1, hi_inclusive=False, since=T0)
    assert isinstance(page, OutlierPage)
    assert page.rows == [{"id": 1}, {"id": 2}]
    assert (page.total, page.truncated) == (40, True)


async def test_no_outlier_is_a_zero_total() -> None:
    page = await PerfReads(s(), table="t").outliers_between(T0, T1, hi_inclusive=True, since=T0)
    assert page == OutlierPage([], 0, False)


@pytest.mark.parametrize(("inclusive", "hi"), [(False, T1), (True, T1 + dt.timedelta(microseconds=1))])
async def test_one_statement_serves_both_range_shapes(inclusive: bool, hi: dt.datetime) -> None:
    sess = s()
    await PerfReads(sess, table="t").outliers_between(T0, T1, hi_inclusive=inclusive, since=T0)
    assert "w.started_at >= :lo AND w.started_at < :hi" in sess.sql[0]
    assert sess.params[0]["hi"] == hi
    assert "ORDER BY (w.duration_ms / NULLIF(b.p50, 0)) DESC, w.id ASC" in sess.sql[0]
    assert "GREATEST(b.p50 * :factor, :floor_ms)" in sess.sql[0]


# ----------------------------------------------------------------------------- change


async def test_deploys_between_returns_every_deploy_unit() -> None:
    sess = s()
    await ChangeReads(sess, table="t").deploys_between(since=T0, until=T1)
    assert "kind = 'deploy'" in sess.sql[0] and ":op_key" not in sess.sql[0]


@pytest.mark.parametrize(("direction", "cmp", "order"), [("previous", "<", "DESC"), ("next", ">", "ASC")])
async def test_neighbor_deploy_filters_build_ops(direction: str, cmp: str, order: str) -> None:
    sess = s(([{"id": 3}], None))
    got = await ChangeReads(sess, table="t", build_ops=("ship",)).neighbor_deploy(
        name="api", at=T0, direction=direction
    )
    assert got == {"id": 3}
    assert f"started_at {cmp} :at" in sess.sql[0] and f"ORDER BY started_at {order}" in sess.sql[0]
    assert "attrs->>CAST(:op_key AS text) = ANY(:ops)" in sess.sql[0]
    assert sess.params[0] == {"name": "api", "at": T0, "ops": ["ship"], "op_key": "op"}


async def test_neighbor_deploy_refuses_an_unknown_direction() -> None:
    with pytest.raises(ValueError, match="must be previous"):
        await ChangeReads(s(), table="t").neighbor_deploy(name="api", at=T0, direction="sideways")


async def test_window_profile_leaves_out_cancelled_deploys_and_untimed() -> None:
    sess = s()
    await ChangeReads(sess, table="t").window_profile(since=T0, until=T1)
    sql = sess.sql[0]
    assert "status IN ('ok', 'failed')" in sql and "kind <> 'deploy'" in sql
    assert sess.params[0]["untimed"] == list(UNTIMED_KINDS)


async def test_dominant_stamp_is_the_mode_over_root_rows() -> None:
    sess = s(([], "abc123"))
    assert await ChangeReads(sess, table="t").dominant_stamp("build", since=T0, until=T1) == "abc123"
    assert "mode() WITHIN GROUP" in sess.sql[0] and "parent_id IS NULL" in sess.sql[0]
    assert sess.params[0]["key"] == "build"
    assert sess.sql[0].count("CAST(:key AS text)") == 2 and "'build'" not in sess.sql[0]


# ----------------------------------------------------------------------------- phases


async def test_breakdowns_keep_object_values_only() -> None:
    rows = [{"phase_ms": {"fetch": 10}}, {"phase_ms": '{"fetch": 12}'}, {"phase_ms": "[1]"}, {"phase_ms": None}]
    sess = s((rows, None))
    out = await PhaseReads(sess, table="t").breakdowns(kind="job", name="etl", days=3, limit=5)
    assert out == [{"fetch": 10}, {"fetch": 12}]
    assert "status = 'ok'" in sess.sql[0]
    assert sess.sql[0].count("CAST(:key AS text)") == 2 and "'phase_ms'" not in sess.sql[0]
    assert sess.params[0] == {"kind": "job", "name": "etl", "key": "phase_ms", "d": 3, "lim": 5}


async def test_noted_median_is_none_when_nothing_was_noted() -> None:
    got = await PhaseReads(s(([{"runs": 0, "median": None}], None)), table="t").noted_median(
        kind="job", key="err", field="pct"
    )
    assert got == (0, None)
    sess = s(([{"runs": 4, "median": 12.5}], None))
    await PhaseReads(sess, table="t").noted_median(kind="job", key="err", field="pct")
    assert "(attrs->CAST(:key AS text)->>CAST(:field AS text))::float8" in sess.sql[0]
    assert "attrs ? CAST(:key AS text)" in sess.sql[0]
    got = await PhaseReads(s(([{"runs": 4, "median": 12.5}], None)), table="t").noted_median(
        kind="job", key="err", field="pct"
    )
    assert got == (4, 12.5)


# ----------------------------------------------------------------------------- the seams


async def test_a_subclass_replacing_the_seams_is_used_by_every_read() -> None:
    seen: list[str] = []

    class Patched(PerfReads):
        async def _rows(self, sql: str, **p: Any) -> list[dict[str, Any]]:
            seen.append(sql)
            return [{"name": "x", "recent_p50": 2, "prior_p50": 1, "prior_p90": 1}]

    out = await Patched(None, table="t").p50_drift(now=T1)  # type: ignore[arg-type]
    assert len(seen) == 1 and out[0]["ratio"] == 2.0
