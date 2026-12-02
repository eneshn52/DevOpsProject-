"""FR-26 internal task summary, derived from a single committed database read."""
import json
from decimal import Decimal

from .models import Task
from .workspace_api import APIError


def same_json(left, right):
    """Compare stored and submitted JSON without equating booleans with numbers."""
    return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)


def standalone_attempt(value):
    """Task.attempts is a nonnegative integer; legacy submissions can use decimal strings."""
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 10:
        number = int(value)
        if str(number) == value:
            value = number
    return value if type(value) is int and 0 <= value <= 2147483647 else None


def validate_measurement(payload):
    if 'measurement' not in payload:
        return
    item = payload['measurement']
    if not isinstance(item, dict) or set(item) != {'version', 'duration_s', 'calls'}:
        raise APIError('Invalid execution measurement.')
    if type(item['version']) is not int or item['version'] != 1:
        raise APIError('Unsupported measurement version.')
    seconds = item['duration_s']
    if type(seconds) not in (int, float) or not 0 <= seconds <= 86400:
        raise APIError('Invalid measurement duration.')
    if 'duration_s' in payload and seconds != payload['duration_s']:
        raise APIError('Inconsistent measurement duration.')
    calls = item['calls']
    if not isinstance(calls, list) or len(calls) > 2:
        raise APIError('Invalid measurement calls.')
    call_fields = {'kind', 'prompt_tokens', 'completion_tokens'}
    for call, kind in zip(calls, ('generation', 'review')):
        if not isinstance(call, dict) or set(call) != call_fields or call['kind'] != kind:
            raise APIError('Invalid measurement call.')
        for key in ('prompt_tokens', 'completion_tokens'):
            count = call[key]
            if count is not None and (type(count) is not int or not 0 <= count <= 10_000_000):
                raise APIError('Invalid measured token count.')

    report = payload.get('testReport', payload)
    review = report.get('review') if isinstance(report, dict) else None
    if isinstance(review, dict) and (
            review.get('status') in ('approved', 'rejected') or report.get('source')) and len(calls) != 2:
        raise APIError('Missing review call evidence.')
    if not calls and (payload.get('generation_duration_s', 0) > 0 or payload.get('status') == 'COMPLETED'
                      or payload.get('output') or payload.get('source')):
        raise APIError('Missing generation call evidence.')
    for legacy, component in [('prompt_tokens', 'prompt_tokens'), ('output_tokens', 'completion_tokens')]:
        if legacy not in payload:
            continue
        count = payload[legacy]
        measured = calls[0][component] if calls else None
        # Older generation fields retain their initial zero if content validation
        # failed before output was accepted. The provider evidence survives that failure.
        if count == 0 and (measured is None or (payload.get('status') == 'FAILED' and not payload.get('output'))):
            continue
        if measured != count:
            raise APIError('Inconsistent generation token evidence.')


def _tokens(payload, component, tested):
    if 'measurement' in payload:
        counts = [call[component] for call in payload['measurement']['calls']]
        return None if None in counts else sum(counts)
    # Old workers substituted zero for missing counts and omitted review usage.
    value = payload.get('output_tokens' if component == 'completion_tokens' else component)
    if not tested and type(value) is int and value > 0:
        return value
    return None


def task_metrics(task_id):
    """Return the eight FR-26 fields. A missing task raises Task.DoesNotExist."""
    rows = list(Task.objects.filter(pk=task_id).values_list(
        'pk', 'status', 'attempts', 'test_result',
        'worker_results__attempt', 'worker_results__agent_id', 'worker_results__result', 'worker_results__prompt'))
    if not rows:
        raise Task.DoesNotExist(task_id)
    pk, status, claims, report = rows[0][:4]
    attempts = {number: (agent, result) for *_, number, agent, result, prompt in rows if number is not None}
    standalone = isinstance(report, dict) and all(
            result.get('testReport') != report for _, result in attempts.values())
    if standalone:
        number = standalone_attempt(report.get('attempt'))
        if number is not None and number not in attempts:
            attempts[number] = (report.get('executing_agent_id'), report)

    # The saved prompt describes only this lease's legacy token coverage.
    tested_leases = {number for *_, number, agent, result, prompt in rows
                     if prompt and prompt.endswith((
                         '\nImplement solve(value) as pure Python using builtins. Return exactly one .py file in the required files array.',
                         '\nImplement solve(value) as pure Python using builtins. Return only raw Python source without Markdown fences.'))}
    # Without evidence for each numbered claim, earlier execution is unknowable.
    complete = sum(1 for number in attempts if 1 <= number <= claims) == claims
    if not attempts and status in ('COMPLETED', 'IN_PROGRESS'):
        complete = False
    if not attempts and status == 'FAILED' and not claims:
        complete = False
    agents = {agent for agent, _ in attempts.values()}
    summary = dict(task_id=pk, agent_id=next(iter(agents)) if complete and len(agents) == 1 else None,
                   duration_ms=None, prompt_tokens=None, completion_tokens=None, total_tokens=None,
                   retries=max(0, len(attempts) - 1) if complete else None,
                   passed={'COMPLETED': True, 'FAILED': False}.get(status))
    if not complete or not attempts:
        return summary
    durations = []
    for _, result in attempts.values():
        seconds = result.get('measurement', {}).get('duration_s', result.get('duration_s'))
        if seconds is not None:
            durations.append(Decimal(str(seconds)))
    if len(durations) == len(attempts):
        summary['duration_ms'] = round(sum(durations) * 1000)
    for key in ('prompt_tokens', 'completion_tokens'):
        counts = [_tokens(result, key, number in tested_leases or 'testReport' in result or result is report)
                  for number, (_, result) in attempts.items()]
        if None not in counts:
            summary[key] = sum(counts)
    if summary['prompt_tokens'] is not None and summary['completion_tokens'] is not None:
        summary['total_tokens'] = summary['prompt_tokens'] + summary['completion_tokens']
    return summary
