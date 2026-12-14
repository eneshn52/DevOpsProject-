"""FR-16 worker: python worker/worker.py --execute --config worker/config.json.

Uses the original heartbeat and task distributor through the FR-16 token
adapter. Does not execute generated code, run benchmarks or perform Git actions.
"""
import argparse
import hashlib
import http.client
import socket
import hmac
import json
import logging
import os
from pathlib import Path
import queue
import threading
import time
import urllib.error
import urllib.request

if __package__:
    from .measurement import begin_call, record_usage, measurement
else:
    from measurement import begin_call, record_usage, measurement

try:
    from .worker import Workspace, WorkerError, ollama_problem, http_reason, register_worker
except ImportError:
    from worker import Workspace, WorkerError, ollama_problem, http_reason, register_worker

logger = logging.getLogger('worker.execute')


class Cancel:
    """FR-30: lets the main loop stop a running model call when the master cancels the task.

    The generate thread registers the HTTP connection it opens to Ollama; cancel() shuts that
    socket, so the blocked read fails at once and Ollama stops generating for a closed client.
    """

    def __init__(self):
        self.event, self.connection, self.lock = threading.Event(), None, threading.Lock()

    def attach(self, connection):
        with self.lock:
            self.connection = connection
            if self.event.is_set():
                self.close()

    def close(self):
        sock = getattr(self.connection, 'sock', None)
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                socket.close(sock.detach())
            except OSError:
                pass

    def cancel(self):
        with self.lock:
            self.event.set()
            self.close()

    def is_set(self):
        return self.event.is_set()

    def opener(self):
        """A urllib opener whose connections are registered with this token."""
        token = self

        class Handler(urllib.request.HTTPHandler):
            def http_open(self, req):
                def connect(host, **kwargs):
                    connection = http.client.HTTPConnection(host, **kwargs)
                    token.attach(connection)
                    return connection
                return self.do_open(connect, req)

        class SecureHandler(urllib.request.HTTPSHandler):
            def https_open(self, req):
                def connect(host, **kwargs):
                    connection = http.client.HTTPSConnection(host, **kwargs)
                    token.attach(connection)
                    return connection
                return self.do_open(connect, req, context=self._context)

        return urllib.request.build_opener(Handler, SecureHandler)


