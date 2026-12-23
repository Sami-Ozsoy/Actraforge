# Run loop: the next step of a running action

Status: draft, revision 4 (2026-12-22, week 6: coverage minimums must hold under every Hypothesis profile, reached by directed inputs; rule 3.4 codes listed). Revision 3 (the same day, after the independent review: rule 3.3 includes `RESERVATION_RELEASED`, rule 8 needs an unreleased reservation, §6 refused-abort row, §6.2, coverage minimums); revision 2 the same day (rule 3.3 includes `WRITE_NOT_PERMITTED`, §6.1 lab checks); revision 1 the same day. Moves the orchestration loop of the lab driver
(`SIMULATED_TARGET.md` §8) into the pure domain, so that the lab driver and the Temporal workflow
(weeks 6–9) run the same decision code. Builds on `STATE_MACHINE.md`, `OUTCOME_SEMANTICS.md` §5.2
and `RECOVERY_DECISION_TABLE.md`.

## 1. Why

Until revision 1 the lab driver decided, in its own loop, when to seal, when to send, which operation
key to use, when to abort a send, when to reconcile and when to wait. None of those rules were in the
domain. The runtime would have had to write the same loop again, and the lab would have tested a
loop the runtime does not run. This contract puts every such rule in one pure function. The driver
and the workflow only carry out the step it returns and report back.

## 2. Principles

1. **Pure.** `next_step` and `record_step` live in `actraforge.domain`, use the standard library only
   and do no I/O. Given the same inputs they return the same value.
2. **Advice, re-checked.** A step names a command or an effect. The command is applied later, in its
   own transaction, with a fresh context; its guards decide. If it is refused, the orchestrator records
   the refusal with `record_step` and asks again. A step never bypasses a guard.
3. **No new safety rules.** Every rule here only chooses among commands the state machine already
   guards. Removing this module cannot make anything unsafe, only stuck.
4. **Small memory outside the state.** What the state machine does not record (whether a send is
   pending in this run, whether a reconciliation is due, how many waits were used) is kept in
   `RunProgress`, a small value owned by the orchestrator: a local variable in the lab, workflow state
   in Temporal (deterministic, carried through continue-as-new).
5. **Same behaviour as revision 3 of the lab driver.** With the lab policy the loop below issues the
   same commands, in the same order, at the same lab times as the driver loop of
   `SIMULATED_TARGET.md` §8 (revision 3). Every published lab row keeps its result.

## 3. Interface

```text
next_step(state, context, progress, policy) -> Step
record_step(progress, step, applied, attempt_id=None) -> RunProgress
dispatch_plan(state, axes) -> DispatchPlan
```

- `state`, `context`: as for `apply` (`STATE_MACHINE.md` §4). `context.runtime_time` is the time the
  orchestrator would use for the command.
- `next_step` raises `NextStepError` if `state.lifecycle` is `PENDING` or `START_REQUESTED`. The start
  protocol (ADR 0005 §3: `RequestStart`, `Claim`) is not part of the loop.

### 3.1 `RunPolicy`

| Field | Meaning | Lab value |
| --- | --- | --- |
| `poll_interval_ms` | Length of one wait, ≥ 0. | 1000 |
| `max_waits` | Waits allowed in this run, ≥ 0, or `None` for no bound. | 5 |
| `resend_before_reconcile` | After a send whose attempt is `UNKNOWN`, send again before reconciling if the write is still permitted. Exists to exercise the resend path. | `False` (scenario option) |

Invalid values raise `ValueError` at construction.

### 3.2 `RunProgress`

| Field | Initial | Meaning |
| --- | --- | --- |
| `observed` | `False` | At least one reconciliation has completed in this run. |
| `reconcile_due` | `True` | The next step reconciles unless §4 rule 5 skips it. |
| `after_send` | `False` | The last effect was a send. |
| `pending_send` | `None` | Attempt id whose dispatch intent this run recorded and has not yet tried to send. |
| `send_paused` | `False` | No dispatch until the next wait (§4 rule 8). |
| `waits_used` | `0` | Waits taken in this run. |

### 3.3 `Step`

Exactly one of:

