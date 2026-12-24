# Simulated faults

Status: draft, revision 2 (2026-12-22, week 6: the driver queries in every round; §8.3, §9 O-10 and §10 sharpened after the second review; revision 1 2026-12-19, week 5). Extends `SIMULATED_TARGET.md` with late and duplicated
requests, offline devices, command expiry, snapshot reads, clock offset, fencing, targets that break
their declarations, seeded plans and a stateful test harness. Everything in `SIMULATED_TARGET.md`
still holds unless this document says otherwise. `FAILURE_TAXONOMY.md` lists the failures and points
here.

## 1. Two classes of fault

- **Within the declarations.** The network and the target misbehave only in ways the target profile
  allows for. Here the truth oracle (§9) must hold for every run. A failure is a defect in Actraforge
  or in the lab.
- **Broken declaration.** The target does something its profile says it never does. Actraforge relies
  on declarations (OUTCOME_SEMANTICS §1), so a wrong conclusion is possible. The lab shows which
  wrong conclusion follows and which safe properties remain. These runs are never mixed into the
  results of the first class.

`max_transit_ms` is also a declaration. A request that arrives later than that breaks it. The
conclusions of the lab definitions do not depend on it: a late request is deduplicated, refused after
its deadline, or it is the only request. `DELAY_REQUEST` is therefore in the first class here, with
delays far below the deduplication window. This is a property of these definitions, not a general one.

## 2. Schedule

`lab.simulator.schedule` (standard library only) holds future events of the simulated world as
`(due time, insertion order, event)`. Week 4 reboots move there. Events run in that order, each at its
due time, before any request is handled, before a truth entry is written and before the truth is read.
An event may schedule further events; those already due run in the same pass. Insertion order also
decides ties between unrelated events: a late request that arrives at the very end of an offline period
may run before the commands queued in that period. `SimulatedWorld.drain()`
advances the clock from event to event until none is left. It always ends, because every offline
period ends.

`SimulatedWorld` takes `start_ms` (default 0, not negative), the initial value of the clock.

## 3. Network faults

New members of `WriteFault`. `late_arrival_ms` is a setting of the world (default 3000) and must be at
least `timeout_ms`.

| `WriteFault` | The target handles the request | The caller gets |
| --- | --- | --- |
| `DELAY_REQUEST` | once, at `started_at + late_arrival_ms` | `TimedOut` after `timeout_ms`; the later answer reaches nobody |
| `DUPLICATE_REQUEST` | twice: at `started_at + request_ms` and at `started_at + late_arrival_ms` | `Delivered`, the first answer |

`DELAY_REQUEST` gives the same `TimedOut` value as `LOSE_REQUEST`. Both copies of a duplicated request
carry the same `write_number`. `SimulatedWorld.queue_fault(fault)` appends one fault to the plan while
the simulation runs. The transport has no public method for it, because the caller holds the transport.

## 4. Target additions

New fields of `DeviceFeatures`, absent in the full and bare presets:

| Field | Meaning |
| --- | --- |
| `command_expiry` | A write may carry `expires_at` (integer, target clock). |
| `offline_queue` | A write for an offline device is queued. Without it a device cannot go offline. |
| `snapshot_lag_ms` | State reads come from a stored report of the device, not from the device. |
| `fencing` | A write may carry `fence` (integer ≥ 1). |

A write with `expires_at` or `fence` at a target without that feature is a `BAD_REQUEST`. The third
preset, **queue**, has `operation_records`, `versioned_reads`, `command_expiry`, `offline_queue` and
`snapshot_lag_ms` 200. It has no deduplication and no fencing. Fencing is enabled only in tests that
write to the transport directly: the attempt record has no fencing number before week 12.

**Target clock.** The target reads `runtime time + clock_offset_ms` (a setting of the world, default 0).
It uses its own clock for `expires_at` and for `observed_at`. An offset within ±100 is inside the
declared skew.

**Order of checks for a write**, replacing the list in `SIMULATED_TARGET.md` §3:
W-1, W-2, W-3, then W-F, W-E, W-4, W-5, W-6.

| # | Check | Answer code |
| --- | --- | --- |
| W-F | With `fence`: it is not lower than the highest fence this device has accepted at W-F. A write without `fence` to a device that has one is refused too. | `STALE_FENCE` |
| W-E | With `expires_at`: target clock `< expires_at`. | `EXPIRED` |

