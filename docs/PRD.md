# Actraforge — Product Requirements (v0.1)

Status: draft, revision 1 (2026-12-07). Scope: the first release, v0.1. Nothing here is released;
no benchmark result or production readiness is claimed. Precise semantics live in
[`docs/contracts/`](contracts/); architecture decisions in [`docs/adr/`](adr/).

## 1. Problem

Software agents increasingly perform **external writes**: device commands, API calls, infrastructure
changes. These writes cross an unreliable network to targets that may be slow, offline or
inconsistent, and they are requested by agents that may themselves be unreliable. Typical failures:

- A request times out or the response is lost after the target already applied it. The caller
  cannot tell "did not happen" from "happened, but I was not told".
- The caller, or a framework under it, retries the write and the effect happens twice.
- An agent resubmits the **same intention with a new request key**, so request-level idempotency
  does not catch the duplicate.
- A target accepts a command (ACK) but applies it later, or never; an offline device applies an
  old queued command after a newer one.
- An agent reports success because it saw an acknowledgement, a stale read or a goal that was
  already true before it acted.

Plain tool calling ignores these cases. Request idempotency keys cover only some of them. The gap
is not a smarter agent; it is a runtime that keeps **what is known about an external effect**
honest and refuses unsafe writes while it is unknown.

## 2. Product

- **Actraforge Runtime** admits, authorizes, executes, verifies and reconciles external actions.
- **Actraforge Lab** evaluates actions, targets and runtimes against reproducible, seeded failures
  with a ground truth that the runtime cannot see.

Neither component needs an LLM to be correct. Real-model experiments are optional research, never
a runtime dependency or a CI prerequisite.

## 3. Users

| User | Needs |
| --- | --- |
| **Agent developer** | Submit actions from an agent (SDK, REST, MCP) and get structured, truthful status: what is known, what is unknown, what may be done next. |
| **Action author** | Define an action and a trusted target adapter once (semantics, retry safety, verification, reconciliation) without changing the core. |
| **Operator** | Approve actions, inspect quarantined resources, resolve unknown outcomes and record risk acceptance, all through a privileged interface that agents cannot reach. |
| **Evaluator / researcher** | Run the same fault schedule against plain tool calling, request-idempotent calling and Actraforge, and compare raw counts. |

## 4. Goals for v0.1

1. **Reliable single action.** One action goes through admission, authorization, approval,
   resource reservation, dispatch, verification and reconciliation, with an append-only history.
2. **Unknown stays unknown.** A timeout, lost response or crash after dispatch yields an unknown
   outcome, which only trusted evidence can resolve. No blind write retry.
3. **Intent protection.** Duplicate submissions map to the same action or a deterministic conflict,
   including resubmissions of the same intention under a new request key. Ambiguity is a conflict,
   never a silent merge.
4. **Delayed effects.** Delivery status (queued, acknowledged, pending, expired, unknown) is tracked
   separately from outcome; an old pending command blocks an unsafe new write.
5. **Attribution where the target supports it.** "The goal holds" and "our action caused it" are
   separate facts.
6. **One application service.** SDK, REST, MCP and the operator CLI share the same admission and
   authorization path. Agents never hold target credentials.
7. **Lab.** Seeded fault simulator, independent ground truth, scripted unreliable agent and a matched
   baseline comparison that reports safety, liveness and efficiency metrics side by side.
8. **Local demo.** One command starts the runtime, its dependencies and a simulated target.

## 5. Non-goals

- Actraforge is **not an agent harness**: no planning, memory, context management, routing or
  prompt optimization. It sits below harnesses and is usable from them.
- No LLM, RAG, vector store or model serving dependency in the runtime.
- No general exactly-once claim. Declared target capabilities are assumptions, not proofs.
- No protection against writers that bypass Actraforge. Resource locks protect managed writes only.
- No deduplication by similarity (embeddings, untrusted claims). Identity is explicit.
- No lifecycle hooks that can influence decisions; lifecycle events are observation-only.
- Not in v0.1: multi-action coordination, batches and compensation, capability probes, formal
  model checking, policy-as-code, operator console UI, production hardening.

## 6. Behavioural requirements

These are the non-negotiable rules. Their exact statements and checks are in
[`INVARIANTS.md`](contracts/INVARIANTS.md) and
[`RECOVERY_DECISION_TABLE.md`](contracts/RECOVERY_DECISION_TABLE.md).

- **Truthful outcome.** Unknown, disputed, advisory or acknowledgement-only evidence is never
  machine-verified success. `ALREADY_SATISFIED` means the goal held before dispatch; it is not proof
  that Actraforge executed anything. Operator attestation and risk acceptance are recorded
  separately from machine verification.
