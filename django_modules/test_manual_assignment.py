"""Tests for FR-15: user-controlled assignment pins."""
import json
from datetime import timedelta

from django.test import Client, TestCase, override_settings
from django.utils import timezone

from .capabilities import save_scores
from .models import AIModel, Agent, Metric, Project, Task, TaskAssignmentEvent, WorkerTaskResult

SCORES = {'coding': 80, 'reasoning': 80, 'context': 80, 'speed': 80}
HIGHER = {'coding': 95, 'reasoning': 95, 'context': 95, 'speed': 95}


@override_settings(WORKSPACE_ALLOW_LOCAL_ACCESS=True, AGENT_HEARTBEAT_TIMEOUT=30,
                   FR16_WORKER_TOKENS={})
class ManualAssignmentTests(TestCase):
    def setUp(self):
        self.project = Project.objects.create(name='Assignment project')
        self.model = AIModel.objects.create(ollama_name='worker:test', max_context=8192)
        self.a = self.make_agent('A', HIGHER)
        self.b = self.make_agent('B', SCORES)
        self.master = Agent.objects.create(name='Master', role='MASTER', ai_model=self.model)
        self.task = Task.objects.create(project=self.project, type='BACKEND', title='Build endpoint')
        self.url = f'/api/projects/{self.project.pk}/tasks/{self.task.pk}/assignment/'
        self.tokens = override_settings(FR16_WORKER_TOKENS={
            str(self.a.pk): 'token-a', str(self.b.pk): 'token-b',
        })
        self.tokens.enable()
        self.addCleanup(self.tokens.disable)

    def make_agent(self, name, scores=None, **fields):
        values = {'ai_model': self.model, 'status': 'IDLE',
                  'last_heartbeat': timezone.now(), 'context_window': 8192}
        values.update(fields)
        agent = Agent.objects.create(name=name, **values)
        if scores:
            save_scores(agent, scores)
        return agent

    def put(self, agent_id, reason=''):
        return self.client.put(self.url, json.dumps({'agentId': agent_id, 'reason': reason}),
                               content_type='application/json')

    def test_get_returns_assignment_recommendations_and_event_shape(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()['data']
        self.assertEqual((data['taskId'], data['status'], data['attempts']), (str(self.task.pk), 'PENDING', 0))
        self.assertIsNone(data['assignedAgent'])
        self.assertIsNone(data['manualAgent'])
        self.assertEqual(data['recommendedAgentId'], str(self.a.pk))
        self.assertEqual({candidate['agentId'] for candidate in data['candidates']}, {str(self.a.pk), str(self.b.pk)})
        self.assertTrue(all({'name', 'model', 'online', 'score', 'eligible', 'reason'} <= candidate.keys()
                            for candidate in data['candidates']))
        self.assertEqual(data['events'], [])

    def test_pending_task_can_be_pinned_without_being_pushed_or_claimed(self):
        response = self.put(str(self.b.pk), 'Use the database specialist.')
        self.assertEqual(response.status_code, 200, response.content)
        self.task.refresh_from_db()
        self.assertEqual((self.task.status, self.task.assigned_agent_id, self.task.attempts,
                          self.task.manual_agent_id), ('PENDING', None, 0, self.b.pk))
        event = TaskAssignmentEvent.objects.get(task=self.task)
        self.assertEqual((event.actor, event.previous_agent_id, event.new_agent_id, event.reason),
                         ('local', None, self.b.pk, 'Use the database specialist.'))
        self.assertEqual((event.previous_status, event.new_status), ('PENDING', 'PENDING'))
        self.assertEqual(response.json()['data']['manualAgent'], {'id': str(self.b.pk), 'name': 'B'})

    def test_assigned_task_is_requeued_old_worker_is_rejected_and_pin_claims_normally(self):
        Task.objects.filter(pk=self.task.pk).update(status='ASSIGNED', assigned_agent=self.a, attempts=1)
        response = self.put(str(self.b.pk))
        self.assertEqual(response.status_code, 200, response.content)
        self.task.refresh_from_db()
        self.assertEqual((self.task.status, self.task.assigned_agent_id, self.task.attempts,
                          self.task.manual_agent_id), ('PENDING', None, 0, self.b.pk))
        event = TaskAssignmentEvent.objects.get(task=self.task)
        self.assertEqual((event.previous_status, event.new_status), ('ASSIGNED', 'PENDING'))

        old_start = self.client.post(f'/api/agents/{self.a.pk}/tasks/{self.task.pk}/start/',
                                     data='{}', content_type='application/json',
                                     HTTP_AUTHORIZATION='Bearer token-a')
        self.assertEqual((old_start.status_code, old_start.json()['code']), (403, 'WRONG_WORKER'))

        old_worker = self.client.get(f'/api/agents/{self.a.pk}/next-task/',
                                     HTTP_AUTHORIZATION='Bearer token-a')
        self.assertEqual(old_worker.status_code, 204)
        new_worker = self.client.get(f'/api/agents/{self.b.pk}/next-task/',
                                     HTTP_AUTHORIZATION='Bearer token-b')
        self.assertEqual(new_worker.status_code, 200, new_worker.content)
        self.assertEqual(new_worker.json()['data']['id'], str(self.task.pk))
        self.task.refresh_from_db()
        self.assertEqual((self.task.status, self.task.assigned_agent_id, self.task.attempts),
                         ('ASSIGNED', self.b.pk, 1))
        scheduler_event = TaskAssignmentEvent.objects.order_by('pk').last()
        self.assertEqual((scheduler_event.actor, scheduler_event.new_agent_id,
                          scheduler_event.previous_status, scheduler_event.new_status),
                         ('scheduler', self.b.pk, 'PENDING', 'ASSIGNED'))

    def test_running_and_final_tasks_cannot_be_reassigned(self):
        Task.objects.filter(pk=self.task.pk).update(status='IN_PROGRESS', assigned_agent=self.a, attempts=1)
        response = self.put(str(self.b.pk))
        self.assertEqual((response.status_code, response.json()['code']), (409, 'TASK_RUNNING'))
        self.task.refresh_from_db()
        self.assertEqual((self.task.status, self.task.assigned_agent_id, self.task.attempts),
                         ('IN_PROGRESS', self.a.pk, 1))
        self.assertFalse(TaskAssignmentEvent.objects.exists())

        Task.objects.filter(pk=self.task.pk).update(status='COMPLETED')
        response = self.put(str(self.b.pk))
        self.assertEqual((response.status_code, response.json()['code']), (409, 'TASK_FINAL'))

    def test_running_lease_is_not_released_for_an_assigned_task(self):
        Task.objects.filter(pk=self.task.pk).update(status='ASSIGNED', assigned_agent=self.a, attempts=1)
        execution = WorkerTaskResult.objects.create(
            task=self.task, agent=self.a, attempt=1, model_name=self.model.ollama_name,
            prompt='active', context_window=8192, deadline=timezone.now() + timedelta(minutes=5))
        response = self.put(str(self.b.pk))
        self.assertEqual((response.status_code, response.json()['code']), (409, 'TASK_RUNNING'))
        execution.refresh_from_db()
        self.assertEqual(execution.status, 'RUNNING')

    def test_null_agent_unpins_and_each_successful_change_is_audited(self):
        self.assertEqual(self.put(str(self.b.pk)).status_code, 200)
        response = self.put(None, 'Return to scheduling.')
        self.assertEqual(response.status_code, 200, response.content)
        self.task.refresh_from_db()
        self.assertIsNone(self.task.manual_agent_id)
        self.assertEqual(response.json()['data']['manualAgent'], None)
        self.assertEqual(TaskAssignmentEvent.objects.count(), 2)
        self.assertIsNone(TaskAssignmentEvent.objects.order_by('pk').last().new_agent_id)

    def test_get_returns_only_the_20_newest_assignment_events(self):
        for index in range(22):
            self.assertEqual(self.put(str(self.b.pk) if index % 2 == 0 else None).status_code, 200)
        events = self.client.get(self.url).json()['data']['events']
        self.assertEqual(len(events), 20)
        self.assertGreater(events[0]['id'], events[-1]['id'])

    def test_invalid_master_model_and_context_agents_are_rejected(self):
        response = self.put('999999')
        self.assertEqual((response.status_code, response.json()['code']), (409, 'AGENT_INVALID'))
        response = self.put(str(self.master.pk))
        self.assertEqual((response.status_code, response.json()['code']), (409, 'AGENT_INVALID'))
        no_model = self.make_agent('No model', None, ai_model=None)
        response = self.put(str(no_model.pk))
        self.assertEqual((response.status_code, response.json()['code']), (409, 'MODEL_REQUIRED'))
        too_small = self.make_agent('Small context', None, context_window=1024)
        response = self.put(str(too_small.pk))
        self.assertEqual((response.status_code, response.json()['code']), (409, 'CONTEXT_LIMIT'))
        self.assertFalse(TaskAssignmentEvent.objects.exists())

    def test_task_in_another_project_is_not_found(self):
        other_project = Project.objects.create(name='Other project')
        other_task = Task.objects.create(project=other_project, title='Private task')
        url = f'/api/projects/{self.project.pk}/tasks/{other_task.pk}/assignment/'
        self.assertEqual(self.client.get(url).status_code, 404)
        response = self.client.put(url, json.dumps({'agentId': str(self.b.pk)}),
                                   content_type='application/json')
        self.assertEqual(response.status_code, 404)

    def test_cancelled_project_rejects_assignment_and_offline_pin_warns(self):
        Project.objects.filter(pk=self.project.pk).update(status='CANCELLED')
        response = self.put(str(self.b.pk))
        self.assertEqual((response.status_code, response.json()['code']), (409, 'PROJECT_CANCELLED'))
        Project.objects.filter(pk=self.project.pk).update(status='IN_PROGRESS')
        Agent.objects.filter(pk=self.b.pk).update(last_heartbeat=timezone.now() - timedelta(seconds=60))
        response = self.put(str(self.b.pk))
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn('warning', response.json()['data'])

    def test_get_shows_failed_pinned_agent_and_attempt_count(self):
        Task.objects.filter(pk=self.task.pk).update(manual_agent=self.b, attempts=2)
        Metric.objects.create(task=self.task, agent=self.b, success=False)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        data = response.json()['data']
        candidate = next(row for row in data['candidates'] if row['agentId'] == str(self.b.pk))
        self.assertEqual(data['attempts'], 2)
        self.assertEqual((candidate['eligible'], candidate['reason']), (True, 'failed this task before'))

    @override_settings(WORKSPACE_ALLOW_LOCAL_ACCESS=False)
    def test_remote_unauthenticated_request_is_denied(self):
        response = Client().get(self.url, REMOTE_ADDR='192.0.2.1',
                                HTTP_AUTHORIZATION='Bearer token-a')
        self.assertEqual((response.status_code, response.json()['code']), (403, 'ACCESS_DENIED'))
