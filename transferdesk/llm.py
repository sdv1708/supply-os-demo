from contextvars import ContextVar
import os
from pathlib import Path
from urllib.parse import urlparse


DEFAULT_MODEL = 'gpt-6-luna'
DEFAULT_BASE_URL = 'https://api.openai.com/v1'

MODEL_PRICING_PER_1M = {
    'gpt-4.1-mini': (0.40, 1.60),
    'gpt-4.1': (2.00, 8.00),
    'gpt-4o-mini': (0.15, 0.60),
    'gpt-6-luna': None,
    'deepseek-chat': (0.27, 1.10),
    'gemini-2.5-flash': (0.15, 0.60),
}

_LAST_META: ContextVar[dict | None] = ContextVar('transferdesk_llm_meta', default=None)


def load_dotenv(env_path: str | Path | None = None):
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
    return (os.getenv('LLM_BASE_URL') or DEFAULT_BASE_URL).strip().rstrip('/')


def is_openai_url() -> bool:
    return 'api.openai.com' in base_url().lower()


def provider_name() -> str:
    url = base_url().lower()
    if 'api.openai.com' in url:
        return 'openai'
    if 'openrouter.ai' in url:
        return 'openrouter'
    if 'deepseek' in url:
        return 'deepseek'
    if 'generativelanguage.googleapis.com' in url:
        return 'gemini'
    if 'localhost' in url or '127.0.0.1' in url:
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
    return {
        'mode': model_for('default'),
        'extraction_model': model_for('extraction'),
        'agent_model': model_for('agent'),
        'default_model': DEFAULT_MODEL,
        'provider': provider_name() if configured else 'local',
        'base_url_host': urlparse(base_url()).netloc or base_url(),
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


def set_last_call_meta(meta: dict | None) -> None:
    _LAST_META.set(meta)


def pop_last_call_meta() -> dict | None:
    meta = _LAST_META.get()
    _LAST_META.set(None)
    return meta
