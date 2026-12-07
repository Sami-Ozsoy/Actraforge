# ADR 0002 — Temporal as the workflow engine

- **Status:** Accepted
- **Date:** 2026-12-07

## Context

An action's lifecycle spans minutes to days: approval waits, delayed delivery to offline devices,
reconciliation polling, expiry deadlines. It must survive process crashes and restarts without
losing its place and without re-running a write. Building durable timers, resumable state and
replay on top of a database and a job queue is a project of its own and a frequent source of the
exact bugs Actraforge exists to prevent.

## Decision

1. **Temporal** (Python SDK) runs the action lifecycle. One workflow execution per action; the
   workflow ID is a deterministic function of tenant ID and action ID.
2. Workflow code is thin: it sequences activities and calls the pure domain core for every
   decision (ADR 0006). The domain core is deterministic and free of I/O, so it is safe to call
   inside the workflow sandbox.
3. **Write activities run at most once per attempt**: retry policy maximum attempts = 1, and hidden
   retries in HTTP clients and SDKs used by write activities are disabled (INV-06). A timed-out or
   failed write activity yields an `UNKNOWN` attempt outcome, never an automatic resend. Read and
   verification activities may retry.
4. Workflow changes follow Temporal versioning/patching; replay of recorded histories with the new
   code runs in CI before a workflow change is merged.
5. Temporal is used directly. There is no pluggable workflow-engine abstraction.
6. What Temporal is and is not authoritative for is defined in ADR 0005.

## Consequences

- Durable timers, crash recovery and time-skipping tests come from a mature engine.
- Determinism constraints apply to workflow code: no clock reads, randomness, I/O or Pydantic
  models inside workflows; these live in activities and at the interface boundaries.
- Temporal's default workflow ID reuse policy allows a new run after a closed one; action
  workflows must use `REJECT_DUPLICATE` (and conflict policy `FAIL`), and even then protection
  lasts only while the closed run's history is retained. Duplicate runs, resets and
  continue-as-new are made harmless by the run claim in ADR 0005, not by Temporal settings alone.
- Action workflows have no workflow retry policy and no execution or run timeout, and Temporal
  reset is not used on them (ADR 0005 §3).
- Temporal becomes an operational dependency: the local demo runs the Temporal dev server through
  Docker Compose, and integration tests need it.
- Temporal's time-skipping tests cover timers, not all network or process failure modes; those
  are tested separately (process kill, network faults).

## Alternatives considered

- **PostgreSQL state machine plus a job queue.** No new dependency, but durable timers, resumption
  and exactly-one-runner guarantees would have to be built and proven here.
- **Other durable-execution engines.** Viable, but smaller ecosystems or a weaker Python SDK at the
  time of decision; switching later is possible because decisions live in the pure core.
- **Plain task queues (retry-on-failure semantics).** Their default retry behaviour is the opposite
  of what writes need.

## Verification

- A test that every write activity is registered with maximum attempts = 1.
- Crash, worker-kill and replay tests: a crash after the effect and before the response never
  triggers a resend.
- Replay tests over recorded histories in CI.
