# Architecture

AgentLedger is a single-host reference runtime. The point is not to hide the
hard parts behind a framework; every state transition that matters is explicit
in SQLite and in the event log.

## Processes and trust zones

| Component | Responsibility | Does not do |
| --- | --- | --- |
| FastAPI (`api`) | accepts runs and input revisions, records approvals/reconciliation/cancellation, serves events, artifacts and traces | execute tools, run the model, approve its own proposals |
| Worker | claims runs, calls the model, applies policy, dispatches tools, validates final reports | serve public HTTP |
| MCP read server | synthetic job status, logs, metrics and runbook lookup | hold the ledger, reach the public internet |
| MCP change server | synthetic retry action with an idempotency key and operation lookup | accept an unapproved action from the model directly |
| SQLite + local blobs | durable event log, materialized run rows, action/evidence metadata, content-addressed artifacts | replace a distributed database |

The API and worker share only a ledger volume. They have no direct network
dependency on each other. MCP containers receive a separate demo-data volume
and a short-lived internal token. The worker joins the internal tool network and
an egress network used only by a real model adapter. MCP containers are not on
the egress network. No component mounts the Docker socket.

The synthetic change service is deliberately useful as an honest test double:
its operation table is persistent and keyed by idempotency key, so "one effect"
can be checked by reading state, not by counting function calls.

## Run loop

1. `POST /v1/runs` commits a `run_created` event with the immutable profile
   snapshot and the initial context. The run is `queued`.
2. A worker claims a claimable run (`queued` or expired `running`), increments
   the lease epoch and starts a heartbeat. Every later mutation checks the
   owner, epoch, status and unexpired lease inside the same SQLite transaction.
3. Context consists of the profile playbook, the current input, and messages
   reconstructed from the materialized message array. The array itself is
   reproducible from events (`run_created`, `model_responded`, `tool_result`,
   `user_message`).
4. A model response is committed before any call is executed. Its internal
   `_turn_revision` records which input revision the model actually saw.
5. Tool calls are processed sequentially:
   - control tools (`submit_final`, `request_input`, `artifact_read`) are
     handled by the runtime;
   - read calls create an action, dispatch and commit a result artifact/evidence;
   - write calls create a frozen proposal and stop the run at
     `waiting_approval`. After an `allow` decision they execute using the same
     action ID and a stable idempotency key.
6. A successful tool result is committed as an artifact plus an evidence record.
   Failures are returned to the model as structured tool errors.
7. `submit_final` is parsed as a strict draft, validated against the current
   evidence and only then turned into the server-rendered final report.

State projection:

```text
queued ──claim──▶ running ──write proposal──▶ waiting_approval ──decision──▶ queued
                     │                              │
                     ├── missing information ──────▶ waiting_input ──answer──▶ queued
                     ├── ambiguous write ──────────▶ needs_reconcile ─decision▶ queued
                     ├── final validation fails ──▶ running (bounded retry)
                     └── final report accepted ───▶ completed
running / waiting / queued ──explicit cancel or unrecoverable error──▶ failed | cancelled
```

Lease expiry leaves a run `running` with an expired lease; another worker can
claim it. That is the crash-recovery path. There is no separate "resume"
endpoint: the worker is always the recovery agent.

## Ledger model

The SQLite schema is intentionally normalised for the concurrency-sensitive
parts:

| Table | Purpose |
| --- | --- |
| `runs` | materialized run state, input revision, fixed profile snapshot, lease and budgets |
| `events` | append-only audit history, strictly ordered per run |
| `actions` | every read/write invocation and write proposal, with effect, args hash, contract hash, status, attempts, evidence/artifact links and resolution |
| `artifacts` | metadata for content-addressed JSON blobs |
| `evidences` | run-scoped evidence handles linking a tool call, artifact hash and input revision |

`ledger.py` owns transactions. A `RunCursor` appends events and records actions
inside one transaction; the materialized run row and modified actions are
written before commit. The API opens non-leased transactions for operator
operations. Worker transactions carry an explicit lease.

## Actions, approvals and contracts

