# Outcome semantics

Status: draft, revision 4 (2026-12-22, week 6). Defines every axis that describes what is known
about an action, which combinations are invalid, how the write permission and the overall action
resolution are derived, and when a resolution is sealed. Implemented in `actraforge.domain`
(planned). Evidence rules (trust, time, correlation) are in [`EVIDENCE_MODEL.md`](EVIDENCE_MODEL.md);
the decision after a write attempt is in [`RECOVERY_DECISION_TABLE.md`](RECOVERY_DECISION_TABLE.md);
declared fields are in [`ACTION_CONTRACT.md`](ACTION_CONTRACT.md).

Revision 2 (2026-12-07) applies an independent review of revision 1: write permission is a derived
predicate that also stops on disputes, verified goals and operator closure; a refusal after a
non-applied attempt can be recorded; attribution requires a verified goal; terminal resolutions are
sealed; attempt conflicts resolve to `DISPUTED`; the derivation table is machine-parseable.

Revision 3 (2026-12-08) applies a verification review: a recorded pre-dispatch rejection no longer
forbids a later `CONFIRMED_APPLIED` history (an earlier unknown attempt can turn out applied after
the rejection), which changes the valid count to 21,168; effect-absent evidence follows
`EVIDENCE_MODEL.md` revision 3; the reservation release for an operator closing before any dispatch
is stated.

Revision 4 (2026-12-22, week 6) closes the "resend that can never start" gap (`STATE_MACHINE.md`
§13, found by the week 4 lab): a new flag `latest_operation_settled` (§4.1) and a sixth condition of
`write_permitted` (§5.2) stop a same-key resend of an operation the target has already settled. The
input domain doubles and the valid count becomes 41,328 (V-22). The derivation table (§5.3) is
unchanged.

The axes are kept apart on purpose. Mixing them is how "ACK means success", "the goal holds, so we
did it" and "timeout means it failed" enter a system.

## 1. Overview

| Axis | Level | Set by | Section |
| --- | --- | --- | --- |
| `ActionKind` | action definition | action author | §2.1 |
| `RetrySafety` | action definition | action author | §2.2 |
| `TargetCapability` (set) | target profile | adapter author | §2.3 |
| `DeliveryStatus` | attempt | evidence evaluation | §3.1 |
| `AttemptOutcome` | attempt | dispatch guard or trusted evidence | §3.2 |
| `AssessmentBasis` | attempt | evidence evaluation | §3.3 |
| `WriteHistoryOutcome` | action, derived | `summarize_write_history` | §4.1 |
| `GoalVerification` | action | evidence evaluation | §4.2 |
| `Attribution` | action, derived | §4.3 rules | §4.3 |
| `OperatorAttestation` | action | operator, management API | §4.4 |
| `Cancellation` | action | runtime, on request | §4.5 |
| `PreDispatchRejection` | action | pre-dispatch transaction | §4.6 |
| write permission | action, derived | §5.2 | §5.2 |
| `ActionResolution` | action, derived, then sealed | §5.3, §5.4 | §5 |

Declared values (§2) are **assumptions**: the runtime relies on them, and tests and probes look for
counterexamples. They are never treated as proven properties of a target.

Operators have no `AssessmentBasis`. Nothing an operator records changes an attempt outcome,
delivery status, goal verification or attribution. Where ADR 0005 and INV-19 speak of an operator
"verdict" or of an operator "resolving the outcome", they mean an attestation in the sense of §4.4.

## 2. Declared axes

### 2.1 `ActionKind`

| Member | Meaning |
| --- | --- |
| `STATE` | The goal is a target state (for example "config value X = 5"). It can hold before Actraforge acts. |
| `EFFECT` | The goal is a one-off effect caused by this action (for example "device rebooted"). An earlier or foreign occurrence of the same kind of effect does not satisfy it. |

### 2.2 `RetrySafety`

Defined in `RECOVERY_DECISION_TABLE.md` §4 and implemented: `IDEMPOTENT_WITH_KEY`,
`RECONCILE_FIRST`, `NEVER_RETRY`.

### 2.3 `TargetCapability`

