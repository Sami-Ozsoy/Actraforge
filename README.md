<p align="center">
  <img src="docs/assets/brand/banner.svg" width="100%"
       alt="Actraforge — open-source action reliability. Unreliable agents. Unreliable networks. Reliable action management. Authorize, Execute, Verify, Reconcile.">
</p>

# Actraforge

Actraforge is an open-source runtime and test lab for external actions taken by software agents.

- **Actraforge Runtime** executes, authorizes, verifies and reconciles external actions
  (device commands, API writes, infrastructure changes) so that lost responses, timeouts,
  duplicate submissions and delayed effects do not turn into duplicate side effects or false
  success reports.
- **Actraforge Lab** evaluates actions, targets and runtimes against reproducible, seeded failures
  with an independent ground truth.

Neither component needs an LLM to be correct.

> **Status: pre-alpha, week 6; v0.1 is planned for week 24.** Nothing here is usable
> yet. No release, benchmark result or production readiness is claimed.

## Core rules (excerpt)

- A timeout is not proof that nothing happened. An unknown outcome stays unknown until trusted
  evidence resolves it.
- No write is retried unless retry safety is established for that target operation.
- An acknowledgement is not success; unknown or disputed evidence is never reported as verified.
- There is no general exactly-once claim. Declared target capabilities are assumptions; tests and
  probes look for counterexamples, they do not prove universal correctness.

See [`docs/contracts/`](docs/contracts/) for the precise semantics as they are written.

## Development

Requires Python ≥ 3.12 and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
uv run ruff check . && uv run ruff format --check .
uv run mypy
uv run pytest
```

### Run the first slice locally

One action type (a configuration change on a simulated device) runs end to end: REST API →
PostgreSQL → Temporal → simulated device. It is a development slice with known shortcuts, listed in
[ADR 0007](docs/adr/0007-thin-vertical-slice.md) §10. Requires Docker with Compose.

```bash
cp .env.example .env            # local placeholder secrets only
set -a; . ./.env; set +a
docker compose -f compose.yaml -f compose.smoke.yaml up -d --build --wait
ACTRAFORGE_COMPOSE_SMOKE=1 uv run pytest tests/integration/test_compose_smoke.py
docker compose down
```

The smoke test sets up a simulated device, sends one action through the API, checks the result
against the simulator's own record, and checks that the API container cannot reach the device. Only
the API is published, on `127.0.0.1:18000`.

Contributor and agent rules: [`AGENTS.md`](AGENTS.md).

## Visual identity

Logo and banner live in [`docs/assets/brand/`](docs/assets/brand/).

| Role | Color |
| --- | --- |
| Background | `#0b1220` |
| Primary | `#2563eb` |
| Verified | `#0d9488` |
| Text | `#e2e8f0` |

## License

Apache License 2.0 — see [`LICENSE`](LICENSE).
