"""FR-4: a worker registers with the master by sending its name, model and hardware.

POST /api/agents/register/ creates the specialist when the name is new and updates it when the
name exists, so a worker can send the same request every time it starts. The caller is a signed-in
staff user, a request from the master's own computer, or a worker holding WORKER_REGISTRATION_TOKEN.
The registration token opens this endpoint only. It does not replace the per-agent token of FR-16:
before the new agent may execute tasks, its token is added to FR16_WORKER_TOKENS on the master.
"""
import hmac
from types import SimpleNamespace

from django.conf import settings
from django.db import transaction
from django.views.decorators.csrf import csrf_exempt

from .models import AIModel, Agent
from .workspace_api import (APIError, MAX_SPECIALISTS, SPECIALIST_ROLES, agent_json, endpoint, payload, text,
                            workspace_lock)

FIELDS = {'name', 'modelName', 'hardware', 'contextWindow', 'role', 'machine'}
HARDWARE_TEXT = ('os', 'cpu', 'gpu')
HARDWARE_NUMBERS = {'cpuCount': 4096, 'ramGb': 65536, 'vramGb': 65536}  # name: largest accepted value


def clean_hardware(value):
    """Return the hardware description with only known keys and sane values; raise APIError otherwise."""
    if not isinstance(value, dict):
        raise APIError('hardware must be an object.')
    unknown = set(value) - set(HARDWARE_TEXT) - set(HARDWARE_NUMBERS)
    if unknown:
        raise APIError(f'Unknown hardware fields: {", ".join(sorted(unknown))}.')
    clean = {}
    for key in HARDWARE_TEXT:
        item = value.get(key)
        if item is None or item == '':
            continue
        if not isinstance(item, str) or len(item) > 100:
            raise APIError(f'hardware.{key} must be text of at most 100 characters.')
        if item.strip():
            clean[key] = item.strip()
    for key, largest in HARDWARE_NUMBERS.items():
        item = value.get(key)
        if item is None:
            continue
        whole = key == 'cpuCount'
        if isinstance(item, bool) or not isinstance(item, int if whole else (int, float)) or not 0 < item <= largest:
            raise APIError(f'hardware.{key} must be a {"whole " if whole else ""}number between 0 and {largest}.')
        clean[key] = item if whole else round(float(item), 1)
    return clean


def with_registration_token(view):
    """Let a worker in with the registration token; every other caller meets the usual workspace rules."""
    def wrapped(request, *args, **kwargs):
        token = settings.WORKER_REGISTRATION_TOKEN
        supplied = request.headers.get('Authorization', '')
        if not (isinstance(token, str) and token and supplied.startswith('Bearer ')
                and hmac.compare_digest(supplied.encode(), ('Bearer ' + token).encode())):
            return view(request, *args, **kwargs)
        user = request.user
        try:
            # Request-scoped principal for this one call; it is never stored and opens no other endpoint.
            request.user = SimpleNamespace(is_authenticated=True, is_staff=True)
            return view(request, *args, **kwargs)
        finally:
            request.user = user
    return wrapped


@csrf_exempt
@with_registration_token
@endpoint('POST')
def register(request):
    """Create the specialist named in the request, or update it when a specialist has that name."""
    data = payload(request, FIELDS)
    name = text(data, 'name', '', 100, True)
    hardware = clean_hardware(data['hardware']) if 'hardware' in data else None
    context = data.get('contextWindow')
    if context is not None and (type(context) is not int or not 1 <= context <= 1048576):
        raise APIError('contextWindow must be a positive integer or null.')
    role = text(data, 'role', '', 20)
    if role and role not in SPECIALIST_ROLES:
        raise APIError('Choose a supported specialist role.')
    with transaction.atomic():
        workspace_lock()
        matches = list(Agent.objects.exclude(role='MASTER').select_for_update().filter(name__iexact=name))
        if len(matches) > 1:
            raise APIError('Several specialists share this name; rename one of them on the master.', 409, 'AMBIGUOUS_NAME')
        created = not matches
        if created:
            if Agent.objects.exclude(role='MASTER').count() >= MAX_SPECIALISTS:
                raise APIError('The workspace supports five specialists.', 409, 'AGENT_LIMIT')
            if context is None:
                raise APIError('Send contextWindow when registering a new specialist; without it the scheduler gives it no tasks.')
            agent = Agent(name=name, role='GENERAL', status='OFFLINE')
        else:
            agent = matches[0]
        model_name = text(data, 'modelName', agent.ai_model.ollama_name if agent.ai_model_id else '', 100, True)
        agent.ai_model, _ = AIModel.objects.get_or_create(ollama_name=model_name)
        if hardware is not None:
            agent.hardware = hardware
        if context is not None:
            agent.context_window = context
        if role:
            agent.role = role
        if 'machine' in data:
            agent.machine = text(data, 'machine', '', 100)
        agent.full_clean()
        agent.save()
    answer = {**agent_json(agent), 'created': created,
              'tokenConfigured': bool(settings.FR16_WORKER_TOKENS.get(str(agent.pk)))}
    return answer, 201 if created else 200
