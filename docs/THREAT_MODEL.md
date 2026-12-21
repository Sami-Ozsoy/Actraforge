# Actraforge — Threat model

Status: draft, revision 2 (2026-12-08; revision 1 2026-12-07). Scope: v0.1, single self-hosted deployment. This document
names what Actraforge protects, from whom, where the trust boundaries are, and which threats are
mitigated, planned or accepted as limits. It is reviewed at every milestone and fully before v1.0.

Revision 2 adds the declaration risks (§5.6) that `ACTION_CONTRACT.md` §7 and §8.2 refer to, and
updates the status of the threats the week 2 contracts address (T-08, T-40 … T-44).

Related: [`PRD.md`](PRD.md), [`adr/`](adr/README.md),
[`contracts/INVARIANTS.md`](contracts/INVARIANTS.md). Method: STRIDE per trust boundary, plus
threats specific to agents and to unreliable targets.

## 1. What is protected

| ID | Asset | Why it matters |
| --- | --- | --- |
| AS-1 | **Write capability on targets** (target credentials, worker identity) | Whoever holds it can cause external effects without any of Actraforge's checks. |
| AS-2 | **Truth of outcomes** (attempt assessments, verification, evidence, resolution) | A false "verified" or false "not applied" leads to wrong decisions by agents, users and operators, and can unlock an unsafe retry. |
| AS-3 | **Authorization state** (principals, delegation grants, approvals, policy versions) | Forged or stale authorization means unauthorized managed dispatch. |
| AS-4 | **Coordination state** (request keys, intents, run claims, reservations, quarantines) | Corrupted coordination means duplicate or conflicting effects. |
| AS-5 | **Audit and attempt history** | Without it, operator overrides and dispatches cannot be traced. |
| AS-6 | **Tenant data** (payloads, evidence, resource identifiers, action existence) | Payloads and evidence may be sensitive; even existence can leak information across tenants. |
| AS-7 | **Availability of managed resources** | Quarantine is a safety feature that can also be used to block a resource. |
| AS-8 | **Lab ground truth and measurements** | If the runtime can see ground truth, or results are altered, published comparisons are meaningless. |

## 2. Actors

| Actor | Trust | Notes |
| --- | --- | --- |
| **Agent** | Untrusted | May be buggy, prompt-injected or compromised. May retry blindly, change request keys, lie about outcomes, bypass integrations, probe other tenants. |
| **User** (principal an agent acts for) | Authenticated, not privileged | Can only act within their permissions; cannot approve their own requests. |
| **Operator** | Privileged, accountable | Can approve, reconcile, release and risk-release. Can make mistakes or act maliciously; every action is attributed and audited. |
| **Action author** | Trusted code | Declares semantics, retry safety and verification. Wrong declarations are a correctness risk, not an attack the runtime can detect. |
| **Target adapter** | Trusted code | Runs in the worker; holds target credentials; authenticates the target channel. |
| **Target system** | Partially trusted | Its declared capabilities (operation keys, windows, fencing, rejection semantics) are assumptions. It can be slow, offline, inconsistent, return false acknowledgements or stale reads. |
| **Unmanaged writer** | Outside scope of control | Anyone writing to the target without Actraforge. Not prevented; can confuse verification. |
| **Other tenant** | Untrusted toward this tenant | Must learn nothing about and affect nothing in another tenant. |
| **Network attacker** | Untrusted | Between components and between worker and target. |
| **Dependency / CI supplier** | Partially trusted | Python packages, container images, GitHub Actions. |

## 3. Trust boundaries

