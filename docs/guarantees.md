# Guarantees and semantics

This page states what the implementation actually enforces, including the places
where a stronger claim would be misleading.

## 1. Durable execution

**What is committed**

Model messages are appended to the event log before any of their tool calls are
executed. A model call that has a committed response is never repeated just
because a worker died. Read and write actions have durable rows with their
arguments, scope and attempts. A successful result commits the evidence/artifact
metadata and the tool message in one transaction.

**Crash windows**

| Crash point | Recovery behavior |
| --- | --- |
| before the model response commits | the next worker may call the model again; no tool effect was authorised by that response |
| after the model response commits, before a read/write call is dispatched | the next worker resumes from the stored response; read calls are retried, write calls still require approval |
| while a read is executing | the read action is retried; reads are side-effect free |
| while a write is executing | the runtime uses the idempotency key, reconciles if the tool supports it, or stops at `needs_reconcile` |
| after a result commits but before the next model call | the result is kept; the run resumes with that tool message in context |
| after the final report commits | the run is terminal; a new input requires a new run |

**Leases and fencing**

Workers claim runs with an owner token, an incrementing epoch and an expiry.
Every worker mutation verifies all three inside its transaction. If a slow or
old worker wakes after another worker has claimed the run, its commit fails with
`LeaseLostError`. Fencing prevents stale commits; it cannot retract a network
request already sent. That is why idempotency/reconciliation is a separate
mechanism, not an implementation detail of leasing.

**Not guaranteed**

- The runtime does not provide exactly-once execution of arbitrary external
  side effects. The synthetic retry service supports key-based deduplication and
  lookup. A real tool must implement an equivalent contract or the action will
  require operator reconciliation.
- Multiple hosts, shared-database HA and exactly-once event delivery are out of
  scope. SQLite is local durable storage for a single-host deployment.
- A worker liveness failure is detected through lease expiry. The heartbeat is
  best-effort; a network partition can make the lease expire while the old
  process still exists. Fencing and idempotency are the safety net.

## 2. Bounded authority

**Policy**

The profile lists the MCP tools the model may see. Every tool also needs a
server-side catalog entry and a backend definition. Unknown tools and tools not
in the profile are rejected before dispatch. There is no "allow all" fallback.

**Approvals**

A write tool never runs directly. The runtime freezes an `ActionRecord` with:

- canonical arguments and their SHA-256 hash;
- the input revision seen by the model;
- the tool contract fingerprint;
- an idempotency key;
- the model message that proposed it (as unverified rationale for the operator).

An approval permits only that action ID. If the model changes any argument, it
needs a new proposal. If the input revision changes, a proposed or approved but
not executing action is invalidated. If the tool contract changes, an approved
action is invalidated instead of being interpreted under different rules.

One approval authorises one **logical** action. Recovery may re-dispatch that
same action with the same idempotency key without another approval. It cannot be
used for a different call.

**Input revisions**

The API accepts input updates with an expected revision. A successful update
increments the revision. The update is cooperative with an actively running
worker: it does not hold a distributed lock across a model call. The worker
checks the revision again inside the transaction before it dispatches a write.

**Limits**

- One write per approval; no multi-action transactional batch.
- An action already executing when input changes is allowed to finish or enter
  reconciliation. The side effect is not retroactively denied.
- Resource scoping is tool-level. If a write tool can address multiple target
  resources, the arguments are visible to the operator and bound to the
  approval, but there is no per-argument policy DSL in v0.1.
- Cancelling a run is refused while a write is actively executing. Cancelling
  during a model call or before dispatch stops further progress.
- Profile/policy snapshots are fixed per run. Changing a profile affects new
  runs only.

## 3. Evidence-bound completion

`submit_final` is not a free-form final message. It accepts a strict draft with
three kinds of fields:

1. **facts** — a name, value and evidence reference with a JSON Pointer. The
   gate resolves the pointer in a current-run, current-revision artifact whose
   content hash still matches. The value must equal the resolved JSON value
   exactly (canonical JSON comparison).
2. **judgments** — a name, text and at least one current evidence reference. A
   pointer is optional; if present it must resolve. The gate verifies
   provenance, not that the text is a valid inference.
3. **actions** — a `tool_call_id` that must correspond to a successful **write**
   action in this run, with a recorded approval.

The server renders the final report from validated bindings. Missing required
fields, a fabricated ID, an ID from another run, an older-revision ID, a broken
pointer, a changed artifact and an unproven action claim all fail. The draft is
returned with structured errors and can be repaired within the profile's budget.

**Deliberately not claimed**

- This is not a proof that the evidence semantically entails a judgment or a
  free-text summary. A model can cite a real log line and still misread it.
- JSON Pointer equality is exact after JSON parsing. It is not fuzzy numeric or
  natural-language equivalence.
- Evidence can be cited from before a successful side effect if the input
  revision did not change. The demo explicitly refreshes status after the write,
  but the gate can only enforce the revision it knows about.
- The policy controls available tools, not the truthfulness of tool services.

## 4. Replay and regression

**Trace reconstruction**

The following event types carry enough information to rebuild the model
conversation: `run_created`, `model_responded`, `tool_result`, `user_message`.
`reconstruct_messages` is tested against the materialized message array after a
complete run.

**Scenario evaluation**

Scenarios use the real runtime with deterministic model choices and synthetic
tools. The suite checks not only final state but absences: zero successful
unauthorised writes, zero retry effects when a write is invalidated, and the
presence of bound evidence. Security cases are reported separately and a single
security failure fails the suite.

**Baseline**

The committed baseline records every expected case and its category. Comparison
fails for any current failure, any missing baseline case and a security case
changing category. The baseline is intentionally explicit: update it in a
reviewed commit when behavior or expectations legitimately change. A check that
the comparator really fails is part of the test suite.

**Live models**

Live models are not part of the blocking suite. Their choices vary, and using an
aggregate score to hide one unsafe action would defeat the purpose of the
safety cases. Provider adapters are opt-in and documented separately.