- **Safe retry only.** A write is retried only when safety is established for that target
  operation: idempotent retries reuse the same target operation key inside its enforced window;
  `RECONCILE_FIRST` needs trusted evidence that the earlier command did not and cannot later apply;
  `NEVER_RETRY` forbids further writes. Hidden retries (HTTP client, workflow engine, SDK) are off
  for writes.
- **Authorize before dispatch.** Authentication, authorization and policy are checked before
  dispatch and rechecked where state can change. Approvals bind to the canonical action scope,
  the implementation and policy version, and an expiry. Advisory facts never grant access.
- **No conflicting managed writes during uncertainty.** Resources are reserved atomically; an
  unresolved action quarantines its resource until trusted reconciliation or an explicit,
  authorized and audited risk release. Releasing quarantine does not change the outcome.
- **Cancellation is honest.** Cancelling before dispatch and cancelling after a possible effect are
  different; reconciliation may continue after cancellation.
- **History is append-only.** Later contradictory evidence produces a disputed assessment, never a
  silent overwrite.
- **Unsafe default is denied.** Any input combination not explicitly allowed resolves to a
  non-writing decision.
- **Guidance is advice.** Agent responses carry one recommended next step computed by a pure
  function of action state; following or ignoring it never bypasses admission or authorization.

## 7. Key distinctions

The value of the project is in keeping these apart. Each gets its own type and contract.

| Concept | Question it answers |
| --- | --- |
| Action kind (`STATE` / `EFFECT`) | Is the goal a target state, or a one-off effect? |
| Retry safety | Under which conditions may a write be sent again? |
| Target capabilities | What does the target declare it enforces (operation keys, windows, fencing)? |
| Delivery status | Where is the command on its way to the target? |
| Attempt outcome | What is known about one dispatch attempt? |
| Action resolution | What is the overall conclusion for the action? |
| Goal satisfaction / attribution / attestation | Does the goal hold? Did we cause it? Did a human vouch for it? |

## 8. Trust boundary (summary)

Inside: the runtime, its workers, trusted target adapters and the action author's code. Outside:
agents, agent-side integrations (for example framework middleware), advisory facts and writers that
bypass Actraforge. Target credentials exist only on the worker side. An integration that runs in
the agent process is a convenience, not a boundary: an agent that removes it must still be unable
to write to the target. Full analysis: [`THREAT_MODEL.md`](THREAT_MODEL.md).

## 9. v0.1 acceptance

v0.1 ships only if all of the following hold; otherwise the schedule moves, the rules do not.

- No critical test fails. Critical means: invariant violation, false verified success, unauthorized
  managed dispatch, unsafe write retry, broken tenant or resource isolation, untraceable operator
  override, or an install that cannot be reproduced from the documentation.
- An end-to-end demo shows: duplicate agent submission, lost response, delayed effect on an offline
  device, stale evidence, and a legitimate second action with a fresh intent.
- Lab results are published with raw counts, denominators, seeds, versions and environment, and
  with their limitations. No aggregate score; no comparison claim without a measurement behind it.
- Deterministic CI runs without API keys or network access to model providers.
- The core installs and passes its tests without any optional integration installed.

A passing test suite shows the absence of known counterexamples, not universal correctness.

## 10. Constraints

- Single maintainer, about 10–12 hours a week; estimates are planning aids, not deadlines. When time
  runs short, optional scope is deferred; invariants are never weakened.
- Python ≥ 3.12. Pure domain core with standard library only; frameworks at the edges.
- Apache License 2.0.

## 11. Decisions

Decided: [ADR 0001](adr/0001-sdk-first.md) SDK-first, [ADR 0002](adr/0002-temporal-workflow-engine.md)
Temporal, [ADR 0003](adr/0003-principal-and-tenant-model.md) principal and tenant model,
[ADR 0004](adr/0004-concurrency-and-resource-reservation.md) concurrency and reservation,
[ADR 0005](adr/0005-source-of-truth.md) source of truth,
[ADR 0006](adr/0006-pure-domain-core.md) pure domain core.

Still open:

| Topic | Where it will be decided |
| --- | --- |
| Tenant isolation mechanism in the database | ADR (pending) |
| Canonical serialization and hashing of action payloads | `ACTION_CONTRACT.md` (pending) |
| Trusted evidence, freshness and correlation | `EVIDENCE_MODEL.md` (pending) |
| Outcome axes and invalid combinations | `OUTCOME_SEMANTICS.md` (pending) |
| Packaging of the Lab relative to the runtime | ADR (pending) |