```text
                 ┌──────────────────────────────────────────────────────────────────────────┐  runtime trust boundary
  Agent ─────────┼─▶ Agent API (SDK / REST / MCP) ─┐                                        │
  (+ optional    │ TB1                             ├─▶ Application service ─▶ PostgreSQL    │
   middleware)   │                                 │            │              (authority)  │
  Operator ──────┼─▶ Management API ───────────────┘            ▼                   ▲       │
                 │ TB2                                       Temporal ─TB3─▶ Worker ─┘      │
                 │                                         (adapters, target credentials)   │
                 └──────────────────────────────────────────────────────────────────────────┘
                                                               TB4 │   ▲ TB5
                                                                   ▼   │
                                   unmanaged writers ──────▶   Target system
  Lab (simulator, ground truth): reaches the runtime only as a target, via an adapter (TB6)
  Source, dependencies, CI: build and release (TB7)
```

| Boundary | Crossing | Rule |
| --- | --- | --- |
| **TB1** Agent → agent API | Submissions, status, evidence queries, cancellation | Everything is authenticated, authorized and validated. Agent claims are advisory. No privileged operation exists on this side. |
| **TB2** Operator → management API | Approvals, reconciliation verdicts, release, risk-release, attestation | Separate interface and principal kind; every call attributed and audited. Not reachable through agent credentials or agent MCP. |
| **TB3** Runtime → worker | Activities, including the pre-dispatch transaction | Internal; workers run as `SERVICE` principals. Only workers hold target credentials. |
| **TB4** Worker → target | Writes and reads | Authenticated channel per adapter. No hidden retries. Responses are evidence of varying trust, not truth. |
| **TB5** Evidence → runtime | Target reads, callbacks, third-party signals | Only evidence from an authenticated, trusted source and correlated with the action can resolve an outcome; everything else is advisory. |
| **TB6** Lab → runtime | Simulated targets | The runtime never imports Lab code and sees simulated targets only through an adapter. |
| **TB7** Supply chain → build | Dependencies, actions, images | Locked dependencies, pinned CI actions, reviewed additions. |

Integrations that run in the agent's process (for example framework middleware) sit **outside**
TB1. They help the agent use Actraforge correctly; they protect nothing, because the agent can
remove them.

## 4. Assumptions

Mitigations below hold only under these assumptions. Breaking one is out of scope for v0.1 (§6).

- **AS-A1** PostgreSQL, Temporal and the worker hosts are not compromised, and only the runtime's
  service accounts can write to them.
- **AS-A2** Action authors declare semantics truthfully, and trusted adapters behave as written.
- **AS-A3** Target capabilities hold as declared. If a target documents that a rejected request is
  not retained, it is not; if it enforces an operation key window, it does. The target profile
  fields whose failure the runtime cannot detect are listed in §5.6.
- **AS-A4** Clock skew between runtime and target is bounded by the margin declared per target.
- **AS-A5** Credentials issued to principals are kept by their holders; a stolen agent credential
  is treated as a compromised agent (bounded by its permissions), not as a broken boundary.
- **AS-A6** Production deployments use TLS between components and to targets. The local demo does
  not, and is not a production setup.

## 5. Threats and mitigations

Status: **designed** (decided in an ADR or contract; tests planned), **planned** (decision pending),
**limit** (accepted, documented, not mitigated in v0.1).

### 5.1 Agent and agent API (TB1)

