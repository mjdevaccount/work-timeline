---
status: accepted
date: 2026-12-01
---

# The receiver's in-process writer lives beside the contract, with the table and span injected

Decided in 0.5.0 (`work_timeline.receiver`).

## Context and problem statement

A receiver records its own work on the same timeline that remote writers post to: units opened in
its own process, by its scheduled requests, its workers and its long-running processes. That
in-process writer carried the same rules as the remote client (write on entry, never fatal,
cancelled is not failed) plus three of its own that took incidents to find:

- An open whose timeout fired after the insert committed left a `running` row the writer could no
  longer address, until something outside closed it a day later.
- A close cancelled mid-write (a client dropping a streamed response) left the row `running`.
- The default SIGTERM disposition ends the interpreter without unwinding, so every deploy
  orphaned the rows of the processes it stopped.

All of it lived in one receiver's application, so a second receiver would have to rediscover
each rule.

## Decision drivers

- The rules belong with the contract they enforce (ADR-0004, ADR-0005), not with one deployment.
- No deployment name in the package: the table, the session factory, the span, the cancel
  predicate and the root stamps (a build id, a host, a run id) are the caller's.
- The remote client keeps its single runtime dependency.

## Considered options

1. Leave the in-process writer in the receiver's application.
2. A general platform package.
3. This package, behind an optional `receiver` extra.

## Decision outcome

Chosen option 3. `work_timeline.receiver` holds `Receiver` (configured once with a store factory
and hooks), `Work`, `current_work`, `degraded`, the bounded writes and their recovery
(`writes`), every write statement against the unit table (`store.WorkStore`, the table a checked
argument), one unit per process run with the signal guard (`process`), and the read shapes
(`views`). The extra adds SQLAlchemy; the base install is unchanged.

The recoveries, each safe to repeat because every close only touches a row still `running`:

1. An open that never confirmed an id closes by the natural key `(kind, name, started_at)`; the
   writer computed `started_at`, so it holds the only identity it needs.
2. A close that did not land, or was cancelled mid-write, is retried in the background with its
   original `ended_at`, at most `MAX_PENDING` at once. A recovered row says so in
   `attrs.timeline_recovered`.
3. The first SIGTERM or SIGHUP cancels the run, so open units close `cancelled`; a second
   restores the default and re-sends it. The guard's state is stamped on each root row, so a row
   a reaper later closes says whether its process was killed past a guard or ran with none.

A recovery that never lands leaves the row `running`, for the receiver's reaper and stuck-unit
alert, which watch that spot from outside the writer.

The schema stays in the receiver's migrations. The package writes rows; it never creates tables.

### Consequences

- Good: a second receiver gets the recoveries by configuring a `Receiver`.
- Good: the remote client's install is unchanged.
- Bad: the statements are PostgreSQL (`jsonb`, `||`); another database needs its own store, which
  the `writes.Store` protocol admits.
