from dataclasses import dataclass
import os
from pathlib import Path
import threading
from time import perf_counter
from urllib.parse import urlparse

import httpx


DEFAULT_MODEL = 'gpt-6-luna'
DEFAULT_BASE_URL = 'https://api.openai.com/v1'
HTTP_TIMEOUT = httpx.Timeout(25.0, connect=5.0)
HTTP_LIMITS = httpx.Limits(max_connections=20, max_keepalive_connections=10)

MODEL_PRICING_PER_1M: dict[str, tuple[float, float] | None] = {
    'gpt-4.1-mini': (0.40, 1.60),
    'gpt-4.1': (2.00, 8.00),
    'gpt-4o-mini': (0.15, 0.60),
    'gpt-6-luna': None,
    'deepseek-chat': (0.27, 1.10),
    'gemini-2.5-flash': (0.15, 0.60),
}

_CLIENT_LOCK = threading.Lock()
_HTTP_CLIENT: httpx.Client | None = None


@dataclass(frozen=True, slots=True)
class LLMResponse:
    message: dict
    meta: dict


def _http_client() -> httpx.Client:
    global _HTTP_CLIENT
    client = _HTTP_CLIENT
    if client is not None and not client.is_closed:
        return client
    with _CLIENT_LOCK:
        if _HTTP_CLIENT is None or _HTTP_CLIENT.is_closed:
            _HTTP_CLIENT = httpx.Client(timeout=HTTP_TIMEOUT, limits=HTTP_LIMITS)
        return _HTTP_CLIENT


def close_client() -> None:
    global _HTTP_CLIENT
    with _CLIENT_LOCK:
        if _HTTP_CLIENT is not None and not _HTTP_CLIENT.is_closed:
            _HTTP_CLIENT.close()
        _HTTP_CLIENT = None


def post_json(url: str, *, headers: dict[str, str], json: dict) -> httpx.Response:
    """Single HTTP adapter seam for chat-completion requests (uses a pooled client)."""
    return _http_client().post(url, headers=headers, json=json)


def load_dotenv(env_path: str | Path | None = None) -> bool:
    path = Path(env_path) if env_path else Path(__file__).resolve().parents[1] / '.env'
    if not path.is_file():
        return False
    for raw_line in path.read_text(encoding='utf-8').splitlines():
        line = raw_line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        if key:
            os.environ.setdefault(key, value)
    return True


def api_key() -> str | None:
    if 'OPENAI_API_KEY' in os.environ:
        return os.environ['OPENAI_API_KEY'].strip() or None
    return (os.environ.get('LLM_API_KEY') or '').strip() or None


def base_url() -> str:
    raw = (os.getenv('LLM_BASE_URL') or DEFAULT_BASE_URL).strip().rstrip('/')
    parsed = urlparse(raw)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        raise ValueError('LLM_BASE_URL must be a valid http or https URL.')
    return raw


def _hostname() -> str:
    return (urlparse(base_url()).hostname or '').lower()


def is_openai_url() -> bool:
    return _hostname() == 'api.openai.com'


def provider_name() -> str:
    host = _hostname()
    if host == 'api.openai.com':
        return 'openai'
    if host == 'openrouter.ai' or host.endswith('.openrouter.ai'):
        return 'openrouter'
    if host == 'deepseek.com' or host.endswith('.deepseek.com'):
        return 'deepseek'
    if host == 'generativelanguage.googleapis.com':
        return 'gemini'
    if host in ('localhost', '127.0.0.1', '::1'):
        return 'local-server'
    return 'openai-compatible'


def model_for(task: str = 'default') -> str:
    if not api_key():
        return 'local rules'
    if task == 'extraction':
        return (os.getenv('EXTRACTION_MODEL') or os.getenv('LLM_MODEL') or DEFAULT_MODEL).strip()
    if task == 'agent':
        return (os.getenv('AGENT_MODEL') or os.getenv('LLM_MODEL') or DEFAULT_MODEL).strip()
    return (os.getenv('LLM_MODEL') or DEFAULT_MODEL).strip()


def routing_summary() -> dict:
    configured = bool(api_key())
    try:
        parsed = urlparse(base_url())
        host_display = parsed.netloc or base_url()
        provider = provider_name() if configured else 'local'
    except ValueError:
        host_display = 'invalid'
        provider = 'invalid'
    return {
        'mode': model_for('default'),
        'extraction_model': model_for('extraction'),
        'agent_model': model_for('agent'),
        'default_model': DEFAULT_MODEL,
        'provider': provider,
        'base_url_host': host_display,
    }


def estimate_cost_usd(model: str, prompt_tokens: int | None, completion_tokens: int | None) -> float | None:
    if prompt_tokens is None and completion_tokens is None:
        return None
    pricing = MODEL_PRICING_PER_1M.get(model)
    if pricing is None:
        return None
    input_rate, output_rate = pricing
    cost = ((prompt_tokens or 0) * input_rate + (completion_tokens or 0) * output_rate) / 1_000_000
    return round(cost, 6)


def complete(messages: list[dict], *, task: str = 'agent', **settings) -> LLMResponse:
    """Execute a chat completion and return both the assistant message and call telemetry metadata."""
    model = model_for(task)
    key = api_key()
    if not key:
        raise ValueError('No LLM API key is configured.')
    endpoint = f'{base_url()}/chat/completions'
    payload = {'model': model, 'messages': messages, **settings}
    if is_openai_url():
        payload['store'] = False
        if 'tools' in payload and model.startswith('gpt-6') and 'reasoning_effort' not in payload:
            payload['reasoning_effort'] = 'none'

    started = perf_counter()
    response = post_json(endpoint, headers={'Authorization': f'Bearer {key}'}, json=payload)
    response.raise_for_status()
    data = response.json()
    latency_ms = round((perf_counter() - started) * 1000, 2)

    choices = data.get('choices')
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict) or 'message' not in choices[0]:
        raise ValueError('Model response did not contain a valid completion message.')

    usage = data.get('usage') or {}
    prompt_tokens = usage.get('prompt_tokens')
    completion_tokens = usage.get('completion_tokens')
    total_tokens = usage.get('total_tokens')
    if total_tokens is None and (prompt_tokens is not None or completion_tokens is not None):
        total_tokens = (prompt_tokens or 0) + (completion_tokens or 0)

    meta = {
        'provider': provider_name(),
        'model': model,
        'latency_ms': latency_ms,
        'prompt_tokens': prompt_tokens,
        'completion_tokens': completion_tokens,
        'total_tokens': total_tokens,
        'cost_usd': estimate_cost_usd(model, prompt_tokens, completion_tokens),
    }
    return LLMResponse(message=choices[0]['message'], meta=meta)


def chat_message(messages: list[dict], *, task: str = 'agent', **settings) -> dict:
    """Convenience helper returning only the assistant message dictionary."""
    return complete(messages, task=task, **settings).message
