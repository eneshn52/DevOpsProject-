"""FR-28: the user can download the generated app as a .zip or open its Git branch.

Every project's files already live on its own branch of the generated-projects Git repository
(FR-18 commits each task's output there, FR-20 adds the integrated project). This module only
reads that repository; it never changes it, so it needs no lock and no new table.

  GET /api/projects/{id}/repository/   where the code is: branch, latest commit, file list,
                                       the command to open the branch, and a web link if the
                                       repository is also published (GENERATED_REPO_URL)
  GET /api/projects/{id}/download/     the branch's latest commit as <branch-name>.zip

"Open its Git branch": the repository is a folder on the master's computer, so there is no web
page for it unless the team publishes it. The API therefore always returns the folder and a ready
`git checkout` command, and adds a link only when GENERATED_REPO_URL is set.

Tests: django_modules/test_project_download.py
"""
import re
import shutil
import subprocess
from pathlib import Path

from django.conf import settings
from django.http import HttpResponse

from .models import ProjectIntegration
from .workspace_api import APIError, endpoint, project_record

# The branch name is stored on the project and can be edited through the API, so it is checked
# before it goes anywhere near a git command: "project/" + letters, digits, "-" and "_" only.
BRANCH_PATTERN = re.compile(r'project/[A-Za-z0-9][A-Za-z0-9_-]*')
MAX_LISTED_FILES = 2000


# --- Pure functions ----------------------------------------------------------

def safe_branch(name):
    """The branch name if it is one this platform creates, otherwise None."""
    return name if isinstance(name, str) and BRANCH_PATTERN.fullmatch(name) else None


def folder_name(branch):
    """'project/12-todo-app' -> '12-todo-app': the .zip's file name and the folder inside it."""
    return branch.split('/', 1)[1]


def web_url(base, branch):
    """Link to the branch on a Git host ('<base>/tree/<branch>', as GitHub uses), or None.

    Only http(s) addresses are accepted, because the page turns this value into a link.
    """
    base = (base or '').strip().rstrip('/')
    return f'{base}/tree/{branch}' if base.startswith(('https://', 'http://')) else None


def checkout_command(repo_dir, branch):
    """The command that opens the branch in the generated-projects folder."""
    return f'git -C "{repo_dir}" checkout {branch}'


# --- Reading the repository --------------------------------------------------

def run_git(repo_dir, *args):
    """Run a read-only git command and return its raw output, or None if it failed.

    Bytes, not text: file names and commit messages are UTF-8, and decoding them with the
    computer's own code page (as text mode does on Windows) breaks on Turkish letters.
    """
    done = subprocess.run(['git', *args], cwd=repo_dir, capture_output=True)
    return done.stdout if done.returncode == 0 else None


def locate(project):
    """Find the project's code. Returns (repo_dir, branch, commit), or raises APIError 404 saying why not."""
    def missing(reason):
        return APIError(reason, 404, 'NO_GENERATED_CODE')

    if not settings.GENERATED_REPO_DIR:
        raise missing('Saving generated code to Git is turned off on this server.')
    if shutil.which('git') is None:
        raise missing('Git is not installed on the server.')
    branch = safe_branch(project.git_branch)
    if not branch:
        raise missing('No task of this project has produced files yet.')
    repo_dir = Path(settings.GENERATED_REPO_DIR)
    if not (repo_dir / '.git').exists():
        raise missing('The generated-projects repository does not exist yet.')
    found = run_git(repo_dir, 'rev-parse', '--verify', '--quiet', f'refs/heads/{branch}^{{commit}}')
    if not found:
        raise missing(f'The branch {branch} is not in the generated-projects repository.')
    return repo_dir, branch, found.decode('ascii').strip()


def repository_json(project):
    """Everything the page needs to offer the download and show where the branch is."""
    base = {'projectId': str(project.pk), 'available': False, 'reason': None}
    try:
        repo_dir, branch, commit = locate(project)
    except APIError as error:
        return {**base, 'reason': str(error)}
    listed = run_git(repo_dir, 'ls-tree', '-r', '--name-only', '-z', commit) or b''
    files = [name.decode('utf-8', 'replace') for name in listed.split(b'\0') if name]
    logged = (run_git(repo_dir, 'log', '-1', '--format=%cI%x00%s', commit) or b'\0').decode('utf-8', 'replace')
    committed_at, _, message = logged.strip().partition('\0')
    return {**base, 'available': True, 'branch': branch, 'commit': commit,
            'committedAt': committed_at or None, 'message': message,
            'fileCount': len(files), 'files': files[:MAX_LISTED_FILES],
            'integrated': ProjectIntegration.objects.filter(project=project, status='COMPLETED',
                                                            commit=commit).exists(),
            'repositoryPath': str(repo_dir), 'checkoutCommand': checkout_command(repo_dir, branch),
            'url': web_url(settings.GENERATED_REPO_URL, branch),
            'downloadUrl': f'/api/projects/{project.pk}/download/',
            'downloadName': f'{folder_name(branch)}.zip'}


def zip_archive(repo_dir, branch, commit):
    """The commit's files as .zip bytes, inside one folder named after the branch."""
    data = run_git(repo_dir, 'archive', '--format=zip', f'--prefix={folder_name(branch)}/', commit)
    if data is None:
        raise APIError('Git could not build the archive.', 500, 'ARCHIVE_FAILED')
    return data


# --- Views -------------------------------------------------------------------

@endpoint('GET')
def project_repository(request, project_id):
    """GET /api/projects/{id}/repository/ -> branch, commit, files and how to open them."""
    return repository_json(project_record(project_id, active=False))


@endpoint('GET')
def project_download(request, project_id):
    """GET /api/projects/{id}/download/ -> the project's branch as a .zip file (404 if there is no code)."""
    repo_dir, branch, commit = locate(project_record(project_id, active=False))
    response = HttpResponse(zip_archive(repo_dir, branch, commit), content_type='application/zip')
    response['Content-Disposition'] = f'attachment; filename="{folder_name(branch)}.zip"'
    response['X-Git-Commit'] = commit
    return response