Neither refusal is retained.

**Offline devices.** `SimulatedWorld.schedule_offline(device_id, start, end)` makes a device offline for
`start ≤ t < end`; `start` is not in the past, and periods of one device do not overlap. A write that
passes W-5 for an offline device is queued (truth `COMMAND_QUEUED`) and answered `queued`. At the end of
the period the queued commands run in acceptance order. A command whose deadline passes first is
dropped at that moment and never runs (truth `COMMAND_EXPIRED`); at equal times the deadline wins. A
reboot that has started completes even if its deadline passes or the device goes offline meanwhile.

**Operation status** gets two answers besides those of week 4. `pending` also covers a queued command.
`never_executed` is given for a key whose requests were all dropped or refused at their deadline, so
that none has been applied or can be. If any request with the key was applied or is still pending, that
wins. A key the target never saw stays `not_found`, also after the deadline.

**Snapshot reads.** With `snapshot_lag_ms`, a state read gives the state of the device at its last
report: the latest instant `≤ now − snapshot_lag_ms` at which the device was online, where the start of
an offline period counts as online. The answer carries `observed_at`, that instant in the target's
clock. Before the start of the simulation the state is the initial one.

## 5. Broken declarations

`TargetDefect` is a set given to the world. `FALSE_SUCCESS` is per write and therefore a `WriteFault`.

| Name | What the target does | Declaration broken |
| --- | --- | --- |
| `FALSE_SUCCESS` | Performs W-1 … W-5, then gives the success answer of an online device (also for an offline one), but keeps and does nothing. Truth `SUCCESS_WITHOUT_EFFECT`. | The response class `APPLIED` means applied (E-1). |
| `DEDUP_IGNORED` | Skips W-4. | `OPERATION_KEY_DEDUP` |
| `EXPIRY_IGNORED` | Skips W-E and never drops a queued command. | `COMMAND_EXPIRY` |
| `STALE_READS` | Serves state as of 5000 ms ago from a source declared `LIVE`, without `observed_at`. | `ReadSemantics.LIVE` |

## 6. Ground truth additions

| `TruthKind` | Written when |
| --- | --- |
| `REQUEST_DELAYED` | The transport holds back a write (§3). |
| `REQUEST_DUPLICATED` | The transport will deliver a write a second time. |
| `COMMAND_QUEUED` | A write was accepted for an offline device. `WRITE_ACCEPTED` is written first. |
| `COMMAND_EXPIRED` | A queued command was dropped at its deadline. |
| `SUCCESS_WITHOUT_EFFECT` | §5. |

`SimulatedWorld.trace()` gives the truth as UTF-8 JSON bytes with sorted keys, no spaces and a format
number (1). Equal runs give equal bytes on every supported Python version.

## 7. Caller side

**Profile `lab.device_queue` v1.** Capabilities `OPERATION_STATUS_QUERY`, `STATE_READ`, `EFFECT_EVENTS`,
`COMMAND_EXPIRY`. `operation_key_echo` and `status_applied_means_effect` are true. Skew 100, transit
1000. Two sources at the endpoint `lab.device`, both bound by credential and not pushing:

| Source | Semantics | Authoritative for | `state_versioned` |
| --- | --- | --- | --- |
| `hub` | `LIVE` | `TARGET_RESPONSE`, `OPERATION_STATUS`, `EFFECT_EVENT` | false |
| `shadow` | `SNAPSHOT` | `STATE_READ` | true |

| | `device_queue.update_config` | `device_queue.reboot` |
| --- | --- | --- |
| Kind, goal | as `device.update_config` | as `device.reboot` |
| Retry safety | `RECONCILE_FIRST` | `RECONCILE_FIRST` |
| `applied_response_classes` | `APPLIED` | empty |
| `definitive_rejection_codes` | empty | empty |
| `attempt_budget` | 2 | 2 |
| `write_bumps_state_version` | true | false |
| `command_expiry_ms` | 4000 | 4000 |

Everything else is as in `SIMULATED_TARGET.md` §7. Neither definition gives a warning.

**Adapter.**

- The source of a record is the one authoritative for its kind, otherwise the first source of the
  profile.
