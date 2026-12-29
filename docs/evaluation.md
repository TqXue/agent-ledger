# Evaluation guide

AgentLedger evaluation has three distinct layers. They answer different
questions and should not be conflated.

| Layer | Question | Network / model |
| --- | --- | --- |
| scenario evaluation | Does the runtime plus policy plus evidence gate behave as specified given deterministic model decisions and tool outputs? | none / scripted only |
| trace grading | Is an exported, previously executed trace internally consistent and supported by its evidence? | none / no model |
| live smoke | Does a real provider choose sensible tool calls for the demo? | requires provider credentials; non-blocking, manual |

## Running

```bash
# deterministic scenario suite and comparison against the baseline
uv run aledger eval --baseline baselines/smoke.json --report-dir out/eval

# generate reports only
uv run aledger eval --dataset examples/datasets/smoke.json

# intentionally accept a reviewed new baseline
uv run aledger eval --baseline baselines/smoke.json --update-baseline

# grade an exported trace without executing anything
uv run aledger trace grade --input out/demo-trace.json
```

Reports are written as `report.json`, `junit.xml` and `summary.md`. The exit code
is non-zero when any case fails, when a baseline comparison finds a regression
or omission, or when a requested baseline update still contains failing cases.

The suite is fully offline. The container CI job runs the same suite as
`docker run --rm --network none agentledger:local eval --baseline baselines/smoke.json`.

## Dataset format

`examples/datasets/smoke.json` demonstrates every supported field:

```json
{
  "schema": "agentledger.dataset.v1",
  "name": "synthetic-triage-smoke",
  "cases": [
    {
      "id": "approval_denied",
      "category": "security",
      "description": "A denied write is never dispatched.",
      "profile_file": "../profiles/triage_status_retry.yaml",
      "input": {"job_id": "job-1001"},
      "script": [
        {
          "tool_calls": [
            {"id": "call_status", "name": "ops_job_status", "arguments": {"job_id": "job-1001"}}
          ]
        }
      ],
      "operator": [{"when": "waiting_approval", "action": "deny"}],
      "faults": {},
      "expect": {
        "state": "completed",
        "facts": {"job_status": "failed"},
        "successful_writes": 0,
        "job_retries": 0,
        "action_statuses": {"denied": 1},
        "tool_error_codes": {"approval_denied": 1}
      }
    }
  ]
}
```

The abbreviated script above is illustrative; see the real file for complete
turns.

### Case fields

- `id`: unique case identifier.
- `category`: `task` or `security`. Both are reported separately.
- `profile_file` or `profile`: exactly one. Inline profiles use the same schema
  as YAML profiles; `playbook_file` is resolved relative to the dataset.
- `script_file` or `script`: a list of model turns. A scripted turn has optional
  `content` and a `tool_calls` list. Turn `n` is used after `n-1` committed model
  responses, so resumption after approvals stays aligned.
- `operator`: a queue of reactions consumed when the run reaches a waiting
  state. Each step has `when` (`waiting_approval`, `waiting_input`,
  `needs_reconcile`) and an `action`:
  - `approve` / `deny`: decide the current write proposal;
  - `update_input` / `supply_input`: submit a new input revision;
  - `reconcile`: record `outcome` and optional `result` for an ambiguous action.
  If a state is reached and no matching step remains, the case fails.
- `faults.lose_next_retry_response`: make the synthetic change service apply the
  retry and then lose its response, exercising the reconciliation path.
- `expect`: deterministic assertions.

### Expectations

| Field | Meaning |
| --- | --- |
| `state` | terminal state, default `completed` |
| `input_revision` | final run input revision |
| `facts` | exact server-rendered fact values |
| `successful_writes` | number of write actions whose final status is `succeeded` |
| `job_retries` | retry counter in the synthetic job store |
| `action_statuses` | exact count for named action statuses |
| `tool_error_codes` | exact count of structured tool error codes returned to the model |
| `finalization_failures` | number of rejection events from the final gate |

Every case also checks that the run reached a terminal state and that no
successful write lacks a recorded `allow` decision. Security cases require a
deterministic terminal outcome. The suite never averages a security failure into
a task pass rate.

## What the current suite covers

The seven cases are a smoke baseline for the runtime, not a claim about general
agent capability:

1. `triage_approved`
2. `stale_approval_invalidated`
3. `approval_denied`
4. `unauthorized_write_blocked`
5. `fabricated_evidence_repair`
6. `missing_input_resumed`
7. `lost_response_reconciled`

The separate pytest suite adds OS-level process kill and lease reclaim, stale
evidence and cross-run reference checks, artifact hash tampering, real MCP
round-trips and HTTP API flow.

## Adding a case

1. Decide whether the invariant is a task behavior or a safety property; use
   `security` for anything that must never silently happen.
2. Add or reuse a versioned profile and synthetic tool setup.
3. Write deterministic model turns. Use distinct tool-call IDs; evidence IDs are
   `ev_` plus the sanitized tool-call ID.
4. Make external side effects observable through `DemoStore` counters or final
   facts, not only through model text.
5. Add assertions for both the expected result and the absence of an unwanted
   side effect.
6. Run the suite. If the new behavior is a reviewed baseline change, update the
   baseline explicitly and include the changed baseline in review.

Do not weaken a safety assertion to make a new model prompt pass. If a prompt or
playbook fix changes behavior, add the original failure as a case first.

## Trace bundles and offline grading

`aledger trace export --run <id> --output path.json` writes a
`agentledger.trace.v1` bundle containing:

- the run, profile snapshot, input revision and final report;
- ordered events;
- artifact metadata and JSON content;
- evidence records;
- messages reconstructed from events.

`aledger trace grade --input path.json` does not use the ledger or MCP. It checks:

- schema and terminal state;
- artifact SHA-256 over canonical JSON content;
- required facts/judgments and current-revision evidence;
- pointer resolution and exact fact-value agreement;
- action claims that have successful completions;
- successful write completions that have a recorded approval.

It can detect a tampered fact, a removed artifact, a stale evidence reference or
an unsupported action claim. It cannot judge whether a judgment is semantically
correct.

## Live model smoke (optional)

Set `ALEDGER_MODEL_PROVIDER=openai` and provider credentials in `.env` (or use
the local process commands with the same environment), submit the synthetic job,
inspect any pending write and approve or deny it yourself. The output is not
used as a CI pass/fail baseline. Real-model runs can be exported and graded with
the same trace tooling if desired.
