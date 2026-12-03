"""FR-29: the agents write the project's documentation after integration."""
import json

from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from .docs_generation import (API_PATH, GUIDE_PATH, bounded, docs_stats, modules, partial_instructions, plan_docs,
                              routes, run_status, signatures)
from .integration import integrate_plan
from .models import AIModel, Agent, CodeArtifact, DocsRun, Metric, Project, Task, TaskDependency, TaskPlan
from .task_distribution import ready_tasks

APP = ('from flask import Flask\napp = Flask(__name__)\n\n'
       '@app.route("/api/books", methods=["GET", "POST"])\ndef books():\n    return []\n\n'
       '@app.get("/api/books/<int:pk>")\ndef book(pk):\n    return {}\n\n'
       'class Store:\n    def __init__(self, path):\n        pass\n\n    def _private(self):\n        pass\n\n'
       'if __name__ == "__main__":\n    app.run()\n')
JS = ('export async function loadBooks(page) {}\nclass Cart {}\nconst total = (items) => 0\n'
      'router.post("/api/cart", handler)\n')


class DocsPlanningTests(SimpleTestCase):
    def test_signatures_keep_public_definitions_per_language(self):
        self.assertEqual(signatures('backend/app.py', APP),
                         ['def books()', 'def book(pk)', 'class Store', '    def __init__(self, path)'])
        self.assertEqual(signatures('frontend/app.js', JS),
                         ['async function loadBooks(page)', 'class Cart', 'const total = (items) =>'])
        self.assertEqual(signatures('frontend/index.html', '<title>Shop</title><h1>Books\n here</h1>'),
                         ['<title> Shop', '<h1> Books here'])
        self.assertEqual(signatures('db/schema.sql', 'CREATE TABLE IF NOT EXISTS book (id int);'), ['table book'])
        self.assertEqual(signatures('frontend/package.json', '{"scripts": {"start": "vite", "build": "vite build"}}'),
                         ['npm script: start', 'npm script: build'])

    def test_routes_are_found_in_flask_django_and_express_code(self):
        self.assertEqual(routes('backend/app.py', APP),
                         ['GET/POST /api/books -> books (backend/app.py:4)',
                          'GET /api/books/<int:pk> -> book (backend/app.py:8)'])
        self.assertEqual(routes('backend/urls.py', "urlpatterns = [path('api/items/', views.items)]"),
                         ['ANY /api/items/ -> views.items (backend/urls.py:1)'])
        self.assertEqual(routes('backend/server.js', JS), ['POST /api/cart (backend/server.js:4)'])

    def test_modules_group_by_folder_largest_first_without_docs(self):
        paths = ['backend/a.py', 'backend/b.py', 'frontend/i.html', 'docs/x.md'] + [f'm{i}/f.py' for i in range(6)]
        groups = modules(paths)
        self.assertEqual(list(groups)[0], 'backend')
        self.assertEqual(len(groups), 5)
        self.assertNotIn('docs', groups)

    def test_bounded_cuts_at_the_budget_and_says_so(self):
        text = bounded(['a' * 10] * 5, 25)
        self.assertEqual(text.splitlines()[:2], ['a' * 10, 'a' * 10])
        self.assertIn('3 more lines left out', text)

    def test_plan_has_module_pages_an_api_reference_and_a_guide_that_depends_on_them(self):
        contents = {'backend/app.py': APP, 'frontend/app.js': JS, 'frontend/index.html': '<title>Shop</title>'}
        specs = plan_docs('Book Shop', 'Sells books.', {'start': ['python backend/app.py']}, contents)
        self.assertEqual([spec['path'] for spec in specs],
                         ['docs/module-frontend.md', 'docs/module-backend.md', API_PATH, GUIDE_PATH])
        guide = specs[-1]
        self.assertEqual(guide['dependsOn'], ['docs-frontend', 'docs-backend', 'docs-api'])
        self.assertIn('Start: python backend/app.py', guide['instructions'])
        self.assertIn('api-reference.md', guide['instructions'])
        self.assertIn('GET/POST /api/books', specs[2]['instructions'])

    def test_large_projects_stay_within_the_context_budget(self):
        contents = {f'backend/file{i}.py': ''.join(f'def function_{i}_{n}(a, b):\n    pass\n' for n in range(40))
                    for i in range(20)}
        for spec in plan_docs('Big', '', {}, contents, budget=1500):
            self.assertLess(len(spec['instructions'].encode()), 2600)
        self.assertIn('left out to fit the context limit', plan_docs('Big', '', {}, contents, budget=1500)[0]['instructions'])

    def test_no_api_page_without_routes(self):
        specs = plan_docs('Static', '', {}, {'frontend/index.html': '<title>Hi</title>'})
        self.assertEqual([spec['path'] for spec in specs], ['docs/module-frontend.md', GUIDE_PATH])

    def test_partial_instructions_list_finished_and_unfinished_work(self):
        text = partial_instructions('Shop', {'actor': 'mello', 'mode': 'HARD', 'at': '2026-12-02', 'reason': 'Scope'},
                                    [{'title': 'API', 'type': 'BACKEND', 'status': 'COMPLETED', 'files': ['backend/app.py']},
                                     {'title': 'UI', 'type': 'FRONTEND', 'status': 'CANCELLED', 'files': []}])
        self.assertIn('by mello (hard cancel)', text)
        self.assertIn('Reason given: Scope', text)
        self.assertIn('    backend/app.py', text)
        self.assertIn('- UI (FRONTEND): cancelled', text)

    def test_run_status(self):
        self.assertEqual(run_status(['COMPLETED', 'PENDING']), 'RUNNING')
        self.assertEqual(run_status(['COMPLETED', 'COMPLETED']), 'COMPLETED')
        self.assertEqual(run_status(['COMPLETED', 'FAILED']), 'FAILED')
        self.assertEqual(run_status(['CANCELLED']), 'CANCELLED')


