# Changelog

## 0.1.0 — 2026-12-29

First public reference release.

### Runtime

- append-only SQLite event ledger, materialized run state and Alembic migration;
- worker leases, heartbeats, lease epochs and stale-worker fencing;
- persisted model decisions, per-step actions and crash-safe checkpoints;
- approval-gated writes bound to canonical arguments, input revision and tool
  contract fingerprint;
- input revision API with invalidation of proposed and unexecuted approved
  actions;
- stable idempotency keys, tool reconciliation lookups and manual
  `needs_reconcile` resolution;
- bounded model, tool and finalization budgets.

### Tools and evidence

- two real MCP Streamable HTTP services (read-only and change);
- server-side tool contracts with effect classification and injected
  idempotency keys;
- content-addressed artifacts and current-revision evidence records;
- deterministic final-report gate for facts, judgments and action claims;
- API and CLI for runs, SSE events, approvals, input revisions, reconciliation
  and cancellation.

### Evaluation and traceability

- deterministic scripted model plus OpenAI-compatible adapter;
- seven-case offline smoke suite with separate task/security reporting;
- committed baseline, baseline comparison and seeded-regression tests;
- trace export, event-based message reconstruction and offline trace grading;
- real MCP integration test, OS-level worker process kill test and Compose smoke.

### Packaging and documentation

- non-root multi-stage Docker image and hardened Compose topology;
- read-only MCP documentation and synthetic operations demo;
- architecture, guarantees, evaluation, threat-model and design-decision docs;
- GitHub Actions for lint, type check, tests, offline evaluation, network-off
  evaluation and Compose end-to-end smoke.

The release deliberately does not include multi-tenancy, distributed
infrastructure, arbitrary shell execution, semantic truth judging, long-term
memory, RAG, schedulers or a UI. See the README for scope and known limits.
