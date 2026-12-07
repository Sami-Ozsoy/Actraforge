# ADR 0006 — Pure, standard-library-only domain core

- **Status:** Accepted (decided 2026-11-25, recorded 2026-12-07)
- **Date:** 2026-12-07

## Context

Every safety decision (recovery, evidence, transitions, conflicts, approval binding) must give the
same answer for the same input: in tests, during workflow replay, and when it is reviewed. Temporal
workflow code must be deterministic. Decisions that read the clock, call a library with hidden
behaviour or perform I/O cannot be enumerated or replayed reliably.

## Decision

1. `src/actraforge/domain/` imports only a fixed set of standard library modules and
   `actraforge.domain.*`. The list is in `AGENTS.md` §3.
2. No clock reads, randomness, UUID generation, environment access, logging or I/O. Time and
   identifiers are passed in as values.
3. Models are frozen dataclasses and enums. Pydantic and other frameworks are used only at the
   interface and persistence boundaries.
4. Decision functions are total over their input space and return a reason code; exhaustiveness is
   checked with `match` and `assert_never`.

## Consequences

- Decisions are safe to call inside Temporal workflows and are testable by full enumeration.
- Boundary code has to map between Pydantic or ORM models and domain types.
- Some convenience libraries (validation, serialization) are unavailable in the core and have to be
  done by hand where they matter (e.g. canonical hashing).

## Alternatives considered

- **Pydantic models in the domain.** Less mapping code, but adds a large dependency to replayed
  workflow code and mixes validation with semantics.
- **Domain with injected services (clock, ID generator).** Workable, but makes purity a convention
  instead of a checked property.

## Verification

- `tests/unit/test_domain_purity.py` parses every domain module and fails on any import outside
  the allowed list.
- Decision tables are tested by full enumeration (`tests/unit/`) and properties (`tests/property/`).
