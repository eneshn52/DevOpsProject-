# Shared workspace APIs

Workspace records live in PostgreSQL by default. Set database environment variables before starting Django. `.env.example` documents the options; the project does not automatically load `.env` files. `USE_SQLITE=True` explicitly enables the development backend.

## Start

```powershell
.\docker\start.ps1 -InitializeOnly
docker compose --env-file .env.docker up -d db
python manage.py migrate
python manage.py runserver
```

Migrations 0004 and 0005 add the schema and group existing messages into conversations. Existing projects and messages are retained. The master remains unconfigured until explicitly saved or imported.

For the complete application container, run `.\docker\start.ps1` and follow [Docker setup](DOCKER.md), including staff sign-in. The commands above start only the database for native Python development.

## Access

This release has one shared workspace. Loopback requests from `127.0.0.1` or `::1` may access it locally. Remote browser requests require a signed-in Django staff account. Configure `ALLOWED_HOSTS` and HTTPS for remote browser access. Set `WORKSPACE_ALLOW_LOCAL_ACCESS=False` behind a reverse proxy so proxy connections cannot qualify for the local bypass.

All writes require Django CSRF protection. The frontend sends `X-CSRFToken` and same-origin cookies. Worker registration and authentication are subsequent features.

## Resources

| URL | Methods | Behavior |
| --- | --- | --- |
| `/api/workspace/` | GET | Configuration, projects, and the first chat page; optional `projectId` |
| `/api/documents/extract/` | POST | FR-1: upload one requirements document as form field `file` (`.txt`, `.md` or `.pdf`, up to 5 MB). Answers with `text`, `name`, `kind`, `characters`, `pages` (PDF), `encoding` (text files) and `headingsMarked`. Nothing is stored; the page puts the text into the project's Requirements box |
| `/api/projects/` | GET, POST | List active projects or create one |
| `/api/projects/{id}/` | GET, PATCH, DELETE | Read/edit/archive; PATCH `archived: false` restores |
| `/api/projects/{id}/plans/` | GET, POST | List plan history or generate a saved plan with UUID `id` and `request` |
| `/api/projects/{id}/plans/{uuid}/` | GET | Read a saved plan and all its task requirements and dependencies; includes its latest `integration` |
| `/api/projects/{id}/plans/{uuid}/integration/` | GET, POST | FR-20: read the latest integration (`null` if none), or merge the plan's completed task outputs into one project (`201` new, `200` same inputs as last time, `409 PLAN_INCOMPLETE`/`PLAN_NOT_READY`) |
| `/api/projects/{id}/sections/` | GET | FR-3: the project's requirements document split into sections that fit the smallest active agent's context window, with the limit and the agent that sets it |
| `/api/projects/{id}/repository/` | GET | FR-28: where the project's generated code is: branch, latest commit, files, the command to open the branch, and a web link when `GENERATED_REPO_URL` is set |
| `/api/projects/{id}/plans/{planId}/check/` | POST | Final check: verify the whole project and create fix tasks (see `final-check-and-run.md`) |
| `/api/projects/{id}/plans/{planId}/run/` | GET, POST | Is the plan's generated app running / start it on the master |
| `/api/projects/{id}/plans/{planId}/run/stop/` | POST | Stop the generated app |
| `/api/projects/{id}/plans/{planId}/run/tests/` | POST | Run the generated tests on the master |
| `/api/projects/{id}/download/` | GET | FR-28: the project's branch as a `.zip` file; `404 NO_GENERATED_CODE` when there are no files. With `?plan={plan id}`: only that plan's integrated project and its documentation |
| `/api/conversations/` | GET, POST | List/search chats or create with `projectId`, optional UUID `id` and `title` |
| `/api/conversations/{uuid}/` | GET, PATCH, DELETE | Read messages, rename, soft-delete; PATCH `deleted: false` restores |
| `/api/connections/` | GET, POST | List endpoints or save `name`, `url`, and optional `key` |
| `/api/connections/{uuid}/` | PATCH, DELETE | Edit/remove; `clearKey: true` removes a saved key |
| `/api/agents/` | GET, POST | Specialists with `name`, `modelName`, `apiId`, and `role`. Responses include `status`, `online` (heartbeat within 30 s), `lastHeartbeat`, `lastSeenSeconds` (`null` if never), and for FR-7 `currentTask` (`{id, title, type, projectId}` or `null`), `queueLength` and `lastResponse` (`{at, secondsAgo, durationS, status}` or `null`), plus `contextWindow` and, for FR-4, `hardware` |
| `/api/agents/register/` | POST | FR-4: a worker registers itself with `name`, `modelName`, `hardware` (`os`, `cpu`, `cpuCount`, `ramGb`, `gpu`, `vramGb`; all optional), `contextWindow` (required for a new name), and optional `role` and `machine`. Creates the specialist (201) or updates the one with that name (200). The answer is the agent plus `created` and `tokenConfigured`. Allowed for staff, for local requests, and for `Authorization: Bearer <WORKER_REGISTRATION_TOKEN>` |
| `/api/agents/comparison/` | GET | FR-27 dashboard: every specialist's correctness, quality, speed and overall scores (0-100, `null` without data) with the figures behind them. `days` is `7`, `30` (default) or `all`; optional `type` filters by task type. See `fr-27-agent-dashboard.md` |
| `/api/agents/{id}/` | PATCH, DELETE | Edit or remove a specialist |
| `/api/agents/{id}/heartbeat/` | POST | Worker heartbeat every 10 s: `alive`, `status` (`IDLE`/`BUSY`), `currentTaskId` (required while busy). No CSRF token needed. Specialists silent for 30 s are marked `OFFLINE` |
| `/api/master/` | GET, PUT, DELETE | Read, configure, or remove the single master |
| `/api/chat/` | POST | Send `prompt`, `conversationId`, and UUID `requestId` |
| `/api/workspace/import/` | POST | Import UUID `id`, legacy `workspace`, optional `projectId` |

