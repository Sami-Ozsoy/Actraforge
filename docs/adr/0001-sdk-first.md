# ADR 0001 — SDK-first: typed Python SDK as the primary surface

- **Status:** Accepted
- **Date:** 2026-12-07

## Context

Actraforge has three kinds of callers: agent developers who submit actions, action authors who
define actions and target adapters, and operators. Agents reach the runtime through several
channels (Python code, HTTP, MCP tools, agent-framework middleware). If each channel has its own
logic, authorization and admission rules drift apart, and one channel becomes the weak one.

## Decision

1. The **typed Python SDK** is the primary developer surface, in two parts:
   - **Client SDK** (agent developers): submit, status, evidence, cancel. It is a remote client of
     the runtime; it holds a principal credential, never a target credential.
   - **Author SDK** (action authors): action definitions, target adapters, verification and
     reconciliation hooks, and a test kit with a target factory. Author code runs on the worker
     side, inside the trust boundary.
2. All entry points (client SDK, REST, MCP, operator CLI) call **one application service**. REST,
   MCP and CLI are thin adapters over it: they translate, authenticate and forward; they do not
   decide.
3. There is **no embedded or local mode** in which the SDK executes actions in the caller's process
   or skips admission and authorization. The test kit runs actions against fake targets for
   authors; it is not a production path.
4. Public errors are typed and versioned. Each response field keeps the outcome axes separate
   (delivery status, attempt outcome, action resolution, reason code); see
   [`docs/PRD.md`](../PRD.md) §7.
5. MCP tools and framework integrations map to client SDK operations. They add convenience, not
   capability, and are not a trust boundary.

## Consequences

- One place to test authorization and admission; every entry point inherits it (INV-09, INV-11).
- Privileged operations (approve, release, reconcile, attest) exist only on the management
  interface and are absent from the client SDK and agent-facing MCP (INV-11, INV-19).
- The REST API is still a public contract: its schema is generated from the same models the SDK
  uses, so the two cannot diverge silently.
- No zero-infrastructure "just import it" experience. The local demo must start the runtime with
  one command to compensate.

## Alternatives considered

- **REST-first with generated SDKs.** Language-neutral, but generated clients carry weak types and
  push the semantic distinctions into documentation instead of the type system.
- **MCP-first.** Fits agent tooling, but MCP alone is a poor surface for authors and operators, and
  ties the core contract to one protocol's evolution.
- **SDK with an embedded in-process mode.** Easiest to start with, but it puts target credentials
  and dispatch in the agent's process and breaks the trust boundary (INV-13).

## Verification

- An integration test in which an agent principal without the SDK or any integration tries to
  write to the target directly and is rejected.
- Authorization tests are run through every entry point against the same cases.
- A test that the core installs and passes without any optional integration installed.
