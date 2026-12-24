# Invariants

Status: draft, revision 7 (2026-12-22, week 6; revision 6 2026-12-19, week 5; revision 5 2026-12-19, week 4; revision 4 2026-12-08, revision 3 2026-12-08, revision 2 2026-12-07,
revision 1 2026-11-25). Revision 4 maps the invariants to the week 3 evidence evaluation and state
machine tests (`EVIDENCE_MODEL.md` §7, `STATE_MACHINE.md` §11). Revision 5 maps the Lab invariants to
the week 4 simulated target (`SIMULATED_TARGET.md`). Revision 6 adds the week 5 fault runs
(`SIMULATED_FAULTS.md`). Revision 7 adds ST-17 (no loop of refused sends, `OUTCOME_SEMANTICS.md` §5.2 condition 6).
Revision 2 aligns INV-07 and INV-11 with ADR 0005 and ADR 0003. Revision 3 maps the invariants to
the week 2 contract tests and gives the intent, delivery and attribution invariants the same
fields as the core ones. Derived from `Actraforge_ROADMAP.md` §2
(architecture), §3 (core guarantees) and §11 (critical release blockers). Any violation of a
**core** invariant is a release blocker. A passing test suite shows the absence of known
counterexamples, not universal correctness.

## How to read

Each invariant has:

- **Statement** — what must always hold.
- **Source** — roadmap section it is derived from.
- **Layer** — `core` (pure domain), `runtime` (application/infrastructure/interfaces), `lab`.
- **Enforced by** — mechanism (type, decision function, DB constraint, test, review).
- **Checked by** — test location; `planned (week N)` if not yet written.
- **Lab signal** — the Lab metric that would expose a violation, if any.

Status values: **enforced** (mechanism and tests exist), **partial**, **planned**.

Terms: *dispatch* — sending a write request to a target. *Managed write* — a write dispatched by
Actraforge. *Unresolved* — an action whose write history is `UNKNOWN` or which has a command that
may still be pending at the target. *Trusted* — from a source inside the trust boundary as defined
in `EVIDENCE_MODEL.md` (week 2) and `THREAT_MODEL.md`.

---

## 1. Core invariants (INV-01 … INV-20)

### Outcome and evidence

**INV-01 — No false verification.**
An action is `VERIFIED` only on trusted, correlated evidence that the goal holds, fresh for a state
goal (EVIDENCE_MODEL §6.3, §7.2). Unknown, disputed, advisory or acknowledgement-only evidence never
yields `VERIFIED`.
Source §3, §11 ("false VERIFIED"). Layer core. Enforced by the resolution derivation
(`actraforge.domain.outcome`, OUTCOME_SEMANTICS §5.3) and the evidence record rules
(`actraforge.domain.evidence`); evidence evaluation planned (weeks 3, 13). Checked by
`tests/unit/test_outcome_contract.py` (resolution `VERIFIED` only with verification `VERIFIED`, a
dispatched write and no unresolved attempt, over all 41,328 valid action combinations) and
`tests/unit/test_evidence_contract.py` (an advisory record is never `TRUSTED`); the evaluation by
`tests/unit/test_evaluation_contract.py`, `tests/property/test_evaluation_properties.py` (stale, pre-reference, unqualified and write-response reads never verify; G-3/G-5/G-6 witnessed
by the latest fresh reads; advisory and foreign evidence change nothing); adapters planned
(week 13). Lab signal: false success. Status: partial (core enforced).

**INV-02 — Goal, attribution and attestation are separate facts.**
Goal satisfaction, attribution (our execution caused it) and operator attestation/risk acceptance
are recorded as distinct fields. `ALREADY_SATISFIED` (goal held before our dispatch) is never
reported as our execution, and operator attestation is never converted into machine verification.
Source §3. Layer core. Enforced by separate axes in `ActionAxes` and by `derive_attribution`
(OUTCOME_SEMANTICS §4.3, §4.4). Checked by `tests/unit/test_outcome_contract.py`: attribution is
derived for every verification × history pair, `ALREADY_SATISFIED` gives `NOT_OURS`, and an
attestation leaves verification, attribution and history unchanged and only closes a non-terminal
action; evidence and attribution tests planned (weeks 13, 16). Lab signal: false attribution.
Status: partial.

