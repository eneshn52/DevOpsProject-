# Project status and implementation roadmap

Updated: 14 December 2026.

The project provides a local coding workspace with PostgreSQL persistence, chat with a configured master model, validated task-plan generation, an authenticated FR-16 worker execution protocol, and an FR-9 benchmark workflow that updates capability scores after a complete successful run.

## Intended system

One central Django application coordinates a local master model and approximately 4-5 specialist agents on separate computers through APIs. PostgreSQL stores shared project and execution state. The reported hardware budget is 6 GB VRAM and 16 GB RAM; the remaining computers' capacities must be recorded individually.

The intended workflow is:

```text
User request
  -> Master creates a plan                    IMPLEMENTED
  -> Django validates and saves tasks         IMPLEMENTED
  -> Router selects suitable specialists      IMPLEMENTED (FR-13, FR-14; manual override FR-15)
  -> Scheduler releases runnable tasks        IMPLEMENTED (FR-12, FR-19; workers pull their tasks)
  -> Remote agents produce artifacts          IMPLEMENTED (FR-16, FR-18)
  -> Tests, review, and integration            IMPLEMENTED (FR-20 to FR-24; Check and fix)
  -> Completed project and its documentation  IMPLEMENTED (FR-28 download, FR-29 documentation)
```

## Implemented and usable

| Area | What works now |
| --- | --- |
| Workspace interface | Original Codex/Antigravity-inspired layout with sidebar, conversation area, agent panel, dark/light themes, responsive layouts, keyboard shortcuts, settings, and labelled dialogs. Uses Django templates, native JavaScript, and CSS. |
| Project records | Create/select projects in the UI; store names, requirements, summaries, and branch metadata. Project archive/restore is available through the API. |
| PostgreSQL persistence | Projects, conversations, messages, endpoint configurations, agents, chat requests, plans, tasks, and dependencies are stored on the server. The schema is at migration 0018. |
| Conversation history | Saved messages and replies, conversation search, paginated history, deletion and restoration, and reload persistence. |
| Master configuration | Explicitly select the master model and an API connection, or use the default local Ollama endpoint. No automatic selection of a master when none is configured. |
| Specialist configuration | Save up to five specialists with model, role, machine label, API reference, and optional context-window setting. This stores configuration; it does not verify availability. |
| API connections and keys | Save endpoint URLs and keys in PostgreSQL. Keys stay on the server, are sent as Bearer credentials when calling the model, and are omitted from API responses. Blank edits preserve a key; explicit removal clears it. Storage is plaintext, as requested for the local project. |
| Master chat | Django sends bounded conversation context to the configured Ollama-compatible master endpoint, then saves its reply or a safe failure message. |
| Duplicate-request handling | Repeating the same chat or planning request ID and content replays its result without another generation. Conflicting reuse is rejected. |
| Task-plan generation | The master receives a project request and bounded project context, and returns structured JSON containing 1-20 tasks. The UI shows saved history, details, generation state, and failures. |
| Task requirements | Each planned task stores its specialization, instructions, task-specific worker context, required capabilities, expected output, acceptance criteria, and prerequisite task references. |
| Task dependencies (FR-12) | The master records direct prerequisites in `dependsOn`. Django rejects invalid graphs and saves tasks and dependency edges atomically. Saved dependencies survive reload/replay. Assignment admits a dependent task only after every prerequisite is `COMPLETED`, allowing independent branches in parallel. |
| Worker context (FR-17) | The worker prompt includes only its task details, task-specific context, and outputs from its directly declared completed prerequisites; the full project context and unrelated task outputs are excluded. |
| Access and validation | Shared workspace APIs enforce input validation and CSRF for writes. Local loopback access is permitted by configuration; remote browser access requires a Django staff session. Workers authenticate separately, with a token per agent (FR-16). |
| Browser-data migration | Explicit import of older browser-local chats and settings, with duplicate-import protection. Old browser data remains until import succeeds. Browser storage now holds appearance/selection preferences and the import retry ID. |
| Administration and documentation | Django admin, API documentation, design specification, and brief explanations on Python functions and JavaScript functions/callbacks. Generated plan tasks and dependencies are protected from manual admin edits. |
| Docker runtime | Application image with Gunicorn, WhiteNoise/static assets, non-root execution, startup migrations, and readiness checking. Compose runs Django/PostgreSQL with the existing data volume. Windows startup/configuration script and optional Ollama CPU/NVIDIA override files are provided; the default host-Ollama setup was executed and verified. See `DOCKER.md`. |
| FR-16 worker execution | A token-authenticated worker sends heartbeats, claims its assigned task over HTTP, runs the agent's configured Ollama model locally, and returns a leased result with model digest, tokens, and timing. Results are stored with task attempts; offline delivery is retried from the worker outbox. |
| FR-3 document splitting | A long requirements document is split into sections that fit the smallest active agent's context window (`GET /api/projects/{id}/sections/`, shown in the Task plans dialog). The planner now reads up to 12,000 characters whole (`PLANNER_REQUIREMENTS_CHARS`) and the start of every section of a longer document, and asks the master model for a context window that holds them (`PLANNER_NUM_CTX`, 16,384). See `fr-3-document-splitting.md`. |
| FR-28 download and Git branch | **Generated code** in the Task plans dialog downloads the project's branch as a `.zip` and shows the branch, its latest commit, its files and the command to open it; it links to a Git host when `GENERATED_REPO_URL` is set. See `fr-28-download-and-branch.md`. |
| FR-27 agent dashboard | **Agent dashboard** in the sidebar compares specialists on correctness (accepted attempts, passed test cases), quality (approved reviews, first-try acceptance) and speed (median tokens per second) from real task results, with an overall score, period/task-type filters, leaders per dimension and per-agent figures. See `fr-27-agent-dashboard.md`. |
| FR-20 project integration | When a plan's tasks are all completed, their file outputs are merged in dependency order into one project, checked (Python syntax, JSON, HTML links, a start command), given a README/requirements/manifest, and committed once to the project's branch. Conflicting independent outputs fail the integration without a commit. See `WORKSPACE_API.md`. |
| FR-24 output conflict resolution | Different contents for the same file from independent completed tasks in one plan (or legacy plan-less tasks in one project) are recorded as a conflict and sent to a pending INTEGRATION resolver task. The source versions are preserved, pending descendants wait for the resolver, the conflicted path is not overwritten while unresolved, and only a resolver result containing that file can close the conflict and commit it. Sequential task edits are not treated as conflicts. |
| FR-25 project progress dashboard | The task-plan workspace shows project-wide task counts and completion percentage, and a status-colored, interactive dependency graph for the selected plan. Graph arrows point from prerequisites to dependent tasks, live task states refresh while work is running, and the graph scrolls on narrow screens. |
| FR-15 manual assignment | Users can inspect the scheduler's recommendation and specialist eligibility, pin a task to one specialist, or return it to automatic assignment. Pins are honored only when the pinned worker pulls work; unstarted claims are safely requeued, active leases are protected, and accepted changes are audited. See `fr-15-manual-assignment.md`. |
| FR-23 retry and reassignment | A failed attempt returns the task to the queue until `TASK_MAX_ATTEMPTS` (default 3). The retry goes to an agent that has not failed the task when one is available, carries the previous failure reason, and uses a new seed. Tasks held by workers that went offline are taken back. See `fr-23-retry-reassign.md`. |
| FR-9 benchmark and FR-8 scores | Django admin can queue a 14-case benchmark for an online, idle specialist. Coding, reasoning, context retrieval, and generation speed are measured through the FR-16 worker channel. Scores replace the profile together only after all cases return valid results; execution/measurement failures preserve existing scores. |

