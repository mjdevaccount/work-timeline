---
status: accepted
date: 2026-12-01
---

# A step timing is a measurement on a unit, not a unit of its own

Decided in 0.4.0 (`work_timeline.phases`).

## Context and problem statement

A timeline row answers "what ran, how long, nested under what" at a scale a person can read: a
few thousand units a day. Each unit costs a write when it opens and another when it closes. Once
the timeline shows that one step takes most of a unit's time, the next question is which of that
step's sub-steps is slow.

Wrapping each sub-step in its own unit answers it at a price that grows with the work. For example,
8 sub-steps in a unit that runs 3 times per cycle over 195 cycles a day is 4,680 extra units a
day, and at a measured 5.4 ms per unit round trip it adds about 43 ms to every run. That
instruments slow I/O by adding I/O, and it inflates the table whose value is staying readable.

## Decision drivers

- Finding the slow sub-step must not add rows or requests.
- The code being timed must not take a timeline client or a session as a parameter.

## Considered options

1. A child unit per sub-step.
2. An in-memory breakdown attached to the enclosing unit's attributes when it closes.

## Decision outcome

Chosen option 2. `Phases` is a dict and a monotonic clock. A block named again adds to its total,
so a step inside a loop reports its whole share. A block that raised still records its time,
because a failing call is not free. The caller returns `Phases.ms` as ordinary data, and the
recording site attaches it to the unit that already has a row (for example as `phase_ms`), which
travels in that unit's close.

`total()` compared with the unit's duration sizes the remainder no phase covers.

### Consequences

- Good: zero extra rows or requests; the timed code has no dependency on the timeline.
- Bad: a sub-step has no status, nesting or error of its own. A sub-step that can fail on its own
  and be retried is a unit, and earns a row.