**INV-03 — Append-only history; contradictions become disputes.**
Attempt history, assessments and audit records are append-only. Evidence contradicting a terminal
assessment creates a `DISPUTED` assessment; it never silently overwrites the earlier one.
Source §3. Layer core + runtime (DB). Enforced by pure transitions (`actraforge.domain.state_machine`:
append-only attempts, sticky not-applied/applied/conflict/dispute flags, guards E-c and E-d,
`STATE_MACHINE.md` §6) and append-only tables (week 7). Checked by
`tests/unit/test_outcome_contract.py` (derivation of `DISPUTED`), `tests/unit/test_evaluation_contract.py`, `tests/property/test_evaluation_properties.py` (X-1 in any arrival order,
sticky conclusions monotone) and `tests/unit/test_state_machine_exploration.py` (bounded exhaustive, ST-1 … ST-17), `tests/property/test_state_machine_properties.py` (ST-5, ST-6); tables planned (week 7). Status: partial (core
enforced).

**INV-04 — A timeout is not proof of non-execution.**
Timeout, lost response, connection reset or crash after the dispatch intent is durably recorded
yields `UNKNOWN`, never `NOT_DISPATCHED` or `CONFIRMED_NOT_APPLIED`. Only the evidence kinds in
`RECOVERY_DECISION_TABLE.md` §3 establish `CONFIRMED_NOT_APPLIED`.
Source §3. Layer core + runtime. Enforced by recovery contract and dispatch guard (week 11).
Checked by `tests/unit/test_recovery_decision_table.py` (core) and
`tests/unit/test_outcome_contract.py` (A-1 … A-4 over all 128 delivery × outcome × basis
combinations: `CONFIRMED_NOT_APPLIED` only on trusted evidence with delivery `REJECTED`,
`CANCELLED` or `EXPIRED`; an `UNKNOWN` attempt is never `NOT_SENT`); the evaluation by `tests/unit/test_evaluation_contract.py`, `tests/property/test_evaluation_properties.py`
(every `CONFIRMED_NOT_APPLIED` has an AA-4 … AA-6 witness or a recorded one; an unsent attempt is
`UNKNOWN`, AA-0); the send protocol by `tests/unit/test_state_machine_exploration.py` (bounded exhaustive, ST-1 … ST-17), `tests/property/test_state_machine_properties.py` (an attempt that ever reached `SENDING` is never
`NOT_DISPATCHED`, ST-5); crash injection planned (week 11).
Lab signal: unsafe retries. Status: partial.

### Retry and dispatch

**INV-05 — No write without established retry safety.**
After the first dispatched write of an action, every further write requires a recovery decision
with `permits_write`, computed over the action's whole write history. Idempotent retries reuse the
operation key and canonical request inside the enforced window; `RECONCILE_FIRST` requires proof
that no earlier attempt applies; `NEVER_RETRY` allows at most one dispatched write.
Refined by INV-R1 … INV-R9 in `RECOVERY_DECISION_TABLE.md`.
Source §3, §11 ("unsafe write retry"). Layer core + runtime. Enforced by
`actraforge.domain.recovery`; runtime gating planned (week 9, 11).
Checked by `tests/unit/test_recovery_*.py`, `tests/property/test_recovery_properties.py`, and for
the dispatch guards of `STATE_MACHINE.md` §5.3 (G-E, G-W, G-K, G-I, send cutoff and resend window)
by `tests/unit/test_state_machine_contract.py` and `tests/unit/test_state_machine_exploration.py` (bounded exhaustive, ST-1 … ST-17), `tests/property/test_state_machine_properties.py` (ST-3, ST-12, ST-17).
Lab signal: duplicate effects, unsafe retries. Status: partial (core enforced).

**INV-06 — No hidden write retries.**
Each write attempt causes at most one request to reach the target. Temporal write activities have
maximum attempts 1; HTTP/SDK client retries are disabled on write paths.
Source §3. Layer runtime. Enforced by write-client factory and activity options (weeks 9, 11).
Checked by planned (week 11); the lab counts the requests that leave the caller and compares them with
the attempts (`SIMULATED_FAULTS.md` O-3, lab driver only); per-attempt metric planned (week 22).
Lab signal: requests per attempt > 1. Status: planned.