A target profile declares a **set** of capabilities. Each is an assumption about the target.

| Member | The target… |
| --- | --- |
| `OPERATION_KEY_DEDUP` | deduplicates writes by an operation key within a declared window. |
| `OPERATION_STATUS_QUERY` | can report, for an operation key, whether that operation applied. |
| `DEFINITIVE_REJECTION` | returns rejections of a documented kind that it guarantees not to retain or apply later. |
| `TARGET_CANCELLATION` | can confirm cancellation of an operation so that it cannot apply later. |
| `COMMAND_EXPIRY` | enforces a command expiry deadline by its own clock. |
| `STATE_READ` | can be read for current state by a trusted channel. |
| `EFFECT_EVENTS` | emits trusted events correlated with the operation that caused them. |
| `FENCING_ENFORCED` | rejects writes carrying a stale fencing number. |

**Goal verifiability** (used in §6): a goal is verifiable iff the profile has `STATE_READ` for a
`STATE` action, or, for an `EFFECT` action, `EFFECT_EVENTS` or `OPERATION_STATUS_QUERY` with
`status_applied_means_effect`. Each such capability has an authoritative source
(`ACTION_CONTRACT.md` AC-56), and `EFFECT_EVENTS` and `OPERATION_STATUS_QUERY` require
`operation_key_echo` (AC-55), without which their evidence could not be correlated.

## 3. Attempt axes

An attempt is one dispatch of a write request for an action. Each attempt has one
`DeliveryStatus`, one `AttemptOutcome` and one `AssessmentBasis` at any time. Assessments are
append-only (INV-03); "current" means the latest assessment. The mapping from evidence to these
values is `EVIDENCE_MODEL.md` §7.1.

### 3.1 `DeliveryStatus`

The latest known position of the request on its way to taking effect. **Delivery is not outcome**
(INV-D1): delivery may lag behind the outcome (an attempt confirmed applied by a status query can
still show `ACKNOWLEDGED`).

| Member | Meaning |
| --- | --- |
| `NOT_SENT` | The dispatch guard proves the request was never sent. |
| `NO_RESPONSE` | Possibly sent; no usable response: timeout, lost response, connection reset, 5xx, 429, "in progress" conflicts, or a crash after the dispatch intent was recorded. |
| `ACKNOWLEDGED` | The target accepted the request. Says nothing about whether it applied. |
| `QUEUED` | The target holds the command for later delivery (for example an offline device). |
| `DELIVERED` | The command reached the executor (for example the device picked it up). |
| `REJECTED` | The target refused the request. |
| `CANCELLED` | The target reports the operation cancelled. |
| `EXPIRED` | The target reports the command expired. |

### 3.2 `AttemptOutcome`

Defined in `RECOVERY_DECISION_TABLE.md` §1 and implemented: `NOT_DISPATCHED`,
`CONFIRMED_APPLIED`, `CONFIRMED_NOT_APPLIED`, `UNKNOWN`.

`CONFIRMED_APPLIED` requires trusted evidence **linked to that attempt**: a target response of a
class the action definition declares as "applied" (`EVIDENCE_MODEL.md` E-1; an "accepted" response
such as HTTP 202 is not enough), an operation status query by its operation key, or a correlated
effect event. Observing that the goal holds is goal verification (§4.2), not confirmation of an
attempt.

### 3.3 `AssessmentBasis`

| Member | Meaning |
| --- | --- |
| `DISPATCH_GUARD` | The durable dispatch guard proves the request was not sent. |
| `TRUSTED_EVIDENCE` | Trusted, correlated evidence as defined in `EVIDENCE_MODEL.md`. |
| `NO_CONCLUSIVE_EVIDENCE` | Nothing sufficient is known. |
| `CONFLICTING_EVIDENCE` | Trusted evidence about this attempt contradicts itself (`EVIDENCE_MODEL.md` X-1). |

### 3.4 Valid attempt combinations

