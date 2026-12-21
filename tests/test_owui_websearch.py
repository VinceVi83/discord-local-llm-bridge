"""Web search flag test: the topic 'websearch' key becomes the OpenWebUI features payload (no network, no LLM)."""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.owui_client import owui

BAR_OPTIONS = {"title": "websearch"}


def test_websearch_topic_flag(monkeypatch):
    payloads = []

    async def fake_request(method, path, **kwargs):
        if method == 'POST' and path == '/api/v1/chat/completions':
            payloads.append(kwargs['json'])
            return {'choices': [{'message': {'content': 'ok'}}]}
        return {}

    monkeypatch.setattr(owui, '_request', fake_request)

    # Flag on: features + legacy function calling (the bot sends no session_id).
    asyncio.run(owui.ask('c1', 'websearch: true --- prompt', 'salut'))
    assert payloads[0]['features'] == {'web_search': True}
    assert payloads[0]['params'] == {'temperature': 0.7, 'function_calling': 'legacy'}

    # Flag off: payload unchanged.
    asyncio.run(owui.ask('c1', '--- prompt', 'salut'))
    assert 'features' not in payloads[1]
    assert payloads[1]['params'] == {'temperature': 0.7}