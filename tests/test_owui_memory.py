"""Conversation-memory test: handle_channel turns against an in-memory OpenWebUI stand-in (no network, no LLM)."""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.owui_client import owui
from discord_bot import DiscordBot

BAR_OPTIONS = {"title": "memoire"}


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


class FakeOpenWebUI:
    """Stand-in for the OpenWebUI HTTP API: keeps chat history server-side like the real one."""

    def __init__(self):
        self.chats = {}        # chat_id -> {'title': str, 'history': {'currentId', 'messages'}}
        self.completions = []  # recorded payloads, for assertions
        self._next_id = 0

    async def request(self, method, path, **kwargs):
        if method == 'GET' and path == '/api/v1/chats/':
            return [{'id': cid, 'chat': {'title': chat['title']}} for cid, chat in self.chats.items()]
        if method == 'POST' and path == '/api/v1/chats/new':
            self._next_id += 1
            chat_id = f'chat-{self._next_id}'
            self.chats[chat_id] = {
                'title': kwargs['json']['chat']['title'],
                'history': {'currentId': None, 'messages': []},
            }
            return {'id': chat_id}
        if method == 'GET' and path.startswith('/api/v1/chats/'):
            chat = self.chats[path.rsplit('/', 1)[-1]]
            return {'chat': {'title': chat['title'], 'history': chat['history']}}
        if method == 'POST' and path == '/api/v1/chat/completions':
            payload = kwargs['json']
            self.completions.append(payload)
            history = self.chats[payload['chat_id']]['history']
            # The fake "LLM" answers from the history stored server-side only.
            known = [m['content'] for m in history['messages'] if m['role'] == 'user']
            content = 'Tu es un elephant.' if any('elephant' in c.lower() for c in known) \
                else 'Je ne sais pas qui tu es.'
            user_msg = payload.get('user_message') or {}
            history['messages'].append({'id': user_msg.get('id'), 'role': 'user', 'content': user_msg.get('content')})
            history['messages'].append({'id': payload['id'], 'role': 'assistant', 'content': content})
            history['currentId'] = payload['id']
            return {'choices': [{'message': {'content': content}}]}
        raise AssertionError(f'Unexpected request: {method} {path}')


def test_conversation_memory_without_llm(monkeypatch):
    fake = FakeOpenWebUI()
    monkeypatch.setattr(owui, '_request', fake.request)
    # Keep the bot constructor offline (WAN IP lookup).
    monkeypatch.setattr(DiscordBot, 'update_wanip', lambda self: None)
    bot = DiscordBot()
    channel = FakeChannel()

    async def scenario():
        await bot.handle_channel(FakeMessage(channel, 'je suis une elephant'))

        # Turn 1 created a conversation and injected its token in the topic.
        token = owui.extract_token(channel.topic)
        assert token, f'no OWToken injected in topic: {channel.topic!r}'
        assert len(fake.chats) == 1
        assert next(iter(fake.chats.values()))['title'] == f'[OW:{token}] {channel.name}'
        assert channel.sent, 'no reply sent after turn 1'
        assert len(fake.completions) == 1
        assert fake.completions[0]['parent_id'] is None

        topic_after_turn1 = channel.topic
        await bot.handle_channel(FakeMessage(channel, 'qui suis je ?'))

        # Turn 2 reused the same conversation: no new chat, no token re-injection,
        # message chained onto the first answer (OpenWebUI keeps the history).
        assert len(fake.chats) == 1
        assert len(fake.completions) == 2
        first, second = fake.completions
        assert second['chat_id'] == first['chat_id']
        assert second['parent_id'] == first['id']
        assert channel.topic == topic_after_turn1
        # The bot stays stateless: turn 1 content is not resent in the payload.
        assert all(m.get('content') != 'je suis une elephant' for m in second['messages'])
        # The second answer is built from the server-side history: memory works.
        assert 'elephant' in channel.sent[1].lower()

    asyncio.run(scenario())