"""FR-27: a dashboard that compares agents on speed and quality as well as correctness.

Every finished attempt already records what the comparison needs, so nothing new is stored:

  WorkerTaskResult  status, attempt and the worker's result: duration_s, generation_duration_s,
                    output_tokens and, for tested tasks, the FR-21 test report with the FR-22 review
  Task.test_result  the same report for standalone FR-21 tasks, which have no WorkerTaskResult
  AgentCapabilityScore  the FR-9 benchmark, shown next to real work for context

Three scores from 0 to 100, each from real (non-benchmark) work only:

  correctness  mean of: accepted attempts / finished attempts, passed test cases / test cases
  quality      mean of: approved reviews / decided reviews (approved + rejected),
               attempts accepted on their first try / first attempts
  speed        median output tokens per second of accepted attempts, on FR-9's scale
               (SPEED_TARGET_TOKENS_PER_SECOND = 100)
  overall      mean of the scores that exist

A score without data is None (shown as "No data"), never 0, so a new agent is not ranked last for
having no history. Agents with fewer than MIN_SAMPLE attempts are flagged so a lucky streak is
not read as a strong result.

Tests: django_modules/test_agent_dashboard.py
"""
import statistics
from datetime import timedelta

from django.db.models import Q
from django.utils import timezone

from .agent_profiles import MIN_SPEED_TOKENS
from .benchmarking import SPEED_TARGET_TOKENS_PER_SECOND
from .capabilities import get_scores
from .models import Agent, Task, WorkerTaskResult
from .workspace_api import APIError, endpoint

PERIODS = {'7': 7, '30': 30, 'all': None}   # ?days=
MIN_SAMPLE = 5                              # fewer finished attempts than this is flagged as a small sample
DIMENSIONS = ('correctness', 'quality', 'speed', 'overall')
REAL_WORK = Q(task__benchmark_case__isnull=True)
RESULT_KEYS = {  # only these parts of the stored result are read, never the model output itself
    'duration_s': 'result__duration_s',
    'generation_duration_s': 'result__generation_duration_s',
    'output_tokens': 'result__output_tokens',
    'cases': 'result__testReport__cases',
    'review': 'result__testReport__review',
}


# --- Pure functions ----------------------------------------------------------

def ratio(part, whole):
    """part / whole rounded to 4 places, or None when there is nothing to divide."""
    return round(part / whole, 4) if whole else None


def mean_score(*rates):
    """Mean of the available 0-1 rates as a 0-100 score, or None when none are available."""
    present = [rate for rate in rates if rate is not None]
    return round(100 * sum(present) / len(present), 1) if present else None


def number(value):
    """A finite non-negative number from stored JSON, or None (old or odd results stay harmless)."""
    return float(value) if type(value) in (int, float) and value >= 0 else None


def summarize(rows, benchmark=None):
    """Turn one agent's finished attempts into its comparison row.

    rows: [{'status': 'COMPLETED'|'FAILED', 'attempt': int, 'duration_s', 'generation_duration_s',
            'output_tokens', 'cases': list|None, 'review': dict|None}, ...]
    benchmark: the agent's FR-9 scores {'coding', 'reasoning', 'context', 'speed'} or None.
    """
    finished = len(rows)
    accepted = [row for row in rows if row['status'] == 'COMPLETED']
    first = [row for row in rows if row['attempt'] == 1]

    cases = [case for row in rows if isinstance(row.get('cases'), list) for case in row['cases']
             if isinstance(case, dict)]
    passed_cases = sum(case.get('status') == 'passed' for case in cases)

    reviews = [row['review'] for row in rows if isinstance(row.get('review'), dict)]
    approved = sum(review.get('status') == 'approved' for review in reviews)
    rejected = sum(review.get('status') == 'rejected' for review in reviews)
    decided = [review for review in reviews if review.get('status') in ('approved', 'rejected')]
    issues = [len(review['issues']) for review in decided if isinstance(review.get('issues'), list)]

    speeds, durations = [], []
    for row in accepted:
        duration, tokens = number(row.get('duration_s')), number(row.get('output_tokens'))
        generation = number(row.get('generation_duration_s')) or duration
        if duration is not None:
            durations.append(duration)
        if generation and tokens is not None and tokens >= MIN_SPEED_TOKENS:
            speeds.append(tokens / generation)
    tokens_per_second = round(statistics.median(speeds), 2) if speeds else None

    correctness = {'acceptanceRate': ratio(len(accepted), finished), 'accepted': len(accepted),
                   'finished': finished, 'testPassRate': ratio(passed_cases, len(cases)),
                   'testsPassed': passed_cases, 'tests': len(cases)}
    quality = {'reviewApprovalRate': ratio(approved, approved + rejected), 'reviewsApproved': approved,
               'reviewsRejected': rejected, 'reviewErrors': len(reviews) - approved - rejected,
               'issuesPerReview': round(statistics.mean(issues), 2) if issues else None,
               'firstTryRate': ratio(sum(row['status'] == 'COMPLETED' for row in first), len(first)),
               'firstTries': len(first)}
    speed = {'tokensPerSecond': tokens_per_second, 'speedSamples': len(speeds),
             'medianDurationS': round(statistics.median(durations), 2) if durations else None}
    scores = {
        'correctness': mean_score(correctness['acceptanceRate'], correctness['testPassRate']),
        'quality': mean_score(quality['reviewApprovalRate'], quality['firstTryRate']),
        'speed': (round(min(100.0, 100.0 * tokens_per_second / SPEED_TARGET_TOKENS_PER_SECOND), 1)
                  if tokens_per_second is not None else None),
    }
    present = [value for value in scores.values() if value is not None]
    scores['overall'] = round(sum(present) / len(present), 1) if present else None
    return {'scores': scores, 'correctness': correctness, 'quality': quality, 'speed': speed,
            'benchmark': benchmark, 'smallSample': finished < MIN_SAMPLE}


