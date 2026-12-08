# Reading notes: durable execution, idempotency, gateways and device commands

Status: revision 1 (2026-12-08). Design input, not a product comparison or market study. It
extends [`HARNESS_READING.md`](HARNESS_READING.md), which covers agent harnesses. Open-source
projects were read at the pinned commit below, without building or running them; file references
are relative to the repository root at that commit. Vendor documentation was read on 2026-12-08
and is summarized, not quoted: its wording was not checked verbatim and can change. Statements
marked *inference* were derived from code structure or documentation and not confirmed by a test.

## Pinned revisions and sources

| Area | Project | Repository or source | Commit / version | Date |
| --- | --- | --- | --- | --- |
| Durable execution | Temporal Python SDK | `temporalio/sdk-python` | `6587faaac460a4aecb74fe689ac480589bbe69c3` | 2026-12-07 |
| Durable execution | DBOS Transact | `dbos-inc/dbos-transact-py` | `060bc7c004b6aa89a544b4ca73c0782f36f4e8f9` | 2026-12-07 |
| Durable execution | Restate Python SDK | `restatedev/sdk-python` | `26dc900317b7c7b9f6020eef874acc8952a084fc` | 2026-11-24 |
| Durable execution | Inngest Python SDK | `inngest/inngest-py` | `1ae076f4232a0e0be51f99b1ce62d4cb779ffc11` | 2026-11-02 |
| Idempotency | Powertools for AWS Lambda (Python) | `aws-powertools/powertools-lambda-python` | `0bbc252e8bebba15057e3a7e9dff73fb6e6725ec` | 2026-11-25 |
| Idempotency | IETF Idempotency-Key header | `draft-ietf-httpapi-idempotency-key-header` | draft-09 | 2026-11-21 |
| Idempotency | Stripe idempotent requests | `docs.stripe.com/api/idempotent_requests` | live page | read 2026-12-08 |
| Outbox | Debezium outbox event router | `debezium.io` reference, stable | live page | read 2026-12-08 |
| MCP | MCP specification and schema | `modelcontextprotocol/modelcontextprotocol` | `1df64b25288f208a4a5f82558f968197053e2cf2` | 2026-12-06 |
| Gateway | MCP Context Forge | `IBM/mcp-context-forge` | `61c608d4bc256b28b1bb7df7897817a68eda6000` | 2026-12-07 |
| Gateway | Docker MCP Gateway | `docker/mcp-gateway` | `4b5180c5ba8e1b456c53b36b7f90f17964131a16` | 2026-11-19 |
| Guardrail | Invariant analyzer | `invariantlabs-ai/invariant` | `2340fe2d9cd619f73d5b67fa05bf8a08c7cad515` | 2026-01-12 |
| Device commands | ThingsBoard | `thingsboard/thingsboard` | `e82b950e549d07c3a1e1d90f7a5b9a14711c7b1d` | 2026-12-07 |
| Device commands | Eclipse Hono | `eclipse-hono/hono` | `b92b536fdea499990b83981f45f00df4d4b02ad3` | 2026-12-08 |
| Device commands | AWS IoT Jobs, Device Shadow | AWS IoT developer guide | live pages | read 2026-12-08 |
| Device commands | Azure IoT Hub direct methods, cloud-to-device messages | Azure IoT Hub developer guide | live pages | read 2026-12-08 |

Questions asked of each: What happens when a side-effecting call times out or its process dies
after the effect? Is the call retried, by default and on which errors? Is there an unknown-outcome
state? How are duplicates detected (key scope, fingerprint, retention, in-progress requests)? What
are approvals and policies bound to? What does a timeout or expiry establish about execution?

## Durable execution

All four record a step's result only after the step function returns, so a crash between the
external effect and the record re-runs the step. None has an unknown-outcome state for steps, and
none passes an idempotency key to the external system on its own.

