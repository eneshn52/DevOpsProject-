"""FR-30: pause, resume and cancel (graceful or hard) a running project."""
import json
import shutil
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from tempfile import TemporaryDirectory
from unittest import skipIf

from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from .git_repo import commit_files
from .models import (AIModel, Agent, DocsRun, Metric, Project, ProjectControlEvent, Task, TaskPlan,
                     WorkerTaskResult)
from .project_control import tag_name
from .task_distribution import ready_tasks
from worker import task_runner

HAS_GIT = shutil.which('git') is not None
TOKEN = 'test-fr30'


@override_settings(WORKSPACE_ALLOW_LOCAL_ACCESS=True, GENERATED_REPO_DIR='')
class ProjectControlTests(TestCase):
    def setUp(self):
        model = AIModel.objects.create(ollama_name='test:version1', max_context=8192)
        self.agent = Agent.objects.create(name='Coder-1', ai_model=model, context_window=8192,
                                         last_heartbeat=timezone.now())
        self.other = Agent.objects.create(name='Coder-2', ai_model=model, context_window=8192,
                                         last_heartbeat=timezone.now())
        self.project = Project.objects.create(name='Book Shop', status='IN_PROGRESS')
        self.plan = TaskPlan.objects.create(project=self.project, request_text='Build', title='Shop', summary='Shop.',
                                            status='READY', model_name='m', agent_name='Master')
        tokens = override_settings(FR16_WORKER_TOKENS={str(self.agent.pk): TOKEN, str(self.other.pk): TOKEN})
        tokens.enable()
        self.addCleanup(tokens.disable)
        self.client = Client()
        self.worker = Client(HTTP_AUTHORIZATION='Bearer ' + TOKEN)
        self.url = f'/api/projects/{self.project.pk}/run/'

    def task(self, key, status='PENDING', agent=None, attempts=0):
        return Task.objects.create(project=self.project, plan=self.plan, plan_key=key, title=key.title(),
                                   type='BACKEND', status=status, assigned_agent=agent, attempts=attempts)

    def running(self, key, agent):
        """A task a worker has started: IN_PROGRESS with a RUNNING lease."""
        task = self.task(key, 'ASSIGNED', agent, attempts=1)
        response = self.worker.post(f'/api/agents/{agent.pk}/tasks/{task.pk}/start/', '{}',
                                    content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        task.refresh_from_db()
        return task, response.json()['data']

    def act(self, action, mode=None, status=201, **extra):
        body = {'action': action, **({'mode': mode} if mode else {}), **extra}
        response = self.client.post(self.url, json.dumps(body), content_type='application/json')
        self.assertEqual(response.status_code, status, response.content)
        return response.json()['data'] if status < 400 else response.json()

    def result(self, task, job, agent):
        body = {'attempt': job['attempt'], 'lease': job['lease'], 'status': 'COMPLETED',
                'output': json.dumps({'files': [{'path': 'backend/app.py', 'content': 'x = 1\n'}],
                                      'summary': 'done', 'notes': ''}),
                'error': '', 'duration_s': 1, 'prompt_tokens': 5, 'output_tokens': 5,
                'model_metadata': {'digest': 'sha'}}
        return self.worker.post(f'/api/agents/{agent.pk}/tasks/{task.pk}/result/', json.dumps(body),
                                content_type='application/json')

    def heartbeat(self, agent, task):
        return self.worker.post(f'/api/agents/{agent.pk}/heartbeat/',
                                json.dumps({'alive': True, 'status': 'BUSY', 'currentTaskId': str(task.pk)}),
                                content_type='application/json')

    # --- pause / resume

    def test_pause_requeues_claimed_tasks_keeps_running_ones_and_blocks_new_work(self):
        waiting = self.task('waiting')
        claimed = self.task('claimed', 'ASSIGNED', self.other, attempts=1)
        busy, job = self.running('busy', self.agent)
        data = self.act('pause')
        self.assertEqual((data['status'], data['event']['tasksStopped'], data['event']['tasksRunning']),
                         ('PAUSED', 1, 1))
        claimed.refresh_from_db()
        self.assertEqual((claimed.status, claimed.assigned_agent, claimed.attempts), ('PENDING', None, 0))
        self.assertEqual(ready_tasks(), [])
        self.assertEqual(self.worker.get(f'/api/agents/{self.other.pk}/next-task/').status_code, 204)
        # The running task finishes normally and its result is kept.
        self.assertEqual(self.result(busy, job, self.agent).status_code, 200)
        busy.refresh_from_db()
        self.assertEqual(busy.status, 'COMPLETED')
        self.act('resume')
        self.assertEqual({task.pk for task in ready_tasks()}, {waiting.pk, claimed.pk})

    def test_a_paused_projects_task_cannot_be_started(self):
        task = self.task('claimed', 'ASSIGNED', self.agent, attempts=1)
        Project.objects.filter(pk=self.project.pk).update(status='PAUSED')
        response = self.worker.post(f'/api/agents/{self.agent.pk}/tasks/{task.pk}/start/', '{}',
                                    content_type='application/json')
        self.assertEqual((response.status_code, response.json()['code']), (409, 'PROJECT_STOPPED'))

    def test_invalid_transitions_are_rejected(self):
        self.assertEqual(self.act('resume', status=409)['code'], 'PROJECT_NOT_PAUSED')
        self.assertEqual(self.act('pause', 'hard', status=400)['code'], 'INVALID_REQUEST')
        self.assertEqual(self.act('stop', status=400)['code'], 'INVALID_REQUEST')
        self.act('pause')
        self.assertEqual(self.act('pause', status=409)['code'], 'PROJECT_PAUSED')
        self.act('cancel')
        for action in ('pause', 'resume', 'cancel'):
            self.assertEqual(self.act(action, status=409)['code'], 'PROJECT_CANCELLED')

    # --- cancel

    def test_graceful_cancel_stops_queued_work_and_keeps_running_results(self):
        waiting = self.task('waiting')
        claimed = self.task('claimed', 'ASSIGNED', self.other, attempts=1)
        busy, job = self.running('busy', self.agent)
        data = self.act('cancel', 'graceful', reason='Wrong requirements')
        self.assertEqual((data['status'], data['event']['mode'], data['event']['tasksStopped'],
                          data['event']['tasksRunning'], data['event']['reason']),
                         ('CANCELLED', 'GRACEFUL', 2, 1, 'Wrong requirements'))
        self.assertEqual(set(Task.objects.filter(status='CANCELLED').values_list('pk', flat=True)),
                         {waiting.pk, claimed.pk})
        self.assertNotIn('cancelTaskId', self.heartbeat(self.agent, busy).json()['data'])
        self.assertEqual(self.result(busy, job, self.agent).status_code, 200)
        busy.refresh_from_db()
        self.assertEqual(busy.status, 'COMPLETED')

    def test_a_task_failing_after_a_graceful_cancel_is_not_retried(self):
        busy, job = self.running('busy', self.agent)
        self.act('cancel', 'graceful')
        body = {'attempt': job['attempt'], 'lease': job['lease'], 'status': 'FAILED', 'output': '',
                'error': 'model crashed', 'duration_s': 1, 'prompt_tokens': 0, 'output_tokens': 0,
                'model_metadata': {}}
        response = self.worker.post(f'/api/agents/{self.agent.pk}/tasks/{busy.pk}/result/', json.dumps(body),
                                    content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        busy.refresh_from_db()
        self.assertEqual(busy.status, 'FAILED')  # FR-23 would re-queue it, but the project is cancelled

    def test_hard_cancel_stops_running_tasks_and_rejects_late_results(self):
        busy, job = self.running('busy', self.agent)
        self.act('cancel', 'hard')
        busy.refresh_from_db()
        self.agent.refresh_from_db()
        execution = WorkerTaskResult.objects.get(task=busy)
        self.assertEqual((busy.status, execution.status, self.agent.status, self.agent.current_task),
                         ('CANCELLED', 'CANCELLED', 'IDLE', None))
        # The next heartbeat tells the worker to stop its model call, instead of a 403.
        beat = self.heartbeat(self.agent, busy)
        self.assertEqual(beat.status_code, 200, beat.content)
        self.assertEqual((beat.json()['data']['cancelTaskId'], beat.json()['data']['status']), (str(busy.pk), 'IDLE'))
        late = self.result(busy, job, self.agent)
        self.assertEqual((late.status_code, late.json()['code']), (409, 'TASK_CANCELLED'))
        # A cancel is not the agent's failure: no metric, the FR-10 profile is untouched.
        self.assertFalse(Metric.objects.exists())

    def test_cancel_is_audited_and_starts_partial_docs(self):
        self.task('done', 'COMPLETED', self.agent)
        self.task('waiting')
        with self.captureOnCommitCallbacks(execute=True):
            self.act('cancel')
        event = ProjectControlEvent.objects.get()
        self.assertEqual((event.action, event.actor, event.previous_status), ('CANCEL', 'local', 'IN_PROGRESS'))
        self.assertIn('tagError', event.details)  # nothing was committed: no branch to tag
        run = DocsRun.objects.get()
        self.assertEqual((run.kind, event.details['partialDocsRun']), ('PARTIAL', run.pk))
        partial = run.tasks.get()
        self.assertEqual([task.pk for task in ready_tasks()], [partial.pk])
        data = self.client.get(self.url).json()['data']
        self.assertEqual((data['status'], data['canCancel'], data['tasks']['CANCELLED'], data['tasks']['COMPLETED']),
                         ('CANCELLED', False, 1, 1))
        self.assertEqual(data['events'][0]['action'], 'CANCEL')

    def test_partial_docs_wait_for_running_tasks_and_describe_the_build(self):
        busy, job = self.running('busy', self.agent)
        self.act('cancel', 'graceful')
        partial = Task.objects.get(docs_run__kind='PARTIAL')
        self.assertEqual(ready_tasks(), [])  # busy is still running
        self.assertEqual(self.result(busy, job, self.agent).status_code, 200)
        self.assertEqual(ready_tasks(), [partial])
        Task.objects.filter(pk=partial.pk).update(status='ASSIGNED', assigned_agent=self.agent, attempts=1)
        start = self.worker.post(f'/api/agents/{self.agent.pk}/tasks/{partial.pk}/start/', '{}',
                                 content_type='application/json')
        self.assertEqual(start.status_code, 200, start.content)
        prompt = start.json()['data']['prompt']
        self.assertIn('docs/partial-build.md', prompt)
        self.assertIn('backend/app.py', prompt)
        self.assertIn('graceful cancel', prompt)

    def test_a_cancelled_project_cannot_get_a_new_plan(self):
        self.act('cancel')
        response = self.client.post(f'/api/projects/{self.project.pk}/plans/',
                                    json.dumps({'id': '1b4e28ba-2fa1-11d2-883f-0016d3cca427', 'request': 'More'}),
                                    content_type='application/json')
        self.assertEqual((response.status_code, response.json()['code']), (409, 'PROJECT_CANCELLED'))


@override_settings(WORKSPACE_ALLOW_LOCAL_ACCESS=True)
class CancelTagTests(TestCase):
    @skipIf(not HAS_GIT, 'git is not installed')
    def test_cancel_tags_the_project_branch(self):
        repo = TemporaryDirectory()
        self.addCleanup(repo.cleanup)
        project = Project.objects.create(name='Book Shop', git_branch='')
        project.git_branch = f'project/{project.pk}-book-shop'
        project.save()
        commit = commit_files(repo.name, project.git_branch, [{'path': 'backend/app.py', 'content': 'x\n'}], 'first')
        with override_settings(GENERATED_REPO_DIR=repo.name), self.captureOnCommitCallbacks(execute=True):
            response = Client().post(f'/api/projects/{project.pk}/run/', json.dumps({'action': 'cancel'}),
                                     content_type='application/json')
        self.assertEqual(response.status_code, 201, response.content)
        event = ProjectControlEvent.objects.get()
        tag = tag_name(project.git_branch, event.created_at)
        self.assertEqual((event.details['tag'], event.details['tagCommit']), (tag, commit))
        tags = subprocess.run(['git', 'tag', '--list', 'cancelled/*'], cwd=repo.name, capture_output=True, text=True)
        self.assertEqual(tags.stdout.strip(), tag)


class WorkerCancelTests(SimpleTestCase):
    """The worker's Cancel token stops a model call that is still generating."""

    def test_cancel_closes_the_model_connection(self):
        class SlowOllama(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                time.sleep(5)  # a long generation; the client disconnects before it ends

        server = ThreadingHTTPServer(('127.0.0.1', 0), SlowOllama)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        token = task_runner.Cancel()
        threading.Timer(0.3, token.cancel).start()
        request = task_runner.urllib.request.Request(f'http://127.0.0.1:{server.server_port}/api/generate',
                                                     data=b'{}', method='POST')
        started = time.monotonic()
        with self.assertRaises(Exception):
            with token.opener().open(request, timeout=10) as response:
                response.read()
        self.assertLess(time.monotonic() - started, 3)
        self.assertTrue(token.is_set())

    def test_generate_reports_a_cancel_before_the_model_call(self):
        token = task_runner.Cancel()
        token.cancel()
        job = {'attempt': 1, 'lease': 'l', 'prompt': 'p', 'context_window': 8192, 'timeout_s': 5,
               'model': 'm', 'options': {}}
        result = task_runner.generate(job, {'shared_token': '', 'ollama_url': 'http://127.0.0.1:9', 'ollama_key': ''}, token)
        self.assertEqual((result['status'], result['error']), ('FAILED', 'Cancelled by the master (FR-30).'))
