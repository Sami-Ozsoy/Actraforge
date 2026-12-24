# Evidence model

Status: draft, revision 5 (2026-12-22, week 6; revision 4 2026-12-08, week 3). Core rules only: what makes evidence trusted, how
its time is represented, when it is fresh, how it is correlated with an operation or action, which
axes it may change, and what a contradiction is. Week 3 implements the evaluation as pure
functions; week 13 adds adapters, evidence kinds per target and late-evidence handling. Later
revisions extend these rules; they do not relax them.

Revision 5 (2026-12-22, week 6) closes the open point "the reference point can run away" (§11): an
operation's application now enters the reference point once, through its earliest confirmation
(§6.2), so repeated confirmations no longer move it.

Revision 2 (2026-12-07) applies an independent review of revision 1. Fixed: replayed or late
not-applied evidence could clear a later unknown attempt through a shared operation key; the expiry
rule took "goal does not hold" as "effect absent"; an older "goal holds" read could conclude
`ALREADY_SATISFIED`; a write's own response could count as a state read; cached reads could look
fresh; timestamps from different hosts were compared directly; assessments could decay with time;
the tenant of pushed evidence was taken from its content.

Revision 3 (2026-12-08) applies a verification review of revision 2. Fixed: an unchanged
`state_version` counted as effect-absent evidence for writes that do not change it and for versions
that can repeat; a recomputation after reads went stale could drop a recorded dispute or not-applied
conclusion; "the latest read" was undefined among overlapping reads, so a newer undetermined read
could be skipped; expiry had no deadline; reads did not say which resource they concern; the
evidence and attempt records lacked fields the rules use.

Revision 4 (2026-12-08) aligns the model with `STATE_MACHINE.md`. An attempt whose dispatch intent
is recorded but whose send has not started yet (send state `INTENT`) is now assessed by its own row
AA-0 and takes no evidence, and key-correlated delivery signals skip it (C-5). The open questions
of §7.3 and §8 on clearing a dispute are answered by `STATE_MACHINE.md` §6. G-4 now says
explicitly that the effect evidence must belong to the confirmed attempt's operation. An independent
review of the implementation then found that an effect event of another type was not counted as
applied evidence (fixed in E-7 and C-3), that an attempt conflict was not a sticky input (§7.3),
and that the valid-input rules and the provenance of a verification were unstated (§7, §7.3). The
review of the state machine found that C-9 kept the duplicate with the earliest `received_at`
instead of the first ingested one; C-9 now names ingestion order. A second review found that C-4
measured key-correlated not-applied evidence from the latest `intent_at`, although the request is
sent later, at send start; C-4 now measures from the latest possible arrival of that request.

The axes this model feeds are defined in [`OUTCOME_SEMANTICS.md`](OUTCOME_SEMANTICS.md). The
evidence sufficient for `CONFIRMED_NOT_APPLIED` is listed in
[`RECOVERY_DECISION_TABLE.md`](RECOVERY_DECISION_TABLE.md) §3; this model does not widen that list.
Declared parameters come from [`ACTION_CONTRACT.md`](ACTION_CONTRACT.md).

## 1. Principles

