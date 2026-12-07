# ADR 0005 — Source of truth: PostgreSQL record, Temporal execution

- **Status:** Accepted
- **Date:** 2026-12-07

## Context

Two stateful systems hold information about an action: PostgreSQL and Temporal. If both are
treated as authoritative for the same fact, they disagree after a crash and nobody knows which
wins. Several Temporal behaviours can produce a second run for the same action:

- Temporal's default workflow ID reuse policy allows a new run after the previous one closed.
- Even with `REJECT_DUPLICATE`, protection lasts only while the closed run's history is retained.
- A replayed outbox entry, a delayed start request, a workflow reset, a workflow retry policy and
  continue-as-new all create runs with new run IDs.

Any of these must be unable to cause a second dispatch.

## Decision

### 1. Ownership of facts

| Fact | Authority |
| --- | --- |
| Admission record (immutable request, canonical payload hash), request keys, intents | PostgreSQL |
| Action lifecycle state and the claim token of the run allowed to execute it | PostgreSQL |
| Reservations, quarantines, approvals, delegation grants, cancellation requests | PostgreSQL |
| Attempt history: dispatch intents and attempt assessments (append-only) | PostgreSQL |
| Audit log (append-only) and outbox | PostgreSQL |
| In-flight orchestration: current step, timers, waits, activity results | Temporal |
| Ledger projection (sequence-versioned) | Display and lifecycle events only; never authorizes (INV-17) |
| What happened at the target | Only trusted evidence (INV-01) |

Every decision whether to **write** is computed from PostgreSQL state inside the pre-dispatch
transaction (ADR 0004 §5), never from workflow memory. The workflow may decide to wait, poll,
verify or ask for review; it cannot by itself authorize a write.

### 2. Lifecycle states move forward only

The action record's lifecycle state is one of `PENDING` → `START_REQUESTED` → `RUNNING` →
`CLOSED`, with `REVIEW` (operator review) reachable from `START_REQUESTED` and `RUNNING`. Every
transition is a conditional update from an explicitly named previous state; **no transition goes
backward**, and `CLOSED` is final. An outbox entry or start request that finds the record in any
state other than `PENDING` or `START_REQUESTED` does nothing except look the state up.

### 3. Start protocol and run claim

1. The admission transaction writes the action record in `PENDING`, the reservation (ADR 0004)
   and an outbox entry, atomically.
2. The outbox dispatcher moves `PENDING` → `START_REQUESTED` and starts the workflow with the
   deterministic workflow ID (tenant ID and action ID), **ID reuse policy `REJECT_DUPLICATE`** and
   **ID conflict policy `FAIL`** (never terminate an existing run). "Already started" or "already
   exists" answers mean "a run exists; look it up", never "start again with another ID".
3. The workflow generates a **claim token** deterministically at its first step and carries it
   through continue-as-new. Its first activity claims the action with a conditional update:
   `START_REQUESTED` → `RUNNING` with this token, **or** already `RUNNING` with this same token
   (so a retried claim activity whose first completion was lost does not lose its own claim).
   A run that fails to claim stops without doing anything else.
4. Every pre-dispatch transaction checks the claim token. A run without the claim can never
   dispatch, whether it comes from a duplicate start, a delayed start, a reset or a start after
   retention expiry.
5. Action workflows have **no workflow retry policy, no workflow execution timeout and no run
   timeout**. Temporal **reset is not used** on action workflows; a stuck action goes to operator
   review instead.

### 4. The workflow does not close while the action is unresolved

The workflow closes (`RUNNING` → `CLOSED`, recording the result in PostgreSQL) only when the
action is resolved: verified, confirmed not applied, rejected before dispatch, or resolved by an
audited operator verdict. Cancellation is a state inside the running workflow, not a reason to
close: after a possible dispatch, reconciliation continues (INV-18). Long reconciliation uses
continue-as-new with the same claim token.

### 5. Fail closed on ambiguity

- A record in `RUNNING` without an open Temporal run (terminated, timed out, failed, or no longer
  known after retention) goes to `REVIEW`: no new start, the resource stays quarantined, an
  operator resolves the outcome. A write may have been sent.
- A record in `START_REQUESTED` may be started again only while no run holds the claim: no step
  that can dispatch has run, and any new run must still win the claim. This is consistent with
  INV-07 revision 2.
- If the dispatcher cannot tell whether its state change committed, it re-reads the record before
  acting.

### 6. Retention and projection

- Temporal retention is configured well above the outbox dispatcher's maximum delay, and the ratio
  is monitored. This reduces how often §5 applies; it is not what makes the design safe.
- The projection is built from the PostgreSQL attempt history, audit log and lifecycle state with
  a sequence number per action; gaps are detected and shown as stale. Lifecycle events come from
  the projection with a deterministic event ID (action ID and sequence), never from workflow code.
  Authorization, reservation, release and dispatch code paths cannot accept a projection type.

## Consequences

- At most one run per action can dispatch, independent of Temporal retention, resets or
  duplicate starts (INV-07).
- Extra conditional updates at the claim and before every dispatch.
- Some crash windows end in operator review instead of automatic progress. This is the intended
  trade of liveness for safety.
- Workflows of unresolved actions can run for a long time; continue-as-new is required.

## Alternatives considered

- **Temporal as the only authority, database as a projection.** Simpler, but cannot prevent a
  second run after retention expiry and makes admission and reservation non-atomic.
- **Claim by Temporal run ID.** Breaks on continue-as-new and on a lost claim completion; claiming
  by workflow ID would let every duplicate run pass.
- **Rely on retention being "long enough".** Turns a safety property into a configuration hope.

## Verification

- Crash tests between admission commit and start, between start and acknowledgement, after claim
  and after close: no second action, no second dispatch.
- A replayed outbox entry against a `CLOSED` record changes nothing.
- A second run for the same action (simulating retention expiry or reset) loses the claim and
  dispatches nothing; a retried claim activity of the owning run keeps its claim.
- A test that action workflows are started with `REJECT_DUPLICATE`, `FAIL` and no timeouts or retry
  policy.
- A `RUNNING` record without an open run goes to `REVIEW`; cancellation after a possible dispatch
  keeps reconciliation running.
