"""FR-7: what each agent is doing right now.

For every agent the interface shows the task it is working on, its queue length and its last
response, next to the online/offline status of FR-6. Everything is read from rows the platform
already keeps (tasks and FR-16 execution records), so there is no new table and no migration.
"""
from django.db.models import Count, OuterRef, Subquery
from django.utils import timezone

from .models import Agent, Task, WorkerTaskResult

EMPTY = {'currentTask': None, 'queueLength': 0, 'lastResponse': None}


def live_status(agent_pks, now=None):
    """{agent_pk: {'currentTask', 'queueLength', 'lastResponse'}} for the given agents, in three queries.

    currentTask   the task the agent has started and not finished (IN_PROGRESS), or None.
    queueLength   tasks handed to the agent that it has not started yet (ASSIGNED).
    lastResponse  the last result the worker itself sent back: when, how long the task took and
                  whether the result was accepted. An execution the master closed (deadline passed,
                  worker offline, project cancelled) is not a response; those rows keep an empty result.
    """
    pks = list(agent_pks)
    now = now or timezone.now()
    status = {pk: dict(EMPTY) for pk in pks}
    if not pks:
        return status
    running = (Task.objects.filter(assigned_agent_id__in=pks, status='IN_PROGRESS')
               .order_by('-created_at', '-pk').values('pk', 'title', 'type', 'project_id', 'assigned_agent_id'))
    for row in running:  # newest first, so the oldest running task of an agent is written last and wins
        status[row['assigned_agent_id']]['currentTask'] = {
            'id': str(row['pk']), 'title': row['title'], 'type': row['type'],
            'projectId': str(row['project_id']) if row['project_id'] else None}
    waiting = (Task.objects.filter(assigned_agent_id__in=pks, status='ASSIGNED')
               .values('assigned_agent_id').annotate(count=Count('pk')))
    for row in waiting:
        status[row['assigned_agent_id']]['queueLength'] = row['count']
    answered = (WorkerTaskResult.objects.filter(agent=OuterRef('pk'), completed_at__isnull=False)
                .exclude(result={}).order_by('-completed_at', '-pk'))
    rows = (Agent.objects.filter(pk__in=pks)
            .annotate(response_at=Subquery(answered.values('completed_at')[:1]),
                      response_started=Subquery(answered.values('started_at')[:1]),
                      response_status=Subquery(answered.values('status')[:1]))
            .values('pk', 'response_at', 'response_started', 'response_status'))
    for row in rows:
        if row['response_at']:
            status[row['pk']]['lastResponse'] = {
                'at': row['response_at'].isoformat(),
                'secondsAgo': max(0, int((now - row['response_at']).total_seconds())),
                'durationS': round(max(0.0, (row['response_at'] - row['response_started']).total_seconds()), 1),
                'status': row['response_status']}
    return status