| Step | Fields | The orchestrator does |
| --- | --- | --- |
| `FinishedStep` | `resolution` | Nothing more: the action is `CLOSED`. |
| `StopStep` | `reason: StopReason` | Stops the loop with the action unsealed (§6). |
| `EvaluateStep` | — | `RecordEvaluation`. |
| `ReconcileStep` | `wait_ms` | For every operation key of the action's attempts, in attempt order without repeats: query operation status if the profile has `OPERATION_STATUS_QUERY`, then effect events if it has `EFFECT_EVENTS`; ingest. Wait `wait_ms`. For a `STATE` action, read the goal resource and ingest. Then `RecordEvaluation`. |
| `SealStep` | — | `Seal(claim token)`. |
| `DispatchStep` | `plan: DispatchPlan` | Builds the attempt record (§5) and applies `RecordDispatchIntent`. |
| `StartSendStep` | `attempt_id` | Applies `RecordSendStarted`. Only if it is applied: sends the request once, ingests the write result, then `RecordEvaluation`. |
| `AbortSendStep` | `attempt_id` | `RecordSendAborted`. |
| `WaitStep` | `wait_ms` | Waits `wait_ms` (lab: advances the manual clock; runtime: a durable timer). |

`StopReason`: `WAITS_EXHAUSTED` (rule 10), `IN_REVIEW` (rule 2).

## 4. `next_step`

The rules are tried in order; the first that matches gives the step. "Would apply" means that
`apply(state, command, context)` returns an event; `next_step` may call `apply` for this and discards
its result. `axes` is `axes_of(state, context)`.

