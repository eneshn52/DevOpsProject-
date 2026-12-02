"""FR-30: the user can pause, resume or cancel a running project.

POST /api/projects/{id}/run/  {"action": "pause" | "resume" | "cancel", "mode": "graceful" | "hard", "reason": "..."}
GET  /api/projects/{id}/run/  status, task counts and the audit log

  pause            nothing new starts: tasks a worker claimed but has not started go back to the
                   queue; tasks already running finish and their results are kept
  resume           the queued tasks become claimable again
  cancel graceful  every task that has not started is cancelled; running tasks finish and their
                   results are kept
  cancel hard      running tasks are cancelled too: their leases end, late results are rejected
                   (409 TASK_CANCELLED) and the next heartbeat tells the worker to stop its model call

Every action is recorded in ProjectControlEvent (who, when, how many tasks). A cancel also tags
the project's Git branch "cancelled/..." and starts a short partial-docs task (FR-29) that
describes what was built before the cancel.
"""
import logging

from django.conf import settings
from django.db import transaction
from django.db.models import Count
from django.utils import timezone

from .models import Agent, Project, ProjectControlEvent, Task, WorkerTaskResult
from .workspace_api import APIError, endpoint, payload, project_record, text

logger = logging.getLogger(__name__)

ACTIONS = {'pause': 'PAUSE', 'resume': 'RESUME', 'cancel': 'CANCEL'}
MODES = {'graceful': 'GRACEFUL', 'hard': 'HARD'}
NOT_STARTED = ('PENDING', 'ASSIGNED')
CANCEL_MESSAGE = 'Cancelled by the user (FR-30).'


def actor_name(request):
    """Who pressed the button: the signed-in user, or 'local' for loopback access."""
    user = getattr(request, 'user', None)
    return user.get_username() if user is not None and user.is_authenticated else 'local'


def project_tasks(project):
    """The project's tasks that a pause or cancel may touch.

    Partial-docs tasks (FR-29) are left alone: they exist to describe a cancelled project.
    """
    return Task.objects.select_for_update(of=('self',)).filter(project=project).exclude(docs_run__kind='PARTIAL')


def pause(project):
    """Return claimed-but-not-started tasks to the queue. Running tasks keep running."""
    claimed = list(project_tasks(project).filter(status='ASSIGNED'))
    for task in claimed:
        # The claim counted an attempt, but no execution was started for it, so take it back.
        task.status, task.assigned_agent, task.attempts = 'PENDING', None, max(0, task.attempts - 1)
        task.save(update_fields=['status', 'assigned_agent', 'attempts'])
    running = project_tasks(project).filter(status='IN_PROGRESS').count()
    return {'tasks_stopped': len(claimed), 'tasks_running': running,
            'details': {'requeued': [task.pk for task in claimed]}}


def resume(project):
    """Nothing to change on the tasks: PENDING tasks of a running project are claimable again."""
    waiting = project_tasks(project).filter(status='PENDING').count()
    return {'tasks_stopped': 0, 'tasks_running': 0, 'details': {'requeued': waiting}}


def cancel(project, mode, now):
    """Cancel the tasks that have not started, and in hard mode the running ones too."""
    not_started = list(project_tasks(project).filter(status__in=NOT_STARTED).values_list('pk', flat=True))
    Task.objects.filter(pk__in=not_started).update(status='CANCELLED')
    running = list(project_tasks(project).filter(status='IN_PROGRESS').values_list('pk', flat=True))
    stopped = []
    if mode == 'HARD' and running:
        stopped = running
        Task.objects.filter(pk__in=stopped).update(status='CANCELLED')
        WorkerTaskResult.objects.filter(task_id__in=stopped, status='RUNNING').update(
            status='CANCELLED', error=CANCEL_MESSAGE, completed_at=now)
        # The worker is free as far as the master is concerned; its next heartbeat tells it to stop.
        Agent.objects.filter(current_task_id__in=stopped).update(status='IDLE', current_task=None)
        running = []
    return {'tasks_stopped': len(not_started) + len(stopped), 'tasks_running': len(running),
            'details': {'cancelled': not_started + stopped, 'stillRunning': running}}


def tag_name(branch, when):
    """'project/12-todo-app' -> 'cancelled/12-todo-app-20261202-163000'."""
    return f'cancelled/{branch.split("/", 1)[-1]}-{when:%Y%m%d-%H%M%S}'


