"""Run a plan's generated app and its tests on the master's computer, to try the result in a browser.

  GET  /api/projects/{id}/plans/{plan}/run/        is the app running, where, and the end of its log
  POST /api/projects/{id}/plans/{plan}/run/        write the plan's files to a folder and start the app
  POST /api/projects/{id}/plans/{plan}/run/stop/   stop it
  POST /api/projects/{id}/plans/{plan}/run/tests/  run the generated tests (python -m pytest tests)

The files are the plan's merged task outputs (the tree FR-20 integrates), written under
settings.GENERATED_RUN_DIR/<plan id>/. A Python entry point (backend/app.py, main.py, server.py,
run.py) is started through a small launcher that makes a Flask app listen on the chosen address
and port; a project with only frontend/index.html is served with Python's http.server.

This RUNS CODE WRITTEN BY A MODEL on the master, with the rights of the user who started the
server. It is meant for a development machine. settings.GENERATED_RUN turns it off; the child
process gets a small, fixed set of environment variables, so the server's secrets (worker tokens,
database password) are not passed to it. The app listens on settings.GENERATED_RUN_HOST
(127.0.0.1 unless changed).

Tests: django_modules/test_project_run.py
"""
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

from django.conf import settings

from .docs_generation import merged_contents
from .integration import PYTHON_ENTRY_POINTS
from .models import TaskPlan
from .workspace_api import APIError, endpoint, payload, project_record

PORTS = range(8100, 8200)
TEST_TIMEOUT = 120
LOG_TAIL = 4000
SAFE_ENV = ('PATH', 'HOME', 'USERPROFILE', 'SYSTEMROOT', 'SYSTEMDRIVE', 'TEMP', 'TMP', 'TMPDIR', 'LANG', 'LC_ALL',
            'VIRTUAL_ENV', 'APPDATA', 'LOCALAPPDATA', 'COMSPEC', 'PATHEXT', 'WINDIR')
MISSING_MODULE = re.compile(r"No module named '([A-Za-z0-9_]+)'")
RUNNING = {}  # plan id -> Popen, while this server process lives

# Started as "python launch.py": runs the entry file as a program, and makes Flask listen where we say.
LAUNCHER = '''import os, runpy, sys
host, port, entry = os.environ['RUN_HOST'], int(os.environ['RUN_PORT']), os.environ['RUN_ENTRY']
try:
    import flask
    original = flask.Flask.run
    def run(self, *args, **options):
        for name in ('host', 'port', 'debug', 'use_reloader'):
            options.pop(name, None)
        return original(self, host=host, port=port, debug=False, use_reloader=False, **options)
    flask.Flask.run = run
except ImportError:
    pass
sys.path.insert(0, os.path.dirname(os.path.abspath(entry)))
sys.path.insert(0, os.getcwd())
sys.argv = [entry]
runpy.run_path(entry, run_name='__main__')
'''


# --- Pure functions ----------------------------------------------------------

def start_command(contents, host, port):
    """(command list, description) to start the project, or (None, why not). 'LAUNCH' stands for the launcher."""
    entry = next((path for path in PYTHON_ENTRY_POINTS if path in contents), None)
    if entry:
        return ['LAUNCH', entry], f'python {entry}'
    if 'frontend/index.html' in contents:
        return ([sys.executable, '-m', 'http.server', str(port), '--bind', host, '--directory', 'frontend'],
                'python -m http.server (frontend only)')
    return None, 'No start file found: the project needs backend/app.py (or main.py, server.py, run.py) or frontend/index.html.'


def missing_module(output):
    """The name of a Python package the output says is not installed, or None."""
    found = MISSING_MODULE.search(output or '')
    return found.group(1) if found else None


def child_env(extra=None):
    """Environment for generated code: only harmless variables, never the server's own settings."""
    env = {name: os.environ[name] for name in SAFE_ENV if name in os.environ}
    env.update(PYTHONDONTWRITEBYTECODE='1', PYTHONUNBUFFERED='1', **(extra or {}))
    return env


# --- Files and processes -----------------------------------------------------

def enabled():
    if not settings.GENERATED_RUN or not settings.GENERATED_RUN_DIR:
        raise APIError('Running generated code is turned off on this server (GENERATED_RUN).', 409, 'RUN_DISABLED')


def plan_dir(plan):
    return Path(settings.GENERATED_RUN_DIR) / str(plan.pk)


def export(plan, name, contents=None):
    """Write the plan's merged files to <plan folder>/<name>/ (replacing it). Returns (folder, contents).

    contents: write these files instead of the merged ones (the final check tries a repair before it is stored).
    """
    contents = merged_contents(plan) if contents is None else contents
    if not contents:
        raise APIError('This plan has no generated files yet.', 409, 'NO_GENERATED_CODE')
    folder = plan_dir(plan) / name
    shutil.rmtree(folder, ignore_errors=True)
    for path, text in contents.items():
        target = (folder / path).resolve()
        if folder.resolve() not in target.parents:
            continue  # never write outside the folder, whatever a stored path says
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding='utf-8', newline='')
    return folder, contents


def free_port(host):
    for port in PORTS:
        with socket.socket() as probe:
            try:
                probe.bind((host, port))
                return port
            except OSError:
                continue
    raise APIError('No free port between 8100 and 8199.', 503, 'NO_FREE_PORT')


def answers(port):
    """True when something accepts connections on the port of this computer."""
    with socket.socket() as probe:
        probe.settimeout(0.5)
        return probe.connect_ex(('127.0.0.1', port)) == 0