| ID | STRIDE | Threat | Mitigation | Status |
| --- | --- | --- | --- | --- |
| T-01 | E | Agent writes to the target directly, bypassing the runtime or removing its integration. | Target credentials exist only on workers (INV-13); agents get none. Bypass test: an agent principal calling the target directly is rejected. | designed (ADR 0001) |
| T-02 | S | Agent claims to act for a user, or claims another identity, through request fields. | Identity and delegation come only from authenticated credentials and durable grants; request claims are advisory (INV-12). | designed (ADR 0003) |
| T-03 | E | Agent exceeds its user's permissions, or its own, through delegation. | Effective permission is the intersection along the chain. | designed (ADR 0003) |
| T-04 | E | Agent gets its own request approved: through its user, another account of the same person, or another agent of the same user. | Approval only via management API, only by a direct USER/OPERATOR whose subject differs from every subject in the requesting chain (INV-11). | designed (ADR 0003) |
| T-05 | T | Agent retries blindly or resubmits the same intention with a new request key to cause a duplicate effect. | Request keys deduplicate per principal (INV-08); resource reservation blocks a second managed write while the first is unresolved (INV-15); intent identity links resubmissions. | designed (ADR 0004); intent identity planned |
| T-06 | S, T | Agent reports success to its user, or submits "evidence" that its action worked. | Agent statements are advisory; only trusted evidence verifies (INV-01, INV-12). Actraforge status is the reference, not the agent. | designed |
| T-07 | I | Agent learns about other tenants or other principals through IDs, conflicts, errors or request-key collisions. | Tenant comes from the credential; every lookup is tenant-scoped; not-found and conflict responses do not disclose existence (INV-14). Request keys are scoped per principal. | designed (ADR 0003, 0004); DB isolation mechanism planned |
| T-08 | T | Payload changed between admission and dispatch (by the agent, a bug or a replay). | Admission stores an immutable request with canonical payload hash; same key with another hash is a conflict; approvals bind to the scope hash (INV-10). | designed (`ACTION_CONTRACT.md` §5, §6; canonical hashing implemented in the core) |
| T-09 | D | Agent floods submissions or reserves many resources so others cannot write ("quarantine as a weapon"). | Reservation only on resources the principal is authorized to write; rate limits and quotas per principal and tenant; operator risk-release with audit as the escape hatch. | planned |
| T-10 | E | Privileged tools (approve, release, reconcile) exposed to agents through MCP or SDK. | They exist only on the management API; agent MCP and client SDK do not contain them; tests per entry point. | designed (ADR 0001) |
| T-11 | — | A prompt-injected agent submits an action that is authorized but harmful. | Actraforge does not judge intent. Policy and approval requirements per action kind are the control; risky actions should require approval. | limit |

### 5.2 Operator and management API (TB2)

| ID | STRIDE | Threat | Mitigation | Status |
| --- | --- | --- | --- | --- |
| T-20 | E, T | Operator releases a quarantined resource while a write may still apply, enabling a conflicting write. | Plain release only from `RESERVED` or after trusted resolution; otherwise an explicit risk-release with authorization, reason and audit (INV-15, INV-19). | designed (ADR 0004) |
| T-21 | T | Operator records a false verdict ("applied", "not applied") to unblock work. | Operator verdicts and attestations are stored as such, separate from machine verification (INV-02); attributed and audited (INV-19). | designed |
| T-22 | R | Operator denies having approved or released something. | Append-only audit records principal, time, reason and exact state (INV-03, INV-19). | designed |
| T-23 | E | Single operator abuses privileges. | Audit only in v0.1. Two-person rule for risk-release is a candidate for later releases. | limit |

### 5.3 Runtime internals and workers (TB3)

| ID | STRIDE | Threat | Mitigation | Status |
| --- | --- | --- | --- | --- |
| T-30 | T | Duplicate, delayed, reset or post-retention workflow run dispatches a second write. | Forward-only lifecycle states, run claim token, pre-dispatch transaction requiring the claim (INV-07). | designed (ADR 0005) |
| T-31 | T | A stale projection is used to authorize, release or dispatch. | Separate types; authority read from PostgreSQL only (INV-17). | designed (ADR 0005) |
| T-32 | T | Hidden retries in Temporal, HTTP clients or SDKs resend a write. | Write activities max attempts 1; client retries off for writes; test that every write activity is registered that way (INV-06). | designed (ADR 0002) |
| T-33 | I | Target credentials leak through errors, logs, traces, evidence or lifecycle events. | Credentials only in workers; telemetry and events carry identifiers and reason codes, not payloads or secrets; leakage tests (INV-13). | designed; redaction schema planned |
| T-34 | T | Authorization or delegation revoked after admission is ignored at dispatch. | Re-checked in the pre-dispatch transaction (INV-09). Revocation after dispatch cannot recall a sent command. | designed; post-dispatch part is a limit |

### 5.4 Target channel and evidence (TB4, TB5)

