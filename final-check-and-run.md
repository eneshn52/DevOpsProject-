# Final check and running the generated app

Added on 12 December 2026 after the first run with the SLMS specification, where files were missing
and nothing verified the project as a whole. Three buttons in the Task plans dialog (Integration section),
plus "Stop app".

## Check and fix — `POST /api/projects/{id}/plans/{plan}/check/` (`django_modules/final_check.py`)

One press is one round:

1. Tasks that failed for good are put back in the queue. The round ends there; press again when they finish.
2. Fixed checks, no model involved: files named in the requirements document (`backend/app.py`,
   `tests/test_api.py`, ...) that no task produced; Python files that do not compile; pages that call an address
   the backend has no route for; and names that do not match across files (see "Cross-file checks" below).
3. The generated tests are run on the master (when `GENERATED_RUN` is on).
4. The master model reads the requirements, the code files and the results of 2 and 3, and lists problems per file.
5. **The master repairs small problems itself** (see "Master repair" below). An accepted repair is stored as a
   completed task `Repair <path> (master)` with plan key `FIX<round>-M<n>`.
6. Every other file with a problem gets a task `Fix <path>`, every missing file a task `Create <path>` (plan keys
   `FIX<round>-<n>`). A fix task depends on the task that wrote the file, so the worker receives the current
   file and the integration takes its answer as the newer version. When the tasks complete, the plan is
   integrated again automatically. When the master repaired everything, that happens at once.

At most `FINAL_CHECK_MAX_ROUNDS` (3) rounds per plan. It refuses while tasks of the plan are waiting or
running (`409 PLAN_BUSY`). If no master model is configured or it cannot be reached, steps 2 and 3 still
produce tasks and the answer says the review was not available. No new table: the findings are returned to
the page and are kept as the fix tasks' acceptance criteria.

### Cross-file checks (`django_modules/cross_file_checks.py`)

Each task writes its own file, so every file can be fine on its own while the project does not work. These
checks compare the files with each other. They are plain code, so they give the same answer every time and can
be run again after a repair.

| Check | Finds | Reported on |
| --- | --- | --- |
| Imports | A Python file imports a project module that does not exist, or a name the module does not define (`from backend.app import create_app` when only `app` exists) | the importing file |
| Element ids | A script uses `getElementById` / `querySelector('#...')` with an id that no page loading the script has | the script |
| Page functions | A page calls a function from `onclick=` and the like that none of its scripts defines | the page |
| Shared script | A script loaded by several pages uses an element, at load time and without checking it exists, that one of those pages does not have. The script stops there with an error and nothing after that line works on that page | the script |
| JSON fields | A script or a test reads a field (`data.items`, `data['results']`) that the backend never sends | the script or test |

The "Shared script" check comes from a real run: on 12 December one `app.js` served both SLMS pages, called
`form.addEventListener` on the Search page, where there is no form, and so the Search page did nothing. Guarding
four lines (`if (form) ...`) made the page work.

The backend and the pages are taken as given; the file that reads from them is the one reported. The problem
text lists the names that do exist. The checks are rules of thumb: they report only what they can see with
certainty in simple, common code (direct ids, one level of fields, fields named in dictionaries, `jsonify(...)`
and `CREATE TABLE`) and stay silent otherwise.

### Master repair (`django_modules/master_repair.py`)

Before, every problem went back to a worker. For a wrong name that is slow, and a small model can return the
file with a new mistake. Now the master model, which is the strongest model and has seen the whole project,
rewrites the one file. Its answer is not trusted:

1. The master model receives the file, its problems, the files it must agree with (for a script: its pages and
   the backend; for a test: the backend) and the start of the requirements. It returns the complete file.
2. The repair is refused when the answer is empty, unchanged, much shorter than the file, not valid Python for a
   `.py` file, when a problem the fixed checks found is still there, or when the fixed checks find anything new
   in any file.
3. If the generated tests passed before the round, they are run again on the repaired files. If they fail now,
   every repair of the round is dropped.
4. An accepted repair becomes a completed task of the plan with one artifact by the master agent, committed to
   the project branch like a worker's result. It depends on every task that wrote the file, so the integration
   takes it as the newer version without a conflict.
5. A refused repair costs nothing: the problem goes to a worker as a fix task, with a line saying why the
   master's repair was refused.

| Setting (environment) | Default | Meaning |
| --- | --- | --- |
| `MASTER_REPAIR` | `checks` | `checks`: the master repairs what the fixed checks found. `all`: also what its own review found (those repairs can only be checked by "nothing new is broken" and the tests). `off`: every problem goes to a worker, as before |
| `MASTER_REPAIR_MAX` | `3` | Files the master repairs in one round. Each is one call to the master model, so "Check and fix" answers later |
| `MASTER_REPAIR_FILE_CHARS` | `12000` | A longer file goes to a worker |

The answer of "Check and fix" lists each repair: `Repaired by the master (FIX1-M1): frontend/app.js. <what it
changed>` or `Master repair not used for <path>: <reason>`.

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
