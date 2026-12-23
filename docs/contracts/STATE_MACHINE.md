# State machine

Status: draft, revision 3 (2026-12-22, week 6: the context computes its hashes once, §4); revision 2 (2026-12-22, week 6; revision 1 2026-12-08, week 3); two independent review rounds of the draft and one of
the implementation applied, aligned with EVIDENCE_MODEL rev 4. Defines the state of one
action as a single value, the commands that change it, the guard of every command, the reason codes,
sealing, cancellation, operator review, and the observation-only lifecycle event contract.
Implemented by `actraforge.domain.state_machine` (week 3) as pure functions (ADR 0006).

Revision 2 (2026-12-22, week 6): the "resend that can never start" open point is closed. G-W now
includes `OUTCOME_SEMANTICS.md` §5.2 condition 6, so a same-key intent is refused when send-start
guard 7 would refuse it on the same evaluation (new check ST-17). Guard 7 stays as the check on
evidence that arrives between the intent and the send start.

This contract combines rules that are already decided elsewhere:
- lifecycle and run claim (ADR 0005);
- reservation and the pre-dispatch transaction (ADR 0004);
- axes, write permission, resolution and sealing (`OUTCOME_SEMANTICS.md`);
- evidence evaluation (`EVIDENCE_MODEL.md` §7);
- the recovery decision (`RECOVERY_DECISION_TABLE.md`);
- the operation key, window, budget and expiry rules (`ACTION_CONTRACT.md` §8).

Where it decides or refines something, the section says so:
- §5.3 adds a send-start step to the pre-dispatch protocol;
- §6 says how a dispute ends;
- §7 defines the cancellation value;
- §9 states the post-close dispute rule;
- §5.6 states the release kind after an abort-only history.

The review of the first draft found:
- an evaluation passed in by the caller could not be checked to be current;
- confirmed outcomes and conflicts could be overwritten by a recorded evaluation;
- a sent request could later be recorded as aborted;
- attempt ids were not required to be unique.

The second round found:
- an unsent resend left in `INTENT` could block an action in `REVIEW` forever;
- an incomplete evidence snapshot could make an evaluation more conclusive, not less.

The review of the implementation found:
- a send could start on a snapshot that showed a conflict not yet recorded;
- an admitted action whose payload lacked a goal pointer could never be evaluated, and so never
  closed, not even by an operator;
- duplicate pushes were resolved by received time instead of ingestion order, so a later duplicate
  could replace an earlier record and block every evaluation;
- a dispatch intent left the stored verification behind the evaluation, so the next decision
  needed an extra evaluation;
- a cancellation observed between a resend's intent and its send start counted as "not applied"
  for the request sent after it (fixed in EVIDENCE_MODEL C-4).

All of these are fixed here.

## 1. Principles

1. **One state value, one pure function.** The facts PostgreSQL owns about an action (ADR 0005 §1)
   are one value, `ActionState`. A command is applied by `apply(state, command, context)`. It returns
   either the new state and one lifecycle event, or the unchanged state and a reason code. The runtime
   runs `apply` inside the PostgreSQL transaction that persists its result.
2. **Unsafe default denied.** A command is applied only where §4.1 allows it and every guard of §5
   holds. Anything else is refused with a `RefusalCode` and changes nothing.
3. **A write needs a recorded intent and a recorded send start.** The request is sent only after two
   commits:
   - the transaction that recorded the dispatch intent;
   - the transaction that moved the attempt from `INTENT` to `SENDING`.

   From its intent onward an attempt's outcome is `UNKNOWN` until evidence or a recorded abort says
   otherwise (RISKS S-04; ADR 0004 §5). An abort can be recorded only while the attempt is still
   `INTENT`, so a request that may have been sent can never be recorded as not sent (§5.3).
4. **Decisions use an evaluation computed by the machine.** `apply` evaluates the evidence itself,
   with `evaluate` (EVIDENCE_MODEL §7) over the evidence in the context at `context.runtime_time`. It never
   accepts a conclusion from its caller. Dispatch, sealing and operator closure are refused unless
   that evaluation equals what the state records (§5.2). A stale conclusion can therefore never
   authorize a write or close an action.
5. **Forward only.** None of these ever moves back (ADR 0005 §2, ADR 0004 §4,
   OUTCOME_SEMANTICS §5.4, EVIDENCE_MODEL §7.3, §8):
   - lifecycle;
   - reservation;
   - an attempt's send state;
   - an attempt's confirmed outcomes and conflicts;
   - recorded disputes;
   - the sealed resolution.
6. **Events observe; they never decide.** Every applied command produces exactly one event, derived
   from the transition. No function that decides anything takes an event as input (§10).

## 2. `ActionState`

| Field | Type | Meaning |
| --- | --- | --- |
| `tenant_id` | identifier | Owner. Never changes. |
| `action_id` | identifier | Never changes. |
| `definition_hash` | `v1:sha256:…` | `definition_hash` of the action definition at admission (`ACTION_CONTRACT.md` §6). |
| `profile_hash` | `v1:sha256:…` | `profile_hash` of the target profile at admission. |
| `payload_hash` | `v1:sha256:…` | `payload_hash` of the admitted payload. |
| `sequence` | positive integer | Sequence number of the last event (§10). 1 after admission. |
| `evidence_watermark` | non-negative integer | The highest evidence watermark (§4) any applied command has used. Forward only. 0 after admission. |
| `lifecycle` | `Lifecycle` | §3.1. |
| `claim_token` | string or absent | The token of the run that claimed the action (ADR 0005 §3). Set once, never changed. |
| `reservation` | `ReservationState` | §3.2. |
| `attempts` | tuple of `AttemptState` | One per recorded dispatch intent, ordered by attempt number. Append-only. |
| `verification` | `GoalVerification` | The verification of the latest recorded evaluation, or the value set by §5.3. |
| `verification_disputed` | bool | A `DISPUTED` verification was recorded at some point (sticky, EVIDENCE_MODEL §7.3). |
| `cancellation_requested` | bool | A cancellation request was recorded (§7). |
| `rejection` | `RejectionReason` or absent | The reason of a recorded pre-dispatch rejection (OUTCOME_SEMANTICS §4.6). |
| `attestation` | `OperatorAttestation` | `NONE` until an operator closes the action. |
| `sealed` | `ActionResolution` or absent | The sealed resolution (OUTCOME_SEMANTICS §5.4). |
| `post_close_dispute` | bool | §9. Sticky. |

`AttemptState`:

| Field | Type | Meaning |
| --- | --- | --- |
| `record` | `AttemptRecord` | The immutable dispatch intent (EVIDENCE_MODEL §5.1). |
| `send` | `SendState` | `INTENT`, `SENDING` or `ABORTED` (§5.3). |
| `assessment` | `AttemptAssessment` | The current assessment (OUTCOME_SEMANTICS §3). |
| `not_applied_delivery` | `DeliveryStatus` or absent | Set when the attempt is first assessed `CONFIRMED_NOT_APPLIED`, to that assessment's delivery value. Never cleared (EVIDENCE_MODEL §7.1, recorded conclusions). |
| `applied_recorded` | bool | The attempt was assessed `CONFIRMED_APPLIED` at some point. Sticky. |
| `conflict_recorded` | bool | The attempt was assessed with basis `CONFLICTING_EVIDENCE` at some point. Sticky. |

### 2.1 State validity

The domain rejects a state that breaks SM-1 … SM-12 at construction: the constructor raises
`StateMachineError`, which is a programming error, not a refusal. SM-13 needs the action
definition, the target profile and the runtime time, which the state does not hold; it is checked by
`check_state(state, context)` and, for every transition, by guard G-S (§5). A command whose guards
need the axes of the *input* state (G-W, `Seal`, `AcceptAttestation`) refuses with
`RESULT_STATE_INVALID` if those axes are invalid at the context; for a reachable state this never
happens (ST-15).

