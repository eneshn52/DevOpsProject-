"""Tests for running a plan's generated app and tests on the master (project_run.py)."""
import importlib.util
import os
import sys
import urllib.request
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase, override_settings

from .models import CodeArtifact, Project, Task, TaskPlan
from .project_run import child_env, missing_module, run_tests, start, start_command, status, stop
from .workspace_api import APIError

FLASK_APP = ('from flask import Flask\napp = Flask(__name__)\nREADY = []\n\n@app.route("/")\ndef home():\n'
             '    return "library " + str(len(READY))\n\nif __name__ == "__main__":\n    READY.append(1)\n'
             '    app.run(debug=True)\n')


class PureFunctionTests(SimpleTestCase):
    def test_python_entry_point_wins_over_static_pages(self):
        command, text = start_command({'backend/app.py': 'x', 'frontend/index.html': 'y'}, '127.0.0.1', 8100)
        self.assertEqual((command, text), (['LAUNCH', 'backend/app.py'], 'python backend/app.py'))
        command, _ = start_command({'frontend/index.html': 'y'}, '127.0.0.1', 8100)
        self.assertEqual(command[1:], ['-m', 'http.server', '8100', '--bind', '127.0.0.1', '--directory', 'frontend'])
        self.assertIsNone(start_command({'docs/readme.md': 'z'}, '127.0.0.1', 8100)[0])

    def test_generated_code_never_sees_the_servers_settings(self):
        with patch.dict(os.environ, {'FR16_WORKER_TOKENS': '{"2": "secret"}', 'DB_PASSWORD': 'secret', 'PATH': '/bin'}):
            env = child_env({'RUN_PORT': '8100'})
        self.assertEqual((env['PATH'], env['RUN_PORT']), ('/bin', '8100'))
        self.assertFalse({'FR16_WORKER_TOKENS', 'DB_PASSWORD', 'DJANGO_SETTINGS_MODULE'} & set(env))

    def test_missing_package_is_recognised(self):
        self.assertEqual(missing_module("ModuleNotFoundError: No module named 'flask'"), 'flask')
        self.assertIsNone(missing_module('AssertionError: 1 != 2'))


@override_settings(WORKSPACE_ALLOW_LOCAL_ACCESS=True, GENERATED_RUN=True, GENERATED_RUN_HOST='127.0.0.1')
class ProjectRunTests(TestCase):
    def setUp(self):
        self.folder = TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.folder.cleanup)
        setting = override_settings(GENERATED_RUN_DIR=self.folder.name)
        setting.enable()
        self.addCleanup(setting.disable)
        self.project = Project.objects.create(name='Library')
        self.plan = TaskPlan.objects.create(project=self.project, request_text='Build', title='Library', status='READY',
                                            model_name='m', agent_name='Master')
        self.addCleanup(stop, self.plan)

    def files(self, files):
        task = Task.objects.create(project=self.project, plan=self.plan, plan_key=f'k{Task.objects.count()}', title='Task',
                                   type='GENERAL', status='COMPLETED', instructions='x', expected_output='y')
        CodeArtifact.objects.create(task=task, attempt=1, files={
            'files': [{'path': path, 'content': content} for path, content in files.items()]})

    def url(self, suffix=''):
        return f'/api/projects/{self.project.pk}/plans/{self.plan.pk}/run/{suffix}'

    def test_generated_tests_pass_fail_or_are_absent(self):
        self.files({'backend/calc.py': 'def add(a, b):\n    return a + b\n'})
        self.assertEqual((run_tests(self.plan)['ran'], run_tests(self.plan)['message']), (False, 'The project has no tests.'))
        self.files({'tests/test_calc.py': 'from backend.calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n'})
        result = run_tests(self.plan)
        self.assertEqual((result['ran'], result['passed'], result['message']), (True, True, 'All generated tests passed.'), result['output'])
        self.files({'tests/test_bad.py': 'def test_bad():\n    assert 1 == 2\n'})
        result = run_tests(self.plan)
        self.assertEqual((result['passed'], result['missingModule']), (False, None))
        self.assertIn('assert 1 == 2', result['output'])

    def test_tests_that_need_a_missing_package_say_which(self):
        self.files({'tests/test_api.py': 'import a_package_nobody_has\n\ndef test_x():\n    assert True\n'})
        result = run_tests(self.plan)
        self.assertEqual((result['passed'], result['missingModule']), (False, 'a_package_nobody_has'))
        self.assertIn('pip install a_package_nobody_has', result['message'])

    def test_static_project_is_served_and_stopped(self):
        self.files({'frontend/index.html': '<h1>Add a Book</h1>'})
        state = self.client.post(self.url(), '{}', content_type='application/json').json()['data']
        self.assertTrue(state['running'] and state['ready'], state)
        self.assertRegex(state['url'], r'^http://127\.0\.0\.1:81\d\d/$')
        with urllib.request.urlopen(state['url'], timeout=5) as page:
            self.assertIn(b'Add a Book', page.read())
        self.assertTrue(self.client.get(self.url()).json()['data']['running'])
        stopped = self.client.post(self.url('stop/'), '{}', content_type='application/json').json()['data']
        self.assertEqual((stopped['running'], stopped['url']), (False, None))
        with self.assertRaises(OSError):
            urllib.request.urlopen(state['url'], timeout=2)

    @skipUnless(importlib.util.find_spec('flask'), 'Flask is not installed')
    def test_flask_app_runs_as_a_program_on_the_chosen_port(self):
        self.files({'backend/app.py': FLASK_APP})
        state = start(self.plan)
        self.assertTrue(state['ready'], state)
        self.assertEqual(state['command'], 'python backend/app.py')
        with urllib.request.urlopen(state['url'], timeout=5) as page:
            self.assertEqual(page.read(), b'library 1')  # the __main__ block ran, on our port and not on 5000

    def test_app_that_cannot_start_reports_its_log(self):
        self.files({'backend/app.py': 'import a_package_nobody_has\n'})
        state = start(self.plan)
        self.assertFalse(state['running'])
        self.assertIn('pip install a_package_nobody_has', state['message'])
        self.assertIn('ModuleNotFoundError', state['log'])

    def test_nothing_to_run_and_turned_off(self):
        self.assertEqual(status(self.plan)['running'], False)
        with self.assertRaises(APIError) as empty:
            start(self.plan)
        self.assertEqual(empty.exception.code, 'NO_GENERATED_CODE')
        self.files({'docs/guide.md': '# Guide'})
        with self.assertRaises(APIError) as nothing:
            start(self.plan)
        self.assertEqual(nothing.exception.code, 'NO_START_COMMAND')
        with override_settings(GENERATED_RUN=False):
            response = self.client.post(self.url('tests/'), '{}', content_type='application/json')
            self.assertEqual((response.status_code, response.json()['code']), (409, 'RUN_DISABLED'))
