# Action contract

Status: draft, revision 3 (2026-12-08, week 2). Defines the versioned action definition, the
target profile it relies on, the canonical value model, canonical serialization and hashing
(`v1:sha256:`), canonical resource keys, operation keys, the idempotency window, command expiry and
the attempt budget.

Revision 3 (2026-12-08) applies a verification review of revision 2: a state goal names its one
goal resource and tags each source as a payload path or a constant; the definition declares whether
its write changes the resource's state version and its command expiry; the profile's source
declarations are typed; every hashed union is tagged; structure vectors for `definition_hash`,
`request_hash` and a principal; `max_dispatch_latency_ms` is measured from `intent_at`; operation
correlation by key requires `operation_key_echo` for every capability that needs it.

Revision 2 (2026-12-07) applies an independent review of revision 1: operation keys are generated
by the runtime and never reused; resource kinds and the adapter's addressing are fixed by the target
profile; the approval scope and request-key scope include the action and the full principal chain;
the canonical encoding of every hashed structure is specified; the idempotency window has one exact
formula; more rejection vectors.

Semantics of the declared axes are in [`OUTCOME_SEMANTICS.md`](OUTCOME_SEMANTICS.md) §2; evidence
parameters are used by [`EVIDENCE_MODEL.md`](EVIDENCE_MODEL.md); coordination by resource key is
[ADR 0004](../adr/0004-concurrency-and-resource-reservation.md).

## 1. Concepts

| Concept | Written by | Meaning |
| --- | --- | --- |
| **Action definition** | action author (trusted) | What an action of this type writes, how it may be retried, how its goal is verified. Versioned and immutable. |
| **Target profile** | adapter author (trusted) | What the target guarantees: capabilities, resource kinds, evidence sources, clock skew, deduplication window. Versioned and immutable. |
| **Action request** | client (agent or user) | A definition reference, a payload and a request key. Untrusted until admitted. |
| **Admitted request** | runtime | The immutable stored request with its canonical hashes and resource keys. |

Declared values in definitions and profiles are assumptions (OUTCOME_SEMANTICS §1). Agents never
supply or change them; an agent picks a definition by id and version and supplies a payload.

## 2. Identity and versioning

- **AC-1** A definition is identified by `(definition_id, version)`. `definition_id` matches
  `[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+` (for example `device.set_config`); `version` is a positive
  integer. A target profile is identified the same way by `(profile_id, version)`.
- **AC-2** A registered definition or profile is never changed. Any change, including a single
  evidence parameter, is a new version.
- **AC-3** Registration stores `definition_hash` (§6.3). An admitted request records
  `(definition_id, version, definition_hash)` and is executed with exactly that definition for its
  whole life, including after newer versions exist.
- **AC-4** A version can be deprecated: new admissions are refused, actions in flight continue.
  A version is never deleted while any action references it.
- **AC-5** A definition references exactly one target profile version.

## 3. Action definition

| Field | Type | Meaning |
| --- | --- | --- |
| `definition_id`, `version` | §2 | Identity. |
| `description` | string | For people; not part of any decision and not hashed. |
| `action_kind` | `ActionKind` | `STATE` or `EFFECT` (OUTCOME_SEMANTICS §2.1). |
| `retry_safety` | `RetrySafety` | OUTCOME_SEMANTICS §2.2. |
| `target_profile` | `ProfileRef(profile_id, version)` | §4. |
| `payload_schema_hash` | `v1:sha256:…` | Hash (kind `payload_schema`) of the JSON Schema document that validates the payload at the boundary. The schema is stored by content; changing it is a new definition version. Not used inside the domain. |
| `resources` | non-empty list of `ResourceTemplate` | §7. |
| `goal` | `StateGoal` or `EffectGoal` | §3.1. |
| `applied_response_classes` | set of strings | Target response classes that mean "applied" (EVIDENCE_MODEL E-1). Empty by default: every success is "accepted". |
| `definitive_rejection_codes` | set of strings | Target application-level rejection codes the target guarantees not to retain (EVIDENCE_MODEL E-2). |
| `attempt_budget` | positive integer | Maximum number of dispatched attempts (§8.3). |
| `settle_ms` | integer ≥ 0, **required** | Delay after the reference point before a state read counts (EVIDENCE_MODEL §6.2). No default: the author states it, even if 0. |
| `max_evidence_age_ms` | integer > 0 | Freshness bound for goal evidence (EVIDENCE_MODEL §6.3). |
| `max_dispatch_latency_ms` | integer > 0 | Upper bound from an attempt's `intent_at` to the arrival of its send at the target (§8.2). |
| `write_bumps_state_version` | boolean | `STATE` only: every application of this action's write increments the `state_version` of the goal resource (EVIDENCE_MODEL §7.1). `false` for `EFFECT`. |
| `command_expiry_ms` | integer > 0, or absent | Present only with capability `COMMAND_EXPIRY`: each operation carries a deadline `expires_at` (§8.4). |

