# FR-7: agent status in the interface

**Requirement:** the interface shows each agent's status, current task, queue length and last response time.

Status (online or offline, last heartbeat) was already there from FR-6. This change adds the other three.

## What the user sees

In the agent panel every specialist has two more lines:

```
Working on: Write backend/app.py with the three API routes
Queue: 1 · Last response: 2 minutes ago (1.2 min)
```

- **Working on** is the task the agent has started and not finished. Otherwise: "No current task".
- **Queue** is the number of tasks handed to the agent that it has not started yet.
- **Last response** is the last result the worker sent back: how long ago, how long the task took (start to result, as seen by the master), and ", failed" when the result was not accepted. Otherwise: "No response yet".

The lines refresh with the status, every 2 seconds while the panel is visible. Long text is cut with "…"; the full text is in the tooltip of the line and of the Online/Offline label.

## API

`GET /api/agents/`, `GET /api/workspace/` (`models`) and the answers of `POST`/`PATCH /api/agents/…` carry three more fields per agent:

| Field | Value |
| --- | --- |
| `currentTask` | `{"id", "title", "type", "projectId"}` or `null` |
| `queueLength` | integer |
| `lastResponse` | `{"at", "secondsAgo", "durationS", "status"}` or `null`; `status` is `COMPLETED` or `FAILED` |

No new endpoint, no new table, no migration.

## How it is computed (`django_modules/agent_status.py`)

`live_status(agent_pks)` reads the values for all agents in three queries:

1. tasks with status `IN_PROGRESS` assigned to the agent (the oldest one, if there were ever two);
2. a count of tasks with status `ASSIGNED` per agent;
3. the newest FR-16 execution record (`WorkerTaskResult`) per agent that has a completion time **and a stored result**.

Point 3 matters: when the master itself closes an execution (deadline passed, worker went offline, project cancelled) the record also gets a completion time, but the worker never answered. Those records keep an empty `result`, so they are not counted as a response.

Because workers pull one task at a time, the queue is normally 0, or 1 for the moment between "task handed out" and "task started".

## Tests

`django_modules/test_agent_status.py` (9 tests): idle agent; queue before and after start; a finished task becomes the last response with its duration; a failed result is still a response; an execution closed by the master is not; the newest response wins and agents do not mix; the same fields in the workspace load and in a single-agent answer; three queries for any number of agents; the page contains the three texts.

Run: `python -m pytest django_modules/test_agent_status.py -q`
