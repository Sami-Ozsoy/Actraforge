# ADR 0004 — Concurrency control and resource reservation

- **Status:** Accepted
- **Date:** 2026-12-07

## Context

Several races can produce duplicate or conflicting external effects: two identical submissions at
the same time, two different actions on the same device, a duplicate workflow run, a cancellation
racing a dispatch, and a new write while an earlier write's outcome is still unknown. Locks held in
process memory or tied to a database session do not survive crashes, and an unknown outcome can
last far longer than any session.

## Decision

### 1. PostgreSQL decides

All coordination is decided in PostgreSQL by unique constraints, insert-on-conflict and
conditional updates (compare-and-set), not by in-process locks, advisory locks or a lock workflow.
Correctness must not depend on an isolation level stronger than read committed. A select followed
by an insert is never used to enforce uniqueness.

### 2. Canonical resource key

Each action declares the resources it writes; the action definition maps them to canonical keys
`(tenant, resource_kind, resource_id)`. Canonicalization is a pure domain function. In v0.1 two
managed writes conflict if they share a canonical key; finer compatibility rules come later.

### 3. Request keys

A request key is scoped by `(tenant, requesting principal, request key)`. The same principal and
key return the same action; the same principal and key with a different canonical payload hash is
a deterministic conflict (INV-08). Another principal using the same key gets nothing from it and
learns nothing about it. Linking submissions across keys or principals is intent identity, decided
separately.

### 4. Reservation

At most one active reservation per canonical key, enforced by a partial unique index. It is taken
**in the admission transaction**, together with the action record, request-key record and outbox
entry. A conflicting admission returns a deterministic conflict; v0.1 does not queue.

| State | Meaning | Leaves by |
| --- | --- | --- |
| `RESERVED` | Held; no write of this action dispatched yet | Dispatch intent → `QUARANTINED`; plain release → `RELEASED` |
| `QUARANTINED` | A write may have been sent and the action is not yet resolved | Trusted resolution → `RELEASED`; risk-release → `RELEASED` |
| `RELEASED` | Final for this reservation | — |

- **Plain release** is allowed only from `RESERVED`, or after the outcome is resolved by trusted
  evidence. It happens on success, rejection before dispatch, expired or rejected approval, and
  cancellation before dispatch.
- Releasing a `QUARANTINED` reservation without trusted resolution is a **risk-release**: an
  explicitly authorized operator decision with a reason, recorded in the audit log (INV-15,
  INV-19).
- Release changes coordination state only, never the outcome (INV-16).
- An action whose reservation is released can never take it again and never writes again.

### 5. Pre-dispatch transaction

Each write attempt starts with one PostgreSQL transaction, executed inside the write activity
itself (maximum attempts 1, ADR 0002). In that transaction:

1. The action is `RUNNING` and the claim token matches this run (ADR 0005).
2. The reservation is this action's and is `RESERVED` or `QUARANTINED`.
3. No cancellation is recorded for the action.
4. Authorization, delegation grants (ADR 0003) and approval binding (scope hash, versions, expiry)
   are re-checked against current policy using trusted facts (INV-09, INV-10).
5. The recovery decision is computed by the pure core over the **PostgreSQL attempt history**
   (`decide_after_attempt`, RECOVERY_DECISION_TABLE), not from workflow memory. The full write
   permission evaluated at this step is `write_permitted` (OUTCOME_SEMANTICS §5.2), of which this
   decision is the first condition.
6. The attempt's dispatch intent is inserted under a unique constraint on
   `(action, attempt number)`, and the reservation moves to `QUARANTINED`.

Only after this transaction commits is the request sent. If any check fails, nothing is sent. If
the commit result is unknown, nothing is sent and the attempt counts as `UNKNOWN`
(conservatively; the recovery table treats a recorded dispatch intent as possibly sent).

*Refined by `STATE_MACHINE.md` §3.3 (2026-12-08):* between the intent and the send, the write
activity commits a second conditional update that moves the attempt from `INTENT` to `SENDING`, and
sends only after it commits. An abort is the competing update from `INTENT` to `ABORTED`, so an
attempt recorded as aborted was never sent. This is what makes the recovery table's "aborted send
is recorded durably before anything is sent" checkable.

### 6. Cancellation

Cancellation is a conditional update on the same action row the pre-dispatch transaction checks.
Whichever commits first wins: a cancellation that commits first prevents the write; a cancellation
that commits after a dispatch intent counts as cancellation after possible dispatch, keeps the
quarantine and lets reconciliation continue (INV-18).

### 7. Fencing

Each reservation carries a fencing number taken from a durable per-key counter row
(`UPDATE … RETURNING`), never computed as a maximum over existing rows. It is passed to the target
only where the target, or a trusted boundary in front of it, enforces it. Elsewhere it is recorded
but not counted as protection.

### 8. Database retries are not write retries

Database transactions may be retried on serialization or deadlock errors, because a database
transaction has no external effect. A target write is never sent from inside such a retry loop.

## Consequences

- Reservations and quarantines are durable, auditable and tenant-scoped, and survive any crash.
- A resource stays blocked while an outcome is unknown. This is intended; liveness comes from
  reconciliation and audited operator decisions, not from timeouts.
- Holding the reservation from admission means a resource is also blocked while an action waits
  for approval.
- Every dispatch pays one transaction with several checks. This is the price of making each write
  decision from authoritative state.
- Writers that bypass Actraforge are not prevented from writing; only managed writes are
  coordinated, and this is stated in the documentation.

## Alternatives considered

- **Lock workflow in Temporal per resource.** Durable, but moves coordination authority out of the
  database that owns admission, so admission and reservation could not commit atomically.
- **PostgreSQL advisory locks.** Bound to a session; they cannot represent a quarantine that lasts
  while an outcome is unknown.
- **Pre-dispatch check of the reservation only.** Every run of the same action holds the same
  reservation, so a duplicate or reset run would pass it.

## Verification

- Concurrent duplicate submission tests: same action or same conflict, never two actions; another
  principal's identical key neither attaches nor discloses.
- Conflicting-admission tests on one canonical key.
- Release tests: plain release of a `QUARANTINED` reservation is rejected; risk-release requires
  authorization and is audited; a released action cannot dispatch.
- Pre-dispatch tests for each check in §5, including a duplicate run, a revoked delegation and an
  expired approval.
- Cancel-versus-dispatch race tests.
- Lab scenarios measuring conflicting and duplicate effects under concurrency.
