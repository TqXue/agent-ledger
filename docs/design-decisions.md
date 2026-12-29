# Design decisions

These are the trade-offs that keep the project inspectable. They are not
intended as universal recommendations for every agent platform.

## Local-first SQLite, not a distributed stack

The difficult properties are atomic checkpoints, lease fencing, version-bound
approvals and evidence validity. MySQL, Redis and MinIO would add deployment
surface without proving those properties. SQLite WAL plus explicit transactions
supports the single-host reference and makes the OS-kill test practical. Storage
seams (Ledger transactions, artifact interface) are deliberately narrow so a
server-backed adapter can be added later.

## Append-only events plus a materialized projection

Events are the audit and reconstruction source. The run row and action rows are
materialized for fast checks and API reads. A crash can leave only committed
state because both are written in one transaction. A snapshot store or event
compaction is not needed at this scale.

## Commit the model decision before acting

Re-calling a model after a crash would produce a different decision than the one
an operator may already have approved. The response, including its
input-revision marker, is therefore durable before tool handling. A resumed run
uses the stored decision or explicitly closes a stale turn.

## One actionable write per turn

Writes, `request_input` and `submit_final` must be the sole call in an assistant
turn. Batched read calls are allowed. This prevents a model from authorising a
sequence that silently continues after a human decision, and it removes a class
of ambiguous multi-side-effect journaling. The cost is an extra model turn.

## Input revision rather than a dependency graph

A generic dependency graph for "which derived facts are stale" was rejected for
v0.1. Instead, an input update has a clear contract: old approvals cannot
execute, old evidence cannot satisfy the final gate, and the agent must
re-establish live facts. The harness does not pretend to infer which tool
outputs depend on which input field.

## Deterministic evidence gate, no LLM judge

The gate checks facts that can be resolved, artifact integrity and authority for
action claims. It does not ask another model to judge whether a narrative
conclusion is supported. That would add cost, non-determinism and a second model
to trust. The boundary is documented rather than blurred.

## Read and change MCP servers are separate

Read tools are automatically allowed; write tools have a different effect class.
Separating the servers makes the Compose policy concrete: a write credential and
write network identity are not needed for status and log inspection. MCP
annotations are not trusted as the authorization source; a server-side catalog
is.

## No shell tool in the reference domain

The synthetic triage task does not need arbitrary command execution. Adding one
would require a serious OS sandbox discussion and would distract from approvals,
idempotency and evidence. The scaffold demonstrates tool-level least privilege,
not general untrusted-code isolation.

## Fresh MCP sessions per operation

The synchronous worker adapter opens a short-lived Streamable HTTP session for
each list/call operation. This keeps the adapter small, reconnect behavior
obvious and tests simple. It is inefficient at high throughput and currently
produces benign session-close log noise from the SDK. A persistent async client
is a natural later optimization.

## Scripted demo first, real model optional

Without a scripted path, a public repository's reproducibility depends on paid
credentials and model availability. The scripted provider exercises the real
runtime, policy and persistence; it is not presented as evidence of model
quality. The OpenAI-compatible adapter is small and provider-neutral.

## SQLite schema and actions are not a general workflow engine

There is no visual DAG, cron scheduler, webhook ingestion or memory subsystem in
v0.1. Those are genuine extensions but each adds a new trust boundary. The
current repository favors a narrow set of properties with tests that fail when
they are weakened.
