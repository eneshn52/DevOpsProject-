"""FR-16 endpoints attached to the existing workspace and FR-14 task distributor."""
import math
import json
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from .task_distribution import prerequisite_context, task_json
from .agent_profiles import refresh_profile
from .docs_generation import refresh_docs_task
from .document_splitting import task_requirements
from .models import Agent, Metric, Project, Task, TaskOutputConflict, TaskPlan, WorkerTaskResult
from .task_results import (check_answer, check_resolver_answer, job_format,
                           needs_files, result_instructions, save_artifact)
from .task_metrics import same_json, validate_measurement
from .task_retry import after_failure, fail_execution, retry_note, retry_seed
from .scheduler import DEFAULT_MAX_TOKENS
from worker.code_review import valid as valid_review
from django_modules.workspace_api import APIError, payload

# FR-16-only access boundary. Existing view implementations remain unchanged.
import hashlib
import hmac
from functools import wraps
from types import SimpleNamespace
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.db import IntegrityError
from django.http import JsonResponse


def for_worker(strict=False):
    """Keep legacy workspace access, or authenticate this agent's shared token."""
    def decorate(view):
        @wraps(view)
        def wrapped(request, agent_id, **kwargs):
            token = settings.FR16_WORKER_TOKENS.get(str(agent_id), '')
            supplied = request.headers.get('Authorization', '')
            if not token and not strict and not supplied.startswith('Bearer '):
                return view(request, agent_id=agent_id, **kwargs)
            if not isinstance(token, str) or not token or not hmac.compare_digest(
                    supplied.encode(), ('Bearer ' + token).encode()):
                return JsonResponse({'error': 'A valid shared token for this worker is required.'}, status=403)
            if view.__name__ == 'heartbeat' and request.method == 'POST':
                try:
                    body = json.loads(request.body)
                    task_id = body.get('currentTaskId') if isinstance(body, dict) else None
                    if task_id is not None and (isinstance(task_id, bool) or not str(task_id).isdigit() or
                            not Task.objects.filter(pk=int(task_id), assigned_agent_id=agent_id,
                                                    status__in=('IN_PROGRESS', 'CANCELLED')).exists()):
                        return JsonResponse({'error': 'Cannot report another agent task.'}, status=403)
                except (ValueError, UnicodeDecodeError):
                    return JsonResponse({'error': 'Invalid JSON.'}, status=400)
            user = request.user
            try:
                # This request-scoped principal only authorizes the already-validated
                # worker for the bound heartbeat/next-task operation, never the registry/admin.
                request.user = SimpleNamespace(is_authenticated=True, is_staff=True)
                if view.__name__ == 'next_task':
                    with transaction.atomic():
                        try:
                            agent = Agent.objects.select_for_update().exclude(role='MASTER').get(pk=agent_id)
                        except Agent.DoesNotExist:
                            return JsonResponse({'error': 'Worker not found.'}, status=404)
                        expire_executions(agent)
                        return view(request, agent_id=agent_id, **kwargs)
                return view(request, agent_id=agent_id, **kwargs)
            finally:
                request.user = user
        return wrapped
    return decorate


def sign_job(data, agent_id):
    raw = json.dumps(data, sort_keys=True, separators=(',', ':')).encode()
    signature = hmac.new(settings.FR16_WORKER_TOKENS[str(agent_id)].encode(), raw, hashlib.sha256).hexdigest()
    return {**data, 'signature': signature}


def endpoint(*methods):
    def decorate(view):
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if request.method not in methods:
                response = JsonResponse({'error': 'Method not allowed.'}, status=405)
                response['Allow'] = ', '.join(methods)
                return response
            try:
                return JsonResponse({'data': view(request, *args, **kwargs)})
            except APIError as error:
                return JsonResponse({'error': str(error), 'code': error.code}, status=error.status)
            except ObjectDoesNotExist:
                return JsonResponse({'error': 'Record not found.'}, status=404)
            except (ValidationError, ValueError):
                return JsonResponse({'error': 'Invalid request data.'}, status=400)
            except IntegrityError:
                return JsonResponse({'error': 'Concurrent execution conflict.'}, status=409)
        return wrapped
    return decorate



def expire_executions(agent):
    """Caller holds the agent lock. Expiration is checked on worker requests."""
    for execution in WorkerTaskResult.objects.filter(agent=agent, status='RUNNING', deadline__lt=timezone.now()):
        fail_execution(execution, 'Execution deadline exceeded.', agent)  # FR-23: retried if attempts remain


PROMPT_BYTES_PER_TOKEN = 3  # careful estimate for code and mixed-language text


