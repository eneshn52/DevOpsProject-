# Final check and running the generated app

Added on 12 December 2026 after the first run with the SLMS specification, where files were missing
and nothing verified the project as a whole. Three buttons in the Task plans dialog (Integration section),
plus "Stop app".

## Check and fix — `POST /api/projects/{id}/plans/{plan}/check/` (`django_modules/final_check.py`)

One press is one round:

1. Tasks that failed for good are put back in the queue. The round ends there; press again when they finish.
2. Fixed checks: files named in the requirements document (`backend/app.py`, `tests/test_api.py`, ...) that no
   task produced; Python files that do not compile; pages that call an address the backend has no route for.
3. The generated tests are run on the master (when `GENERATED_RUN` is on).
4. The master model reads the requirements, the code files and the results of 2 and 3, and lists problems per file.
5. Every file with a problem gets a task `Fix <path>`, every missing file a task `Create <path>` (plan keys
   `FIX<round>-<n>`). A fix task depends on the task that wrote the file, so the worker receives the current
   file and the integration takes its answer as the newer version. When the tasks complete, the plan is
   integrated again automatically.

At most `FINAL_CHECK_MAX_ROUNDS` (3) rounds per plan. It refuses while tasks of the plan are waiting or
running (`409 PLAN_BUSY`). If no master model is configured or it cannot be reached, steps 2 and 3 still
produce tasks and the answer says the review was not available. No new table: the findings are returned to
the page and are kept as the fix tasks' acceptance criteria.

Not covered: it does not open the pages in a browser, so it cannot see a wrong layout or a button that
does nothing; the model's review is only as good as the master model; a conflict between two independent
tasks (FR-20 with FR-24) is still not resolved by it.

## Run app, Stop app, Run tests — `.../run/`, `.../run/stop/`, `.../run/tests/` (`django_modules/project_run.py`)

The plan's merged files are written to `GENERATED_RUN_DIR/<plan id>/` (default `../generated-runs`).
`backend/app.py` (or `main.py`, `server.py`, `run.py`) is started as a program through a small launcher that
makes a Flask app listen on a free port between 8100 and 8199 instead of 5000; a project with only
`frontend/index.html` is served with `python -m http.server`. The page shows the address and the end of the
log. "Run tests" runs `python -m pytest tests` in a fresh copy and shows the output.

**This runs code written by a model on the master, with the rights of the user who started the server.** Use it
on a development machine only. `GENERATED_RUN=false` turns it off. The child process receives a small fixed
set of environment variables, so worker tokens and database settings are not passed to it. The app listens on
`GENERATED_RUN_HOST` (127.0.0.1 by default; `0.0.0.0` lets other computers open it). Packages the generated
app needs (for example Flask) must be installed in the master's Python environment; the page says which one
is missing.

Tests: `django_modules/test_final_check.py` (12), `django_modules/test_project_run.py` (9).
