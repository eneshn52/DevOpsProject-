"""FR-27: the dashboard compares agents on speed and quality as well as correctness."""
from datetime import timedelta

from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from .agent_dashboard import comparison, mark_best, ranked, summarize
from .capabilities import save_scores
from .models import AIModel, Agent, BenchmarkCase, BenchmarkRun, Task, WorkerTaskResult

BENCHMARK = {'coding': 90, 'reasoning': 80, 'context': 70, 'speed': 60}
REVIEW_OK = {'status': 'approved', 'comments': ['Fine.'], 'issues': [], 'improvements': [], 'rejectionReasons': []}
REVIEW_BAD = {'status': 'rejected', 'comments': ['Wrong.'], 'issues': ['Off by one', 'No edge cases'],
              'improvements': [], 'rejectionReasons': ['Case 2 failed.']}


def row(status='COMPLETED', attempt=1, duration=10.0, tokens=200, generation=None, cases=None, review=None):
    """One finished attempt as summarize() receives it."""
    return {'status': status, 'attempt': attempt, 'duration_s': duration, 'generation_duration_s': generation,
            'output_tokens': tokens, 'cases': cases, 'review': review}


def passed(n):
    return [{'status': 'passed'}] * n


class SummarizeTests(SimpleTestCase):
    def test_no_attempts_gives_no_scores_rather_than_zero(self):
        summary = summarize([])
        self.assertEqual(summary['scores'], {'correctness': None, 'quality': None, 'speed': None, 'overall': None})
        self.assertTrue(summary['smallSample'])

    def test_correctness_combines_acceptance_and_test_cases(self):
        summary = summarize([row(cases=passed(3)), row(status='FAILED', cases=passed(1) + [{'status': 'failed'}])])
        self.assertEqual(summary['correctness']['acceptanceRate'], 0.5)
        self.assertEqual((summary['correctness']['testsPassed'], summary['correctness']['tests']), (4, 5))
        self.assertEqual(summary['scores']['correctness'], 65.0)  # mean of 50% and 80%

    def test_correctness_without_tests_is_the_acceptance_rate(self):
        summary = summarize([row(), row(), row(), row(status='FAILED')])
        self.assertIsNone(summary['correctness']['testPassRate'])
        self.assertEqual(summary['scores']['correctness'], 75.0)

    def test_quality_uses_review_verdicts_and_first_try_acceptance(self):
        summary = summarize([row(review=REVIEW_OK), row(status='FAILED', review=REVIEW_BAD),
                             row(attempt=2, review=REVIEW_OK), row(status='FAILED', review={'status': 'error'})])
        quality = summary['quality']
        self.assertEqual((quality['reviewsApproved'], quality['reviewsRejected'], quality['reviewErrors']), (2, 1, 1))
        self.assertAlmostEqual(quality['reviewApprovalRate'], 0.6667)
        self.assertAlmostEqual(quality['issuesPerReview'], 0.67)
        self.assertAlmostEqual(quality['firstTryRate'], 0.3333)  # 1 of the 3 first attempts was accepted
        self.assertEqual(summary['scores']['quality'], 50.0)

    def test_quality_without_reviews_is_first_try_acceptance(self):
        summary = summarize([row(), row(status='FAILED'), row(attempt=2)])
        self.assertIsNone(summary['quality']['reviewApprovalRate'])
        self.assertEqual(summary['scores']['quality'], 50.0)

    def test_speed_is_median_tokens_per_second_of_accepted_attempts(self):
        summary = summarize([row(duration=10, tokens=100), row(duration=10, tokens=300),
                             row(duration=2, tokens=200, generation=4),      # generation time is preferred
                             row(duration=1, tokens=10),                      # too few tokens to time
                             row(status='FAILED', duration=1, tokens=900)])   # failures are not timed
        self.assertEqual(summary['speed']['tokensPerSecond'], 30.0)  # median of 10, 30, 50
        self.assertEqual(summary['speed']['speedSamples'], 3)
        self.assertEqual(summary['speed']['medianDurationS'], 6.0)
        self.assertEqual(summary['scores']['speed'], 100.0)  # capped at 20 tokens/s = 100

    def test_slow_agent_scores_on_fr9_scale(self):
        self.assertEqual(summarize([row(duration=20, tokens=100)])['scores']['speed'], 25.0)  # 5 tok/s

    def test_overall_is_the_mean_of_available_scores(self):
        summary = summarize([row(duration=20, tokens=100)] * 5)
        self.assertEqual(summary['scores'], {'correctness': 100.0, 'quality': 100.0, 'speed': 25.0, 'overall': 75.0})
        self.assertFalse(summary['smallSample'])

    def test_malformed_stored_results_are_ignored(self):
        summary = summarize([row(duration='fast', tokens=True, cases='all', review=['approved'])])
        self.assertEqual((summary['speed']['tokensPerSecond'], summary['correctness']['tests']), (None, 0))
        self.assertEqual(summary['quality']['reviewErrors'], 0)


