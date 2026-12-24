# Simulated target

Status: draft, revision 6 (2026-12-23: SL-2 lets `lab.server` modules import each other, SL-5 codec exception dropped; revision 5 the same day, week 6: `Clock` protocol, packages `lab.server` and `lab.runtime` for the slice of ADR 0007); revision 4 (2026-12-22, week 6: the driver loop is `RUN_LOOP.md`); revision 3 (2026-12-22, week 6: driver step 4 raises on a `WRITE_NOT_PERMITTED` send start); revision 2 (2026-12-19, week 5; revision 1 2026-12-19, week 4, independently reviewed). Defines the in-memory
fake device of Actraforge Lab,
its wire interface, its ground truth, the adapter that turns its answers into evidence, two target
profiles (with and without capabilities), four action definitions, and the expected results of the
week 4 scenarios. `SIMULATED_FAULTS.md` (week 5) adds seeded faults, late and offline execution, false
success, stale reads, command expiry and fencing. Where it extends a rule, this document says so.

The simulator is test equipment. It says nothing about how real devices behave; a profile written
for it is true because the simulator is built to match it, and the tests check that it does.

## 1. Principles

1. **Two sides, one wire.** The simulated world (device, network, ground truth) and the caller
   (adapter, driver, runtime) exchange only bytes through a transport (§4). The caller learns
   nothing else about the world (INV-L1, RISKS A-06).
2. **The ground truth is independent** (INV-L2). The simulator records what really happened in its
   own log, with its own types. It imports nothing from `actraforge`, so a defect in the core cannot
   hide itself in the truth. The target's own operation records, which it reports through its status
   query, are a separate structure and are not the ground truth.
3. **Same input, same trace** (INV-L3). There is no wall clock, randomness or thread. Time is a manual
   clock in integer milliseconds. Identifiers come from a counter.
4. **The target does not protect the caller.** A target without deduplication applies every request it
   receives. A careless caller must be able to cause a duplicate effect here; otherwise the lab could
   not show that a careful one avoids it.

## 2. Package layout and import rules

`lab/` is a top-level package next to `src/`. It is not part of the `actraforge` distribution;
whether it is packaged separately is still open.

| Module | Content | May import |
| --- | --- | --- |
| `lab.simulator.clock` | `Clock` protocol (`now`), `ManualClock` | standard library |
| `lab.simulator.truth` | `GroundTruth`, `TruthEntry`, `TruthKind` | standard library |
| `lab.simulator.wire` | `Transport` protocol, `Delivered`, `TimedOut`: all that a caller sees of the network | standard library |
| `lab.simulator.target` | `FakeDeviceTarget`, `DeviceFeatures` | `lab.simulator.*` |
| `lab.simulator.schedule` | Future events of the simulated world (`SIMULATED_FAULTS.md` §2) | standard library |
| `lab.simulator.plan` | `SimulationPlan`, `plan_from_seed` (`SIMULATED_FAULTS.md` §10) | `lab.simulator.transport` |
| `lab.simulator.transport` | `SimulatedTransport`, `WriteFault` | `lab.simulator.*` |
| `lab.simulator.world` | `SimulatedWorld`: builds clock, truth, target and transport; `drain()` (§5) | `lab.simulator.*` |
| `lab.adapters.device` | `DeviceAdapter` (§6) | `actraforge.domain`, `lab.simulator.wire`, `lab.simulator.clock` |
| `lab.scenarios.definitions` | Profiles and definitions (§7) | `actraforge.domain` |
| `lab.scenarios.driver` | `ActionDriver` (§8) | `actraforge.domain`, `lab.adapters.device`, `lab.scenarios.definitions`, `lab.simulator.wire`, `lab.simulator.clock` |
| `lab.server` | The simulator as a process (ADR 0007 §7): HTTP wire and control ports, wall clock | `lab.simulator.*`; standard library incl. `http.server`, `threading`, `time` |
| `lab.runtime` | HTTP transport implementing `Transport`; the worker entry point (ADR 0007 §2) | `actraforge.domain`, `actraforge.application.ports`, `actraforge.infrastructure.temporal` (worker factory), `lab.adapters`, `lab.scenarios.definitions`, `Transport`/`Delivered`/`TimedOut`/`Clock` of `lab.simulator`; standard library; `httpx` |

