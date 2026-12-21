"""Topic options test: set_topic_option injection, 'tools'/'websearch' forwarding in the OpenWebUI payload and channel-update notification (no network, no LLM)."""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.owui_client import owui

BAR_OPTIONS = {"title": "topic options"}


def test_set_topic_option_inject_update_remove():
    # Inject alongside an existing token.
    topic = 'OWToken: abc123'
    new = owui.set_topic_option(topic, 'websearch', 'true')
    assert new == 'OWToken: abc123 | websearch: true'

    # Update an existing option.
    new = owui.set_topic_option(new, 'websearch', 'false')
    assert new == 'OWToken: abc123 | websearch: false'

    # Inject a tools list and keep the system prompt after '---'.
    new = owui.set_topic_option(new, 'tools', 'tool_a, tool_b')
    assert new == 'OWToken: abc123 | websearch: false | tools: tool_a, tool_b'
    with_prompt = f'{new} --- Tu es utile.'
    new = owui.set_topic_option(with_prompt, 'websearch')
    assert new == 'OWToken: abc123 | tools: tool_a, tool_b --- Tu es utile.'
    assert 'websearch' not in new

    # Removing the last option keeps the prompt separator.
    topic = 'OWToken: abc --- prompt système'
    new = owui.set_topic_option(topic, 'owtoken')
    assert new == '--- prompt système'


def test_tools_and_websearch_payload(monkeypatch):
    payloads = []

    async def fake_request(method, path, **kwargs):
        if method == 'POST' and path == '/api/v1/chat/completions':
            payloads.append(kwargs['json'])
            return {'choices': [{'message': {'content': 'ok'}}]}
        return {}

    monkeypatch.setattr(owui, '_request', fake_request)

    # Topic with tools + websearch: both land in the payload.
    topic = 'OWToken: abc | websearch: true | tools: tool_a, tool_b --- prompt'
    asyncio.run(owui.ask('c1', topic, 'salut'))
    assert payloads[0]['tools'] == ['tool_a', 'tool_b']
    assert payloads[0]['features'] == {'web_search': True}

    # Topic without tools: no 'tools' key.
    asyncio.run(owui.ask('c1', '--- prompt', 'salut'))
    assert 'tools' not in payloads[1]


def test_topic_change_notification(monkeypatch):
    from discord_bot import DiscordBot

    class FakeChannel:
        def __init__(self, name, topic):
            self.id = 42
            self.name = name
            self.topic = topic
            self.sent = []

        async def send(self, content=None, **kwargs):
            self.sent.append(content)

    # Keep the bot constructor offline (WAN IP lookup).
    monkeypatch.setattr(DiscordBot, 'update_wanip', lambda self: None)
    bot = DiscordBot()

    async def scenario():
        before = FakeChannel('salon', 'OWToken: abc')
        after = FakeChannel('salon', 'OWToken: abc | websearch: true')

        # Manual topic change enabling websearch: the bot announces the new options.
        await bot.on_guild_channel_update(before, after)
        assert after.sent and 'websearch: on' in after.sent[0]

        # Token-only change (bot injection or !reset): options unchanged, no announcement.
        after2 = FakeChannel('salon', '')
        await bot.on_guild_channel_update(before, after2)
        assert not after2.sent

        # Topic change without option impact (prompt edit): no announcement.
        after3 = FakeChannel('salon', 'OWToken: abc --- nouveau prompt')
        await bot.on_guild_channel_update(before, after3)
        assert not after3.sent

    asyncio.run(scenario())