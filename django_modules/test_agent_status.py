"""FR-7: the agent list shows each agent's current task, queue length and last response."""
import json
from datetime import timedelta

from django.test import Client, TestCase, override_settings
from django.utils import timezone

from .agent_status import live_status
from .models import AIModel, APIConnection, Agent, Task, WorkerTaskResult
from .task_retry import fail_execution


@override_settings(WORKSPACE_ALLOW_LOCAL_ACCESS=True, TASK_MAX_ATTEMPTS=1)
class AgentStatusTests(TestCase):
    def setUp(self):
        model = AIModel.objects.create(ollama_name='test:version1', max_context=8192)
        self.agent = Agent.objects.create(name='worker', ai_model=model, context_window=8192,
                                         last_heartbeat=timezone.now())
        self.other = Agent.objects.create(name='other', ai_model=model, context_window=8192,
                                         last_heartbeat=timezone.now())
        self.task = Task.objects.create(title='Add two numbers', instructions='Write add(a,b).',
                                       assigned_agent=self.agent, status='ASSIGNED')
        tokens = override_settings(FR16_WORKER_TOKENS={str(self.agent.pk): 'test-fr16'})
        tokens.enable()
        self.addCleanup(tokens.disable)
        self.worker = Client(enforce_csrf_checks=True, HTTP_AUTHORIZATION='Bearer test-fr16')

    def post(self, suffix, data, task=None):
        return self.worker.post(f'/api/agents/{self.agent.pk}/tasks/{(task or self.task).pk}/{suffix}/',
                                json.dumps(data), content_type='application/json')

    def start(self, task=None):
        response = self.post('start', {}, task)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()['data']

    def finish(self, job, **changes):
        body = {key: job[key] for key in ('lease', 'attempt')}
        body.update(status='COMPLETED', output='def add(a,b):\n return a+b', error='', duration_s=2,
                    prompt_tokens=20, output_tokens=12, model_metadata={'digest': 'fixture'})
        body.update(changes)
        response = self.post('result', body)
        self.assertEqual(response.status_code, 200, response.content)

    def listed(self, name='worker'):
        return next(item for item in self.client.get('/api/agents/').json()['data'] if item['name'] == name)

    def test_idle_agent_has_no_task_no_queue_and_no_response(self):
        item = self.listed('other')
        self.assertEqual((item['currentTask'], item['queueLength'], item['lastResponse']), (None, 0, None))

    def test_assigned_task_counts_in_the_queue_until_it_starts(self):
        Task.objects.create(title='Second', assigned_agent=self.agent, status='ASSIGNED')
        item = self.listed()
        self.assertEqual((item['currentTask'], item['queueLength']), (None, 2))
        self.start()
        item = self.listed()
        self.assertEqual(item['queueLength'], 1)
        self.assertEqual(item['currentTask'], {'id': str(self.task.pk), 'title': 'Add two numbers',
                                               'type': 'GENERAL', 'projectId': None})

    def test_finished_task_becomes_the_last_response(self):
        job = self.start()
        WorkerTaskResult.objects.update(started_at=timezone.now() - timedelta(seconds=40))
        self.assertIsNone(self.listed()['lastResponse'])  # started, nothing sent back yet
        self.finish(job)
        item = self.listed()
        self.assertEqual((item['currentTask'], item['queueLength']), (None, 0))
        last = item['lastResponse']
        self.assertEqual(last['status'], 'COMPLETED')
        self.assertLess(last['secondsAgo'], 5)
        self.assertTrue(40 <= last['durationS'] < 45, last)
        self.assertEqual(last['at'], WorkerTaskResult.objects.get().completed_at.isoformat())

    def test_failed_result_is_still_a_response(self):
        self.finish(self.start(), status='FAILED', output='', error='Model unavailable', prompt_tokens=0, output_tokens=0)
        self.assertEqual(self.listed()['lastResponse']['status'], 'FAILED')

    def test_execution_closed_by_the_master_is_not_a_response(self):
        first = self.start()
        self.finish(first)
        answered = WorkerTaskResult.objects.get()
        WorkerTaskResult.objects.filter(pk=answered.pk).update(completed_at=timezone.now() - timedelta(minutes=10))
        second = Task.objects.create(title='Second', assigned_agent=self.agent, status='ASSIGNED')
        self.start(second)
        timed_out = WorkerTaskResult.objects.get(task=second)
        self.assertTrue(fail_execution(timed_out, 'Execution deadline exceeded.'))
        last = self.listed()['lastResponse']
        self.assertEqual(last['status'], 'COMPLETED')  # the timeout is newer, but the worker never answered it
        self.assertGreaterEqual(last['secondsAgo'], 600)
        self.assertIsNone(self.listed()['currentTask'])

    def test_latest_response_wins_and_agents_do_not_mix(self):
        self.finish(self.start())
        WorkerTaskResult.objects.update(completed_at=timezone.now() - timedelta(minutes=5))
        second = Task.objects.create(title='Second', assigned_agent=self.agent, status='ASSIGNED')
        job = self.start(second)
        body = {key: job[key] for key in ('lease', 'attempt')}
        body.update(status='FAILED', output='', error='boom', duration_s=1, prompt_tokens=0, output_tokens=0, model_metadata={})
        self.assertEqual(self.post('result', body, second).status_code, 200)
        self.assertEqual(self.listed()['lastResponse']['status'], 'FAILED')
        self.assertIsNone(self.listed('other')['lastResponse'])
        Task.objects.create(title='Theirs', assigned_agent=self.other, status='IN_PROGRESS')
        self.assertEqual(self.listed('other')['currentTask']['title'], 'Theirs')
        self.assertIsNone(self.listed()['currentTask'])

    def test_workspace_load_and_single_agent_answers_carry_the_same_fields(self):
        self.start()
        loaded = self.client.get('/api/workspace/').json()['data']['models'][0]
        self.assertEqual((loaded['currentTask']['title'], loaded['queueLength']), ('Add two numbers', 0))
        api = APIConnection.objects.create(name='Worker', url='http://127.0.0.1:11434')
        edited = self.client.patch(f'/api/agents/{self.agent.pk}/', json.dumps({'machine': 'lab-2', 'apiId': str(api.pk)}),
                                   content_type='application/json')
        self.assertEqual(edited.status_code, 200, edited.content)
        self.assertEqual(edited.json()['data']['currentTask']['title'], 'Add two numbers')

    def test_status_of_all_agents_is_read_in_three_queries(self):
        for index in range(4):
            Task.objects.create(title=f'Extra {index}', assigned_agent=self.other, status='ASSIGNED')
        with self.assertNumQueries(3):
            status = live_status([self.agent.pk, self.other.pk])
        self.assertEqual((status[self.agent.pk]['queueLength'], status[self.other.pk]['queueLength']), (1, 4))
        with self.assertNumQueries(0):
            self.assertEqual(live_status([]), {})

    def test_page_shows_the_three_values(self):
        from django.contrib.staticfiles import finders
        source = open(finders.find('workspace/workspace.js'), encoding='utf-8').read()
        for text in ('Working on: ', 'No current task', 'Queue: ', 'Last response: ', 'data-agent-task', 'fresh.lastResponse'):
            self.assertIn(text, source)