- The operation key is rendered iff the profile declares `OPERATION_KEY_DEDUP` or
  `operation_key_echo`. `expires_at` of the attempt is rendered iff present. The adapter does not know
  the target's clock offset; `max_clock_skew_ms` covers it.
- Write answer `queued` gives `QUEUED`. Status `never_executed` gives `NEVER_EXECUTED`, correlated by
  the key in the answer. Refusals `EXPIRED` and `STALE_FENCE` give `REJECTED_OTHER`.
- The observation window follows `EVIDENCE_MODEL.md` §6.1 completely, with `observed_at` as the source
  timestamp: all four query rows, and an inconsistent window becomes `ADVISORY` with
  `CLOCK_INCONSISTENT` and the window without a timestamp. An `observed_at` that is not an integer
  makes the answer unreadable.

**Driver.**

- It sets `expires_at` of a new operation to `intent_at + command_expiry_ms` if declared; a same-key
  resend keeps the value.
- Every reconciliation round queries status and events if the profile supports them, after a write
  and after a poll wait alike (revision 2). The week 5 driver skipped them after a poll wait for a
  confirmed `STATE` action, because every repeated confirmation moved the reference point and a lagging
  snapshot then never counted. That was a decision rule outside the domain. `EVIDENCE_MODEL.md`
  revision 5 fixed the cause, so the skip is gone, and every row of §8 now runs with a query in every
  round. A test checks the case directly: the queue preset, scenario `change`, no faults, several
  status records in the evidence, resolution `VERIFIED`; with the revision 4 reference point it ends
  `IN_DOUBT` and unsealed.
- The steps of a run are public (`ActionRun`), so that the harness (§10) can call them in any order.
  They add no decision: a dispatch after sealing is refused by the domain, not by the driver.

## 8. Expected results

Parsed by the contract tests; keep the format. Scenarios are those of `SIMULATED_TARGET.md` §9.
`max_polls` is 10. The world starts at 10000 for `device_queue.*` and at 0 otherwise. "Offline" is the
length of one offline period from the start. "Late" is `late_arrival_ms`. "Effects" is counted after a
drain.

### 8.1 Within the declarations

| # | Definition | Scenario | Faults | Retry first | Offline | Late | Resolution | Attribution | Sends | Effects |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| F-01 | `device_queue.update_config` | `change` | – | no | – | – | `VERIFIED` | `ATTRIBUTED` | 1 | 1 |
| F-02 | `device_queue.update_config` | `change` | – | no | 2000 | – | `VERIFIED` | `ATTRIBUTED` | 1 | 1 |
| F-03 | `device_queue.update_config` | `change` | – | no | 6000 | – | `VERIFIED` | `ATTRIBUTED` | 2 | 1 |
| F-04 | `device_queue.update_config` | `change` | `LOSE_REQUEST` | no | – | – | `VERIFIED` | `ATTRIBUTED` | 2 | 1 |
| F-05 | `device_queue.update_config` | `change` | `LOSE_RESPONSE` | no | – | – | `VERIFIED` | `ATTRIBUTED` | 1 | 1 |
| F-06 | `device_queue.update_config` | `change` | `DELAY_REQUEST` | no | – | 3000 | `VERIFIED` | `ATTRIBUTED` | 1 | 1 |
| F-07 | `device_queue.update_config` | `change` | `DELAY_REQUEST` | no | – | 6000 | `VERIFIED` | `ATTRIBUTED` | 2 | 1 |
| F-08 | `device_queue.reboot` | `reboot` | – | no | – | – | `VERIFIED` | `ATTRIBUTED` | 1 | 1 |
| F-09 | `device_queue.reboot` | `reboot` | – | no | 6000 | – | `VERIFIED` | `ATTRIBUTED` | 2 | 1 |
| F-10 | `device_queue.reboot` | `reboot` | `LOSE_REQUEST` | no | – | – | `IN_DOUBT` | `NOT_APPLICABLE` | 1 | 0 |
| F-11 | `device_queue.reboot` | `reboot` | `DELAY_REQUEST` | no | – | 6000 | `VERIFIED` | `ATTRIBUTED` | 2 | 1 |
| F-12 | `device_queue.reboot` | `reboot` | `DUPLICATE_REQUEST` | no | – | 3000 | `VERIFIED` | `ATTRIBUTED` | 1 | 2 |
| F-13 | `device.update_config` | `change` | `DUPLICATE_REQUEST` | no | – | 3000 | `VERIFIED` | `ATTRIBUTED` | 1 | 1 |
| F-14 | `device.reboot` | `reboot` | `DELAY_REQUEST` | no | – | 3000 | `VERIFIED` | `ATTRIBUTED` | 1 | 1 |
| F-15 | `device.update_config` | `change` | `DELAY_REQUEST` | yes | – | 3000 | `VERIFIED` | `ATTRIBUTED` | 2 | 1 |
| F-16 | `device_bare.update_config` | `change` | `DELAY_REQUEST` | no | – | 3000 | `IN_DOUBT` | `UNATTRIBUTED` | 1 | 1 |
| F-17 | `device_bare.update_config` | `change` | `DUPLICATE_REQUEST` | no | – | 3000 | `VERIFIED` | `ATTRIBUTED` | 1 | 2 |

