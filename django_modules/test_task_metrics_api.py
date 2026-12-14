from django.test import TestCase, override_settings
from django.utils import timezone

from .models import Agent, Task, WorkerTaskResult
from .task_metrics import task_metrics


@override_settings(WORKSPACE_ALLOW_LOCAL_ACCESS=True)
class TaskMetricsApiTests(TestCase):
    def setUp(self):
        self.task = Task.objects.create(title='Add')
        self.url = f'/api/tasks/{self.task.pk}/metrics/'

    def record(self, name, status):
        self.task.attempts += 1
        self.task.status = status
        self.task.save()
        WorkerTaskResult.objects.create(
            task=self.task, agent=Agent.objects.create(name=name), attempt=self.task.attempts,
            model_name='coder', context_window=4096, deadline=timezone.now(), status=status,
            result={'measurement': {'version': 1, 'duration_s': 1.25, 'calls': [
                {'kind': 'generation', 'prompt_tokens': 10, 'completion_tokens': 5},
                {'kind': 'review', 'prompt_tokens': 8, 'completion_tokens': 3},
            ]}})

    def metrics(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        data = response.json()['data']
        self.assertEqual({k: v for k, v in data.items() if k != 'attempts'}, task_metrics(self.task.pk))
        return data

    def test_completed(self):
        self.record('Alpha', 'COMPLETED')
        data = self.metrics()
        self.assertTrue(data['passed'])
        self.assertEqual(data['attempts'], [
            dict(attempt=1, agent_name='Alpha', model='coder', duration_ms=1250,
                 prompt_tokens=18, completion_tokens=8, success=True)])

    def test_success_after_reassignment(self):
        self.record('Alpha', 'FAILED')
        self.record('Beta', 'COMPLETED')
        data = self.metrics()
        self.assertEqual(data['retries'], 1)
        self.assertTrue(data['passed'])
        self.assertEqual(data['duration_ms'], 2500)
        self.assertEqual(data['total_tokens'], 52)
        self.assertEqual([(row['agent_name'], row['success']) for row in data['attempts']],
                         [('Alpha', False), ('Beta', True)])

    def test_no_attempts(self):
        data = self.metrics()
        self.assertEqual(data['attempts'], [])
        self.assertIsNone(data['passed'])

    def test_unknown(self):
        self.assertEqual(self.client.get('/api/tasks/999999/metrics/').status_code, 404)

    def test_stranger(self):
        self.assertEqual(self.client.get(self.url, REMOTE_ADDR='192.0.2.1').status_code, 403)
