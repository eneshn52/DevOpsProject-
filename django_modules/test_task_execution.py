"""FR-16 additions: leases, result storage and a real HTTP worker/model round trip."""
import os
from unittest import skipUnless
import io
import json
import os
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from unittest import skipUnless

from django.contrib.auth import get_user_model
from django.test import Client, LiveServerTestCase, SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from .task_execution import sign_job
from django_modules.models import AIModel, Agent, Metric, Project, Task, TaskDependency, TaskPlan
from .task_metrics import task_metrics
from .models import DocsRun, WorkerTaskResult
from worker import task_runner as execute
from worker import worker as original_worker
from worker.worker import DEFAULTS, Workspace


@override_settings(WORKSPACE_ALLOW_LOCAL_ACCESS=True)
class ExecutionApiTests(TestCase):
    def setUp(self):
        model = AIModel.objects.create(ollama_name='test:version1', max_context=8192)
        self.agent = Agent.objects.create(name='worker', ai_model=model, context_window=8192,
                                         last_heartbeat=timezone.now())
        self.task = Task.objects.create(title='Add', instructions='Write add(a,b).',
                                       assigned_agent=self.agent, status='ASSIGNED')
        tokens = override_settings(FR16_WORKER_TOKENS={str(self.agent.pk): 'test-fr16'})
        tokens.enable()
        self.addCleanup(tokens.disable)
        self.client = Client(enforce_csrf_checks=True, HTTP_AUTHORIZATION='Bearer test-fr16')

    def post(self, suffix, data, agent=None):
        return self.client.post(f'/api/agents/{agent or self.agent.pk}/tasks/{self.task.pk}/{suffix}/',
                                json.dumps(data), content_type='application/json')

    def start(self):
        response = self.post('start', {})
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()['data']

    def result(self, job=None, **changes):
        job = job or self.start()
        value = {key: job[key] for key in ('lease', 'attempt')}
        value.update(status='COMPLETED', output='def add(a,b):\n return a+b', error='',
                     duration_s=2, prompt_tokens=20, output_tokens=12, model_metadata={'digest': 'fixture-model-version'})
        value.update(changes)
        return value

    @override_settings(TASK_MAX_ATTEMPTS=1)
    def test_confirmed_failure_before_generation(self):
        body = self.result(status='FAILED', output='', error='Model unavailable', prompt_tokens=0, output_tokens=0,
                           measurement=dict(version=1, duration_s=2, calls=[]))
        self.assertEqual(self.post('result', body).status_code, 200)
        summary = task_metrics(self.task.pk)
        self.assertEqual((summary['prompt_tokens'], summary['completion_tokens'], summary['total_tokens']), (0, 0, 0))
        self.assertIs(summary['passed'], False)

    def test_generation_time_requires_call_even_when_counts_are_unknown(self):
        measurement = dict(version=1, duration_s=2, calls=[])
        body = self.result(status='FAILED', output='', error='Timed out', prompt_tokens=0, output_tokens=0,
                           generation_duration_s=1.25, measurement=measurement)
        self.assertEqual(self.post('result', body).status_code, 400)
        self.assertEqual(WorkerTaskResult.objects.get().status, 'RUNNING')
        measurement['calls'].append(dict(kind='generation', prompt_tokens=None, completion_tokens=None))
        self.assertEqual(self.post('result', body).status_code, 200)
        self.assertIsNone(task_metrics(self.task.pk)['total_tokens'])

    def test_replay_preserves_nested_json_types(self):
        body = self.result(model_metadata={'digest': 'local', 'values': [1]})
        self.assertEqual(self.post('result', body).status_code, 200)
        body['model_metadata'] = {'values': [1], 'digest': 'local'}
        self.assertEqual(self.post('result', body).status_code, 200)
        body['model_metadata']['values'] = [True]
        self.assertEqual(self.post('result', body).status_code, 409)
        self.assertEqual(Metric.objects.count(), 1)

    def test_contradictory_measurements_do_not_finalize(self):
        body = self.result()
        generation = dict(kind='generation', prompt_tokens=20, completion_tokens=12)
        for calls, report in [([], None), ([dict(generation, completion_tokens=11)], None),
                              ([dict(generation, prompt_tokens=None)], None),
                              ([generation], {'review': {'status': 'approved'}})]:
            data = dict(body, measurement=dict(version=1, duration_s=2, calls=calls), testReport=report)
            self.assertEqual(self.post('result', data).status_code, 400)
        self.assertFalse(Metric.objects.exists())
        self.assertEqual(WorkerTaskResult.objects.get().status, 'RUNNING')

    def test_legacy_counts_survive_task_edits(self):
        body = self.result()
        self.assertEqual(self.post('result', body).status_code, 200)
        before = task_metrics(self.task.pk)
        self.assertEqual(before['total_tokens'], 32)
        Task.objects.filter(pk=self.task.pk).update(test_cases=[{}])
        self.assertEqual(task_metrics(self.task.pk), before)

    def test_measurement_validation_replay_and_worker_duration(self):
        body = self.result(duration_s=.0026, prompt_tokens=0, output_tokens=0)
        call = dict(kind='generation', prompt_tokens=0, completion_tokens=None)
        observed = dict(version=1, duration_s=.0026, calls=[call])
        for invalid in (None, dict(observed, version=True), dict(observed, duration_s=1),
                        dict(observed, calls=[dict(call, prompt_tokens=-1)])):
            self.assertEqual(self.post('result', dict(body, measurement=invalid)).status_code, 400)
        body['measurement'] = observed
        WorkerTaskResult.objects.update(started_at=timezone.now() - timedelta(seconds=90))
        for _ in range(2):
            self.assertEqual(self.post('result', body).status_code, 200)
        self.assertEqual(self.post('result', dict(body, measurement=dict(observed, calls=[dict(call, completion_tokens=0)]))).status_code, 409)
        self.assertEqual(task_metrics(self.task.pk), dict(task_id=self.task.pk, agent_id=self.agent.pk,
                         duration_ms=3, prompt_tokens=0, completion_tokens=None, total_tokens=None,
                         retries=0, passed=True))

    def test_start_snapshots_and_replays_same_lease(self):
        first, second = self.start(), self.start()
        self.assertEqual(first['lease'], second['lease'])
        self.assertEqual(WorkerTaskResult.objects.count(), 1)
        self.task.refresh_from_db()
        self.agent.refresh_from_db()
        self.assertEqual(self.task.status, 'IN_PROGRESS')
        self.assertEqual(self.agent.current_task_id, self.task.pk)
        self.assertEqual(first['model'], 'test:version1')

    def test_success_is_saved_once(self):
        result = self.result()
        self.assertEqual(self.post('result', result).status_code, 200)
        self.assertEqual(self.post('result', result).status_code, 200)
        self.assertEqual(Metric.objects.count(), 1)
        self.task.refresh_from_db()
        self.agent.refresh_from_db()
        self.assertEqual(self.task.status, 'COMPLETED')
        self.assertEqual(self.agent.status, 'IDLE')
        self.assertIsNone(self.agent.current_task_id)
        self.assertEqual(WorkerTaskResult.objects.get().output, result['output'])
        self.assertEqual(self.post('result', dict(result, output='different')).status_code, 409)

    @override_settings(TASK_MAX_ATTEMPTS=1)  # FR-23: no retries here, so one failure is final
    def test_failure_is_recorded(self):
        result = self.result(status='FAILED', output='', error='Model unavailable')
        self.assertEqual(self.post('result', result).status_code, 200)
        self.assertFalse(Metric.objects.get().success)
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, 'FAILED')

    def test_other_worker_and_stale_attempt_cannot_submit(self):
        job = self.start()
        other = Agent.objects.create(name='other')
        self.assertEqual(self.post('start', {}, agent=other.pk).status_code, 403)
        self.assertEqual(self.post('result', self.result(job, attempt=2)).status_code, 409)
        self.assertEqual(self.post('result', self.result(job, lease='wrong')).status_code, 409)

    def test_deadline_is_enforced_and_persisted(self):
        result = self.result()
        WorkerTaskResult.objects.update(deadline=timezone.now() - timedelta(seconds=1))
        response = self.post('result', result)
        self.assertEqual(response.json()['data']['status'], 'FAILED')
        self.assertEqual(WorkerTaskResult.objects.get().error, 'Execution deadline exceeded.')
        self.assertFalse(Metric.objects.get().success)

    def test_stale_expiration_does_not_change_new_assignment(self):
        self.start()
        other = Agent.objects.create(name='replacement')
        self.task.refresh_from_db()
        self.task.assigned_agent = other
        self.task.save()
        WorkerTaskResult.objects.update(deadline=timezone.now() - timedelta(seconds=1))
        from .task_execution import expire_executions
        expire_executions(self.agent)
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, 'IN_PROGRESS')
        self.assertEqual(self.task.assigned_agent_id, other.pk)

    def test_one_worker_cannot_start_two_tasks(self):
        self.start()
        other = Task.objects.create(title='Second', assigned_agent=self.agent, status='ASSIGNED')
        response = self.client.post(f'/api/agents/{self.agent.pk}/tasks/{other.pk}/start/', '{}', content_type='application/json')
        self.assertEqual(response.status_code, 409)
        self.assertEqual(WorkerTaskResult.objects.count(), 1)

    def test_input_validation_and_dependency_gate(self):
        self.assertEqual(self.post('result', self.result(duration_s=float('nan'))).status_code, 400)
        self.assertEqual(self.post('result', self.result(output_tokens=True)).status_code, 400)
        dependency = Task.objects.create(title='prerequisite')
        TaskDependency.objects.create(task=self.task, depends_on=dependency)
        self.assertEqual(self.post('start', {}).status_code, 409)

    @override_settings(WORKSPACE_ALLOW_LOCAL_ACCESS=False)
    def test_shared_token_works_without_staff_and_is_required(self):
        anonymous = Client()
        path = f'/api/agents/{self.agent.pk}/tasks/{self.task.pk}/start/'
        self.assertEqual(anonymous.post(path, '{}', content_type='application/json').status_code, 403)
        staff = get_user_model().objects.create_user('worker-admin', is_staff=True)
        anonymous.force_login(staff)
        self.assertEqual(anonymous.post(path, '{}', content_type='application/json').status_code, 403)
        self.assertEqual(self.post('start', {}).status_code, 200)

    def test_context_guard_does_not_reserve_task(self):
        self.task.instructions = 'x' * 30000
        self.task.save()
        self.assertEqual(self.post('start', {}).status_code, 409)
        self.assertFalse(WorkerTaskResult.objects.exists())

    def test_worker_prompt_contains_only_task_context_and_direct_prerequisite_outputs(self):
        project = Project.objects.create(name='Scoped project', requirements_text='Project-wide private requirements')
        plan = TaskPlan.objects.create(project=project, request_text='Unrelated project request',
                                       project_context={'requirements': 'Project-wide private context'},
                                       model_name='planner', agent_name='master')
        self.task.project = project
        self.task.plan = plan
        self.task.worker_context = 'Use the shared API contract for this task.'
        self.task.save()
        prerequisite = Task.objects.create(project=project, plan=plan, plan_key='contract',
                                           title='API contract', status='COMPLETED')
        unrelated = Task.objects.create(project=project, plan=plan, plan_key='unrelated',
                                        title='Unrelated secret task', status='COMPLETED')
        TaskDependency.objects.create(task=self.task, depends_on=prerequisite)
        WorkerTaskResult.objects.create(task=prerequisite, agent=self.agent, attempt=1, status='COMPLETED',
                                        model_name='test', prompt='prior prompt', context_window=8192,
                                        output='GET /items returns a JSON list.', deadline=timezone.now())
        WorkerTaskResult.objects.create(task=unrelated, agent=self.agent, attempt=1, status='COMPLETED',
                                        model_name='test', prompt='unrelated prompt', context_window=8192,
                                        output='Unrelated confidential output.', deadline=timezone.now())

        prompt = self.start()['prompt']

        self.assertIn('Use the shared API contract for this task.', prompt)
        self.assertIn('[API contract]\nGET /items returns a JSON list.', prompt)
        # The project's requirements document is part of every plan task's prompt (see the tests below);
        # the planner's own context, other tasks and unrelated outputs are not.
        self.assertIn('Project-wide private requirements', prompt)
        self.assertNotIn('Project-wide private context', prompt)
        self.assertNotIn('Unrelated project request', prompt)
        self.assertNotIn('Unrelated secret task', prompt)
        self.assertNotIn('Unrelated confidential output.', prompt)

    # --- the requirements document reaches the worker ---

    def plan_task(self, requirements, **fields):
        """Turn self.task into a task of a saved plan in a project with this requirements document."""
        project = Project.objects.create(name='Library', requirements_text=requirements)
        plan = TaskPlan.objects.create(project=project, request_text='Build it', model_name='planner', agent_name='master')
        Task.objects.filter(pk=self.task.pk).update(project=project, plan=plan, **fields)
        self.task.refresh_from_db()
        return project

    def test_plan_task_receives_the_whole_requirements_document_when_it_fits(self):
        document = '1. Scope\nExactly two pages.\n\n5. API\nPOST /api/books returns 201.'
        self.plan_task(document)
        prompt = self.start()['prompt']
        self.assertIn('Project requirements document', prompt)
        self.assertIn(document + '\n(end of the requirements document)', prompt)
        self.assertNotIn('shortened to fit', prompt)
        # The answer format stays last, after the document.
        self.assertLess(prompt.index('POST /api/books returns 201.'), prompt.index('Answer with JSON only'))

    def test_long_requirements_document_is_cut_to_the_room_the_agent_has(self):
        document = '\n\n'.join(f'# Chapter {n}\n' + f'chapter{n} rule. ' * 400 for n in range(1, 9))  # about 50,000 bytes
        self.plan_task(document)
        job = self.start()
        prompt = job['prompt']
        self.assertIn('(shortened to fit: the start of every section)', prompt)
        for n in range(1, 9):
            self.assertIn(f'# Chapter {n}', prompt)
        self.assertNotIn(document, prompt)
        # Half of the 8,192-token window at most, and the whole prompt still fits with the answer.
        part = prompt[prompt.index('Project requirements document'):prompt.index('(end of the requirements document)')]
        self.assertLessEqual(len(part.encode()), 8192 // 2 * 3)
        self.assertLessEqual(-(-len(prompt.encode()) // 3) + job['options']['num_predict'] + 256, 8192)

    def test_requirements_document_never_blocks_a_task_that_fits_without_it(self):
        self.plan_task('The library has two pages. ' * 300, instructions='x' * 18000)  # leaves room for under 600 bytes
        prompt = self.start()['prompt']
        self.assertNotIn('Project requirements document', prompt)

    @override_settings(TASK_REQUIREMENTS='none')
    def test_requirements_document_can_be_turned_off(self):
        self.plan_task('Exactly two pages.')
        self.assertNotIn('Exactly two pages.', self.start()['prompt'])

    @override_settings(TASK_REQUIREMENTS='contract')
    def test_contract_mode_gives_the_document_to_requirements_tasks_only(self):
        self.plan_task('Exactly two pages.', type='BACKEND')
        self.assertNotIn('Exactly two pages.', self.start()['prompt'])
        WorkerTaskResult.objects.all().delete()
        Task.objects.filter(pk=self.task.pk).update(type='REQUIREMENTS', status='ASSIGNED')
        self.assertIn('Exactly two pages.', self.start()['prompt'])

    def test_documentation_runs_and_tasks_outside_a_plan_do_not_get_the_document(self):
        project = self.plan_task('Exactly two pages.')
        Task.objects.filter(pk=self.task.pk).update(docs_run=DocsRun.objects.create(project=project, kind='FULL'))
        self.assertNotIn('Exactly two pages.', self.start()['prompt'])
        WorkerTaskResult.objects.all().delete()
        Task.objects.filter(pk=self.task.pk).update(docs_run=None, plan=None, status='ASSIGNED')
        self.assertNotIn('Exactly two pages.', self.start()['prompt'])

    def test_project_tasks_get_the_schedulers_default_answer_length(self):
        Agent.objects.filter(pk=self.agent.pk).update(context_window=16384)
        self.assertEqual(self.start()['options']['num_predict'], 1024)   # a task outside a project, as before
        WorkerTaskResult.objects.all().delete()
        Task.objects.filter(pk=self.task.pk).update(status='ASSIGNED')
        self.plan_task('')
        self.assertEqual(self.start()['options']['num_predict'], 2048)   # writes files: scheduler.DEFAULT_MAX_TOKENS

    def test_oversized_task_specific_context_does_not_reserve_execution(self):
        self.task.worker_context = 'x' * 30000
        self.task.save()
        self.assertEqual(self.post('start', {}).status_code, 409)
        self.assertFalse(WorkerTaskResult.objects.exists())

    def test_context_guard_counts_tokens_not_bytes(self):
        """A 10,000-byte prompt is about 3,400 tokens: with the answer it fits an 8,192-token window."""
        self.task.instructions = 'x' * 10000
        self.task.max_tokens = 3000
        self.task.save()
        job = self.start()
        self.assertEqual(job['options']['num_ctx'], 8192)
        self.assertEqual(job['options']['num_predict'], 8192 // 5)  # the answer is capped at a fifth of the window
        # A worker that still has the old byte rule must accept the job too.
        self.assertLessEqual(len(job['prompt'].encode()) + 256, int(job['context_window'] * .8))
        self.assertEqual(WorkerTaskResult.objects.get().context_window, 8192)

    def test_context_guard_leaves_room_for_the_answer(self):
        """8,192 tokens hold 1,638 for the answer and 256 spare: the prompt may use 6,298 tokens (18,894 bytes)."""
        self.task.max_tokens = 3000
        self.task.title, self.task.expected_output, self.task.worker_context, self.task.acceptance_criteria = 'T', '', '', []
        fixed = len('Task: T\nInstructions:\n\nExpected output:\n'.encode())
        self.task.instructions = 'x' * (18894 - fixed)
        self.task.save()
        self.assertEqual(self.post('start', {}).status_code, 200)
        WorkerTaskResult.objects.all().delete()
        Task.objects.filter(pk=self.task.pk).update(status='ASSIGNED', instructions='x' * (18894 - fixed + 1))
        self.assertEqual(self.post('start', {}).status_code, 409)


@override_settings(FR16_WORKER_TOKENS={'1': 'test-fr16'})
class ExecutionClientTests(SimpleTestCase):
    def test_model_response_and_network_failure(self):
        job = dict(attempt=1, lease='lease', prompt='Write add(a,b)', context_window=4096,
                   model='test', options={}, timeout_s=10)
        job = sign_job(job, 1)
        config = dict(DEFAULTS, shared_token='test-fr16')
        response = json.dumps({'done': True, 'response': 'answer', 'prompt_eval_count': 8, 'eval_count': 3}).encode()
        tags = json.dumps({'models': [{'name': 'test:latest', 'digest': 'fixture-model-version'}]}).encode()
        with patch.object(execute.urllib.request, 'urlopen', side_effect=[io.BytesIO(tags), io.BytesIO(response)]):
            result = execute.generate(job, config)
        self.assertEqual(result['status'], 'COMPLETED')
        self.assertEqual(result['output_tokens'], 3)
        malformed = json.dumps({'done': True, 'response': '', 'prompt_eval_count': 0, 'eval_count': 7}).encode()
        with patch.object(execute.urllib.request, 'urlopen', side_effect=[io.BytesIO(tags), io.BytesIO(malformed)]):
            failed = execute.generate(job, config)
        self.assertEqual(failed['status'], 'FAILED')
        self.assertEqual(failed['measurement']['calls'], [dict(kind='generation', prompt_tokens=0, completion_tokens=7)])
        with patch.object(execute.urllib.request, 'urlopen', side_effect=TimeoutError('timeout')):
            self.assertEqual(execute.generate(job, config)['status'], 'FAILED')

    def test_tampered_task_never_reaches_ollama(self):
        job = dict(attempt=1, lease='lease', prompt='fake master job', context_window=4096,
                   model='test', options={}, timeout_s=10, signature='wrong')
        with patch.object(execute.urllib.request, 'urlopen') as model:
            result = execute.generate(job, dict(DEFAULTS, shared_token='test-fr16'))
        self.assertEqual(result['status'], 'FAILED')
        self.assertIn('signature', result['error'])
        model.assert_not_called()
        self.assertEqual(result['measurement']['calls'], [])

    def test_outbox_survives_failed_delivery(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'pending.json'
            execute.save_pending(path, '1', {'status': 'COMPLETED'})
            workspace = Mock()
            workspace.request.side_effect = OSError('connection lost')
            with self.assertRaises(OSError):
                execute.deliver(workspace, '1', path)
            self.assertTrue(path.exists())
            workspace.request.side_effect = None
            workspace.request.return_value = {'data': {'status': 'COMPLETED'}}
            execute.deliver(workspace, '1', path)
            self.assertFalse(path.exists())


@override_settings(WORKSPACE_ALLOW_LOCAL_ACCESS=True)
class WorkerExecutionLiveTests(LiveServerTestCase):
    host = '127.0.0.1'

    @skipUnless(os.getenv('FR21_MODEL'), 'Set FR21_MODEL for a real combined execution.')
    @override_settings(GENERATED_REPO_DIR='')
    def test_local_model_combined_project(self):
        from .models import CodeArtifact, Project
        from .capabilities import save_scores
        model = AIModel.objects.create(ollama_name=os.environ['FR21_MODEL'])
        agent = Agent.objects.create(name='combined', ai_model=model, context_window=8192)
        save_scores(agent, dict(coding=80, reasoning=80, context=80, speed=80))
        task = Task.objects.create(project=Project.objects.create(name='Local integration'), type='BACKEND',
                                   title='Double an integer', instructions='Return twice the input integer.',
                                   expected_output='solve(value) returns an integer directly.',
                                   test_cases=[{'input': 2, 'expected': 4}], max_tokens=512)
        config = dict(DEFAULTS, agent_id=agent.pk, run_tests=True, server_url=self.live_server_url,
                      ollama_url=os.getenv('FR21_OLLAMA_URL', DEFAULTS['ollama_url']),
                      shared_token='fixture-local-token', interval=1)
        with TemporaryDirectory() as folder, override_settings(FR16_WORKER_TOKENS={str(agent.pk): config['shared_token']}):
            code = execute.run(config, Path(folder) / 'pending.json', once=True)
        task.refresh_from_db()
        self.assertEqual(code, 0, task.test_result or WorkerTaskResult.objects.get(task=task).error)
        metrics = task_metrics(task.pk)
        self.assertEqual(metrics['agent_id'], agent.pk)
        self.assertEqual(metrics['retries'], 0)
        self.assertIs(metrics['passed'], task.status == 'COMPLETED')
        for key in ('duration_ms', 'prompt_tokens', 'completion_tokens'):
            self.assertGreater(metrics[key], 0)
        self.assertEqual(metrics['total_tokens'], metrics['prompt_tokens'] + metrics['completion_tokens'])
        self.assertEqual(task.test_result['review']['status'], 'approved')
        self.assertEqual(task.test_result['status'], 'passed')
        self.assertEqual(CodeArtifact.objects.get(task=task).files['files'][0]['content'], task.test_result['source'])

    def test_worker_fetches_runs_reports_and_keeps_heartbeat_alive(self):
        import threading
        import time
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        model = AIModel.objects.create(ollama_name='stub:1')
        agent = Agent.objects.create(name='worker', ai_model=model, context_window=8192)
        task = Task.objects.create(title='Add', assigned_agent=agent, status='ASSIGNED', attempts=1)
        seen = []

        class Model(BaseHTTPRequestHandler):
            def reply(self, data):
                body = json.dumps(data).encode()
                self.send_response(200)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self.reply({'models': [{'name': 'stub:1', 'digest': 'stub-digest'}]})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                seen.append(body)
                time.sleep(.15)
                if 'system' in body:
                    answer = json.dumps(dict(status='approved', comments=['x * 2 doubles the input.'],
                                             issues=[], improvements=[], rejectionReasons=[]))
                elif 'format' in body:
                    answer = json.dumps({'files': [{'path': 'backend/solve.py', 'content': 'def solve(x): return x*2'}]})
                else:
                    answer = 'def add(a,b):\n return a+b'
                self.reply({'done': True, 'response': answer,
                            'prompt_eval_count': 20, 'eval_count': 12})

            def log_message(self, *args):
                pass

        class ObservedWorkspace(Workspace):
            def request(self, method, path, data=None, form=False):
                if data and data.get('status') == 'BUSY':
                    seen.append('busy heartbeat')
                return super().request(method, path, data, form)

        server = ThreadingHTTPServer(('127.0.0.1', 0), Model)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            config = dict(DEFAULTS, agent_id=agent.pk, server_url=self.live_server_url,
                          ollama_url=f'http://127.0.0.1:{server.server_port}', interval=.03, shared_token='test-fr16')
            with TemporaryDirectory() as folder, patch.object(execute, 'Workspace', ObservedWorkspace), patch.object(original_worker, 'load_config', return_value=config), override_settings(FR16_WORKER_TOKENS={str(agent.pk): 'test-fr16'}):
                args = ['--config', str(Path(folder) / 'config.json'), '--execute', '--once']
                self.assertEqual(original_worker.main(args), 0)
                # The same existing worker must also process a PENDING task
                # chosen by the unchanged main FR-14 distributor.
                from .capabilities import save_scores
                save_scores(agent, {'coding': 80, 'reasoning': 80, 'context': 80, 'speed': 80})
                pending = Task.objects.create(title='Automatically selected', status='PENDING')
                self.assertEqual(original_worker.main(args), 0)
                pending.refresh_from_db()
                self.assertEqual(pending.status, 'COMPLETED')
                self.assertEqual(pending.assigned_agent_id, agent.pk)
                from .models import Project, CodeArtifact
                project = Project.objects.create(name='Combined runner')
                for expected, success in [(4, True), (5, False)]:
                    tested = Task.objects.create(title='Double an integer', project=project, type='BACKEND',
                                                 test_cases=[{'input': 2, 'expected': expected}])
                    with override_settings(GENERATED_REPO_DIR='', TASK_MAX_ATTEMPTS=1):  # FR-23: one failure is final
                        self.assertEqual(original_worker.main([*args, '--run-tests']), 0 if success else 1)
                    tested.refresh_from_db()
                    self.assertEqual(tested.test_result['review']['status'], 'approved' if success else 'rejected')
                    self.assertEqual(tested.test_result['status'], 'passed' if success else 'failed')
                    self.assertEqual(tested.status, 'COMPLETED' if success else 'FAILED')
                    summary = task_metrics(tested.pk)
                    self.assertEqual((summary['prompt_tokens'], summary['completion_tokens'], summary['total_tokens']),
                                     (40, 24, 64))
                    self.assertIs(summary['passed'], success)
                    self.assertEqual(Metric.objects.get(task=tested).output_tokens, 12)
                    execution = WorkerTaskResult.objects.get(task=tested)
                    self.assertEqual(execution.result['testReport'], tested.test_result)
                    self.assertEqual(CodeArtifact.objects.filter(task=tested).count(), int(success))
                    if success:
                        artifact = CodeArtifact.objects.get(task=tested)
                        self.assertEqual(artifact.files['files'][0]['content'], tested.test_result['source'])
            task.refresh_from_db()
            self.assertEqual(task.status, 'COMPLETED')
            self.assertEqual(WorkerTaskResult.objects.get(task=task).output, 'def add(a,b):\n return a+b')
            self.assertIn('busy heartbeat', seen)
            self.assertEqual(Metric.objects.count(), 4)
            self.assertEqual(WorkerTaskResult.objects.get(task=task).result['model_metadata']['digest'], 'stub-digest')
        finally:
            server.shutdown()
            server.server_close()
            thread.join(2)