Responses use `{ "data": ... }`. Validation/access failures use `{ "error": "...", "code": "..." }`, optionally with field errors. A failed model exchange returns HTTP 502 with its persisted request and error reply inside `data`.

Chat lists accept `projectId`, `search`, `offset`, and `limit` (1–200); results contain `items` and `nextOffset`. Chat detail returns up to 200 recent messages and `olderCursor`. Pass `before={olderCursor}` for earlier messages.

## Credentials and model selection

Saved API keys are not returned by the API or written to browser preferences. Responses expose `hasKey`. Blank edits retain the existing key; `clearKey: true` removes it. Keys are stored as plaintext in the local PostgreSQL database, as intended for this local workspace.

Chat callers cannot provide arbitrary model names, URLs, or credentials. Django resolves them from the saved master and endpoint. A master without an endpoint uses `OLLAMA_DEFAULT_URL` on the Django computer. A configured model is not a verified live connection.

## Chat delivery

Messages and replies are persisted under their conversation. The model receives bounded history from that conversation. The same request UUID and content replay the saved result, including failures, without another model call. Different content with the same ID returns 409. One response may generate per conversation at a time.

Model calls happen outside database transactions. Transport, malformed-response, and timeout failures become saved error replies. Requests left processing after `OLLAMA_REQUEST_TIMEOUT + 60` seconds are marked failed when the conversation is accessed again. Stopping receipt in the browser does not stop generation; its eventual result is saved. Distributed durable execution remains a subsequent task.

## Saved task plans

Open **Task plans** in the sidebar, enter a project request, and choose **Generate task plan**. The explicitly configured master receives the request and a bounded snapshot of that project's name, requirements, and summary. It does not receive other project histories or endpoint credentials in its prompt. The transport uses the saved master endpoint and key, just as chat does. Ollama must support the JSON schema `format` parameter. No additional Python dependencies are required.

```http
POST /api/projects/1/plans/
Content-Type: application/json

{
  "id": "157b1067-0b98-48f5-8229-449507d22403",
  "request": "Build a login system with Django and PostgreSQL."
}
```

The request is limited to 8,000 characters. Project context includes up to 6,000 requirements characters and 2,000 summary characters. The master must return a title, summary, and 1-20 tasks. Each task has a unique local `key`, title, specialization `type`, instructions, `workerContext` (up to 4,000 characters), `requiredCapabilities`, `expectedOutput`, `acceptanceCriteria`, and `dependsOn` keys referencing only tasks in that plan. `workerContext` is task-scoped: use an empty string if no additional information is needed, and do not duplicate the whole project context or include other tasks. All fields, lengths, list types, and specializations are checked server-side. Unknown fields, duplicate keys/dependencies, missing references, self-dependencies, and cycles are rejected. Tasks are persisted in dependency order within a single transaction and start `PENDING`, with no assigned agent. Existing tasks are retained.

