"""Tools listing test: owui.list_tools mapping and the !tools Discord command (no network, no LLM)."""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.owui_client import owui
from discord_bot import DiscordBot

BAR_OPTIONS = {"title": "tools listing"}


class FakeAuthor:
    id = 123456789


class FakeChannel:
    def __init__(self, name='salon-test', topic=''):
        self.id = 999888777
        self.name = name
        self.topic = topic
        self.sent = []

    async def send(self, content=None, **kwargs):
        self.sent.append(content)
        return type('FakeSentMessage', (), {'id': len(self.sent)})()

    async def edit(self, topic=None, **kwargs):
        self.topic = topic
        return self


class FakeMessage:
    def __init__(self, channel, content):
        self.channel = channel
        self.content = content
        self.author = FakeAuthor()


TOOLS_PAYLOAD = [
    {'id': 'web_search_tool', 'name': 'Web Search', 'meta': {'description': 'Search the web.'}},
    {'id': 'mcp_notes', 'meta': {'description': 'Notes MCP server tool with a very long description ' * 5}},
    {'id': None},
    'not-a-dict',
]


def test_list_tools_mapping(monkeypatch):
    async def fake_request(method, path, **kwargs):
        assert (method, path) == ('GET', '/api/v1/tools/')
        return TOOLS_PAYLOAD

    monkeypatch.setattr(owui, '_request', fake_request)
    tools = asyncio.run(owui.list_tools())
    # Entries without id and non-dict entries are dropped.
    assert [t['id'] for t in tools] == ['web_search_tool', 'mcp_notes']
    # Missing 'name' falls back to the id.
    assert tools[1]['name'] == 'mcp_notes'
    assert tools[0]['description'] == 'Search the web.'


def test_tools_command_lists(monkeypatch):
    async def fake_request(method, path, **kwargs):
        if (method, path) == ('GET', '/api/v1/tools/'):
            return TOOLS_PAYLOAD
        return {}

    monkeypatch.setattr(owui, '_request', fake_request)
    # Keep the bot constructor offline (WAN IP lookup).
    monkeypatch.setattr(DiscordBot, 'update_wanip', lambda self: None)
    bot = DiscordBot()
    channel = FakeChannel()

    async def scenario():
        await bot.execute_command(FakeMessage(channel, '!tools'))
        assert channel.sent, 'no listing sent'
        listing = channel.sent[0]
        assert '`web_search_tool`' in listing
        assert '`mcp_notes`' in listing
        assert 'tools: id1, id2' in listing
        # Long descriptions are truncated, not dumped whole.
        long_desc = TOOLS_PAYLOAD[1]['meta']['description']
        assert long_desc not in listing

        # Empty tools: explicit message.
        async def empty_request(method, path, **kwargs):
            return []

        monkeypatch.setattr(owui, '_request', empty_request)
        await bot.execute_command(FakeMessage(channel, '!tools'))
        assert 'Aucun tool' in channel.sent[1]

    asyncio.run(scenario())