| Rule | Statement |
| --- | --- |
| SM-1 | `lifecycle = CLOSED` ⇔ `sealed` present. `sealed` is a terminal resolution (OUTCOME_SEMANTICS §5.4). |
| SM-2 | `lifecycle = RUNNING` ⇒ `claim_token` present. `lifecycle` ∈ {`PENDING`, `START_REQUESTED`} ⇒ `claim_token` absent. |
| SM-3 | `lifecycle` ∈ {`PENDING`, `START_REQUESTED`} ⇒ `attempts` empty, `verification` ∈ {`NOT_CHECKED`, `UNVERIFIABLE`}, `rejection` absent, `attestation = NONE`. |
| SM-4 | Attempt numbers are 1, 2, …, n in order. `attempt_id`s are pairwise distinct. Every record has the state's `action_id`. |
| SM-5 | `attempts` non-empty ⇒ `reservation` ≠ `RESERVED`. |
| SM-6 | `sealed` present ⇒ `reservation = RELEASED`. |
| SM-7 | `send = ABORTED` ⇔ the attempt's outcome is `NOT_DISPATCHED`. `send = INTENT` ⇒ assessment `NO_RESPONSE` / `UNKNOWN` / `NO_CONCLUSIVE_EVIDENCE`. Only the attempt with the highest number may be `INTENT`. `lifecycle` ∈ {`REVIEW`, `CLOSED`} ⇒ no attempt is `INTENT`. |
| SM-8 | `not_applied_delivery` present ⇒ it is `REJECTED`, `CANCELLED` or `EXPIRED`. Outcome `CONFIRMED_NOT_APPLIED` ⇒ `not_applied_delivery` present. |
| SM-9 | Each of `not_applied_delivery`, `applied_recorded` and `conflict_recorded` ⇒ the outcome is the recorded one or `UNKNOWN` with basis `CONFLICTING_EVIDENCE`. `conflict_recorded` ⇒ the outcome is `UNKNOWN` with basis `CONFLICTING_EVIDENCE`. Outcome `CONFIRMED_APPLIED` ⇒ `applied_recorded`. Basis `CONFLICTING_EVIDENCE` ⇒ `conflict_recorded`. |
| SM-10 | `verification_disputed` ⇒ `verification` ∈ {`DISPUTED`, `UNVERIFIABLE`}. `verification = DISPUTED` ⇒ `verification_disputed`. |
| SM-11 | `attestation` ≠ `NONE` ⇔ `sealed = CLOSED_BY_OPERATOR`. |
| SM-12 | `post_close_dispute` ⇒ `sealed` present. |
| SM-13 | The axes of §2.2 form a valid `ActionAxes` (OUTCOME_SEMANTICS §6.2, V-10 … V-18). |

### 2.2 Axes of a state

`axes_of(state, context)` builds the `ActionAxes` of OUTCOME_SEMANTICS §5.1:

| Axis | Value |
| --- | --- |
| `action_kind`, `retry_safety` | From the action definition. |
| `goal_verifiable` | `goal_verifiable(definition, profile)` (OUTCOME_SEMANTICS §2.3). |
| `history` | `summarize_write_history` over the attempts' outcomes. |
| `has_unresolved_attempt`, `has_conflicting_attempt` | OUTCOME_SEMANTICS §4.1, over the attempts' assessments. |
| `idempotency_window` | `ACTION_CONTRACT.md` §8.2 at `context.runtime_time`, for the operation of the attempt with the highest number. |
| `budget_remaining` | The number of attempts whose outcome is not `NOT_DISPATCHED` is below the definition's `attempt_budget` (`ACTION_CONTRACT.md` AC-43, AC-44). |
| `attestation` | `state.attestation`. |
| `rejection` | `REJECTED` iff `state.rejection` is present. |
| `cancellation` | §7. |
| `verification` | `state.verification`. |

`recorded_conclusions(state)` gives the sticky inputs of an evaluation (EVIDENCE_MODEL §7.3):
- one `RecordedNotApplied(attempt_id, not_applied_delivery)` per attempt where it is present;
- `conflicting_attempt_ids`: the ids of the attempts with `conflict_recorded`;
- `verification_disputed`.

`evaluation_of(state, context)` is
`evaluate(EvaluationInput(tenant_id, action_id, definition, profile, payload, attempt records,
aborted_attempt_ids, unsent_attempt_ids, evidence, recorded_conclusions(state), runtime_time))`. Its inputs
are:
- the context's definition, profile, payload, evidence and `runtime_time`;
- the ids of the attempts whose `send` is `ABORTED`;
- the ids of the attempts whose `send` is `INTENT` (`unsent_attempt_ids`): the evaluation assesses
  them `NO_RESPONSE` / `UNKNOWN` / `NO_CONCLUSIVE_EVIDENCE` and assigns them no evidence, because
  their request has not been sent (EVIDENCE_MODEL §7.1, row AA-0);
- the state's attempt records and recorded conclusions.

If `evaluate` raises `EvaluationError` (an EVIDENCE_MODEL §7 "Valid input" rule is broken), the
command is refused with `EVALUATION_INPUT_INVALID`. Any other exception is a defect and propagates.
(Arguments of the wrong type raise, in `admit` too, as everywhere in the domain: a programming
error, not a rule.)
`admit` checks every valid-input rule that depends only on the definition, the profile and the
payload (§4), so for a reachable state and a well-formed context this refusal happens only for a
context that breaks a time rule (`intent_at` or `received_at` after `runtime_time`) (ST-16).

## 3. Component states

### 3.1 `Lifecycle` (ADR 0005 §2)

| Member | Meaning |
| --- | --- |
| `PENDING` | Admitted; the outbox has not asked for a start yet. |
| `START_REQUESTED` | The outbox dispatcher asked Temporal to start the workflow. No run holds the claim. |
| `RUNNING` | A run holds the claim. Only this run can record a dispatch intent or a send start. |
| `REVIEW` | Operator review. No run may dispatch, ever. Evaluation, sealing and operator closure continue. |
| `CLOSED` | Sealed. Final. |

Allowed lifecycle moves (every other move is impossible):

| From | To | Command |
| --- | --- | --- |
| `PENDING` | `START_REQUESTED` | `RequestStart` |
| `START_REQUESTED` | `RUNNING` | `Claim` |
| `START_REQUESTED` | `REVIEW` | `MoveToReview` |
| `RUNNING` | `REVIEW` | `MoveToReview` |
| `RUNNING` | `CLOSED` | `Seal`, `AcceptAttestation` |
| `REVIEW` | `CLOSED` | `Seal`, `AcceptAttestation` |

There is no move from `REVIEW` back to `RUNNING`, and a `Claim` in `REVIEW` is refused. A lost or
stuck run is never replaced by another run that could dispatch (ADR 0005 §3, §5). A new write needs
a new action.

### 3.2 `ReservationState` (ADR 0004 §4)

| Member | Leaves by |
| --- | --- |
| `RESERVED` | First `RecordDispatchIntent` → `QUARANTINED`; sealing → `RELEASED` (plain). |
| `QUARANTINED` | Sealing → `RELEASED` (plain, or risk for `CLOSED_BY_OPERATOR`); `RiskRelease` → `RELEASED` (risk). |
| `RELEASED` | — (final). |

An aborted send does not move `QUARANTINED` back to `RESERVED`. A released reservation is never
taken again, and no dispatch intent or send start is recorded after release (§5.3 guard G-R).

`ReleaseKind` is reported on the event of the command that released, or would have released, the
reservation:
- `PLAIN`;
- `RISK`;
- `NONE`: nothing to release, because the reservation was already released.

### 3.3 `SendState` (decision; refines ADR 0004 §5)

| Member | Meaning | Leaves by |
| --- | --- | --- |
| `INTENT` | The dispatch intent is committed; the request has not been sent. | `RecordSendStarted` → `SENDING`; `RecordSendAborted` → `ABORTED` |
| `SENDING` | The send start is committed; the request may have been sent. | — (final) |
| `ABORTED` | The send was aborted before any send started. | — (final) |

The write activity moves the attempt from `INTENT` to `SENDING` in its own transaction and sends only
after that commit.

- **Abort only from `INTENT`.** `INTENT → SENDING` and `INTENT → ABORTED` are conditional updates of
  the same row, so exactly one wins. A request is sent only from `SENDING`, so an attempt recorded
  `ABORTED` was never sent.