All durations are integer milliseconds. Set-valued fields are always present (possibly empty);
only fields marked "or absent" are optional. Payload paths are JSON Pointers (RFC 6901). Approval
requirements (week 10), reconciliation deadlines (week 18) and intent equivalence rules (week 14) are
added in later revisions as new fields; a definition without them gets the safe default of the week
that introduces them.

### 3.1 Goal

`StateGoal` (for `STATE`) has:

- `resource`: one `ResourceTemplate` of the definition's `resources` (§7). Its canonical key is the
  action's **goal resource key**. Every state read and every `state_version` concerns this resource
  (EVIDENCE_MODEL C-6). Other resources of the action are reserved (ADR 0004) but not verified.
- `pairs`: a non-empty, ordered list of `GoalPair(state_path, source)`. `state_path` is a JSON
  Pointer into the state of the goal resource. `source` is a tagged `GoalSource`: either
  `PayloadSource(payload_path)`, the value at that payload path, or `ConstantSource(constant)`, a
  canonical value (§5). The tag, not the content, says which: the constant string `"/a"` and the
  payload path `/a` are different sources.

For one state read of the goal resource the predicate gives:

- `GOAL_UNDETERMINED` if any `state_path` is missing from the state, any value read is outside the
  value model (§5, for example a float), or the two values have different JSON types;
- otherwise `GOAL_HOLDS` iff, for every pair, the canonical serializations (§6.1) of the value at
  `state_path` and the value given by `source` are equal; else `GOAL_NOT_HOLDS`.

A `PayloadSource` path always exists in an admitted payload (AC-57 and boundary validation).

v0.1 has no other comparators. A target that normalizes values (case, number formatting) needs a
goal written in the target's normalized form; otherwise its goals end `NOT_SATISFIED` or
`APPLIED_GOAL_NOT_MET`, never in a retry (EVIDENCE_MODEL AA-6).

`EffectGoal` (for `EFFECT`): an `effect_type` string matching `[a-z][a-z0-9_.-]*`. The goal is an
`EFFECT_OCCURRED` of that type correlated with an operation of this action (EVIDENCE_MODEL C-8).

## 4. Target profile

| Field | Type | Meaning |
| --- | --- | --- |
| `profile_id`, `version` | §2 | Identity. |
| `adapter_id`, `adapter_version` | string, positive integer | The adapter implementation this profile is written for. |
| `capabilities` | set of `TargetCapability` | OUTCOME_SEMANTICS §2.3. |
| `resource_kinds` | list of `ResourceKind` | Per kind: `name` (matches `[a-z][a-z0-9_.-]*`) and `id_case` (`SENSITIVE` or `ASCII_INSENSITIVE`). §7. |
| `sources` | list of `SourceDeclaration` | Below. `source_id` values are unique within the profile. |
| `max_clock_skew_ms` | integer ≥ 0 | EVIDENCE_MODEL §6.1; also the margin of §8.2. |
| `max_transit_ms` | integer ≥ 0 | Upper bound from the start of a send to its arrival at the target (§8.2). |
| `dedup_window_ms` | integer > 0, or absent | Length of the target's deduplication window. Present iff `OPERATION_KEY_DEDUP`. |
| `operation_key_echo` | boolean | The target records operation keys and reports them itself (EVIDENCE_MODEL C-2). |
| `status_applied_means_effect` | boolean | An `OPERATION_STATUS APPLIED` means the effect completed (EVIDENCE_MODEL C-8). |