@override_settings(WORKSPACE_ALLOW_LOCAL_ACCESS=True, GENERATED_REPO_DIR='')
class DocsRunTests(TestCase):
    def setUp(self):
        model = AIModel.objects.create(ollama_name='test:version1', max_context=8192)
        self.agent = Agent.objects.create(name='Writer', ai_model=model, context_window=8192,
                                         last_heartbeat=timezone.now())
        self.project = Project.objects.create(name='Book Shop', status='IN_PROGRESS')
        self.plan = TaskPlan.objects.create(project=self.project, request_text='Build', title='Shop',
                                            summary='An online book shop.', status='READY', model_name='m',
                                            agent_name='Master')
        api = self.task('api', {'backend/app.py': APP})
        self.task('ui', {'frontend/index.html': '<title>Shop</title>'}, depends_on=[api])
        self.client = Client()

    def task(self, key, files, depends_on=()):
        task = Task.objects.create(project=self.project, plan=self.plan, plan_key=key, title=key, type='BACKEND',
                                   status='COMPLETED', assigned_agent=self.agent)
        for prerequisite in depends_on:
            TaskDependency.objects.create(task=task, depends_on=prerequisite)
        CodeArtifact.objects.create(task=task, agent=self.agent, files={
            'files': [{'path': path, 'content': content} for path, content in files.items()], 'summary': ''})
        return task

    def test_a_completed_integration_creates_the_docs_task_graph(self):
        integration, _ = integrate_plan(self.plan.pk)
        self.assertEqual(integration.status, 'COMPLETED')
        run = DocsRun.objects.get()
        self.assertEqual((run.kind, run.plan, run.integration), ('FULL', self.plan, integration))
        tasks = {task.expected_output: task for task in run.tasks.all()}
        self.assertEqual(set(tasks), {'docs/module-backend.md', 'docs/module-frontend.md', API_PATH, GUIDE_PATH})
        guide = tasks[GUIDE_PATH]
        self.assertEqual(guide.dependencies.count(), 3)
        self.assertTrue(all(task.type == 'DOCUMENTATION' and task.plan is None and task.est_tokens for task in tasks.values()))
        # Module pages and the API reference can run in parallel; the guide waits for them.
        self.assertEqual({task.expected_output for task in ready_tasks()},
                         {'docs/module-backend.md', 'docs/module-frontend.md', API_PATH})
        # Integrating the same outputs again does not create a second run.
        integrate_plan(self.plan.pk)
        self.assertEqual(DocsRun.objects.count(), 1)

    def test_docs_can_be_switched_off(self):
        with override_settings(DOCS_AUTO_GENERATE=False):
            integrate_plan(self.plan.pk)
        self.assertFalse(DocsRun.objects.exists())

    def test_docs_api_lists_runs_pages_and_model_stats(self):
        integrate_plan(self.plan.pk)
        page = Task.objects.get(expected_output='docs/module-backend.md')
        page.status, page.assigned_agent, page.attempts = 'COMPLETED', self.agent, 1
        page.save()
        CodeArtifact.objects.create(task=page, agent=self.agent, files={
            'files': [{'path': 'docs/module-backend.md', 'content': '# Backend'}], 'summary': '', 'commit': 'abc'})
        Metric.objects.create(task=page, agent=self.agent, model='test:version1', duration_s=4, output_tokens=200)
        Metric.objects.create(task=page, agent=self.agent, model='test:version1', duration_s=2, success=False)
        data = self.client.get(f'/api/projects/{self.project.pk}/docs/').json()['data']
        run = data['runs'][0]
        self.assertEqual(run['status'], 'RUNNING')
        backend = next(task for task in run['tasks'] if task['path'] == 'docs/module-backend.md')
        self.assertEqual((backend['files'], backend['agentName'], backend['commit']),
                         ([{'path': 'docs/module-backend.md', 'content': '# Backend'}], 'Writer', 'abc'))
        self.assertEqual(data['stats'], [{'model': 'test:version1', 'attempts': 2, 'successes': 1, 'successRate': 0.5,
                                          'avgDurationS': 3.0, 'outputTokens': 200}])
        self.assertEqual(docs_stats(), data['stats'])

    def test_docs_can_be_written_again_once_the_previous_run_finished(self):
        url = f'/api/projects/{self.project.pk}/plans/{self.plan.pk}/docs/'
        self.assertEqual(self.client.post(url, '{}', content_type='application/json').json()['code'], 'NO_INTEGRATION')
        integrate_plan(self.plan.pk)
        self.assertEqual(self.client.post(url, '{}', content_type='application/json').json()['code'], 'DOCS_RUNNING')
        Task.objects.filter(docs_run__isnull=False).update(status='COMPLETED')
        response = self.client.post(url, '{}', content_type='application/json')
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual((response.json()['data']['status'], DocsRun.objects.count()), ('RUNNING', 2))

    def test_no_docs_for_a_paused_project(self):
        Project.objects.filter(pk=self.project.pk).update(status='PAUSED')
        integrate_plan(self.plan.pk)
        self.assertFalse(DocsRun.objects.exists())
        response = self.client.post(f'/api/projects/{self.project.pk}/plans/{self.plan.pk}/docs/', '{}',
                                    content_type='application/json')
        self.assertEqual(response.json()['code'], 'PROJECT_STOPPED')