| Rule | Statement |
| --- | --- |
| A-1 | `NOT_DISPATCHED` ⇔ `DeliveryStatus = NOT_SENT` ⇔ `AssessmentBasis = DISPATCH_GUARD`. |
| A-2 | `CONFIRMED_NOT_APPLIED` ⇒ basis `TRUSTED_EVIDENCE` and delivery ∈ {`REJECTED`, `CANCELLED`, `EXPIRED`}, and the evidence is of a kind listed in `RECOVERY_DECISION_TABLE.md` §3. A rejection, cancellation or expiry that does not meet §3 leaves the outcome `UNKNOWN`. |
| A-3 | `CONFIRMED_APPLIED` ⇒ basis `TRUSTED_EVIDENCE` and delivery ∉ {`NOT_SENT`, `REJECTED`, `CANCELLED`}. |
| A-4 | `UNKNOWN` ⇒ basis ∈ {`NO_CONCLUSIVE_EVIDENCE`, `CONFLICTING_EVIDENCE`} and delivery ≠ `NOT_SENT`. |
| A-5 | Evidence that would produce a combination forbidden by A-2 or A-3 (for example "applied" for a rejected request) produces outcome `UNKNOWN` with basis `CONFLICTING_EVIDENCE`. It never picks one side. |

## 4. Action axes

### 4.1 `WriteHistoryOutcome` and attempt flags

`WriteHistoryOutcome` is derived from all attempts by `summarize_write_history`
(`RECOVERY_DECISION_TABLE.md` §2): `NO_WRITE_DISPATCHED`, `CONFIRMED_APPLIED`,
`ALL_CONFIRMED_NOT_APPLIED`, `UNKNOWN`.

Because `CONFIRMED_APPLIED` takes precedence, the summary can hide a second attempt that is still
`UNKNOWN`. The derivation therefore also uses two flags computed over the current assessments of
all attempts:

- **`has_unresolved_attempt`**: some attempt's outcome is `UNKNOWN`. Such an attempt may still be
  pending at the target and may apply later (INV-D2).
- **`has_conflicting_attempt`**: some attempt's basis is `CONFLICTING_EVIDENCE`. It implies
  `has_unresolved_attempt` (A-4, A-5).
- **`latest_operation_settled`**: some attempt whose operation key equals the key of the attempt
  with the highest number has outcome `CONFIRMED_NOT_APPLIED`. The target has then settled that
  operation, so a resend of it with the identical request is pointless. It says nothing about an
  earlier attempt of the operation that is still `UNKNOWN`: a definitive rejection of a resend does
  not show that the first request never applies.

### 4.2 `GoalVerification`

What trusted evidence says about the **goal**, independent of which attempt caused it. The rules
that produce each value are `EVIDENCE_MODEL.md` §7.2. "After the reference point" means observed
after the latest dispatch and after the earliest evidence that confirmed each applied operation,
plus the settle delay (`EVIDENCE_MODEL.md` §6.2, revision 5).

| Member | Meaning |
| --- | --- |
| `NOT_CHECKED` | No qualifying observation yet. A read before the first dispatch that shows the goal does not hold is recorded as evidence and leaves this value. |
| `ALREADY_SATISFIED` | `STATE` only: trusted, fresh evidence observed before the first dispatch that the goal held. No write was needed. It is not proof that Actraforge did anything (INV-02). |
| `VERIFIED` | `STATE`: trusted, fresh evidence observed after the reference point that the goal holds. `EFFECT`: an effect event of the declared effect type, or an operation status that the profile declares to mean the effect completed, confirms that an operation of this action caused the effect (`EVIDENCE_MODEL.md` C-8). A target response alone confirms the attempt, not the effect. |
| `NOT_SATISFIED` | `STATE` only: trusted, fresh evidence observed after the reference point that the goal does not hold. |
| `INCONCLUSIVE` | A write was dispatched and trusted goal evidence exists, but none qualifies: stale, undetermined, before the reference point, or from before the first dispatch. |
| `DISPUTED` | Trusted goal evidence contradicts itself (`EVIDENCE_MODEL.md` X-2), or, for `EFFECT`, an attempt conflict (X-1). Once recorded it is kept (`EVIDENCE_MODEL.md` §7.3). |
| `UNVERIFIABLE` | The goal is not verifiable (§2.3). |

