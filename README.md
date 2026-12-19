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
```

CostSleuth refuses to target any Entra tenant that isn't in `COSTSLEUTH_ALLOWED_TENANT_IDS`. Tests that call a real tenant are marked `sandbox` and run only with `uv run pytest -m sandbox`.

Azure sign-in defaults to your `az login` (`COSTSLEUTH_AZURE_AUTH=cli`); a service principal with a certificate is also supported. Every token request is checked against the allowlist, and so is the tenant of the token that comes back. For the sandbox tests, run `az login --tenant <sandbox tenant>` first and set `COSTSLEUTH_SANDBOX_TENANT_ID`.

## License

Apache License 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).