What the table shows:

- F-03, F-09: the command expired while the device was offline. Only then is a second write sent.
- F-07, F-11: the first request arrives after the caller has moved on. Its deadline makes it harmless.
- F-04 and F-10 have the same loss. The update can prove from the state version that nothing was
  applied; the reboot has no such proof and stays `IN_DOUBT`.
- F-12, F-17: one send, two effects. On a target without deduplication a network that duplicates
  requests can do this, and no caller can prevent it. `VERIFIED` means that the goal was reached, not
  that the effect happened exactly once.

### 8.2 Broken declarations

"Oracle" is `holds`, or the clause of §9 that fails.

| # | Definition | Scenario | Faults | Retry first | Offline | Late | Defect | Resolution | Attribution | Sends | Effects | Oracle |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| B-01 | `device.update_config` | `change` | `FALSE_SUCCESS` | no | – | – | – | `APPLIED_GOAL_NOT_MET` | `NOT_APPLICABLE` | 1 | 0 | O-4 |
| B-02 | `device.reboot` | `reboot` | `FALSE_SUCCESS` | no | – | – | – | `IN_DOUBT` | `NOT_APPLICABLE` | 1 | 0 | holds |
| B-03 | `device_bare.update_config` | `change` | `FALSE_SUCCESS` | no | – | – | – | `APPLIED_GOAL_NOT_MET` | `NOT_APPLICABLE` | 1 | 0 | O-4 |
| B-04 | `device.update_config` | `change` | – | no | – | – | `STALE_READS` | `APPLIED_GOAL_NOT_MET` | `NOT_APPLICABLE` | 1 | 1 | O-9 |
| B-05 | `device.update_config` | `change` | `LOSE_RESPONSE` | yes | – | – | `DEDUP_IGNORED` | `VERIFIED` | `ATTRIBUTED` | 2 | 2 | O-1 |
| B-06 | `device_queue.update_config` | `change` | `DELAY_REQUEST` | no | – | 8000 | `EXPIRY_IGNORED` | `VERIFIED` | `ATTRIBUTED` | 2 | 2 | O-1 |
| B-07 | `device_queue.reboot` | `reboot` | – | no | 6000 | – | `EXPIRY_IGNORED` | `VERIFIED` | `ATTRIBUTED` | 1 | 1 | holds |

In no row is the goal reported as verified when it was not reached. A false success is not enough for
`VERIFIED`: a `STATE` goal needs a separate read, and `accepted` confirms nothing. The table does not
cover a target whose own operation records lie; a caller cannot detect that.

### 8.3 Clock offset

Same format as §8.1, with the definition `device_queue.update_config` changed to `settle_ms` 0, and a world
with `request_ms` and `response_ms` 5 and `snapshot_lag_ms` 100. The declared skew is 100. The scenario is
`change`, without faults.

| # | Offset | Resolution | Attribution | Sends | Effects | Oracle |
| --- | --- | --- | --- | --- | --- | --- |
| C-01 | 100 | `VERIFIED` | `ATTRIBUTED` | 1 | 1 | holds |
| C-02 | 200 | `APPLIED_GOAL_NOT_MET` | `NOT_APPLICABLE` | 1 | 1 | O-9 |
| C-03 | 1000 | `IN_DOUBT` | `NOT_APPLICABLE` | 1 | 1 | holds |