def tag_cancelled_branch(event_id):
    """After commit: tag the project's branch so the cancelled state can always be found again.

    Never raises: a missing branch (nothing was committed yet) or a Git problem is stored on the event.
    """
    from .git_repo import GitError, tag_branch
    event = ProjectControlEvent.objects.select_related('project').get(pk=event_id)
    branch, repo_dir = event.project.git_branch, settings.GENERATED_REPO_DIR
    details = dict(event.details)
    if not repo_dir or not branch.startswith('project/'):
        details['tagError'] = 'No generated files were committed for this project, so there is no branch to tag.'
    else:
        tag = tag_name(branch, event.created_at)
        try:
            details['tagCommit'] = tag_branch(repo_dir, branch, tag, f'Cancelled by {event.actor} ({event.mode.lower()})'
                                              + (f': {event.reason}' if event.reason else ''))
            details['tag'] = tag
        except (GitError, OSError) as error:
            logger.warning('FR-30 could not tag %s: %s', branch, error)
            details['tagError'] = str(error)[:500]
    event.details = details
    event.save(update_fields=['details'])
    return details.get('tag')


def control(project_id, action, mode, actor, reason=''):
    """Apply one action atomically and return the audit event."""
    now = timezone.now()
    with transaction.atomic():
        project = Project.objects.select_for_update().get(pk=project_id, archived_at__isnull=True)
        previous = project.status
        if previous == 'CANCELLED':
            raise APIError('This project was cancelled; it cannot be changed any more.', 409, 'PROJECT_CANCELLED')
        if action == 'PAUSE':
            if previous == 'PAUSED':
                raise APIError('The project is already paused.', 409, 'PROJECT_PAUSED')
            counts, project.status = pause(project), 'PAUSED'
        elif action == 'RESUME':
            if previous != 'PAUSED':
                raise APIError('Only a paused project can be resumed.', 409, 'PROJECT_NOT_PAUSED')
            counts, project.status = resume(project), 'IN_PROGRESS'
        else:
            counts, project.status = cancel(project, mode, now), 'CANCELLED'
        project.save(update_fields=['status'])
        event = ProjectControlEvent.objects.create(project=project, action=action, mode=mode, actor=actor,
                                                   reason=reason, previous_status=previous, **counts)
        if action == 'CANCEL':
            from .docs_generation import start_partial_docs
            run = start_partial_docs(project, event)
            if run:
                event.details = {**event.details, 'partialDocsRun': run.pk}
                event.save(update_fields=['details'])
            transaction.on_commit(lambda: tag_cancelled_branch(event.pk))
    return event


def event_json(event):
    """Serialize one audit record for the dashboard."""
    return {'id': str(event.pk), 'action': event.action, 'mode': event.mode, 'actor': event.actor,
            'reason': event.reason, 'previousStatus': event.previous_status,
            'tasksStopped': event.tasks_stopped, 'tasksRunning': event.tasks_running,
            'tag': event.details.get('tag'), 'tagError': event.details.get('tagError'),
            'createdAt': event.created_at.isoformat()}


def run_json(project):
    """Project status, task counts by status, and the newest audit records."""
    counts = dict(Task.objects.filter(project=project, docs_run__isnull=True)
                  .values_list('status').annotate(total=Count('pk')))
    return {'projectId': str(project.pk), 'status': project.status,
            'canPause': project.status not in Project.STOPPED_STATUSES,
            'canResume': project.status == 'PAUSED', 'canCancel': project.status != 'CANCELLED',
            'tasks': {status: counts.get(status, 0) for status, _ in Task.STATUS_CHOICES},
            'events': [event_json(event) for event in project.control_events.all()[:20]]}


@endpoint('GET', 'POST')
def project_run(request, project_id):
    """Read the project's run state, or pause/resume/cancel it."""
    project = project_record(project_id)
    if request.method == 'GET':
        return run_json(project)
    data = payload(request, {'action', 'mode', 'reason'}, max_bytes=4096)
    action = ACTIONS.get(text(data, 'action', limit=10, required=True).lower())
    mode = MODES.get(text(data, 'mode', 'graceful', limit=10).lower())
    if action is None:
        raise APIError('action must be pause, resume or cancel.')
    if mode is None or (mode == 'HARD' and action != 'CANCEL'):
        raise APIError('mode must be graceful or hard, and hard applies to cancel only.')
    event = control(project.pk, action, mode, actor_name(request), text(data, 'reason', limit=500))
    project.refresh_from_db()
    return {**run_json(project), 'event': event_json(event)}, 201