- **Temporal.** An activity without a retry policy uses the server default (*inference*: unlimited
  attempts with backoff); the SDK's `RetryPolicy` has `maximum_attempts=0`, meaning no maximum
  (`temporalio/common.py:53-56`). Errors are non-retryable only when raised as
  `ApplicationError(non_retryable=True)` or listed by type name. `start_to_close_timeout` applies
  per attempt (`temporalio/workflow/_activities.py:291-292`); a timeout surfaces as `TimeoutError`
  with its type and the last heartbeat details, and the SDK draws no conclusion about whether the
  call applied. A duplicate workflow start fails or, with `USE_EXISTING`, returns the running
  workflow (`temporalio/client/_client.py:586-592`). Actraforge already relies on this: write
  activities run with maximum attempts 1 (ADR 0002).
- **DBOS.** Step retries are off by default (`dbos/_core.py:547-552`: `retries_allowed: False`;
  `:2862`: one attempt). On recovery, `replay` finds no recorded output and runs the step again
  (`dbos/_core.py:2587-2593`), so steps are at-least-once. The "exactly-once" wording in the README
  concerns starting a workflow once per event ID, not step effects. A duplicate start with the same
  workflow ID returns the existing run's result; the same ID with a different function or
  configuration is a conflict error (`dbos/_sys_db.py:1661-1681`). This is the same shape as
  Actraforge's request-key rule (same key and hash: same action; different hash: conflict).
- **Restate.** `ctx.run` retries until it succeeds unless a maximum is set
  (`python/restate/context.py:503-505`); `TerminalError` stops retries. The preview
  `explicit_recovery` option documents that `ctx.run` "runs its action again on every attempt" and
  tells callers to send an idempotency key that is the same on every attempt
  (`python/restate/service.py:181-186`).
- **Inngest.** Steps retry on failure and are memoized on success. The sandbox client is the only
  place in this survey with an explicit unknown outcome: a lost response, or an HTTP 502 or 504,
  makes an operation `ambiguous` unless it is on a fixed safe-to-repeat list
  (`pkg/inngest/inngest/_internal/sandbox_lib/errors.py:235-252, 303-332`); `exec` is not on the
  list, and the documentation says to check effects before repeating (`docs/sandboxes.md:96-98`).
  A request that was never sent is always safe to repeat. This matches Actraforge's split between
  `NOT_DISPATCHED` and `UNKNOWN`, but the safety class is per operation type, fixed in code.

## Idempotency keys and outbox

- **IETF draft (draft-09).** A client-generated key must not be reused with a different payload; a
  mismatch is answered with 422 and a concurrent request with the same key with 409. Retention is
  left to each resource to define and publish.
- **Stripe.** The server compares the parameters of a request with those of the original request
  under the same key and returns an error when they differ. Keys can be pruned after 24 hours.
  A result is saved only once the endpoint has started executing; a request that conflicts with a
  concurrent execution is not saved and can be retried.
- **Powertools.** The stored key is `<function name>#<md5 of the selected event field>`
  (`aws_lambda_powertools/utilities/idempotency/persistence/base.py:174-185`), with no tenant or
  principal in it, and a default retention of one hour (`config.py:17`). Three defaults run
  against Actraforge's rules:
  - a missing key only warns and skips idempotency, unless `raise_on_no_idempotency_key` is set
    (`persistence/base.py:174-183`; `config.py:16`): fail open;
  - the payload is compared only when a validation path is configured (`persistence/base.py:210-214,
    258-267`), so a different payload under the same key is otherwise accepted silently;
  - any exception from the handler deletes the record (`base.py:285-289`), so a call that failed
    after its side effect, including one that timed out waiting for a response, runs again on
    retry.
  A concurrent request with the same key raises `IdempotencyAlreadyInProgressError`; the
  in-progress record is claimed with a conditional write and expires with the function's remaining
  run time.
- **Debezium outbox router.** The outbox row carries an event ID, the aggregate type and ID, and
  the payload; the aggregate ID becomes the message key, which keeps order per aggregate. The
  documentation tells consumers to use the event ID to remove duplicates (*inference*: delivery is
  at least once).

## MCP, agent gateways and guardrails