- **Commit result unknown.** If the worker cannot tell whether its `SENDING` update committed, it
  does not send.
- **Cutoff passed after `SENDING`.** If the send cutoff (`ACTION_CONTRACT.md` §8.2) passes after
  `SENDING` committed, the worker does not send. The attempt stays `SENDING`, with outcome `UNKNOWN`.

Both cases are conservative. An attempt left in `INTENT` (the worker crashed between the two
transactions) was never sent. It counts as `UNKNOWN` until its abort is recorded, which only the
claiming run can do (§5.3).

## 4. Commands

`apply(state, command, context)` takes a `TransitionContext` that holds:
- the action definition;
- the target profile;
- the admitted payload;
- `evidence`: the evidence snapshot (below);
- `evidence_watermark`: the watermark of that snapshot (below);
- `runtime_time`: one runtime-time reading for this call (EVIDENCE_MODEL §6.1), taken **after** the evidence
  was read, so that every record in the snapshot has `received_at ≤ runtime_time`.
  (The contracts' prose calls this value "now"; in code it is always named `runtime_time`, as in
  `expiry_deadline_passed`, because the domain purity test bans the identifier `now`.)

For `RecordDispatchIntent`, `runtime_time` is the `clock_timestamp()` reading the pre-dispatch transaction
takes after its own checks and after reading the evidence (`ACTION_CONTRACT.md` §8.2). It is used
both for the evaluation and as `intent_at`.

**Evidence snapshot (safety precondition).** Leaving evidence out can make an evaluation *more*
conclusive, not only less. For example:
- leaving out a newer `GOAL_UNDETERMINED` or `GOAL_NOT_HOLDS` read changes the latest reads, which
  can yield `VERIFIED` or `ALREADY_SATISFIED`;
- leaving out one side of a contradiction hides a dispute;
- leaving out a definitive rejection turns an AA-2 conflict into a plain `CONFIRMED_APPLIED`.

The sticky guards of §5.2 protect only conclusions already recorded. The snapshot must therefore be
complete: every evidence record of the action's tenant that was committed before the transaction's
read and whose correlation value is one of the action's attempt ids, operation keys or goal resource
key. Ingestion assigns each record a per-tenant **evidence watermark**, a counter that strictly
increases in commit order (week 7 implements it as a database sequence assigned under the same lock
that makes the record visible). The snapshot's `evidence_watermark` is the highest watermark
committed at the read; the snapshot contains every matching record up to it, **in ingestion order**
(ascending watermark). Newly ingested records come after every earlier one. A dispatch intent adds
correlation values (an attempt id and maybe an operation key), so older records that match them join
the snapshot in their watermark position; they can change only non-sticky values (ST-16).
EVIDENCE_MODEL C-9 uses this order to keep the first-ingested copy of a duplicate push; nothing
else in the evaluation depends on the order.

The state machine cannot see records that are missing, so it checks what it can: **G-V**
`context.evidence_watermark ≥ state.evidence_watermark`, otherwise `EVIDENCE_SNAPSHOT_STALE`. Every
applied command sets `state.evidence_watermark` to the context's. A snapshot older than one already
used is refused. Completeness itself is a precondition on the application, tested by the week 7
integration tests and the week 11 crash tests.

Admission is the separate function `admit(tenant_id, action_id, definition, profile, payload, runtime_time)`.
It returns the initial state and the `ACTION_ADMITTED` event. The initial state has:
- `lifecycle = PENDING`, `reservation = RESERVED`, `sequence = 1`, no attempts, no claim token;
- `verification = UNVERIFIABLE` if the goal is not verifiable, else `NOT_CHECKED`;
- every flag false, `attestation = NONE`, nothing sealed;
- the three hashes of the definition, the profile and the payload.

Inputs of the wrong type or with an invalid canonical representation are refused by the
constructors first (`TypeError`, `CanonicalValueError`; revision 3 note). Otherwise `admit` raises
`StateMachineError` unless every EVIDENCE_MODEL §7 "Valid input" rule that depends
only on the definition, the profile and the payload holds:
- the definition references the profile (`ACTION_CONTRACT.md` AC-5) and `validate_definition`
  reports no violation;
- for a `StateGoal`, every payload pointer of its goal pairs resolves in the payload, and the goal
  resource key can be derived (`ACTION_CONTRACT.md` §7).

An action that passes admission can always be evaluated, so it can always be sealed or closed by an
operator. Without this check an invalid payload would leave the action unclosable, with its
reservation held for ever. Request
keys, intent identity and the reservation conflict check belong to the admission transaction
(ADR 0004 §4, week 7), not to this function.

| Command | Fields | Issued by |
| --- | --- | --- |
| `RequestStart` | — | Outbox dispatcher. |
| `Claim` | `token` | The run's first activity (ADR 0005 §3). |
| `RecordEvaluation` | — | Any transaction that read new evidence, or a decision that needs a current evaluation (§5.2). |
| `RecordDispatchIntent` | `token`, `attempt: AttemptRecord` | The pre-dispatch transaction (ADR 0004 §5). |
| `RecordSendStarted` | `token`, `attempt_id` | The write activity, immediately before sending (§3.3). |
| `RecordSendAborted` | `token`, `attempt_id` | The write activity instead of sending, or the claiming run for an attempt left in `INTENT` (recovery table §5). |
| `RecordRejection` | `token`, `reason: RejectionReason` | The pre-dispatch transaction, when a check of ADR 0004 §5 step 4 fails. |
| `RequestCancellation` | `requested_by: Principal` | Agent or management API, after authorization. |
| `RiskRelease` | `operator: Principal`, `reason: str` | Management API (ADR 0004 §4). |
| `MoveToReview` | `reason: ReviewReason`, `requested_by: Principal` or absent | Run supervision (ADR 0005 §5) or an operator. |
| `Seal` | `token` or absent | The workflow in `RUNNING`; reconciliation or an operator in `REVIEW`. |
| `AcceptAttestation` | `operator: Principal`, `attestation`, `reason: str` | Management API (OUTCOME_SEMANTICS §4.4). |

The application layer does the authorization, delegation, approval and policy checks, using trusted
facts (INV-09, INV-10). It reports their failure to the state machine as `RecordRejection`.

The state machine checks only what it can see:
- tenant;
- principal kind;
- claim;
- lifecycle;
- reservation;
- recorded facts;
- its own evaluation;
- the write permission.

### 4.1 Command availability

The cell values mean:
- **`guarded`:** applied if every guard of §5 holds; otherwise refused or unchanged as §5 says.
- **`unchanged`:** always returns the state unchanged with a `NoChangeCode`. ADR 0005 §2 calls this
  "does nothing except look the state up".
- **`refuse`:** always refused with `LIFECYCLE_NOT_ALLOWED`.

This table is parsed by the contract tests; keep its format.

| Command | `PENDING` | `START_REQUESTED` | `RUNNING` | `REVIEW` | `CLOSED` |
| --- | --- | --- | --- | --- | --- |
| `RequestStart` | `guarded` | `unchanged` | `unchanged` | `unchanged` | `unchanged` |
| `Claim` | `refuse` | `guarded` | `guarded` | `refuse` | `refuse` |
| `RecordEvaluation` | `refuse` | `refuse` | `guarded` | `guarded` | `guarded` |
| `RecordDispatchIntent` | `refuse` | `refuse` | `guarded` | `refuse` | `refuse` |
| `RecordSendStarted` | `refuse` | `refuse` | `guarded` | `refuse` | `refuse` |
| `RecordSendAborted` | `refuse` | `refuse` | `guarded` | `refuse` | `refuse` |
| `RecordRejection` | `refuse` | `refuse` | `guarded` | `refuse` | `refuse` |
| `RequestCancellation` | `guarded` | `guarded` | `guarded` | `guarded` | `refuse` |
| `RiskRelease` | `refuse` | `refuse` | `guarded` | `guarded` | `refuse` |
| `MoveToReview` | `refuse` | `guarded` | `guarded` | `unchanged` | `refuse` |
| `Seal` | `refuse` | `refuse` | `guarded` | `guarded` | `refuse` |
| `AcceptAttestation` | `refuse` | `refuse` | `guarded` | `guarded` | `refuse` |

