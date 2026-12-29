# Release checklist

This repository is prepared locally on branch `main`. Publishing it is an
explicit human decision because it creates a public artifact under your name
and makes CI/security settings visible to the world.

## Before creating a public repository

1. Confirm the repository owner/name (the working name is `agent-ledger`),
   visibility, license (default MIT) and commit author identity.
2. Confirm you have the right to publish every line, prompt, fixture and name in
   the repository, and that no confidentiality or invention-assignment obligation
   is breached. The included data is synthetic; keep it that way.
3. Validate a clean checkout:

   ```bash
   git status
   uv sync --frozen --all-groups
   uv run ruff check src tests scripts
   uv run ruff format --check src tests scripts
   uv run mypy src/agentledger
   uv run pytest
   uv run aledger eval --baseline baselines/smoke.json --report-dir out/eval
   ```

4. Check that no `.env`, SQLite file, trace with real data or credential is
   tracked:

   ```bash
   git ls-files | grep -E '(^|/)(\.env|data/|out/)' || true
   git grep -nE 'sk-[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|BEGIN (RSA |EC )?PRIVATE KEY'
   ```

   The dev MCP token in `.env.example` / Compose is intentionally not a
   production secret. Do not replace it with a real credential for a public
   demo.

## Create and push

The setup used during development did not have `gh`; install it
(`winget install GitHub.cli` on Windows), authenticate, or configure an SSH/HTTPS
remote with your existing credentials.

```bash
gh auth login
gh repo create <owner>/agent-ledger --public --source=. --remote=origin --push
```

or, after creating an empty repository in the GitHub web UI:

```bash
git remote add origin git@github.com:<owner>/agent-ledger.git
git push -u origin main
```

Wait for the `CI` workflow. It runs lint, type checks, tests, offline evaluation,
the network-disabled evaluation container and the full Compose API/MCP smoke.
Do not tag a release while any job is failing.

## Repository settings

- protect `main` and require the CI checks before merge;
- keep Dependabot alerts enabled (`.github/dependabot.yml` requests weekly
  checks);
- enable secret scanning and push protection for a public repository;
- enable private vulnerability reporting and point to `SECURITY.md`;
- review Actions permissions: the supplied workflow requests only
  `contents: read`;
- confirm the default branch is `main` and the generated README links resolve.

## Tag and release

After CI is green and the repository settings are reviewed:

```bash
git tag -a v0.1.0 -m "AgentLedger v0.1.0"
git push origin v0.1.0
gh release create v0.1.0 --title "AgentLedger v0.1.0" --notes-file CHANGELOG.md --verify-tag
```

The first release intentionally publishes source and deployment files rather
than prebuilt images. A later version can add signed multi-architecture images
or add optional storage adapters without changing the stated guarantees.

## Do not claim

The public repository demonstrates mechanisms with synthetic data. It does not
reproduce a former employer's production metrics, does not contain their code or
data, and does not provide semantic truth verification, multi-tenant isolation
or exactly-once effects for arbitrary external systems. Keep resume claims and
repository claims separate and verifiable.
