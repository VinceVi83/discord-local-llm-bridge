"""send_smart_split test: empty-text handling (NameError regression) and code-block splitting (no network, no LLM)."""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from discord_bot import DiscordBot

BAR_OPTIONS = {"title": "smart split"}


class RecordingChannel:
    def __init__(self):
        self.sent = []

    async def send(self, content=None, files=None, **kwargs):
        self.sent.append({'content': content, 'files': files})


def _make_bot(monkeypatch):
    # Keep the bot constructor offline (WAN IP lookup).
    monkeypatch.setattr(DiscordBot, 'update_wanip', lambda self: None)
    return DiscordBot()


def test_empty_text_with_files_sends_files_once(monkeypatch):
    bot = _make_bot(monkeypatch)
    channel = RecordingChannel()
    fake_file = object()
    asyncio.run(bot.send_smart_split(channel, '', files=[fake_file]))
    assert len(channel.sent) == 1
    assert channel.sent[0]['content'] is None
    assert channel.sent[0]['files'] == [fake_file]


def test_empty_text_without_files_sends_nothing(monkeypatch):
    bot = _make_bot(monkeypatch)
    channel = RecordingChannel()
    asyncio.run(bot.send_smart_split(channel, ''))
    assert channel.sent == []


def test_code_block_is_split_and_language_preserved(monkeypatch):
    bot = _make_bot(monkeypatch)
    channel = RecordingChannel()
    code = "x = 1\n" * 60
    text = "```python\n" + code + "```\nafter"
    asyncio.run(bot.send_smart_split(channel, text, limit=80))
    contents = [c['content'] for c in channel.sent]
    assert len(contents) > 1, 'long code block should be split into several chunks'
    # Every chunk must be self-contained valid markdown: balanced fences.
    assert all(c.count('```') % 2 == 0 for c in contents), contents
    # Continuation chunks that reopen the block must preserve the language.
    assert any(c.startswith('```python') for c in contents[1:]), contents
    # The trailing text after the block ends up in the last chunk.
    assert 'after' in contents[-1]
    # Code content is preserved (artificial fences removed).
    body = '\n'.join(
        line for c in contents for line in c.split('\n')
        if not line.startswith('```')
    )
    assert body.count('x = 1') == code.count('x = 1')


def test_plain_text_split_respects_limit(monkeypatch):
    bot = _make_bot(monkeypatch)
    channel = RecordingChannel()
    text = "mot " * 500  # 2500 chars, no code fences
    asyncio.run(bot.send_smart_split(channel, text, limit=200))
    contents = [c['content'] for c in channel.sent]
    assert len(contents) > 1
    assert all(len(c) <= 200 + 4 for c in contents)  # small headroom for fence fixups
    assert ''.join(contents).replace(' ', '') == text.replace(' ', '')