Evidence that arrives in `PENDING` or `START_REQUESTED` is stored by ingestion. It is evaluated once
a run has claimed the action. An attempt left in `INTENT` when the action moves to `REVIEW` is
aborted by `MoveToReview` (§5.5); until then it counts as `UNKNOWN`.

## 5. Guards and effects

Guards are checked in the order listed; the first that fails decides the result.

Every command first checks **G-D**: the context's definition, profile and payload hash to the state's
`definition_hash`, `profile_hash` and `payload_hash`. Otherwise it is refused with
`DEFINITION_MISMATCH`. Then it checks **G-V** (§4), then the §4.1 availability.
The context computes the three hashes once, when it is constructed, from its own definition, profile
and payload; they are derived values, not inputs, so a caller cannot supply them. G-D compares those
(revision 3: hashing on every command dominated the cost of `RUN_LOOP.md`'s probing). Since the
context is immutable, the result is the same as hashing on every check.

Every command that would be applied checks last **G-S**: the resulting state satisfies §2.1, SM-13
included, at the context. Otherwise it is refused with `RESULT_STATE_INVALID` (for
`RecordEvaluation` this check is E-e and reports `EVALUATION_MISMATCH`). The guards of this section
are meant to make G-S unreachable for every command except `RecordEvaluation`; a G-S refusal for any
other command signals a defect in this contract or its implementation, and the exploration tests of
§11 check that it never happens.

Principals are checked by **G-P**:
- `principal.tenant = state.tenant_id`, otherwise `TENANT_MISMATCH`;
- for operator commands, also `principal.kind = OPERATOR`, otherwise `NOT_AN_OPERATOR`;
- for operator commands, also a `reason` that is not empty and not only whitespace, otherwise
  `REASON_REQUIRED`.

**G-C**: `token = state.claim_token`, otherwise `CLAIM_TOKEN_MISMATCH`.

### 5.1 Start and claim

**`RequestStart`**
- From `PENDING`: `lifecycle → START_REQUESTED`. Event `START_REQUESTED`.
- In `START_REQUESTED`: unchanged, `ALREADY_START_REQUESTED`. The dispatcher may then start the
  workflow again (ADR 0005 §5).
- In any other lifecycle: unchanged, `LOOKUP_ONLY`.

**`Claim(token)`**: the token must be non-empty, otherwise `INVALID_COMMAND`.
- In `START_REQUESTED`: `lifecycle → RUNNING`, `claim_token = token`. Event `RUN_CLAIMED`.
- In `RUNNING` with the same token: unchanged, `CLAIM_ALREADY_HELD`. A retried claim activity keeps
  its claim (ADR 0005 §3).
- In `RUNNING` with another token: refused, `CLAIM_HELD_BY_OTHER_RUN`.

### 5.2 Evaluation

`E = evaluation_of(state, context)` (§2.2). E is **current** for the state iff:
- its attempt ids are the state's, in the same order;
- each attempt's assessment equals the state's;
- its verification equals `state.verification`.

**G-E**: E is current, otherwise `EVALUATION_NOT_CURRENT`. When G-E fails, the caller applies
`RecordEvaluation` in the same database transaction and then retries. This enforces:
- the sealing-time re-check of EVIDENCE_MODEL §7.3;
- the decision-time evaluation of G-3 and X-2 (EVIDENCE_MODEL §7.2, §8).

**`RecordEvaluation`** in `RUNNING`, `REVIEW` or `CLOSED` computes E, then checks these guards in
order:

| Guard | Condition | Refusal |
| --- | --- | --- |
| E-a | E's attempts are exactly the state's attempts (same ids, same order). | `EVALUATION_MISMATCH` |
| E-b | For every attempt, `send = ABORTED` ⇔ E's outcome is `NOT_DISPATCHED`. An attempt in `INTENT` is assessed `NO_RESPONSE` / `UNKNOWN` / `NO_CONCLUSIVE_EVIDENCE` in E (guaranteed by `unsent_attempt_ids`, §2.2). | `EVALUATION_MISMATCH` |
| E-c | Per attempt, outcomes move forward only. An attempt with `applied_recorded` has outcome `CONFIRMED_APPLIED`, or `UNKNOWN` with basis `CONFLICTING_EVIDENCE`. The same holds for an attempt with `not_applied_delivery`, with `CONFIRMED_NOT_APPLIED` in place of `CONFIRMED_APPLIED`. An attempt with `conflict_recorded` has `UNKNOWN` with basis `CONFLICTING_EVIDENCE`. | `STICKY_CONCLUSION_DROPPED` |
| E-d | `verification_disputed` ⇒ E's verification ∈ {`DISPUTED`, `UNVERIFIABLE`}. | `STICKY_CONCLUSION_DROPPED` |
| E-e | The resulting state satisfies §2.1. | `EVALUATION_MISMATCH` |

An honest `evaluate` over append-only evidence always passes E-c and E-d:
- applied evidence and not-applied conclusions persist, and AA-2 comes before AA-3 … AA-6;
- disputes are sticky inputs.

The guards exist so that an incomplete evidence snapshot or a defect is refused instead of
recorded.

If E is already current, the result is unchanged with `EVALUATION_UNCHANGED`. Otherwise:
- attempt assessments and `verification` take E's values;
- the sticky flags `not_applied_delivery`, `applied_recorded` and `conflict_recorded` are set where E
  shows the corresponding value for the first time;
- `verification_disputed` becomes true if E's verification is `DISPUTED`.

In `RUNNING` or `REVIEW` the event is `EVALUATION_RECORDED`. In `CLOSED` it is
`LATE_EVALUATION_RECORDED`, and §9 applies. Nothing else changes: in particular the sealed
resolution, the lifecycle and the reservation do not.

`RecordEvaluation` sends nothing and needs no claim token: any transaction that read evidence for
the action may record it.

### 5.3 Dispatch

**`RecordDispatchIntent(token, attempt)`**, guards in order:

| Guard | Condition | Refusal |
| --- | --- | --- |
| G-C | `token = state.claim_token`. | `CLAIM_TOKEN_MISMATCH` |
| G-R | `reservation` ∈ {`RESERVED`, `QUARANTINED`}. | `RESERVATION_RELEASED` |
| G-X | Not `cancellation_requested`. | `CANCELLATION_REQUESTED` |
| G-J | `rejection` absent. | `REJECTION_RECORDED` |
| G-I | No attempt is in `INTENT`. An unsent attempt must be started or aborted first. | `INTENT_OUTSTANDING` |
| G-E | E is current (§5.2). | `EVALUATION_NOT_CURRENT` |
| G-W | `write_permitted(axes_of(state, context))` (OUTCOME_SEMANTICS §5.2, conditions 1–6). | `WRITE_NOT_PERMITTED` |
| G-A | `attempt.action_id = state.action_id`; `attempt.attempt_id` differs from every existing attempt's; `attempt.attempt_number` = number of existing attempts + 1; `attempt.intent_at = context.runtime_time`. | `ATTEMPT_MISMATCH` |
| G-T | `context.runtime_time` ≥ the `intent_at` of every existing attempt. (The evaluation's valid-input rule `intent_at ≤ now` already refuses such a context at G-E, with `EVALUATION_INPUT_INVALID`; G-T stays as a second check.) | `CLOCK_REGRESSION` |
| G-K | Operation key rule, below. | `OPERATION_KEY_REUSED` (new operation, key reused), `ATTEMPT_MISMATCH` (new operation, wrong `expires_at`) or `RETRY_MUST_REUSE_OPERATION` (resend) |

G-K follows the recovery decision `decide_after_attempt` over the state's history, retry safety and
window (the first condition of G-W):
- **`DISPATCH` or `NEW_ATTEMPT`:** `attempt.operation_key` differs from the key of every existing
  attempt, aborted ones included. `attempt.expires_at = runtime_time + command_expiry_ms` if the definition
  has `command_expiry_ms`, otherwise absent (`ACTION_CONTRACT.md` AC-46).
- **`RETRY_SAME_OPERATION_KEY`:** `attempt.operation_key`, `target_request_hash` and `expires_at`
  equal those of the existing attempt with the highest number.

Effect:
- the attempt is appended with `send = INTENT` and assessment `NO_RESPONSE` / `UNKNOWN` /
  `NO_CONCLUSIVE_EVIDENCE`, because a recorded intent counts as possibly sent (ADR 0004 §5);
- its sticky flags are false;
- `reservation → QUARANTINED`;
- `verification` takes the value of E′ = `evaluation_of(resulting state, context)`. A new intent
  moves the reference point (EVIDENCE_MODEL §6.2) and makes the history dispatched, so for example
  `NOT_SATISFIED`, or `NOT_CHECKED` with goal evidence present, becomes `INCONCLUSIVE` (G-7).

The other attempts' assessments do not change: the new attempt is unsent, so no evidence and no
delivery signal moves to it (AA-0, C-5), and E was current. For this command G-S also checks that E′
is current for the resulting state (§5.2); a mismatch is refused with `RESULT_STATE_INVALID` and
signals a defect (ST-15). The resulting state is therefore current, and the send start that follows
needs no extra evaluation unless new evidence arrived.

Event `DISPATCH_INTENT_RECORDED`, with the attempt number, the decision kind and its recovery reason
code. Nothing is sent yet.

**`RecordSendStarted(token, attempt_id)`**, guards in order:
1. G-C.
2. G-R.
3. The attempt exists and its `send` is `INTENT`, otherwise `SEND_STATE_CONFLICT`.
4. G-X and G-J: a cancellation or rejection recorded after the intent but before the send start
   prevents the send (`CANCELLATION_REQUESTED`, `REJECTION_RECORDED`). The worker then records the
   abort, and the attempt becomes `NOT_DISPATCHED`.
5. G-T: `context.runtime_time ≥` the attempt's `intent_at`, otherwise `CLOCK_REGRESSION`.
6. G-E: E is current (§5.2), otherwise `EVALUATION_NOT_CURRENT`. Evidence that arrived between the
   intent and the send start is evaluated before the send: the caller records the evaluation in the
   same transaction and retries.
7. Nothing learned since the intent makes the send unsafe or pointless, otherwise
   `WRITE_NOT_PERMITTED`:
   - not `verification_disputed`, and no attempt with `conflict_recorded` (§6: a disputed action
     writes nothing);
   - no attempt has outcome `CONFIRMED_APPLIED` (a write already applied; INV-05);
   - no earlier attempt of the same operation has outcome `CONFIRMED_NOT_APPLIED` (the target has
     already settled that operation; a resend is pointless);
   - `verification` is not `VERIFIED` or `ALREADY_SATISFIED` (the goal already holds).

   Because of guard 6 these are checks on E, not only on what was recorded earlier. The worker then
   records the abort, and the action is sealed from the evidence. Every item here is also a G-W
   stop (OUTCOME_SEMANTICS §5.2 conditions 1, 3, 4 and 6), so guard 7 refuses only when the
   evidence changed after the intent. The next intent is then evaluated on the new evidence: it is
   refused by G-W, or it is permitted and passes guard 7 (ST-17).
8. The send cutoff has not passed: `context.runtime_time ≤ intent_at + max_dispatch_latency_ms −
   max_transit_ms` (`ACTION_CONTRACT.md` §8.2). For an attempt that is not the first of its
   operation, the idempotency window computed at `context.runtime_time` is also still `OPEN`
   (RECOVERY_DECISION_TABLE §5: the window is re-checked immediately before sending). Otherwise
   `SEND_CUTOFF_PASSED`; the worker then records the abort instead.

Effect: `send → SENDING`. Event `SEND_STARTED`. The request may be sent once this commits, and only
if the worker can still start it before the cutoff by its own reading; otherwise it does not send,
and the attempt stays `SENDING` with outcome `UNKNOWN`. A cancellation or rejection recorded after
the send start does not undo it: ADR 0004 §6 counts it as after a possible dispatch. One recorded
between the intent and the send start wins over the send (guard 4), because the send-start update
and the cancellation are conditional updates of the same action row.

**`RecordSendAborted(token, attempt_id)`**, guards in order:
1. G-C.
2. The attempt exists and its `send` is `INTENT`, otherwise `SEND_STATE_CONFLICT`.

Effect:
- `send → ABORTED`;
- assessment `NOT_SENT` / `NOT_DISPATCHED` / `DISPATCH_GUARD`;
- if the history becomes `NO_WRITE_DISPATCHED`, a verification of `INCONCLUSIVE`, `VERIFIED` or
  `NOT_SATISFIED` becomes `NOT_CHECKED` (OUTCOME_SEMANTICS V-11);
- the reservation stays `QUARANTINED`.

Event `SEND_ABORTED`. If the abort cannot be recorded, the attempt stays `UNKNOWN` (recovery
table §5).

**`RecordRejection(token, reason)`**, guards in order: G-C, G-X, G-J. Effect: `rejection = reason`.
Event `REJECTION_RECORDED`, with the reason. A rejection is final for writing
(OUTCOME_SEMANTICS §4.6).

### 5.4 Cancellation and release

**`RequestCancellation(requested_by)`**, guards in order:
1. G-P, checking the tenant only. Any principal kind the application layer authorized may cancel.
2. `rejection` absent, otherwise `REJECTION_RECORDED` (OUTCOME_SEMANTICS V-16).

If `cancellation_requested` is already true, the result is unchanged with
`CANCELLATION_ALREADY_REQUESTED`. Otherwise `cancellation_requested = true`, and the event is
`CANCELLATION_REQUESTED`, reporting the cancellation value of §7 at that moment.

**`RiskRelease(operator, reason)`**, guards in order:
1. G-P (operator).
2. `reservation = QUARANTINED`, otherwise `RESERVATION_NOT_QUARANTINED`.

Effect: `reservation → RELEASED`. Event `RESERVATION_RISK_RELEASED`.
- The outcome, the attempts and the resolution are unchanged (INV-16).
- No dispatch intent or send start can be recorded afterwards (G-R).
- Reconciliation continues.

The operator principal and the reason go to the audit log in the same transaction (INV-19).

### 5.5 Review

**`MoveToReview(reason, requested_by)`**, guards in order:
1. The reason fits the lifecycle and the principal, otherwise `REVIEW_REASON_NOT_ALLOWED`:
   - `RUN_LOST`: only from `RUNNING`, a `RUNNING` record without an open run (ADR 0005 §5), with
     `requested_by` absent;
   - `START_FAILED`: only from `START_REQUESTED`, when the start keeps failing, with `requested_by`
     absent;
   - `OPERATOR_REQUESTED`: from either, with `requested_by` present.
2. For `OPERATOR_REQUESTED`, G-P on `requested_by` as an operator command, without the reason text
   check; `reason` is the enum.

Effect:
- `lifecycle → REVIEW`;
- every attempt in `INTENT` moves to `ABORTED`, with the effect of `RecordSendAborted` (§5.3),
  including the verification adjustment. This is safe: a send needs `SENDING`, `SENDING` needs
  `RUNNING`, and both are conditional updates of the same rows, so an attempt still in `INTENT` when
  the action leaves `RUNNING` can never be sent. Without this, an unsent attempt would stay `UNKNOWN`
  for ever, and the action could never be resolved.

Event `MOVED_TO_REVIEW`, with the reason and the numbers of the attempts it aborted. The claim token is
kept. It no longer allows a dispatch or a send start, because both need `RUNNING`. An operator
request is recorded in the audit log in the same transaction (INV-19).

### 5.6 Sealing and operator closure

**`Seal(token)`**, guards in order:
1. In `RUNNING`, G-C. In `REVIEW` the token is ignored, because sealing sends nothing.
2. G-I (SM-7: a closed action has no attempt in `INTENT`).
3. G-E.
4. The resolution `derive_resolution(axes_of(state, context))` is terminal, otherwise
   `RESOLUTION_NOT_TERMINAL`.

Effect:
- `sealed` = that resolution;
- `lifecycle → CLOSED`;
- `reservation → RELEASED`, with `ReleaseKind` `PLAIN`, or `NONE` if it was already released.

Event `ACTION_SEALED`, with the resolution and the release kind.

OUTCOME_SEMANTICS §5.4 makes every terminal resolution reached without an attestation a plain
release. That includes `CANCELLED`, `REJECTED` and `ALREADY_SATISFIED` reached from `QUARANTINED`
after an abort-only history, where the dispatch guard (§3.3) proves nothing was sent. This refines
ADR 0004 §4, whose plain release names "trusted evidence": a recorded abort is the dispatch guard's
proof, which OUTCOME_SEMANTICS A-1 treats as equivalent for "not sent".

Because attestation is `NONE` before sealing, `Seal` never yields `CLOSED_BY_OPERATOR`. `DISPUTED`,
`IN_DOUBT` and `OPEN` are not terminal, so a disputed or unresolved action is never sealed by the
machine (§6, INV-18).

**`AcceptAttestation(operator, attestation, reason)`**, guards in order:
1. G-P (operator).
2. `attestation` ≠ `NONE`, otherwise `INVALID_COMMAND`.
3. G-I. In `RUNNING` an attempt may still be in `INTENT`; the operator first moves the action to
   `REVIEW`, which aborts it (§5.5).
4. G-E.
5. The resolution derived with attestation `NONE` is not terminal, otherwise `RESOLUTION_TERMINAL`
   (OUTCOME_SEMANTICS §4.4).

Effect:
- `attestation` is set;
- `sealed = CLOSED_BY_OPERATOR`;
- `lifecycle → CLOSED`;
- `reservation → RELEASED`, with `ReleaseKind` `RISK` from `QUARANTINED`, `PLAIN` from `RESERVED`,
  or `NONE` if already released (OUTCOME_SEMANTICS §5.4).

Event `ATTESTATION_ACCEPTED`, with the attestation and the release kind.
- Attempts, verification and attribution are unchanged (INV-02).
- The operator principal and the reason go to the audit log in the same transaction (INV-19). They
  are not part of the state.

## 6. How a dispute ends (decision)

OUTCOME_SEMANTICS §9 and EVIDENCE_MODEL §7.3, §8 leave open how an unsealed `DISPUTED` action
returns to `OPEN` or `IN_DOUBT`. **In v0.1 it does not.** A recorded dispute is never cleared:
- an attempt conflict (X-1) persists because `conflict_recorded` is sticky (E-c);
- a verification dispute (X-2) persists because `verification_disputed` is sticky (E-d).

The only way out is `AcceptAttestation`, which closes the action as `CLOSED_BY_OPERATOR`. Neither the
machine nor an operator may pick a side:
- clearing a dispute means choosing which trusted record was wrong, which the machine must not do
  (INV-03);
- an operator statement must not do it either: attestation never changes verification or outcomes
  (OUTCOME_SEMANTICS §4.4).

While disputed, the action writes nothing (`write_permitted` is false). Its resource stays
quarantined until the operator closes the action or risk-releases the reservation.

Week 13 may add a rule for disputes caused by a source later shown to be broken. It will be a new
revision, not a relaxation.

## 7. Cancellation (decision; RISKS S-08)

The state stores only `cancellation_requested`. The `Cancellation` axis is derived:

| `cancellation_requested` | history | `Cancellation` |
| --- | --- | --- |
| false | * | `NONE` |
| true | `NO_WRITE_DISPATCHED` | `BEFORE_DISPATCH` |
| true | any other | `AFTER_POSSIBLE_DISPATCH` |

This is exactly OUTCOME_SEMANTICS V-17. A stored value would be wrong in one case: a send aborted
after the cancellation was recorded. Nothing was sent, so the truthful value is `BEFORE_DISPATCH`.

Consequences:
- **Recorded before any dispatch intent:** it prevents every write (G-X), and the action seals as
  `CANCELLED` (R3).
- **Recorded after a dispatch intent:** it stops further intents, and an attempt still in `INTENT`
  is never started (§5.3 guard 4); the worker aborts it. A send already started stays started. It
  does not end the action while an attempt is unresolved: the resolution stays `IN_DOUBT`,
  reconciliation continues and the reservation stays quarantined (INV-18, ADR 0004 §6).
- **Every attempt confirmed not applied:** the action seals as `NOT_APPLIED` (R14).
- **What it means to the agent:** the `CANCELLATION_REQUESTED` event, and every agent-facing report
  of a cancellation after a possible dispatch, carry `AFTER_POSSIBLE_DISPATCH`. This means "an effect
  may have happened; reconciliation continues", never "no effect". `AGENT_RESPONSE.md` (week 15)
  reports it that way.
- **What it never changes:** an attempt outcome, the verification or a sealed resolution.

## 8. Reason codes

Every result of `apply` carries exactly one code:
- an applied command: the event type;
- an unchanged result: a `NoChangeCode`;
- a refusal: a `RefusalCode`.

Codes are stable identifiers. New codes may be added; existing ones are never renamed or reused with
another meaning.

`RefusalCode`:

| Code | Guard |
| --- | --- |
| `DEFINITION_MISMATCH` | G-D |
| `LIFECYCLE_NOT_ALLOWED` | §4.1 `refuse` |
| `INVALID_COMMAND` | `Claim` (empty token), `AcceptAttestation` (`NONE`) |
| `TENANT_MISMATCH` | G-P |
| `NOT_AN_OPERATOR` | G-P |
| `REASON_REQUIRED` | G-P |
| `CLAIM_HELD_BY_OTHER_RUN` | `Claim` |
| `CLAIM_TOKEN_MISMATCH` | G-C |
| `EVIDENCE_SNAPSHOT_STALE` | G-V |
| `RESERVATION_RELEASED` | G-R |
| `RESERVATION_NOT_QUARANTINED` | `RiskRelease` |
| `CANCELLATION_REQUESTED` | G-X |
| `REJECTION_RECORDED` | G-J, `RequestCancellation` |
| `EVALUATION_INPUT_INVALID` | §2.2 (`evaluate` raised) |
| `EVALUATION_NOT_CURRENT` | G-E |
| `EVALUATION_MISMATCH` | E-a, E-b, E-e |
| `STICKY_CONCLUSION_DROPPED` | E-c, E-d |
| `WRITE_NOT_PERMITTED` | G-W, `RecordSendStarted` |
| `ATTEMPT_MISMATCH` | G-A, G-K |
| `CLOCK_REGRESSION` | G-T, `RecordSendStarted` |
| `INTENT_OUTSTANDING` | G-I |
| `OPERATION_KEY_REUSED` | G-K |
| `RETRY_MUST_REUSE_OPERATION` | G-K |
| `SEND_STATE_CONFLICT` | `RecordSendStarted`, `RecordSendAborted` |
| `SEND_CUTOFF_PASSED` | `RecordSendStarted` |
| `REVIEW_REASON_NOT_ALLOWED` | `MoveToReview` |
| `RESOLUTION_NOT_TERMINAL` | `Seal` |
| `RESOLUTION_TERMINAL` | `AcceptAttestation` |
| `RESULT_STATE_INVALID` | G-S |

`NoChangeCode`:
- `LOOKUP_ONLY`;
- `ALREADY_START_REQUESTED`;
- `CLAIM_ALREADY_HELD`;
- `EVALUATION_UNCHANGED`;
- `CANCELLATION_ALREADY_REQUESTED`;
- `ALREADY_IN_REVIEW`.

`RejectionReason` (OUTCOME_SEMANTICS §4.6):
- `AUTHORIZATION_DENIED`;
- `DELEGATION_INVALID`;
- `POLICY_DENIED`;
- `APPROVAL_DENIED`;
- `APPROVAL_EXPIRED`.

`ReviewReason` (§5.5) and `ReleaseKind` (§3.2) are reason codes too. The recovery decision keeps its
own `ReasonCode` (RECOVERY_DECISION_TABLE §6), which is reported on `DISPATCH_INTENT_RECORDED`.

## 9. After sealing (decision)

A sealed action keeps receiving evaluations (`LATE_EVALUATION_RECORDED`, INV-D4). Its sealed
resolution, lifecycle and reservation never change, and no write is ever recorded.

The late evaluation sets `post_close_dispute`, which is sticky, iff at least one of these holds:

1. An attempt's basis becomes `CONFLICTING_EVIDENCE` and was not before.
2. The verification becomes `DISPUTED` and was not before.
3. The sealed resolution is not `CLOSED_BY_OPERATOR`, and the resolution derived from the new axes is
   terminal and differs from the sealed one.
4. The sealed resolution is `CLOSED_BY_OPERATOR` and the verification becomes a value that
   contradicts the attestation:
   - `NOT_SATISFIED` against `ATTESTED_GOAL_HOLDS`;
   - `VERIFIED` or `ALREADY_SATISFIED` against `ATTESTED_GOAL_NOT_MET`.

   In both cases the verification was not that value before.

This narrows OUTCOME_SEMANTICS §5.4, which says "the resolution derived from the new state would
differ". Two cases change:
- a `VERIFIED` action whose reads merely went stale derives `IN_DOUBT`, which is not a dispute;
- an operator-closed action would always derive `CLOSED_BY_OPERATOR` (R1), so §5.4 alone could
  never flag it.

The flag raises an operator alert (week 18); it changes nothing else.

## 10. Lifecycle events

Lifecycle events let integrations observe an action. They are **not hooks**: no event, event type or
consumer can influence any of these (roadmap §2, ADR 0005 §6):
- admission;
- dispatch;
- verification;
- retry;
- release;
- resolution.

### 10.1 Event types

There is one event type per transition. Every applied command produces exactly one event, of the type
listed. Unchanged and refused results produce none. This table is parsed by the contract tests; keep
its format.

| Event type | Transition |
| --- | --- |
| `ACTION_ADMITTED` | `admit` |
| `START_REQUESTED` | `RequestStart` applied |
| `RUN_CLAIMED` | `Claim` applied |
| `EVALUATION_RECORDED` | `RecordEvaluation` applied in `RUNNING` or `REVIEW` |
| `LATE_EVALUATION_RECORDED` | `RecordEvaluation` applied in `CLOSED` |
| `DISPATCH_INTENT_RECORDED` | `RecordDispatchIntent` applied |
| `SEND_STARTED` | `RecordSendStarted` applied |
| `SEND_ABORTED` | `RecordSendAborted` applied |
| `REJECTION_RECORDED` | `RecordRejection` applied |
| `CANCELLATION_REQUESTED` | `RequestCancellation` applied |
| `RESERVATION_RISK_RELEASED` | `RiskRelease` applied |
| `MOVED_TO_REVIEW` | `MoveToReview` applied |
| `ACTION_SEALED` | `Seal` applied |
| `ATTESTATION_ACCEPTED` | `AcceptAttestation` applied |

### 10.2 Event record

| Field | Value |
| --- | --- |
| `event_id` | `canonical_text([tenant_id, action_id, sequence])` (`ACTION_CONTRACT.md` §6, the canonical JSON text of a three-element array). Unambiguous, because JSON strings are escaped, and deterministic: the same transition always has the same id. |
| `tenant_id`, `action_id` | From the state. |
| `sequence` | `state.sequence` after the transition: 1 for `ACTION_ADMITTED`, then +1 per applied command, without gaps. |
| `event_type` | §10.1. |
| `occurred_at` | `context.runtime_time`. |
| `lifecycle`, `reservation` | After the transition. |
| `resolution` | `derive_resolution(axes_of(new state, context))` if not sealed, else the sealed resolution. |
| `detail` | See the list below. |

`detail` is set only for these event types:

| Event type | `detail` |
| --- | --- |
| `DISPATCH_INTENT_RECORDED` | attempt number, decision kind, recovery reason code |
| `SEND_STARTED` | attempt number |
| `SEND_ABORTED` | attempt number |
| `REJECTION_RECORDED` | `RejectionReason` |
| `CANCELLATION_REQUESTED` | `Cancellation` value |
| `MOVED_TO_REVIEW` | `ReviewReason`, numbers of the attempts aborted |
| `ACTION_SEALED` | `ReleaseKind` |
| `ATTESTATION_ACCEPTED` | `OperatorAttestation`, `ReleaseKind` |
| `LATE_EVALUATION_RECORDED` | `post_close_dispute` after |

Events carry identifiers, enum values, numbers and times only. They never carry (INV-13):
- the payload;
- evidence content;
- the claim token;
- a principal;
- reason text;
- credentials.

The audit log holds the principal and the reason. The event is a pure function of the state before,
the state after, the command and the context. It never contains the command's principal, token or
reason text.

### 10.3 Delivery and ordering

- `apply` produces the events in the same transaction that persists the state. The projection and the
  outbox store them from there (ADR 0005 §6). Workflow code never emits them.
- Delivery is at least once; consumers de-duplicate by `event_id`.
- Order is defined per action by `sequence`. There is no order across actions. A consumer that sees a
  gap waits or reads the projection, which shows gaps as stale (ADR 0005 §6).
- OpenTelemetry spans and metrics may mirror events. They are diagnostics only, and losing them
  affects no guarantee.

### 10.4 Events are never inputs

No domain function that computes any of these has a parameter of the event type:
- a decision;
- a guard;
- an evaluation;
- axes;
- a resolution;
- a state transition.

None reads `sequence` to decide anything; `sequence` is only incremented. Authorization, reservation,
release and dispatch code paths cannot accept an event or a projection type (INV-17). Tests check this
structurally (§11).

## 11. Tests

Required for the implementation (week 3):

- **Parsed tables.** The §4.1 availability table and the §10.1 event table are parsed from this
  document. The tests check that:
  - every `refuse` cell yields `LIFECYCLE_NOT_ALLOWED` for every state in that lifecycle;
  - every `unchanged` cell yields the state unchanged;
  - the set of event types equals the set of applied transitions.
- **State validity.** Each SM rule rejects a minimal violating state.
- **Guards.** Each guard and each refusal code has a minimal case that reaches it, checked by the
  returned code.
- **Bounded exhaustive exploration.** Start from `admit` and apply, breadth-first up to a fixed depth,
  every command of a finite alphabet. The alphabet is a fixed set of tokens, attempts, principals,
  evidence snapshots (each snapshot is a growing, append-only sequence of evidence records) and times,
  small enough to finish in seconds. At every reachable state check:
  - ST-1 lifecycle moves only along §3.1; `CLOSED` and `sealed` never change once set;
  - ST-2 reservation moves only along §3.2; no dispatch intent or send start after `RELEASED`;
  - ST-3 a dispatch intent is recorded only in `RUNNING`, with the claim token, without
    cancellation or rejection, with E current and `write_permitted` true;
  - ST-4 the claim token is set at most once and never changes;
  - ST-5 existing attempt records never change; `send` moves only along §3.3; an attempt that was
    ever `SENDING` is never `NOT_DISPATCHED`;
  - ST-6 `not_applied_delivery`, `applied_recorded`, `conflict_recorded` and `verification_disputed`
    are never cleared; a `CONFIRMED_APPLIED` or `CONFIRMED_NOT_APPLIED` outcome only ever moves to
    `UNKNOWN` with basis `CONFLICTING_EVIDENCE`;
  - ST-7 every applied command yields exactly one event; `sequence` increases by one; the event type
    matches §10.1; recomputing the event from (before, after, command, context) gives the same
    event. Unchanged and refused results leave the state identical and yield no event;
  - ST-8 a state whose derived resolution is `DISPUTED` is never sealed by `Seal`;
  - ST-9 with `cancellation_requested` and an unresolved attempt, the action is never sealed by
    `Seal`;
  - ST-10 after sealing only these change: attempt assessments, verification, the sticky flags and
    `post_close_dispute`;
  - ST-11 every reachable state satisfies §2.1;
  - ST-12 no reachable state has two attempts that both started sending while the first one's outcome
    was `UNKNOWN`, except a `RETRY_SAME_OPERATION_KEY` resend of the same operation (INV-05). At
    every applied `RecordSendStarted`, `evaluation_of(state before, context)` shows no attempt with
    basis `CONFLICTING_EVIDENCE`, no `CONFIRMED_APPLIED` attempt, no `CONFIRMED_NOT_APPLIED` attempt
    of the same operation, and a verification that is not
    `DISPUTED`, `VERIFIED` or `ALREADY_SATISFIED`; the check is made on E, not on the stored state;
  - ST-13 no reachable state in `REVIEW` or `CLOSED` has an attempt in `INTENT`, and from every
    reachable non-closed state some sequence of `RequestStart`, `Claim`, `MoveToReview`,
    `RecordSendAborted`, `RecordEvaluation`, `Seal` and `AcceptAttestation` reaches `CLOSED` (no
    deadlock; it never needs a dispatch intent or a send start);
  - ST-14 `evidence_watermark` never decreases;
  - ST-15 G-S (`RESULT_STATE_INVALID`) is never returned, and E-e never refuses an evaluation
    computed over the alphabet's append-only snapshots. In particular, right after every applied
    `RecordDispatchIntent`, E is current for the resulting state;
  - ST-16 for every reachable state and every append-only snapshot of the alphabet whose times are
    not after `runtime_time`, `evaluation_of` does not raise, and `RecordEvaluation` is not refused
    with `STICKY_CONCLUSION_DROPPED` or `EVALUATION_MISMATCH`. The snapshots include duplicate
    pushes (same source and `source_event_id`, different content, later `received_at` or earlier
    `received_at` than the first copy). So the operator exit of ST-13 never depends on luck;
  - ST-17 no loop of refused sends: for every reachable state and context in which
    `RecordDispatchIntent` is applied, `RecordSendStarted` for that attempt under the same context
    is applied (no guard refuses it; guard 8 cannot, because `admit` enforces AC-63). So guard 7
    refuses only after evidence that arrived between the intent and the send start. After such an abort, an intent under the same evidence is either
    refused by G-W or passes guard 7; for example, when the new evidence settles the unknown
    attempt, the history becomes `ALL_CONFIRMED_NOT_APPLIED` and a `NEW_ATTEMPT` with a new
    operation key is permitted and can start;
- **Property tests** (Hypothesis). Random command sequences over random append-only evidence keep
  ST-1 … ST-17. The same sequence applied twice gives equal states and events (determinism).
- **Coverage of the generated runs.** Both the exploration and the property tests cover `STATE` and
  `EFFECT` actions and all three retry-safety values, and reach: applied `SEND_STARTED`,
  `RESERVATION_RISK_RELEASED` and every other event type; resends of the same operation and new
  operations, up to an exhausted attempt budget; sealed `VERIFIED`, `APPLIED_GOAL_NOT_MET`,
  `APPLIED_UNVERIFIED`, `ALREADY_SATISFIED`, `NOT_APPLIED`, `CANCELLED`, `REJECTED` and
  `CLOSED_BY_OPERATOR`; verification `VERIFIED`, `NOT_SATISFIED`, `ALREADY_SATISFIED` and `DISPUTED`;
  every `post_close_dispute` rule of §9; contrary evidence arriving between an intent and its send
  start; a same-key resend definitively rejected while an earlier attempt of the operation is
  `UNKNOWN`, after which an intent is refused by G-W; a same-key resend whose send start guard 7
  refused and which was aborted, after which the next intent is refused by G-W (the aborted attempt
  is the highest-numbered one); a same-key resend of a new operation, applied with
  `RETRY_SAME_OPERATION_KEY` although an earlier operation is `CONFIRMED_NOT_APPLIED`. The tests count these and fail if one is never reached.
- **Structural test.** No public function in `actraforge.domain` other than the event constructor has
  a parameter annotated with the event type (§10.4).
- **Sealing** (OUTCOME_SEMANTICS §8). A sealed resolution never changes under any later sequence of
  evaluations. Contradicting later evidence sets `post_close_dispute` only.

## 12. Relation to other contracts

| Contract | Relation |
| --- | --- |
| ADR 0004 | §3.2 and §5.3 implement the reservation states, the pre-dispatch transaction and cancellation ordering. They implement steps 1, 2, 3, 5 and 6 directly; step 4 reaches the machine as `RecordRejection`. §3.3 adds the send-start step, so a send needs two commits. §5.6 states the plain release after an abort-only history. |
| ADR 0005 | §3.1 and §5.1 implement lifecycle and claim; §5.5 implements review on a lost run. |
| `OUTCOME_SEMANTICS.md` | §2.2 builds its axes. `write_permitted`, `derive_resolution` and sealing are used unchanged. §6 answers its §9 open point. §9 narrows its §5.4 post-close rule. |
| `EVIDENCE_MODEL.md` | `apply` runs its §7 evaluation itself and records the result. §6 answers its §7.3 and §8 open point. |
| `RECOVERY_DECISION_TABLE.md` | G-K uses `decide_after_attempt` to check the operation key of an intent. §3.3 is how its §5 "aborted send is recorded durably before anything is sent" is made checkable. |
| `ACTION_CONTRACT.md` | Its §8 key, window, budget and expiry rules feed G-K and §2.2. §4 fixes which clock reading is `intent_at`. |
| `INVARIANTS.md` | Refines INV-03, INV-04, INV-05, INV-07, INV-15, INV-16, INV-17, INV-18, INV-19 and INV-D4. |

## 13. Open points

- **Resend that can never start** (closed in revision 2). An operation is sent twice: the first
  outcome stays `UNKNOWN`, the second is rejected definitively. Recovery row 5 permitted another
  same-key intent, but guard 7 refused it every time, so a caller looped and added an aborted
  attempt each time, each moving the reference point and the C-4 arrival bound later. Decision:
  `write_permitted` itself stops the resend (OUTCOME_SEMANTICS §5.2 condition 6), so G-W refuses the
  intent and the action reconciles. The action stays `IN_DOUBT` until the unknown attempt is settled;
  how long it may stay is the reconciliation liveness point below.

- **Timing aborts can repeat** (not covered by ST-17). If the worker keeps taking longer than
  `max_dispatch_latency_ms − max_transit_ms` between an intent and its send start, intent →
  `SEND_CUTOFF_PASSED` → abort can repeat. For a same-key resend the closing window bounds it; for
  `DISPATCH` and `NEW_ATTEMPT` (a new key each time) nothing does, because an aborted attempt uses no
  budget, and each abort moves the reference point (EVIDENCE_MODEL §6.2) and the C-4 arrival bound later. A bound (for example a
  limit on aborted attempts, or escalation to `REVIEW`) is decided with the runtime dispatch
  (roadmap weeks 9 and 11).

- **Liveness:** reconciliation deadlines, backoff and automatic escalation to `REVIEW` when
  reconciliation never concludes: weeks 12 and 18.
- **Approvals:** approval states and their binding (INV-10) reach the machine only as
  `RecordRejection` in v0.1. An approval wait state, if needed, is added in week 9 as a new command.
- **Broken sources:** a rule for clearing disputes caused by a source later shown to be broken:
  week 13 (§6).
- **Evidence about an aborted attempt:** trusted evidence correlated to an attempt recorded
  `ABORTED` means a broken dispatch guard or target. Today AA-1 keeps the attempt `NOT_DISPATCHED`,
  and evidence on its key cannot reach other attempts, because a new operation never reuses a key
  (G-K). Week 11 crash-injection tests check the protocol. Week 13 decides whether such evidence
  raises review.
- **Agent-facing reporting:** these states and one `recommended_next_step`: `AGENT_RESPONSE.md`,
  week 15.
- **Operator exit without an evaluation.** Every way to close an action needs a current evaluation
  (G-E). ST-16 shows that this holds for a valid evidence store. A store that breaks the snapshot
  precondition (records lost or reordered) would leave an action open, with its reservation held:
  safe, but stuck. Whether an operator may then close and release without an evaluation is decided
  with reconciliation escalation in weeks 13 and 18.
