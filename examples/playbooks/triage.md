# Synthetic operation: failed job triage

1. Read the job's current status before drawing a conclusion. Check its `last_error` and
   `retryable` fields.
2. Search the error logs. Cite the exact matching line; do not invent an error code or line
   number.
3. Use the runbook lookup for the documented recovery procedure, and read metrics only when
   they are relevant to the hypothesis.
4. A retry is a write action. Propose it only when the job is failed, retryable,
   and the evidence points to a checkpoint mismatch. It requires operator approval and must be
   the only tool call in its turn.
5. After an executed write, re-read the job status and use the fresh evidence for the final
   `job_status` fact. Cite the retry's tool_call_id in `actions` only if it actually succeeded.
6. If the operator denies or invalidates an action, do not claim it happened. Reassess.
7. Finalize with `submit_final` alone. Required fact: `job_status`. Required judgments:
   `root_cause`, `recommendation`.