For `VERIFIED`, `NOT_SATISFIED` and `ALREADY_SATISFIED`, "evidence" means all of the latest reads in
the sense of `EVIDENCE_MODEL.md` §7.2, never one read picked among several.

### 4.3 `Attribution`

Whether the verified goal or effect was caused by this action. Derived, stored as its own field.

| Member | Meaning | Holds exactly when |
| --- | --- | --- |
| `ATTRIBUTED` | An attempt of this action applied, and the goal was verified after that application (`STATE`) or the effect was linked to that attempt (`EFFECT`). | Verification `VERIFIED` and history `CONFIRMED_APPLIED`. |
| `NOT_OURS` | The goal holds, and provably not because of this action. | Verification `ALREADY_SATISFIED`, or `VERIFIED` with history `ALL_CONFIRMED_NOT_APPLIED`. |
| `UNATTRIBUTED` | The goal holds; whether this action caused it is unknown. | Verification `VERIFIED` with history `UNKNOWN`. |
| `NOT_APPLICABLE` | No verified goal to attribute. An applied attempt without a verified goal is reported by the resolution (`APPLIED_GOAL_NOT_MET`, `APPLIED_UNVERIFIED`, `IN_DOUBT`), not by attribution. | Otherwise. |

`UNATTRIBUTED` is the explicit "goal satisfied, attribution unknown" of INV-A3. For a `STATE`
action, `ATTRIBUTED` means "our attempt applied and the goal held afterwards"; a foreign writer
setting the same value after our write cannot be told apart, which is a stated limit (T-45).

### 4.4 `OperatorAttestation`

Operator statements, recorded with principal, time and reason (INV-19). They **never** change
attempt outcomes, delivery, verification or attribution (INV-02); they can only close the action.

| Member | Meaning |
| --- | --- |
| `NONE` | No operator statement. |
| `ATTESTED_GOAL_HOLDS` | The operator states the goal holds. |
| `ATTESTED_GOAL_NOT_MET` | The operator states the goal does not hold. |
| `RISK_ACCEPTED` | The operator closes the action without a statement about the goal, accepting the risk of an unknown outcome. |

An attestation is accepted only while the action is not sealed and its resolution derived with
attestation `NONE` is non-terminal (`OPEN`, `IN_DOUBT` or `DISPUTED`). Accepting it seals the action
as `CLOSED_BY_OPERATOR` (§5.4). An operator cannot overwrite a machine conclusion, and cannot ask for
a retry: a new write needs a new action.

### 4.5 `Cancellation`

| Member | Meaning |
| --- | --- |
| `NONE` | Not cancelled. |
| `BEFORE_DISPATCH` | Cancelled before any write was dispatched. No write will be sent. |
| `AFTER_POSSIBLE_DISPATCH` | Cancellation was requested after a write may have been sent. No further write is sent; attempt outcomes are unchanged and reconciliation continues (INV-18). |

### 4.6 `PreDispatchRejection`

| Member | Meaning |
| --- | --- |
| `NONE` | Not rejected. |
| `REJECTED` | A pre-dispatch check refused the next write: authorization, delegation, policy or approval denied, approval expired. Recorded before the first dispatch or before a later attempt (ADR 0004 §5). The specific reason is a reason code. |

A rejection is final for writing: it is never withdrawn, and a new write needs a new action. It can
be recorded while an earlier attempt is still unknown; if that attempt later turns out applied, the
history becomes `CONFIRMED_APPLIED` with the rejection still recorded. The rejection then changes
nothing, because `write_permitted` is already false and the resolution follows R4–R12.

## 5. Write permission and `ActionResolution`

### 5.1 Inputs