`SourceDeclaration`:

| Field | Type | Meaning |
| --- | --- | --- |
| `source_id` | string matching `[a-z][a-z0-9_.-]*` | Identity within the profile (EVIDENCE_MODEL §3.1). `agent`, `operator` and `unknown` are reserved. |
| `endpoint` | string | Opaque identity of the authenticated endpoint (for example a URL or a certificate subject) that T-3 checks. |
| `verification_key_ref` | string, or absent | Reference to an operator-managed key for push signatures (T-3). Required iff the source pushes. |
| `pushes` | boolean | The source delivers evidence on `TARGET_PUSH`. |
| `tenant_binding` | `TenantBinding`: `ENDPOINT`, `CREDENTIAL`, `SIGNING_KEY` | How the channel identifies the tenant (EVIDENCE_MODEL C-11): a per-tenant endpoint, credential or signing key. |
| `authoritative_for` | non-empty set of `EvidenceKind` | The kinds this source is authoritative for (T-4). |
| `read_semantics` | `ReadSemantics`: `LIVE`, `SNAPSHOT` | EVIDENCE_MODEL §6.1. |
| `state_versioned` | boolean | Its state reads carry a `state_version` as defined in EVIDENCE_MODEL E-8. |

## 5. Canonical value model (v1)

Payloads, constants in goals, state values compared by goals, and every structure that is hashed use
only these values:

| Value | Rule |
| --- | --- |
| null | `null`. Distinct from an absent object member. |
| boolean | `true`, `false`. Never equal to an integer. |
| integer | In the range −(2⁵³ − 1) … 2⁵³ − 1. Larger integers travel as strings. |
| string | Valid Unicode (no lone surrogates), in Normalization Form C. |
| array | Ordered list of values. |
| object | Members with unique string keys; keys follow the string rule. |

Rejected at the boundary, with a reason code, never silently changed:

- **AC-10** Any number with a fraction or exponent (`1.0`, `2.5`, `1e3`). Decimal amounts travel as
  strings in a format the payload schema declares.
- **AC-11** Integers outside the range above.
- **AC-12** Strings or keys that are not in NFC. The runtime does not normalize: what is hashed must
  be what is sent.
- **AC-13** Duplicate object keys, lone surrogates, non-JSON values.

The JSON number `-0` parses as the integer 0.

NFC checks use the Unicode database of the Python runtime. Normalization of assigned characters is
stable across Unicode versions, but a string containing a code point unassigned in one version can
be judged differently by another. The runtime and workers therefore run the same Python minor
version, and the Unicode version (`unicodedata.unidata_version`) is reported in health output.

## 6. Canonical serialization and hashing (v1)

### 6.1 Serialization

Canonical bytes are the UTF-8 encoding of the value written as follows. This is the RFC 8785
(JCS) output for the value model of §5, which contains no floating-point numbers.

1. No whitespace anywhere.
2. Object members sorted by key, comparing keys as sequences of **UTF-16 code units** (RFC 8785
   §3.2.3). This differs from code point order for characters outside the Basic Multilingual Plane.
