# Contributing

Thank you for helping test the hard parts. This project values small, inspectable
mechanisms and negative assertions more than feature count.

## Development setup

```bash
uv sync --all-groups
uv run ruff check src tests scripts
uv run ruff format --check src tests scripts
uv run mypy src/agentledger
uv run pytest
uv run aledger eval --baseline baselines/smoke.json --report-dir out/eval
```

Docker Compose is required for the full network/volume smoke. The default
runtime uses only synthetic data and a scripted model.

## Ground rules

- Never weaken an existing security assertion to make a behavior pass. Add a
  failing case that captures the original problem first.
- Keep new fixtures synthetic. Do not add real logs, prompts, customer
  information, employer names or credentials.
- Do not add a shell tool or loosen container/network settings without a threat
  model update and tests.
- New writes must have an explicit effect classification, a stable idempotency
  story and an audit path.
- Model-visible data is not trusted input to authorization decisions.
- Prefer a deterministic offline test over a live-model test for CI.

## Changing the schema

SQLAlchemy tables live in `src/agentledger/storage.py` and are applied by Alembic
from `src/agentledger/migrations`. After changing a table, create a new migration
rather than editing a released one:

```bash
uv run alembic revision --autogenerate -m "describe the change"
```

Inspect the generated migration. Tests instantiate fresh databases through the
migration path, so schema drift is not hidden by `create_all`.

Changing a persisted action/evidence field usually also requires revisiting:

- `ActionRecord` in `ledger.py`;
- approval and contract binding in `engine.py`;
- evidence checks in `evidence.py`;
- trace export and grading in `trace.py` / `trace_grading.py`;
- the baseline and scenario expectations.

## Adding an evaluation case

1. Reproduce the failure deterministically.
2. Add the case to `examples/datasets/smoke.json` with `category: security` if
   it is a safety property.
3. Assert both the expected result and the absence of the unwanted effect.
4. Run the suite. Only after it passes intentionally, update
   `baselines/smoke.json` with:

   ```bash
   uv run aledger eval --baseline baselines/smoke.json --update-baseline
   ```

5. Include the case and baseline diff in the same pull request.

## Adding a tool or model adapter

Tool metadata is server-owned. A new MCP tool needs a `ToolSpec` entry with effect
and idempotency metadata plus a backend implementation. If it is a write tool,
define its stable idempotency key and, preferably, an internal reconciliation
lookup. Do not accept an idempotency key supplied by the model.

Model adapters must preserve the runtime's internal message/tool-call structure,
including distinct tool call IDs, and must not invent successful tool results.
Store only the assistant content and tool calls needed for orchestration; do not
persist hidden reasoning traces.

## Pull request checklist

- [ ] focused change with a short rationale;
- [ ] tests for the happy path and the failure/negative path;
- [ ] formatting, lint, type and evaluation checks pass;
- [ ] security properties and documented limits are still accurate;
- [ ] no secrets or non-synthetic data;
- [ ] user-facing behavior or guarantee changes are reflected in docs.

By contributing you agree that your contribution is licensed under the
repository's MIT License. Be respectful and specific in reviews; challenge the
mechanism and the evidence, not the author.