| Input | Values |
| --- | --- |
| `action_kind` | `ActionKind` |
| `retry_safety` | `RetrySafety` |
| `idempotency_window` | `IdempotencyWindow` (`RECOVERY_DECISION_TABLE.md` §4) |
| `goal_verifiable` | bool (§2.3) |
| `attestation` | `OperatorAttestation` |
| `rejection` | `PreDispatchRejection` |
| `cancellation` | `Cancellation` |
| `verification` | `GoalVerification` |
| `history` | `WriteHistoryOutcome` |
| `has_unresolved_attempt` | bool (§4.1) |
| `has_conflicting_attempt` | bool (§4.1) |
| `latest_operation_settled` | bool (§4.1) |
| `budget_remaining` | bool: the number of dispatched attempts is below the action definition's attempt budget (`ACTION_CONTRACT.md` §8) |

### 5.2 Write permission

`write_permitted` is true iff **all** hold:

1. `decide_after_attempt(history, retry_safety, idempotency_window).permits_write`;
2. `attestation = NONE`, `rejection = NONE`, `cancellation = NONE`;
3. `verification` ∉ {`DISPUTED`, `VERIFIED`, `ALREADY_SATISFIED`};
4. not `has_conflicting_attempt`;
5. `budget_remaining`;
6. if the decision of condition 1 is `RETRY_SAME_OPERATION_KEY`: not `latest_operation_settled`.

Condition 6 (revision 4) closes a loop. With one attempt `UNKNOWN` and a resend of the same operation
definitively rejected, the history is `UNKNOWN`, so recovery row 5 permits a same-key resend, but the
send-start guard (`STATE_MACHINE.md` §5.3 guard 7) refuses it every time, and each refused intent was
recorded and aborted. Now the write is not permitted, and the action reconciles like recovery rows
6–8 until the unknown attempt is settled. `NEW_ATTEMPT` is not affected: a new operation uses a new
key, and history `ALL_CONFIRMED_NOT_APPLIED` already shows that every earlier operation never applies.
The recovery table stays a function of the history alone; condition 6 is a write stop like
conditions 2–5.

The pre-dispatch transaction (ADR 0004 §5) evaluates `write_permitted` over PostgreSQL state as its
recovery step (step 5, which ADR 0004 names by `decide_after_attempt`, condition 1 here), in
addition to its claim, reservation, cancellation and authorization checks. A write is sent only if it is true. Consequences: a disputed goal or attempt stops writing
until resolved; a goal that holds (verified or already satisfied) stops writing; an exhausted budget
stops writing; a recorded rejection or cancellation stops writing.

### 5.3 Derivation

The resolution of an action that is not sealed. Rows are evaluated top to bottom; the first match
wins. `*` = any value; comma-separated values are alternatives; the "Write permitted" column is the
value of §5.2. This table is parsed by the contract tests; keep its format.

| # | Attestation | Rejection | Cancellation | Verification | History | Unresolved | Conflicting | Write permitted | Resolution |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| R1 | `ATTESTED_GOAL_HOLDS`, `ATTESTED_GOAL_NOT_MET`, `RISK_ACCEPTED` | * | * | * | * | * | * | * | `CLOSED_BY_OPERATOR` |
| R2 | * | `REJECTED` | * | * | `NO_WRITE_DISPATCHED` | * | * | * | `REJECTED` |
| R3 | * | * | `BEFORE_DISPATCH` | * | `NO_WRITE_DISPATCHED` | * | * | * | `CANCELLED` |
| R4 | * | * | * | `DISPUTED` | * | * | * | * | `DISPUTED` |
| R5 | * | * | * | * | * | * | `true` | * | `DISPUTED` |
| R6 | * | * | * | `ALREADY_SATISFIED` | * | * | * | * | `ALREADY_SATISFIED` |
| R7 | * | * | * | * | * | `true` | * | * | `IN_DOUBT` |
| R8 | * | * | * | `VERIFIED` | * | * | * | * | `VERIFIED` |
| R9 | * | * | * | * | `NO_WRITE_DISPATCHED` | * | * | * | `OPEN` |
| R10 | * | * | * | `NOT_SATISFIED` | `CONFIRMED_APPLIED` | * | * | * | `APPLIED_GOAL_NOT_MET` |
| R11 | * | * | * | `UNVERIFIABLE` | `CONFIRMED_APPLIED` | * | * | * | `APPLIED_UNVERIFIED` |
| R12 | * | * | * | * | `CONFIRMED_APPLIED` | * | * | * | `IN_DOUBT` |
| R13 | * | * | * | * | `ALL_CONFIRMED_NOT_APPLIED` | * | * | `true` | `OPEN` |
| R14 | * | * | * | * | `ALL_CONFIRMED_NOT_APPLIED` | * | * | * | `NOT_APPLIED` |

