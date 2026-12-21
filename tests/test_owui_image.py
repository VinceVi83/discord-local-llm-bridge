"""Image attachment test: classification, base64 embedding in the completions payload and upload utility (no network, no LLM)."""

import asyncio
import base64
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.owui_client import owui
from attachment_router import classify_attachment
from discord_bot import DiscordBot

BAR_OPTIONS = {"title": "image"}


def test_image_attachment_classification():
    assert classify_attachment('photo.png', 'image/png') == 'image'
    assert classify_attachment('photo', 'image/jpeg') == 'image'
    assert classify_attachment('photo.jpg', None) == 'image'
    assert classify_attachment('song.mp3', 'audio/mpeg') == 'audio'
    assert classify_attachment('notes.txt', 'text/plain') == 'text'
    assert classify_attachment('doc.pdf', 'application/pdf') == 'pdf'


def test_image_upload_utility(monkeypatch):
    uploads = []

    async def fake_request(method, path, **kwargs):
        if method == 'POST' and path == '/api/v1/files/':
            uploads.append(kwargs['files'])
            return {'id': 'file-123'}
        return {}

    monkeypatch.setattr(owui, '_request', fake_request)

    # Upload: multipart file sent, id extracted.
    file_id = asyncio.run(owui.upload_file('photo.png', b'\x89PNG-fake'))
    assert file_id == 'file-123'
    assert uploads[0]['file'][0] == 'photo.png'


def test_image_parts_embedded_in_payload(monkeypatch):
    payloads = []

    async def fake_request(method, path, **kwargs):
        if method == 'POST' and path == '/api/v1/chat/completions':
            payloads.append(kwargs['json'])
            return {'choices': [{'message': {'content': 'ok'}}]}
        return {}

    monkeypatch.setattr(owui, '_request', fake_request)

    part = {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,AAA='}}
    asyncio.run(owui.ask('c1', '--- prompt', 'regarde', image_parts=[part]))
    # The user message content becomes a multimodal list: text part + image part.
    # ('--- prompt' adds a system message first, hence messages[-1].)
    expected = [{'type': 'text', 'text': 'regarde'}, part]
    assert payloads[0]['messages'][-1]['content'] == expected
    assert payloads[0]['user_message']['content'] == expected

    # Ask without images: plain string content, unchanged.
    asyncio.run(owui.ask('c1', '--- prompt', 'salut'))
    assert payloads[1]['messages'][-1]['content'] == 'salut'
    assert 'files' not in payloads[1]


def test_process_attachments_image_embeds_base64(monkeypatch):
    class FakeAttachment:
        filename = 'photo.png'
        content_type = 'image/png'
        flags = None

        async def read(self):
            return b'\x89PNG-fake'

    class FakeAuthor:
        id = 123456789

    class FakeChannel:
        async def send(self, *args, **kwargs):
            pass

    class FakeMessage:
        id = 42
        content = 'regarde ceci'
        author = FakeAuthor()
        channel = FakeChannel()
        attachments = [FakeAttachment()]

    # Keep the bot constructor offline (WAN IP lookup).
    monkeypatch.setattr(DiscordBot, 'update_wanip', lambda self: None)
    bot = DiscordBot()
    parts = asyncio.run(bot.process_attachments(FakeMessage()))

    assert len(parts) == 1
    assert parts[0]['type'] == 'image_url'
    url = parts[0]['image_url']['url']
    assert url.startswith('data:image/png;base64,')
    assert base64.b64decode(url.split(',', 1)[1]) == b'\x89PNG-fake'