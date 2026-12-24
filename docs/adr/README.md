# Architecture decision records

One file per meaningful decision. An accepted ADR is not edited to change its decision; a new ADR
supersedes it and both are marked accordingly.

| ADR | Title | Status |
| --- | --- | --- |
| [0001](0001-sdk-first.md) | SDK-first: typed Python SDK as the primary surface | Accepted |
| [0002](0002-temporal-workflow-engine.md) | Temporal as the workflow engine | Accepted |
| [0003](0003-principal-and-tenant-model.md) | Principal, delegation and tenant model | Accepted |
| [0004](0004-concurrency-and-resource-reservation.md) | Concurrency control and resource reservation | Accepted |
| [0005](0005-source-of-truth.md) | Source of truth: PostgreSQL record, Temporal execution | Accepted |
| [0006](0006-pure-domain-core.md) | Pure, standard-library-only domain core | Accepted |
| [0007](0007-thin-vertical-slice.md) | Thin vertical slice: REST → PostgreSQL → Temporal → simulator | Proposed |

## Format

Each ADR has: **Status**, **Date**, **Context**, **Decision**, **Consequences**, **Alternatives
considered** and **Verification** (the tests or checks that hold the decision in place). Invariants
are cited by ID from [`../contracts/INVARIANTS.md`](../contracts/INVARIANTS.md).