Notes:

- R1 is reached only at the moment an attestation is accepted (§4.4), which seals the action.
- R2 and R3 apply only before the first dispatch. A rejection or cancellation after a dispatch does
  not end the action by itself: it makes `write_permitted` false. With history
  `ALL_CONFIRMED_NOT_APPLIED` the action then ends `NOT_APPLIED` (R14) with the rejection or
  cancellation as reason code; with an unresolved attempt it stays `IN_DOUBT` and reconciliation
  continues (INV-18).
- R4 and R5: any contradiction, about the goal or about an attempt, gives `DISPUTED` (INV-03).
- R6 cannot match after a dispatch (V-10).
- R7 before R8: a verified goal does not end the action while an attempt may still apply. The agent
  sees `VERIFIED` on the verification axis and `IN_DOUBT` as the resolution, which is the truth: the
  goal holds, but a command may still land.
- History `UNKNOWN` always has an unresolved attempt, so it is caught by R7 at the latest.
- R9: with no write dispatched and none of R1–R8 matching, `write_permitted` is always true (V-21).
- R12 covers verification `NOT_CHECKED` and `INCONCLUSIVE` after a confirmed application.
- The table is total over every combination valid under §6: history `UNKNOWN` ends at R7,
  `NO_WRITE_DISPATCHED` at R9, `CONFIRMED_APPLIED` at R12, `ALL_CONFIRMED_NOT_APPLIED` at R14.

### 5.4 Terminal resolutions and sealing

| Member | Terminal | Meaning |
| --- | --- | --- |
| `OPEN` | no | No write may have taken effect yet, and a write is still permitted; work continues. |
| `IN_DOUBT` | no | A write may have taken effect and nothing final is established. The resource stays quarantined. |
| `DISPUTED` | no | Trusted evidence contradicts itself. No write; needs reconciliation or an operator. |
| `VERIFIED` | yes | The goal is verified after dispatch and no attempt is unresolved. Read `Attribution` to know whether this action caused it. |
| `ALREADY_SATISFIED` | yes | The goal held before any dispatch; nothing was written. |
| `APPLIED_GOAL_NOT_MET` | yes | An attempt applied, but the goal did not hold when observed after that application (wrong or partial effect, or changed since). No further write. |
| `APPLIED_UNVERIFIED` | yes | An attempt applied; the target offers no way to verify the goal. Never reported as verified. |
| `NOT_APPLIED` | yes | Every dispatched attempt provably did not and cannot apply, and no further write will be made. |
| `REJECTED` | yes | Refused before the first dispatch. |
| `CANCELLED` | yes | Cancelled before the first dispatch. |
| `CLOSED_BY_OPERATOR` | yes | Closed by an operator attestation or risk acceptance. Read `OperatorAttestation`. |

**Sealing.** The transaction that derives a terminal resolution records it as the action's sealed
resolution, in the same transaction as the lifecycle transition to `CLOSED` (ADR 0005 §4). A sealed
resolution never changes; the derivation is not applied to a sealed action again. This follows from
ADR 0005 (`CLOSED` is final) and ADR 0004 (a released reservation is never taken again).

- Evidence arriving after sealing still creates assessments (INV-D4). If the resolution derived
  from the new state would differ from the sealed one, the action gets a `post_close_dispute` flag
  and an operator alert. `STATE_MACHINE.md` §9 states the exact rule: it narrows "would differ" to
  a new contradiction, a different terminal resolution, or a verification that contradicts an
  operator attestation, so that reads merely going stale do not raise it. The sealed resolution, the released reservation and the absence of further
  writes are unchanged.
