# FR-4: worker agent registration

**Requirement:** a worker registers with the master by sending its name, model and hardware.

Before this change a specialist could only be created by hand in Settings, the worker sent nothing about its computer, and the form had no context-window field, so an agent made on the site received no tasks until someone fixed it in the admin.

## What changed

1. **The worker registers itself.** Started with `--register` (or `"register": true` in its config), the worker checks that its local Ollama has the model, reads its hardware and sends `POST /api/agents/register/`. The master creates the specialist when the name is new and updates it when the name exists, so the same command works on every start.
2. **Hardware is stored and shown.** Operating system, processor, thread count, memory and, when found, the graphics card and its memory. It appears in Settings under the specialist's name and in its form.
3. **The specialist form has "Context window (tokens)".** It is required. The scheduler gives no tasks to an agent without one.
4. A specialist that registered itself has no API connection, and the form no longer forces one on it. Specialists created on the site still need one.

## Starting a worker that registers itself

Copy `worker/register.config.example.json` to `worker/config.json` and fill in the master's address, a name, the model and the context window. Then:

```
python worker/worker.py --execute --config worker/config.json -v
```

The first lines of the log say whether the specialist was created or updated and which id it has.

Config keys added (all optional unless `register` is true):

| Key | Meaning |
| --- | --- |
| `register` | `true` to register on start. Also `--register` on the command line |
| `model` | the local Ollama model; required for registration. After registering, execution uses the model stored on the master, which is this one |
| `context_window` | tokens; required the first time a name registers |
| `role`, `machine` | optional specialty and computer label |
| `registration_token` | see "Who may register"; also the environment variable `WORKER_REGISTRATION_TOKEN` |

## Who may register

The endpoint follows the workspace rules and adds one way in:

- a signed-in staff user (the worker's `username` / `password`), or
- a request from the master's own computer, or
- a worker that sends the master's **registration token**. Set it on the master before `runserver`: `export WORKER_REGISTRATION_TOKEN="a-long-random-text"`. When the variable is empty, this way is closed.

The registration token opens registration only. It cannot list or change agents, and it is **not** the worker token of FR-16.

## What still needs the master's operator

Task execution (FR-16) checks a separate token for every agent, kept in `FR16_WORKER_TOKENS` on the master. A newly registered agent has none. The worker says so in its log ("The master has no worker token for agent N yet") and, in `--execute` mode, stops with the usual message about `shared_token`. Add `"N": "token"` to `FR16_WORKER_TOKENS`, restart the master, and put the same token in the worker's `shared_token`. Registration again is harmless.

## API

`POST /api/agents/register/`

```json
{"name": "demir", "modelName": "qwen2.5-coder:7b", "contextWindow": 16384,
 "hardware": {"os": "Windows 11", "cpu": "AMD64", "cpuCount": 16, "ramGb": 15.8, "gpu": "NVIDIA GeForce RTX 4060", "vramGb": 8.0},
 "role": "BACKEND", "machine": "Demir laptop"}
```

- `201` with the agent when it was created, `200` when it was updated. The answer also has `created` and `tokenConfigured`.
- The name is matched without regard to upper and lower case; the master agent is never matched.
- On an update, fields that are not sent are kept.
- `400` for a missing name or model, a new name without `contextWindow`, or hardware with unknown fields or wrong types. `409 AGENT_LIMIT` when five specialists exist and the name is new. `409 AMBIGUOUS_NAME` when two specialists already share the name. `403` without one of the three ways in.
- `GET /api/agents/` and `GET /api/workspace/` now include `hardware` for every agent.

## Files

- `django_modules/agent_registration.py`: the endpoint and the hardware check.
- `django_modules/models.py`, migration `0017_agent_hardware`: `Agent.hardware` (JSON). **Run `python manage.py migrate` after pulling.**
- `django_settings/settings.py`: `WORKER_REGISTRATION_TOKEN`.
- `worker/worker.py`: `detect_hardware()`, `register_worker()`, the new config keys and `--register`. `worker/task_runner.py`: registers first in `--execute` mode.
- `django_modules/static/workspace/workspace.js`: the context-window field, the hardware line.

Hardware is read with the standard library only. Memory comes from `/proc/meminfo` (Linux), `sysctl` (macOS) or the Windows API; the graphics card from `nvidia-smi` when it is installed. Whatever cannot be read is left out.

## Tests

`django_modules/test_agent_registration.py` (22 tests): create, update, kept fields, required fields, the limit of five, the master is never touched, ambiguous names, the hardware check, access with and without the token (and that the token opens nothing else), editing a self-registered specialist on the site, the worker's hardware detection and config, and three runs of the real worker code against a live test server.

Run: `python -m pytest django_modules/test_agent_registration.py -q`