**INV-07 — One executing workflow per action, ever.**
Workflow ID derives deterministically from tenant and action ID. At most one workflow execution
per action dispatches writes — including after dispatcher crash, duplicate start and Temporal
retention expiry, workflow reset and continue-as-new. A run may dispatch only while it holds the
action's claim token in PostgreSQL, and lifecycle states never move backward. Ambiguity about
whether a run may have executed fails closed: an action recorded as running without an open run
goes to operator review, with no new start. A start request with no claimed run may be retried,
because any new run must still win the claim before it can act. (Revision 2; revision 1 required
operator review for every ambiguous start.)
Source §2, §5 week 8. Layer runtime. Enforced by the lifecycle state machine, run claim and
pre-dispatch transaction in PostgreSQL ([ADR 0005](../adr/0005-source-of-truth.md)). The core rules
(forward-only lifecycle, claim token set once, no move from `REVIEW` back to `RUNNING`, intent and
send start only with the claim) are checked by `tests/unit/test_state_machine_contract.py` and `tests/unit/test_state_machine_exploration.py` (bounded exhaustive, ST-1 … ST-17), `tests/property/test_state_machine_properties.py`
(ST-1, ST-3, ST-4); runtime planned (week 8). Lab signal: duplicate effects. Status: partial (core
rules enforced).

### Admission

**INV-08 — Same key, same action.**
Within one request-key scope (tenant, requesting principal including its `acting_for` chain, key;
ACTION_CONTRACT §6.3), a request key maps to at most one action. The same key with a different
`request_hash` is a deterministic conflict. Admission, idempotency record and outbox entry commit in
one transaction; concurrent duplicates resolve to the same action or the same conflict.
Source §2, §5 week 7. Layer runtime (DB constraints). Checked by planned (week 7). The
deterministic `request_hash` it compares is checked by `tests/unit/test_action_contract.py`
(SV-3, key order, duplicate keys, tenant scope). Status: planned.

### Authorization and approval

**INV-09 — Authorize immediately before dispatch.**
No managed dispatch without authentication and authorization of the principal for the tenant,
resource and action, re-checked against current policy immediately before dispatch using trusted
facts only. Limits after dispatch (TOCTOU, revocation) are documented, not hidden.
Source §3, §11 ("unauthorized managed dispatch"). Layer runtime. Checked by planned (weeks 6, 10,
21 — every entry point). Status: planned.

**INV-10 — Approvals are bound to scope, versions and time.**
An approval permits dispatch only if its digest equals the canonical immutable action scope hash,
the action definition/implementation and policy versions match, and it is unexpired and unrevoked
at dispatch time.
Source §3, §5 week 10. Layer core (binding check) + runtime. Checked by planned (week 10). The
definition and profile hashes it binds are checked by `tests/unit/test_action_contract.py`
(SV-1, SV-2). Status: planned.

**INV-11 — No self-approval.**
The approver is a direct principal (no `acting_for`) whose subject differs from the subject of
every link of the requesting delegation chain, so the same person cannot approve through another
account, and approvals are accepted only through the management interface, never through
agent-facing interfaces (SDK, REST agent API, MCP). See
[ADR 0003](../adr/0003-principal-and-tenant-model.md).
Source §5 weeks 10, 21. Layer runtime. Checked by planned (weeks 10, 21). Status: planned.

**INV-12 — Advisory facts never grant access or prove outcomes.**
Facts from untrusted sources (agent claims, request metadata, payload fields, embeddings) can at
most block or request review; they never authorize, attribute, merge intents or verify.
Source §2, §3. Layer core + runtime. Enforced in the core by the evidence record rules
(EVIDENCE_MODEL §3: trust follows the channel, and an advisory record carries its reasons).
Checked by `tests/unit/test_evidence_contract.py` (all 11,200 kind × channel × assertion × trust ×
reasons × correlation shapes; no agent-interface or other-channel record is `TRUSTED`); the use of
advisory facts in authorization, attribution, intent linking and verification is planned (weeks
10, 13, 14, 16). Status: partial.

