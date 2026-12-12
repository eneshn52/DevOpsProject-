"""Tests for FR-28: download the generated app as a .zip or open its Git branch (project_download.py)."""
import io
import shutil
import zipfile
from tempfile import TemporaryDirectory
from unittest import skipIf

from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from .git_repo import commit_files
from .models import CodeArtifact, DocsRun, Project, ProjectIntegration, Task, TaskPlan
from .project_download import checkout_command, folder_name, safe_branch, web_url

HAS_GIT = shutil.which('git') is not None
TURKISH = 'docs/Öğrenci Ğİş.md'  # letters that break when git output is read with a Windows code page


class NameRuleTests(SimpleTestCase):
    """The pure rules, no database and no git."""

    def test_only_branches_this_platform_creates_are_accepted(self):
        for name in ('project/12-todo-app', 'project/5', 'project/7-renci_sistemi'):
            self.assertEqual(safe_branch(name), name)
        for name in ('', None, 'main', 'feature/erd-migration', 'project/', 'project/-x', 'project/a b',
                     'project/../main', 'project/a/b', 'project/a..b', '--output=/tmp/x', 'project/x\n'):
            self.assertIsNone(safe_branch(name), name)

    def test_zip_and_folder_are_named_after_the_branch(self):
        self.assertEqual(folder_name('project/12-todo-app'), '12-todo-app')

    def test_web_link_needs_an_http_address(self):
        self.assertEqual(web_url('https://github.com/team/generated/', 'project/3-shop'),
                         'https://github.com/team/generated/tree/project/3-shop')
        for base in ('', None, 'javascript:alert(1)', 'ftp://host/repo', 'github.com/team/generated'):
            self.assertIsNone(web_url(base, 'project/3-shop'), base)

    def test_checkout_command_names_the_folder_and_branch(self):
        self.assertEqual(checkout_command('C:\\work\\generated-projects', 'project/3-shop'),
                         'git -C "C:\\work\\generated-projects" checkout project/3-shop')


