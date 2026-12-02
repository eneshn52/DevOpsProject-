"""FR-26 provider evidence for one execution, independent of its verdict."""


def begin_call(calls, kind):
    call = {'kind': kind, 'prompt_tokens': None, 'completion_tokens': None}
    if calls is not None:
        calls.append(call)
    return call


def record_usage(call, envelope):
    if isinstance(envelope, dict):
        for provider, key in [('prompt_eval_count', 'prompt_tokens'), ('eval_count', 'completion_tokens')]:
            count = envelope.get(provider)
            if type(count) is int and 0 <= count <= 10_000_000:
                call[key] = count


def measurement(calls, duration_s):
    return {'version': 1, 'duration_s': duration_s, 'calls': calls}