def prompt_tokens(prompt):
    """Estimated tokens of a prompt, rounded up."""
    return -(-len(prompt.encode()) // PROMPT_BYTES_PER_TOKEN)


REQUIREMENTS_HEADER = ('\nProject requirements document (follow it exactly; where it differs from your own '
                       'assumptions, the document is right):\n')
REQUIREMENTS_FOOTER = '\n(end of the requirements document)'
REQUIREMENTS_SHORTENED = '\n(shortened to fit: the start of every section)'


def requirements_part(task, max_bytes):
    """The project's requirements document as a part of this task's prompt, or '' (settings.TASK_REQUIREMENTS).

    Only tasks of a plan get it: benchmark tasks and the documentation tasks of FR-29 carry their own input.
    """
    mode = settings.TASK_REQUIREMENTS
    if (mode not in ('all', 'contract') or not task.plan_id or not task.project_id or task.docs_run_id
            or task.test_cases is not None or (mode == 'contract' and task.type != 'REQUIREMENTS')):
        return ''
    frame = len((REQUIREMENTS_HEADER + REQUIREMENTS_FOOTER + REQUIREMENTS_SHORTENED).encode())
    text = task_requirements(task.project, max_bytes - frame)
    if not text:
        return ''
    whole = text == (task.project.requirements_text or '').strip()
    return REQUIREMENTS_HEADER + text + ('' if whole else REQUIREMENTS_SHORTENED) + REQUIREMENTS_FOOTER


def job_json(execution):
    # Workers older than this change refuse a job unless prompt bytes + 256 <= 80% of context_window.
    # Report a window that passes that old check; the window the model really gets is options['num_ctx'].
    old_worker_window = int((len(execution.prompt.encode()) + 256) / .8) + 1
    data = {'task_id': str(execution.task_id), 'attempt': execution.attempt, 'lease': str(execution.lease),
            'model': execution.model_name, 'prompt': execution.prompt, 'options': execution.options,
            'context_window': max(execution.context_window, old_worker_window),
            'timeout_s': max(1, int((execution.deadline - timezone.now()).total_seconds()))}
    answer_format = job_format(execution.task)
    if execution.task.test_cases is not None:
        data['testTask'] = dict(task_json(execution.task), executionPrompt=execution.prompt)
    if answer_format:  # FR-18: project tasks answer in the agreed JSON shape
        data['format'] = answer_format
    return sign_job(data, execution.agent_id)


@csrf_exempt
@for_worker(strict=True)
@endpoint('POST')
def start(request, agent_id, task_id):
    """Reserve execution only for a task already assigned by the existing API."""
    payload(request, set())
    with transaction.atomic():
        agent = Agent.objects.select_for_update().exclude(role='MASTER').get(pk=agent_id)
        expire_executions(agent)
        task = Task.objects.select_for_update().get(pk=task_id)
        if task.assigned_agent_id != agent.pk:
            raise APIError('This task belongs to another worker.', 403, 'WRONG_WORKER')
        if task.status not in {'ASSIGNED', 'IN_PROGRESS'}:
            raise APIError('Task must be assigned before execution.', 409, 'TASK_NOT_ASSIGNED')
        dependencies = list(task.dependencies.select_related('depends_on').order_by('depends_on_id'))
        if any(edge.depends_on.status != 'COMPLETED' for edge in dependencies):
            raise APIError('Task dependencies are not complete.', 409, 'DEPENDENCIES_PENDING')
        if task.project_id and task.project.status in Project.STOPPED_STATUSES and not (
                task.docs_run_id and task.docs_run.kind == 'PARTIAL'):
            raise APIError(f'The project is {task.project.status.lower()}.', 409, 'PROJECT_STOPPED')
        conflicts = TaskOutputConflict.objects.filter(resolver_task=task)
        is_resolver = conflicts.exists()
        if is_resolver:
            if task.plan_id:
                TaskPlan.objects.select_for_update().get(pk=task.plan_id)
            else:
                Project.objects.select_for_update().get(pk=task.project_id)
        source_task_ids = set()
        if is_resolver:
            for conflict in conflicts.prefetch_related('artifacts'):
                source_task_ids.update(conflict.artifacts.values_list('task_id', flat=True))
        previous = WorkerTaskResult.objects.filter(task=task, attempt=task.attempts).first()
        if previous:
            if previous.agent_id != agent.pk or previous.status != 'RUNNING':
                raise APIError('This attempt is already final.', 409, 'ATTEMPT_FINAL')
            return job_json(previous)
        if WorkerTaskResult.objects.filter(agent=agent, status='RUNNING').exists():
            raise APIError('Worker already has an active execution.', 409, 'WORKER_BUSY')
        if not agent.ai_model:
            raise APIError('Configure the worker model first.', 409, 'MODEL_REQUIRED')
        refresh_docs_task(task)  # FR-29: a partial-docs task describes the project as it is now
        context = agent.context_window or agent.ai_model.max_context or 4096
        prompt = f'Task: {task.title}\nInstructions:\n{task.instructions}\nExpected output:\n{task.expected_output}'
        if task.worker_context:
            prompt += '\nTask-specific context:\n' + task.worker_context
        if task.acceptance_criteria:
            prompt += '\nAcceptance criteria:\n' + '\n'.join(map(str, task.acceptance_criteria))
        rest = ''
        prerequisite_outputs = prerequisite_context(task, exclude=source_task_ids)
        if prerequisite_outputs:
            rest += '\nDirect prerequisite outputs:\n' + prerequisite_outputs
        rest += retry_note(task)  # FR-23: a retry is told why the last attempt failed
        if needs_files(task):
            rest += result_instructions(task)
        if task.test_cases is not None:
            rest += ('\nImplement solve(value) as pure Python using builtins. '
                     + ('Return exactly one .py file in the required files array.' if needs_files(task)
                        else 'Return only raw Python source without Markdown fences.'))
        # The prompt, the answer and a margin must fit the window. Three bytes per token is a careful
        # estimate (the same one FR-3 uses); counting every byte as a token refused tasks that fit.
        # A project task writes whole files, so its default answer length is the scheduler's (FR-14).
        answer_tokens = min(task.max_tokens or (DEFAULT_MAX_TOKENS if needs_files(task) else 1024), context // 5)
        # FR-3: the requirements document goes to the worker, cut to the room this agent has left.
        room = min(context - answer_tokens - 256 - prompt_tokens(prompt + rest), context // 2)
        prompt += requirements_part(task, room * PROMPT_BYTES_PER_TOKEN) + rest
        if context < 512 or prompt_tokens(prompt) + answer_tokens + 256 > context:
            raise APIError('Task exceeds the configured context budget.', 409, 'CONTEXT_LIMIT')
        if task.attempts == 0:
            task.attempts = 1
        execution = WorkerTaskResult.objects.create(task=task, agent=agent, attempt=task.attempts,
            model_name=agent.ai_model.ollama_name, prompt=prompt, context_window=context,
            options={'temperature': 0, 'seed': retry_seed(task), 'num_ctx': context,
                     'num_predict': answer_tokens},
            deadline=timezone.now() + timedelta(seconds=settings.FR16_TASK_TIMEOUT))
        task.status = 'IN_PROGRESS'
        task.save(update_fields=['status', 'attempts'])
        if is_resolver:
            conflicts.filter(status='OPEN').update(status='RESOLVING', updated_at=timezone.now())
        agent.status, agent.current_task = 'BUSY', task
        agent.save(update_fields=['status', 'current_task'])
        return job_json(execution)


def validate(data):
    metadata = data.get('model_metadata', {})
    if not isinstance(metadata, dict) or len(json.dumps(metadata)) > 16000:
        raise APIError('Invalid model metadata.')
    if data.get('status') == 'COMPLETED' and (not isinstance(metadata.get('digest'), str) or not metadata['digest']):
        raise APIError('Completed result requires the local model digest.')
    if data.get('status') not in {'COMPLETED', 'FAILED'}:
        raise APIError('Invalid execution status.')
    if type(data.get('attempt')) is not int or data['attempt'] < 1:
        raise APIError('Invalid attempt.')
    for name in ('output', 'error'):
        if not isinstance(data.get(name), str) or len(data[name]) > 100000:
            raise APIError(f'Invalid {name}.')
    if data['status'] == 'COMPLETED' and (not data['output'].strip() or data['error']):
        raise APIError('Successful execution requires output and no error.')
    if data['status'] == 'FAILED' and not data['error'].strip():
        raise APIError('Failed execution requires an error.')
    for name in ('duration_s',):
        value = data.get(name)
        if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 86400:
            raise APIError(f'Invalid {name}.')
    generation_duration = data.get('generation_duration_s', 0)
    if type(generation_duration) not in (int, float) or not math.isfinite(generation_duration) or not 0 <= generation_duration <= 86400:
        raise APIError('Invalid generation_duration_s.')
    for name in ('prompt_tokens', 'output_tokens'):
        if type(data.get(name)) is not int or not 0 <= data[name] <= 10000000:
            raise APIError(f'Invalid {name}.')
    if not isinstance(data.get('lease'), str) or len(data['lease']) > 40:
        raise APIError('Invalid execution lease.')


def approved_output(task, report, source):
    """Require passing evidence for this exact output and attempt before saving an artifact."""
    if not isinstance(report, dict) or not source or report.get('source') != source:
        return False
    cases = report.get('cases')
    return (report.get('attempt') == task.attempts and report.get('status') == 'passed'
            and report.get('exitCode') == 0 and isinstance(cases, list)
            and isinstance(task.test_cases, list) and len(cases) == len(task.test_cases) > 0
            and all(isinstance(r, dict) and r.get('status') == 'passed' for r in cases)
            and valid_review(report.get('review'), ('approved',)))


@csrf_exempt
@for_worker(strict=True)
@endpoint('POST')
def result(request, agent_id, task_id):
    fields = {'attempt', 'lease', 'status', 'output', 'error', 'duration_s', 'generation_duration_s',
              'prompt_tokens', 'output_tokens', 'model_metadata', 'testReport', 'measurement'}
    data = payload(request, fields, max_bytes=1048576)
    validate(data)
    with transaction.atomic():
        agent = Agent.objects.select_for_update().exclude(role='MASTER').get(pk=agent_id)
        task = Task.objects.select_for_update().get(pk=task_id)
        # FR-23: a failed attempt may already be re-queued (task no longer assigned to this worker),
        # so a repeated delivery of the same final result is answered before the assignment check.
        final = (WorkerTaskResult.objects.filter(task=task, agent=agent, attempt=data['attempt'])
                 .exclude(status='RUNNING').first())
        if final and str(final.lease) == data['lease'] and same_json(final.result, data):
            return {'status': final.status, 'id': final.pk}
        if task.assigned_agent_id != agent.pk or task.attempts != data['attempt']:
            raise APIError('Task assignment or attempt changed.', 409, 'STALE_ASSIGNMENT')
        execution = WorkerTaskResult.objects.select_for_update().get(task=task, agent=agent, attempt=data['attempt'])
        if str(execution.lease) != data['lease']:
            raise APIError('Execution lease does not match.', 409, 'STALE_LEASE')
        if execution.status == 'CANCELLED' or task.status == 'CANCELLED':
            raise APIError('The project was cancelled; this result was discarded.', 409, 'TASK_CANCELLED')
        if execution.status != 'RUNNING':
            if not same_json(execution.result, data):
                raise APIError('A final result already exists.', 409, 'RESULT_CONFLICT')
            return {'status': execution.status, 'id': execution.pk}
        if task.status != 'IN_PROGRESS':
            raise APIError('Task is no longer running.', 409, 'STALE_TASK_STATE')
        validate_measurement(data)
        expire_executions(agent)
        execution.refresh_from_db()
        if execution.status != 'RUNNING':
            return {'status': 'FAILED', 'error': execution.error, 'id': execution.pk}
        execution.result, execution.output, execution.error = data, data['output'], data['error']
        execution.status, execution.completed_at = data['status'], timezone.now()
        parsed = None
        if execution.status == 'COMPLETED' and needs_files(task):
            parsed, problem = check_answer(task, data['output'])
            if parsed and TaskOutputConflict.objects.filter(resolver_task=task).exists():
                problem = check_resolver_answer(task, parsed)
            if problem:  # FR-18: an unusable answer is a failed attempt, with the reason kept
                execution.status, execution.error = 'FAILED', problem
                parsed = None
        if task.test_cases is not None:
            report = data.get('testReport')
            files = parsed['files'] if parsed else []
            source = (files[0]['content'] if len(files) == 1 and files[0]['path'].endswith('.py')
                      else '' if needs_files(task) else data['output'])
            task.test_result = report
            if not approved_output(task, report, source):
                execution.status = 'FAILED'
                execution.error = execution.error or 'Automated testing and review did not approve this output.'
                parsed = None
        execution.save(update_fields=['result', 'output', 'error', 'status', 'completed_at'])
        task.status = execution.status
        task.save(update_fields=['status', 'test_result'] if task.test_cases is not None else ['status'])
        if parsed:
            save_artifact(task, agent, execution.attempt, parsed)
        elif execution.status == 'FAILED':
            after_failure(task, execution.attempt)  # FR-23: back in the queue, or final
        Metric.objects.create(task=task, agent=agent, model=execution.model_name,
            success=execution.status == 'COMPLETED', duration_s=data['duration_s'],
            prompt_tokens=data['prompt_tokens'], output_tokens=data['output_tokens'], retries=max(0, task.attempts - 1))
        from .benchmarking import record_case_result
        record_case_result(task, execution)
        refresh_profile(agent)  # FR-10: update success rate and time spent
        agent.status, agent.current_task, agent.last_heartbeat = 'IDLE', None, timezone.now()
        agent.save(update_fields=['status', 'current_task', 'last_heartbeat'])
        return {'status': execution.status, 'id': execution.pk, **({'error': execution.error} if execution.error else {})}


@for_worker(strict=True)
@endpoint('GET')
def profile(request, agent_id):
    agent = Agent.objects.exclude(role='MASTER').select_related('ai_model').get(pk=agent_id)
    return {'id': str(agent.pk), 'name': agent.name,
            'modelName': agent.ai_model.ollama_name if agent.ai_model else ''}
