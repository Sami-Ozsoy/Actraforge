# ADR 0003 — Principal, delegation and tenant model

- **Status:** Accepted
- **Date:** 2026-12-07

## Context

Agents usually act on behalf of a user. If the runtime cannot tell the agent from the user it acts
for, an agent can approve its own request by using the user's identity, and an agent can do
anything its user can do. Every authorization, approval and isolation rule needs a precise answer
to "who is asking, for whom, in which tenant".

## Decision

1. A **principal** is `Principal(kind, id, tenant, subject, acting_for)`:
   - `kind`: `AGENT`, `USER`, `SERVICE` or `OPERATOR`.
   - `id`: stable identifier, unique within `kind` and `tenant`.
   - `tenant`: exactly one tenant per principal.
   - `subject`: the accountable party behind the principal. For `USER` and `OPERATOR` it is the
     human, so one person's user and operator accounts share a subject; for `AGENT` and `SERVICE`
     it is the principal itself.
   - `acting_for`: optional principal this one acts on behalf of. The chain is finite, acyclic and
     stays inside one tenant. Only `USER` and `AGENT` principals can be acted for; `OPERATOR` and
     `SERVICE` principals cannot.
2. Identity and the delegation chain come **only from authenticated credentials** issued by the
   runtime's identity layer. Request fields, headers or payload content claiming an identity or a
   delegation are advisory and never grant access (INV-12). A delegation is a **durable, revocable
   grant** recorded in PostgreSQL, not only a property of a token: it is checked at admission and
   re-checked in the pre-dispatch transaction (ADR 0004 §5), so a revoked delegation stops a
   pending write.
3. **Effective permission is the intersection along the chain**: an agent acting for a user can do
   at most what both the agent and the user are permitted to do.
4. **Tenant scoping**: the tenant of a request is the tenant of its authenticated principal, never
   a value taken from the request body. Every action, intent, resource key, reservation, approval
   and evidence record carries its tenant, and every lookup is scoped by it. Not-found and conflict
   responses do not reveal whether something exists in another tenant (INV-14).
5. **Approval** is accepted only through the management interface, and only from a **direct**
   principal (no `acting_for`) of kind `USER` or `OPERATOR` that holds approval permission for the
   tenant and action. The approver's subject must differ from the subject of **every** link of the
   requesting delegation chain (INV-11). This rejects an agent approving through its user, the same
   person approving through an operator account, and a second agent acting for the same user.
6. **Operators** are principals of kind `OPERATOR`, authenticate only on the management interface,
   and are scoped to one tenant in v0.1. Every operator action is attributed and audited (INV-19).
7. **Workers** run as `SERVICE` principals. Only they hold target credentials, and no agent-facing
   interface can act as a worker (INV-13).

## Consequences

- "Agent approves its own request through its user's identity" is rejected structurally, not by
  convention.
- Authorization checks take the whole chain as input; the pure core can evaluate them without I/O.
- No cross-tenant administrator role in v0.1. A platform-level role, if needed, is a later ADR.
- The authentication mechanism (API keys, tokens, OIDC) is not fixed here; it must produce this
  principal shape. The tenant isolation mechanism in the database (repository filter, row-level
  security or both) is a separate, later ADR.

## Alternatives considered

- **Flat principal without delegation.** Simpler, but cannot tell an agent from the user it acts
  for, so self-approval through the user's identity cannot be detected.
- **Roles only, no principal kinds.** Kinds keep agent-facing and management-facing identities
  apart at the type level; roles alone make it easy to grant an agent an operator capability by
  configuration mistake.

## Verification

- Self-approval tests: approver equal to the agent, to its user, to any chain link, to an operator
  account of the requesting user, or to an agent acting for the same user is rejected; approval
  attempts through agent-facing interfaces are rejected.
- Delegation tests: forged `acting_for` in request data has no effect; permissions never exceed
  the intersection; a delegation revoked after admission blocks the dispatch.
- Cross-tenant negative tests for every lookup, conflict and error path.