- **MCP tool annotations.** `readOnlyHint` (default false), `destructiveHint` (default true),
  `idempotentHint` (default false) and `openWorldHint` (default true) are hints
  (`schema/2026-07-28/schema.ts:1907-1960`); clients "MUST consider tool annotations to be untrusted
  unless they come from trusted servers" (`docs/specification/2026-07-28/server/tools.mdx:310-311`).
  There is no idempotency key for tool calls. The cancellation pattern allows a cancel to arrive
  after processing completed and tells senders to ignore a later response; nothing says what a
  client may conclude about a call that timed out or was cancelled. The multi-round-trip pattern
  advises binding server state to the principal, a TTL and a digest of the salient parameters
  (`docs/specification/2026-07-28/basic/patterns/mrtr.mdx:232-241`), the closest precedent in the
  spec for binding a decision to exact arguments.
- **MCP Context Forge.** REST tool calls, including POST, PUT, PATCH and DELETE, go through
  `ResilientHttpClient` (`mcpgateway/services/tool_service.py:6412-6418`), which retries on
  `ConnectTimeout`, `ReadTimeout` and `NetworkError` and on 408, 429, 502, 503 and 504, with no
  check of the HTTP method and no idempotency key (`mcpgateway/utils/retry_manager.py:371-379,
  426-440`; default three attempts, `mcpgateway/config.py:2155`). A write whose response is lost to
  a read timeout is therefore sent again. Annotations are stored but not used in runtime decisions.
  Cancelled calls leave no metric row (`tool_service.py:7692-7693`); there is no unknown-outcome
  state.
- **Docker MCP Gateway.** Each tool call is forwarded once, with no retry. The policy request has
  catalog, server, tool, action and target fields but no arguments (`pkg/policy/policy.go:43-61`),
  so a decision covers a tool, not one call; evaluation fails closed on an evaluator error
  (`pkg/gateway/tool_policy.go:44-52`). The audit event records the policy decision before the call
  and is dropped when its channel is full (`pkg/gateway/policy_audit.go:123-132`); the tool result
  is not part of it.
- **Invariant.** Policies block or rewrite messages by pattern; there is no confirmation step. A
  check after the tool call runs after the side effect (`invariant/analyzer/monitor.py:152-177`).
  Policies run in process or on a remote analysis service.

## Device commands

Every system here separates delivery states from device-reported results, and none treats a
timeout or expiry as proof that a command did not run.

- **ThingsBoard.** Persistent RPC states are `QUEUED`, `SENT`, `DELIVERED` (intermediate) and
  `SUCCESSFUL`, `TIMEOUT`, `EXPIRED`, `FAILED`, `DELETED`
  (`common/data/src/main/java/org/thingsboard/server/common/data/rpc/RpcStatus.java:14-36`). A
  transport timeout is retried up to the system maximum and then becomes `FAILED` with "all retry
  attempts have been exhausted"; an RPC that expires after it was sent becomes `EXPIRED` and is
  answered with a timeout error (`application/src/main/java/org/thingsboard/server/actors/device/DeviceActorMessageProcessor.java:505-518, 890-910`). `FAILED` therefore covers both a device error and exhausted retries, and `EXPIRED`
  after sending does not say whether the device ran the command.
- **Eclipse Hono.** AMQP delivery states describe delivery (`accepted` may mean only that the
  command was handed on); the device's response carries an HTTP-style status and must echo the
  correlation ID. On a missing response the documentation leaves it to the application to treat
  the command as failed after a reasonable time; the client default timeout is 10 s. No command
  retries were found.
- **AWS IoT Jobs.** `QUEUED` and `IN_PROGRESS` are delivery and progress; `SUCCEEDED`, `FAILED` and
  `REJECTED` are reported by the device; `TIMED_OUT`, `REMOVED` and `CANCELED` are set by the
  service. `TIMED_OUT` means the device did not report completion in time, and with retries
  configured the service runs the job execution again (up to 10 retries across `FAILED` and
  `TIMED_OUT`). Nothing in the lifecycle documentation says the device did not act.
- **Azure IoT Hub.** A direct method returns 404 when the device was not connected and 504 when it
  did not answer within the response timeout; the documentation does not say whether a method that
  timed out ran. For cloud-to-device messages with full feedback, a missing feedback message means
  the service cannot know what happened to the original message. Messages are redelivered when the
  device's lock expires, until their time to live ends.
- **AWS IoT Device Shadow.** No command states: an application writes `desired`, the device writes
  `reported`, and applied-ness is inferred when they match. Updates carry a version used for
  optimistic concurrency and a `clientToken` echoed in responses.

## Observations across the survey