def generate(job, config, cancel=None):
    started = time.monotonic()
    calls = []
    result = {'attempt': job['attempt'], 'lease': job['lease'], 'status': 'FAILED',
              'output': '', 'error': '', 'duration_s': 0, 'generation_duration_s': 0,
              'prompt_tokens': 0, 'output_tokens': 0}
    try:
        unsigned = {key: value for key, value in job.items() if key != 'signature'}
        signature = hmac.new(config['shared_token'].encode(), json.dumps(unsigned, sort_keys=True, separators=(',', ':')).encode(), hashlib.sha256).hexdigest()
        if not config['shared_token'] or not hmac.compare_digest(signature, str(job.get('signature', ''))):
            raise ValueError('Master task signature is invalid.')
        # Same rule as the master: prompt (three bytes per token), answer and a margin must fit the window.
        options = job.get('options') or {}
        window = options.get('num_ctx') or job['context_window']
        if -(-len(job['prompt'].encode()) // 3) + options.get('num_predict', 0) + 256 > window:
            raise ValueError('Input exceeds conservative context budget.')
        headers = {'Content-Type': 'application/json'}
        if config['ollama_key']:
            headers['Authorization'] = 'Bearer ' + config['ollama_key']
        with urllib.request.urlopen(urllib.request.Request(config['ollama_url'].rstrip('/') + '/api/tags', headers=headers), timeout=min(10, job['timeout_s'])) as tags_response:
            tags = json.load(tags_response).get('models', [])
        name = job['model'] if ':' in job['model'] else job['model'] + ':latest'
        info = next((item for item in tags if item.get('name') == name), {})
        if not info.get('digest'):
            raise ValueError('Cannot record the installed model version digest.')
        result['model_metadata'] = {'name': name, 'digest': info['digest'], 'details': info.get('details', {}), 'modified_at': info.get('modified_at', '')}
        body = dict(model=job['model'], prompt=job['prompt'], options=job['options'], stream=False)
        if job.get('format'):  # FR-18: master asks for the JSON result shape
            body['format'] = job['format']
        remaining = job['timeout_s'] - (time.monotonic() - started)
        if remaining <= 0:
            raise TimeoutError('Task timeout during model metadata lookup.')
        request = urllib.request.Request(config['ollama_url'].rstrip('/') + '/api/generate',
                                         data=json.dumps(body).encode(), headers=headers, method='POST')
        if cancel is not None and cancel.is_set():
            raise ConnectionAbortedError('Cancelled by the master before the model call.')
        open_url = cancel.opener().open if cancel is not None else urllib.request.urlopen
        call = begin_call(calls, 'generation')
        with open_url(request, timeout=remaining) as response:
            raw = response.read(2000001)
        if len(raw) > 2000000:
            raise ValueError('Model response exceeds 2 MB.')
        answer = json.loads(raw)
        record_usage(call, answer)
        if not isinstance(answer, dict) or answer.get('done') is not True:
            raise ValueError('Incomplete model response.')
        output = answer.get('response')
        if not isinstance(output, str) or not output.strip() or len(output) > 100000:
            raise ValueError('Model returned no final answer or output was too large.')
        eval_duration = answer.get('eval_duration', 0)
        generation_duration_s = (eval_duration / 1_000_000_000
                                 if type(eval_duration) is int and eval_duration > 0 else 0)
        for name in ('prompt_eval_count', 'eval_count'):
            if type(answer.get(name, 0)) is not int or not 0 <= answer.get(name, 0) <= 10000000:
                raise ValueError('Invalid model token metadata.')
        result.update(status='COMPLETED', output=output, prompt_tokens=answer.get('prompt_eval_count', 0),
                      output_tokens=answer.get('eval_count', 0), generation_duration_s=generation_duration_s)
        if 'testTask' in job:
            if not config.get('run_tests'):
                raise ValueError('This task requires --execute --run-tests.')
            if __package__:
                from .code_tests import test_code, review_code
            else:
                from code_tests import test_code, review_code
            source = output
            if job.get('format'):
                files = json.loads(output)['files']
                if len(files) != 1 or not files[0]['path'].endswith('.py'):
                    raise ValueError('Tested project tasks require one Python file.')
                source = files[0]['content']
            if not isinstance(source, str) or len(source.encode()) > 32768:
                raise ValueError('Tested source must be text of at most 32 KiB.')
            report = dict(test_code(source, job['testTask']['testCases']), source=source, attempt=job['attempt'])
            report['review'] = review_code(config, job['model'], job['testTask'], report, calls)
            result['testReport'] = report
            if report['status'] != 'passed' or report['review']['status'] != 'approved':
                result.update(status='FAILED', error='Automated tests or review did not approve the output.')
    except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError, ImportError,
            http.client.HTTPException) as error:
        result['status'] = 'FAILED'
        result['error'] = f'{type(error).__name__}: {error}'[:1000]
        if cancel is not None and cancel.is_set():
            result['error'] = 'Cancelled by the master (FR-30).'
    result['duration_s'] = time.monotonic() - started
    if result['duration_s'] > job['timeout_s']:
        result.update(status='FAILED', output='', error='Task execution timeout exceeded.')
    result['measurement'] = measurement(calls, result['duration_s'])
    return result


def save_pending(path, task_id, result):
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps({'task_id': task_id, 'result': result}), encoding='utf-8')
    os.replace(temporary, path)


def deliver(workspace, agent_id, path):
    pending = json.loads(path.read_text(encoding='utf-8'))
    try:
        response = workspace.request('POST', f'/api/agents/{agent_id}/tasks/{pending["task_id"]}/result/', pending['result'])
    except urllib.error.HTTPError as error:
        if error.code == 409:
            rejected = path.with_name(path.name + '.' + pending['result']['lease'] + '.rejected')
            os.replace(path, rejected)
        raise
    path.unlink()
    logger.info('Task %s result saved: %s', pending['task_id'], response['data']['status'])
    return response['data']['status']