| ID | STRIDE | Threat | Mitigation | Status |
| --- | --- | --- | --- | --- |
| T-40 | S | A network attacker or third party injects a fake target response or callback. | Adapters authenticate the target channel; unauthenticated callbacks are advisory and cannot resolve an outcome. | designed (`EVIDENCE_MODEL.md` §3, T-1 … T-7) |
| T-41 | T | Target acknowledges but does not apply, or applies later. | ACK is not success; delivery status is separate from outcome; verification needs trusted, fresh evidence. | designed (`OUTCOME_SEMANTICS.md` §3, `EVIDENCE_MODEL.md` E-1); simulated in the lab (`FAILURE_TAXONOMY.md` TF-10, TF-20) |
| T-42 | T | Stale read makes an absent effect look present, or the reverse. | Freshness and correlation rules; contradictions become disputed assessments (INV-03). | designed (`EVIDENCE_MODEL.md` §6, X-1 … X-3); simulated in the lab (TF-07) |
| T-43 | T | A gateway or proxy error is mistaken for a target rejection, unlocking a retry. | Only rejections by the target itself, of a documented kind, count as `CONFIRMED_NOT_APPLIED` (recovery table §3). | designed |
| T-44 | S | Copied operation IDs or metadata make someone else's effect look like ours. | Attribution only where the target guarantees linkage; otherwise goal satisfaction without attribution (INV-02). Operation-key correlation counts only where the target itself echoes the key (`EVIDENCE_MODEL.md` C-2). | designed; attribution evaluation planned (week 16) |
| T-45 | T | Unmanaged writer changes the resource during or after our action. | Not prevented. Verification may see disputed or changed state; reported, not hidden. | limit |
| T-46 | T | Fencing token presented to a target that ignores it, giving false confidence. | Fencing counts as protection only where the target or a trusted boundary enforces it. | designed (ADR 0004) |

### 5.5 Lab and supply chain (TB6, TB7)

| ID | STRIDE | Threat | Mitigation | Status |
| --- | --- | --- | --- | --- |
| T-50 | I | Lab ground truth leaks into the runtime, making results look better than reality. | Runtime never imports `lab/`; simulated targets only through adapters; import-boundary test (`tests/unit/test_lab_imports.py`). | partial: imports tested; the runtime starts in week 6 |
| T-51 | T | Benchmark results are selected or altered. | Seeds, versions, raw counts, denominators and environment are published with every result. | designed (PRD §9) |
| T-52 | T | Malicious dependency or CI action. | `uv.lock` committed and CI runs `--locked`; dependency additions need explicit approval; CI actions pinned by SHA before release; dependency scanning. | partial |

### 5.6 Declarations (target profile and action definition)

The runtime takes these declarations as true (AS-A2, AS-A3). It cannot detect that one is false;
the contracts only limit what a false one can do. Every declaration is part of an immutable,
versioned definition or profile bound to the action at admission by its hash (`ACTION_CONTRACT.md`
AC-1 … AC-5), so a corrected declaration is a new version and never changes an admitted action.
Capability probes (later releases) can find counterexamples but cannot prove a declaration.

