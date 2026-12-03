"""FR-29: documentation is written by the agents.

After a plan's integration (FR-20) completes, the master creates a small task graph of
DOCUMENTATION tasks that run on the workers like any other task:

  docs/module-<folder>.md   one task per top-level folder (backend, frontend, tests, ...)
  docs/api-reference.md     when the generated app declares HTTP routes
  docs/README.md            the project guide; depends on every task above

Each task carries only what it needs (NFR-03): the folder's file tree with the main definitions
(signatures, not whole files) or the route list, cut to DOCS_CONTEXT_BYTES. The workers' answers
go through the normal FR-18 path, so the pages are committed to the project branch and end up in
the download (FR-28). Docs tasks are logged in Metric like code tasks, so models can be compared
on documentation too (docs_stats).

After a cancel (FR-30) a PARTIAL run writes docs/partial-build.md, describing what was built
before the cancel. Its instructions are refreshed when a worker starts it, once every task that
was still running has finished.

The pure functions (signatures, routes, modules, plan_docs, partial_instructions) take plain
data so they are easy to test; the rest is database wiring.
"""
import logging
import posixpath
import re

from django.conf import settings
from django.db import transaction
from django.db.models import Avg, Count, Q, Sum

from .models import CodeArtifact, DocsRun, Metric, Project, ProjectIntegration, Task, TaskDependency, TaskPlan
from .workspace_api import APIError, endpoint, payload, project_record

logger = logging.getLogger(__name__)

MAX_MODULE_TASKS = 5          # folders beyond this are only listed in the project guide
DOCS_MAX_TOKENS = 1024        # answer budget for one page
SIGNATURE_WIDTH = 120         # characters kept per definition line
GUIDE_PATH = 'docs/README.md'
API_PATH = 'docs/api-reference.md'
PARTIAL_PATH = 'docs/partial-build.md'
CAPABILITIES = ['technical writing', 'reading code']
NO_INVENTING = 'Use only the files, names and commands listed here; do not invent anything else.'

PY_DEF = re.compile(r'^(\s*)(async\s+def|def|class)\s+(\w+)\s*(\([^)]*\)?)?')
JS_FUNCTION = re.compile(r'^\s*(?:export\s+)?(?:default\s+)?(async\s+)?function\s*\*?\s*(\w+)\s*\(([^)]*)\)')
JS_CLASS = re.compile(r'^\s*(?:export\s+)?(?:default\s+)?class\s+(\w+)')
JS_ARROW = re.compile(r'^\s*(?:export\s+)?(?:const|let)\s+(\w+)\s*=\s*(async\s*)?(\([^)]*\)|\w+)\s*=>')
HTML_TAG = re.compile(r'<(title|h1|h2)[^>]*>(.*?)</\1>', re.IGNORECASE | re.DOTALL)
SQL_TABLE = re.compile(r'create\s+table\s+(?:if\s+not\s+exists\s+)?["`]?(\w+)', re.IGNORECASE)
MD_HEADING = re.compile(r'^(#{1,3})\s+(.+)')
PY_PATH = re.compile(r'''\b(?:re_)?path\(\s*r?['"]([^'"]*)['"]\s*,\s*([\w.]+)''')
PY_DECORATOR = re.compile(r'''^\s*@\s*\w+\.(route|get|post|put|patch|delete)\(\s*['"]([^'"]+)['"](.*)''')
JS_ROUTE = re.compile(r'''\b(?:app|router)\.(get|post|put|patch|delete|all)\(\s*['"`]([^'"`]+)['"`]''')
METHOD_NAMES = re.compile(r'''['"](GET|POST|PUT|PATCH|DELETE)['"]''')


# --- Pure functions ----------------------------------------------------------

def context_budget():
    """Bytes of file tree/definitions one docs task may carry (fits a 4k-context model)."""
    return int(getattr(settings, 'DOCS_CONTEXT_BYTES', 2400))


