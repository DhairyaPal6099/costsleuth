# CostSleuth

Open-source, self-hostable FinOps tool for Azure (AWS and GCP planned). It reads cost and usage data, explains cost spikes in plain English with cited evidence, and saves money through approved, audited workflows (scheduled VM deallocation, rightsizing).

Runs on your own machine with `docker compose`, using your choice of LLM: Anthropic, OpenAI, or a local model through Ollama.

Status: early development (Phase 1). See [docs/architecture-plan.md](docs/architecture-plan.md).

## Development

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```sh
uv sync
cp .env.example .env              # set COSTSLEUTH_ALLOWED_TENANT_IDS
uv run pre-commit install
uv run pytest                     # unit tests; never touch a real tenant
uv run costsleuth check-config
uv run costsleuth db upgrade      # needs PostgreSQL 15+; see .env.example
uv run costsleuth sim seed --tenant demo   # 90 days of simulated data, no Azure needed
uv run costsleuth sim eval --seeds 100      # score anomaly detection against the simulator's ground truth
uv run costsleuth detect --tenant <CostSleuth tenant ID>   # find and store cost anomalies
uv run costsleuth tenant add --entra-tenant-id <id> --name <name>   # prints the CostSleuth tenant ID
uv run costsleuth ingest inventory --tenant <CostSleuth tenant ID> --entra-tenant-id <id>
uv run costsleuth ingest changes --tenant <CostSleuth tenant ID> --entra-tenant-id <id>
uv run costsleuth ingest costs --tenant <CostSleuth tenant ID> --entra-tenant-id <id> --days 90
```

CostSleuth refuses to target any Entra tenant that isn't in `COSTSLEUTH_ALLOWED_TENANT_IDS`. Tests that call a real tenant are marked `sandbox` and run only with `uv run pytest -m sandbox`.

Tenants that share an install are kept apart by PostgreSQL row-level security. The app signs in as its own role and refuses to run as a superuser or as the owner of the tables. The database tests need a disposable server: set `COSTSLEUTH_TEST_DATABASE_URL` to a superuser URL on it, and each run creates and drops its own database. Without it they are skipped locally, and fail in CI.

Azure sign-in defaults to your `az login` (`COSTSLEUTH_AZURE_AUTH=cli`); a service principal with a certificate is also supported. Every token request is checked against the allowlist, and so is the tenant of the token that comes back. For the sandbox tests, run `az login --tenant <sandbox tenant>` first and set `COSTSLEUTH_SANDBOX_TENANT_ID`.

## License

Apache License 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