**INV-13 — Target credentials never reach agents.**
Target credentials exist only in worker processes; no agent-facing response, error, log, trace or
evidence record contains them.
Source §2, §11. Layer runtime. Checked by planned (weeks 6, 23 security tests). Status: planned.

### Tenancy

**INV-14 — Tenant isolation.**
No read, write, list, conflict response, error message or timing-independent signal reveals or
affects another tenant's actions, intents, resources, approvals or evidence.
Source §3, §11 ("broken resource isolation"). Layer runtime (repository + RLS, ADR week 6).
Checked by planned (weeks 7, 15 cross-tenant tests). Core scoping rules are already checked:
resource keys and request hashes reject a key of another tenant (AC-34,
`tests/unit/test_action_contract.py`), delegation stays inside one tenant (ADR 0003,
`tests/unit/test_canonical_contract.py`), and tenant-bound evidence links only inside its own
tenant (C-11, C-12, `tests/unit/test_evidence_contract.py`). Status: planned.

### Coordination

**INV-15 — No conflicting managed write during uncertainty.**
While an action on canonical resource key R is unresolved, no other managed conflicting write to R
is dispatched unless an authorized, audited risk-release is recorded. Reservation is acquired
atomically before dispatch. Fencing counts as protection only where the target or a trusted
boundary enforces it; a generated token alone is not protection. This does not protect against
writers outside Actraforge.
Source §2, §3. Layer core (conflict rules) + runtime (atomic reservation). The per-action
reservation states (forward only, no intent or send start after release, risk-release only by an
operator) are checked by `tests/unit/test_state_machine_exploration.py` (bounded exhaustive, ST-1 … ST-17), `tests/property/test_state_machine_properties.py` (ST-2) and `tests/unit/test_state_machine_contract.py`; cross-action
conflicts planned (week 12); canonical resource keys (AC-30 … AC-35) are checked by
`tests/unit/test_action_contract.py`. Lab signal: duplicate/conflicting effects. Status: planned.

**INV-16 — Release does not change outcome.**
Quarantine release or risk-release changes coordination state only; the action's outcome,
resolution and evidence are unchanged.
Source §3. Layer core. Checked by `tests/unit/test_state_machine_contract.py` (`RiskRelease` and
sealing change only the reservation) and `tests/unit/test_state_machine_exploration.py` (bounded exhaustive, ST-1 … ST-17), `tests/property/test_state_machine_properties.py` (ST-10); runtime planned (week 12). Status: partial.

**INV-17 — Projections never authorize.**
Authorization, reservation, release and dispatch decisions read authoritative state (PostgreSQL
coordination records or the workflow itself), never the sequence-versioned ledger projection. A
stale projection may only be displayed, marked as stale.
Source §2. Layer runtime (separate types for projection vs authoritative state). In the core,
lifecycle events are never decision inputs: `tests/unit/test_event_structure.py` (no domain function
takes an event type; `sequence` is never read by a decision, `STATE_MACHINE.md` §10.4). Projection
types planned (week 8). Status: partial.

### Cancellation and operations

**INV-18 — Cancellation after possible dispatch does not imply no effect.**
Cancellation before dispatch prevents the write. Cancellation after a possible dispatch is
recorded as such, never reported as "no effect", keeps the resource reservation until the outcome
is resolved, and does not stop reconciliation.
Source §3, §5 week 11. Layer core + runtime. Checked by `tests/unit/test_outcome_contract.py`
(core: with an unresolved attempt, cancellation `AFTER_POSSIBLE_DISPATCH` only stops writes, leaves
the resolution unchanged and never makes it terminal), `tests/unit/test_state_machine_contract.py`
(cancellation before dispatch seals `CANCELLED`; between intent and send start it prevents the send;
after a send start the action stays `IN_DOUBT`) and `tests/unit/test_state_machine_exploration.py` (bounded exhaustive, ST-1 … ST-17), `tests/property/test_state_machine_properties.py` (ST-9); runtime planned (week 11). Lab signal: false
failure / duplicate effect after cancel. Status: partial.

