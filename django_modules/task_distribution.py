"""Task distribution: GET /api/agents/{id}/next-task.

An idle worker asks the master for work. The master loads the current state from
the database, lets the FR-14 scheduler (scheduler.pick_task_for) decide, and claims
the chosen task for that agent. Answers:
  200 + the task as JSON   the agent should run this task
  204 (empty)              nothing for this agent right now; ask again later
  409 AGENT_OFFLINE        the agent must send a heartbeat first
"""
from functools import wraps

from django.conf import settings
from django.db import transaction
from django.db.models import Count, Exists, F, OuterRef, Q
from django.http import HttpResponse
from django.utils import timezone

from .agent_profiles import adjusted_scores
from .capabilities import get_scores
from .models import Agent, Metric, Task, TaskAssignmentEvent, TaskDependency, WorkerTaskResult
from .scheduler import DEFAULT_MAX_TOKENS, pick_task_for
from .task_metrics import same_json, standalone_attempt, validate_measurement
from .task_retry import release_abandoned_tasks, retry_exclusions
from .task_weights import TASK_WEIGHTS
from .workspace_api import APIError, endpoint
from .workspace_api import payload
from worker.code_review import valid as valid_review

ACTIVE_STATUSES = ('ASSIGNED', 'IN_PROGRESS')  # tasks an agent holds right now
CLAIM_ATTEMPTS = 3                             # retries when another agent wins the race for a task


def task_json(task):
    """What the worker needs to run a task."""
    return {**({'testCases': task.test_cases} if task.test_cases is not None else {}),
            'id': str(task.pk), 'projectId': str(task.project_id) if task.project_id else None,
            'type': task.type, 'title': task.title, 'instructions': task.instructions,
            'expectedOutput': task.expected_output, 'acceptanceCriteria': task.acceptance_criteria,
            'requiredCapabilities': task.required_capabilities,
            'workerContext': task.worker_context,
            'capabilityWeights': task.capability_weights,
            'maxTokens': task.max_tokens or DEFAULT_MAX_TOKENS, 'attempt': task.attempts}


def prerequisite_context(task, exclude=()):
    """Only direct, completed prerequisites; a standalone task has no leased result row."""
    dependencies = list(task.dependencies.select_related('depends_on')
                        .filter(depends_on__status='COMPLETED').exclude(depends_on_id__in=exclude)
                        .order_by('depends_on_id'))
    outputs = {}
    for pk, output in (WorkerTaskResult.objects.filter(task_id__in=[d.depends_on_id for d in dependencies],
                                                       status='COMPLETED').order_by('task_id', '-attempt')
                       .values_list('task_id', 'output')):
        outputs.setdefault(pk, output)
    sections = []
    for edge in dependencies:
        parent = edge.depends_on
        output = outputs.get(parent.pk) or (parent.test_result or {}).get('source')
        if output:
            sections.append(f'[{parent.title}]\n{output}')
    return '\n'.join(sections)


def assignment(task, runner):
    data = task_json(task)
    if runner == 'python':
        data['prerequisiteOutputs'] = prerequisite_context(task)
    return data


def ready_tasks():
    """PENDING tasks whose dependencies are all COMPLETED, oldest first.

    Tasks in archived projects or in plans that are not saved (still generating or failed) are left out.
    FR-30: tasks of paused or cancelled projects are left out too, except a cancelled project's
    partial-docs task (FR-29), which waits until no task of the project is still running.
    """
    unfinished_dependency = (TaskDependency.objects.filter(task=OuterRef('pk'))
                             .exclude(depends_on__status='COMPLETED'))
    still_running = Task.objects.filter(project=OuterRef('project'), docs_run__isnull=True,
                                        status__in=ACTIVE_STATUSES)
    partial_docs = Q(docs_run__kind='PARTIAL')
    return list(Task.objects.filter(status='PENDING')
                .filter(Q(project__isnull=True) | Q(project__archived_at__isnull=True))
                .filter(Q(plan__isnull=True) | Q(plan__status='READY'))
                .exclude(Q(project__status='PAUSED') | (Q(project__status='CANCELLED') & ~partial_docs))
                .exclude(partial_docs & Exists(still_running))
                .exclude(Exists(unfinished_dependency))
                .order_by('created_at', 'pk'))


def queued_counts():
    """{agent_pk: number of tasks the agent holds (assigned or in progress)}."""
    rows = (Task.objects.filter(status__in=ACTIVE_STATUSES, assigned_agent__isnull=False)
            .values('assigned_agent').annotate(count=Count('pk')))
    return {row['assigned_agent']: row['count'] for row in rows}


def failed_agents(task_ids):
    """{task_pk: set of agent pks that already failed it}, from Metric rows with success=False."""
    failed = {}
    rows = (Metric.objects.filter(task_id__in=task_ids, success=False, agent__isnull=False)
            .values_list('task_id', 'agent_id'))
    for task_id, agent_id in rows:
        failed.setdefault(task_id, set()).add(agent_id)
    return failed