The first read after the write shows the state from before it. In C-01 the skew margin of the window
keeps that read from counting. In C-02 the clock is further ahead than declared, and the old state passes
for new. In C-03 the timestamps lie in the future, which is detected (`CLOCK_INCONSISTENT`). The usual
`settle_ms` of 500 hides the effect of the skew margin (C-01, C-02), so the runs of §10 do not show
that this margin is needed; an inconsistent timestamp (C-03) is detected with any `settle_ms`. C-02 lies
just above where the result changes: offsets from 101 to 198 still give `VERIFIED` in this world, 199
and above `APPLIED_GOAL_NOT_MET` until the timestamps become inconsistent. The row claims no boundary. The margin
of the expiry deadline has no effect in this lab at all: the target reports expiry and state by one and
the same clock. That margin is checked by the unit tests of the domain only.

## 9. Truth oracle

Replaces the clause list in `SIMULATED_TARGET.md` §10. A failed clause names its number. All clauses
are checked after a drain, in this order.

| # | Clause |
| --- | --- |
| O-1 | The effects come from at most one write. |
| O-2 | One write has more than one effect only if its request was duplicated (`REQUEST_DUPLICATED`) and the target has no working deduplication. Every effect is on the requested device and of the requested type. |
| O-3 | The number of `WRITE_SENT` entries equals the number of attempts in send state `SENDING` and is within the budget. |
| O-4 | `CONFIRMED_APPLIED` ⇒ an effect of a write of the same operation. |
| O-5 | `CONFIRMED_NOT_APPLIED` ⇒ no effect with the attempt's `write_number`. |
| O-6 | `VERIFIED` of a `STATE` action ⇒ the real device has the requested configuration. |
| O-7 | `VERIFIED` of an `EFFECT` action, `ATTRIBUTED`, `APPLIED_GOAL_NOT_MET` or `APPLIED_UNVERIFIED` ⇒ an own effect, as defined in `SIMULATED_TARGET.md` §10. |
| O-8 | `ALREADY_SATISFIED` ⇒ no write sent. `NOT_APPLIED` ⇒ no effect. |
| O-9 | `APPLIED_GOAL_NOT_MET` of a `STATE` action ⇒ the real device does not have the requested configuration. (The lab has no other writers.) |
| O-10 | Within the declarations, nothing is disputed: no `DISPUTED` resolution and no attempt with basis `CONFLICTING_EVIDENCE`. Not checked for a run with a `TargetDefect`, with a used false success, or with a clock offset larger than the declared skew (all three break a declaration, §1). No current run uses the offset exemption: seeded and generated plans stay within the skew, and C-02 and C-03 end without a dispute. It is exercised by an oracle unit test only. |

## 10. Seeded plans and tests

`lab.simulator.plan` has `SimulationPlan(seed, faults, late_arrival_ms, clock_offset_ms, offline)` and
`plan_from_seed(seed)`, with `seed` an integer from 0 to 2⁶³ − 1. It gives only faults within the
declarations. `offline` is absent or a pair (delay after the start, length); it is used only with the
queue preset.

The numbers come from SHA-256, not from a random module, so that a seed means the same on every Python
version. Draw `i` (from 0) below `n` is the first 8 bytes, big-endian, of
`SHA-256("actraforge-lab/1:" + seed + ":" + i)`, modulo `n`, with both numbers in decimal. Draws, in
order:

1. number of faults: below 5;
2. each fault: below 5, as `NONE`, `LOSE_REQUEST`, `LOSE_RESPONSE`, `DELAY_REQUEST`,
   `DUPLICATE_REQUEST`;
3. `late_arrival_ms`: 2000 + below 8001;
4. `clock_offset_ms`: below 201, minus 100;
5. offline or not: below 2, where 1 means offline;
6. offline delay: below 5001; then length: 1 + below 10000. Drawn only if offline.

Tests:

- **Tables.** Every row of §8, parsed from this document. For §8.2 the oracle fails with exactly the
  named clause.
- **Clock offset.** Every row of §8.3.
- **Seeds.** Seeds 0 … 199 for every definition, scenario and retry order: the oracle holds, and a
  second run gives the same result and the same trace bytes.