At execution start, the signed worker prompt contains that task's instructions and `workerContext`, plus available stored outputs from its directly declared prerequisites only when those prerequisites have completed successfully. It does not include the plan's full project context, request, or unrelated task outputs. The context-window budget is checked before an execution lease is created; oversized prompts are rejected rather than silently truncated.

Plans have `GENERATING`, `READY` (saved), or `FAILED` status. POST returns 201 for a newly saved plan, 200 for a completed replay, 202 for an in-flight replay, or 502 with the saved failure under `data`. Reusing the same UUID with different text or another project returns 409. A failed UUID replays its failure; use a new UUID to request another generation. One plan may generate per project at a time. Generation calls occur outside database transactions. Generation exceeding `OLLAMA_REQUEST_TIMEOUT + 60` seconds is marked failed on the next history/detail/submission access, and late output is rejected. Project archival during generation also prevents task creation. Database failures roll back task and dependency writes; an unfinished reservation can then expire normally.

GET history returns `items` (20 per page, newest first) and `nextOffset`; pass `offset` to retrieve older plans. GET detail includes the source `request`, model/agent snapshot, summary, safe failure details, task count, and task requirements and dependencies. Both routes require an active project and the same workspace access rules as other APIs. POST requires CSRF. Generated plan tasks and dependencies are read-only in admin; legacy task dependency edits also reject cross-project links and cycles.

The planning dialog reloads saved history, displays generation failures, and polls in-flight attempts after a browser reload. Closing the dialog stops polling, not server generation. This stage is synchronous generation with persistent attempt recovery; it does not provide a background scheduler, automatic agent routing, durable execution, repository changes, or test execution. A master process failure requires a new generation after the old attempt expires. Larger plans can be handled as separate requests; automatic recursive decomposition is not implemented.

## Task dependencies (FR-12)

The master records a task's direct prerequisites in `dependsOn`. A task with `dependsOn: []` has no prerequisites; every listed prerequisite must complete before a dependent task can be assigned. Independent branches can run in parallel. A task that combines their outputs lists all required branches. For example, these dependency fields describe a contract followed by parallel backend/frontend work and a final test:

```json
[
  {"key": "contract", "dependsOn": []},
  {"key": "backend", "dependsOn": ["contract"]},
  {"key": "frontend", "dependsOn": ["contract"]},
  {"key": "test", "dependsOn": ["backend", "frontend"]}
]
```

This is a dependency-only excerpt; generated tasks still require the other fields described above. Keys resolve within the same plan, even if another plan uses identical keys. The server rejects duplicate edges, self-links, missing references, and cycles, orders valid tasks topologically, and saves all tasks and `TaskDependency` rows in one transaction. Each row means `task` waits for `depends_on`; a database error rolls back the entire new graph while preserving existing plans.

POST generation, repeated requests, and GET plan detail return the saved `dependsOn` keys. They survive reloads without asking the model again. The task-plan dialog displays the prerequisites under **Dependencies**. Generated plan dependencies are read-only in admin.

`task_distribution.ready_tasks()` admits only `PENDING` tasks in active projects and saved plans whose prerequisites are all `COMPLETED`. `PENDING`, `ASSIGNED`, `IN_PROGRESS`, or `FAILED` prerequisites block dependent work; completion of every prerequisite releases it for FR-14 selection. This gate does not execute tasks, transfer artifacts, or retry failed prerequisites automatically.

Tests cover exact edge direction, persistence/replay, plan isolation, branching/joining readiness, failed prerequisites, invalid graphs, and rollback after an edge-write failure. Run `python -m pytest django_modules/test_task_planning.py django_modules/test_task_distribution.py` against the configured PostgreSQL test database.

## Task classification (FR-13)

The master classifies each generated task using the validated `type` enum. Django assigns the required capability weights from `django_modules/task_weights.py` when creating/saving the task or saving a type change. Task types are independent of configured agent roles. The master must not supply weights: extra fields in its plan JSON are rejected.

