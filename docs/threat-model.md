# Threat model and security notes

AgentLedger is a local reference runtime. This document states the boundary so
that a demo result is not mistaken for a production security certification.

## Assets

- the operator's authority to approve an exact side effect;
- integrity of inputs, evidence, ledger events and final reports;
- the synthetic job state and host resources in the Compose deployment;
- any data a future user places in tool results or run inputs.

## Trusted and untrusted components

| Component | Assumption |
| --- | --- |
| model and model output | untrusted decision maker; may hallucinate, be prompt-injected or propose malicious arguments |
| operator | trusted to approve the exact proposal shown; API access must be protected if not loopback-only |
| MCP server code and images | trusted part of the scaffold; they are not an arbitrary-code sandbox |
| ledger database and artifact files | trusted integrity boundary; artifact bytes are hash-checked on read and grading |
| Docker host | trusted; container isolation protects the host from mistakes but is not a multi-tenant boundary |

The model can be persuaded by text inside a log or document. The design does not
try to prevent that at the prompt level. It prevents the resulting **capability**
from exceeding the profile: write tools require an out-of-band approval, each
approval is bound to visible arguments, and no shell tool is exposed. Prompt
injection remains relevant to the operator reviewing a proposal and to semantic
correctness of judgments.

## Threats and mitigations

| Threat | Mitigation in v0.1 | Residual risk |
| --- | --- | --- |
| model calls a forbidden tool | profile allowlist checked before dispatch; unknown tools rejected | a permitted read tool can still read whatever the synthetic service exposes |
| model changes arguments after approval | proposal freezes canonical args and hash; a new call needs a new approval | operator must review the exact args |
| stale approval reused after input change | revision is bound to the action and checked before execution; stale turns are closed | already executing writes can finish |
| contract changes under an approved action | contract fingerprint is compared before execution; mismatch invalidates | schema-level only; server semantic changes are not detected |
| duplicate write after a crash | stable idempotency key, optional reconcile tool, persistent dedupe in the demo change service | tools that cannot dedupe or reconcile stop for human resolution |
| fabricated evidence ID / leaked pointer | evidence is run-scoped, hash-checked and revision-checked | valid evidence can be misinterpreted |
| someone edits artifacts | SHA-256 verification against recorded evidence | an attacker who can rewrite both ledger and blobs is outside this boundary |
| MCP server reaches the internet | MCP containers are only on an internal network | host compromise or misconfigured Compose is outside scope |
| MCP server reads run secrets | ledger and demo volumes are separate; API and worker do not expose secrets to MCP tools | tool outputs themselves may contain sensitive data |
| API exposed without authorization | binds 127.0.0.1 by default; optional Bearer token | disabling the token and publishing the port is unsafe; no rate limiting |
| secrets in prompts/logs | tokens and environment variables are not included in prompts or events | run inputs, tool outputs, artifacts and traces are stored as-is; no general redaction |
| resource exhaustion | per-run model/tool/finalization budgets, container limits/cap drop | no request rate limiting; a local operator can still consume resources |
| supply-chain compromise | locked dependencies, pinned Python base, minimal dependencies, CI checks | no reproducible-build attestation or signed image in v0.1 |

## Network and filesystem layout

The Compose stack separates:

- an `edge` network with the API and host port `127.0.0.1:8000`;
- a `toolnet` internal network with worker and MCP servers;
- an `egress` network for the worker if a real model provider is enabled;
- a `demo-data` volume readable by MCP servers;
- a separate `ledger-data` volume for the API and worker.

The API container does not join `toolnet`. MCP containers do not join `egress`.
Containers run as UID 10001 with a read-only root filesystem, no added
capabilities, `no-new-privileges` and a temporary `/tmp`. The internal MCP token
is defence in depth, not the only boundary. No Docker socket is mounted.

## Authentication and deployment

The scaffold targets a local operator. The API has no users, roles or tenant
isolation. When exposed beyond loopback, set `ALEDGER_API_TOKEN`, terminate TLS
at a proxy and restrict who can read run inputs and artifacts. The default MCP
token in Compose is a development value documented in `.env.example`; change it
on any shared host.

## Data handling

All shipped scenarios, prompts, logs and metrics are synthetic. Tool results
and run inputs are persisted in the event log, messages, artifacts and exported
traces. The model provider receives messages and tool outputs needed for a turn.
There is no built-in PII detection, redaction or retention policy. Do not point
this scaffold at production logs without adding those controls and reviewing the
model provider's data handling.

## Out of scope

Multi-tenant isolation, per-run containers or volumes, hostile user-supplied code,
arbitrary shell execution, distributed consensus, denial-of-service resistance
against a privileged operator, semantic truth verification and regulatory
compliance are not provided.

## Reporting

Once the repository is published, report suspected policy bypasses, approval or
evidence-gate escapes, artifact tampering paths or container-boundary issues
through GitHub's private vulnerability reporting channel. Do not include real
company logs, API keys or customer information in a public issue. See
[SECURITY.md](../SECURITY.md).