**INV-19 — Every operator override is attributed and audited.**
Every approval, reconciliation verdict, release, risk-release and attestation records the
operator principal, time, reason and the exact state it applied to; there is no unaudited path.
Source §11 ("untraceable operator override"). Layer runtime. Checked by planned (weeks 12, 21).
Status: planned.

**INV-20 — The core is deterministic and free of I/O.**
Domain decisions are pure functions of their inputs: no I/O, clock reads, randomness, environment
access or hidden global state; the same inputs always give the same decision and reason code.
Source §2 ("Pure Core"). Layer core. Enforced by `tests/unit/test_domain_purity.py` (AST
allowlist over every module under `src/actraforge/domain/`) and property tests. Status: enforced
(for current modules).

---

## 2. Intent identity (INV-I1 … INV-I5) — weeks 14–15

**INV-I1 — Links only through trusted identity.** Different request keys are linked to the same
intent only through an authorized stable intent handle or an author-defined, versioned fingerprint
match; never through embeddings, similarity or untrusted claims.
Layer core (link rules) + runtime (intent store). Checked by planned (weeks 14–15). Status: planned.

**INV-I2 — Ambiguity is a conflict, not a merge.** A fingerprint match with an unresolved action
and no explicit authorized link yields a conflict; the system never silently treats two requests as
one action.
Layer core + runtime. Checked by planned (weeks 14–15). Status: planned.

**INV-I3 — Intent scope.** Fingerprint matching happens only inside the declared scope (tenant,
and principal/resource where declared); never across tenants, and conflict responses do not
disclose other scopes (with INV-14).
Layer runtime. Checked by planned (weeks 14–15, cross-tenant tests). Status: planned.

**INV-I4 — Legitimate second effects remain possible.** After the earlier action is resolved, a
fresh intent with an identical effect is admitted or rejected by explicit policy; a fingerprint
match never claims that two intentions are identical.
Layer core + runtime. Checked by planned (weeks 14–15). Status: planned.

**INV-I5 — Intent handles cannot be hijacked.** A principal can attach a request only to intents
it is authorized for; a spoofed or foreign handle is rejected without disclosing its existence.
Layer runtime. Checked by planned (weeks 14–15). Status: planned.

## 3. Delivery (INV-D1 … INV-D4) — week 17

**INV-D1 — Delivery is not outcome.** Delivery status (queued, acknowledged, pending, expired) is
a separate axis; no delivery state implies applied or verified.
Layer core + runtime. Enforced by the separate `DeliveryStatus` axis and A-1 … A-4
(OUTCOME_SEMANTICS §3). Checked by `tests/unit/test_outcome_contract.py` (all 128 delivery ×
outcome × basis combinations: `CONFIRMED_APPLIED` needs trusted evidence whatever the delivery
status); delivery tracking planned (week 17). Status: partial.

**INV-D2 — A possibly pending command blocks conflicting writes.** While an earlier command may
still be queued or pending at the target, a new conflicting write is not dispatched (INV-15), unless
an authorized risk-release exists.
Layer core + runtime. Within one action, checked by `tests/unit/test_outcome_contract.py` (with an
unresolved attempt the resolution is never `VERIFIED` and never terminal except
`CLOSED_BY_OPERATOR`); across actions with INV-15, planned (weeks 12, 17). Status: partial.

**INV-D3 — Expiry alone does not prove non-execution.** Command expiry establishes
`CONFIRMED_NOT_APPLIED` only together with the evidence required by `RECOVERY_DECISION_TABLE.md`
§3 item 3.
Layer core. Checked by `tests/unit/test_outcome_contract.py` (an `EXPIRED` delivery gives
`CONFIRMED_NOT_APPLIED` only with basis `TRUSTED_EVIDENCE`) and `tests/unit/test_action_contract.py`
(AC-46, AC-47 expiry deadline boundaries with clock skew); expiry evidence (AA-6: deadline passed
and effect-absent evidence after it; never from an `EXPIRED` signal alone) by `tests/unit/test_evaluation_contract.py`, `tests/property/test_evaluation_properties.py`; against a
simulated target with expiry, offline periods, late requests and clock offset by
`tests/unit/test_lab_fault_table.py` (F-03, F-07, F-09 … F-11), `tests/property/test_lab_fault_plans.py` and
`tests/property/test_lab_stateful.py`; runtime planned (week 17). Status: partial (core enforced).