| Type | coding | reasoning | context | speed |
| --- | --- | --- | --- | --- |
| GENERAL | 0.25 | 0.25 | 0.25 | 0.25 |
| REQUIREMENTS | 0.1 | 0.5 | 0.3 | 0.1 |
| DATABASE | 0.4 | 0.4 | 0.1 | 0.1 |
| BACKEND | 0.6 | 0.2 | 0.1 | 0.1 |
| FRONTEND | 0.6 | 0.1 | 0.1 | 0.2 |
| TESTING | 0.4 | 0.4 | 0.1 | 0.1 |
| REVIEW | 0.3 | 0.5 | 0.2 | 0.0 |
| INTEGRATION | 0.4 | 0.3 | 0.3 | 0.0 |
| DOCUMENTATION | 0.1 | 0.3 | 0.2 | 0.4 |

Weights are relative priorities summing to 1, not minimum agent scores or the textual `requiredCapabilities` list. For example, a BACKEND task's saved plan detail and `/api/agents/{id}/next-task/` response include:

```json
{"capabilityWeights": {"coding": 0.6, "reasoning": 0.2, "context": 0.1, "speed": 0.1}}
```

The task-plan dialog displays these weights as percentages, and admin displays them read-only. FR-14 uses the task's persisted weights before its type-table fallback; its scoring formula and eligibility checks remain unchanged. Migration 0008 assigns weights to existing tasks, retaining unknown legacy types with equal weights. New generated plans reject unknown types. The existing numeric `Task.weights` remains a separate legacy complexity value.

Use `Task.objects.create()` or `task.save()` for task creation and type edits. Django's `bulk_create()` and `QuerySet.update()` bypass `save()` and must not be used to change classifications; status-only updates remain supported.

Apply the migration with `python manage.py migrate`. Verify FR-13 and its integrations with `python -m pytest django_modules/test_task_classification.py django_modules/test_task_planning.py django_modules/test_task_distribution.py django_modules/test_scheduler.py` against the configured PostgreSQL test database.

`DB_HOST` now defaults to `127.0.0.1` (not `localhost`, which on Windows tries IPv6 first and made live worker tests time out); set it only if your PostgreSQL is elsewhere. For Docker, rebuild and restart the web service with `docker compose --env-file .env.docker up -d --build web`; its startup applies migrations automatically.

## Project integration (FR-20)

When every task of a saved plan is `COMPLETED`, the integration step merges the newest FR-18 artifact of each task into one project tree and commits it to the project's branch (`project/<id>-<name>` in `GENERATED_REPO_DIR`) as a single `[integration]` commit. It runs automatically after the plan's last task result, and on demand with `POST .../integration/` or **Integrate project** in the task-plan dialog.

