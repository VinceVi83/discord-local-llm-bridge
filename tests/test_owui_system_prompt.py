"""Default system prompt test: topic_params falls back to the default agent/constant, topic prompt wins (no network, no LLM)."""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.conf_manager import cfg
from common.owui_client import owui, OWUI_DEFAULT_SYSTEM_PROMPT

BAR_OPTIONS = {"title": "system prompt"}

EXPECTED_DEFAULT = (getattr(getattr(cfg, 'agents', None), 'default', '') or OWUI_DEFAULT_SYSTEM_PROMPT).strip()


def test_empty_topic_uses_default_prompt():
    system_prompt, _model, _temp, _web, _tools = owui.topic_params('')
    assert system_prompt == EXPECTED_DEFAULT


def test_topic_prompt_takes_precedence():
    # Le prompt vit après le séparateur '---' (avant : en-tête d'options).
    system_prompt, _model, _temp, _web, _tools = owui.topic_params('--- mon prompt personnalisé')
    assert system_prompt == 'mon prompt personnalisé'


def test_topic_soul_takes_precedence():
    system_prompt, _model, _temp, _web, _tools = owui.topic_params('soul: direct et mordant')
    assert 'direct et mordant' in system_prompt
    assert EXPECTED_DEFAULT not in system_prompt


def test_default_prompt_sent_as_system_message(monkeypatch):
    payloads = []

    async def fake_request(method, path, **kwargs):
        if method == 'POST' and path == '/api/v1/chat/completions':
            payloads.append(kwargs['json'])
            return {'choices': [{'message': {'content': 'ok'}}]}
        return {}

    monkeypatch.setattr(owui, '_request', fake_request)
    asyncio.run(owui.ask('c1', '', 'salut'))
    messages = payloads[0]['messages']
    assert messages[0]['role'] == 'system'
    assert messages[0]['content'] == EXPECTED_DEFAULT