def mark_best(rows):
    """Add 'best': [dimensions] to each row: the highest score per dimension (ties share it).

    Only agents with at least MIN_SAMPLE attempts can be best, unless nobody has that many.
    """
    for row in rows:
        row['best'] = []
    for dimension in DIMENSIONS:
        scored = [row for row in rows if row['scores'][dimension] is not None]
        trusted = [row for row in scored if not row['smallSample']] or scored
        if not trusted:
            continue
        top = max(row['scores'][dimension] for row in trusted)
        for row in trusted:
            if row['scores'][dimension] == top:
                row['best'].append(dimension)
    return rows


def ranked(rows):
    """Overall score high to low; agents without any score last, then by name."""
    return sorted(rows, key=lambda row: (row['scores']['overall'] is None, -(row['scores']['overall'] or 0),
                                         row['name'].lower()))


# --- Database wiring ---------------------------------------------------------

def attempt_rows(agent_ids, since, task_type):
    """{agent_id: [row, ...]} for every finished real attempt in the period."""
    executions = (WorkerTaskResult.objects.filter(REAL_WORK, agent_id__in=agent_ids,
                                                  status__in=('COMPLETED', 'FAILED')))
    if since:
        executions = executions.filter(completed_at__gte=since)
    if task_type:
        executions = executions.filter(task__type=task_type)
    rows = {}
    for item in executions.values('agent_id', 'status', 'attempt', *RESULT_KEYS.values()):
        rows.setdefault(item['agent_id'], []).append(
            {'status': item['status'], 'attempt': item['attempt'],
             **{name: item[key] for name, key in RESULT_KEYS.items()}})

    # Standalone FR-21 tasks report through Task.test_result only; count them once, for their agent.
    standalone = (Task.objects.filter(benchmark_case__isnull=True, assigned_agent_id__in=agent_ids,
                                      test_result__isnull=False,
                                      status__in=('COMPLETED', 'FAILED'), worker_results__isnull=True))
    if since:
        standalone = standalone.filter(created_at__gte=since)
    if task_type:
        standalone = standalone.filter(type=task_type)
    for task in standalone.only('assigned_agent_id', 'status', 'attempts', 'test_result'):
        report = task.test_result if isinstance(task.test_result, dict) else {}
        rows.setdefault(task.assigned_agent_id, []).append(
            {'status': task.status, 'attempt': report.get('attempt') or task.attempts or 1,
             'duration_s': None, 'generation_duration_s': None, 'output_tokens': None,
             'cases': report.get('cases'), 'review': report.get('review')})
    return rows


def comparison(days=None, task_type=None, now=None):
    """The dashboard data: one ranked row per specialist, with the period and filters used."""
    since = (now or timezone.now()) - timedelta(days=days) if days else None
    agents = list(Agent.objects.exclude(role='MASTER').select_related('ai_model').order_by('pk'))
    ids = [agent.pk for agent in agents]
    attempts, benchmarks = attempt_rows(ids, since, task_type), get_scores(ids)
    rows = []
    for agent in agents:
        row = summarize(attempts.get(agent.pk, []), benchmarks.get(agent.pk))
        row.update({'agentId': str(agent.pk), 'name': agent.name, 'role': agent.role,
                    'modelName': agent.ai_model.ollama_name if agent.ai_model else '',
                    'online': agent.is_online()})
        rows.append(row)
    return {'agents': ranked(mark_best(rows)), 'days': days, 'type': task_type,
            'since': since.isoformat() if since else None, 'minSample': MIN_SAMPLE,
            'speedTargetTokensPerSecond': SPEED_TARGET_TOKENS_PER_SECOND,
            'types': sorted(dict(Task.TYPE_CHOICES))}


@endpoint('GET')
def agent_comparison(request):
    """GET /api/agents/comparison/?days=7|30|all&type=BACKEND -> the FR-27 dashboard data."""
    period = request.GET.get('days', '30')
    if period not in PERIODS:
        raise APIError('days must be 7, 30 or all.')
    task_type = request.GET.get('type', '').upper() or None
    if task_type and task_type not in dict(Task.TYPE_CHOICES):
        raise APIError('Choose a known task type.')
    return comparison(PERIODS[period], task_type)