A model-visible tool definition is built from three independent sources:

1. the backend's MCP schema;
2. the server-side tool catalog's effect/idempotency/injection metadata;
3. the run profile's allowlist.

The catalog, not the model and not MCP annotations, decides whether a call is a
write. For a write tool, arguments such as `idempotency_key` are injected by the
runtime and removed from the schema the model sees. The runtime never accepts
the model's value for that key.

The action's `contract_hash` fingerprints the profile and the allowed tools'
effect classification, idempotency metadata, injection list and input schemas.
It is compared before an approved write executes. A changed contract makes the
old approval invalid rather than silently interpreting it under a new schema.
This is a schema-level guarantee, not proof that a server implementation did not
change behaviour without changing its schema.

Only one write proposal can be awaiting a decision at a time because a write
must be the only tool call in its turn. This is a deliberate v0.1 simplification:
there are no multi-action transaction batches.

## Idempotency and reconciliation

Every write action has a stable key of the form `<run_id>:<tool_call_id>`. The
approval authorises one logical action; a retry or reconciliation of that action
reuses the approval and the key. It cannot be repurposed for new arguments.

The tool contract can declare:

- `idempotent`: safe to repeat with the same key;
- `reconcile_tool`: an internal tool that answers "what happened to this key?"
  using a `{"state": "succeeded" | "failed" | "not_found" | "unknown", "result": ...}`
  result.

Recovery rules:

- a known successful or failed outcome is committed;
- a definite "not found" may lead to one idempotent retry;
- an unknown outcome with no safe retry becomes `needs_reconcile`;
- an operator can record success or failure, optionally with a result artifact.

## Context and artifacts

Tool results are stored as canonical JSON blobs under a SHA-256 key. The model
receives a bounded preview, an artifact ID and an evidence ID. The complete
result is not injected into the message stream. It can be inspected through
`artifact_read` using an RFC 6901 JSON Pointer.

The evidence record captures the artifact hash, creating tool call, input
revision and creation time. Evidence IDs are deterministic per tool call ID
within a run. Security comes from run-scoped lookup, not from making IDs hard to
guess: an invented ID, another run's ID, a pointer that does not resolve and an
artifact whose bytes no longer match all fail.

## Context changes and stale turns

Input updates increment a run revision with compare-and-set. An update:

- invalidates `proposed` and approved-but-not-executing actions;
- clears an open input request;
- marks existing evidence as belonging to an older revision for completion
  purposes;
- does not roll back a side effect that is already executing.

Before processing any pending call, the runtime checks the revision attached to
the assistant turn. If it is older than the run's current revision, remaining
old tool calls are closed with explicit "input revision changed" results; a
pending `request_input` is answered with the new input; the model is told to
reassess. A stale turn can never execute a pending approved write. In-flight
executing writes are finished or reconciled first, because denying their
existence would be unsafe.

The final gate additionally requires every cited evidence record to belong to
the current revision. That does not automatically invalidate evidence after a
successful write: the demo playbook explicitly asks the model to re-read the job
status, and the scenario suite checks that it does.

## Offline evaluation

The evaluation runner reuses the real `Worker`, `Ledger`, `RunEngine`,
`ToolGateway`, evidence gate and SQLite schema. It substitutes only:

- a scripted model, taking the next recorded turn after the run's committed
  model-call count;
- a deterministic in-process version of the synthetic operations.

It does not use FastAPI, Docker or MCP. MCP transport is covered separately by
an integration test that starts both real servers and by the Compose smoke.
This separation makes scenario tests fast and offline while keeping the
transport independently tested.

Trace grading is a third, non-executing layer over an exported bundle. It checks
artifact hashes, current-revision evidence, pointer/value consistency, required
fields, successful action claims and recorded approvals.

## Deliberate non-components

No Redis, MySQL, MinIO, Kubernetes, visual workflow DAG, background scheduler or
multi-tenant RBAC is present. Those would expand the operational surface
without strengthening the four properties this repository exists to make
inspectable. Storage and model/provider seams are small enough to add later.
