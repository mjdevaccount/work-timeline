---
status: accepted
date: 2026-12-03
---

# The reads over the unit table live beside its writer, with the table, the day and the keys as arguments

Decided in 0.6.0 (`work_timeline.reads`).

## Context and problem statement

0.5.0 moved every write statement against the receiver's unit table into this package
(ADR-0008). The reads stayed in the receiver's application: the timeline of a range, the units
that finished degraded, usual-duration baselines, week-over-week p50 drift, slow-run outliers,
deploy attribution and per-step timing history. Each one carries a rule that took a wrong answer
to find, and none of the rules is about the receiver that found it:

- A capped list rendered as the whole: a timeline read forwards and capped showed the start of
  the range, and the count beside it was the cap. A page now carries its range's total.
- A truncation flag derived from `total > len(rows)` across two statements announced a truncation
  that never happened when a row landed between them. The flag comes from a one-extra-row probe.
- Thin identities dropped from the baselines, so "could not be checked" read as "nothing was
  slow". They are returned with `measurable` false.
- A drift threshold on run count did not control noise; the prior window's own dispersion does,
  and taken over both windows it lets a drifting identity hide behind its own drift.
- A window around an instant read as the calendar day of the instant missed the rows across the
  boundary. Window reads are inclusive and fetched as the window.

A second receiver reading the same table would have to rediscover each one, and the keys these
reads depend on (`degraded`, `swallowed_errors`, `degraded_reasons`, a `Phases` breakdown) are
written by this package.

## Decision drivers

- The reads belong with the writer whose rows they interpret (ADR-0008), not with one deployment.
- No deployment name in the package: the table, the time zone of a "day", the attribute keys a
  deployment notes its own statuses and stamps under, and its declared workload changes are the
  caller's.
- The remote client keeps its single runtime dependency.

## Considered options

1. Leave the reads in the receiver's application.
2. Add them to `work_timeline.receiver`.
3. A sibling package, `work_timeline.reads`, installed by the same `receiver` extra.

## Decision outcome

Chosen option 3. Reads and writes are separate concerns with separate callers (a writer never
reads back, a report never writes), so they get separate modules; they share the extra because
they share the table and SQLAlchemy.

- A range is a pair of instants. A calendar day depends on a time zone, so the caller converts
  the day; the package never assumes one. The per-step history and the noted-error summary are
  the exception: each looks back a number of days on the database's clock, a trailing window
  with no calendar boundary in it.
- The table is checked by the same rule as `WorkStore`. Attribute keys a caller chooses are bound
  as values, never spliced into a statement. The closed vocabulary (`ok`, `failed`, `deploy`)
  and the keys this package writes stay literal.
- Every statement goes through two methods, `_rows` and `_scalar`, so a caller's repository base
  with the same signatures composes with a read class (the read class first in the bases), and a
  test can patch the seam to drive the post-processing without a database.
- A per-identity count counts each unit once. The degraded read the move started from expanded
  each unit into one row per noted reason before counting, so a unit with two reasons counted as
  two units with twice its errors; the reasons are now aggregated apart from the counts.
- A declared workload change is a protocol (`WorkloadChange`), so a caller's own record of why a
  history stopped being comparable is passed as it is.

### Consequences

- Good: a second receiver gets the reads, and their rules, by naming its table.
- Good: the remote client's install is unchanged.
- Bad: the statements are PostgreSQL (`jsonb`, `FILTER`, `PERCENTILE_CONT`, `unnest`); this
  package's suite pins the statements and the derivations without a database, and the semantics
  are proved by a receiver's integration suite against its table.