| ID | STRIDE | Threat | Mitigation | Status |
| --- | --- | --- | --- | --- |
| T-60 | T | A resource kind's `id_case` does not match the target: a case-insensitive target declared `SENSITIVE` lets two resource keys name one real resource, so the reservation does not block a conflicting write (INV-15). | Declared per resource kind; `ASCII_INSENSITIVE` lowercases ASCII letters only, and an id that is not NFC after lowercasing is rejected (AC-30). | limit |
| T-61 | T | One physical resource is reachable from two tenants. Resource keys include the tenant, so writes from the two tenants are not coordinated. | Deployment rule: each physical resource belongs to one tenant (`ACTION_CONTRACT.md` §7). | limit |
| T-62 | T | A source that serves cached or shadow copies is declared `read_semantics = LIVE`. An old read is treated as observed at request time and can pass the freshness bound, so a stale state can verify a goal or support a wrong conclusion (T-42). | Declared per source; `SNAPSHOT` reads without a source timestamp have an unknown earliest bound and cannot be fresh (`EVIDENCE_MODEL.md` §6.1). | limit |
| T-63 | T | A source declared `state_versioned` does not keep a strictly increasing counter (for example it reports an ETag or a value that can return to an earlier one), or a write declared `write_bumps_state_version` does not bump it. An unchanged version then wrongly proves that an expired write did not apply, which permits a new attempt and a duplicate effect. | E-8 excludes ETags, content hashes and timestamps; baseline and later read come from the same source; the rule applies only to `STATE` actions with `write_bumps_state_version` (AC-60). | limit |
| T-64 | T | Time bounds are too small: `max_transit_ms`, `max_dispatch_latency_ms` or `max_clock_skew_ms`. The idempotency window is judged `OPEN` after the target's deduplication window has ended, so a same-key resend can apply twice; or a command expiry is judged passed while the command can still run. | Conservative window and expiry formulas (§8.2, AC-46, AC-47); the worker aborts a send that would start after `intent_at + max_dispatch_latency_ms − max_transit_ms`; AC-63 requires `max_dispatch_latency_ms > max_transit_ms`. | limit |
| T-65 | T | Target guarantees are overstated: `dedup_window_ms`, `definitive_rejection_codes`, `operation_key_echo` or `status_applied_means_effect`. A wrong `CONFIRMED_NOT_APPLIED` permits a new attempt; a wrong echo or status meaning gives a wrong attribution or verification. | Each is a separate declared field with its own rule (E-1, E-2, C-2, C-8); target rejections count only for documented codes (T-43). | limit |
| T-66 | — | `settle_ms` is shorter than the target needs to make a write visible. Goal reads come too early and report the goal as not holding. | A goal that does not hold never establishes `CONFIRMED_NOT_APPLIED` and never permits a write by itself (`EVIDENCE_MODEL.md` §7.1), so the result is a false failure report, not a duplicate. | limit |

## 6. Out of scope for v0.1

- Compromise of PostgreSQL, Temporal, worker hosts or their administrators (AS-A1). Tamper-evident
  audit (for example hash chaining) is a candidate for later releases.
- Malicious or wrong action authors and adapters (AS-A2).
- Targets that violate their declared capabilities (AS-A3). Capability probes in later releases
  look for counterexamples; they cannot prove the property.
- Harm from actions that are authorized and approved (T-11).
- Writers that bypass Actraforge (T-45).
- Timing side channels between tenants, network-level denial of service, multi-region deployment.

## 7. Residual risks

- **Liveness versus safety.** Unknown outcomes keep resources quarantined until trusted evidence
  or an operator decides. An adversary who can make outcomes unknown (for example by cutting the
  target link) can block resources. This is intended: blocked is safer than duplicated.
- **TOCTOU after dispatch.** Authorization, approval and delegation are checked immediately before
  dispatch; a revocation after that cannot recall a command already sent.
- **Declared semantics.** Retry safety rests on the author's declaration and the target's
  behaviour. Wrong declarations can produce duplicate effects that the runtime cannot detect
  (§5.6).

## 8. Verification

Security tests live in `tests/security/` once the runtime exists. At minimum, before v0.1:

- Bypass: agent principal without SDK or integration cannot write to the target (T-01).
- Delegation and self-approval matrix (T-02 … T-04).
- Cross-tenant negative tests for every lookup, conflict and error path (T-07).
- Duplicate and stale run, hidden retry and projection tests (T-30 … T-32).
- Credential leakage scan of responses, logs, traces and events (T-33).
- Revocation before dispatch (T-34), release and risk-release audit (T-20, T-22).
- Lab import-boundary test (T-50).
- Lab scenarios with deliberately wrong declarations, showing that the failure is the one §5.6
  documents and nothing worse (T-60 … T-66).

A passing suite shows the absence of known counterexamples, not the absence of vulnerabilities.