## Foundations that exist but need working services

A database table or status field is a starting point for these features, not a complete implementation.

| Existing foundation | What still needs to be connected |
| --- | --- |
| Agent status and heartbeat fields | Browser-side health probes and richer availability reporting. Worker heartbeats and stale-agent detection are implemented. |
| Capability metrics and agent scores | FR-8 profile storage and FR-9 benchmark updates are implemented. Routing policy can be refined with real usage. |
| Task assignment, status, and attempt-count fields | FR-14 scoring, FR-15 user assignment pins, FR-16 leases, attempts, result delivery, deadlines, and outbox recovery are implemented. Background scheduling and capacity reservations remain future work. |
| Tasks and dependency records | Dependency validation, runnable-task filtering, and passing completed direct-prerequisite outputs to workers are implemented. Transferring repository artifacts remains future work; failed tasks are retried automatically (FR-23). |
| Code artifacts and artifact reviews | FR-18 stores and commits artifacts; FR-20 integrates them. FR-24 detects conflicting same-file outputs from independent tasks and queues a resolver; automated checks, reviewer execution, and broader final integration remain future work. |
| Execution metrics | Automatic recording of durations, token usage, failures, and retries during worker execution. |
| Git branch metadata | Creating branches/worktrees, synchronizing repository versions, collecting patches, and merging accepted changes. |

## Future implementation, in recommended order

### 1. Verify remote connectivity and worker identity

Implement endpoint health checks and model discovery. Distinguish a reachable model endpoint from a worker capable of editing files or running tools. For workers, define an authenticated registration/heartbeat API and record machine identity, available models, context limits, execution capacity, and last successful contact. Show verified state in the frontend and expire stale availability.

Done when: the central application can verify each configured computer, identify its models/capacity, and detect a disconnected worker.

### 2. Implement capability-based routing

Give specialists explicit capability profiles. Let the master classify a task and recommend a registered agent using structured output. Django validates capability fit, context constraints, and availability, then records the decision and brief rationale. Define what happens when the best suitable agent is busy or unavailable. Start with configured scores and add measured evaluation results later.

Done when: a task selects an eligible specialist through a tested, repeatable workflow, with unsupported or unavailable tasks handled explicitly.

### 3. Implement the background scheduler

Run a scheduler separately from HTTP requests. Find tasks whose prerequisites have successfully completed, route them, and atomically reserve both the task and computer capacity. Commit before making network calls. Run independent work concurrently across machines, initially with one active generation per computer. Persist changes so scheduler restarts do not lose the queue.