def signatures(path, text):
    """The main definitions of one file, one short line each."""
    lines = []
    extension = posixpath.splitext(path)[1].lower()
    name = posixpath.basename(path)
    if extension == '.py':
        for line in text.splitlines():
            match = PY_DEF.match(line)
            if match and (not match.group(3).startswith('_') or match.group(3) == '__init__'):
                indent, keyword, name, args = match.groups()
                lines.append(f'{indent}{" ".join(keyword.split())} {name}{args or ""}')
    elif extension in ('.js', '.mjs', '.jsx', '.ts', '.tsx'):
        for line in text.splitlines():
            if match := JS_FUNCTION.match(line):
                lines.append(f'{"async " if match.group(1) else ""}function {match.group(2)}({match.group(3).strip()})')
            elif match := JS_CLASS.match(line):
                lines.append(f'class {match.group(1)}')
            elif match := JS_ARROW.match(line):
                lines.append(f'const {match.group(1)} = {match.group(3)} =>')
    elif extension in ('.html', '.htm'):
        lines = [f'<{tag.lower()}> {" ".join(value.split())}' for tag, value in HTML_TAG.findall(text)]
    elif extension == '.sql':
        lines = [f'table {table}' for table in SQL_TABLE.findall(text)]
    elif extension == '.md':
        lines = [line.strip() for line in text.splitlines() if MD_HEADING.match(line)]
    elif name == 'package.json':
        lines = [f'npm script: {script}' for script in re.findall(r'"(\w[\w:-]*)"\s*:\s*"[^"]*"',
                                                                   text.split('"scripts"', 1)[-1].split('}', 1)[0])] \
            if '"scripts"' in text else []
    return [line[:SIGNATURE_WIDTH] for line in lines]


def routes(path, text):
    """HTTP routes a generated file declares: ['GET /api/items -> list_items (backend/app.py:12)']."""
    found = []
    rows = text.splitlines()
    for number, line in enumerate(rows, 1):
        where = f'{path}:{number}'
        if match := PY_DECORATOR.match(line):
            verb, route, rest = match.groups()
            methods = METHOD_NAMES.findall(rest) if verb == 'route' else [verb.upper()]
            handler = next((m.group(3) for m in map(PY_DEF.match, rows[number:number + 3]) if m), '?')
            found.append(f'{"/".join(methods or ["GET"])} {route} -> {handler} ({where})')
        elif path.endswith('.py'):
            for route, view in PY_PATH.findall(line):
                found.append(f'ANY /{route.lstrip("/")} -> {view} ({where})')
        elif path.endswith(('.js', '.mjs', '.ts')):
            for verb, route in JS_ROUTE.findall(line):
                found.append(f'{verb.upper()} {route} ({where})')
    return found


def modules(paths):
    """{top folder: [paths]} for the folders worth one page each, largest first (docs/ excluded)."""
    groups = {}
    for path in sorted(paths):
        folder = path.split('/', 1)[0] if '/' in path else 'root'
        if folder != 'docs':
            groups.setdefault(folder, []).append(path)
    ranked = sorted(groups.items(), key=lambda item: (-len(item[1]), item[0]))
    return dict(ranked[:MAX_MODULE_TASKS])


def bounded(lines, budget):
    """Join lines until the byte budget is used, then say how many were left out."""
    kept, used = [], 0
    for index, line in enumerate(lines):
        size = len(line.encode()) + 1
        if used + size > budget:
            kept.append(f'... {len(lines) - index} more lines left out to fit the context limit')
            break
        kept.append(line)
        used += size
    return '\n'.join(kept)


def page_name(folder):
    return f'docs/module-{re.sub(r"[^a-z0-9]+", "-", folder.lower()).strip("-") or "root"}.md'


