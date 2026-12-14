# FR-15: view and manually override an assignment

- [x] View the current assignment, pin, scheduler recommendation, eligible specialists and assignment history.
- [x] Pin a task to one specialist or remove the pin to return it to automatic scheduling.
- [x] Keep assignment changes in the pull-based worker flow; the master never pushes a task.
- [x] Record every successful change in `TaskAssignmentEvent`.
- [x] Show assignment controls and pinned badges in the task dependency graph.

Code: `django_modules/manual_assignment.py`, `django_modules/scheduler.py`, and `django_modules/task_distribution.py`.
Tests: `django_modules/test_manual_assignment.py` and `django_modules/test_scheduler.py`.

## Why a pin, not a push

Workers remain pull-based. An idle worker calls `GET /api/agents/{id}/next-task/`; the scheduler selects and atomically
claims a ready task for that worker (`PENDING` to `ASSIGNED`, incrementing attempts). The worker then starts the task
through its authenticated start endpoint, which creates the execution lease and changes the task to `IN_PROGRESS`.

FR-15 stores a `manual_agent` pin on the task. A pin changes the scheduler's candidate selection, but it does not contact
a worker, claim a task, create a lease, or run anything. If the pinned specialist is offline, the task stays queued until
that specialist comes online. The claim still happens only when that worker asks for work. Claim-time pin comparison
protects against a stale scheduler read if a user changes the pin concurrently.

## Assignment status rules

| Task/project state | Manual assignment behavior |
|---|---|
| `PENDING` | Set or clear the pin. The task remains queued and unclaimed. |
| `ASSIGNED`, no running result lease | Return the unstarted claim to `PENDING`, clear `assigned_agent`, decrement attempts without going below zero, then set or clear the pin. A late start from the old worker is rejected by the existing `WRONG_WORKER` check. |
| `ASSIGNED`, a `RUNNING` result lease exists | Reject with `409 TASK_RUNNING`; do not disturb the lease. |
| `IN_PROGRESS` | Reject with `409 TASK_RUNNING`. Let the active lease finish or fail. |
| `COMPLETED`, `FAILED`, or `CANCELLED` | Reject with `409 TASK_FINAL`. |
| Project `CANCELLED` | Reject with `409 PROJECT_CANCELLED`. |

A selected specialist must exist, must not be the master, must have a model, and must have enough configured context for
the task. A valid offline specialist is allowed; the response warns that the task waits until that agent comes online.
Sending `agentId: null` removes the pin and resumes automatic ranking.

## API

`GET /api/projects/{project_id}/tasks/{task_id}/assignment/` returns task status and attempts, the current worker and
pin, the recommended agent, ranked candidate details (model, online state, score, eligibility and reason), and the last
20 assignment audit events.

`PUT` on the same path accepts `{"agentId": "<id>" | null, "reason": "..."}`. It uses the workspace API access
boundary, locks the task in a transaction, and responds with the refreshed assignment state. Worker credentials do not
authorize this user-facing endpoint.

## Scheduler and retry interactions

- `rank_candidates()` is a pure scheduler helper shared by task claiming and the assignment view. The displayed
  recommendation uses the same eligibility and scoring rules as a worker's next-task request.
- A pinned task is offered only to its pinned agent, with no score comparison and no benchmark-score requirement.
  The specialist must still be online and meet the task context limit. Prior task failures do not block the user's
  explicit choice; a failed pinned attempt remains visible in the candidate reason and attempt count.
- FR-19 dependency readiness is unchanged. `ready_tasks()` filters tasks whose prerequisites are incomplete before
  candidate ranking, so a pin cannot bypass dependencies.
- FR-23 retries retain the pin, so the user's choice wins over automatic retry exclusions. Removing the pin restores
  automatic retry behavior, including the existing rule that avoids failed agents when an alternative is eligible.

## Audit

Each accepted pin or unpin writes a `TaskAssignmentEvent` with the actor (`project_control.actor_name()`), previous and
new pin, status transition, optional reason, and timestamp. When a worker later claims the task, the pull scheduler also
records the selected agent and `PENDING` to `ASSIGNED` transition. The model is registered read-only in Django admin.