- Reservation release on sealing: a plain release (ADR 0004 §4) for every terminal resolution
  except `CLOSED_BY_OPERATOR`; sealing as `CLOSED_BY_OPERATOR` from `QUARANTINED` is always a
  risk-release, whether or not an attempt is unresolved; sealing as `CLOSED_BY_OPERATOR` from
  `RESERVED` (no dispatch intent was ever recorded) is a plain release.
- The workflow closes only after sealing (ADR 0005 §4). ADR 0005 §4's list of closing conditions is
  illustrative; this table is the complete list.

## 6. Invalid combinations

The domain rejects these at construction. Each is checked by full enumeration over the §5.1 inputs
(§8).

### 6.1 Definition level

| Rule | Statement |
| --- | --- |
| V-01 | `RetrySafety = IDEMPOTENT_WITH_KEY` ⇒ capability `OPERATION_KEY_DEDUP`. |

The deduplication window length belongs to the target profile (`ACTION_CONTRACT.md` AC-54); the
`IdempotencyWindow` value is runtime state computed from it.

An unknown attempt outcome can be resolved by the machine only if the profile has a capability that
can establish an outcome for an attempt that got no usable response: `OPERATION_STATUS_QUERY`
(applied), `TARGET_CANCELLATION` (not applied), or `COMMAND_EXPIRY` with `command_expiry_ms`
together with a source of effect-absent evidence (not applied; `EVIDENCE_MODEL.md` §7.1: an
operation status `NEVER_EXECUTED`, or, for a `STATE` action with `write_bumps_state_version`, a
`state_versioned` source). `DEFINITIVE_REJECTION` only helps attempts that received a response.
A definition without any of these is valid, but its unknown outcomes can only be closed by an
operator; registration reports this as a warning.

### 6.2 Action level

| Rule | Statement |
| --- | --- |
| V-10 | `ALREADY_SATISFIED` ⇒ `action_kind = STATE`, history `NO_WRITE_DISPATCHED`, `goal_verifiable`. |
| V-11 | `VERIFIED`, `NOT_SATISFIED` or `INCONCLUSIVE` ⇒ history ≠ `NO_WRITE_DISPATCHED`. |
| V-12 | `action_kind = EFFECT` ⇒ verification ∉ {`ALREADY_SATISFIED`, `NOT_SATISFIED`}, and `VERIFIED` ⇒ history `CONFIRMED_APPLIED`. A foreign effect cannot verify this action's effect. |
| V-13 | `UNVERIFIABLE` ⇔ not `goal_verifiable`. |
| V-14 | History `UNKNOWN` ⇒ `has_unresolved_attempt`; history `NO_WRITE_DISPATCHED` or `ALL_CONFIRMED_NOT_APPLIED` ⇒ not `has_unresolved_attempt`. |
| V-15 | `has_conflicting_attempt` ⇒ `has_unresolved_attempt`. |
| V-16 | Rejection `REJECTED` and cancellation `BEFORE_DISPATCH` do not occur together. |
| V-17 | Cancellation `BEFORE_DISPATCH` ⇔ cancellation recorded and history `NO_WRITE_DISPATCHED`; cancellation `AFTER_POSSIBLE_DISPATCH` ⇒ history ≠ `NO_WRITE_DISPATCHED`. |
| V-18 | History `NO_WRITE_DISPATCHED` ⇒ `budget_remaining`. `retry_safety = NEVER_RETRY` and history ≠ `NO_WRITE_DISPATCHED` ⇒ not `budget_remaining` (budget 1, `ACTION_CONTRACT.md` AC-51). |
| V-19 | `Attribution` equals the value given by §4.3. |
| V-20 | `write_permitted` ⇒ the derived resolution is `OPEN` or `IN_DOUBT`. |
| V-21 | History `NO_WRITE_DISPATCHED` and no row R1–R8 matches ⇒ `write_permitted`. |
| V-22 | `latest_operation_settled` ⇒ history ≠ `NO_WRITE_DISPATCHED` (a `CONFIRMED_NOT_APPLIED` attempt was dispatched). |

V-20 and V-21 are consequences of §5.2 and §5.3, checked by the tests rather than imposed on inputs.
V-01 involves the capability set and is checked by the definition validator
(`ACTION_CONTRACT.md` §9), not by the action-level enumeration.