**INV-D4 — Late effects become new assessments.** An effect or evidence arriving after resolution
creates a new (possibly disputed) assessment (INV-03); it is never dropped and never rewrites history.
Layer core + runtime. Checked by `tests/unit/test_state_machine_contract.py` (late evaluations after
sealing, `post_close_dispute` by `STATE_MACHINE.md` §9 rules 1–4) and `tests/unit/test_state_machine_exploration.py` (bounded exhaustive, ST-1 … ST-17), `tests/property/test_state_machine_properties.py` (ST-10: a sealed
resolution never changes); runtime planned (weeks 13, 17). Status: partial.

## 4. Attribution (INV-A1 … INV-A3) — week 16

**INV-A1 — Attribution needs a trusted linkage.** "Caused by this action/attempt" is claimed only
when a trusted target mechanism links the effect to our operation identity (target-echoed operation
ID, trusted event correlation); metadata copied into untrusted payloads never attributes.
Layer core + adapters. Checked by `tests/unit/test_outcome_contract.py` (core: `ATTRIBUTED` only
with verification `VERIFIED` and history `CONFIRMED_APPLIED`, and `CONFIRMED_APPLIED` only on
trusted evidence); evaluation of trusted linkage planned (week 16). Status: partial.

**INV-A2 — Pre-existing goals are never attributed.** `ALREADY_SATISFIED` never carries
attribution to the current action (with INV-02).
Layer core. Enforced by `derive_attribution`. Checked by `tests/unit/test_outcome_contract.py`
(every verification × history pair and every valid action combination). Status: enforced (core
derivation); agent-facing reporting planned.

**INV-A3 — Missing attribution is explicit.** When the target cannot provide linkage, the result
states "goal satisfied, attribution unknown"; the limitation is recorded with the action
definition.
Layer core + runtime. Checked by `tests/unit/test_outcome_contract.py` (a verified goal with an
`UNKNOWN` history gives `UNATTRIBUTED`); recording the limitation with the definition planned
(week 16). Status: partial.

## 5. Lab (INV-L1 … INV-L3) — weeks 4–5, 22

**INV-L1 — Runtime learns target reality only through adapters.** `src/actraforge` never imports
`lab`, and the lab's own adapter and driver never import its ground truth. Checked by
`tests/unit/test_lab_imports.py` (SIMULATED_TARGET SL-1 … SL-5, source checks only). Status: partial
(the runtime itself starts in week 6).

**INV-L2 — Independent ground truth.** Lab evaluators compute metrics from simulator ground truth,
never from runtime records or runtime-reported outcomes. The simulator imports nothing from
`actraforge`. Checked by `tests/unit/test_lab_imports.py` (SL-2) and, for the week 4 and 5 runs, by the
truth oracle in `tests/lab_support.py` (`SIMULATED_FAULTS.md` §9); evaluators planned (week 22). Status: partial.

**INV-L3 — Reproducibility.** The same seed, scenario, versions and configuration produce the same
trace and metrics; every published result includes them. Checked by
`tests/property/test_lab_properties.py` and `tests/property/test_lab_fault_plans.py` (equal results and
traces on a second run), `tests/unit/test_lab_plan.py` (known seed values, a stored failing trace compared
byte by byte) and SL-4 (no clock, randomness or threads); metrics planned (week 22). Status: partial.

## 6. Coverage summary

| Status | Invariants |
|---|---|
| enforced | INV-20, INV-A2 (core derivation) |
| partial | INV-01, INV-02, INV-04, INV-05, INV-12, INV-18, INV-D1, INV-D2, INV-D3, INV-A1, INV-A3 (core enforced; runtime, evidence evaluation or reporting planned); INV-L1, INV-L2, INV-L3 |
| planned | all others |

Update this table and each invariant's status whenever enforcement or tests land. A change that
weakens an invariant requires a contract revision recorded here, never a silent code change.
