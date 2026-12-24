# Domain public API

Status: draft, revision 2 (2026-12-22, week 6: §4 hash functions tied to the slice design, §5 boundary covers attribute access and signatures; revision 1 the same day). Fixes which names `actraforge.domain` exports, before
persistence (week 6 part 2) and the SDK bind to them. Until revision 1 the package re-exported 173
names, most of them only because tests imported them from there.

## 1. Rule

A name is public if one of these needs it to build inputs, call the domain or read its outputs:

- an **action author** (definitions, profiles, goals; `ACTION_CONTRACT.md`);
- an **adapter author** (evidence records, keys, request hashes; `EVIDENCE_MODEL.md`);
- the **runtime** (state, commands, transitions, the run loop, results and events;
  `STATE_MACHINE.md`, `RUN_LOOP.md`, `OUTCOME_SEMANTICS.md`).

The type of every field of a public type is public too, so a caller never has to reach into a
submodule to read a value it was given.

Everything else is internal: the evaluation (`EVIDENCE_MODEL.md` §7), the recovery table's function,
derivation helpers, encoders, and checks used by the state machine. Internal names stay importable
from their submodules (`actraforge.domain.evaluation` and so on) for tests only.

## 2. Import boundaries

1. `lab/` and every module of `src/actraforge/` outside `domain/` import domain names only from
   `actraforge.domain`, never from a submodule and never a name starting with `_`.
2. Tests may import internal names from submodules; they import public names from the package.
3. `actraforge.domain.__all__` is exactly the table of §3. Adding or removing a name is a revision of
   this document.
4. The domain purity rules (ADR 0006, `tests/unit/test_domain_purity.py`) are unchanged.

## 3. Public names

This table is parsed by the contract tests; keep its format (one name per row, in backticks).

| Name | Module | For |
| --- | --- | --- |
| `ActionDefinition` | action | author |
| `ActionRuleError` | action | author |
| `ConstantSource` | action | author |
| `DefinitionWarning` | action | author |
| `EffectGoal` | action | author |
| `GoalPair` | action | author |
| `GoalSource` | action | author |
| `IdCase` | action | author |
| `MISSING` | action | author |
| `Missing` | action | author |
| `PayloadSource` | action | author |
| `ProfileRef` | action | author |
| `ReadSemantics` | action | author |
| `ResourceKind` | action | author |
| `ResourceTemplate` | action | author |
| `SourceDeclaration` | action | author |
| `StateGoal` | action | author |
| `TargetProfile` | action | author |
| `TenantBinding` | action | author |
| `definition_warnings` | action | author |
| `validate_definition` | action | author |
| `validate_profile` | action | author |
| `ActionKind` | declared | author |
| `EvidenceKind` | declared | author |
| `TargetCapability` | declared | author |
| `RetrySafety` | recovery | author |
| `ResourceKey` | action | adapter, runtime |
| `ResourceKeyError` | action | adapter, runtime |
| `content_hash` | action | adapter |
| `operation_expires_at` | action | runtime |
| `payload_schema_hash` | action | adapter |
| `resolve_pointer` | action | adapter |
| `resource_keys` | action | runtime |
| `target_request_hash` | action | runtime |
| `CanonicalObject` | canonical | all |
| `CanonicalValue` | canonical | all |
| `CanonicalValueError` | canonical | all |
| `StateObject` | canonical | adapter |
| `StateValue` | canonical | adapter |
| `UNREPRESENTABLE` | canonical | adapter |
| `Unrepresentable` | canonical | adapter |
| `canonical_bytes` | canonical | all |
| `canonical_object` | canonical | all |
| `canonical_text` | canonical | all |
| `parse_json_text` | canonical | all |
| `to_canonical` | canonical | all |
| `AdvisoryReason` | evidence | adapter |
| `AttemptRecord` | evidence | runtime |
| `ChannelKind` | evidence | adapter |
| `Correlation` | evidence | adapter |
| `CorrelationKind` | evidence | adapter |
| `EvidenceAssertion` | evidence | adapter |
| `EvidenceRecord` | evidence | adapter |
| `EvidenceRuleError` | evidence | adapter |
| `EvidenceSource` | evidence | adapter |
| `ObservationWindow` | evidence | adapter |
| `TrustLevel` | evidence | adapter |
| `Principal` | principal | runtime |
| `PrincipalError` | principal | runtime |
| `PrincipalKind` | principal | runtime |
| `AcceptAttestation` | state_machine | runtime |
| `ActionState` | state_machine | runtime |
| `AdmissionResult` | state_machine | runtime |
| `AttemptState` | state_machine | runtime |
| `Claim` | state_machine | runtime |
| `Command` | state_machine | runtime |
| `EventDetail` | state_machine | runtime |
| `EventType` | state_machine | runtime |
| `Lifecycle` | state_machine | runtime |
| `LifecycleEvent` | state_machine | runtime |
| `MoveToReview` | state_machine | runtime |
| `NoChangeCode` | state_machine | runtime |
| `RecordDispatchIntent` | state_machine | runtime |
| `RecordEvaluation` | state_machine | runtime |
| `RecordRejection` | state_machine | runtime |
| `RecordSendAborted` | state_machine | runtime |
| `RecordSendStarted` | state_machine | runtime |
| `RefusalCode` | state_machine | runtime |
| `RejectionReason` | state_machine | runtime |
| `ReleaseKind` | state_machine | runtime |
| `RequestCancellation` | state_machine | runtime |
| `RequestStart` | state_machine | runtime |
| `ReservationState` | state_machine | runtime |
| `ReviewReason` | state_machine | runtime |
| `RiskRelease` | state_machine | runtime |
| `Seal` | state_machine | runtime |
| `SendState` | state_machine | runtime |
| `StateMachineError` | state_machine | runtime |
| `TransitionContext` | state_machine | runtime |
| `TransitionResult` | state_machine | runtime |
| `admit` | state_machine | runtime |
| `apply` | state_machine | runtime |
| `axes_of` | state_machine | runtime |
| `event_id_for` | state_machine | runtime |
| `ActionAxes` | outcome | runtime |
| `ActionResolution` | outcome | runtime |
| `AssessmentBasis` | outcome | runtime |
| `AttemptAssessment` | outcome | runtime |
| `Attribution` | outcome | runtime |
| `Cancellation` | outcome | runtime |
| `DeliveryStatus` | outcome | runtime |
| `GoalVerification` | outcome | runtime |
| `OperatorAttestation` | outcome | runtime |
| `OutcomeRuleError` | outcome | runtime |
| `PreDispatchRejection` | outcome | runtime |
| `ResolutionResult` | outcome | runtime |
| `derive_attribution` | outcome | runtime |
| `derive_resolution` | outcome | runtime |
| `is_terminal` | outcome | runtime |
| `write_permitted` | outcome | runtime |
| `AttemptOutcome` | recovery | runtime |
| `DecisionKind` | recovery | runtime |
| `IdempotencyWindow` | recovery | runtime |
| `ReasonCode` | recovery | runtime |
| `WriteHistoryOutcome` | recovery | runtime |
| `AbortSendStep` | run_loop | runtime |
| `DispatchPlan` | run_loop | runtime |
| `DispatchStep` | run_loop | runtime |
| `EvaluateStep` | run_loop | runtime |
| `FinishedStep` | run_loop | runtime |
| `NextStepError` | run_loop | runtime |
| `ReconcileStep` | run_loop | runtime |
| `RunPolicy` | run_loop | runtime |
| `RunProgress` | run_loop | runtime |
| `SEND_ABORT_REFUSALS` | run_loop | runtime |
| `SealStep` | run_loop | runtime |
| `StartSendStep` | run_loop | runtime |
| `Step` | run_loop | runtime |
| `StopReason` | run_loop | runtime |
| `StopStep` | run_loop | runtime |
| `WaitStep` | run_loop | runtime |
| `dispatch_plan` | run_loop | runtime |
| `next_step` | run_loop | runtime |
| `record_step` | run_loop | runtime |

