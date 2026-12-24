# ADR 0007 — Thin vertical slice: REST → PostgreSQL → Temporal → simulator

- **Status:** Accepted, revision 12
- **Date:** 2026-12-23 (revision 2 the same day, after an independent review: send-time cutoff check,
  snapshot statement order, the pre-dispatch transaction's place, exact retry policies, simulator time,
  durable grants, network isolation, complete shortcut list; revision 3 after the second review:
  deadline measured from before the send-start transaction, sequence propagation and a bound on
  steps without progress, the run's claim token, evidence ids, the `received_at` skew wait, connect
  time inside the deadline, `send` failures; revision 4 after the third review: skew is refused, not
  waited out; a hash mismatch fails the run; a per-send transport carries the deadline; progress-bound,
  claim and refused-send answers defined; revision 5 after the fourth review: how skew is measured and
  what a refusal does, the hash-mismatch exception, the wall clock injectable; revision 6 after the
  implementation review of the persistence half: commands without a run token, a step that applies
  nothing, evidence id conflicts and tenant checks at ingestion, the grant re-checked at send start
  under a share lock, decode errors, Compose secrets; revision 7 after the review of that fix round:
  the chooser's inputs and outputs, the token rule for non-run callers, explicit retry classes, the
  grant check after `intent_at`, required evidence ids outside the lab, the control API's world body;
  revision 8 after the review of the runtime half: name resolution inside the deadline, published
  ports only in a test override, refused send start and post-write defects, workflow defects fail the
  workflow, operation keys kept out of history, database timeouts below activity timeouts, one source
  for the target tenant, CI integration job; revision 9 after the review of that fix round: the smoke
  test's host-gateway probe must resolve, a static check of published ports, send defects before the
  send start, nondeterminism excluded from "fails the workflow", a total time budget for `send`;
  revision 10: the positive control of the host-gateway probe is a listener opened by the test; revision 11 after the
  review of that fix round: activity cancellation at worker shutdown, workflow cancellation, the
  `send` time budget stated as a target; revision 12: activities are never interrupted by an injected
  cancellation exception, because libraries can turn it into another error at any point)

## Context

Weeks 1–5 built the pure domain and an in-memory lab. Nothing yet runs as a service: no API, no
database, no workflow, no network between the runtime and a target. The lab driver stood in for the
runtime. Week 6 part 1 moved the driver's decisions into the domain (`RUN_LOOP.md`), so a runtime can
now run the same loop.

This ADR fixes the first end-to-end path for one action definition, with the smallest set of tables
and processes that keeps the safety rules of `AGENTS.md` §2. Where the slice does less than ADRs
0002–0006 require, or does it differently, that is stated here (§10, §11), never left silent.

## Decision

### 1. Processes and networks (local Compose)

