# apps/finance/ai.py
"""
The one place Finance talks to Claude (Anthropic).

AI is optional and OFF until an administrator turns it on in Finance Settings, because bills
and figures leave the company's computer when it is used. The API key is never stored in the
database: put ANTHROPIC_API_KEY=... in backend/.env (read at start-up by config/settings.py).

Everything that uses AI — bill capture, Ask your books, variance write-ups — has an offline
engine that works without it; AI makes the answers better, never required.
"""

import os

MODEL = os.environ.get('ANTHROPIC_MODEL', '').strip() or 'claude-opus-5-5'   # set ANTHROPIC_MODEL in backend/.env to change it
FALLBACK_BETA = 'server-side-fallback-2026-07-01'


class AIUnavailable(Exception):
    """AI is switched off, has no key, or the request failed — the caller falls back to its offline engine."""


def key_present():
    return bool(os.environ.get('ANTHROPIC_API_KEY') or os.environ.get('ANTHROPIC_AUTH_TOKEN'))


def status(tenant):
    from .services import get_settings
    enabled = get_settings(tenant).ai_enabled
    return {'enabled': enabled, 'key_present': key_present(), 'ready': enabled and key_present(), 'model': MODEL}


def _client():
    try:
        import anthropic
    except ImportError as exc:                              # requirements not installed yet
        raise AIUnavailable('The anthropic package is not installed — run start.bat once to install it.') from exc
    return anthropic, anthropic.Anthropic(timeout=120.0, max_retries=2)


def create(tenant, **kwargs):
    """
    messages.create with the company's AI switch checked first. Returns the response message.
    Raises AIUnavailable with a plain-English reason on any failure (including a refusal).
    """
    st = status(tenant)
    if not st['enabled']:
        raise AIUnavailable('AI is switched off in Finance Settings.')
    if not st['key_present']:
        raise AIUnavailable('No Anthropic API key — add ANTHROPIC_API_KEY to backend/.env and restart.')
    anthropic, client = _client()
    kwargs.setdefault('max_tokens', 16000)
    try:
        response = client.beta.messages.create(model=MODEL, betas=[FALLBACK_BETA], fallbacks='default', **kwargs)
    except anthropic.AuthenticationError as exc:
        raise AIUnavailable('The Anthropic API key was rejected — check ANTHROPIC_API_KEY in backend/.env.') from exc
    except anthropic.RateLimitError as exc:
        raise AIUnavailable('The AI service is busy (rate limit). Try again in a minute.') from exc
    except anthropic.BadRequestError as exc:
        raise AIUnavailable(f'The AI service could not read this request: {exc.message}') from exc
    except anthropic.APIStatusError as exc:
        raise AIUnavailable(f'The AI service returned an error ({exc.status_code}). Try again later.') from exc
    except anthropic.APIConnectionError as exc:
        raise AIUnavailable('Could not reach the AI service — check the internet connection.') from exc
    if response.stop_reason == 'refusal':
        raise AIUnavailable('The AI declined this request.')
    return response


def text_of(response):
    return '\n'.join(b.text for b in response.content if b.type == 'text').strip()