@skipIf(not HAS_GIT, 'git is not installed')
@override_settings(WORKSPACE_ALLOW_LOCAL_ACCESS=True, GENERATED_REPO_URL='')
class ProjectDownloadTests(TestCase):
    """Through the API, with a real Git repository in a temporary folder."""

    def setUp(self):
        self.repo = TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.repo.cleanup)
        folder = override_settings(GENERATED_REPO_DIR=self.repo.name)
        folder.enable()
        self.addCleanup(folder.disable)
        self.project = Project.objects.create(name='Book Shop')
        self.branch = f'project/{self.project.pk}-book-shop'
        self.slug = f'{self.project.pk}-book-shop'

    def commit(self, files, message='Add files', project=None):
        """Commit files to the project's branch the way FR-18 does, and record the branch on the project."""
        project = project or self.project
        project.git_branch = self.branch
        project.save(update_fields=['git_branch'])
        return commit_files(self.repo.name, self.branch,
                            [{'path': path, 'content': content} for path, content in files.items()], message)

    def repository(self, project=None, **extra):
        response = self.client.get(f'/api/projects/{(project or self.project).pk}/repository/', **extra)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()['data']

    def download(self, project=None, **extra):
        return self.client.get(f'/api/projects/{(project or self.project).pk}/download/', **extra)

    def unzip(self, response):
        """{name: bytes} of the files in a downloaded archive."""
        self.assertEqual(response.status_code, 200, response.content[:200])
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            self.assertIsNone(archive.testzip())
            return {name: archive.read(name) for name in archive.namelist() if not name.endswith('/')}

    # --- where the code is ---

    def test_repository_reports_branch_commit_files_and_how_to_open_it(self):
        commit = self.commit({'backend/app.py': 'x = 1\n', 'frontend/index.html': '<h1>Shop</h1>\n'}, 'Build the shop')
        data = self.repository()
        self.assertEqual((data['available'], data['reason']), (True, None))
        self.assertEqual((data['branch'], data['commit'], data['message']), (self.branch, commit, 'Build the shop'))
        self.assertEqual((data['fileCount'], data['files']), (2, ['backend/app.py', 'frontend/index.html']))
        self.assertTrue(data['committedAt'])
        self.assertEqual(data['repositoryPath'], self.repo.name)
        self.assertEqual(data['checkoutCommand'], f'git -C "{self.repo.name}" checkout {self.branch}')
        self.assertEqual((data['downloadUrl'], data['downloadName']),
                         (f'/api/projects/{self.project.pk}/download/', f'{self.slug}.zip'))
        self.assertIsNone(data['url'])

    def test_web_link_appears_when_the_repository_is_published(self):
        self.commit({'backend/app.py': 'x = 1\n'})
        with override_settings(GENERATED_REPO_URL='https://github.com/team/generated-projects'):
            self.assertEqual(self.repository()['url'],
                             f'https://github.com/team/generated-projects/tree/{self.branch}')
        with override_settings(GENERATED_REPO_URL='javascript:alert(1)'):
            self.assertIsNone(self.repository()['url'])

    def test_integrated_flag_follows_the_latest_commit(self):
        commit = self.commit({'backend/app.py': 'x = 1\n'})
        self.assertFalse(self.repository()['integrated'])
        plan = TaskPlan.objects.create(project=self.project, request_text='Build', title='Shop', status='READY',
                                       model_name='m', agent_name='Master')
        ProjectIntegration.objects.create(plan=plan, project=self.project, status='COMPLETED', fingerprint='f',
                                          branch=self.branch, commit=commit, completed_at=timezone.now())
        self.assertTrue(self.repository()['integrated'])
        self.commit({'backend/extra.py': 'y = 2\n'}, 'A task finished after the integration')
        self.assertFalse(self.repository()['integrated'])

    # --- the .zip ---

    def test_download_is_a_zip_of_the_branch_in_one_folder(self):
        commit = self.commit({'backend/app.py': 'x = 1\n', 'frontend/index.html': '<h1>Shop</h1>\n'})
        response = self.download()
        self.assertEqual(response['Content-Type'], 'application/zip')
        self.assertEqual(response['Content-Disposition'], f'attachment; filename="{self.slug}.zip"')
        self.assertEqual((response['X-Git-Commit'], response['Cache-Control']), (commit, 'no-store'))
        self.assertEqual(self.unzip(response), {f'{self.slug}/backend/app.py': b'x = 1\n',
                                                f'{self.slug}/frontend/index.html': b'<h1>Shop</h1>\n'})

    def test_download_holds_the_latest_version_of_every_file(self):
        self.commit({'backend/app.py': 'x = 1\n'})
        self.commit({'backend/app.py': 'x = 2\n', 'README.md': '# Shop\n'}, 'Second task')
        self.assertEqual(self.unzip(self.download()), {f'{self.slug}/backend/app.py': b'x = 2\n',
                                                       f'{self.slug}/README.md': b'# Shop\n'})

    def test_turkish_file_names_and_text_survive(self):
        self.commit({TURKISH: 'Öğrenci kaydı: İstanbul, ığüşöç\n'}, 'Öğrenci belgeleri Ğ')
        data = self.repository()
        self.assertEqual((data['files'], data['message']), ([TURKISH], 'Öğrenci belgeleri Ğ'))
        self.assertEqual(self.unzip(self.download()),
                         {f'{self.slug}/{TURKISH}': 'Öğrenci kaydı: İstanbul, ığüşöç\n'.encode()})

    def test_line_endings_are_not_changed(self):
        self.commit({'run.bat': 'echo one\r\necho two\r\n', 'app.py': 'a = 1\nb = 2\n'})
        files = self.unzip(self.download())
        self.assertEqual(files[f'{self.slug}/run.bat'], b'echo one\r\necho two\r\n')
        self.assertEqual(files[f'{self.slug}/app.py'], b'a = 1\nb = 2\n')

    def test_other_projects_files_are_not_included(self):
        self.commit({'backend/app.py': 'x = 1\n'})
        other = Project.objects.create(name='Blog')
        commit_files(self.repo.name, f'project/{other.pk}-blog', [{'path': 'blog.py', 'content': 'b = 1\n'}], 'Blog')
        Project.objects.filter(pk=other.pk).update(git_branch=f'project/{other.pk}-blog')
        self.assertEqual(list(self.unzip(self.download())), [f'{self.slug}/backend/app.py'])
        self.assertEqual(list(self.unzip(self.download(other))), [f'{other.pk}-blog/blog.py'])

    # --- one plan's .zip ---

    def integrated_plan(self, title, files, message='Integrate'):
        """A plan whose integration committed these files; returns (plan, integration)."""
        commit = self.commit(files, message)
        plan = TaskPlan.objects.create(project=self.project, request_text='Build', title=title, status='READY',
                                       model_name='m', agent_name='Master')
        integration = ProjectIntegration.objects.create(
            plan=plan, project=self.project, status='COMPLETED', fingerprint=title, branch=self.branch, commit=commit,
            files=[{'path': path, 'task': None, 'bytes': len(text), 'sha256': ''} for path, text in files.items()],
            completed_at=timezone.now())
        return plan, integration

    def plan_download(self, plan_id, project=None):
        return self.client.get(f'/api/projects/{(project or self.project).pk}/download/?plan={plan_id}')

    def test_plan_download_holds_only_that_plans_files(self):
        self.integrated_plan('Calculator', {'backend/calculator.py': 'calc = 1\n', 'README.md': '# Calculator\n'})
        library, integration = self.integrated_plan('Library', {'backend/app.py': 'books = []\n', 'README.md': '# Library\n'})
        response = self.plan_download(library.pk)
        self.assertEqual(self.unzip(response), {f'{self.slug}/backend/app.py': b'books = []\n',
                                                f'{self.slug}/README.md': b'# Library\n'})
        self.assertEqual(response['Content-Disposition'],
                         f'attachment; filename="{self.slug}-plan-{str(library.pk)[:8]}.zip"')
        self.assertEqual(response['X-Git-Commit'], integration.commit)
        # The plain download is still the whole branch, with both plans' files.
        self.assertIn(f'{self.slug}/backend/calculator.py', self.unzip(self.download()))

    def test_plan_download_keeps_the_plans_own_version_of_a_file(self):
        first, _ = self.integrated_plan('First', {'backend/app.py': 'version = 1\n'})
        self.integrated_plan('Second', {'backend/app.py': 'version = 2\n'})
        self.assertEqual(self.unzip(self.plan_download(first.pk)), {f'{self.slug}/backend/app.py': b'version = 1\n'})

    def test_plan_download_includes_the_documentation_written_for_it(self):
        plan, integration = self.integrated_plan('Library', {'backend/app.py': 'books = []\n'})
        run = DocsRun.objects.create(project=self.project, plan=plan, integration=integration, kind='FULL')
        task = Task.objects.create(project=self.project, docs_run=run, title='Guide', type='DOCUMENTATION', status='COMPLETED')
        page = {'path': 'docs/README.md', 'content': '# Guide\n'}
        commit = self.commit({page['path']: page['content']}, 'Docs')
        CodeArtifact.objects.create(task=task, attempt=1, files={'files': [page], 'commit': commit})
        self.commit({'backend/other.py': 'unrelated = True\n'}, 'Another plan')
        self.assertEqual(self.unzip(self.plan_download(plan.pk)), {f'{self.slug}/backend/app.py': b'books = []\n',
                                                                    f'{self.slug}/docs/README.md': b'# Guide\n'})

    def test_plan_download_needs_a_completed_integration_of_this_project(self):
        self.commit({'backend/app.py': 'x = 1\n'})
        plan = TaskPlan.objects.create(project=self.project, request_text='Build', title='Open', status='READY',
                                       model_name='m', agent_name='Master')
        response = self.plan_download(plan.pk)
        self.assertEqual((response.status_code, response.json()['code']), (404, 'NO_GENERATED_CODE'))
        other = Project.objects.create(name='Other', git_branch=self.branch)
        for plan_id, target in ((plan.pk, other), ('not-a-plan-id', self.project)):
            response = self.plan_download(plan_id, target)
            self.assertEqual((response.status_code, response.json()['code']), (404, 'PLAN_NOT_FOUND'))

    def test_archived_project_can_still_be_downloaded(self):
        self.commit({'backend/app.py': 'x = 1\n'})
        Project.objects.filter(pk=self.project.pk).update(archived_at=timezone.now())
        self.assertTrue(self.repository()['available'])
        self.assertEqual(self.download().status_code, 200)

    # --- nothing to download ---

    def assert_no_code(self, reason, project=None):
        data = self.repository(project)
        self.assertEqual((data['available'], data['reason']), (False, reason))
        self.assertNotIn('branch', data)
        response = self.download(project)
        self.assertEqual(response.status_code, 404, response.content)
        self.assertEqual(response.json(), {'error': reason, 'code': 'NO_GENERATED_CODE'})

    def test_project_without_files_has_nothing_to_download(self):
        self.assert_no_code('No task of this project has produced files yet.')

    def test_committing_turned_off(self):
        self.commit({'backend/app.py': 'x = 1\n'})
        with override_settings(GENERATED_REPO_DIR=''):
            self.assert_no_code('Saving generated code to Git is turned off on this server.')

    def test_repository_folder_missing(self):
        Project.objects.filter(pk=self.project.pk).update(git_branch=self.branch)
        self.assert_no_code('The generated-projects repository does not exist yet.')

    def test_branch_recorded_but_not_in_the_repository(self):
        self.commit({'backend/app.py': 'x = 1\n'})
        Project.objects.filter(pk=self.project.pk).update(git_branch='project/999-gone')
        self.assert_no_code('The branch project/999-gone is not in the generated-projects repository.')

    def test_edited_branch_names_never_reach_git(self):
        self.commit({'backend/app.py': 'x = 1\n'})
        for name in ('main', '--output=stolen.zip', 'project/../main', 'feature/erd-migration'):
            Project.objects.filter(pk=self.project.pk).update(git_branch=name)
            self.assert_no_code('No task of this project has produced files yet.')

    # --- access ---

    def test_unknown_project_is_not_found(self):
        for path in ('repository', 'download'):
            self.assertEqual(self.client.get(f'/api/projects/999999/{path}/').status_code, 404)

    def test_only_get_is_allowed(self):
        for path in ('repository', 'download'):
            response = self.client.post(f'/api/projects/{self.project.pk}/{path}/', '{}', content_type='application/json')
            self.assertEqual(response.status_code, 405)

    def test_workspace_access_rules_apply(self):
        self.commit({'backend/app.py': 'x = 1\n'})
        remote = Client(REMOTE_ADDR='10.0.0.7')
        for path in ('repository', 'download'):
            response = remote.get(f'/api/projects/{self.project.pk}/{path}/')
            self.assertEqual((response.status_code, response.json()['code']), (403, 'ACCESS_DENIED'))
