"""Tests for the final check (final_check.py): verify the whole project and hand out fix tasks."""
import json
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, override_settings

from .final_check import (clean_review, expected_paths, merged_files, route_matches, route_problems, run_check,
                          syntax_problems, type_for)
from .models import AIModel, Agent, CodeArtifact, Project, Task, TaskDependency, TaskPlan
from .workspace_api import APIError

REQUIREMENTS = ('The app is started with: python backend/app.py\n'
                'Files: frontend/index.html, frontend/search.html, backend/app.py, tests/test_api.py. '
                'The database file is backend/database/books.db.')
BACKEND = "from flask import Flask\napp = Flask(__name__)\n@app.route('/api/books', methods=['GET'])\ndef books():\n    return []\n"


class PureFunctionTests(SimpleTestCase):
    def test_paths_named_in_the_requirements_are_expected_once_without_data_files(self):
        self.assertEqual(expected_paths(REQUIREMENTS + ' Again backend/app.py.'),
                         ['backend/app.py', 'frontend/index.html', 'frontend/search.html', 'tests/test_api.py'])
        self.assertEqual(expected_paths('See http://example.com/backend/x.py and the word backend.'), [])

    def test_task_type_follows_the_folder_rules(self):
        self.assertEqual([type_for(path) for path in ('backend/app.py', 'backend/database/schema.sql', 'frontend/a.js',
                                                      'tests/test_api.py', 'docs/guide.md')],
                         ['BACKEND', 'DATABASE', 'FRONTEND', 'TESTING', 'DOCUMENTATION'])

    def test_python_files_that_do_not_compile_are_reported(self):
        found = syntax_problems({'backend/app.py': 'def broken(:\n    pass\n', 'backend/ok.py': 'x = 1\n',
                                 'frontend/app.js': 'not python ((('})
        self.assertEqual([path for path, _ in found], ['backend/app.py'])
        self.assertIn('line 1', found[0][1])

    def test_pages_must_call_addresses_the_backend_has(self):
        self.assertTrue(route_matches('/api/books/<int:id>', '/api/books/7'))
        self.assertFalse(route_matches('/api/books', '/api/books/recent'))
        files = {'backend/app.py': BACKEND, 'frontend/app.js': "fetch('/api/book'); fetch(`/api/books?search=${q}`);"}
        found = route_problems(files)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0][0], 'frontend/app.js')
        self.assertIn('/api/book,', found[0][1])
        self.assertEqual(route_problems({'frontend/app.js': "fetch('/api/x')"}), [])  # no backend routes known

    def test_only_usable_parts_of_the_models_answer_are_kept(self):
        contents = {'backend/app.py': BACKEND}
        answer = json.dumps({'problems': [{'path': 'backend/app.py', 'problem': ' No POST route. '},
                                          {'path': 'backend/nothing.py', 'problem': 'Not a file.'},
                                          {'path': 'backend/app.py', 'problem': ''}],
                             'missing': [{'path': 'frontend/search.html', 'purpose': 'Search page'},
                                         {'path': '../etc/passwd', 'purpose': 'x'}, {'path': 'backend/app.py', 'purpose': 'exists'},
                                         {'path': 'backend/database/books.db', 'purpose': 'data'}]})
        self.assertEqual(clean_review(answer, contents),
                         ([('backend/app.py', 'No POST route.')], [('frontend/search.html', 'Search page')]))
        self.assertEqual(clean_review('not json', contents), ([], []))
        self.assertEqual(clean_review('[1]', contents), ([], []))