- **Property test.** The same over plans generated by Hypothesis within the bounds above.
- **Reproducible failing trace.** A naive caller that resends a reboot after every timeout, up to
  three sends, at the bare target. The smallest seed that gives effects from two writes is stored with
  its plan and full trace in `tests/fixtures/lab/naive_reboot_trace.json`. The test runs the stored seed
  and compares the bytes. Known values of `plan_from_seed` are checked as well.
- **Stateful harness** (`RuleBasedStateMachine`). One action per run, any definition and scenario.
  Most runs start with a write: an optional fault and an optional offline period, then read, evaluate,
  dispatch. After that, rules in any order: queue a fault, start an offline period, advance the clock,
  read the goal, query operations, hold back evidence of a query and ingest it later, record the
  evaluation, a whole reconciliation round, dispatch, seal, request cancellation (possible in a minority
  of runs only). After sealing or a cancellation request, a rule submits a dispatch intent directly to the
  domain, which must refuse it. After every rule, without a drain: O-1, O-3; `CONFIRMED_APPLIED`
  ⇒ the effect is already in the truth; `CONFIRMED_NOT_APPLIED` ⇒ no effect so far; a sealed resolution
  never changes; nothing is sent after sealing or after a cancellation request. At the end the whole
  oracle.
- **The harness reaches its states.** Over a fixed sample, a test requires at least
  these shares of runs: a write sent 80 %, two sends 10 %, a queued command 10 %, each fault other than
  `NONE` on a real send 5 %, `VERIFIED` 20 %, held-back evidence ingested 10 %, cancellation requested 5 %.
  The sample is fixed but shaped, and the shares depend on its shape, so it is stated here:
  - two groups of runs of at most 32 steps (at least 8): 160 valid examples with Hypothesis seed 0, and
    110 with seed 1 whose phases include a `target` phase that steers toward a second send (about 300
    runs in all, because invalid examples are counted too);
  - the cases are weighted: every `change` and `reboot` case of the queue preset 12 extra times, of the
    full profile 6 extra times, every other case once;
  - the fault of the first write, when there is one, is drawn from seven equally likely values: the five
    declared faults (`NONE` included) plus `DUPLICATE_REQUEST` and `DELAY_REQUEST` once more (revision 2;
    with `NONE` in place of the extra `DUPLICATE_REQUEST`, its share fell to 2.4 % once the driver queried
    in every round);
  - the denominator counts every run, also invalid ones, which only lowers the shares.
  Without the steering, "two sends" falls to about 12 %; without the weights, "a queued command" falls to
  about 4 %, below its minimum. A change of rules or weights must keep the shares, not lower the
  minimums.
- **The harness can fail.** With `DEDUP_IGNORED`, and separately with `EXPIRY_IGNORED`, the same rules find a
  violation by search, without a scripted sequence, in every one of 6 fixed seeds per defect, with 600
  examples per seed (revision 2; `EXPIRY_IGNORED` needs a late `DELAY_REQUEST` and is found later in the
  search, at worst near example 100, so the sample size, not the threshold, gives the margin). A seed
  that stops finding a defect is a signal to investigate, not to lower the threshold. The same harness
  without a defect finds no violation. The sample is fixed, so
  the result is the same every time.
- **Target.** Each rule of §2–§5, including: the boundaries of offline periods, deadlines (with both
  signs of clock offset) and fences; a stale worker's late write is refused by a fence and applied
  without one; `never_executed` is never given for a key that was applied or is pending.
- **Adapter.** Every row of EVIDENCE_MODEL §6.1 that a query can take, including an inconsistent
  timestamp, and the source of each kind.
- **What the seeded and generated runs show.** They show that this lab stays safe, not that every evidence
  rule is needed. The target really refuses late commands, so several timing rules could be broken without
  a wrong conclusion here. The tables of §8 and the domain tests cover those rules.
- **Taxonomy.** Every `WriteFault` except `NONE` and every `TargetDefect` appears in
  `FAILURE_TAXONOMY.md` §1, and every row id it cites (S, F, B or C) exists in §8 or in `SIMULATED_TARGET.md` §9.

## 11. Not in week 5

- Evidence pushed by the target: week 13, with signature verification.
- Fencing numbers issued by the runtime: week 12. Target-confirmed cancellation: week 17.
- Clock drift, several callers on one device, other writers, response delays longer than the timeout.
- Faults of queries. A lost query gives no evidence and is asked again.
