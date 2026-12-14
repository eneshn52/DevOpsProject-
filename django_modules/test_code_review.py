import io
import json
from unittest import TestCase
from unittest.mock import patch

from django.test import override_settings

from django_modules.task_execution import sign_job
from worker.code_review import review_code
from worker.task_runner import generate


class ReviewTests(TestCase):
    def call(self, response=None, status='passed', error=None):
        report = {'source': 'def solve(x): return x', 'status': status, 'cases': [{'detail': '2'}]}
        task = {'instructions': 'Double an integer'}
        with patch('worker.code_review.urllib.request.urlopen', side_effect=error,
                   return_value=io.BytesIO(json.dumps({'response': response}).encode())) as post:
            result = review_code({'ollama_url': 'http://localhost', 'review_model': 'reviewer'}, 'coder', task, report)
        body = json.loads(post.call_args.args[0].data)
        self.assertEqual(body['model'], 'reviewer')
        self.assertEqual(json.loads(body['prompt']), {'task': task, 'execution': report})
        return result

    def test_approval_preserves_verdict_and_reviewer(self):
        verdict = dict(status='approved', comments=['Returning x preserves the integer.'], issues=[],
                       improvements=[], rejectionReasons=[])
        self.assertEqual(self.call(json.dumps(verdict)), dict(verdict, model='reviewer'))

    def test_failed_tests_override_approval(self):
        verdict = dict(status='approved', comments=['Looks good.'], issues=[],
                       improvements=[], rejectionReasons=[])
        result = self.call(json.dumps(verdict), 'failed')
        self.assertEqual(result['status'], 'rejected')
        self.assertIn('FR-21 reported failed', result['rejectionReasons'])

    rejection = dict(status='rejected', comments=['For x=2 this returns 2 instead of 4.'],
                     issues=['Identity function'], improvements=['Return 2 * x.'],
                     rejectionReasons=['Returning x does not double the input.'])

    def test_rejection_preserves_comments_and_reasons(self):
        self.assertEqual(self.call(json.dumps(self.rejection)), dict(self.rejection, model='reviewer'))

    @override_settings(FR16_WORKER_TOKENS={'1': 'test-token'})
    def test_rejection_fails_attempt_even_when_examples_pass(self):
        job = sign_job(dict(attempt=1, lease='lease', model='coder', context_window=4096,
                            prompt='Double an integer', options={}, timeout_s=30,
                            testTask={'testCases': [{'input': 0, 'expected': 0}]}), 1)
        config = dict(shared_token='test-token', ollama_key='', ollama_url='http://localhost',
                      review_model='reviewer', run_tests=True)
        responses = [
            {'models': [{'name': 'coder:latest', 'digest': 'fixture'}]},
            {'done': True, 'response': 'def solve(x): return x'},
            {'response': json.dumps(self.rejection)},
        ]
        with patch('worker.task_runner.urllib.request.urlopen',
                   side_effect=[io.BytesIO(json.dumps(item).encode()) for item in responses]), \
                patch('worker.code_tests.test_code', return_value={'status': 'passed'}):
            result = generate(job, config)
        self.assertEqual(result['testReport']['status'], 'passed')
        self.assertEqual(result['testReport']['review'], dict(self.rejection, model='reviewer'))
        self.assertEqual(result['status'], 'FAILED')
        self.assertIn('review', result['error'])

    def test_invalid_verdict_preserves_partial_provider_usage(self):
        calls = []
        envelope = {'response': 'malformed', 'eval_count': 0}
        with patch('worker.code_review.urllib.request.urlopen', return_value=io.BytesIO(json.dumps(envelope).encode())):
            review = review_code({'ollama_url': 'http://localhost'}, 'coder', {}, {'source': 'code'}, calls)
        self.assertEqual(review['status'], 'error')
        self.assertEqual(calls, [dict(kind='review', completion_tokens=0, prompt_tokens=None)])

    def test_malformed_output_fails_closed(self):
        for response in ('malformed', '{}', 'null', '{"status":"approved"}',
                         json.dumps(dict(self.rejection, comments=[' '])),
                         json.dumps(dict(self.rejection, status='approved'))):
            with self.subTest(response=response):
                result = self.call(response)
                self.assertEqual(result['status'], 'error')
                self.assertTrue(result['rejectionReasons'])

    def test_timeout_and_connection_failure_fail_closed(self):
        for error in (TimeoutError('timed out'), ConnectionError('offline')):
            with self.subTest(error=error):
                result = self.call(error=error)
                self.assertEqual(result['status'], 'error')
                self.assertIn(str(error), result['comments'][0])
                self.assertEqual(result['rejectionReasons'], result['comments'])