def plan_docs(project_name, summary, run, contents, budget=None):
    """Return the docs task specs for one integrated project, guide last.

    contents: {path: text} of the merged project; run: FR-20 install/start/test commands.
    Each spec: {'key', 'title', 'path', 'instructions', 'dependsOn': [keys]}.
    """
    budget = budget or context_budget()
    about = f'Project "{project_name}".' + (f' Summary: {summary[:400]}' if summary else '')
    specs = []
    for folder, paths in modules(contents).items():
        lines = []
        for path in paths:
            lines.append(path)
            lines.extend(f'    {line}' for line in signatures(path, contents[path]))
        page = page_name(folder)
        specs.append({
            'key': f'docs-{folder}', 'title': f'Document the {folder} folder', 'path': page, 'dependsOn': [],
            'instructions': (f'Write {page}: documentation for the `{folder}/` part of the project.\n{about}\n\n'
                             f'Files and their main definitions:\n{bounded(lines, budget)}\n\n'
                             f'Explain what this part does, give each file one line on its role, and describe '
                             f'the main functions or classes. {NO_INVENTING}'),
        })
    route_lines = [line for path in sorted(contents) for line in routes(path, contents[path])]
    if route_lines:
        specs.append({
            'key': 'docs-api', 'title': 'Write the API reference', 'path': API_PATH, 'dependsOn': [],
            'instructions': (f'Write {API_PATH}: the HTTP API reference.\n{about}\n\n'
                             f'Routes found in the code (method, path, handler, file:line):\n{bounded(route_lines, budget)}\n\n'
                             f'Give every route a heading, its method and path, the handler and file, and one line '
                             f'on what it does judged from its name. {NO_INVENTING}'),
        })
    commands = [f'{label}: {" && ".join(values)}' for label, values in
                (('Install', run.get('install', [])), ('Start', run.get('start', [])), ('Test', run.get('test', []))) if values]
    pages = [spec['path'] for spec in specs]
    specs.append({
        'key': 'docs-guide', 'title': 'Write the project guide', 'path': GUIDE_PATH,
        'dependsOn': [spec['key'] for spec in specs],
        'instructions': (f'Write {GUIDE_PATH}: the guide a new developer reads first.\n{about}\n\n'
                         f'How to run it:\n{chr(10).join(commands) or "No commands were detected."}\n\n'
                         f'Other documentation pages (link to them by these relative names):\n'
                         f'{chr(10).join(posixpath.basename(page) for page in pages) or "none"}\n\n'
                         f'All files:\n{bounded(sorted(contents), budget // 2)}\n\n'
                         f'Sections: Overview, Setup and running, Project layout, Further documentation. {NO_INVENTING}'),
    })
    return specs


def partial_instructions(project_name, cancel, tasks, budget=None):
    """Instructions for the page that describes a cancelled project.

    cancel: {'actor', 'mode', 'at', 'reason'}; tasks: [{'title', 'type', 'status', 'files': [paths]}].
    """
    budget = budget or context_budget()
    done = [task for task in tasks if task['status'] == 'COMPLETED']
    rest = [task for task in tasks if task['status'] != 'COMPLETED']
    done_lines = []
    for task in done:
        done_lines.append(f'- {task["title"]} ({task["type"]})')
        done_lines.extend(f'    {path}' for path in task['files'])
    rest_lines = [f'- {task["title"]} ({task["type"]}): {task["status"].lower()}' for task in rest]
    reason = f' Reason given: {cancel["reason"]}' if cancel.get('reason') else ''
    return (f'Write {PARTIAL_PATH}: the project "{project_name}" was cancelled on {cancel["at"]} by '
            f'{cancel["actor"]} ({cancel["mode"].lower()} cancel) before it was finished.{reason}\n\n'
            f'Finished tasks and the files they produced:\n{bounded(done_lines, budget * 2 // 3) or "none"}\n\n'
            f'Tasks that never finished:\n{bounded(rest_lines, budget // 3) or "none"}\n\n'
            f'Describe what exists, what is missing, and what would be needed to finish the project. '
            f'Do not claim that missing parts work. {NO_INVENTING}')


# --- Database wiring ---------------------------------------------------------

