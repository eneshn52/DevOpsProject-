"""Tests for the master repair step of the final check (master_repair.py, final_check.py)."""
import importlib.util
import json
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, override_settings

from . import master_repair
from .final_check import fixed_checks, merged_files, next_round, repair_candidates, run_check
from .master_repair import related_files, related_paths, repair_verdict
from .models import AIModel, Agent, CodeArtifact, Project, ProjectIntegration, Task, TaskDependency, TaskPlan
from .test_cross_file_checks import APP_JS, BACKEND, GOOD, GUARDED_JS, INDEX, SEARCH, SHARED_JS, TEST_API, shared

BAD_JS = APP_JS.replace("getElementById('recent-list')", "getElementById('recentBooks')").replace('data.books.forEach', 'data.items.forEach')
BAD_TEST = TEST_API.replace('from backend.app import app, init_db', 'from backend.app import create_app, init_db')


def targeted(path, contents):
    return [text for other, text in fixed_checks(contents) if other == path]


class VerdictTests(SimpleTestCase):
    def setUp(self):
        self.contents = dict(GOOD, **{'frontend/app.js': BAD_JS})
        self.targeted = targeted('frontend/app.js', self.contents)

    def verdict(self, new, path='frontend/app.js', contents=None, wanted=None):
        contents = contents or self.contents
        return repair_verdict(path, new, contents, fixed_checks, self.targeted if wanted is None else wanted)

    def test_the_fixed_checks_see_both_mismatches(self):
        self.assertEqual(len(self.targeted), 2)
        self.assertTrue(any('recentBooks' in text for text in self.targeted))
        self.assertTrue(any('items' in text for text in self.targeted))

    def test_a_real_repair_is_accepted(self):
        self.assertIsNone(self.verdict(APP_JS))

    def test_useless_answers_are_refused(self):
        self.assertEqual(self.verdict('   \n'), 'the answer was empty')
        self.assertEqual(self.verdict(BAD_JS + '\n'), 'the answer changed nothing')
        self.assertEqual(self.verdict('a\x00b'), 'the answer was not a usable text file')
        self.assertIn('much shorter', self.verdict(APP_JS[:150]))

    def test_a_repair_that_leaves_the_problem_is_refused(self):
        half = BAD_JS.replace('data.items.forEach', 'data.books.forEach')   # the id is still wrong
        self.assertEqual(self.verdict(half), 'the problem was still there after the repair')

    def test_a_partly_repaired_problem_is_refused(self):
        two = self.contents['frontend/app.js'].replace("getElementById('result-count')", "getElementById('resultCount')")
        contents = dict(self.contents, **{'frontend/app.js': two})
        wanted = targeted('frontend/app.js', contents)                      # one text names both wrong ids
        one_fixed = two.replace("getElementById('recentBooks')", "getElementById('recent-list')").replace('data.items', 'data.books')
        self.assertIn('the repaired file still has a problem', self.verdict(one_fixed, contents=contents, wanted=wanted))

    def test_a_repair_that_breaks_something_else_is_refused(self):
        broken = APP_JS.replace("fetch('/api/books/recent')", "fetch('/api/latest')")   # fixes the names, breaks a call
        self.assertIn('the repaired file still has a problem', self.verdict(broken))
        # a backend repair that drops a name the test imports is caught in the other file
        contents = dict(GOOD)
        renamed = BACKEND.replace('def init_db():', 'def setup_db():').replace('    init_db()\n', '    setup_db()\n')
        self.assertIn('caused a new problem in tests/test_api.py', self.verdict(renamed, 'backend/app.py', contents, wanted=[]))

    def test_a_shared_script_is_repaired_only_when_every_page_can_run_it(self):
        contents = shared()
        wanted = targeted('frontend/app.js', contents)
        self.assertEqual(len(wanted), 1)
        half = SHARED_JS.replace("  form.addEventListener('submit', async (event) => {", "  if (form) form.addEventListener('submit', async (event) => {")
        self.assertIn('the repaired file still has a problem', self.verdict(half, contents=contents, wanted=wanted))
        self.assertIsNone(self.verdict(GUARDED_JS, contents=contents, wanted=wanted))

    def test_python_must_still_compile(self):
        contents = dict(GOOD, **{'tests/test_api.py': BAD_TEST})
        wanted = targeted('tests/test_api.py', contents)
        self.assertIn('does not compile', self.verdict(TEST_API + 'def broken(:\n', 'tests/test_api.py', contents, wanted))
        self.assertIsNone(self.verdict(TEST_API, 'tests/test_api.py', contents, wanted))

    def test_related_files_are_the_ones_the_file_must_agree_with(self):
        self.assertEqual(related_paths('frontend/app.js', GOOD), ['frontend/index.html', 'frontend/search.html', 'backend/app.py'])
        self.assertEqual(related_paths('frontend/search.html', GOOD), ['frontend/app.js', 'backend/app.py'])
        self.assertEqual(related_paths('tests/test_api.py', GOOD), ['backend/app.py'])
        self.assertEqual(related_paths('backend/app.py', GOOD), [])
        cut = related_files('tests/test_api.py', dict(GOOD, **{'backend/app.py': 'x = 1\n' * 5000}), budget=3000)
        self.assertTrue(cut['backend/app.py'].endswith('... (cut)'))
        self.assertLess(len(cut['backend/app.py']), 3100)