1. **Trust and ownership come from the channel, never from the content.** Trust and tenant are
   assigned when evidence is ingested, from how it arrived. A field inside the evidence ("source:
   device", "tenant: A", "verified: true") never makes it trusted or assigns it to a tenant
   (INV-12, INV-14, T-06, T-40).
2. **Advisory evidence changes no axis.** It is stored and shown, and it may request review or
   reconciliation. It never sets an attempt outcome, delivery status, goal verification or
   attribution, and never moves any of them from one value to another (INV-12).
3. **Time is an interval in one clock.** Every observation is placed in an interval of runtime
   time (§6) that certainly contains it. All comparisons use the conservative end.
4. **Attempt evidence and goal evidence are different things.** Evidence linked to an operation can
   establish what that operation did. Evidence about the resource can establish only whether the
   goal holds (OUTCOME_SEMANTICS §3.2, §4.2).
5. **Contradictions are recorded, never resolved by picking a side** (INV-03, OUTCOME_SEMANTICS
   A-5).
6. **Evidence and assessments are append-only; safety conclusions do not decay.** A record is never
   changed after ingestion; its trust is never upgraded. Each evaluation is recorded. A recorded
   not-applied conclusion and a recorded dispute are inputs to every later evaluation (§7.3), so
   neither the passage of time nor a re-evaluation can drop them (INV-03, INV-D4).
7. **Evaluation is pure.** Evaluation functions take the evidence records, the earlier recorded
   conclusions, the action definition, the target profile, the attempt records and the evaluation
   time `now` as values (ADR 0006). In code that value is named `runtime_time`: the domain purity
   test bans the identifier `now`.

## 2. Evidence record

| Field | Type | Meaning |
| --- | --- | --- |
| `evidence_id` | identifier | Unique, assigned at ingestion. |
| `source_event_id` | string or absent | The source's own id for a pushed event; used for de-duplication (C-9). |
| `tenant_id` | identifier or absent | Owner, assigned from the channel (C-11). Absent iff `advisory_reasons` contains `TENANT_UNBOUND`; such a record belongs to no tenant, is never correlated, and is visible only to platform operators (INV-14). |
| `action_id` | identifier or absent | Assigned from the correlation at ingestion (C-12); absent if the record was uncorrelated at ingestion. Records are immutable: a later match is a new derived link, not a change of this field. |
| `source` | `EvidenceSource` | Who produced it and over which channel (§3). |
| `trust` | `TrustLevel` | `TRUSTED` or `ADVISORY`, assigned at ingestion (§3). |
| `advisory_reasons` | set of `AdvisoryReason` | Why it is advisory (§3.2). Empty iff `trust = TRUSTED`. |
| `kind` | `EvidenceKind` | What sort of signal it is (§4). |
| `correlation` | `Correlation` | How it is linked to an operation or the action's resource (§5). |
| `assertion` | `EvidenceAssertion` or absent | What an operation-level record claims (§4.1). Absent iff `kind = STATE_READ`. |
| `state` | `StateValue` or absent | For `STATE_READ` only: the state of the goal resource as read. A `StateValue` is a value of `ACTION_CONTRACT.md` §5 in which any leaf may instead be the marker `UNREPRESENTABLE`, used by the adapter for a value read from the target that the value model rejects (a float, an out-of-range integer, a string not in NFC). The marker never appears in a hashed structure. |
| `state_version` | integer or absent | For `STATE_READ` only, from a `state_versioned` source (E-8). |
| `effect_type` | string or absent | For `EFFECT_EVENT` only: the type of effect the event reports. |
| `observed` | `ObservationWindow` | Runtime-time interval that contains the observation (§6). |
| `received_at` | runtime time | When the runtime received it. |
| `content_hash` | `v1:sha256:…` | `ACTION_CONTRACT.md` §6.3, kind `evidence_content`. |
| `content_ref` | reference | Redacted stored content. Credentials are never stored (INV-13). |

## 3. Sources and trust

### 3.1 `EvidenceSource`

| Field | Meaning |
| --- | --- |
| `source_id` | A source declared in the target profile, or a fixed id for non-target sources (`agent`, `operator`, `unknown`). |
| `channel` | `ChannelKind`, below. |
| `authenticated` | Whether the channel authenticated the source as described in §3.2. |

`ChannelKind`:

| Member | Meaning |
| --- | --- |
| `TARGET_EXCHANGE` | Response to a **write** request the worker sent to the target, on that same exchange. |
| `TARGET_QUERY` | Result of a read or status query the worker sent to the target. |
| `TARGET_PUSH` | Callback or event pushed to the runtime by the target or an event system. |
| `AGENT_INTERFACE` | Anything received through an agent-facing interface (SDK, REST agent API, MCP). |
| `OTHER` | Anything else (third-party monitors not declared in the profile, manual uploads, and so on). |

### 3.2 `TrustLevel`

Evidence is `TRUSTED` only if **all** of these hold; otherwise it is `ADVISORY`:

| # | Condition |
| --- | --- |
| T-1 | It was ingested by a registered adapter running in a worker (trust boundaries TB4, TB5). |
| T-2 | The channel is `TARGET_EXCHANGE`, `TARGET_QUERY` or `TARGET_PUSH`, and the kind is allowed on that channel (§4.1). |
| T-3 | The channel authenticated the source as an endpoint the target profile declares: an authenticated connection to the declared target endpoint, or a push whose signature verified with a key from operator-managed configuration. |
| T-4 | The target profile declares this source **authoritative for this evidence kind**. A source may be authoritative for some kinds only (for example a monitoring system for state reads but not for operation status). |
| T-5 | For a rejection: the target itself produced it, shown by a target application-level rejection code in an authenticated response body (E-2), not by a bare transport status that a proxy, gateway or load balancer can also produce (recovery table §3, T-43). |
| T-6 | Its observation window is consistent (§6.1). |
| T-7 | Its tenant is bound by the channel (C-11). |

`AdvisoryReason` has one member per failed condition: `NOT_ADAPTER_INGESTED` (T-1),
`CHANNEL_NOT_ALLOWED` (T-2), `UNAUTHENTICATED` (T-3), `NOT_AUTHORITATIVE` (T-4),
`NOT_FROM_TARGET` (T-5), `CLOCK_INCONSISTENT` (T-6), `TENANT_UNBOUND` (T-7). All failed conditions
are recorded.

Consequences:

- `AGENT_INTERFACE` and `OTHER` evidence is always `ADVISORY`, whatever it contains.
- Operator statements are not evidence. They are attestations (OUTCOME_SEMANTICS §4.4) and never
  become machine verification (INV-02).
- A target profile declaration is an assumption (OUTCOME_SEMANTICS §1); probes and tests look for
  counterexamples.

## 4. Kinds and assertions

`EvidenceKind` determines the channels it may arrive on, the assertions it may make and which axis
it may affect. Operation-level kinds need operation correlation (§5.1); goal-level kinds need
resource correlation (§5.2).

### 4.1 Kind matrix

| `EvidenceKind` | Level | Allowed channels | Allowed assertions |
| --- | --- | --- | --- |
| `TARGET_RESPONSE` | operation | `TARGET_EXCHANGE` | `ACCEPTED`, `QUEUED`, `APPLIED`, `REJECTED_DEFINITIVE`, `REJECTED_OTHER`, `NO_USABLE_RESPONSE` |
| `DELIVERY_SIGNAL` | operation | `TARGET_QUERY`, `TARGET_PUSH` | `QUEUED`, `DELIVERED`, `EXPIRED` |
| `OPERATION_STATUS` | operation | `TARGET_QUERY`, `TARGET_PUSH` | `APPLIED`, `PENDING`, `CANCELLED_FINAL`, `NEVER_EXECUTED`, `EXPIRED`, `NOT_FOUND` |
| `EFFECT_EVENT` | operation | `TARGET_QUERY`, `TARGET_PUSH` | `EFFECT_OCCURRED` |
| `STATE_READ` | goal | `TARGET_QUERY`, `TARGET_PUSH` | none: carries `state` and optionally `state_version`; the domain computes `GOAL_HOLDS`, `GOAL_NOT_HOLDS` or `GOAL_UNDETERMINED` (E-6) |

A kind arriving on a channel not listed for it is `ADVISORY` (T-2). In particular a write's own
response never counts as a state read, whatever it echoes.

### 4.2 Rules

- **E-1** A `TARGET_RESPONSE` asserts `APPLIED` only if the action definition declares that
  response class as "applied" for this operation (for example a synchronous API's success response).
  Every other success response is `ACCEPTED` (INV-D1, T-41).
- **E-2** `REJECTED_DEFINITIVE` requires capability `DEFINITIVE_REJECTION` and a target
  application-level rejection code, carried in the authenticated response body, that the action
  definition lists as not retained by the target. Every other rejection, including any bare HTTP
  status, is `REJECTED_OTHER`.
- **E-3** `NO_USABLE_RESPONSE` covers timeouts, connection errors, 5xx, 429 and "in progress" or
  "key in use" conflicts. The dispatch path records crashes after the dispatch intent the same way
  (INV-04).
- **E-4** `NOT_FOUND` (the target does not know the key) is not evidence of non-application: a
  queued command may still arrive (recovery table §3).
- **E-5** `NEVER_EXECUTED` means the target states that the operation with this key was not executed
  **and** can no longer be executed (its expiry passed or it was tombstoned). Only a source
  authoritative for `OPERATION_STATUS` under capability `OPERATION_STATUS_QUERY` can assert it.
- **E-6** The goal predicate (`ACTION_CONTRACT.md` §3.1) is three-valued. It gives
  `GOAL_UNDETERMINED` if any compared path is missing, any value read is `UNREPRESENTABLE`, or the
  types differ. The adapter only supplies the state; the predicate is evaluated by the domain, and
  its result is the read's **goal result**.
- **E-7** `EFFECT_OCCURRED` carries `effect_type`; it concerns the action's goal only if
  `effect_type` equals the definition's `EffectGoal.effect_type`. The type limits only goal
  verification (C-8, G-4). For the attempt axes, an operation-correlated `EFFECT_OCCURRED` of any
  type, for a `STATE` or an `EFFECT` action, is applied evidence (C-3): the target reports that it
  executed something under this operation, so the operation cannot be concluded not applied.
- **E-8** A `state_version` is accepted only from a source the profile declares `state_versioned`:
  a target-maintained integer revision counter of the resource that strictly increases with every
  write applied to it and never repeats or goes back. An ETag, a content hash or a timestamp is not a
  `state_version`: equal values would not prove that no write happened in between.

## 5. Correlation

`Correlation` has a `kind` and a `value`.

| `CorrelationKind` | Links to | Established by | `value` |
| --- | --- | --- | --- |
| `REQUEST_BOUND` | one attempt | The evidence is the response on the same exchange as that attempt's write request. | the `attempt_id` |
| `OPERATION_KEY` | one operation (§5.1) | The target reports the operation key, or a target-assigned operation ID, from its own records. A target-assigned ID counts only if it was first received in a `REQUEST_BOUND` response for that operation. | the operation key string as recorded in the dispatch intent (after resolving a target-assigned ID) |
| `RESOURCE_KEY` | the action's goal | The evidence concerns the action's goal resource key (`ACTION_CONTRACT.md` §3.1). | a resource key (`ACTION_CONTRACT.md` §7) |
| `NONE` | nothing | No usable link. | absent |

### 5.1 Operations and attempt correlation

An **operation** is one operation key. Its attempts are the first send under that key and its
`RETRY_SAME_OPERATION_KEY` resends. A `NEW_ATTEMPT` always starts a new operation with a new key
(`ACTION_CONTRACT.md` §8, recovery table §5).

**Attempt record**, one per dispatch intent, immutable:

| Field | Type | Meaning |
| --- | --- | --- |
| `attempt_id` | identifier | Unique. |
| `action_id` | identifier | The action. |
| `attempt_number` | positive integer | Unique per action, increasing (ADR 0004 §5 step 6). |
| `operation_key` | string | `ACTION_CONTRACT.md` §8.1. |
| `intent_at` | runtime time | §6.2. |
| `expires_at` | runtime time or absent | `ACTION_CONTRACT.md` §8.4; equal for all attempts of an operation. |
| `target_request_hash` | `v1:sha256:…` | `ACTION_CONTRACT.md` §6.3; equal for all attempts of an operation. |

The attempt's assessments (delivery, outcome, basis) are recorded separately and append-only
(OUTCOME_SEMANTICS §3). An attempt whose send the worker aborted, with the abort durably recorded
before anything was sent, is assessed `NOT_DISPATCHED` by the dispatch guard (recovery table §5).
An attempt whose intent is recorded but whose send has not started (`STATE_MACHINE.md` §3.3, send
state `INTENT`) is **unsent**: no request of it exists yet, so no evidence can be about it (AA-0).
The evaluation receives the ids of aborted and of unsent attempts as two disjoint sets.

- **C-1** Operation-level evidence needs `REQUEST_BOUND` or `OPERATION_KEY`. With `RESOURCE_KEY` or
  `NONE` it is stored but changes no attempt axis.
- **C-2** `OPERATION_KEY` correlation counts only where the target profile declares
  `operation_key_echo` (the target records and reports the key itself; `ACTION_CONTRACT.md` AC-55).
  A key that merely appears in a payload field the target stores and returns, or in metadata a
  third party can copy, never correlates (INV-A1, T-44).
- **C-3** Evidence that **an operation applied** (`APPLIED`, `EFFECT_OCCURRED` of any `effect_type`), whether
  request-bound to one of its attempts or correlated by its key, applies to every attempt of that
  operation. This relies on the declared `OPERATION_KEY_DEDUP`: the target applies an operation at
  most once.
- **C-4** Evidence that **an attempt did not apply** applies only as follows:
  - request-bound (`REJECTED_DEFINITIVE`): to that attempt only, never to other attempts of the same
    operation;
  - key-correlated (`CANCELLED_FINAL`, `NEVER_EXECUTED`): to every attempt of the operation, but only
    if its observation window starts after the latest moment a request of the operation's latest
    dispatch intent can have reached the target: `observed.earliest > intent_at +
    max_dispatch_latency_ms + max_clock_skew_ms` of that intent (the same bound as the idempotency
    window, `ACTION_CONTRACT.md` §8.2). A request is sent at its send start, which may come up to
    the send cutoff after its intent (`STATE_MACHINE.md` §3.3), so a bound at `intent_at` alone would
    let a cancellation observed between intent and send count for a request sent after it. Earlier
    not-applied evidence says nothing about later resends;
  - expiry (AA-6): to every attempt of the operation, because all of them carry the same deadline
    (`ACTION_CONTRACT.md` AC-46).
- **C-5** Delivery signals apply to the attempt they are request-bound to, or, if key-correlated,
  to the latest attempt of the operation that is neither aborted nor unsent. If the operation has
  no such attempt, a key-correlated delivery signal applies to none.

### 5.2 Goal correlation

- **C-6** `STATE_READ` evidence needs `RESOURCE_KEY` equal to the action's goal resource key
  (`ACTION_CONTRACT.md` §3.1). Reads of the action's other resources are stored but are not goal
  evidence.
- **C-7** Goal evidence never establishes an attempt outcome or attribution. "The value is 5" says
  nothing about who set it (INV-02, OUTCOME_SEMANTICS §3.2).
- **C-8** For an `EFFECT` action, the goal is verified only by operation-correlated evidence that
  the declared effect occurred: `EFFECT_OCCURRED` with the declared `effect_type` (E-7), or
  `OPERATION_STATUS APPLIED` from a profile that declares status `APPLIED` to mean the effect
  completed. A `TARGET_RESPONSE APPLIED` confirms the attempt but does not verify an `EFFECT` goal.
  An uncorrelated occurrence of the same kind of effect never verifies it (OUTCOME_SEMANTICS §2.1).

### 5.3 De-duplication and replay

- **C-9** Pushed evidence with a `source_event_id` already ingested from the same source is stored
  as a duplicate and ignored by evaluation. Pushes without a source event id are evaluated, but C-4's
  time condition still applies to them. "Already ingested" means earlier in ingestion order, never
  earlier `received_at`: the evaluation input lists the evidence in ingestion order (ascending
  evidence watermark, `STATE_MACHINE.md` §4), and among trusted records with the same source and
  `source_event_id` the evaluation keeps the first in that order. Newly ingested evidence therefore
  never replaces a record already used. (A new dispatch intent adds correlation values, so older
  records about the new key join the snapshot; they can only change non-sticky values such as
  delivery or verification, never a recorded conclusion.)
- **C-10** Operation keys are unpredictable and never reused (`ACTION_CONTRACT.md` §8), so a replayed
  genuine message about an old operation cannot correlate with a new one.

### 5.4 Tenant and action

- **C-11** The tenant of evidence comes from the channel: a per-tenant endpoint, credential or
  signing key of the adapter that ingested it. A push channel shared by several tenants must carry a
  per-tenant authentication; otherwise its evidence is `ADVISORY`.
- **C-12** Correlation is looked up only among that tenant's operations and resources. Evidence
  whose correlation value matches nothing of that tenant is stored as uncorrelated; it is never
  matched against other tenants and never becomes visible to them (INV-14).

## 6. Time

### 6.1 Runtime time and observation windows

**Runtime time** is the PostgreSQL server clock, as integer milliseconds. Timestamps that take part
in evaluation (`intent_at`, request start and response arrival, push receipt, `now`) are read from it,
or from a worker clock whose offset to it is measured, with the measurement uncertainty added to both
ends of every interval derived from it (week 13). Timestamps from different worker clocks are never
compared directly.

`ObservationWindow(earliest, latest)` with `earliest ≤ latest ≤ received_at` must contain the moment
the source observed the fact. Each source declares its `read_semantics` in the target profile:
`LIVE` (the source observes the state while serving the request) or `SNAPSHOT` (it may serve a
cached or shadow copy).

| Situation | `earliest` | `latest` |
| --- | --- | --- |
| `TARGET_EXCHANGE` response | request start | response arrival |
| `LIVE` query, no source timestamp | request start | response arrival |
| `LIVE` query, source timestamp `t` | max(request start, `t − skew`) | min(response arrival, `t + skew`) |
| `SNAPSHOT` query or any push, source timestamp `t` | `t − skew` | min(response arrival or `received_at`, `t + skew`) |
| `SNAPSHOT` query or push, no source timestamp | unknown (−∞) | response arrival or `received_at` |

`skew` is the profile's maximum clock skew. A source timestamp `t` is the time the source observed
the data, not the time it produced the response; a source that cannot state that time is treated as
having no timestamp. If `earliest > latest`, the window is inconsistent
(for a `LIVE` source: its timestamp lies outside the request interval by more than `skew`; for any
source: a timestamp in the future). Such evidence is stored with trust `ADVISORY` and reason
`CLOCK_INCONSISTENT` (T-6), and with the window computed as if the source had no timestamp (for a
`LIVE` source request start … response arrival, otherwise unknown … `received_at`), so that every
stored window satisfies `earliest ≤ latest ≤ received_at`. The source timestamp stays in the
stored content. An old timestamp from a `SNAPSHOT` source is not inconsistent; it is
simply old.

### 6.2 Ordering and reference point

- Observation A is **before** B iff `A.latest < B.earliest`.
- A and B **overlap** otherwise. Overlapping observations cannot be ordered.
- `intent_at` of an attempt is a PostgreSQL clock reading taken inside its pre-dispatch transaction
  after the checks and recorded in the dispatch intent (ADR 0004 §5; `ACTION_CONTRACT.md` §8.2). It
  is no later than the commit and the send, and it is defined for every attempt, including one whose
  send crashed or was aborted. The gap between `intent_at` and the send is covered by
  `max_dispatch_latency_ms` and, for reads, by `settle_ms`.
- The **reference point** of an action with at least one dispatched attempt (an attempt not
  `NOT_DISPATCHED`) is
  `max(intent_at of every attempt, confirmation time of every operation that has one) + settle_ms`.
  The **confirmation time** of an operation is the smallest `observed.latest` among the
  applied-evidence records (C-3) that apply to an attempt of that operation which is neither aborted
  nor unsent; an operation without such a record has none. The application happened no later than
  that moment, so a later record that confirms the same operation again adds nothing about when it
  applied and does not move the point (revision 5; before, every such record moved it, see §11).
  This includes applied evidence of an attempt assessed AA-2. Aborted attempts are included through
  their `intent_at`; that only moves the point later. Because the confirmation time is a minimum, a
  newly ingested record with an earlier `observed.latest` moves the point earlier; the point is a
  function of the snapshot and is not stored. With no dispatched attempt the
  reference point is undefined and no read is "after the reference point".
  "Observed after the reference point" means `observed.earliest ≥` the reference point. A read
  taken earlier may show the state before a write applied or propagated (T-42), or before an
  application that was confirmed later.

### 6.3 Freshness

Evidence is **fresh** at evaluation time `now` iff `now − observed.earliest ≤ max_evidence_age_ms`.
With an unknown `earliest`, evidence is never fresh. Freshness applies to state reads only;
operation evidence, including effect events, does not age (an operation confirmed applied stays
applied, an effect that happened stays happened).

## 7. Evaluation

**Valid input.** An evaluation input is refused (the evaluation raises) unless:
- the definition references the profile and `validate_definition(definition, profile)` reports no
  violation (`ACTION_CONTRACT.md` AC-5 and §3);
- for a `StateGoal`, every payload pointer of its goal pairs resolves in the payload;
- attempt ids and numbers are unique and every attempt has the action's id;
- every attempt has `intent_at ≤ now`, and every evidence record `received_at ≤ now`;
- all attempts of an operation carry the same `target_request_hash` and `expires_at`, and
  `expires_at` is present iff the definition has `command_expiry_ms`, and then equals the
  operation's first `intent_at + command_expiry_ms` (AC-46);
- the aborted and unsent id sets are disjoint subsets of the attempt ids; recorded conclusions refer
  to attempts that are neither aborted nor unsent (an attempt may carry both a recorded not-applied
  conclusion and a recorded conflict; it is then AA-2);
- evidence ids are unique.

Whether an input is valid never depends on which evidence records are present, other than their
ids and `received_at`.

Only trusted evidence takes part. Advisory evidence is listed with the action and may set a
"review requested" flag; nothing else.

### 7.1 Attempt assessment

For one attempt, the trusted evidence that applies to it under C-3, C-4 and C-5 gives:

| # | Evidence present (first match wins) | `DeliveryStatus` | `AttemptOutcome` | `AssessmentBasis` |
| --- | --- | --- | --- | --- |
| AA-0 | The attempt is unsent (§5.1). No evidence applies to it, of any kind or correlation, including C-3 and C-4. | `NO_RESPONSE` | `UNKNOWN` | `NO_CONCLUSIVE_EVIDENCE` |
| AA-1 | Dispatch guard proves no send | `NOT_SENT` | `NOT_DISPATCHED` | `DISPATCH_GUARD` |
| AA-2 | The attempt has a recorded conflict (§7.3), or applied evidence (C-3) together with a not-applied conclusion of AA-4…AA-6 or a recorded `CONFIRMED_NOT_APPLIED` (§8 X-1) | as AA-7 | `UNKNOWN` | `CONFLICTING_EVIDENCE` |
| AA-3 | Applied evidence (C-3) | as AA-7, at least `ACKNOWLEDGED` | `CONFIRMED_APPLIED` | `TRUSTED_EVIDENCE` |
| AA-4 | `REJECTED_DEFINITIVE` (E-2) | `REJECTED` | `CONFIRMED_NOT_APPLIED` | `TRUSTED_EVIDENCE` |
| AA-5 | `CANCELLED_FINAL` with capability `TARGET_CANCELLATION` | `CANCELLED` | `CONFIRMED_NOT_APPLIED` | `TRUSTED_EVIDENCE` |
| AA-6 | Capability `COMMAND_EXPIRY`, the operation's deadline has passed (`ACTION_CONTRACT.md` AC-47: `now ≥ expires_at + max_clock_skew_ms`), **and** effect-absent evidence (below) for the operation with `observed.earliest > expires_at + max_clock_skew_ms`. An `EXPIRED` signal is neither required nor sufficient. | `EXPIRED` | `CONFIRMED_NOT_APPLIED` | `TRUSTED_EVIDENCE` |
| AA-RECORDED | A recorded `CONFIRMED_NOT_APPLIED` (§7.3) and none of AA-4…AA-6 matches now | the recorded delivery value | `CONFIRMED_NOT_APPLIED` | `TRUSTED_EVIDENCE` |
| AA-7 | Anything else | latest delivery signal, else `NO_RESPONSE` | `UNKNOWN` | `NO_CONCLUSIVE_EVIDENCE` |

AA-4, AA-5 and AA-6 are exactly recovery table §3 items 1, 2 and 3.

AA-0 is conservative: an unsent attempt may still be sent, so it counts as `UNKNOWN`, like any
attempt between its intent and its first response (recovery table §5). Its `intent_at` still counts
as a dispatch intent wherever this model uses one (C-4 "latest dispatch intent", the expiry
baseline, the first dispatch and the reference point of §6.2), because those uses only make a
conclusion harder to reach. An unsent attempt never carries a recorded `CONFIRMED_NOT_APPLIED`
(§7.3); an input that says so is invalid. Applied evidence of its operation still confirms the
operation's other, sent attempts (C-3).

**Effect-absent evidence** (AA-6) for an operation is one of:

- `OPERATION_STATUS NEVER_EXECUTED` for the operation's key (E-5); or
- only for a `STATE` action whose definition declares `write_bumps_state_version`
  (`ACTION_CONTRACT.md` §3, AC-60): two trusted `STATE_READ` records of the goal resource key with a
  `state_version` (E-8), **from the same source** (equal `source_id`; two sources may keep
  different counters), a **baseline** with `observed.latest <` the operation's first `intent_at`
  and a **later** read observed after the deadline as above, with equal versions. The counter
  strictly increases with every applied write, so equal values prove that no write, ours or
  foreign, applied in between.

`EFFECT` actions can use only `NEVER_EXECUTED`: an effect (a reboot, a sent message) need not
change any state version. A goal result (`GOAL_NOT_HOLDS`) is **never** effect-absent evidence: the
write may have applied and been overwritten, applied partly, or been normalized by the target.
Without one of the two kinds above, AA-6 cannot be satisfied and the attempt stays `UNKNOWN`.

Every condition of AA-6 stays true once it holds: the deadline does not "un-pass", and the
observations are fixed. AA-6 therefore needs no freshness.

**Delivery value.** "Latest delivery signal" is the delivery value of the latest trusted delivery
evidence that applies to the attempt, by §6.2 order, where `TARGET_RESPONSE ACCEPTED` and `QUEUED`,
`DELIVERY_SIGNAL QUEUED` and `DELIVERED`, and `OPERATION_STATUS PENDING` (as `QUEUED`) count as
delivery signals. Between overlapping signals the more advanced one in the order `NO_RESPONSE` <
`ACKNOWLEDGED` < `QUEUED` < `DELIVERED` wins. `REJECTED`, `CANCELLED` and `EXPIRED` are set only by
AA-4 … AA-6; `DELIVERY_SIGNAL EXPIRED` and `OPERATION_STATUS EXPIRED` are stored but do not change
the delivery value.

**Recorded conclusions.** An attempt whose earlier recorded assessment was `CONFIRMED_NOT_APPLIED`
keeps that not-applied conclusion as an input: AA-2 treats it as present in every later
evaluation. Later applied evidence therefore gives `CONFLICTING_EVIDENCE` (X-1), never a plain
`CONFIRMED_APPLIED` that would hide a wrong earlier conclusion and the write that followed it.

### 7.2 Goal verification

Consider the trusted goal evidence (C-6, C-8) of the action. Rows are evaluated in order; the
first match wins.

**Latest reads.** For a set S of state reads, the **latest reads** are the maximal elements of S
under §6.2 order: the reads r in S such that no read in S is after r. Latest reads pairwise overlap.
Reads with goal result `GOAL_UNDETERMINED` are members of S like any other; they are never filtered
out before the latest reads are taken. Two sets are used:

- **pre-dispatch set**: fresh reads with `observed.latest <` the earliest `intent_at` of a
  dispatched attempt, or all fresh reads while no attempt is dispatched;
- **post-reference set**: fresh reads observed after the reference point (§6.2), empty while it is
  undefined.

| # | Condition | `GoalVerification` |
| --- | --- | --- |
| G-1 | The goal is not verifiable: no capability and authoritative source for it (OUTCOME_SEMANTICS §2.3, `ACTION_CONTRACT.md` AC-56) | `UNVERIFIABLE` |
| G-2 | A contradiction X-1 (`EFFECT` only) or X-2 exists, or a `DISPUTED` verification was recorded earlier (§7.3) | `DISPUTED` |
| G-3 | No write was dispatched; `STATE` action; the pre-dispatch set is non-empty and every one of its latest reads is `GOAL_HOLDS` | `ALREADY_SATISFIED` |
| G-4 | `EFFECT` action; an attempt is `CONFIRMED_APPLIED` and C-8 evidence correlated to **that attempt's operation** exists (OUTCOME_SEMANTICS §4.2, §4.3) | `VERIFIED` |
| G-5 | `STATE` action; a write was dispatched; the post-reference set is non-empty and every one of its latest reads is `GOAL_HOLDS` | `VERIFIED` |
| G-6 | `STATE` action; a write was dispatched; the post-reference set is non-empty and every one of its latest reads is `GOAL_NOT_HOLDS` | `NOT_SATISFIED` |
| G-7 | A write was dispatched and some trusted goal evidence exists, but none qualifies above (stale, a latest read `GOAL_UNDETERMINED`, before the reference point, or a pre-dispatch read) | `INCONCLUSIVE` |
| G-8 | Otherwise | `NOT_CHECKED` |

"A write was dispatched" means history ≠ `NO_WRITE_DISPATCHED` (OUTCOME_SEMANTICS V-11).

Notes:

- G-3 is evaluated in the pre-dispatch transaction (ADR 0004 §5) at decision time `now`. If any
  latest pre-dispatch read is `GOAL_NOT_HOLDS` or `GOAL_UNDETERMINED`, verification stays
  `NOT_CHECKED` and dispatch proceeds as decided by `write_permitted`.
- Latest reads that disagree between `GOAL_HOLDS` and `GOAL_NOT_HOLDS` overlap, so they are an X-2
  contradiction and G-2 has already matched. A latest read `GOAL_UNDETERMINED` next to a `GOAL_HOLDS`
  one is not a contradiction; it blocks G-3 and G-5 (a resource that may have disappeared is not
  verified).
- G-4 needs no freshness: the effect happened.
- For G-5 and G-6, ordered reads that disagree show a change of state, not a contradiction
  (unmanaged writers, T-45); only the latest reads count.
- Advisory evidence never moves verification away from `NOT_CHECKED` (G-7 counts trusted evidence
  only).

### 7.3 Recording and sealing

- Each evaluation that changes an attempt assessment or the verification is recorded, with `now`
  and the evidence ids it used: per attempt, the records that decided its row; for the
  verification, the records that decided its G row (the latest reads for G-3, G-5 and G-6, the
  effect records for G-4, the contradicting pair for an X-2 found now, the goal evidence considered
  for G-7; none for G-1, G-8 or a dispute taken from the recorded input). Evaluation is a fold: its inputs are the evidence **and** the
  earlier recorded conclusions.
- Three recorded conclusions are sticky inputs: an attempt's `CONFIRMED_NOT_APPLIED` (§7.1,
  AA-RECORDED), an attempt's conflict (basis `CONFLICTING_EVIDENCE`, X-1; it stays AA-2) and a
  `DISPUTED` verification (G-2). Conditions that depend on time, such as the
  freshness of the two reads in X-2, are judged once, at the evaluation that records the
  conclusion. A later evaluation, whatever triggers it and however much time has passed, starts from
  them. In v0.1 a recorded dispute is never cleared; the only exit is operator closure
  (`STATE_MACHINE.md` §6).
- Other verification values are derived again at each evaluation from the evidence. A `VERIFIED`
  whose reads have gone stale becomes `INCONCLUSIVE`, which is the safe direction.
- Before a `STATE` action is sealed as `VERIFIED` (OUTCOME_SEMANTICS §5.4), the verification is
  evaluated once more at sealing time. If G-5 no longer holds because its reads are no longer fresh,
  the action is not sealed; the workflow takes a new read first. A `VERIFIED` `EFFECT` action (G-4)
  needs no re-check.

## 8. Contradiction

Two trusted records **contradict** when both cannot be true:

| # | Contradiction | Result |
| --- | --- | --- |
| X-1 | For the same attempt: applied evidence (C-3) and a not-applied conclusion (AA-4 … AA-6), in any arrival order. | Attempt outcome `UNKNOWN`, basis `CONFLICTING_EVIDENCE` (OUTCOME_SEMANTICS A-5); action resolution `DISPUTED` (OUTCOME_SEMANTICS R5). |
| X-2 | For the same goal: two reads, fresh at the evaluation that records the contradiction, that overlap in time and disagree (`GOAL_HOLDS` against `GOAL_NOT_HOLDS`), both in the pre-dispatch set or both in the post-reference set (§7.2). | `GoalVerification = DISPUTED`, recorded and sticky (§7.3). Before a dispatch, no dispatch is decided on it. |

Not contradictions:

- Ordered goal observations that disagree (a state change).
- `GOAL_UNDETERMINED` against either value.
- `GOAL_NOT_HOLDS` after `CONFIRMED_APPLIED` (resolution `APPLIED_GOAL_NOT_MET`).
- Delivery signals that differ (`ACCEPTED`, then `QUEUED`, then `DELIVERED`).
- Advisory evidence disagreeing with trusted evidence (it may request review).

Known conservative case: an operation applied through one attempt, and a later same-key resend got
a request-bound `REJECTED_DEFINITIVE` (for example after a permission was revoked). C-3 gives the
resend the applied evidence and AA-4 gives it a not-applied conclusion, so X-1 makes the action
`DISPUTED` although both can be true. This is accepted in v0.1: it stops writing and asks for an
operator, and it is rare because a resend happens only while the first outcome is unknown.

A contradiction does not clear by itself (§7.3). In v0.1 a disputed action that is not sealed
never returns to `OPEN` or `IN_DOUBT`; it ends only by operator closure (`STATE_MACHINE.md` §6).
After sealing, contradicting evidence only sets `post_close_dispute` (OUTCOME_SEMANTICS §5.4,
`STATE_MACHINE.md` §9).

## 9. Relation to other contracts

| Contract | Relation |
| --- | --- |
| `OUTCOME_SEMANTICS.md` | §7.1 produces the attempt axes, §7.2 produces `GoalVerification`. Attribution, write permission, resolution and sealing are defined there. |
| `RECOVERY_DECISION_TABLE.md` | §3 is the only source of `CONFIRMED_NOT_APPLIED`; AA-4 … AA-6 implement it, with "effect absent" defined in §7.1 here. |
| `ACTION_CONTRACT.md` | Declares response classes that mean "applied" (E-1), definitive rejection codes (E-2), the goal predicate and goal resource (E-6, C-6), `effect_type` (E-7), `settle_ms` and `max_evidence_age_ms` (used in §6.2 and §6.3 here), `write_bumps_state_version` and command expiry (used in §7.1 here), operation keys (its §8.1; used in §5.1 here). |
| Target profile | Declares sources, their authoritative kinds and `read_semantics` (T-4, §6.1), endpoints and keys (T-3, C-11), capabilities, `operation_key_echo` (C-2), `state_versioned` (E-8) and `skew`. |
| `THREAT_MODEL.md` | Addresses T-06, T-40, T-41, T-42, T-43, T-44; T-45 remains a limit. |

## 10. Implementation split and tests

- **Week 2:** domain types for §2–§6 (evidence record, `StateValue`, attempt record, correlation)
  and their construction checks: `AGENT_INTERFACE` and `OTHER` ⇒ `ADVISORY`; `advisory_reasons`
  empty iff `TRUSTED`; `tenant_id` absent iff `TENANT_UNBOUND`; kind × channel × assertion per §4.1; `assertion` absent iff `STATE_READ`;
  `state` and `state_version` only for `STATE_READ`; `effect_type` present iff `EFFECT_EVENT`;
  correlation `value` type per §5; `earliest ≤ latest ≤ received_at`.
- **Week 3:** pure evaluation functions for §6.2, §6.3, §7 and §8, tested by enumeration over kind ×
  channel × assertion × trust × correlation and by property tests:
  - Advisory evidence never changes any axis (INV-12).
  - No goal evidence produces `CONFIRMED_APPLIED` or `ATTRIBUTED` (C-7).
  - Not-applied conclusions only through AA-4 … AA-6 (INV-04); `GOAL_NOT_HOLDS` alone never yields
    `CONFIRMED_NOT_APPLIED`.
  - Not-applied evidence observed before an attempt's `intent_at`, or request-bound to another
    attempt, never changes that attempt (C-4); replayed pushes change nothing (C-9).
  - Adding a contradicting trusted record never moves an outcome from `UNKNOWN` to a confirmed
    value (X-1); arrival order does not change the result.
  - Stale reads, reads before the reference point and write responses never produce `VERIFIED`,
    `NOT_SATISFIED` or `ALREADY_SATISFIED` (INV-01).
  - G-3, G-5 and G-6 use only the latest reads; a newer `GOAL_UNDETERMINED` read blocks
    `VERIFIED` and `ALREADY_SATISFIED`.
  - With no dispatched attempt, no read is after the reference point (G-5, G-6 never match).
  - A recorded `CONFIRMED_NOT_APPLIED` or `DISPUTED` survives any later evaluation sequence,
    including ones after the reads have gone stale (§7.3).
  - AA-6: never with a `state_version` path for `EFFECT` or without `write_bumps_state_version`;
    never before `expires_at + max_clock_skew_ms`.
  - An `EFFECT` goal is never verified by uncorrelated evidence, by a `TARGET_RESPONSE`, or by an
    event of another `effect_type` (C-8).
  - An unsent attempt (AA-0) is always `NO_RESPONSE` / `UNKNOWN` / `NO_CONCLUSIVE_EVIDENCE`, and
    adding any evidence correlated to it or to its operation never changes that.
- **Week 13:** adapters, per-target evidence kinds, signature verification, clock offset
  measurement, late evidence.

## 11. Open points

- **Evidence about an aborted operation.** Trusted applied evidence correlated to an operation whose
  attempts are all aborted contradicts the dispatch guard. Today it changes no attempt (AA-1) and
  leaves the verification at most `INCONCLUSIVE` (G-7); applied evidence request-bound to an aborted
  attempt whose operation has a sent attempt confirms that sent attempt (C-3), which is the
  conservative direction. Whether the first case becomes a contradiction that blocks writing and
  sealing is decided in week 13 together with `STATE_MACHINE.md` §13; the dispatch-guard protocol
  (`STATE_MACHINE.md` §3.3) is tested by the week 11 crash tests.
- ~~The reference point can run away~~ (closed in revision 5). Every applied-evidence record moved
  the reference point, also one that only repeated what was already confirmed. A caller that asked for
  the operation status in each round and then read from a `SNAPSHOT` source whose lag exceeded its wait
  never got a read that counted, so the action was never verified (safe, not live). Found in the week 5
  lab; the week 5 driver stepped around it by not asking once a `STATE` action was confirmed applied.
  Decision: an operation enters the reference point through its earliest confirmation only (§6.2), and
  the lab driver asks in every round (`SIMULATED_FAULTS.md` §7, revision 2).
- **Delivery-signal timing.** C-5 has no time condition: a key-correlated delivery signal observed
  before the latest resend's `intent_at` is credited to that resend. It changes only
  `DeliveryStatus`, never an outcome; week 13.
- **Duplicate across trust levels.** C-9 de-duplicates among trusted records of the action's
  tenant; an advisory first copy does not suppress a later trusted copy from the same source. Trust
  is fixed per source (§3.2), so this needs a source whose trust changed; week 13.
- ~~How a disputed action that is not sealed is resolved~~: decided in `STATE_MACHINE.md` §6
  (never cleared in v0.1; operator closure only).
- Clock offset measurement and monitoring per worker and target: week 13.
- Retention and redaction of evidence content: week 7 (audit/redaction schema).
