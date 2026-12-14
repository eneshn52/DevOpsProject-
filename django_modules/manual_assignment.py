"""FR-15: view, pin and unpin task assignments without pushing work to workers."""
from django.db import transaction
from django.utils import timezone

from .agent_profiles import adjusted_scores
from .capabilities import get_scores
from .models import Agent, Project, Task, TaskAssignmentEvent, WorkerTaskResult
from .project_control import actor_name
from .scheduler import fits_context_window, rank_candidates
from .task_distribution import failed_agents, queued_counts
from .task_retry import retry_exclusions
from .task_weights import TASK_WEIGHTS
from .workspace_api import APIError, endpoint, payload, text


def agent_json(agent):
    """Serialize a worker reference used in assignment state."""
    return {'id': str(agent.pk), 'name': agent.name} if agent else None


def assignment_json(task, now=None):
    """Serialize current assignment, scheduler recommendations and recent audit history."""
    now = now or timezone.now()
    candidates = list(Agent.objects.exclude(role='MASTER').select_related('ai_model').order_by('pk'))
    scores = adjusted_scores(get_scores([agent.pk for agent in candidates]))
    failures = failed_agents([task.pk])
    exclusions = retry_exclusions([task], candidates, now, scores, failures)
    ranked = rank_candidates(task, candidates, now, scores, queued_counts(), exclusions, TASK_WEIGHTS)
    agent_by_id = {agent.pk: agent for agent in candidates}

    rows = []
    for candidate in ranked:
        agent = agent_by_id[candidate['agent_id']]
        rows.append({
            'agentId': str(agent.pk),
            'name': agent.name,
            'model': agent.ai_model.ollama_name if agent.ai_model_id else None,
            'online': agent.is_online(now),
            'score': round(candidate['score'], 2) if candidate['score'] is not None else None,
            'eligible': candidate['eligible'],
            'reason': candidate['reason'],
        })
    recommendation = next((row['agent_id'] for row in ranked if row['eligible']), None)
    events = (task.assignment_events.select_related('previous_agent', 'new_agent')[:20])
    return {
        'taskId': str(task.pk),
        'status': task.status,
        'attempts': task.attempts,
        'assignedAgent': agent_json(task.assigned_agent),
        'manualAgent': agent_json(task.manual_agent),
        'recommendedAgentId': str(recommendation) if recommendation is not None else None,
        'candidates': rows,
        'events': [{
            'id': event.pk,
            'actor': event.actor,
            'previousAgent': agent_json(event.previous_agent),
            'newAgent': agent_json(event.new_agent),
            'previousStatus': event.previous_status,
            'newStatus': event.new_status,
            'reason': event.reason,
            'createdAt': event.created_at.isoformat(),
        } for event in events],
    }


@endpoint('GET', 'PUT')
def task_assignment(request, project_id, task_id):
    """View assignment state or change the scheduling pin for one project task."""
    if request.method == 'GET':
        task = Task.objects.select_related('assigned_agent', 'manual_agent').get(
            pk=task_id, project_id=project_id)
        return assignment_json(task)

    data = payload(request, {'agentId', 'reason'}, max_bytes=4096)
    if 'agentId' not in data:
        raise APIError('agentId is required.')
    reason = text(data, 'reason', limit=500)

    with transaction.atomic():
        project = Project.objects.select_for_update().get(pk=project_id)
        task = (Task.objects.select_for_update(of=('self',)).select_related(
            'assigned_agent', 'manual_agent').get(pk=task_id, project_id=project.pk))
        if project.status == 'CANCELLED':
            raise APIError('This project was cancelled; its tasks cannot be reassigned.',
                           409, 'PROJECT_CANCELLED')

        agent = None
        if data['agentId'] is not None:
            agent_id = data['agentId']
            if isinstance(agent_id, bool) or not str(agent_id).isdigit():
                raise APIError('Choose a valid specialist agent.', 409, 'AGENT_INVALID')
            try:
                agent = Agent.objects.select_related('ai_model').get(pk=int(agent_id))
            except Agent.DoesNotExist:
                raise APIError('The selected agent does not exist.', 409, 'AGENT_INVALID') from None
            if agent.role == 'MASTER':
                raise APIError('The master cannot be assigned worker tasks.', 409, 'AGENT_INVALID')
            if not agent.ai_model_id:
                raise APIError('Configure a model for the selected agent first.', 409, 'MODEL_REQUIRED')
            if not fits_context_window(agent, task):
                raise APIError('The task does not fit the selected agent context window.',
                               409, 'CONTEXT_LIMIT')

        previous_agent = task.manual_agent
        previous_status = task.status
        if task.status == 'ASSIGNED':
            if WorkerTaskResult.objects.filter(task=task, status='RUNNING').exists():
                raise APIError('A running task cannot be reassigned; wait for it to finish or fail.',
                               409, 'TASK_RUNNING')
            task.status = 'PENDING'
            task.assigned_agent = None
            task.attempts = max(0, task.attempts - 1)
        elif task.status == 'IN_PROGRESS':
            raise APIError('A running task cannot be reassigned; wait for it to finish or fail.',
                           409, 'TASK_RUNNING')
        elif task.status in ('COMPLETED', 'FAILED', 'CANCELLED'):
            raise APIError('A final task cannot be reassigned.', 409, 'TASK_FINAL')

        task.manual_agent = agent
        task.save(update_fields=['status', 'assigned_agent', 'attempts', 'manual_agent'])
        event = TaskAssignmentEvent.objects.create(
            task=task, actor=actor_name(request), previous_agent=previous_agent, new_agent=agent,
            previous_status=previous_status, new_status=task.status, reason=reason,
        )
        task.refresh_from_db()
        response = assignment_json(task)
        if event.new_agent_id and not event.new_agent.is_online():
            response['warning'] = 'This task will wait until the pinned agent comes online.'
        return response