## 4. Internal names (revision 1)

No longer exported; tests import them from their submodule. Listed so the change can be checked.

- action: `GoalResult`, `canonical_resource_key`, `definition_hash`, `encode_definition`,
  `encode_profile`, `encode_resource_key`, `evaluate_goal`, `expiry_deadline_passed`,
  `goal_verifiable`, `idempotency_window`, `payload_hash`, `profile_hash`, `request_hash`.
- canonical: `HashKind`, `canonical_hash`, `is_v1_hash`.
- evaluation: every name (`AttemptEvaluation`, `EvaluationError`, `EvaluationInput`,
  `EvaluationResult`, `RecordedConclusions`, `RecordedNotApplied`, `evaluate`, `is_before`,
  `is_fresh`, `latest_reads`).
- evidence: `KIND_MATRIX`.
- outcome: `attestation_accepted`, `with_attestation`.
- principal: `encode_principal`.
- recovery: `RecoveryContext`, `RecoveryDecision`, `decide_after_attempt`, `summarize_write_history`.
- state_machine: `cancellation_of`, `check_state`, `derive_event`, `evaluation_of`,
  `recorded_conclusions`.

`request_hash` (admission request identity, ADR 0004) becomes public when the admission transaction
(week 7) needs it. The definition, profile and payload hash functions become public as soon as a
caller needs them without a context or a state at hand, for example definition registration
(`ACTION_CONTRACT.md` AC-3). The week 6 part 2 slice design decides whether it does; until then a caller
reads them from `TransitionContext` or `ActionState`. Either change is a revision of this document.

## 5. Tests

- `__all__` equals the names of §3, and each resolves to the object of the named module.
- Every public type's dataclass fields have types built only from public names, builtins and the
  standard library (checked on the resolved annotations).
- No module under `lab/` or `src/actraforge/` outside `domain/` reaches a domain name that is not in §3
  (AST check; extends the existing lab import boundary tests): no import of `actraforge.domain.<submodule>`
  in any form, no `from actraforge.domain import <non-public name>`, and no attribute access to a
  non-public name through a local name bound to `actraforge` or `actraforge.domain` (for example
  `from actraforge import domain` then `domain.evaluation`, or `import actraforge.domain as dm` then
  `dm.evaluation`), including relative imports inside `src/actraforge/`. String annotations naming a
  domain submodule are refused too (revision 2). "Bound" means bound by an import statement. The check
  is a lint against accidental reach, not a barrier against deliberate evasion: re-binding the module to
  another name (`d = domain`), strings outside annotations, and callables that are not plain functions
  (for example wrapped by `functools.partial`) are not followed. Review covers those.
- The same type rule holds for the parameter and return annotations of every public function and
  method and for every public type alias (revision 2).
- The "For" column holds only `author`, `adapter`, `runtime` or `all`; §4 is checked against the
  submodules: every public name of `actraforge.domain.evaluation` is internal.