class RankingTests(SimpleTestCase):
    def agent(self, name, correctness=None, quality=None, speed=None, overall=None, small=False):
        return {'name': name, 'smallSample': small,
                'scores': {'correctness': correctness, 'quality': quality, 'speed': speed, 'overall': overall}}

    def test_best_per_dimension_and_ties_share_it(self):
        rows = mark_best([self.agent('A', 90, 60, 40, 63), self.agent('B', 90, 80, 30, 67)])
        self.assertEqual(rows[0]['best'], ['correctness', 'speed'])
        self.assertEqual(rows[1]['best'], ['correctness', 'quality', 'overall'])

    def test_small_samples_cannot_be_best_while_others_have_enough(self):
        rows = mark_best([self.agent('Lucky', speed=100, small=True), self.agent('Steady', speed=60)])
        self.assertEqual((rows[0]['best'], rows[1]['best']), ([], ['speed']))

    def test_small_samples_can_be_best_when_nobody_has_enough(self):
        rows = mark_best([self.agent('A', speed=100, small=True), self.agent('B', speed=60, small=True)])
        self.assertEqual(rows[0]['best'], ['speed'])

    def test_ranking_puts_agents_without_scores_last(self):
        rows = ranked([self.agent('new'), self.agent('b', overall=50), self.agent('a', overall=80)])
        self.assertEqual([r['name'] for r in rows], ['a', 'b', 'new'])