@override_settings(WORKSPACE_ALLOW_LOCAL_ACCESS=True, GENERATED_RUN=False, FINAL_CHECK_MAX_ROUNDS=2, MASTER_REPAIR='off')
class FinalCheckTests(TestCase):
    def setUp(self):
        self.project = Project.objects.create(name='Library', requirements_text=REQUIREMENTS)
        self.plan = TaskPlan.objects.create(project=self.project, request_text='Build', title='Library', status='READY',
                                            model_name='m', agent_name='Master')
        self.contract = self.task('contract', 'REQUIREMENTS', {'docs/contracts/contract.md': '# Contract\n'})
        self.backend = self.task('backend', 'BACKEND', {'backend/app.py': BACKEND}, [self.contract])
        self.frontend = self.task('frontend', 'FRONTEND', {'frontend/index.html': "<script>fetch('/api/book')</script>"},
                                  [self.contract])
        self.tests = self.task('tests', 'TESTING', {'tests/test_api.py': 'def test_ok():\n    assert True\n'}, [self.contract])

    def task(self, key, kind, files, depends=(), status='COMPLETED'):
        task = Task.objects.create(project=self.project, plan=self.plan, plan_key=key, title=f'Build the {key}',
                                   type=kind, status=status, instructions='x', expected_output='y')
        for parent in depends:
            TaskDependency.objects.create(task=task, depends_on=parent)
        if files:
            CodeArtifact.objects.create(task=task, attempt=1, files={
                'files': [{'path': path, 'content': content} for path, content in files.items()]})
        return task

    def created(self):
        return {task.title: task for task in self.plan.tasks.filter(plan_key__startswith='FIX')}

    def test_missing_files_and_wrong_calls_become_tasks_even_without_a_master_model(self):
        result = run_check(self.plan)
        self.assertEqual(result['round'], 1)
        self.assertIn('not available', result['review'])  # no master agent is configured in this test
        tasks = self.created()
        self.assertEqual(sorted(tasks), ['Create frontend/search.html', 'Fix frontend/index.html'])
        fix, create = tasks['Fix frontend/index.html'], tasks['Create frontend/search.html']
        self.assertEqual((fix.type, fix.status, fix.plan_key[:5], fix.expected_output),
                         ('FRONTEND', 'PENDING', 'FIX1-', 'frontend/index.html'))
        self.assertIn('/api/book', fix.acceptance_criteria[0])
        # The fix task gets the current file (its writer) and the contract through the normal prerequisite path.
        self.assertEqual(set(fix.dependencies.values_list('depends_on_id', flat=True)), {self.frontend.pk, self.contract.pk})
        self.assertEqual(set(create.dependencies.values_list('depends_on_id', flat=True)), {self.contract.pk, self.frontend.pk})
        self.assertEqual({item['path'] for item in result['findings']}, {'frontend/index.html', 'frontend/search.html'})
        self.assertEqual(len(result['created']), 2)

    def test_master_model_findings_are_added_and_checked(self):
        model = AIModel.objects.create(ollama_name='lead:7b')
        Agent.objects.create(name='Master', role='MASTER', ai_model=model)
        answer = json.dumps({'problems': [{'path': 'backend/app.py', 'problem': 'POST /api/books is missing.'},
                                          {'path': 'backend/ghost.py', 'problem': 'No such file.'}],
                             'missing': [{'path': 'frontend/styles.css', 'purpose': 'Shared styles'}]})
        with patch('django_modules.final_check.call_model', return_value=answer) as call:
            result = run_check(self.plan)
        self.assertEqual(result['review'], 'done')
        request = json.loads(call.call_args.args[2][1]['content'])
        self.assertEqual(request['requirements'], REQUIREMENTS)
        self.assertIn('backend/app.py', request['files'])
        self.assertNotIn('docs/contracts/contract.md', request['files'])  # code only
        self.assertTrue(any('Missing file: frontend/search.html' in note for note in request['alreadyFound']))
        self.assertEqual(sorted(self.created()), ['Create frontend/search.html', 'Create frontend/styles.css',
                                                  'Fix backend/app.py', 'Fix frontend/index.html'])
        self.assertEqual(self.created()['Fix backend/app.py'].acceptance_criteria, ['POST /api/books is missing.'])

    def test_a_fix_replaces_the_file_without_a_conflict(self):
        run_check(self.plan)
        fix = self.created()['Fix frontend/index.html']
        CodeArtifact.objects.create(task=fix, attempt=1, files={'files': [
            {'path': 'frontend/index.html', 'content': "<script>fetch('/api/books')</script>"}]})
        Task.objects.filter(pk__in=[task.pk for task in self.created().values()]).update(status='COMPLETED')
        from .integration import merge_outputs, latest_artifacts, plan_order, plan_tasks
        tasks, edges = plan_tasks(self.plan)
        artifacts = latest_artifacts(tasks)
        outputs = [(pk, str(pk), artifacts[pk].files['files'] if pk in artifacts else []) for pk in plan_order([t.pk for t in tasks], edges)]
        files, conflicts, overrides = merge_outputs(outputs, edges)
        self.assertEqual(conflicts, [])
        self.assertEqual(files['frontend/index.html']['content'], "<script>fetch('/api/books')</script>")
        self.assertEqual(merged_files(self.plan)[1]['frontend/index.html']['taskId'], fix.pk)

    def test_failed_tasks_are_queued_again_first(self):
        Task.objects.filter(pk=self.tests.pk).update(status='FAILED', attempts=3)
        result = run_check(self.plan)
        self.assertEqual((result['round'], result['requeued'], result['created']), (None, ['Build the tests'], []))
        self.tests.refresh_from_db()
        self.assertEqual((self.tests.status, self.tests.attempts, self.tests.assigned_agent), ('PENDING', 3, None))
        with self.assertRaises(APIError) as busy:  # now something is waiting: no second check on top of it
            run_check(self.plan)
        self.assertEqual(busy.exception.code, 'PLAN_BUSY')

    def test_rounds_are_limited(self):
        for round_no in (1, 2):
            self.assertEqual(run_check(self.plan)['round'], round_no)
            self.plan.tasks.filter(status='PENDING').update(status='COMPLETED')
        result = run_check(self.plan)
        self.assertIsNone(result['round'])
        self.assertIn('2 rounds', result['message'])
        self.assertEqual(self.plan.tasks.filter(plan_key__startswith='FIX3').count(), 0)

    def test_a_correct_project_gets_no_tasks(self):
        CodeArtifact.objects.create(task=self.frontend, attempt=2, files={'files': [
            {'path': 'frontend/index.html', 'content': "<script>fetch('/api/books')</script>"},
            {'path': 'frontend/search.html', 'content': '<h1>Search Books</h1>'}]})
        result = run_check(self.plan)
        self.assertEqual((result['created'], result['findings'], result['message']), ([], [], 'No problems were found.'))

    def test_endpoint_and_stopped_projects(self):
        url = f'/api/projects/{self.project.pk}/plans/{self.plan.pk}/check/'
        response = self.client.post(url, '{}', content_type='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['data']['round'], 1)
        self.assertEqual(self.client.get(url).status_code, 405)
        Project.objects.filter(pk=self.project.pk).update(status='CANCELLED')
        self.plan.tasks.filter(status='PENDING').update(status='COMPLETED')
        response = self.client.post(url, '{}', content_type='application/json')
        self.assertEqual((response.status_code, response.json()['code']), (409, 'PROJECT_STOPPED'))