def run(config, outbox, once=False, sign_off=False):
    workspace = Workspace(config['server_url'], float(config['timeout']))
    if config.get('register'):  # FR-4: tell the master who we are; from here on the model is the one stored there
        if config.get('username'):
            workspace.login(config['username'], config['password'])
        registered = register_worker(workspace, config)
        config = dict(config, agent_id=int(registered['id']), model='')
    workspace.worker_token = config['shared_token']
    if not config['agent_id'] or not isinstance(config['shared_token'], str) or not config['shared_token'] or config['shared_token'] == 'REPLACE_WITH_RANDOM_SHARED_TOKEN':
        raise WorkerError('FR-16 requires agent_id and shared_token (or FR16_WORKER_TOKEN).')
    if config['model']:
        raise WorkerError('Execution uses the agent model configured on the master; leave model empty.')
    agent = workspace.request('GET', f'/api/agents/{config["agent_id"]}/execution-profile/')['data']
    agent_id = agent['id']
    logger.info('FR-16 worker %s -> %s', agent_id, config['server_url'])
    completed = queue.Queue()  # (lease, result); results of cancelled jobs are dropped
    active = cancel = None
    try:
        while True:
            try:
                while not completed.empty():
                    lease, outcome = completed.get()
                    if active and lease == active['lease']:
                        save_pending(outbox, active['task_id'], outcome)
                        active = cancel = None
                    else:
                        logger.info('Dropped the result of a cancelled task.')
                if outbox.exists():
                    final_status = deliver(workspace, agent_id, outbox)
                    if once:
                        return 0 if final_status == 'COMPLETED' else 1
                if active:
                    beat = workspace.request('POST', f'/api/agents/{agent_id}/heartbeat/',
                        {'alive': True, 'status': 'BUSY', 'currentTaskId': active['task_id']}).get('data') or {}
                    if beat.get('cancelTaskId') == active['task_id']:  # FR-30 hard cancel
                        cancel.cancel()
                        logger.info('Task %s was cancelled by the master; stopped the model call.', active['task_id'])
                        active = cancel = None
                        if once:
                            return 1
                else:
                    problem = ollama_problem(config['ollama_url'], agent.get('modelName', ''),
                                             config['ollama_key'], float(config['timeout']))
                    if problem:
                        logger.warning('%s; no task claimed.', problem)
                        if once:
                            return 1
                    else:
                        workspace.heartbeat(agent_id)
                        query = '?runner=combined' if config.get('run_tests') else ''
                        task = workspace.request('GET', f'/api/agents/{agent_id}/next-task/{query}').get('data')
                        if task:
                            active = workspace.request('POST', f'/api/agents/{agent_id}/tasks/{task["id"]}/start/', {})['data']
                            cancel = Cancel()
                            thread = threading.Thread(
                                target=lambda job=active, token=cancel: completed.put((job['lease'], generate(job, config, token))),
                                daemon=True)
                            thread.start()
                            logger.info('Executing task %s with %s', active['task_id'], active['model'])
                        else:
                            logger.info('No task available.')
                            if once:
                                return 0
            except urllib.error.HTTPError as error:
                logger.warning('Master rejected request: %s', http_reason(error))
                if once:
                    return 1
            except (OSError, ValueError) as error:
                logger.warning('Communication failed; pending result retained: %s', error)
                if once:
                    return 1
            time.sleep(float(config['interval']))
    except KeyboardInterrupt:
        if sign_off:
            try:
                workspace.heartbeat(agent_id, alive=False)
            except OSError:
                logger.warning('Sign-off could not be sent; heartbeat expiry still applies.')
        logger.info('Worker stopped. An unfinished lease will expire; restart to replay a pending result.')
        return 0