- **No surveyed system has an unknown-outcome state for side-effecting calls in general.** The
  exceptions are narrow: Inngest's sandbox client (`ambiguous`, by operation type) and, implicitly,
  the IoT systems whose terminal states do not claim non-execution. Durable-execution frameworks
  re-run a step whose result was not recorded.
- **Retries above or below the write are common defaults.** Temporal (server default), Restate
  (`ctx.run`), Context Forge (HTTP layer, writes included), ThingsBoard (transport timeout) and AWS
  IoT Jobs (`TIMED_OUT`) all retry without knowing whether the earlier send applied. DBOS is the
  exception (step retries off by default).
- **Idempotency keys are scoped to the caller's account or function, rarely to a principal and
  tenant**, and payload fingerprinting ranges from mandatory (Stripe, IETF) to opt-in
  (Powertools).
- **Approval and policy decisions bind to tools, not to exact calls.** Docker's policy has no
  argument field; MCP leaves confirmation to the client; Invariant matches patterns.
- **Audit records the decision, not the outcome, and can be lossy** (Docker's audit channel).
- **Correlation IDs are echoed by devices in most IoT protocols** (Hono, Azure `$rid`, Shadow
  `clientToken`), which supports `REQUEST_BOUND` and `OPERATION_KEY` correlation where the target
  itself echoes the key (EVIDENCE_MODEL C-2).

## Implications for Actraforge

- **Keep `UNKNOWN` first-class and never infer non-execution from a timeout or expiry** (INV-04,
  INV-D3). The IoT systems confirm that expiry or a missing response leaves the outcome unknown;
  `TIMED_OUT`, `EXPIRED` and 504 map to delivery states and an `UNKNOWN` attempt, not to
  `CONFIRMED_NOT_APPLIED`. ThingsBoard's `FAILED`, which mixes a device error with exhausted retries,
  is the kind of state an adapter must split before it becomes evidence.
- **Adapters must disable retries in third-party clients, not only in Temporal** (INV-06, T-32).
  Context Forge shows a resilient HTTP client re-sending writes on a read timeout; any adapter that
  wraps such a client needs a test that a write reaches the target at most once per attempt.
- **Request-key idempotency needs a mandatory canonical fingerprint, principal and tenant scope,
  and fail-closed handling of a missing key** (ACTION_CONTRACT §6.3, INV-08). Powertools' defaults
  (fail open, opt-in payload check, record deleted on any error) are the counterexample. Deleting
  the record on an error is safe only before dispatch; after a dispatch intent the record must stay
  and the action goes through recovery.
- **The DBOS duplicate-start rule matches the admission rule**: same identity and same request
  returns the existing action, a different request is a conflict.
- **Approval bound to the canonical action scope hash is a real difference** (INV-10). The MCP
  multi-round-trip guidance (principal, TTL, digest of parameters) points the same way.
- **MCP annotations stay advisory** (INV-12). Retry safety comes from the action definition
  (OUTCOME_SEMANTICS §2.2, ACTION_CONTRACT §3), never from `idempotentHint` or `destructiveHint`.
- **Audit and attempt records are written synchronously, with the outcome, `UNKNOWN` included**
  (INV-03, INV-19), not as a best-effort event emitted before the call.
- **Guardrails that run after the call cannot stop a write.** Checks that must stop a write run in
  the pre-dispatch transaction (INV-09).
- **Lab baselines.** "Durable execution without Actraforge" should model the at-least-once step
  re-run and the default retry policies above; "gateway without Actraforge" should model HTTP-layer
  retries of writes. Otherwise the baseline is weaker or stronger than what people run.

## Not verified

- Server-side retry defaults of Temporal and Inngest, and Restate server-side idempotency
  handling (not in the SDK repositories).
- Vendor documentation wording (IETF, Stripe, Debezium, AWS, Azure): read through summaries on
  2026-12-08; check the exact wording before quoting.
- Whether ThingsBoard devices must echo the request ID, and the AWS IoT Jobs correlation fields.
- Context Forge's `cpex` retry plugin (external package) and Docker Desktop's policy evaluator
  (not in the repository).
- Powertools behaviour when no remaining-time information is available (in-progress record
  without expiry; *inference*).