def record(plan):
    try:
        return json.loads((plan_dir(plan) / 'run.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


def log_tail(plan):
    try:
        return (plan_dir(plan) / 'run.log').read_text(encoding='utf-8', errors='replace')[-LOG_TAIL:]
    except OSError:
        return ''


def stop(plan):
    """Stop the plan's app if it runs. Returns True when something was stopped."""
    process, saved = RUNNING.pop(str(plan.pk), None), record(plan)
    stopped = False
    if process is not None and process.poll() is None:
        try:
            if os.name == 'nt':
                subprocess.run(['taskkill', '/PID', str(process.pid), '/T', '/F'], capture_output=True)
            else:
                os.killpg(process.pid, signal.SIGTERM)
        except OSError:
            process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
        stopped = True
    elif saved and answers(saved.get('port', 0)):  # started by an earlier server process
        try:
            if os.name == 'nt':
                subprocess.run(['taskkill', '/PID', str(saved['pid']), '/T', '/F'], capture_output=True)
            else:
                os.killpg(saved['pid'], signal.SIGTERM)
            stopped = True
        except (OSError, KeyError):
            pass
    try:
        (plan_dir(plan) / 'run.json').unlink()
    except OSError:
        pass
    return stopped


def status(plan, request=None):
    saved = record(plan)
    if not saved:
        return {'running': False, 'url': None, 'command': None, 'log': log_tail(plan), 'message': 'The app is not running.'}
    process = RUNNING.get(str(plan.pk))
    alive = process.poll() is None if process is not None else answers(saved['port'])
    listening = alive and answers(saved['port'])
    host = saved['host']
    shown = '127.0.0.1' if host in ('127.0.0.1', 'localhost') or request is None else request.get_host().split(':')[0]
    log = log_tail(plan)
    module = missing_module(log) if not alive else None
    message = ('The app is running.' if listening else 'The app is starting…' if alive else
               f'The app stopped. Install the missing package on the master: pip install {module}' if module else
               'The app stopped. See the log.')
    return {'running': alive, 'ready': listening, 'url': f'http://{shown}:{saved["port"]}/' if alive else None,
            'command': saved['command'], 'log': log, 'message': message}


def start(plan, request=None):
    enabled()
    stop(plan)
    host = settings.GENERATED_RUN_HOST
    port = free_port(host)
    folder, contents = export(plan, 'app')
    command, description = start_command(contents, host, port)
    if command is None:
        raise APIError(description, 409, 'NO_START_COMMAND')
    extra = {}
    if command[0] == 'LAUNCH':
        launcher = plan_dir(plan) / 'launch.py'
        launcher.write_text(LAUNCHER, encoding='utf-8')
        extra = {'RUN_HOST': host, 'RUN_PORT': str(port), 'RUN_ENTRY': command[1]}
        command = [sys.executable, str(launcher)]
    options = ({'creationflags': subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == 'nt' else {'start_new_session': True})
    with open(plan_dir(plan) / 'run.log', 'w', encoding='utf-8') as log:
        process = subprocess.Popen(command, cwd=folder, env=child_env(extra), stdout=log, stderr=subprocess.STDOUT,
                                   stdin=subprocess.DEVNULL, **options)
    RUNNING[str(plan.pk)] = process
    (plan_dir(plan) / 'run.json').write_text(json.dumps({'pid': process.pid, 'port': port, 'host': host,
                                                         'command': description}), encoding='utf-8')
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline and process.poll() is None and not answers(port):
        time.sleep(0.2)
    return status(plan, request)


def run_tests(plan, contents=None):
    """Run the generated tests in a fresh copy of the files. Returns what happened, never raises for a failing test.

    contents: test these files instead of the plan's merged ones.
    """
    enabled()
    folder, contents = export(plan, 'tests-run' if contents is None else 'tests-try', contents)
    if not any(path.startswith('tests/') and path.endswith('.py') for path in contents):
        return {'ran': False, 'passed': False, 'output': '', 'missingModule': None, 'message': 'The project has no tests.'}
    command = [sys.executable, '-m', 'pytest', 'tests', '-q', '-x', '-p', 'no:cacheprovider']
    try:
        done = subprocess.run(command, cwd=folder, env=child_env(), capture_output=True, timeout=TEST_TIMEOUT,
                              stdin=subprocess.DEVNULL)
        output = (done.stdout + done.stderr).decode('utf-8', 'replace')[-LOG_TAIL:]
        passed = done.returncode == 0
    except subprocess.TimeoutExpired:
        output, passed = f'The tests did not finish within {TEST_TIMEOUT} seconds.', False
    module = None if passed else missing_module(output)
    message = ('All generated tests passed.' if passed else
               f'The tests need a package that is not installed on the master: pip install {module}' if module else
               'Some generated tests failed.')
    return {'ran': True, 'passed': passed, 'output': output, 'missingModule': module, 'message': message}


# --- Views -------------------------------------------------------------------

def plan_of(project_id, plan_id):
    return TaskPlan.objects.get(pk=plan_id, project=project_record(project_id))


@endpoint('GET', 'POST')
def plan_run(request, project_id, plan_id):
    plan = plan_of(project_id, plan_id)
    if request.method == 'GET':
        return status(plan, request)
    payload(request, set(), max_bytes=1024)
    return start(plan, request)


@endpoint('POST')
def plan_run_stop(request, project_id, plan_id):
    plan = plan_of(project_id, plan_id)
    payload(request, set(), max_bytes=1024)
    stop(plan)
    return status(plan, request)


@endpoint('POST')
def plan_run_tests(request, project_id, plan_id):
    plan = plan_of(project_id, plan_id)
    payload(request, set(), max_bytes=1024)
    return run_tests(plan)