## 7. Relation to other state

| State | Where | Relation |
| --- | --- | --- |
| Lifecycle (`PENDING` … `CLOSED`, `REVIEW`) | ADR 0005 | Orchestration state of the record. `CLOSED` exactly when the resolution is sealed. |
| Reservation (`RESERVED`, `QUARANTINED`, `RELEASED`) | ADR 0004 | `QUARANTINED` from the first dispatch intent until sealing; released on sealing as in §5.4. |
| Recovery decision | `RECOVERY_DECISION_TABLE.md` | First condition of `write_permitted`. |
| Agent response | `AGENT_RESPONSE.md` (later) | Reports these axes as separate fields plus one recommended next step. |

## 8. Invariants and tests

This contract refines INV-01, INV-02, INV-03, INV-04, INV-15, INV-16, INV-18, INV-19, INV-D1, INV-D2
and INV-A1 … INV-A3.

**Enumeration domain.** All combinations of the §5.1 inputs: 2 × 3 × 4 × 2 × 4 × 2 × 3 × 7 × 4 × 2 ×
2 × 2 × 2 = 516,096 (41,328 valid under §6.2: the 21,168 of revision 3 with
`latest_operation_settled` false, and the 20,160 of them with a dispatched history again with it
true). The validity predicate (§6.2) is evaluated on each;
`write_permitted` and the resolution are derived, never enumerated as free inputs. Validity is
necessary, not sufficient, for reachability: for example R1 also matches combinations whose
resolution with attestation `NONE` would be terminal, which §4.4 never lets an operator reach. The
tests check the table as a function over all valid combinations and check reachability rules
separately. Tests required for the implementation:

- The validity predicate and the derivation are total; every valid combination maps to exactly one
  resolution, and it equals the first matching row of the parsed §5.3 table.
- `VERIFIED` resolution never occurs with `has_unresolved_attempt`, with history
  `NO_WRITE_DISPATCHED`, or with verification other than `VERIFIED`.
- No terminal resolution other than `CLOSED_BY_OPERATOR` occurs with `has_unresolved_attempt`.
- `write_permitted` is never true with verification `DISPUTED`, `VERIFIED` or `ALREADY_SATISFIED`,
  with a conflicting attempt, with any attestation, rejection or cancellation, with history
  `CONFIRMED_APPLIED`, or without `budget_remaining` (V-20, V-21 included).
- `write_permitted` is never true with `latest_operation_settled` and recovery decision
  `RETRY_SAME_OPERATION_KEY`; for every valid combination, flipping `latest_operation_settled`
  changes `write_permitted` only when that decision applies, and never changes the resolution.
- R2, R3 and R6 never match a history with a dispatched attempt.
- Attestation: for every valid combination with attestation `NONE` and a non-terminal resolution,
  setting any attestation yields `CLOSED_BY_OPERATOR` and leaves verification, attribution and
  history unchanged; attestation is refused when the resolution is terminal.
- `ALREADY_SATISFIED` never carries `ATTRIBUTED`; `ATTRIBUTED` only with `VERIFIED` and
  `CONFIRMED_APPLIED`.
- Cancellation `AFTER_POSSIBLE_DISPATCH` never makes the resolution terminal while
  `has_unresolved_attempt`; its only effect is `write_permitted = false`.
- Attempt rules A-1 … A-5 by enumeration over delivery × outcome × basis (8 × 4 × 4).
- Sealing (with the state machine, week 3): a sealed resolution never changes under any later
  sequence of assessments; contradicting later evidence sets `post_close_dispute` only.
- The tables in this document are parsed and compared with the implementation, as for the recovery
  table.

## 9. Open points

- ~~How a `DISPUTED` action that is not sealed returns to `OPEN` or `IN_DOUBT`~~: decided in
  `STATE_MACHINE.md` §6. In v0.1 it never does; the only exit is operator closure
  (`CLOSED_BY_OPERATOR`).
- Exact evidence kinds per capability and freshness bounds per target: week 13.
