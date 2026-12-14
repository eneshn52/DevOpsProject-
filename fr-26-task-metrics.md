# FR-26 per-task metrics

FR-27 consumers can call `django_modules.task_metrics.task_metrics(task_id)` in Django. The reader uses one database query and returns a dictionary. An unknown task ID raises `Task.DoesNotExist`. For example, a successful task with one execution might return:

```json
{"task_id":42,"agent_id":7,"duration_ms":2350,"prompt_tokens":150,"completion_tokens":38,"total_tokens":188,"retries":0,"passed":true}
```

| Field | Meaning |
|---|---|
| `task_id` | Task primary key. |
| `agent_id` | Common executing worker across all starts. Null for mixed agents, absent attribution or incomplete history. |
| `duration_ms` | Sum of active worker intervals in seconds, rounded once to integer milliseconds. Includes job validation, in-job model lookup, generation, tests and review. Queue, retry wait, heartbeat polling and outbox delivery are outside the measured interval. A running or expired attempt with no worker measurement makes the total unknown. |
| `prompt_tokens`, `completion_tokens` | Sum each provider component across calls and attempts, including failed executions. A missing component makes that component's sum null. |
| `total_tokens` | Sum of the two complete components, otherwise null. |
| `retries` | Number of evidenced execution starts after the first, including a running retry. Repeated delivery, repeated lease retrieval and abandoned leased-only claims add no starts. |
| `passed` | True for COMPLETED, false for FAILED, null for PENDING, ASSIGNED and IN_PROGRESS. A failed attempt requeued by FR-23 therefore has a pending task outcome. |

## Attempt evidence

Leased workers submit an optional `measurement` in the existing result payload. The master stores the payload in `WorkerTaskResult.result`. The unique task/attempt row identifies the executing agent even after reassignment. Standalone workers submit the same optional field to the existing test-result route. The master persists the accepted report in `Task.test_result` and binds `executing_agent_id` from the checked assignment. The client replays its original submission. Object key order may differ. JSON value types, including booleans, must match. Combined execution also copies the test report to the task; its lease supplies the single measurement for that attempt.

```json
{"version":1,"duration_s":2.35,"calls":[
  {"kind":"generation","prompt_tokens":100,"completion_tokens":30},
  {"kind":"review","prompt_tokens":50,"completion_tokens":8}
]}
```

The worker registers a call before sending its Ollama request and records `prompt_eval_count` and `eval_count` before interpreting generated content. A request with no usable response retains null counts. An empty call list records a measured execution that made no generation or review call. Positive generation time requires a generation call entry, even if both token counts are unknown. A provider-reported zero is also a measurement. Consumers should preserve nulls when exporting or grouping. For per-agent analysis, read individual attempt evidence. Assigning a mixed-agent task total to the last worker would misattribute earlier work.

## Coverage and compatibility

Reads use stored reports and lease evidence, including the saved execution prompt for historical tested leases. Later edits to test cases, project or assignment do not reclassify recorded executions. Standalone attempt identifiers support integers and canonical unsigned decimal strings (including zero). The original representation is retained for replay. A recorded review verdict requires review call evidence even when provider counts are unavailable. Positive generation counters must agree with the generation call; legacy zero placeholders can accompany unavailable counts or a failure before output acceptance.

Older workers can still deliver or replay results. Accepted legacy leased durations remain usable. Positive legacy generation counts can supply individual components for generation-only tasks. Default zeros and incomplete review usage stay unknown. A standalone test-only duration cannot establish full execution time. Server expiry timestamps measure lease occupancy and cannot supply active worker time.

A standalone worker can disappear after a claim without submitting evidence. If any numbered claim lacks execution evidence, the reader returns null for attribution, retries, duration and tokens. Final task status remains usable. Measurements also remain null before the first execution. The reader makes no historical writes.

FR-21 and FR-22 still determine acceptance of tested output. FR-23 automatically retries and reassigns leased executions. The standalone Python runner finalizes its test report directly and does not participate in automatic retry or reassignment. FR-9 benchmark correctness, FR-18 artifact commits and FR-20 integration have their own outcomes. Existing FR-9 speed calculations use primary generation tokens and time. FR-10 continues consuming its existing attempt-level Metric rows.

## Task plans and API

Expand a task in **Task plans** and open **Task metrics**. The panel loads
`GET /api/tasks/<id>/metrics/` on demand. Workspace administrators and permitted
local clients receive the summary above under `data`, plus `data.attempts` in
attempt order. An unknown task returns 404 and unauthorized access returns 403.

Each row includes `attempt`, `agent_name`, `model`, `duration_ms`, `prompt_tokens`,
`completion_tokens` (output), and `success`. The agent name comes from the worker
record and the model from the lease. Standalone reports have no model snapshot.
Unknown measurements and unsettled outcomes are null. An empty array displays
"No attempts yet".