| Service | What runs | Networks |
| --- | --- | --- |
| `postgres` | PostgreSQL | `runtime` |
| `temporal` | Temporal dev server (`temporal server start-dev`, Temporal's own image) | `runtime` |
| `migrate` | `alembic upgrade head`, then exits | `runtime` |
| `api` | FastAPI app (`actraforge.interfaces.api`) | `runtime`, `agent` |
| `worker` | Temporal worker (`lab.runtime.worker`: the runtime worker composed with the lab adapter) | `runtime`, `target` |
| `simulator` | Simulated device as a process (`lab.server`) | `target` |

- Only the api's HTTP port is the agent-facing surface (`agent` network, published).
- The simulator listens on a **wire** port (the device's exchanges, `target` network only) and a
  **control** port (lab only: world setup, faults, ground truth). The control port requires a control
  secret (environment variable, known to the tests only); it is published only by the test override
  (below). Compose has no default for the control secret or the target
  credential: it refuses to start if either is unset. Images are pinned to a version tag.
- `compose.yaml` publishes only the api's port. Postgres, Temporal, the control port and the wire port
  are published on `127.0.0.1` only by a test override (`compose.test.yaml`), for the integration tests
  whose worker runs on the host (development only, §10 S-7). On Docker Desktop a published host port is
  reachable from any container through the host gateway, so with the override the `api` container can
  reach them; that is why the base file publishes none of them. Network isolation is proven by the
  Compose smoke test (§8) on the base file alone, not by the in-process tests, together with a static
  check that `docker compose -f compose.yaml config` publishes ports on `api` only (on Linux a port
  bound to `127.0.0.1` is unreachable from containers, so only the static check catches a port added
  to the base file there).
- One command starts everything: `docker compose up --build` (README).

### 2. Packages and import rules

- `src/actraforge/application/`: use cases and `ports.TargetAdapter`, a `Protocol` with the operations
  the run loop needs (`render`, `write`, `read_state`, `operation_status`, `effect_events`), typed with
  public domain names only. No framework imports.
- `src/actraforge/infrastructure/`: `codec` (domain values ↔ JSON; no SQLAlchemy or Temporal imports, so
  the workflow sandbox can load it), `db` (SQLAlchemy models, repositories, Alembic migration),
  `temporal` (workflow, activities, worker factory `create_worker(adapter, …)`).
- `src/actraforge/interfaces/`: the FastAPI app and authentication.
- Layering: `domain` ← `application` ← `infrastructure`, `interfaces` (`AGENTS.md` §3); a test checks it.
  Every module takes domain names from `actraforge.domain` only (`DOMAIN_API.md` §2).
- `src/actraforge` never imports `lab` (SL-1). The worker that needs the lab adapter is started from
  `lab.runtime.worker`.
- New lab packages outside the SL-4 sandbox (`SIMULATED_TARGET.md` §2, revision 5):
  - `lab.server`: the simulator process; standard library only; imports `lab.simulator.*`; never
    imports `actraforge`, `lab.adapters`, `lab.scenarios` or `lab.runtime`.
  - `lab.runtime`: the HTTP transport (implements `Transport` with `httpx`) and the worker entry point.
    It imports `actraforge.domain`, `actraforge.application.ports`,
    `actraforge.infrastructure.temporal` (worker factory only), `lab.adapters`,
    `lab.scenarios.definitions` and `Transport`, `Delivered`, `TimedOut`, `Clock` of `lab.simulator`.
- `lab.simulator.clock` gains a `Clock` protocol (`now -> int`); `DeviceAdapter.clock` is typed with it.

### 3. Identity and authorization (slice level)

- **Authentication.** Static bearer tokens from a configuration file mounted into `api` (development
  only, S-8). Each token maps to a `Principal` (ADR 0003). The tenant is the principal's tenant, never
  a request field (INV-14).
- **Grants.** Which principal may act on which device is a durable, revocable row in PostgreSQL
  (`device_grant`, §4), as ADR 0003 §2 asks of grants. Seeded at start-up from the configuration file. Grant reads in the pre-dispatch and send-start
  transactions use `SELECT … FOR SHARE`; revocation updates the row (and inserts a revoked row if none
  exists), so a revocation and a grant check serialise. Removing a grant from the configuration does
  not revoke it (S-20).
- **Authorization is checked three times** (ADR 0004 §5, ADR 0003): at admission in the API, in the
  dispatch-intent transaction (§5) and in the send-start transaction (§5), the last two against the
  principal stored with the action. Admission failure: `403`, nothing created. Intent failure:
  `RecordRejection(AUTHORIZATION_DENIED)` in that transaction, no intent. Send-start failure:
  `RecordSendAborted` instead of `RecordSendStarted`, nothing sent; the next `step` dispatches again
  and the intent check rejects.
  Unknown ids and other tenants' actions give the same `404` (INV-14).
- **Target credential.** Only the `worker` holds the simulator's write credential (ADR 0003 §7, INV-13),
  as an environment variable. The api has neither the credential nor a route to the `target` network.
  The simulator refuses every other credential (`SIMULATED_TARGET.md` W-2, `UNAUTHORIZED`).
- **Temporal is a trusted internal service** with no authentication in the slice (S-7). Activities
  therefore take identifiers only (tenant, action id, attempt id, expected sequence) and the run's claim
  token, never request bytes or keys: the send activity re-renders the request from PostgreSQL and checks its
  `target_request_hash` before sending. The workflow checks that its input matches its workflow ID.

### 4. Persistence

Tables (one Alembic migration):

| Table | Key | Content | Writes |
| --- | --- | --- | --- |
| `action` | (`tenant_id`, `action_id`) | definition name, principal (codec JSON), payload (canonical JSON), `sequence`, `lifecycle`, `state` (codec JSON of `ActionState`), `created_at` | updated by commands |
| `evidence` | (`tenant_id`, `watermark`); unique (`tenant_id`, `evidence_id`) | codec JSON of `EvidenceRecord`, correlation value (indexed, canonical string per correlation kind), `ingested_at` | insert only |
| `tenant_watermark` | `tenant_id` | last watermark | updated by ingestion |
| `lifecycle_event` | `event_id` | (`tenant_id`, `action_id`, `sequence`) unique, codec JSON of `LifecycleEvent` | insert only |
| `device_grant` | (`tenant_id`, `principal_id`, `device_id`) | `revoked_at` (nullable) | seeded; revoked by tests |

- **Isolation: READ COMMITTED** (ADR 0004 §1 relies on nothing stronger).
- **A command is one transaction**, in this order:
  1. `SELECT … FOR UPDATE` the `action` row. If the caller is a run (it passes a run token),
     `state.claim_token` is set and differs from that token, apply nothing and return `not_claimed`.
     A caller that is not a run (API, operator) passes no token and skips this check. Independently
     of G-C, a command that carries a claim token must carry exactly the caller's run token; for a
     caller without one, every such command is refused with `CLAIM_TOKEN_MISMATCH` and nothing is
     applied (so a non-run caller cannot use a claim token it has read). If `sequence` differs from the
     expected sequence the caller passed, apply nothing and return `stale` with the current sequence.
  2. Read `tenant_watermark` → `W` (no row: `W = 0`).
  3. Read the evidence of the tenant with `watermark ≤ W` whose correlation value is one of the action's
     attempt ids, operation keys or goal resource key, in watermark order (`STATE_MACHINE.md` §4). The
     context's `evidence_watermark` is `W`.
  4. Read `runtime_time` = `clock_timestamp()` in epoch milliseconds. If a snapshot record has
     `received_at > runtime_time`, apply nothing and return `refused` with `CLOCK_REGRESSION`
     (`STATE_MACHINE.md` §4 forbids such a context). Ingestion never commits such a record against
     the same clock, so this fires only if the database clock moved back; the step activity treats
     it as transient (`RUN_LOOP.md` rule 3.4).
  5. Choose the command under the lock, from the state and context just read (the `step` activity
     runs `next_step` here). The chooser receives the open transaction, the stored action (principal,
     payload, definition name), the state and the context; it returns a command or none, plus a value
     the transaction hands back to the caller (the chosen step, the attempt id). It may run further
     statements in the transaction, such as the grant check of §3, after `runtime_time` was read: the
     grant's share lock is held to commit, and a clock reading taken before a check only moves the send
     deadline earlier (`ACTION_CONTRACT.md` §8.2, revision note of 2026-12-23). A step that applies no command (`ReconcileStep`, `WaitStep`,
     `StartSendStep`, `FinishedStep`, `StopStep`) commits nothing and returns the step.
     Otherwise `apply` with commands that carry the run's token (never `state.claim_token`, so G-C
     fences a second run); if an event results, update `action` (state, sequence, lifecycle), insert
     the event, commit. Every command transaction returns the action's `sequence` after it and the
     `runtime_time` it used.
  
  Ingestion holds the `tenant_watermark` row lock until it commits, so every record with
  `watermark ≤ W` is committed and visible to step 3: the snapshot is complete. The action row lock
  makes `INTENT → SENDING` and `INTENT → ABORTED` single-winner (ADR 0004 §5).
- **Ingestion** is its own transaction, separate from any command (the following `RecordEvaluation` is
  a command transaction of its own): `INSERT … ON CONFLICT DO NOTHING` the tenant's watermark row,
  `SELECT … FOR UPDATE` it. Every record's `tenant_id` must be the ingesting tenant (no `None`), and
  so must the tenant of a resource-key correlation; otherwise nothing is ingested and the error is
  non-retryable. Once the lock is held, measure the clocks: read the worker's wall clock
  `w1`, then `ts = clock_timestamp()` in a statement of its own, then `w2`.
  - `w1 − ts > 50 ms`: the worker is certainly ahead. Roll back and fail **without retry**
    (`ClockSkewRefused`): waiting or retrying would hide a skewed clock, and a worker clock ahead of
    PostgreSQL could make an early read count as after the reference point (EVIDENCE_MODEL §6.1–§6.2).
    The records are dropped.
  - Otherwise, if `w2 − ts > 50 ms` (the round trip makes it unclear) or `max(received_at) > ts`, roll
    back and retry the ingestion after 50 ms (retryable, at most 5 times; then fail as retryable).
  - Otherwise assign the next watermarks in order; insert each record with
    `ON CONFLICT (tenant_id, evidence_id) DO NOTHING`. If a conflicting row exists, its stored record
    must equal the new one; otherwise roll back and fail **without retry** (`EvidenceIdConflict`):
    dropping a different record silently would leave the snapshot incomplete (`STATE_MACHINE.md` §4).
    Commit. Gaps in the watermark sequence (a retried
    ingestion whose rows already exist) are allowed: only order matters (`STATE_MACHINE.md` §4).
  
  A worker clock behind PostgreSQL is not refused: its reads look earlier than they were, so they count
  less, never more. A transaction never waits for an
  action lock while it holds the tenant lock.
- **Evidence ids.** The runtime gives the adapter an id source that yields `uuid4` strings
  (`DeviceAdapter` takes an injected id iterator; the lab driver keeps its counter). `lab.runtime`
  always injects the `uuid4` source, and a test checks that every adapter the worker builds has it;
  the conflict check above is a second line of defence, not the mechanism. An id is assigned once,
  when the record is built, so a retried insertion of the same record is a no-op, and a restarted worker
  never repeats an id.
- **Codec.** Frozen dataclasses, enums, tuples and canonical values map one to one; `decode(encode(x))
  == x` is a property test over the domain generators. Nothing else reads the JSON. Decoding malformed
  JSON raises one error type (`CodecError`), never a domain constructor's `TypeError` or a
  `RecursionError`; it is non-retryable.
- **Clocks.** `runtime_time` and `intent_at` come from PostgreSQL; `received_at` and exchange windows
  from the worker's wall clock. The slice assumes one host clock (S-12): the worker compares its clock
  with `clock_timestamp()` at start-up and refuses to start if they differ by more than 50 ms, and every
  ingestion repeats the check (above), so drift after start fails the ingestion instead of entering the
  evidence. On `ClockSkewRefused` in any activity, the activity fails non-retryably (the workflow fails,
  S-6) and the worker process stops polling and exits, so that its restart goes through the start-up
  check again.

### 5. Workflow and activities

- One workflow per action, ID `action/{tenant_id}/{action_id}`, ID reuse policy `REJECT_DUPLICATE`,
  conflict policy `FAIL`, no workflow retry policy, no timeouts (ADR 0002, ADR 0005 §3). Input: tenant
  and action id; the workflow checks them against its ID.
- Claim token: `workflow.uuid4()` at the first step; the `claim` activity applies `Claim` with it.
  `CLAIM_ALREADY_HELD` (this run's token) counts as claimed; `CLAIM_HELD_BY_OTHER_RUN` and
  `LIFECYCLE_NOT_ALLOWED` answer `not_claimed`. Every later command activity takes the same token; a
  `not_claimed` answer ends the workflow without doing anything else (ADR 0005 §3).
- Policy: a constant in workflow code, `RunPolicy(poll_interval_ms=1000, max_waits=120,
  resend_before_reconcile=False)`. The workflow holds `RunProgress` and the last known `sequence`, and
  loops:
  1. **`step` activity** (one transaction, §4 order): `next_step`. If the step is `EvaluateStep`,
     `SealStep` or `AbortSendStep`, apply its command. If it is `DispatchStep`, this transaction is the
     **pre-dispatch transaction**: re-check the grant (a failure applies `RecordRejection` instead),
     take the operation key from the plan or generate one with `secrets.token_urlsafe(32)` (AC-40),
     compute `expires_at` from `intent_at` = `runtime_time`, render through the adapter, build the
     `AttemptRecord`, apply `RecordDispatchIntent`. Return (step, applied, attempt id, new sequence) as
     codec JSON. A `DispatchStep` that ends in a rejection returns `applied = false`. The returned
     `DispatchStep` carries its plan's kind only (operation key and expiry set to none): history never
     holds an operation key (§3), and `record_step` does not read them.
  2. The workflow carries out the rest: `ReconcileStep` → `reconcile` activity (query, ingest), timer
     `wait_ms`, `observe` activity (read the goal, ingest; then a command transaction applying
     `RecordEvaluation`); `StartSendStep` → `send` activity; `WaitStep` → timer;
     `FinishedStep` → end; `StopStep` → end (S-6).
  3. `record_step` (pure, in the workflow). Every activity that runs a command returns the action's
     sequence afterwards, also on `stale`, and the workflow adopts it. A `send` that failed or timed out
     returns nothing; the workflow then calls `step` with an unknown expected sequence, and `step` applies
     nothing and answers `stale` with the current sequence. A `stale` answer is recorded as not applied
     and the loop asks again.
  4. **Progress bound.** A counter of consecutive `stale` answers and command steps that were not applied
     is reset by any applied command, any completed effect activity (`reconcile`, `observe`, `send`) and
     any timer, including one of 0 ms. A `send` that returns `applied = false` without a sequence did
     not get as far as its start transaction's answer, so it counts as not applied and resets nothing. Above 10 the workflow fails (S-6). This also bounds a refused
     abort (`RUN_LOOP.md` §6).
- **`send` activity** (the only write):
  1. Load the attempt and re-render the request from PostgreSQL; if its `target_request_hash` differs
     from the attempt's, do not start: apply `RecordSendAborted` (nothing may be sent), then fail the
     workflow with the non-retryable error `RequestHashMismatch` (S-6). A mismatch can only come from a code defect; continuing
     would dispatch and abort new attempts without end, since aborted attempts use no budget (AC-43).
  2. Read `m0` (monotonic) and `w0` (wall clock), **then** run the command transaction applying
     `RecordSendStarted`, after re-checking the grant (§3; revoked: apply `RecordSendAborted`, return
     `applied = false`). If it is refused (cutoff, cancellation, `EVALUATION_NOT_CURRENT`,
     `CLOCK_REGRESSION` from the repository or the domain, …), return the sequence with
     `applied = false`, never an activity failure; the next `step` gives rule 3.1 or 3.3. If it applies, it returns the
     time left in milliseconds, `left = cutoff − runtime_time`. The cutoff is
     `intent_at + max_dispatch_latency_ms − max_transit_ms` (`ACTION_CONTRACT.md` §8.2); for an attempt
     that is not the first of its operation it is the earlier of that and the window deadline
     `first_intent_at + dedup_window_ms − max_dispatch_latency_ms − max_clock_skew_ms`
     (`RECOVERY_DECISION_TABLE.md` §5; `device_queue` has no window and never reaches this branch).
     The deadline holds while both `monotonic() < m0 + left / 1000` and `wall() < w0 + left` (seconds and
     milliseconds respectively): the monotonic clock does not advance while the host sleeps, the wall
     clock may jump, so both must agree. Because `m0` and `w0` are read before PostgreSQL reads
     `runtime_time`, any delay in the transaction or its acknowledgement makes the deadline earlier,
     never later. PostgreSQL's and the worker's clocks are never compared.
  3. The activity builds, for this one send, an `HttpTransport` bound to the deadline and the injected
     clocks, and an adapter around it (`Transport` and `TargetAdapter` keep their signatures). The
     transport resolves the target's host name first, then checks the deadline, then connects to the
     first resolved address only (the `Host` header keeps the name): the deadline check sits
     **immediately before connecting**, with no name lookup between them; if it has passed it does not
     connect and returns `TimedOut`, and the attempt stays `SENDING` with outcome `UNKNOWN`
     (`STATE_MACHINE.md` §3.3, §5.3).
  4. Send once with `httpx`: a new connection per write (no keep-alive, no retries); connect and pool
     timeout = the time left to the deadline; write timeout ≤ `max_transit_ms` (per operation in `httpx`;
     that this bounds transit is an assumption of the slice); read timeout 10 s. Every timeout,
     connection error or non-200 status is `TimedOut`.
  5. Ingest the write result and apply `RecordEvaluation`. These database steps retry inside the
     activity (at most 5 times, 200 ms apart; ADR 0004 §8 allows retrying the database part), except a
     refused clock check (§4), which is not retried, and except a defect (`EvidenceIdConflict`,
     `EvidenceTenantMismatch`, `CodecError`), which fails the activity non-retryably. If they still fail, the result is lost: the attempt stays `UNKNOWN`, which reconciliation can resolve; the activity then
     returns normally without a sequence (the next `step` answers `stale`).
  
  If the worker cannot tell whether step 2 committed, it does not send. A failure before step 2
  commits is not a lost result, since nothing was sent: a retryable infrastructure error (database
  connection, lock or statement timeout) returns `applied = false` without a sequence (the next `step`
  answers `stale`; the progress bound limits repeats), and any other error (a code defect such as a
  missing attempt or a resend without a window) fails the activity non-retryably as `SendDefect`, which
  the workflow re-raises; otherwise dispatch and abort could repeat without end (AC-43). The workflow catches every
  failure or timeout of `send`, records the step as applied (`RUN_LOOP.md` §6) and goes on to
  reconciliation; a `send` failure never fails the workflow, **except** `RequestHashMismatch` (step 1),
  `ClockSkewRefused` (§4), `SendDefect` and the defects of step 5, which the workflow re-raises.
  
  The deadline is checked before connecting, not again between connecting and writing: the cutoff
  already subtracts `max_transit_ms` from `max_dispatch_latency_ms`, and the connect timeout is the time
  left, so the slice accepts that the request bytes leave at most within that margin.
  The two-clock deadline fails only if the host sleeps and the wall clock steps back at the same time;
  the slice accepts that double fault.
- **Retry policies** (set where the workflow schedules each activity):
  - `send`: `maximum_attempts = 1`, `start_to_close_timeout = 60 s`. The activity keeps its own budget
    below that: step 5's database retries stop once 40 s have passed since the activity started (the
    result is then lost). This is a target, not a guarantee: an operation started just before 40 s may
    run several statements. If the 60 s pass, Temporal reports a timeout and the workflow reconciles.
  - `claim`, `step`, `reconcile`, `observe`: `maximum_attempts = 5`, initial interval 1 s, backoff 2,
    maximum interval 10 s, `start_to_close_timeout = 30 s`. Each is a transaction whose effect
    `next_step` re-derives; the expected `sequence` makes a late, timed-out instance apply nothing.
  - Any other exception raised in workflow code (a `NextStepError` from `record_step`, an assertion)
    fails the workflow (S-6) instead of retrying the workflow task forever. A nondeterminism error is
    excluded: it keeps Temporal's default (the workflow task retries until a fixed worker is deployed),
    so a faulty deploy does not fail every running workflow (S-16).
  - **Activities are not interrupted.** By default Temporal raises its `CancelledError` inside a running
    activity thread, at any instruction, when a worker shuts down. A library in the middle of a call can
    turn it into another error (a `ProgrammingError` or `StatementError` that looks like a defect) or
    leave a transaction open. Every activity is therefore registered with
    `no_thread_cancel_exception=True`. A worker that shuts down stops taking work and waits for its
    running activities; their results are reported as usual. Their database and network timeouts bound
    that wait in ordinary failures, not in every one (S-22). A worker that is killed instead loses them: Temporal times the activity out, then retries it, or, for
    `send`, the workflow reconciles. In both cases nothing is classified as a defect because of a
    shutdown.
  - **Workflow cancellation** is not a feature of the slice (S-17) and nothing in it requests one. If an
    operator cancels a workflow through Temporal itself, the run ends or goes on depending on where it
    was, and the action can stay `RUNNING` without a run (S-6).
  - Database sessions of the worker set `lock_timeout` 5 s and `statement_timeout` 10 s, below every
    activity's `start_to_close_timeout`, so an activity that waits on a lock fails before Temporal
    gives up on it; the send-start transaction's own cutoff check remains the last guard.
  - The `claim` activity retries a `stale` answer at most 10 times, then fails retryably.
  - Every error an activity can meet is classified by its exact type, never by a base class:
    retryable are `ClockSkewAmbiguous`, a `CLOCK_REGRESSION` answer (a repository `refused` result,
    §4 step 4, or a `NextStepError`, rule 3.4) and database connection errors; non-retryable are other
    `NextStepError`s, `ClockSkewRefused`, `EvidenceIdConflict`, `EvidenceTenantMismatch`,
    `ActionNotFoundError`, `CodecError` and `RequestHashMismatch`. Each infrastructure error type
    states its class in code (a `retryable` attribute), and a test lists every type with its class.
    Infrastructure errors do not derive from `ValueError` or `TypeError` (`NextStepError`, a domain
    type, does; it is matched by type). Exhausted retries and the progress bound fail the workflow; the action stays
    `RUNNING` without a run (S-6). `send` is the exception above.
- Activities exchange codec JSON strings, so history holds no converter-dependent objects. `next_step`
  runs inside the `step` activity (`RUN_LOOP.md` §9): the evidence snapshot never enters history.

### 6. API

- `POST /v1/actions` `{ "definition": "<name>", "payload": {…} }`, bearer token: authenticate, check the
  grant, `admit`, insert the action in `PENDING`, apply `RequestStart`, commit, start the workflow (S-1).
  `202` with `action_id`. If the start fails or answers "already started", still `202` (the action
  exists; S-1 covers a missing run).
- `GET /v1/actions/{action_id}`: lifecycle, resolution, attribution, attempts (number, send state,
  outcome), events. Tenant-scoped.
- Only `device_queue.update_config` with its profile (`lab.scenarios.definitions`) is registered,
  through configuration (S-4): a JSON file of codec-encoded `(ActionDefinition, TargetProfile)` pairs
  keyed by definition name, named by `ACTRAFORGE_DEFINITIONS_FILE`, read by the api and the worker
  (`src` never imports `lab`, SL-1). The file lives in `lab/runtime/` and a test checks it equals the
  codec encoding of the lab definition, so the two cannot drift.
- Authentication configuration (S-8): a JSON file named by `ACTRAFORGE_AUTH_FILE` with `tokens`
  (token → principal kind, id, tenant, subject) and `grants` (tenant, principal id, device), seeded
  into `device_grant` at api start-up. Tokens are compared with `secrets.compare_digest`; a missing or
  unknown token is `401`. The target tenant (S-15) has one source, `ACTRAFORGE_TARGET_TENANT`, set once
  in Compose and read by the api and the worker; neither has a default.

### 7. Simulator process

- `lab.server` wraps one `SimulatedWorld`, created through the control port with
  `start_ms` = the current wall-clock epoch millisecond and **zero simulated transit**
  (`request_ms = response_ms = timeout_ms = late_arrival_ms = 0`): the real HTTP exchange provides the
  time an exchange takes, and the simulated clock never runs ahead of wall time.
- Control requests are authenticated before anything else; an unauthenticated one changes nothing,
  not even the clock.
- Before handling any request, under one lock, the server moves the world's clock forward to the
  current wall-clock millisecond (never backwards) and drains due events.
- Wire port: `POST /write`, `POST /query`; credential in a header, device bytes as body. A `TimedOut`
  from the simulated transport closes the connection without an answer.
- Control port (control secret required): create the world (body: `features`, `credentials` mapping
  each accepted credential to its tenant, `devices`; any `DeviceFeatures`, with non-negative feature
  times: the definition's profile needs them, e.g. `device_queue` renders `expires_at`. S-11 limits
  faults and world controls, not features: no control takes a device offline or offsets its clock),
  queue write faults, read a serializable **truth view** (`POST /truth`, since it ends the world) (truth entries, the real device state, defects,
  false-success use, clock offset, trace). Reading the truth view drains the world and ends it: no wire
  request is served afterwards.
- Supported faults in the slice: `NONE`, `LOSE_REQUEST`, `LOSE_RESPONSE`. Delayed and duplicated
  requests wait for week 9's time handling (S-11).

### 8. Acceptance

Integration tests (`tests/integration`, marker `integration`, skipped unless
`ACTRAFORGE_INTEGRATION=1`; CI runs them, and the smoke test, in a separate job with Compose; the week
gate's "CI green" includes that job). Postgres, Temporal and the
simulator run in Compose; the tests run the api (ASGI, in-process) and the worker (in-process, started
and stopped by the test) so that timing is under the test's control. One smoke test uses the `api`
and `worker` services of Compose end to end.

- **Rows.** F-01, F-04 and F-05 (`SIMULATED_FAULTS.md`) through the API: the lab rows' resolution,
  attribution, writes and deliveries, and the truth oracle (O-1…O-10, refactored to take the truth view
  of §7 instead of a live world) on the action read from PostgreSQL. Real time differs from the lab's
  simulated timings; a runtime result that differs from the lab row is a finding to report, never a
  reason to edit the row or the test.
- **Evidence ids.** A worker restarted in the middle of an action that wrote (between the send and its
  reconciliation) produces no duplicate evidence id and no `EvidenceIdConflict`.
- **Bypass.** An agent token sent to the simulator wire port is refused, so is a write with no
  credential; the truth view shows no write. The `api` service cannot open a connection to
  `simulator` (not on the `target` network), and its environment has no target credential.
- **Authorization.** Another tenant's action is `404`; an ungranted device is `403`; a grant revoked
  after admission and before the worker runs gives `REJECTED` with `AUTHORIZATION_DENIED` and no write
  (the test admits with the worker stopped, revokes, then starts the worker). A grant revoked after
  the intent commits and before the send starts gives an aborted attempt and no write (the send-start
  check, §3).
- **Hash mismatch.** A re-rendered request that differs from the intent's hash aborts the attempt,
  sends nothing and fails the workflow with `RequestHashMismatch`.
- **Network isolation (smoke test, base Compose file).** From the `api` container: no connection to
  `simulator` on either port, and none to the host gateway (`host.docker.internal`, mapped to
  `host-gateway` by a smoke-only override so it resolves on Linux too; a name that does not resolve
  fails the test) on the wire, control, Postgres or Temporal ports. Positive control: the test opens
  a listener on the host, on all interfaces and an ephemeral port, for the length of the probe only,
  and the `api` container must reach it through the same name. It accepts and closes connections and
  serves nothing. The api's published port cannot play this part: it is bound to `127.0.0.1`, which
  containers cannot reach on Linux, and that binding stays. The worker container can connect to
  `simulator:8081` (negative control).
- **Send timing.** With an injected monotonic or wall clock (`create_worker(adapter, *, monotonic=…,
  wall=…)`, defaults `time.monotonic` and `time.time`) that jumps past the deadline (one test for each
  clock), the send activity sends nothing, the attempt stays
  `SENDING`/`UNKNOWN`, and the truth view shows no write (oracle O-3 is not applied to this test).
- **Write retries.** The workflow history's `ActivityTaskScheduled` event for every `send` has
  `maximum_attempts = 1`, and a `send` activity that raises runs exactly once.
- Unit and property tests keep running without Docker.

### 9. Not allowed, even in the slice

Write activity retries or hidden client retries; a write without a committed send start; a send after
its deadline; request bytes or keys from activity arguments; tenant from the request; an agent-reachable
path to the target credential or to Temporal.

### 10. Shortcuts (each closed in a named week)

| Id | Shortcut | Risk while it stands | Closed in |
| --- | --- | --- | --- |
| S-1 | No outbox: the workflow starts after the admission commit. A crash between the two leaves a `START_REQUESTED` action with no run. | An action never runs; it never runs twice. | 7 (outbox), 8 (dispatcher) |
| S-2 | No request idempotency key: two identical `POST`s create two actions. | Duplicate actions from client retries. | 7 |
| S-3 | No reservation table, conflict check or fencing (ADR 0004 §4, §7). | Interleaved writes on one device. | 7–8 |
| S-4 | One definition from configuration; no registration API. | None beyond scope. | 9 |
| S-5 | No approvals, no delegation chain (`acting_for` unused). | None: such requests are refused. | 9, 10 |
| S-6 | `StopStep`, exhausted retries and activity failures end the workflow and leave the action `RUNNING` without a run (no continue-as-new, no review reason). Departs from ADR 0005 §4–§5. | An unresolved action without a run; found by a query on `RUNNING` actions without a run. | 9 |
| S-7 | Temporal without authentication; Postgres has a fixed development password; with the test override, Postgres, Temporal, the control port and the wire port are published on `127.0.0.1` (and reachable from containers through the host gateway on Docker Desktop). | Anyone on the host can schedule activities (activities take identifiers only, §3). | 15 |
| S-8 | Static tokens in a file, no rotation. | Development only. | 15 |
| S-9 | No projection; events are written by commands and read by `GET` (ADR 0005 §6). | None for safety. | 8 |
| S-10 | Attempts live inside the `ActionState` JSON that each command replaces, not in an append-only table (ADR 0005 §1, `AGENTS.md` §2 rule 6). Evidence and events are insert-only. | History could be rewritten by a faulty command; the domain's append-only checks (ST-1) still apply to every new state. | 8 |
| S-11 | Faults limited to `NONE`, `LOSE_REQUEST`, `LOSE_RESPONSE`; no clock offset, offline or expiry rows on the runtime. | Time-dependent behaviour untested on the runtime. | 9 |
| S-12 | One host clock assumed for PostgreSQL and the worker: checked at start-up and at every ingestion, refused when the worker is more than 50 ms ahead. | Worker timestamps may be up to 50 ms ahead, so a read up to 50 ms early can count as after the reference point; the slice accepts this on one host and does not widen the windows (EVIDENCE_MODEL §6.1). A worker that drifts ahead stalls all actions with a write (their runs fail) until it restarts. | 13 |
| S-13 | No audit log (INV-19); no operator commands exist yet. | None until operator commands. | 10 |
| S-14 | Evidence stored as codec JSON; no `content_ref` or redaction schema. | Raw evidence content in the database. | 13 |
| S-15 | The worker holds one simulator credential, which the simulator maps to one tenant; admission refuses (`403`) actions of any other tenant. | Only one tenant can act on the target. | 9 |
| S-16 | No replay tests of workflow histories in CI. | A workflow change could break running workflows. | 9 |
| S-17 | No cancellation endpoint. | Actions cannot be cancelled through the API. | 9 |
| S-18 | Reconciliation reads are not grant-checked; they continue after a revocation. | A revoked principal's pending action is still observed (never written). | 9 |
| S-19 | `max_waits = 120` instead of `None` with continue-as-new (`RUN_LOOP.md` §6). | Long reconciliation stops (see S-6). | 9 |
| S-20 | Grants seeded from configuration, keyed by principal id without the principal kind; removing one from the configuration does not revoke it. | A grant outlives its configuration line until revoked in the database. | 9 |
| S-21 | The goal-resource snapshot reads all of the tenant's evidence for that resource; `evidence` and `lifecycle_event` are insert-only by code, not by database rules; no index for the S-6 query. | Snapshot cost grows with history; a faulty statement could rewrite evidence. | 8 |
| S-22 | The worker process does not handle `SIGTERM`, so an ordinary container stop ends as a kill, not as a drained shutdown. A drained shutdown has no hard limit: name lookup is unbounded and a network partition can hold a database call past its server-side timeout. | Slower recovery (activity timeout, then retry or reconciliation); never a second write. | 8 |

### 11. Relation to ADR 0004 §5

ADR 0004 §5 places the pre-dispatch transaction inside the write activity. The slice runs it in the
`step` activity, which may retry, and the send start in the `send` activity, which may not. This is
safe: G-I allows at most one attempt in `INTENT`; a retried `step` that finds an intent the workflow
does not know (`pending_send` unset) aborts it (`RUN_LOOP.md` rule 3.5), and Temporal accepts only one
completion per activity, so the workflow never sends from an orphaned intent; the send itself still
needs a committed `INTENT → SENDING`. Week 9 decides whether ADR 0004 §5 is amended to this split.

## Consequences

- The runtime runs the same decision code as the lab, so the lab tables can move onto it in week 9.
- Compose, PostgreSQL and Temporal are needed for integration tests; unit tests stay Docker-free.
- Integration rows take seconds each, in real time.
- New runtime dependencies: `fastapi`, `uvicorn`, `sqlalchemy`, `psycopg[binary]`, `alembic`,
  `temporalio`, `httpx`.

## Alternatives considered

- **`next_step` inside workflow code.** Deterministic, but the evidence snapshot would enter history.
- **Attempts as their own table now.** Closer to ADR 0004 §5, but the action row lock already gives the
  single winner; it comes with the projection (week 8).
- **Simulator in the worker process.** No network: the bypass test would prove nothing.
- **Simulated transit kept in the server.** The simulated clock would run ahead of wall time after every
  exchange and fault, which breaks device timestamps.

## Verification

The tests of §8; the layering test of §2; the lab import rules (`SIMULATED_TARGET.md` §2 revision 5);
the codec round-trip property; the start-up clock check; the history check of the `send` retry policy.