Done when: dependency order is respected, independent tasks run in parallel, and competing schedulers cannot dispatch the same task or over-reserve a worker.

### 4. Extend worker execution and recovery

Extend the existing FR-16 protocol with explicit cancellation and bounded retry policy. It already provides task start/result APIs, per-attempt leases, deadlines, idempotent result delivery, and worker outbox recovery. Reject stale results and account for generation that may still be running after a network timeout.

Done when: cancellation and retry policy are explicit and a worker disconnect or scheduler restart does not lose task history, accept obsolete output, or cause uncontrolled duplicate work.

### 5. Give agents a controlled project workspace

Provide repository snapshots or checkouts, explicit file access, and isolated work areas. Define how agents read files, propose changes, run commands, and return artifacts. Associate each artifact with the task, attempt, and repository revision. Pass relevant prerequisite outputs to dependent tasks and prevent concurrent workers from overwriting the same checkout.

Done when: a remote agent can make a reviewable project change and return a reproducible artifact tied to the correct input revision.

### 6. Connect tests, review, and integration

Run the appropriate syntax, build, and test checks against generated changes. Have a review agent assess artifacts and acceptance criteria; return actionable failures for bounded repair attempts. Integrate accepted work, handle conflicts, and perform final project-level verification. Model-generated claims of success must be checked against actual execution results.

Done when: accepted changes are supported by recorded checks and reviews, and the combined project passes its final verification.

### 7. Complete live progress and operational visibility

Stream model output and task events to the frontend, with reconnect/replay behavior. Show assignments, queue state, dependencies, attempts, failures, artifacts, reviews, and execution metrics. Provide explicit run/cancel/retry controls and a final project report. These UI additions can be developed alongside the scheduler and workers.

Done when: the user can follow and control an entire distributed run, including after closing and reopening the browser.

### 8. Verify the complete system on the actual computers

Exercise real master planning, specialist selection, parallel execution, dependency handoff, code review, integration, disconnections, timeouts, duplicate delivery, and restart recovery. Measure model quality and memory use on each machine and adjust context/concurrency limits accordingly. Document local startup, worker setup, backups/restoration, and a repeatable demonstration.

Done when: a representative request produces a verified project across the intended 4-5 computers, including recovery from a deliberately interrupted worker.

## Current limits and verification evidence

- The latest recorded suite passed 51 tests on PostgreSQL, both natively and inside the Linux application container, covering workspace APIs, access controls, request replay, planning validation, concurrency, migration preservation, readiness, and model-address translation. Django checks, migration drift checks, Python compilation, JavaScript syntax, and function-explanation auditing also passed. Updating this status document does not itself represent a new test run.
- Browser verification covered saved plans, task details, reload persistence, invalid-plan failures, and a narrow responsive layout. Planning browser tests used a clearly labelled mocked model in a disposable PostgreSQL database; they did not evaluate real model quality.
- Chat and plan generation currently run synchronously in the Django request. Closing the browser does not itself cancel server generation. Server-process failure is not handled by a durable execution service; stale reservations are marked failed on later access and require a new attempt.
- Plan generation is bounded to 20 tasks and limited project context. Interactive plan editing, recursive decomposition, repository-aware context retrieval, and automatic replanning remain future enhancements.
- A saved `READY` plan means the plan has been saved successfully. It does not mean its tasks have executed. Saved specialist configurations do not mean those computers are online.
- The project currently has one shared workspace. Multi-tenant accounts, public hosting, and database-key encryption are outside the agreed local scope.

## Code and documentation map

| File | Responsibility |
| --- | --- |
| `django_modules/models.py` | Persistent workspace, agent, plan, task, dependency, artifact, review, and metric records. |
| `django_modules/workspace_api.py` | Workspace/project/chat-history/configuration APIs, access checks, validation, and browser import. |
| `django_modules/chat_service.py` | Master-model transport and persisted chat exchanges. |
| `django_modules/task_planning.py` | Structured plan generation, validation, history, and atomic task persistence. |
| `django_modules/manual_assignment.py` | FR-15 user assignment API, shared scheduler recommendations, and assignment audit state. |
| `django_modules/static/workspace/workspace.js` | Browser state, API calls, configuration forms, conversations, and task-plan interaction. |
| `templates/index.html` and `django_modules/static/workspace/workspace.css` | Workspace markup and styling. |
| `django_modules/tests.py`, `test_workspace_api.py`, and `test_task_planning.py` | Existing model, workspace, planning, concurrency, and migration tests. |
| `WORKSPACE_API.md` | API contracts, setup, credential behavior, and implementation limits. |
| `DESIGN.md` | Interface design tokens and conventions. |
| `Dockerfile`, `docker-compose.yml`, and `docker/` | Container build, local service orchestration, startup scripts, and environment initialization. |
| `DOCKER.md` | Local Docker startup, sign-in, persistent data, backups, optional Ollama/GPU setup, and verification results. |

The next recommended implementation is verified agent connectivity, followed by routing and background scheduling. The saved planning foundation is ready for those services.