@override_settings(WORKSPACE_ALLOW_LOCAL_ACCESS=True, GENERATED_RUN=False, GENERATED_REPO_DIR='', FINAL_CHECK_MAX_ROUNDS=3,
                   MASTER_REPAIR='checks', MASTER_REPAIR_MAX=3, MASTER_REPAIR_FILE_CHARS=12000)
class MasterRepairTests(TestCase):
    def setUp(self):
        self.project = Project.objects.create(name='Library', requirements_text='Files: backend/app.py, frontend/index.html, '
                                              'frontend/search.html, frontend/app.js, tests/test_api.py.')
        self.plan = TaskPlan.objects.create(project=self.project, request_text='Build', title='Library', status='READY',
                                            model_name='m', agent_name='Master')
        self.master = Agent.objects.create(name='Master', role='MASTER', ai_model=AIModel.objects.create(ollama_name='lead:20b'))
        self.contract = self.task('contract', 'REQUIREMENTS', {'docs/contracts/contract.md': '# Contract\n'})
        self.backend = self.task('backend', 'BACKEND', {'backend/app.py': BACKEND}, [self.contract])
        self.pages = self.task('pages', 'FRONTEND', {'frontend/index.html': INDEX, 'frontend/search.html': SEARCH}, [self.contract])
        self.script = self.task('script', 'FRONTEND', {'frontend/app.js': BAD_JS}, [self.contract])
        self.tests = self.task('tests', 'TESTING', {'tests/test_api.py': BAD_TEST}, [self.contract])

    def task(self, key, kind, files, depends=()):
        task = Task.objects.create(project=self.project, plan=self.plan, plan_key=key, title=f'Build the {key}',
                                   type=kind, status='COMPLETED', instructions='x', expected_output='y', attempts=1)
        for parent in depends:
            TaskDependency.objects.create(task=task, depends_on=parent)
        CodeArtifact.objects.create(task=task, attempt=1, files={
            'files': [{'path': path, 'content': content} for path, content in files.items()]})
        return task

    def check(self, repairs, review=None, **kwargs):
        """Run one round with a fake master model. repairs: {path: text the model returns for that file}."""
        review = review or {'problems': [], 'missing': []}
        self.repair_requests = []

        def repair_model(model, endpoint, messages, response_format=None, num_ctx=None):
            request = json.loads(messages[1]['content'])
            self.repair_requests.append(request)
            answer = repairs.get(request['path'])
            if isinstance(answer, Exception):
                raise answer
            return answer if isinstance(answer, str) and answer.startswith('RAW:') else json.dumps(
                {'content': answer or '', 'changes': f'Used the names of the other files in {request["path"]}.'})
        with patch('django_modules.final_check.call_model', return_value=json.dumps(review)), \
                patch('django_modules.master_repair.call_model', side_effect=repair_model), \
                self.captureOnCommitCallbacks(execute=True):
            return run_check(self.plan, **kwargs)

    def keys(self):
        return sorted(self.plan.tasks.filter(plan_key__startswith='FIX').values_list('plan_key', flat=True))

    def test_master_repairs_both_files_and_no_worker_is_needed(self):
        result = self.check({'frontend/app.js': APP_JS, 'tests/test_api.py': TEST_API})
        self.assertEqual([(row['path'], row['accepted']) for row in result['repairs']],
                         [('tests/test_api.py', True), ('frontend/app.js', True)])
        self.assertEqual(result['created'], [])
        self.assertEqual(self.keys(), ['FIX1-M1', 'FIX1-M2'])
        self.assertIn('the master repaired 2 file(s) itself', result['message'])
        self.assertIn('integrated again now', result['message'])
        files = merged_files(self.plan)[1]
        self.assertEqual(files['frontend/app.js']['content'], APP_JS)
        self.assertEqual(files['tests/test_api.py']['content'], TEST_API)
        self.assertEqual(fixed_checks({path: entry['content'] for path, entry in files.items()}), [])

    def test_a_repair_is_a_completed_task_with_an_artifact_by_the_master(self):
        self.check({'frontend/app.js': APP_JS, 'tests/test_api.py': TEST_API})
        task = self.plan.tasks.get(title='Repair frontend/app.js (master)')
        self.assertEqual((task.status, task.type, task.attempts, task.assigned_agent, task.expected_output),
                         ('COMPLETED', 'FRONTEND', 1, None, 'frontend/app.js'))
        self.assertEqual(set(task.dependencies.values_list('depends_on_id', flat=True)), {self.script.pk})
        self.assertEqual(len(task.acceptance_criteria), 2)
        artifact = task.artifacts.get()
        self.assertEqual((artifact.agent, artifact.files['files']), (self.master, [{'path': 'frontend/app.js', 'content': APP_JS}]))
        self.assertIn('master model', artifact.notes)
        self.assertEqual(self.plan.tasks.get(title='Repair tests/test_api.py (master)').type, 'TESTING')

    def test_the_plan_is_integrated_again_with_the_repairs_and_without_conflicts(self):
        self.check({'frontend/app.js': APP_JS, 'tests/test_api.py': TEST_API})
        integration = ProjectIntegration.objects.filter(plan=self.plan).order_by('-pk').first()
        self.assertIsNotNone(integration)  # triggered by the repairs themselves
        self.assertNotEqual(integration.status, 'RUNNING')
        self.assertEqual(integration.conflicts, [])
        merged = {item['path']: item['task'] for item in integration.files}
        self.assertEqual((merged['frontend/app.js'], merged['tests/test_api.py']), ('FIX1-M2', 'FIX1-M1'))
        self.assertEqual(self.check({})['message'], 'No problems were found.')
        self.assertEqual(next_round(self.plan), 2)  # a round of master repairs counts as a round

    def test_the_model_is_given_the_file_its_problems_and_the_files_it_must_agree_with(self):
        self.check({'frontend/app.js': APP_JS, 'tests/test_api.py': TEST_API})
        request = next(item for item in self.repair_requests if item['path'] == 'frontend/app.js')
        self.assertEqual(request['file'], BAD_JS)
        self.assertEqual(list(request['relatedFiles']), ['frontend/index.html', 'frontend/search.html', 'backend/app.py'])
        self.assertEqual(len(request['problems']), 2)
        self.assertTrue(request['requirements'].startswith('Files: backend/app.py'))

    def test_a_test_is_repaired_to_follow_the_backend(self):
        bad_backend = BACKEND.replace("'books': [dict(row)", "'items': [dict(row)")
        self.backend.artifacts.update(files={'files': [{'path': 'backend/app.py', 'content': bad_backend}]})
        self.script.artifacts.update(files={'files': [{'path': 'frontend/app.js', 'content': APP_JS}]})
        self.tests.artifacts.update(files={'files': [{'path': 'tests/test_api.py', 'content': BAD_TEST}]})
        result = self.check({'tests/test_api.py': TEST_API.replace("data['books']", "data['items']")})
        self.assertEqual([(row['path'], row['accepted']) for row in result['repairs']], [('tests/test_api.py', True)])

    def test_a_refused_repair_goes_to_a_worker_with_the_reason(self):
        result = self.check({'frontend/app.js': BAD_JS.replace('data.items.forEach', 'data.books.forEach'),
                             'tests/test_api.py': TEST_API})
        by_path = {row['path']: row for row in result['repairs']}
        self.assertTrue(by_path['tests/test_api.py']['accepted'])
        self.assertEqual((by_path['frontend/app.js']['accepted'], by_path['frontend/app.js']['reason']),
                         (False, 'the problem was still there after the repair'))
        self.assertEqual([item['title'] for item in result['created']], ['Fix frontend/app.js'])
        fix = self.plan.tasks.get(title='Fix frontend/app.js')
        self.assertEqual(fix.status, 'PENDING')
        self.assertIn("master's own repair was refused: the problem was still there", fix.acceptance_criteria[-1])
        self.assertEqual(self.keys(), ['FIX1-1', 'FIX1-M1'])
        self.assertIn('the master repaired 1 file(s) itself and 1 task(s) were handed to the workers', result['message'])
        self.assertIn('when they finish', result['message'])
        self.assertFalse(ProjectIntegration.objects.filter(plan=self.plan).exists())  # waits for the worker's task
        self.assertEqual(merged_files(self.plan)[1]['frontend/app.js']['content'], BAD_JS)

    def test_bad_answers_and_an_unreachable_model_fall_back_to_workers(self):
        from .workspace_api import APIError
        result = self.check({'frontend/app.js': 'RAW:this is not json', 'tests/test_api.py': APIError('Could not reach the model.', 502)})
        self.assertEqual([row['accepted'] for row in result['repairs']], [False, False])
        self.assertEqual([row['tried'] for row in result['repairs']], [False, False])
        self.assertEqual(sorted(item['title'] for item in result['created']), ['Fix frontend/app.js', 'Fix tests/test_api.py'])
        fix = self.plan.tasks.get(title='Fix tests/test_api.py')
        self.assertFalse(any('refused' in text for text in fix.acceptance_criteria))  # nothing was tried, nothing to tell
        self.assertEqual(self.keys(), ['FIX1-1', 'FIX1-2'])

    def test_generated_tests_that_passed_must_still_pass(self):
        runs = []

        def run_tests(plan, contents=None):
            runs.append(contents)
            passed = contents is None
            return {'ran': True, 'passed': passed, 'output': '1 failed' if not passed else '2 passed', 'missingModule': None,
                    'message': 'All generated tests passed.' if passed else 'Some generated tests failed.'}
        result = self.check({'frontend/app.js': APP_JS, 'tests/test_api.py': TEST_API}, run_tests=run_tests)
        self.assertEqual(len(runs), 2)
        self.assertEqual(runs[1]['frontend/app.js'], APP_JS)  # the second run was on the repaired files
        self.assertEqual([row['accepted'] for row in result['repairs']], [False, False])
        self.assertIn('passed before the repairs and failed with them', result['repairs'][0]['reason'])
        self.assertEqual(result['testsAfterRepair']['passed'], False)
        self.assertEqual(self.keys(), ['FIX1-1', 'FIX1-2'])
        self.assertEqual(merged_files(self.plan)[1]['frontend/app.js']['content'], BAD_JS)

    @skipUnless(importlib.util.find_spec('flask'), 'Flask is not installed')
    def test_real_generated_tests_are_run_again_on_the_repaired_files(self):
        from .project_run import run_tests
        self.tests.artifacts.update(files={'files': [{'path': 'tests/test_api.py', 'content': TEST_API}]})  # tests are fine
        with TemporaryDirectory() as folder, override_settings(GENERATED_RUN=True, GENERATED_RUN_DIR=folder):
            result = self.check({'frontend/app.js': APP_JS}, run_tests=run_tests)
        self.assertTrue(result['tests']['passed'], result['tests']['output'])
        self.assertEqual([(row['path'], row['accepted']) for row in result['repairs']], [('frontend/app.js', True)])
        self.assertEqual(result['testsAfterRepair'], {'passed': True, 'message': 'All generated tests passed.'})
        self.assertEqual(result['created'], [])

    def test_tests_are_not_run_twice_when_they_already_failed(self):
        runs = []

        def run_tests(plan, contents=None):
            runs.append(contents)
            return {'ran': True, 'passed': False, 'output': 'ImportError: cannot import name create_app', 'missingModule': None,
                    'message': 'Some generated tests failed.'}
        result = self.check({'frontend/app.js': APP_JS, 'tests/test_api.py': TEST_API}, run_tests=run_tests)
        self.assertEqual(len(runs), 1)
        self.assertEqual([row['accepted'] for row in result['repairs']], [True, True])
        self.assertNotIn('testsAfterRepair', result)

    def test_modes_and_limits(self):
        contents = {path: entry['content'] for path, entry in merged_files(self.plan)[1].items()}
        problems = {'tests/test_api.py': ['a'], 'frontend/app.js': ['b'], 'backend/app.py': ['c']}
        sources = {'tests/test_api.py': ['check'], 'frontend/app.js': ['check'], 'backend/app.py': ['master']}
        self.assertEqual(repair_candidates(problems, sources, contents), ['tests/test_api.py', 'frontend/app.js'])
        with override_settings(MASTER_REPAIR='all'):
            self.assertEqual(repair_candidates(problems, sources, contents), ['tests/test_api.py', 'frontend/app.js', 'backend/app.py'])
        with override_settings(MASTER_REPAIR='off'):
            self.assertEqual(repair_candidates(problems, sources, contents), [])
        with override_settings(MASTER_REPAIR_MAX=1):
            self.assertEqual(repair_candidates(problems, sources, contents), ['tests/test_api.py'])
        with override_settings(MASTER_REPAIR_FILE_CHARS=100):
            self.assertEqual(repair_candidates(problems, sources, contents), [])
        with override_settings(MASTER_REPAIR='nonsense'):
            self.assertEqual(repair_candidates(problems, sources, contents), [])

    def test_off_mode_behaves_as_before(self):
        with override_settings(MASTER_REPAIR='off'):
            result = self.check({'frontend/app.js': APP_JS, 'tests/test_api.py': TEST_API})
        self.assertEqual(result['repairs'], [])
        self.assertEqual(self.repair_requests, [])
        self.assertEqual(self.keys(), ['FIX1-1', 'FIX1-2'])

    def test_all_mode_also_repairs_what_the_review_found(self):
        review = {'problems': [{'path': 'backend/app.py', 'problem': 'The duplicate message must read "This book already exists."'}],
                  'missing': []}
        fixed_backend = BACKEND.replace("error='Book name cannot be empty.'", "error='This book already exists.'")
        with override_settings(MASTER_REPAIR='all'):
            result = self.check({'frontend/app.js': APP_JS, 'tests/test_api.py': TEST_API, 'backend/app.py': fixed_backend}, review=review)
        self.assertEqual({row['path']: row['accepted'] for row in result['repairs']},
                         {'tests/test_api.py': True, 'frontend/app.js': True, 'backend/app.py': True})
        self.assertEqual(result['created'], [])
        self.assertEqual(merged_files(self.plan)[1]['backend/app.py']['content'], fixed_backend)

    def test_review_findings_stay_with_workers_in_the_default_mode(self):
        review = {'problems': [{'path': 'backend/app.py', 'problem': 'POST must answer 201.'}], 'missing': []}
        result = self.check({'frontend/app.js': APP_JS, 'tests/test_api.py': TEST_API}, review=review)
        self.assertEqual([item['title'] for item in result['created']], ['Fix backend/app.py'])
        self.assertEqual(len([row for row in result['repairs'] if row['accepted']]), 2)

    def test_endpoint_answer_and_page_text(self):
        from django.contrib.staticfiles import finders
        with patch('django_modules.final_check.call_model', return_value=json.dumps({'problems': [], 'missing': []})), \
                patch('django_modules.master_repair.call_model', return_value=json.dumps({'content': APP_JS, 'changes': 'ids'})):
            response = self.client.post(f'/api/projects/{self.project.pk}/plans/{self.plan.pk}/check/', '{}', content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()['data']
        self.assertEqual({row['path']: row['accepted'] for row in data['repairs']}, {'tests/test_api.py': False, 'frontend/app.js': True})
        source = open(finders.find('workspace/workspace.js'), encoding='utf-8').read()
        for text in ('Repaired by the master', 'Master repair not used for', "Tests with the master's repairs"):
            self.assertIn(text, source)