3. Integers in shortest decimal form: no leading zeros, no plus sign, `0` for zero.
4. Strings in double quotes. Escape `"` as `\"`, `\` as `\\`, U+0008 `\b`, U+0009 `\t`, U+000A
   `\n`, U+000C `\f`, U+000D `\r`, other characters below U+0020 as `\u00XX` with lowercase hex.
   Every other character, including non-ASCII, is written as itself.
5. `true`, `false`, `null` as literals.

### 6.2 Hash

`hash(kind, value) = "v1:sha256:" + lowercase hex(SHA-256(canonical bytes of
{"kind": kind, "value": value}))`.

The `kind` wrapper separates domains: a payload and an approval scope with the same content never
have the same hash.

- **AC-20** Hashes are compared as whole strings. Hashes with different version prefixes are never
  equal; comparing them is a mismatch (for a request key: a conflict).
- **AC-21** A future `v2` changes the prefix. Stored `v1` hashes are never recomputed in place.

### 6.3 Encoding of hashed structures

Every structure is first mapped to a canonical value (§5), then hashed:

- dataclass-like records → objects whose keys are the field names of this document;
- enum members → their member name as a string (`"STATE"`);
- booleans and integers → themselves; durations are integer milliseconds;
- sets → arrays sorted by the canonical bytes of their elements (bytewise); an empty set is `[]`,
  never omitted;
- lists whose order carries no meaning (`sources`, `resource_kinds`, `resources`, `resource_keys`)
  → sorted the same way; lists whose order is meaningful (`StateGoal.pairs`) keep their order;
- absent optional fields → the member is omitted (not `null`);
- `ProfileRef` → `{"profile_id", "version"}`;
- `ResourceTemplate` → `{"resource_kind", "id_path"}`;
- `goal` → `{"type": "STATE", "resource", "pairs"}` or `{"type": "EFFECT", "effect_type"}`;
- `GoalPair` → `{"state_path", "source"}`; `GoalSource` → `{"payload_path": path}` or
  `{"constant": value}` (exactly one member);
- a resource key → `{"tenant_id", "resource_kind", "resource_id"}`;
- a principal → `{"kind", "id", "tenant", "subject", "acting_for"}` with `acting_for` the nested
  principal or omitted (ADR 0003).

| Hash | `kind` | `value` |
| --- | --- | --- |
| `payload_hash` | `request_payload` | The payload. |
| `payload_schema_hash` | `payload_schema` | The JSON Schema document. |
| `definition_hash` | `action_definition` | The definition (§3), `description` excluded. |
| `profile_hash` | `target_profile` | The profile (§4). |
| `request_hash` | `admitted_request` | `{"definition_id", "definition_version", "definition_hash", "tenant_id", "resource_keys", "payload_hash"}`. |
| `target_request_hash` | `target_request` | `{"adapter_id", "adapter_version", "operation_key", "rendering"}`, where `rendering` is the adapter's canonical value for the request it sends. Recorded in the dispatch intent; a `RETRY_SAME_OPERATION_KEY` resend must have the same hash. |
| `content_hash` | `evidence_content` | `{"media_type", "sha256"}`, where `sha256` is the lowercase hex SHA-256 of the raw received bytes (EVIDENCE_MODEL §2). |

**Request-key scope.** A request key is scoped by `(tenant_id, requesting principal, request key)`
(ADR 0003, ADR 0004 §3), where the requesting principal is the full principal value including its
`acting_for` chain. The same agent acting for two users has two scopes. Within one scope, the same
key with a different `request_hash` is a conflict (INV-08).

**Approval scope** (fixed now, implemented in week 10): `approval_scope_hash` has kind
`approval_scope` and includes at least `action_id`, `request_hash` and the requesting principal with
its full chain. An approval therefore never matches another action, even an identical request
submitted again under another key (INV-10).

### 6.4 Golden vectors

The canonical text below is exact (UTF-8, no trailing newline). Implementations must reproduce
both the bytes and the hash; tests read these vectors from this table. The input of each vector is
the JSON text in the Input column (ASCII, with `\u` escapes), parsed by the boundary parser.

| # | Input (JSON text) | Canonical text of `{"kind": "request_payload", "value": input}` | Hash |
| --- | --- | --- | --- |
| GV-1 | `{"b":2,"a":1}` | `{"kind":"request_payload","value":{"a":1,"b":2}}` | `v1:sha256:cf62be5235fbdfb42d02e96d48b7a054c6e193f14945eafcb166d5c7fd3eea32` |
| GV-2 | `{"s":"\u00e9\n\"x\"\u001f"}` | `{"kind":"request_payload","value":{"s":"é\n\"x\"\u001f"}}` | `v1:sha256:463452af4c0e2334149c1f87b2701b8b0d336b5a2fdf71af8e272f88eb4e29eb` |
| GV-3 | `{"\ufb01":2,"\ud83d\ude00":1}` | `{"kind":"request_payload","value":{"😀":1,"ﬁ":2}}` | `v1:sha256:3bf7d1ab89b618d4ddf5d3a66e15c9d09943a0cea28369c843c9cff2a49ea2fb` |
| GV-4 | `{"a":null}` | `{"kind":"request_payload","value":{"a":null}}` | `v1:sha256:4b61dd9039c3ced0f77e9b9b16f2c7210baa92a7642b38048f77541e3a679438` |
| GV-5 | `{}` | `{"kind":"request_payload","value":{}}` | `v1:sha256:2382f9982bf30dee325ca52e41ee8f4e3b8d80bada0b92e2954ddde94ad1399a` |
| GV-6 | `{"n":{"\u00e4":9007199254740991,"z":0},"list":[3,-7,true,false,null,"2.50"],"device":"dev-1"}` | `{"kind":"request_payload","value":{"device":"dev-1","list":[3,-7,true,false,null,"2.50"],"n":{"z":0,"ä":9007199254740991}}}` | `v1:sha256:2db67f0a786ba29f2806a36b8e51e69380ad136d2411b9a6bea9a75b7a391a45` |
| GV-7 | `{"n":-9007199254740991}` | `{"kind":"request_payload","value":{"n":-9007199254740991}}` | `v1:sha256:98afe4d9702fddee530bfd432d38dd6571957f21d64f26a96700f9b9d67fa171` |

GV-3 checks UTF-16 ordering (code point order would put ﬁ first). GV-4 and GV-5 differ: null is not
absence.

**Structure vectors** check §6.3. The structures are given here; the canonical text and hash are
exact.

- **SV-1** `payload_schema_hash` of the schema `{"type":"object"}`:
  `v1:sha256:bf1f65e336da56681e6753f26695ed088ed18648c4cf0bc9a6c26f48c8430dac`.
- **SV-2** `definition_hash` of the definition `device.set_config` version 1: `STATE`,
  `IDEMPOTENT_WITH_KEY`, profile `acme.device` version 1, payload schema SV-1, one resource
  (kind `device`, id path `/device`) which is also the goal resource, goal pairs
  (`/config/mode` ← payload path `/mode`) then (`/config/locked` ← constant `false`), no applied
  response classes, rejection code `SCHEMA_INVALID`, budget 3, `settle_ms` 2000,
  `max_evidence_age_ms` 60000, `max_dispatch_latency_ms` 5000, `write_bumps_state_version` true,
  no `command_expiry_ms`, description not hashed.

  ```text
  {"kind":"action_definition","value":{"action_kind":"STATE","applied_response_classes":[],"attempt_budget":3,"definition_id":"device.set_config","definitive_rejection_codes":["SCHEMA_INVALID"],"goal":{"pairs":[{"source":{"payload_path":"/mode"},"state_path":"/config/mode"},{"source":{"constant":false},"state_path":"/config/locked"}],"resource":{"id_path":"/device","resource_kind":"device"},"type":"STATE"},"max_dispatch_latency_ms":5000,"max_evidence_age_ms":60000,"payload_schema_hash":"v1:sha256:bf1f65e336da56681e6753f26695ed088ed18648c4cf0bc9a6c26f48c8430dac","resources":[{"id_path":"/device","resource_kind":"device"}],"retry_safety":"IDEMPOTENT_WITH_KEY","settle_ms":2000,"target_profile":{"profile_id":"acme.device","version":1},"version":1,"write_bumps_state_version":true}}
  ```

  Hash: `v1:sha256:d4b05b78db4fe46b0606fc8565ce750721ef709104b7279589db9b2c05ccc539`.
- **SV-3** `request_hash` for SV-2, tenant `t-1`, payload `{"device":"dev-1","mode":"eco"}`
  (`payload_hash` `v1:sha256:f1833bb76c66ae13d3dca7b7dd218b674ed3a7caeacdb7c8cb4ca8f995ff467e`):

  ```text
  {"kind":"admitted_request","value":{"definition_hash":"v1:sha256:d4b05b78db4fe46b0606fc8565ce750721ef709104b7279589db9b2c05ccc539","definition_id":"device.set_config","definition_version":1,"payload_hash":"v1:sha256:f1833bb76c66ae13d3dca7b7dd218b674ed3a7caeacdb7c8cb4ca8f995ff467e","resource_keys":[{"resource_id":"dev-1","resource_kind":"device","tenant_id":"t-1"}],"tenant_id":"t-1"}}
  ```

  Hash: `v1:sha256:8431333baf13da8cc7afc426fc619674caa2536f17acacf63a729163476ca17d`.
- **SV-4** Canonical value of the principal `AGENT` `agent-7` (tenant `t-1`, subject `svc-agent-7`)
  acting for `USER` `u-1` (tenant `t-1`, subject `alice`), not hashed on its own:
  `{"acting_for":{"id":"u-1","kind":"USER","subject":"alice","tenant":"t-1"},"id":"agent-7","kind":"AGENT","subject":"svc-agent-7","tenant":"t-1"}`. Rejection vectors (AC-10 … AC-13), written as JSON text with escapes:

| # | JSON text | Rule |
| --- | --- | --- |
| RV-1 | `1.0` | AC-10 |
| RV-2 | `1e3` | AC-10 |
| RV-3 | `9007199254740992` | AC-11 |
| RV-4 | `-9007199254740992` | AC-11 |
| RV-5 | `"é"` (e followed by combining acute accent; not NFC) | AC-12 |
| RV-6 | `{"a":1,"a":2}` | AC-13 |
| RV-7 | `"\ud800"` (lone surrogate) | AC-13 |

## 7. Canonical resource keys

A `ResourceTemplate` in a definition has `resource_kind` (the name of a `ResourceKind` declared by
the definition's target profile) and `id_path` (a payload path).

- **AC-30** The canonical key is `(tenant_id, resource_kind, resource_id)`. `resource_id` is the
  string at `id_path`; it must exist, be a non-empty string of at most 256 Unicode code points, and
  satisfy §5. With the kind's `id_case = ASCII_INSENSITIVE`, ASCII letters are lowercased; no other
  change is made. Unicode case folding is not supported in v0.1.
- **AC-31** Two keys are equal iff all three components are equal as strings.
- **AC-32** Only the definition maps payloads to resources, and only to kinds its profile declares.
  Definitions sharing a profile therefore use the same kind names for the same real resources. The
  request cannot add, remove or name resources by any other path. A missing or invalid `id_path`
  value rejects the request.
- **AC-33** Duplicate keys in one request collapse to one.
- **AC-34** `tenant_id` comes from the authenticated principal (ADR 0003), never from the payload.
- **AC-35** The adapter addresses the target only through the resource keys: the target address
  (device, record, endpoint path) is a function of the resource keys and the profile. Other payload
  fields can carry values to write but never choose which resource is written.

Assumptions, listed in the threat model as declaration risks: a kind's `id_case` matches the target
(a case-insensitive target declared `SENSITIVE` lets two keys name one real resource); each real
resource belongs to one tenant (two tenants writing the same physical resource are not coordinated).

## 8. Operations, idempotency window, attempt budget

### 8.1 Operation keys

- **AC-40** Every operation (EVIDENCE_MODEL §5.1) gets an operation key generated by the runtime at
  the application layer from a cryptographically secure random source, with at least 128 bits of
  entropy. The domain receives it as a value (ADR 0006).
- **AC-41** A key is never derived from the payload, the request key or any agent-supplied value,
  and is never reused: `RETRY_SAME_OPERATION_KEY` resends the same operation with its key;
  `NEW_ATTEMPT` always starts a new operation with a new key (RECOVERY_DECISION_TABLE §5).
- **AC-42** The key is recorded in the dispatch intent before the send. An adapter may encode it to
  fit the target's key format, injectively.

### 8.2 Idempotency window

The `IdempotencyWindow` value used by the recovery decision (RECOVERY_DECISION_TABLE §4) is
`NOT_APPLICABLE` unless the definition is `IDEMPOTENT_WITH_KEY` and the history is `UNKNOWN`. In
that case it concerns the action's **latest operation**: a new operation starts only after every
earlier attempt is confirmed not applied (recovery table row 4), so only the latest operation can
have an unresolved attempt. At runtime time `now` it is:

- `OPEN` iff `now + max_dispatch_latency_ms + max_clock_skew_ms ≤ first_intent_at +
  dedup_window_ms`, where `first_intent_at` is the `intent_at` of the operation's first attempt
  (EVIDENCE_MODEL §6.2). The target's window starts when it receives the first send, which is no
  earlier than `first_intent_at`, so this is conservative. `max_clock_skew_ms` covers clock drift
  and measurement uncertainty.
- `CLOSED` iff `now ≥ first_intent_at + max_dispatch_latency_ms + dedup_window_ms +
  max_clock_skew_ms`: the first send arrived no later than `first_intent_at +
  max_dispatch_latency_ms`, so the window has ended.
- `UNKNOWN` otherwise.
- `NOT_APPLICABLE` iff the profile has no `dedup_window_ms`.

`intent_at` is a PostgreSQL clock reading (`clock_timestamp()`) taken inside the pre-dispatch
transaction and recorded in the dispatch intent (EVIDENCE_MODEL §6.2). Checks of that transaction
may run after the reading, provided what they check stays locked until commit (revision note
2026-12-23, ADR 0007 §4): an earlier reading only moves the send deadline earlier. It is no
later than the commit and the send. `max_dispatch_latency_ms` bounds the time from `intent_at` to
the arrival of the send at the target. It has two parts: the worker does not start a send later
than `intent_at + max_dispatch_latency_ms − max_transit_ms` by runtime time and records the send as
aborted instead (RECOVERY_DECISION_TABLE §5), and the profile's `max_transit_ms` bounds the time
from the start of a send to its arrival (an assumption). The window for a resend is evaluated with
`now` read at the start of that send, which is no earlier than its `intent_at`.

### 8.3 Attempt budget

- **AC-43** `attempt_budget` counts every attempt whose outcome is not `NOT_DISPATCHED`. Same-key
  resends count; an aborted send (`NOT_DISPATCHED`, RECOVERY_DECISION_TABLE §5) does not.
- **AC-44** `budget_remaining` (OUTCOME_SEMANTICS §5.1) is false once the count equals the budget;
  `write_permitted` is then false. The recovery decision is unchanged; the budget only adds a stop.
- **AC-45** An exhausted budget with an unresolved attempt leaves the action `IN_DOUBT`:
  reconciliation continues, no write is sent.

### 8.4 Command expiry

- **AC-46** With `command_expiry_ms` present, each operation has `expires_at = first_intent_at +
  command_expiry_ms` (runtime time), fixed at its first dispatch intent and recorded with it. Every
  send of the operation carries the same deadline: the adapter renders it into the request in the
  target's clock, so it is part of `target_request_hash` and a same-key resend never extends it.
- **AC-47** The target enforces the deadline by its own clock (capability `COMMAND_EXPIRY`). The
  deadline has **passed** at runtime time `now` iff `now ≥ expires_at + max_clock_skew_ms`.
  EVIDENCE_MODEL AA-6 uses this together with effect-absent evidence observed after
  `expires_at + max_clock_skew_ms`.

## 9. Validity rules

A definition or profile that breaks any rule is refused at registration. Each is tested by
enumeration where finite.

| Rule | Statement |
| --- | --- |
| AC-50 | OUTCOME_SEMANTICS V-01 holds for the definition and its profile. |
| AC-51 | `retry_safety = NEVER_RETRY` ⇒ `attempt_budget = 1`. |
| AC-52 | `action_kind = STATE` ⇔ `goal` is a `StateGoal`; `EFFECT` ⇔ `EffectGoal`. |
| AC-53 | `definitive_rejection_codes` non-empty ⇒ capability `DEFINITIVE_REJECTION`. |
| AC-54 | `dedup_window_ms` present ⇔ capability `OPERATION_KEY_DEDUP`; then `dedup_window_ms > max_dispatch_latency_ms + max_clock_skew_ms` for every definition using the profile, so that a window can be `OPEN`. |
| AC-55 | `operation_key_echo` ⇔ capability `OPERATION_STATUS_QUERY` or `EFFECT_EVENTS`. Operation status and effect events can only be correlated by key (EVIDENCE_MODEL C-2), so a capability that produces them is useless, and would make a goal look verifiable, without echo. |
| AC-56 | A source may be authoritative only for kinds its profile's capabilities can produce (`STATE_READ` ⇐ `STATE_READ`; `OPERATION_STATUS` ⇐ `OPERATION_STATUS_QUERY`; `EFFECT_EVENT` ⇐ `EFFECT_EVENTS`), **and** each of these capabilities has at least one authoritative source for its kind. Goal verifiability (OUTCOME_SEMANTICS §2.3) therefore implies a source that can provide it. |
| AC-57 | Every payload path in `resources` and `goal` is required by the payload schema; every `resource_kind` is declared by the profile; `StateGoal.resource` is one of `resources`. |
| AC-58 | Constants in `StateGoal` satisfy §5. |
| AC-59 | `state_versioned` ⇒ the source is authoritative for `STATE_READ`; `status_applied_means_effect` ⇒ capability `OPERATION_STATUS_QUERY`. |
| AC-60 | `write_bumps_state_version` ⇒ `action_kind = STATE` and the profile has a `state_versioned` source. |
| AC-61 | `command_expiry_ms` present ⇒ capability `COMMAND_EXPIRY`. |
| AC-62 | `verification_key_ref` present ⇔ `pushes`; `source_id` values are unique and not reserved. |
| AC-63 | `max_dispatch_latency_ms > max_transit_ms` for every definition using the profile, so that a send can start at all. |

Warnings, not refusals:

- No capability that can resolve an unknown outcome (OUTCOME_SEMANTICS §6.1): unknown outcomes can
  only be closed by an operator.
- A goal that is not verifiable (OUTCOME_SEMANTICS V-13): actions end at best `APPLIED_UNVERIFIED`.

## 10. Implementation split and tests

- **Week 2 (domain):** frozen types for §2–§4, §7, §8 (including `ProfileRef`, `ResourceTemplate`,
  `StateGoal`, `GoalPair`, `GoalSource`, `EffectGoal`, `SourceDeclaration`); the value model and serializer (§5, §6.1);
  hashing and encodings (§6.2, §6.3); resource key canonicalization; the idempotency window function
  (§8.2); the goal predicate (§3.1); validity rules (§9). Pure, standard library only (`hashlib` and
  `unicodedata` were added to the allowed modules in AGENTS.md §3).
  - Golden vectors GV-1 … GV-7 and rejection vectors RV-1 … RV-7, read from §6.4; structure vectors
    SV-1 … SV-4 built from the structures described in §6.4 and compared with its text and hashes.
  - Encoding: a `PayloadSource` and a `ConstantSource` with the same string give different
    definition hashes; an empty set is encoded as `[]`.
  - Command expiry (§8.4): `expires_at` boundaries of AC-47.
  - Property tests: serialization is deterministic and independent of input key order; parsing the
    canonical bytes gives back the value with **type-strict** comparison (`True` is not `1`, and
    booleans are checked before integers); distinct values (type-strict) give distinct canonical
    bytes.
  - Hash domain separation: equal values under different `kind` give different hashes.
  - Resource key canonicalization and ordering, including `ASCII_INSENSITIVE`.
  - Goal predicate: three values, including missing paths, floats and type mismatches.
  - Idempotency window: boundaries of each inequality in §8.2.
  - Validity rules by enumeration over the finite fields.
- **Week 6/7 (boundary):** payload schema validation, registration API, storage of hashes, operation
  key generation.

## 11. Open points

- Full approval scope contents beyond §6.3: week 10 (INV-10).
- Intent equivalence and fingerprint fields: week 14 (S-07).
- Comparators beyond equality for `StateGoal`: after v0.1.
- `ASCII_INSENSITIVE` lowercasing can turn an NFC identifier into one that is not NFC (for example
  `J` followed by U+030C becomes `j` followed by U+030C, which composes to U+01F0). The key then
  fails §5 and the request is rejected under AC-30. This fails closed; whether such identifiers
  should be normalized after lowercasing is decided with the boundary work (week 6/7).
- Nesting depth: the value model has no depth limit, and very deep input currently fails with a
  runtime recursion error rather than a rule code. A depth limit with a reason code is part of the
  boundary size limits (week 6/7).
- Identity of declarations: `definition_hash` and `profile_hash` are the identity of a definition
  or profile (AC-2, AC-3). Language-level equality of the domain records is not, because it treats
  `true` and `1` as equal inside constants; registries compare hashes.
