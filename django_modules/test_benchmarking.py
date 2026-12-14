from collections import Counter

from django.test import TestCase
from django.utils import timezone

from .benchmarking import record_case_result, start_benchmark
from .capabilities import get_scores
from .models import AIModel, Agent, BenchmarkRun, Task, WorkerTaskResult


class BenchmarkTests(TestCase):
    def setUp(self):
        model = AIModel.objects.create(ollama_name='coder', max_context=4096)
        self.agent = Agent.objects.create(name='Worker', ai_model=model, last_heartbeat=timezone.now())

    def test_suite_assigns_one_task_per_case(self):
        run = start_benchmark(self.agent)
        self.assertEqual(run.agent, self.agent)
        self.assertEqual(run.model_name, 'coder')
        self.assertEqual(run.status, 'RUNNING')
        self.assertEqual(Counter(run.cases.values_list('metric', flat=True)),
                         {'coding': 4, 'reasoning': 4, 'context': 3, 'speed': 3})
        tasks = Task.objects.filter(assigned_agent=self.agent, status='ASSIGNED')
        self.assertCountEqual(tasks.values_list('pk', flat=True), run.cases.values_list('task_id', flat=True))
        for task in tasks:
            self.assertTrue(task.instructions)
            self.assertGreater(task.max_tokens, 0)

    def test_insufficient_context_refused_before_creating_tasks(self):
        self.agent.context_window = 512
        self.agent.save()
        with self.assertRaisesRegex(ValueError, 'context window'):
            start_benchmark(self.agent)
        self.assertFalse(BenchmarkRun.objects.exists())
        self.assertFalse(Task.objects.filter(assigned_agent=self.agent).exists())

    def finish_suite(self, wrong_case=None, seconds=4):
        run = start_benchmark(self.agent)
        for case in run.cases.select_related('task'):
            output = case.expected.get('source') or case.expected.get('answer', 'Sample text')
            if case.metric == 'reasoning':
                output = f'FINAL_ANSWER: {output}'
            if case.case_id == wrong_case:
                output = 'incorrect'
            execution = WorkerTaskResult(status='COMPLETED', output=output,
                                         result={'output_tokens': 40, 'generation_duration_s': seconds})
            case.task.status = 'COMPLETED'
            case.task.save(update_fields=['status'])
            record_case_result(case.task, execution)
        run.refresh_from_db()
        self.assertEqual(run.status, 'COMPLETED')
        self.assertEqual(get_scores([self.agent.pk])[self.agent.pk], run.scores)
        return run

    def test_all_four_scores(self):
        run = self.finish_suite()
        self.assertEqual(run.scores, dict(coding=100, reasoning=100, context=100, speed=50))

    def test_wrong_answer_lowers_only_its_category(self):
        run = self.finish_suite(wrong_case='sequence')
        self.assertFalse(run.cases.get(case_id='sequence').outcome['passed'])
        self.assertEqual(run.scores, dict(coding=100, reasoning=75, context=100, speed=50))

    def test_new_run_replaces_scores_and_preserves_history(self):
        first = self.finish_suite(wrong_case='add')
        second = self.finish_suite(seconds=2)
        first.refresh_from_db()
        self.assertEqual(first.scores, dict(coding=75, reasoning=100, context=100, speed=50))
        self.assertEqual(second.scores, dict(coding=100, reasoning=100, context=100, speed=100))