@override_settings(WORKSPACE_ALLOW_LOCAL_ACCESS=True)
class ComparisonApiTests(TestCase):
    def setUp(self):
        self.model = AIModel.objects.create(ollama_name='qwen2.5:3b')
        self.fast = self.agent('Fast')
        self.careful = self.agent('Careful')
        save_scores(self.fast, BENCHMARK)
        self.master = Agent.objects.create(name='Master', role='MASTER')

    def agent(self, name):
        return Agent.objects.create(name=name, ai_model=self.model, context_window=8192, status='IDLE',
                                    last_heartbeat=timezone.now())

    def attempt(self, agent, status='COMPLETED', attempt=1, task_type='BACKEND', duration=10.0, tokens=200,
                report=None, task=None, completed_at=None):
        task = task or Task.objects.create(title='t', type=task_type, status=status, assigned_agent=agent,
                                           attempts=attempt)
        result = {'duration_s': duration, 'output_tokens': tokens, 'generation_duration_s': duration,
                  'output': 'x' * 50}
        if report is not None:
            result['testReport'] = report
        return WorkerTaskResult.objects.create(
            task=task, agent=agent, attempt=attempt, status=status, model_name='m', prompt='p', context_window=8192,
            result=result, deadline=timezone.now(), completed_at=completed_at or timezone.now())

    def get(self, query=''):
        response = Client().get(f'/api/agents/comparison/{query}')
        self.assertEqual(response.status_code, 200, response.content)
        return {row['name']: row for row in response.json()['data']['agents']}

    def test_compares_every_specialist_on_all_three_dimensions(self):
        for _ in range(5):
            self.attempt(self.fast, duration=5, tokens=200)  # 40 tok/s, never tested
        for _ in range(5):
            self.attempt(self.careful, duration=20, tokens=200,
                         report={'cases': passed(2), 'review': REVIEW_OK})  # 10 tok/s
        rows = self.get()
        self.assertEqual(set(rows), {'Fast', 'Careful'})  # the master is not compared
        self.assertEqual(rows['Fast']['scores']['speed'], 100.0)
        self.assertEqual(rows['Careful']['scores']['speed'], 50.0)
        self.assertEqual(rows['Careful']['quality']['reviewsApproved'], 5)
        self.assertEqual(rows['Careful']['correctness']['testsPassed'], 10)
        self.assertIn('speed', rows['Fast']['best'])
        self.assertEqual(rows['Fast']['benchmark'], BENCHMARK)
        self.assertIsNone(rows['Careful']['benchmark'])
        self.assertEqual((rows['Fast']['modelName'], rows['Fast']['online']), ('qwen2.5:3b', True))

    def test_period_filter(self):
        self.attempt(self.fast, completed_at=timezone.now() - timedelta(days=10))
        self.attempt(self.fast)
        self.assertEqual(self.get('?days=7')['Fast']['correctness']['finished'], 1)
        self.assertEqual(self.get('?days=30')['Fast']['correctness']['finished'], 2)
        self.assertEqual(self.get('?days=all')['Fast']['correctness']['finished'], 2)

    def test_task_type_filter(self):
        self.attempt(self.fast, task_type='BACKEND')
        self.attempt(self.fast, status='FAILED', task_type='FRONTEND')
        self.assertEqual(self.get('?type=backend')['Fast']['correctness']['acceptanceRate'], 1.0)
        self.assertEqual(self.get('?type=FRONTEND')['Fast']['correctness']['acceptanceRate'], 0.0)

    def test_running_attempts_and_benchmark_tasks_are_left_out(self):
        self.attempt(self.fast, status='RUNNING')
        run = BenchmarkRun.objects.create(agent=self.fast, model_name='m')
        case = Task.objects.create(title='benchmark case', status='FAILED')
        BenchmarkCase.objects.create(run=run, task=case, metric='coding', case_id='add')
        self.attempt(self.fast, status='FAILED', task=case)
        self.assertEqual(self.get()['Fast']['correctness']['finished'], 0)

    def test_standalone_tested_tasks_count_for_their_agent(self):
        Task.objects.create(title='solve', status='FAILED', assigned_agent=self.careful, attempts=1,
                            test_cases=[{'input': 1, 'expected': 2}],
                            test_result={'attempt': 1, 'status': 'failed', 'cases': [{'status': 'failed'}],
                                         'review': REVIEW_BAD})
        careful = self.get()['Careful']
        self.assertEqual((careful['correctness']['finished'], careful['quality']['reviewsRejected']), (1, 1))
        self.assertEqual(careful['correctness']['testPassRate'], 0.0)

    def test_invalid_filters_are_rejected(self):
        self.assertEqual(Client().get('/api/agents/comparison/?days=3').status_code, 400)
        self.assertEqual(Client().get('/api/agents/comparison/?type=COOKING').status_code, 400)

    def test_query_count_does_not_grow_with_attempts(self):
        for _ in range(3):
            self.attempt(self.fast)
        with self.assertNumQueries(4):  # agents, attempts (selected JSON keys only), standalone tasks, benchmark
            comparison(days=30)

    @override_settings(WORKSPACE_ALLOW_LOCAL_ACCESS=False)
    def test_requires_workspace_access(self):
        self.assertEqual(Client().get('/api/agents/comparison/').status_code, 403)

    def test_dashboard_is_in_the_workspace_page(self):
        page = Client().get('/').content.decode()
        self.assertIn('id="dashboardBtn"', page)
        self.assertIn('id="dashboardDialog"', page)