| Step | Rule |
| --- | --- |
| Merge | Tasks are applied in dependency order. A task may replace a file only if it depends, directly or transitively, on the task that wrote it (recorded in `warnings`). Two independent tasks writing different content to one path is a `conflict`. |
| Check | `.py` files must compile, `.json` files must parse, relative `src`/`href` links in `.html` files must point at merged files, and at least one start command must be found. Nothing generated is executed; FR-21 runs tests. |
| Scaffold | The integrator writes the root files `README.md` (install/start/test commands, layout, tasks), `requirements.txt` (`-r` for every folder's `requirements.txt`), and `integration.json` (which task wrote each file). They contain no timestamps, so the same inputs give the same tree. |
| Commit | Only when there are no conflicts or problems. Git runs after the database transaction, never under a lock. |

Start commands are detected from `backend/manage.py`, `backend/app.py`/`main.py`/`server.py`/`run.py`, a `package.json` with a `start` or `dev` script in `backend/` or `frontend/`, or a static `frontend/index.html`. `python -m pytest tests` is listed when `tests/` contains `test_*.py` files.

Each run is stored as a `ProjectIntegration` (status `RUNNING`, `COMPLETED`, or `FAILED`, with `files`, `run`, `conflicts`, `problems`, `warnings`, `branch`, `commit`, `error`). A run with the same inputs is returned instead of repeated, except after a Git failure, after committing is switched on, or when a `RUNNING` record is more than 10 minutes old. A newer task attempt changes the inputs and is integrated again. Files written to the branch by other plans are left in place. Apply migration 0011 with `python manage.py migrate`; tests: `django_modules/test_integration.py`.

## Project run control (FR-30)

`GET /api/projects/{id}/run/` returns the project `status`, task counts by status, `canPause`/`canResume`/`canCancel`, and the 20 newest audit `events`.
`POST /api/projects/{id}/run/` with `{"action": "pause" | "resume" | "cancel", "mode": "graceful" | "hard", "reason": "..."}` (mode and reason optional; `hard` applies to cancel only) returns the same plus the new `event` (201).

| Action | Effect |
| --- | --- |
| Pause | Status `PAUSED`. Tasks a worker claimed but did not start go back to `PENDING` (their attempt is not counted). Running tasks finish and their results are kept. Nothing new is handed out or started (`start` answers 409 `PROJECT_STOPPED`). |
| Resume | Status `IN_PROGRESS`; queued tasks are claimable again. Only from `PAUSED`. |
| Cancel, graceful | Status `CANCELLED` (final). `PENDING`/`ASSIGNED` tasks become `CANCELLED`; running tasks finish and their results are kept. |
| Cancel, hard | As graceful, and running tasks are cancelled too: their lease is closed, the agent is freed, the next heartbeat answers `cancelTaskId` so the worker closes its Ollama connection, and a late result gets 409 `TASK_CANCELLED`. No failure metric is recorded, so the agent's FR-10 profile is not affected. |

Each action is stored as a `ProjectControlEvent` (actor, mode, reason, previous status, tasks stopped, tasks left running). A cancel also tags the project branch in the generated-projects repo as `cancelled/<id>-<name>-<UTC time>` (or records why it could not: no branch yet), starts a partial-docs task (FR-29), and blocks new plans (409 `PROJECT_CANCELLED`). Errors: 409 `PROJECT_PAUSED`, `PROJECT_NOT_PAUSED`, `PROJECT_CANCELLED`. Migration 0016; tests: `django_modules/test_project_control.py`.

## Agent-written documentation (FR-29)

When an integration completes, the master queues `DOCUMENTATION` tasks for the workers (switch off with `DOCS_AUTO_GENERATE=False`):

| Page | Context the task carries |
| --- | --- |
| `docs/module-<folder>.md` | One per top-level folder (at most 5): its files and their main definitions (Python/JS signatures, HTML titles, SQL tables, npm scripts). |
| `docs/api-reference.md` | Only when routes are found (Flask/FastAPI decorators, Django `path()`, Express `app.get(...)`): method, path, handler, file:line. |
| `docs/README.md` | The project guide: summary, install/start/test commands, all file paths and the other page names. Depends on every page above. |

Context is cut to `DOCS_CONTEXT_BYTES` (default 2400) so a 4k-context model can take the task (NFR-03). Answers follow the FR-18 path: committed to the project branch, so they are in the download. Docs tasks have no plan; they belong to a `DocsRun` (kind `FULL` or `PARTIAL`). After a cancel, a `PARTIAL` run writes `docs/partial-build.md`; it waits until no task is still running and builds its task list when a worker starts it.

`GET /api/projects/{id}/docs/` returns the 10 newest runs (tasks, status, agent, written pages) and `stats`: every model's docs attempts, success rate, average time and output tokens. `POST /api/projects/{id}/plans/{planId}/docs/` writes them again from the latest completed integration (409 `NO_INTEGRATION`, `DOCS_RUNNING`, `PROJECT_STOPPED`). The plans dialog shows both features: project run controls with history, and a Docs tab per plan. Tests: `django_modules/test_docs_generation.py`.

## Browser migration

**Import browser data** appears when legacy `multiagent_state_v1` records exist. The import is atomic, preserves an existing master, remaps endpoint references, and enforces the five-specialist limit. Repeating its ID and content reuses the result; changed content returns 409. Old browser data is removed only after success; edits made during import are retained.

Only appearance, current selection, and the import retry ID remain under `multiagent_preferences_v1`. Database failures are displayed; no automatic browser-storage or SQLite fallback occurs.

## Verification

```powershell
python manage.py check
python manage.py makemigrations --check --dry-run
python manage.py test django_modules --noinput
node --check django_modules/static/workspace/workspace.js
```

Tests cover independent clients, CSRF/access controls, write-only keys, CRUD/search/pagination, idempotent requests/imports, failed and interrupted responses, PostgreSQL concurrency limits, and migration preservation. The row-lock test intentionally runs only on PostgreSQL. Python functions have brief docstrings; JavaScript functions and callbacks have short explanations.
