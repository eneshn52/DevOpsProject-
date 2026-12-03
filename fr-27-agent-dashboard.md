# FR-27: the dashboard compares agents on speed and quality as well as correctness

- [x] Score every specialist from 0 to 100 on correctness, quality and speed, plus an overall score.
- [x] Use real task results only; FR-9 benchmark tasks are left out and the benchmark is shown separately for context.
- [x] Filter by period (7 days, 30 days, all time) and task type.
- [x] Show the leader in each dimension, a sortable table with meters, and the figures behind each score.
- [x] No new tables: everything is read from results that FR-16, FR-21 and FR-22 already store.

Open it with **Agent dashboard** in the sidebar. API: `GET /api/agents/comparison/?days=7|30|all&type=BACKEND`.

## Where each score comes from

| Score | Inputs (per finished attempt, `WorkerTaskResult`) | Formula |
|---|---|---|
| Correctness | status; FR-21 test cases in `result.testReport.cases` | mean of: accepted attempts / finished attempts, passed test cases / test cases |
| Quality | FR-22 review in `result.testReport.review`; attempt number | mean of: approved reviews / (approved + rejected), attempts accepted on the first try / first attempts |
| Speed | `output_tokens`, `generation_duration_s` (or `duration_s`) of accepted attempts | median tokens per second on FR-9's scale: 20 tokens/s = 100, capped at 100 |
| Overall | the three scores | mean of the scores that have data |

- Only the parts of the stored result listed above are read, never the model output. The query count does not grow with the number of attempts.
- When a part has no data (for example no tested tasks), the score uses the part that has data. When nothing has data, the score is `null` and shows as "No data", so a new agent is not ranked last.
- Review errors (the reviewer could not finish) are counted and shown, but they are not held against the agent.
- Speed uses results with at least 32 output tokens, the same minimum as FR-9 and FR-10.
- Standalone FR-21 tasks, which report only through `Task.test_result`, count once for their assigned agent.
- "Best" goes to the highest score in each dimension, and ties share it. An agent with fewer than 5 attempts can only be best when no agent has 5. Such agents are marked "few results".

## Files

| File | Change |
|---|---|
| `django_modules/agent_dashboard.py` | New: scoring (pure functions), database queries and the API view |
| `django_settings/urls.py` | `api/agents/comparison/` |
| `templates/index.html` | Sidebar button and dashboard dialog |
| `django_modules/static/workspace/workspace.js`, `workspace.css` | Leader tiles, sortable table with meters, detail rows, filters |
| `django_modules/test_agent_dashboard.py` | 22 tests |

## Verification

The full suite passed on SQLite (`USE_SQLITE=True`) with 353 passed, 5 skipped and 77 subtests. This includes 22 new tests. PostgreSQL was not running on this machine.

Django checks, the migration drift check (no migration needed), the JavaScript syntax check and `git diff --check` all passed.

The dashboard was also checked in a browser against a separate demo database with four agents, in dark and light themes. The check covered sorting, expanding an agent's figures and the task-type filter. The meter colours passed the contrast and colour-blindness checks against both theme surfaces.