1. `state.lifecycle` is `CLOSED` → `FinishedStep(state.sealed)`.
2. `state.lifecycle` is `REVIEW` → `StopStep(IN_REVIEW)`.
3. The latest attempt has send state `INTENT` (`a` is its id):
   1. `RecordEvaluation` would apply → `EvaluateStep`.
   2. `progress.pending_send` = `a` and `RecordSendStarted(token, a)` would apply → `StartSendStep(a)`.
   3. `progress.pending_send` = `a` and `RecordSendStarted` is refused with `RESERVATION_RELEASED`,
      `CANCELLATION_REQUESTED`, `REJECTION_RECORDED`, `WRITE_NOT_PERMITTED` or `SEND_CUTOFF_PASSED` →
      `AbortSendStep(a)`. These are the send-start refusals of `STATE_MACHINE.md` §5.3 (guards 2, 4, 7
      and 8) after which nothing may be sent and the intent must be closed. `RecordSendAborted` has no
      reservation guard, so the abort applies after an operator's `RiskRelease` (§5.4: no send start
      after release). `WRITE_NOT_PERMITTED` means evidence that arrived after the intent made the send
      unsafe or pointless (revision 2; revision 1 raised here). `RESERVATION_RELEASED` was added in
      revision 3; revision 2 raised on it, so a run would have failed on every call after a risk
      release. The domain exports these five codes as `SEND_ABORT_REFUSALS`.
   4. `progress.pending_send` = `a` and any other refusal → raise `NextStepError`. In `RUNNING` with
      the token from the state these are `DEFINITION_MISMATCH`, `EVIDENCE_SNAPSHOT_STALE`,
      `RESULT_STATE_INVALID`, `EVALUATION_NOT_CURRENT` when the evaluation itself is refused (all
      caller or code defects) and `CLOCK_REGRESSION`, which is transient (it lasts until
      `runtime_time ≥ intent_at`; the runtime's handling is decided in week 9, §9).
   5. `progress.pending_send` ≠ `a`: the intent was left by an earlier step of this run whose send
      result is not known, or by a crash → `AbortSendStep(a)`. `STATE_MACHINE.md` §3.3: an attempt
      left in `INTENT` was never sent, and only the claiming run aborts it; sending from it is never
      allowed.
4. `progress.reconcile_due` and rule 5 does not skip → `ReconcileStep(wait_ms)`, with `wait_ms` = 0
   if not `progress.observed`, else `definition.settle_ms`.
5. Rule 4 is skipped when all hold: `progress.after_send`; `policy.resend_before_reconcile`; the
   latest attempt's outcome is `UNKNOWN`; `write_permitted(axes)`.
6. `RecordEvaluation` would apply → `EvaluateStep`.
7. `Seal(token)` would apply → `SealStep`.
8. Not `progress.send_paused`, `state.reservation` is not `RELEASED` (G-R; `write_permitted` does not
   look at the reservation, revision 3) and `write_permitted(axes)` → `DispatchStep(dispatch_plan(state, axes))`.
9. `policy.max_waits` is `None` or `progress.waits_used < policy.max_waits` →
   `WaitStep(policy.poll_interval_ms)`.
10. Otherwise → `StopStep(WAITS_EXHAUSTED)`.

`token` is `state.claim_token`. Rules 3.1 and 6 make sure a command that needs a current evaluation
(G-E) is preceded by one; this replaces the driver's "record the evaluation and try once more".

## 5. `dispatch_plan`

Requires `write_permitted(axes)`, otherwise raises `NextStepError`. `decide_after_attempt` on the
axes' history, retry safety and window gives the decision kind:

| Decision | Plan |
| --- | --- |
| `DISPATCH`, `NEW_ATTEMPT` | A new operation key, chosen by the orchestrator (AC-40; the lab uses its counter). `expires_at` = `operation_expires_at(intent_at, definition.command_expiry_ms)` if the definition has an expiry, else none, with `intent_at` = the runtime time of the intent. |
| `RETRY_SAME_OPERATION_KEY` | The latest attempt's operation key and `expires_at`. |
| any other | raise `NextStepError` (`write_permitted` and the recovery table disagree). |

`DispatchPlan` holds the decision kind, and for a resend the key and `expires_at`. The orchestrator
renders the request, computes `target_request_hash` and builds the `AttemptRecord` (attempt number =
attempts + 1). The domain never generates identifiers.

## 6. `record_step`

| Step | `applied` | New progress |
| --- | --- | --- |
| `ReconcileStep` | — | `observed` true, `reconcile_due` false, `after_send` false. |
| `DispatchStep` | true (with `attempt_id`) | `pending_send` = `attempt_id`, `reconcile_due` false, `after_send` false. |
| `DispatchStep` | false | `send_paused` true, `reconcile_due` true. |
| `StartSendStep` | true | `pending_send` none, `send_paused` false, `reconcile_due` true, `after_send` true. |
| `StartSendStep` | false | unchanged (the next call gives rule 3.3, 3.4 or 3.1). |
| `AbortSendStep` | true | `pending_send` none, `send_paused` true, `reconcile_due` true. |
| `AbortSendStep` | false | `pending_send` none. Expected only with `SEND_STATE_CONFLICT` (the attempt already left `INTENT`, so rule 3 no longer matches it). Any other refusal leaves the attempt in `INTENT` and rule 3.5 returns the abort again: the lab raises (§6.1); the runtime's retry and back-off for this case is decided in week 9 (§9). |
| `WaitStep` | — | `waits_used` + 1, `send_paused` false, `reconcile_due` true. |
| `EvaluateStep`, `SealStep`, `FinishedStep`, `StopStep` | — | unchanged. |

If the send of an applied `StartSendStep` fails before its result is known, the orchestrator still
records it as applied: the attempt is `SENDING` and its outcome comes from evidence.

When the orchestrator cannot tell whether a command committed (`STATE_MACHINE.md` §3.3, "Commit
result unknown"), it does not send and records the step conservatively:
- `DispatchStep`: `applied = false`. If the intent did commit, the attempt is in `INTENT` with
  `pending_send` none, and rule 3.5 aborts it.
- `StartSendStep`: `applied = true`. The attempt is then either `SENDING` (its outcome comes from
  reconciliation) or still `INTENT` with `pending_send` none, which rule 3.5 aborts.

**Why the pause (rule 8).** After a refused intent or an aborted send start, an immediate new dispatch
can repeat the same refusal without time passing. The pause makes the next dispatch wait for one
`WaitStep`, which bounds the loop by `max_waits`. With `max_waits = None` intent → `SEND_CUTOFF_PASSED`
→ abort can still repeat once per wait; that bound is the open point of `STATE_MACHINE.md` §13
("Timing aborts can repeat").

**`StopStep(WAITS_EXHAUSTED)`.** The lab stops and reports the action unsealed. ADR 0005 §4 does not
let the workflow close an unresolved action, so the runtime uses `max_waits = None` and continue-as-new
for long reconciliation; what the runtime does after a long time without progress (`MoveToReview`
with a new review reason, or a growing interval) is decided in week 9 (§9).

### 6.1 Lab checks (revision 2)

The lab driver is stricter than the runtime, because its clock does not move and it ingests nothing
between a step and its command. These are checks that raise, not decision rules:
- The command of a step is applied with the same context as the step. If it is refused although
  `next_step` returned it, the driver raises, except for the one evaluation refresh after
  `EVALUATION_NOT_CURRENT` that `SIMULATED_TARGET.md` §8 keeps, and for `SEND_CUTOFF_PASSED` on a
  `StartSendStep` when the lab clock moved during the command (a test that simulates a slow worker);
  the driver then records the step as not applied and asks `next_step` again, which gives rule 3.3.
- Before carrying out `AbortSendStep(a)` with `progress.pending_send` = `a`, the driver checks the
  refusal of `RecordSendStarted` and raises on `WRITE_NOT_PERMITTED`: nothing was ingested since the
  intent, so that refusal would mean ST-17 is broken (`SIMULATED_TARGET.md` §8, revision 3).

### 6.2 The step methods of `ActionRun` (revision 3)

The stateful harness (`SIMULATED_FAULTS.md` §10) calls `ActionRun.dispatch`, `reconcile` and `seal`
directly, in orders the loop would not choose, to explore interleavings. These methods are exploration
tools of the lab, not a second loop: `dispatch` takes its key choice from `dispatch_plan`, and its
abort codes from `SEND_ABORT_REFUSALS` minus `WRITE_NOT_PERMITTED` (the lab check of §6.1). They must
not add a decision rule that the domain does not have.

## 7. Properties

- **P-1 (step is applicable).** If `next_step` returns `EvaluateStep`, `SealStep`, `StartSendStep` or
  `AbortSendStep`, the command applied with the same state and context returns an event.
- **P-2 (dispatch is permitted).** `DispatchStep` only when `write_permitted(axes)` holds, the reservation
  is not `RELEASED`, no attempt is
  in `INTENT`, the evaluation is current and `Seal` would not apply; a resend plan carries the latest
  attempt's key and `expires_at`.
- **P-3 (no send without this run's intent).** `StartSendStep(a)` only when `progress.pending_send` = `a`
  and `a` is the latest attempt, in `INTENT`.
- **P-4 (closed and review).** `FinishedStep` iff `CLOSED`; `StopStep(IN_REVIEW)` iff `REVIEW`.
- **P-5 (bounded with a bound).** With `max_waits = n` and a target that answers, the loop of the lab
  driver ends (finished or stopped) within a finite number of steps; the lab test sets a hard cap of
  10,000 steps per action and fails if it is reached.
- **P-6 (driver equivalence).** With the lab policy, the new driver yields the same `DriverResult`
  (state, resolution, attribution, events, evidence) as the revision 3 driver loop for every published
  lab row and for every seeded plan of `SIMULATED_FAULTS.md` §7 (seeds 0–199).

## 8. Tests

- A unit test for each rule of §4 and each row of §5 and §6, with hand-built states.
- Hypothesis properties P-1 … P-4 over the state generator of the state machine properties, with
  random progress values.
- Coverage minimums for the properties, counted under the `ci` profile and asserted like the other
  property suites: each `DispatchPlan` kind (`DISPATCH`, `NEW_ATTEMPT`, `RETRY_SAME_OPERATION_KEY`);
  rule 3.2, 3.3 (with at least `WRITE_NOT_PERMITTED`, `SEND_CUTOFF_PASSED` and `RESERVATION_RELEASED`),
  3.5; rule 5 skips; rule 8 refused by the pause and by a released reservation; `WAITS_EXHAUSTED`.
  Revision 4: every minimum is reached by directed inputs (explicit examples or constructed histories
  built through `apply`), not only by chance, and holds under every Hypothesis profile, not only `ci`.
  Each `NextStepError` branch of the module has a unit test, and so does each lab check of §6.1 and
  §6.2 (including `ActionRun.dispatch` meeting `WRITE_NOT_PERMITTED` at the send start).
- P-6: shown once in the implementing task, by running the old loop (a scratch copy, not committed)
  against the new one; reported with counts. Afterwards the existing lab tests (published rows,
  seeded plans, stateful harness) are the regression guard; none of them may change.
- P-5: the cap in the driver.
- The domain purity test covers the new module.

## 9. Open points

- **Runtime policy for a long reconciliation** (week 9): review reason or growing interval; continue-as-
  new boundary.
- **`CLOCK_REGRESSION` at a pending send start** (rule 3.4): transient; retry after a wait in the
  runtime (week 9).
- **A refused abort** (§6, `AbortSendStep` row): retry and back-off in the runtime (week 9).
- **Where the runtime calls `next_step`** (week 6 part 2): inside the activity that reads the state and
  the evidence snapshot in one transaction, so that the workflow history holds only the step, not the
  evidence. Determinism then rests on the activity result, not on re-running the function.