def choose_task(agent, now, runner='execute'):
    """Load the scheduler's inputs from the database and ask it which task this agent should take."""
    tasks = ready_tasks()
    tasks = [task for task in tasks if supports_task(task, runner)]
    if not tasks:
        return None
    candidates = list(Agent.objects.exclude(role='MASTER'))
    scores = adjusted_scores(get_scores([c.pk for c in candidates]))  # FR-10
    # FR-23: a retry goes to an agent that has not failed the task, unless nobody else can take it.
    failed = retry_exclusions(tasks, candidates, now, scores, failed_agents([t.pk for t in tasks]))
    return pick_task_for(agent, tasks, candidates, now, scores=scores, queued=queued_counts(),
                         failed=failed, weights=TASK_WEIGHTS, wait_for_busy=settings.SCHEDULER_WAIT_FOR_BUSY_AGENTS)


def supports_task(task, runner):
    if runner == 'combined':
        return True
    if runner == 'python':
        return task.test_cases is not None and task.project_id is None
    return task.test_cases is None


def no_content(view):
    """Turn the API's (None, 204) answer into a real empty 204 response."""
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        response = view(request, *args, **kwargs)
        if response.status_code == 204:
            response = HttpResponse(status=204)
            response['Cache-Control'] = 'no-store'
        return response
    return wrapped


@no_content
@endpoint('GET')
def next_task(request, agent_id):
    """Give the asking worker its next task, or 204 when there is nothing for it."""
    now = timezone.now()
    with transaction.atomic():
        # Lock this agent's row so two requests from the same worker are handled one at a time.
        agent = Agent.objects.exclude(role='MASTER').select_for_update().get(pk=agent_id)
        if not agent.is_online(now):
            raise APIError('Send a heartbeat before asking for work.', 409, 'AGENT_OFFLINE')

        # A worker runs one task at a time. If it already holds one (for example because the
        # previous answer got lost on the network), give the same task back instead of a new one.
        held = (Task.objects.filter(assigned_agent=agent, status__in=ACTIVE_STATUSES)
                .order_by('created_at', 'pk').first())
        runner = request.GET.get('runner', 'execute')
        if held:
            if not supports_task(held, runner) or (runner == 'python' and held.status != 'ASSIGNED'):
                return None, 204
            return assignment(held, runner)

        release_abandoned_tasks(now)  # FR-23: take back the tasks of workers that went offline
        for _ in range(CLAIM_ATTEMPTS):
            if runner in ('python', 'combined'):
                task = choose_task(agent, now, runner)
            else:
                task = choose_task(agent, now)
            if task is None:
                return None, 204
            # Claim only if the task is still PENDING. This single UPDATE is atomic in the database,
            # so if another worker claimed it a moment ago, 0 rows change and we choose again.
            claimed = (Task.objects.filter(pk=task.pk, status='PENDING',
                                           manual_agent_id=task.manual_agent_id)
                       .update(status='ASSIGNED', assigned_agent=agent, attempts=F('attempts') + 1))
            if claimed:
                task.refresh_from_db()
                TaskAssignmentEvent.objects.create(
                    task=task, actor='scheduler', new_agent=agent,
                    previous_status='PENDING', new_status='ASSIGNED',
                    reason='Claimed during a worker pull.',
                )
                return assignment(task, runner)
        return None, 204


@endpoint('GET', 'POST')
def test_result(request, agent_id, task_id):
    task = Task.objects.get(pk=task_id, assigned_agent_id=agent_id)
    if request.method == 'GET':
        return task.test_result
    data = payload(request, {'source', 'status', 'cases', 'detail', 'duration', 'exitCode', 'attempt', 'review', 'measurement'}, max_bytes=1048576)
    attempt = standalone_attempt(data.get('attempt'))
    if attempt is None:
        raise APIError('Invalid attempt.')
    stored = dict(data, executing_agent_id=task.assigned_agent_id)
    def matches_report():
        # Reports accepted before FR-26 have no server-bound agent field.
        expected = stored if isinstance(task.test_result, dict) and 'executing_agent_id' in task.test_result else data
        return same_json(task.test_result, expected)

    if task.status in ('COMPLETED', 'FAILED') and task.attempts == attempt and matches_report():
        return data
    validate_measurement(data)
    status = data.get('status')
    if status not in ('passed', 'failed', 'invalid_code', 'timeout', 'error', 'missing_tests'):
        raise APIError('Invalid test status.')
    if status == 'passed' and not (
            task.test_cases and data.get('source') and data.get('exitCode') == 0
            and isinstance(data.get('cases'), list) and len(data['cases']) == len(task.test_cases)
            and all(isinstance(row, dict) and row.get('status') == 'passed' for row in data['cases'])):
        raise APIError('Passing requires a passing result for every configured test.')
    review = data.get('review')
    if review is not None and (not valid_review(review, ('approved', 'rejected', 'error'))
                               or (review['status'] == 'approved' and status != 'passed')):
        raise APIError('Invalid review or verdict inconsistent with test outcome.')
    approved = status == 'passed' and review is not None and review['status'] == 'approved'
    saved = Task.objects.filter(pk=task_id, assigned_agent_id=agent_id, attempts=attempt,
                                status='ASSIGNED', project__isnull=True, test_cases__isnull=False).update(
        status='COMPLETED' if approved else 'FAILED', test_result=stored)
    if not saved:
        task.refresh_from_db()
        if task.assigned_agent_id != agent_id or task.attempts != attempt or not matches_report():
            raise APIError('This task attempt is no longer active.', 409)
    return data