def merged_contents(plan):
    """{path: text} of the plan's merged task outputs, the same tree FR-20 integrated."""
    from .integration import latest_artifacts, merge_outputs, plan_order, plan_tasks
    tasks, edges = plan_tasks(plan)
    artifacts = latest_artifacts(tasks)
    by_id = {task.pk: task for task in tasks}
    outputs = [(task_id, by_id[task_id].plan_key or str(task_id),
                artifacts[task_id].files.get('files', []) if task_id in artifacts else [])
               for task_id in plan_order(list(by_id), edges)]
    files, _, _ = merge_outputs(outputs, edges)
    return {path: entry['content'] for path, entry in files.items()}


def create_task(run, key, title, path, instructions):
    return Task.objects.create(
        project=run.project, docs_run=run, plan_key=key, type='DOCUMENTATION', title=title,
        instructions=instructions, expected_output=path, required_capabilities=CAPABILITIES,
        acceptance_criteria=[f'The answer contains {path}', 'Every file and name it mentions appears in the instructions'],
        est_tokens=(len(instructions.encode()) + 600) // 3, max_tokens=DOCS_MAX_TOKENS, status='PENDING')


def start_docs(integration, again=False):
    """Create the FULL docs run for a completed integration. Returns the run, or None when skipped."""
    with transaction.atomic():
        project = Project.objects.select_for_update().get(pk=integration.project_id)
        if project.status in Project.STOPPED_STATUSES or project.archived_at:
            return None
        previous = DocsRun.objects.filter(integration=integration).first()
        if previous and not again:
            return previous
        plan = integration.plan
        specs = plan_docs(project.name, plan.summary or project.spec_summary, integration.run, merged_contents(plan))
        run = DocsRun.objects.create(project=project, plan=plan, integration=integration, kind='FULL')
        tasks = {spec['key']: create_task(run, spec['key'], spec['title'], spec['path'], spec['instructions'])
                 for spec in specs}
        TaskDependency.objects.bulk_create([TaskDependency(task=tasks[spec['key']], depends_on=tasks[key])
                                            for spec in specs for key in spec['dependsOn']])
        return run


def docs_after_integration(integration):
    """FR-20 hook. Never raises: the integration is already saved and committed."""
    if not getattr(settings, 'DOCS_AUTO_GENERATE', True) or integration.status != 'COMPLETED':
        return None
    try:
        return start_docs(integration)
    except Exception:  # noqa: BLE001 - logged; docs can be requested again from the plan API
        logger.exception('FR-29 could not create docs tasks for integration %s', integration.pk)
        return None


def start_partial_docs(project, event):
    """Create the PARTIAL run after a cancel (caller holds the project lock). None when nothing was planned."""
    if not Task.objects.filter(project=project, docs_run__isnull=True).exists():
        return None
    run = DocsRun.objects.create(project=project, kind='PARTIAL')
    create_task(run, 'docs-partial', 'Describe the partial build', PARTIAL_PATH,
                f'Write {PARTIAL_PATH}. The task list is filled in when a worker starts this task.')
    return run


def refresh_docs_task(task):
    """Called by FR-16 start(): give a PARTIAL docs task the project state as it is now."""
    if not task.docs_run_id or task.docs_run.kind != 'PARTIAL':
        return
    project = task.project
    event = project.control_events.filter(action='CANCEL').first()
    cancel = {'actor': event.actor if event else 'unknown', 'mode': event.mode if event else 'GRACEFUL',
              'at': f'{event.created_at:%Y-%m-%d %H:%M} UTC' if event else 'an unknown date',
              'reason': event.reason if event else ''}
    from .integration import latest_artifacts
    tasks = list(Task.objects.filter(project=project, docs_run__isnull=True).order_by('pk'))
    artifacts = latest_artifacts(tasks)
    rows = [{'title': item.title, 'type': item.type, 'status': item.status,
             'files': [entry['path'] for entry in artifacts[item.pk].files.get('files', [])] if item.pk in artifacts else []}
            for item in tasks]
    task.instructions = partial_instructions(project.name, cancel, rows)
    task.est_tokens = (len(task.instructions.encode()) + 600) // 3
    task.save(update_fields=['instructions', 'est_tokens'])


def run_status(statuses):
    """One status for a whole docs run from its task statuses."""
    if not statuses:
        return 'EMPTY'
    if any(status in ('PENDING', 'ASSIGNED', 'IN_PROGRESS') for status in statuses):
        return 'RUNNING'
    if all(status == 'COMPLETED' for status in statuses):
        return 'COMPLETED'
    return 'FAILED' if 'FAILED' in statuses else 'CANCELLED'


def docs_json(run):
    """A docs run with its tasks and the pages they wrote."""
    tasks = list(run.tasks.select_related('assigned_agent').order_by('pk'))
    newest = {}
    for artifact in CodeArtifact.objects.filter(task__in=tasks).order_by('attempt', 'pk'):
        newest[artifact.task_id] = artifact
    rows = []
    for task in tasks:
        artifact = newest.get(task.pk)
        files = [{'path': item['path'], 'content': item['content'][:20000]}
                 for item in (artifact.files.get('files', []) if artifact else [])]
        rows.append({'id': str(task.pk), 'title': task.title, 'path': task.expected_output, 'status': task.status,
                     'agentName': task.assigned_agent.name if task.assigned_agent else None,
                     'attempts': task.attempts, 'files': files,
                     'commit': artifact.files.get('commit') if artifact else None})
    return {'id': str(run.pk), 'kind': run.kind, 'planId': str(run.plan_id) if run.plan_id else None,
            'integrationId': str(run.integration_id) if run.integration_id else None,
            'status': run_status([row['status'] for row in rows]), 'tasks': rows,
            'createdAt': run.created_at.isoformat()}


def docs_stats():
    """Compare models on documentation tasks: attempts, success rate, average time and tokens."""
    rows = (Metric.objects.filter(task__docs_run__isnull=False).values('model')
            .annotate(attempts=Count('pk'), successes=Count('pk', filter=Q(success=True)),
                      avg_duration=Avg('duration_s'), output_tokens=Sum('output_tokens'))
            .order_by('model'))
    return [{'model': row['model'] or 'unknown', 'attempts': row['attempts'], 'successes': row['successes'],
             'successRate': round(row['successes'] / row['attempts'], 3) if row['attempts'] else None,
             'avgDurationS': round(row['avg_duration'], 2) if row['avg_duration'] is not None else None,
             'outputTokens': row['output_tokens'] or 0} for row in rows]


@endpoint('GET')
def project_docs(request, project_id):
    """The project's docs runs (newest first) and the docs comparison of models."""
    project = project_record(project_id)
    return {'runs': [docs_json(run) for run in project.docs_runs.all()[:10]], 'stats': docs_stats()}


@endpoint('POST')
def plan_docs_view(request, project_id, plan_id):
    """Write the docs for a plan again from its latest completed integration."""
    project = project_record(project_id)
    plan = TaskPlan.objects.get(pk=plan_id, project=project)
    payload(request, set(), max_bytes=1024)
    if project.status in Project.STOPPED_STATUSES:
        raise APIError('Resume the project before writing its docs.', 409, 'PROJECT_STOPPED')
    integration = (ProjectIntegration.objects.filter(plan=plan, status='COMPLETED')
                   .order_by('-created_at', '-pk').first())
    if integration is None:
        raise APIError('Integrate the plan before writing its docs.', 409, 'NO_INTEGRATION')
    if Task.objects.filter(docs_run__integration=integration, status__in=('PENDING', 'ASSIGNED', 'IN_PROGRESS')).exists():
        raise APIError('The docs for this integration are still being written.', 409, 'DOCS_RUNNING')
    run = start_docs(integration, again=True)
    return docs_json(run), 201
