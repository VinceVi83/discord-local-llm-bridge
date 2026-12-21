"""Topic defaults normalization test: normalize_topic, 'none' parsing and the startup sweep on conversation channels (no network, no LLM)."""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.owui_client import owui, OpenWebUI
from discord_bot import DiscordBot

BAR_OPTIONS = {"title": "topic defaults"}

DEFAULT_PROMPT = OpenWebUI.default_system_prompt()


def test_normalize_topic_adds_missing_defaults():
    new_topic, changed = owui.normalize_topic('OWToken: abc')
    assert changed
    assert new_topic == f'OWToken: abc | websearch: false | tools: none --- {DEFAULT_PROMPT}'


def test_normalize_topic_empty_topic():
    new_topic, changed = owui.normalize_topic('')
    assert changed
    assert new_topic == f'websearch: false | tools: none --- {DEFAULT_PROMPT}'


def test_normalize_topic_keeps_existing_values():
    topic = 'OWToken: abc | websearch: true | tools: t1 --- mon prompt'
    new_topic, changed = owui.normalize_topic(topic)
    assert not changed
    assert new_topic == topic


def test_normalize_topic_partial():
    new_topic, changed = owui.normalize_topic('OWToken: abc | websearch: true')
    assert changed
    assert 'websearch: true' in new_topic
    assert 'tools: none' in new_topic
    assert new_topic.endswith(f'--- {DEFAULT_PROMPT}')


def test_none_values_parse_as_off():
    _sp, _model, _temp, web_search, tools = owui.topic_params('websearch: false | tools: none --- p')
    assert web_search is False
    assert tools == []


def test_normalize_all_topics_sweep(monkeypatch):
    class FakeChannel:
        def __init__(self, name, topic=''):
            self.id = abs(hash(name))
            self.name = name
            self.topic = topic
            self.edits = 0

        async def edit(self, topic=None, **kwargs):
            self.edits += 1
            self.topic = topic
            return self

    class NoTopicChannel:
        """Voice/category-like channel: no string topic, must be skipped."""
        id = 1
        name = 'vocal'

    monkeypatch.setattr(DiscordBot, 'update_wanip', lambda self: None)
    bot = DiscordBot()
    normal = FakeChannel('salon-general')
    already_ok = FakeChannel('salon-ok', 'OWToken: x | websearch: true | tools: t1 --- prompt')
    note = FakeChannel('note-privé')
    skills = FakeChannel('skills-lab')
    voice = NoTopicChannel()
    channels = [normal, already_ok, note, skills, voice]
    monkeypatch.setattr(bot, 'get_all_channels', lambda: channels)

    asyncio.run(bot.normalize_all_topics())

    assert normal.edits == 1
    assert 'websearch: false' in normal.topic and 'tools: none' in normal.topic
    assert already_ok.edits == 0
    assert note.edits == 0 and skills.edits == 0