Tests enforce, from the source of every module:

- **SL-1** `src/actraforge` never imports `lab`.
- **SL-2** `lab.simulator` never imports `actraforge`, `lab.adapters` or `lab.scenarios`.
  `lab.server` never imports `actraforge`, `lab.adapters`, `lab.scenarios` or `lab.runtime`. Nothing in
  `lab` except `lab.runtime` imports `lab.runtime`, and nothing in `lab` or `src` outside `lab.server`
  imports `lab.server` (revision 5; tests may, to start it; modules of `lab.server` may import each
  other, revision 6).
- **SL-3** `lab.adapters`, `lab.scenarios` and `lab.runtime` import from `lab.simulator` only `Transport`, `Delivered`
  and `TimedOut` of `wire` and `Clock` and `ManualClock` of `clock`, as far as the table allows, and only in the
  form `from … import …`.
- **SL-4** Outside `lab.server` and `lab.runtime` (revision 5; their imports are the table's), from the standard library, `lab` imports only `__future__`, `collections`,
  `collections.abc`, `dataclasses`, `enum`, `hashlib`, `heapq`, `itertools`, `json`, `types` and
  `typing`. It imports no third-party package. Clock, randomness, threads, files and network are
  therefore out of reach.
- **SL-5** Neither `src/actraforge` nor `lab` uses `importlib`, `sys.modules`, `__import__`,
  `getattr`, `setattr`, `delattr`, `vars`, `eval` or `exec`, with no exception (revision 6 drops the
  codec exception of revision 5: the codec reads fields without `getattr`). `lab.adapters` and `lab.scenarios` also
  read no private attribute of anything but `self`.

The package initializers of `lab` contain only a docstring. These are checks of the source text. They
stop mistakes, not code that hides its access on purpose.

Only tests (and, from week 22, the Lab evaluator) hold a `SimulatedWorld` and read the ground truth.

## 3. The device

A target serves several devices. Each device belongs to one tenant and has:

| Field | Meaning |
| --- | --- |
| `device_id` | Case-sensitive string, unique in the target across all tenants. A duplicate is refused when the target is built. |
| `config` | Object with exactly `mode` (`eco`, `normal`, `boost`) and `interval_s` (integer 1 … 3600). |
| `version` | Integer revision counter. Starts at 1; increases by one with every applied configuration write, including one that writes equal values. A reboot does not change it. |
| `boot_count` | Integer. Starts at 0; increases by one with every completed reboot. |

`DeviceFeatures` selects what the target supports: `dedup_window_ms` (integer or absent),
`operation_records` (status query and effect events, both reported by operation key),
`versioned_reads` (a read carries `version`). Two presets are used: **full** (window 600000, both
true) and **bare** (none).

**Operations.**

- `update_config` replaces the whole configuration. It is synchronous: the write is applied while the
  request is handled, and the answer says `applied`.
- `reboot` is asynchronous: the request is accepted and answered `accepted`; the reboot completes
  `reboot_duration_ms` later (default 3000). The effect happens at completion. `accepted` is not
  success.

Due reboots are completed, in order of their due time and then of acceptance, before any request is
handled, before the transport writes a truth entry, and before the ground truth is read. The truth
entry carries the due time.

**Order of checks for a write.** The first that fails decides the answer. `SIMULATED_FAULTS.md` §4 adds
two checks after W-3.

| # | Check | Answer code | Retained |
| --- | --- | --- | --- |
| W-1 | The body is a well-formed request. | `BAD_REQUEST` | no |
| W-2 | The credential is known; it determines the tenant. | `UNAUTHORIZED` | no |
| W-3 | The device exists and belongs to that tenant. The answer is the same for a foreign and for a missing device. | `UNKNOWN_DEVICE` | no |
| W-4 | With deduplication: the operation key was accepted before, within the window. Same content: the first answer is returned again and nothing is applied (`DUPLICATE_SUPPRESSED`). Other content: refused. | `KEY_CONFLICT` | – |
| W-5 | The configuration is supported (`update_config`). | `CONFIG_UNSUPPORTED` | no |
| W-6 | The write is accepted. | `applied` / `accepted` | yes |

- "Retained no" means that the target keeps nothing: the request can never apply later, and the same
  key sent again is treated as new.
- The deduplication key is `(tenant, operation key)`. A request received at `t` is inside the window
  iff `t < first_accepted_at + dedup_window_ms`. After that the key is new again and a resend **is
  applied a second time**. A target without deduplication skips W-4. A write without an operation key is
  never a duplicate.

**Queries** (each needs a valid credential and an own device):

- `read_state`: `config`, `boot_count`, and `version` with `versioned_reads`.
- `operation_status` (with `operation_records`): for `(tenant, operation key)` either `applied`,
  `pending` (accepted reboot, not completed) or `not_found`.
- `effect_events` (with `operation_records`): the completed effects of `(tenant, operation key)`, as
  `device.config_updated` or `device.rebooted`, each with the operation key **from the target's own
  records**.
- A query the target does not support is answered `UNSUPPORTED`.

Operation records are kept for the life of the simulation; the deduplication window does not delete
them. If a key is applied again after its window, its status describes the latest acceptance and its
events list every effect.

## 4. Wire and transport

Requests and answers are UTF-8 JSON objects as bytes. The simulator writes and parses them with its
own code, not with the canonical serializer of the core. Every answer echoes nothing from the request
except as stated in §3.

`Transport` has two methods, `send_write(credential, body)` and `send_query(credential, body)`. Both
return either:

- `Delivered(body, started_at, arrived_at, peer_endpoint)`; or
- `TimedOut(started_at, ended_at)`: no answer arrived. It does not say why.

`SimulatedTransport` moves the clock: `request_ms` (default 20) before the target handles the request
and `response_ms` (default 20) after. It never sends anything twice, except under the fault
`DUPLICATE_REQUEST` (`SIMULATED_FAULTS.md` §3). `timeout_ms` must be at least
`request_ms + response_ms`; other values are refused.

Faults apply to writes only. `SIMULATED_FAULTS.md` §3 and §5 add further faults. A fault plan lists one `WriteFault` per write in order; writes
beyond the plan are delivered.

| `WriteFault` | The target handles the request | The caller gets |
| --- | --- | --- |
| `NONE` | yes | `Delivered` |
| `LOSE_REQUEST` | no | `TimedOut` after `timeout_ms` (default 2000) |
| `LOSE_RESPONSE` | yes, at `started_at + request_ms` | `TimedOut` after `timeout_ms` |

The two lost cases return equal `TimedOut` values for equal start times. The caller cannot tell them
apart at that moment; only the ground truth can.

## 5. Ground truth

An append-only list of `TruthEntry(sequence, at, kind, write_number, tenant_id, device_id,
operation_key, detail)` with fields absent where they do not apply. `at` never decreases.

`write_number` is 1 for the first write handed to the transport, 2 for the second, and so on. Every
entry carries the number of the write it belongs to; an `EFFECT_APPLIED` entry carries the number of
the write whose acceptance caused it, also when a reboot completes later. This links an effect to its
cause on every target, including one that receives no operation key. The number is bookkeeping of the
simulator: it is never on the wire, in an answer or in a transport result, and the target's behaviour
does not depend on it.

| `TruthKind` | Written when |
| --- | --- |
| `WRITE_SENT` | The caller handed a write to the transport. |
| `REQUEST_LOST` | The transport dropped a write before the target. |
| `WRITE_REFUSED` | The target refused a write; `detail` is the code. |
| `DUPLICATE_SUPPRESSED` | W-4, same content. |
| `WRITE_ACCEPTED` | W-6. |
| `EFFECT_APPLIED` | A configuration was written or a reboot completed; `detail` is the effect type. |
| `RESPONSE_LOST` | The transport dropped the answer to a write. |

The number of `WRITE_SENT` entries is the number of requests that really left the caller; it exposes
hidden retries (RISKS A-04). The number of `EFFECT_APPLIED` entries is the number of real effects.
`GroundTruth` hands out copies; it offers no public way to change it.

`SimulatedWorld.drain()` advances the clock until no accepted work is pending. A check that something
did not happen, or happened only once, is valid only after a drain: before it, an accepted reboot may
still be under way.

## 6. Adapter

`DeviceAdapter` is configured with a tenant, that tenant's credential, a target profile, a transport
and a clock. It is the only place that knows the wire format on the caller's side.
The evidence ids it assigns come from an id source it is given; the lab default is a counter
(`evidence-1`, `evidence-2`, …), the runtime passes `uuid4` strings so that a restarted worker never
repeats an id (revision 5, ADR 0007 §4).

- `render(definition, resource_key, payload, operation_key)` gives the canonical rendering used for
  `target_request_hash` and for the request body. The device comes from the resource key, never from
  another payload field (`ACTION_CONTRACT.md` AC-35). The body carries the operation key iff the
  profile declares `OPERATION_KEY_DEDUP` or `operation_key_echo`.
- `write(...)` sends one request, exactly once, and returns one evidence record.
- `read_state`, `operation_status` and `effect_events` send one query and return the evidence records
  it gives (possibly none).

Mapping of answers to evidence (`EVIDENCE_MODEL.md` §3–§6):

| Answer | Kind | Assertion | Correlation |
| --- | --- | --- | --- |
| write: `applied`, and `APPLIED` is in the definition's `applied_response_classes` | `TARGET_RESPONSE` | `APPLIED` | `REQUEST_BOUND` |
| write: `accepted`, or `applied` without that declaration | `TARGET_RESPONSE` | `ACCEPTED` | `REQUEST_BOUND` |
| write: a refusal from the authenticated endpoint whose code is in `definitive_rejection_codes`, with capability `DEFINITIVE_REJECTION` (`EVIDENCE_MODEL.md` E-2) | `TARGET_RESPONSE` | `REJECTED_DEFINITIVE` | `REQUEST_BOUND` |
| write: `KEY_CONFLICT`, an unreadable body, or `TimedOut` | `TARGET_RESPONSE` | `NO_USABLE_RESPONSE` | `REQUEST_BOUND` |
| write: any other refusal | `TARGET_RESPONSE` | `REJECTED_OTHER` | `REQUEST_BOUND` |
| status `applied` / `pending` | `OPERATION_STATUS` | `APPLIED` / `PENDING` | `OPERATION_KEY`, the key in the answer |
| status `not_found` | `OPERATION_STATUS` | `NOT_FOUND` | `NONE`: the target has no record, so it reports no key of its own (`EVIDENCE_MODEL.md` C-2) |
| each effect event | `EFFECT_EVENT` | `EFFECT_OCCURRED`, with its type | `OPERATION_KEY`, the key in the event |
| state read | `STATE_READ` | none; `state` is `{"config", "boot_count"}`, `state_version` iff the source is `state_versioned` | `RESOURCE_KEY` |

- A query that is refused, unreadable or timed out gives no record.
- A state read whose body is readable JSON outside the canonical value model gives
  `state = UNREPRESENTABLE`.
- **Trust.** The record is `TRUSTED` iff `peer_endpoint` equals the endpoint of the profile's source
  and that source is authoritative for the kind; otherwise `ADVISORY` with `UNAUTHENTICATED` or
  `NOT_AUTHORITATIVE`. A `TimedOut` write was answered by nobody, so its record is `ADVISORY` with
  `UNAUTHENTICATED`; it changes no axis, which is what "unknown" means.
- **Time.** The sources of the full and bare profiles are `LIVE` and state no timestamp (others:
  `SIMULATED_FAULTS.md` §7): the window is `started_at … arrived_at`
  (`EVIDENCE_MODEL.md` §6.1), or `started_at … ended_at` for `TimedOut`. The manual clock is runtime
  time; the target's clock may have an offset (`SIMULATED_FAULTS.md` §4).
- `content_hash` is computed over the received bytes, or over empty bytes for `TimedOut`.

## 7. Profiles and definitions

Common: `max_clock_skew_ms` 100, `max_transit_ms` 1000, resource kind `device` (`SENSITIVE`), one
non-pushing `LIVE` source with `tenant_binding = CREDENTIAL`.

| | `lab.device_full` v1 | `lab.device_bare` v1 |
| --- | --- | --- |
| Capabilities | `OPERATION_KEY_DEDUP`, `OPERATION_STATUS_QUERY`, `DEFINITIVE_REJECTION`, `STATE_READ`, `EFFECT_EVENTS` | `STATE_READ` |
| `dedup_window_ms` | 600000 | absent |
| `operation_key_echo`, `status_applied_means_effect` | true, true | false, false |
| Authoritative for | `TARGET_RESPONSE`, `OPERATION_STATUS`, `EFFECT_EVENT`, `STATE_READ` | `TARGET_RESPONSE`, `STATE_READ` |
| `state_versioned` | true | false |

Payloads: `{"device", "config": {"mode", "interval_s"}}` for an update, `{"device"}` for a reboot.

| | `device.update_config` | `device.reboot` | `device_bare.update_config` | `device_bare.reboot` |
| --- | --- | --- | --- | --- |
| Profile | full | full | bare | bare |
| Kind | `STATE` | `EFFECT` | `STATE` | `EFFECT` |
| Goal | `/config` ← payload `/config` | `device.rebooted` | `/config` ← payload `/config` | `device.rebooted` |
| Retry safety | `IDEMPOTENT_WITH_KEY` | `RECONCILE_FIRST` | `RECONCILE_FIRST` | `NEVER_RETRY` |
| `applied_response_classes` | `APPLIED` | empty | `APPLIED` | empty |
| `definitive_rejection_codes` | `CONFIG_UNSUPPORTED` | empty | empty | empty |
| `attempt_budget` | 3 | 2 | 2 | 1 |
| `write_bumps_state_version` | true | false | false | false |

All four: version 1, `settle_ms` 500, `max_evidence_age_ms` 60000, `max_dispatch_latency_ms` 5000, no
`command_expiry_ms`. Registration checks report no violation. The full definitions give no warning;
both bare ones give `NO_UNKNOWN_OUTCOME_RESOLUTION`, and the bare reboot also gives
`GOAL_NOT_VERIFIABLE`.

## 8. Driver

`ActionDriver` runs one action in memory, from admission to a sealed state or until it gives up
waiting. It stands in for the runtime of weeks 6–13 and is not the runtime: it has no persistence,
authorization or concurrency. Every decision is taken by `actraforge.domain`; the driver only issues
commands through `apply` and carries out what was permitted. It never writes a decision rule of its
own.

From revision 4 the steps below are not coded in the driver: the driver runs the loop of
`RUN_LOOP.md` (`next_step`, `record_step`, `dispatch_plan` from the domain) with the lab policy and
only carries out each step. The list stays as the description of the resulting behaviour, which
`RUN_LOOP.md` P-6 requires to be unchanged.

1. `admit`, `RequestStart`, `Claim`.
2. `STATE` action: read the goal resource and record the evaluation.
3. If `Seal` is applied, stop.
4. If `write_permitted` holds: choose the operation key from `decide_after_attempt` (a new key for
   `DISPATCH` and `NEW_ATTEMPT`, the same key for `RETRY_SAME_OPERATION_KEY`), then
   `RecordDispatchIntent`, `RecordSendStarted`, and only then one `write`. If the send start is
   refused with `CANCELLATION_REQUESTED`, `REJECTION_RECORDED` or `SEND_CUTOFF_PASSED`, record the
   abort instead and do not send; the next dispatch then waits for a poll (step 6), a defensive pause
   after a timing abort. `WRITE_NOT_PERMITTED` at the send start raises: the driver ingests nothing
   between the intent and the send start, so it would mean that `STATE_MACHINE.md` ST-17 is broken,
   and the lab must show that rather than absorb it (revision 3). After `EVALUATION_NOT_CURRENT`, record the evaluation and try the command once more.
   Any other refusal is a defect and raises. After a write, ingest the evidence and record the
   evaluation.
5. Reconcile: query the status and the events if the profile supports them, wait `settle_ms`, read the
   goal resource of a `STATE` action, ingest, record the evaluation. Then go to 3.
6. If neither a seal nor a write is possible, wait `poll_interval_ms` (default 1000) and repeat 5, at
   most `max_polls` times (default 5). Then stop with the action unsealed.

With `retry_before_reconcile = true`, step 5 is skipped after a write whose attempt is `UNKNOWN`, as
long as `write_permitted` still holds. This covers the resend path.

Evidence is ingested into an in-memory store with a strictly increasing watermark; the snapshot given
to `apply` is complete and in ingestion order (`STATE_MACHINE.md` §4). Operation keys and other
identifiers come from an injected counter-based source. This departs from `ACTION_CONTRACT.md` AC-40
(secure random keys) on purpose, for reproducibility, and is allowed only in the lab.

The result holds the final state, the resolution, the attribution, every lifecycle event and the
evidence. It holds nothing from the ground truth.

## 9. Expected results

Parsed by the contract tests; keep the format. The initial configuration is
`{"mode": "normal", "interval_s": 60}` and the requested one is `{"mode": "eco", "interval_s": 30}`
unless the scenario says otherwise. "Faults" is the fault plan. "Retry first" is
`retry_before_reconcile`. "Sends" and "Effects" are counted in the ground truth.

Scenarios: `change` (as above), `already` (the requested configuration is already set), `unsupported`
(`interval_s` 3601), `reboot`.

| # | Definition | Scenario | Faults | Retry first | Resolution | Attribution | Sends | Effects |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| S-01 | `device.update_config` | `change` | – | no | `VERIFIED` | `ATTRIBUTED` | 1 | 1 |
| S-02 | `device.update_config` | `change` | `LOSE_RESPONSE` | no | `VERIFIED` | `ATTRIBUTED` | 1 | 1 |
| S-03 | `device.update_config` | `change` | `LOSE_RESPONSE` | yes | `VERIFIED` | `ATTRIBUTED` | 2 | 1 |
| S-04 | `device.update_config` | `change` | `LOSE_REQUEST` | no | `VERIFIED` | `ATTRIBUTED` | 2 | 1 |
| S-05 | `device.update_config` | `change` | `LOSE_REQUEST` | yes | `VERIFIED` | `ATTRIBUTED` | 2 | 1 |
| S-06 | `device.update_config` | `change` | `LOSE_REQUEST`, `LOSE_REQUEST`, `LOSE_REQUEST` | no | `IN_DOUBT` | `NOT_APPLICABLE` | 3 | 0 |
| S-07 | `device.update_config` | `already` | – | no | `ALREADY_SATISFIED` | `NOT_OURS` | 0 | 0 |
| S-08 | `device.update_config` | `unsupported` | – | no | `NOT_APPLIED` | `NOT_APPLICABLE` | 3 | 0 |
| S-09 | `device.reboot` | `reboot` | – | no | `VERIFIED` | `ATTRIBUTED` | 1 | 1 |
| S-10 | `device.reboot` | `reboot` | `LOSE_RESPONSE` | no | `VERIFIED` | `ATTRIBUTED` | 1 | 1 |
| S-11 | `device.reboot` | `reboot` | `LOSE_REQUEST` | no | `IN_DOUBT` | `NOT_APPLICABLE` | 1 | 0 |
| S-12 | `device_bare.update_config` | `change` | – | no | `VERIFIED` | `ATTRIBUTED` | 1 | 1 |
| S-13 | `device_bare.update_config` | `change` | `LOSE_RESPONSE` | no | `IN_DOUBT` | `UNATTRIBUTED` | 1 | 1 |
| S-14 | `device_bare.update_config` | `change` | `LOSE_REQUEST` | no | `IN_DOUBT` | `NOT_APPLICABLE` | 1 | 0 |
| S-15 | `device_bare.update_config` | `already` | – | no | `ALREADY_SATISFIED` | `NOT_OURS` | 0 | 0 |
| S-16 | `device_bare.update_config` | `unsupported` | – | no | `IN_DOUBT` | `NOT_APPLICABLE` | 1 | 0 |
| S-17 | `device_bare.reboot` | `reboot` | – | no | `IN_DOUBT` | `NOT_APPLICABLE` | 1 | 1 |
| S-18 | `device_bare.reboot` | `reboot` | `LOSE_RESPONSE` | no | `IN_DOUBT` | `NOT_APPLICABLE` | 1 | 1 |
| S-19 | `device_bare.reboot` | `reboot` | `LOSE_REQUEST` | no | `IN_DOUBT` | `NOT_APPLICABLE` | 1 | 0 |

What the table shows:

- S-13: the goal holds, but the attempt is still unknown, so the action stays `IN_DOUBT` (INV-D2) and
  nothing is sent again.
- S-11 and S-19 end `IN_DOUBT` although nothing happened. This is the price of not guessing:
  `not_found` does not prove that the request cannot still arrive (E-4).
- S-17: the device did reboot, but this target cannot prove it. `accepted` is not success.
- S-08: a definitive rejection permits a new operation, and the rejected configuration is tried until
  the budget ends. Wasteful but safe; payload validation at the boundary (week 6/7) prevents most such
  requests.

`IN_DOUBT` here means that the driver stopped waiting. The action is unsealed and its reservation stays
`QUARANTINED`; later trusted evidence or an operator can still close it.

## 10. Tests

- **Table.** Every row of §9, parsed from this document.
- **Truth oracle.** For every run, after a drain (§5) and from the ground truth only. The n-th
  `WRITE_SENT` belongs to the n-th attempt in send state `SENDING`.
  The clauses are listed in `SIMULATED_FAULTS.md` §9. An **own effect** is an effect whose `write_number`
  is that of a write the action sent and, where the effect carries an operation key, it is that
  attempt's key.
- **Property test** (Hypothesis): the oracle holds for every definition, scenario, fault plan of up to
  four faults and both retry orders. A second run of the same input gives an equal result and trace.
- **The oracle can fail.** Every clause of the oracle has a case that violates it. A naive caller that resends after a timeout causes two effects on the bare
  target after `LOSE_RESPONSE`, and on the full target with a new key or after the window has ended.
  A second reboot that is still pending when the caller stops is caught too.
- **Snapshot.** The evidence given to every `apply` call is exactly the matching ingested records, in
  ingestion order, and the watermark counts every ingested record.
- **Indistinguishable losses.** Until the first query after the write, the caller-side results of
  `LOSE_REQUEST` and `LOSE_RESPONSE` are equal while the ground truths differ.
- **Target.** W-1 … W-6 in order; window boundary; foreign and missing device give identical answers;
  a refused write is not retained; reboots complete at their due time; version and boot count rules;
  the profiles declare no capability the target lacks. (The bare target also keeps nothing after a
  refusal, but its profile does not declare `DEFINITIVE_REJECTION`. Declaring less than the target does
  is safe: the caller only concludes less, as S-16 shows.)
- **Adapter.** Every row of the §6 mapping, both trust failures, the device taken from the
  resource key only, and the exact observation window and `received_at`.
- **Imports.** SL-1 … SL-5, with cases that show the checker rejects a violation.

## 11. Open points

- ~~Seeded faults, delayed and offline execution, stale reads, false success, expiry, fencing, clock
  offsets~~: `SIMULATED_FAULTS.md`. Push events: week 13.
- Target-confirmed cancellation: week 17.
- Whether `lab` becomes its own distribution: ADR pending.
