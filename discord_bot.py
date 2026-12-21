import discord, asyncio, threading, queue, traceback, os, subprocess, requests
import tempfile
import base64
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from discord.ext import commands
from common.conf_manager import cfg, Utils
from common.llm_client import llm
from common.owui_client import owui
from discord_janitor import DiscordJanitor
from whisper_engine import WhisperEngine
from pathlib import Path
from attachment_router import classify_attachment
import importlib
import logging
import re
from datetime import timedelta

logger = logging.getLogger(__name__)

MAX_TEXT_FILE_SIZE = 1024 * 1024
MAX_TEXT_FILE_CHARS = 50000
MAX_IMAGE_BYTES = 10 * 1024 * 1024
IMAGE_MIME_TYPES = {
    '.avif': 'image/avif', '.bmp': 'image/bmp', '.gif': 'image/gif',
    '.jpeg': 'image/jpeg', '.jpg': 'image/jpeg', '.png': 'image/png',
    '.tif': 'image/tiff', '.tiff': 'image/tiff', '.webp': 'image/webp',
}

# --- Choice polls (fixed in code) ---
POLL_OPTION_MAX = 9          # detected choices, + 'Cancel' = 10 answers (Discord limit)
POLL_ANSWER_MAX_CHARS = 55   # Discord poll answer text limit
POLL_QUESTION_MAX_CHARS = 300
POLL_DURATION = timedelta(hours=1)
POLL_CANCEL_OPTION = 'Cancel'

class DiscordBot(commands.Bot):
    """Discord Bot for AI-powered chat interactions

    Role: Manages Discord bot operations and channel message routing.

    Methods:
        __init__(self, *args, **kwargs) : Initialize the Discord bot client.
        load_plugins(self) : Load and register plugin handlers and scheduled tasks.
        on_ready(self) : Handle bot startup and send notification.
        clean_channel(self, channel) : Clone and clean a channel, migrating settings.
        command_help(self, m) : Send help text to the message channel.
        execute_command(self, m) : Execute bot commands like !archive_clean, !restart, !reboot.
        on_message(self, m) : Handle incoming messages from users.
        on_guild_channel_update(self, before, after) : Announce topic option changes made outside the bot commands.
        normalize_all_topics(self) : Force-complete default topic options on every conversation channel.
        _is_conversation_channel(self, channel) : True for channels routed to the conversation handlers.
        handle_channel(self, m, image_parts=None) : Handle a channel message (topic = configuration).
        handle_channel_no_memory(self, m, image_parts=None) : Alias for handle_channel.
        on_raw_poll_vote_add(self, raw) : Forward a choice-poll vote (or cancellation) to the conversation.
        send_smart_split(self, channel, text, limit, files) : Split and send large messages.
    """
    def __init__(self, *args, **kwargs):
        intents = discord.Intents.default()
        intents.guilds = True
        intents.messages = True
        intents.message_content = True
        super().__init__(command_prefix="!", intents=intents, *args, **kwargs)
        self.initialized = False
        self.pending_autostarts = []
        # Transient registry of choice polls (message_id -> info), never persisted.
        self.active_polls = {}
        self.janitor = None
        self.whisper = None
        self.whisper_ready = False
        self.wanip = cfg.lanip
        self.update_wanip()

        self.discord_cmdlist = getattr(cfg.bot, 'cmdlist', {})
        self.discord_infolist = getattr(cfg.bot, 'infolist', {})
        self.update_help_cmd()

        self.scheduler = AsyncIOScheduler()
        self.plugin_name_list = []

    def get_wanip(self):
        try:
            response = requests.get('https://api.ipify.org', timeout=5)
            if response.status_code == 200:
                return response.text.strip()
            return None
        except Exception as e:
            logger.error(f'Error to retrieve WAN IP: {e}')
            return None

    def update_wanip(self):
        try:
            self.wanip = self.get_wanip()
        except:
            self.wanip = cfg.lanip

    def update_help_cmd(self):
        dynamic_commands = ''
        for cmd_name, response_text in vars(self.discord_cmdlist).items():
            preview = str(response_text).replace('\n', ' ')
            dynamic_commands += f'* `!{cmd_name}`: {preview}\n'

        dynamic_infos = ''
        for info_name, info_text in vars(self.discord_infolist).items():
            preview = str(info_text).replace('\n', ' ')
            dynamic_infos += f'* `!{info_name}`: {preview}\n'

        if dynamic_commands:
            cfg.agents.help += '\n## Custom Commands\n' + dynamic_commands

        if dynamic_infos:
            cfg.agents.help += '\n## Information Links\n' + dynamic_infos

    def load_plugins(self):
        plugins_path = Path('plugins')
        if not plugins_path.exists():
            return

        for plugin_dir in plugins_path.iterdir():
            service_file = plugin_dir / 'service.py'
            if not plugin_dir.is_dir() or not service_file.exists():
                continue
            try:
                module_path = f'plugins.{plugin_dir.name}.service'
                module = importlib.import_module(module_path)

                for item in dir(module):
                    func = getattr(module, item)
                    if item.startswith('handle_'):
                        setattr(self, item, func.__get__(self, self.__class__))
                        if plugin_dir.name not in self.plugin_name_list:
                            self.plugin_name_list.append(plugin_dir.name)
                        logger.info(f'Plugin loaded: {plugin_dir.name} -> {item}')

                    elif item.startswith('task_') and hasattr(func, 'schedule_config'):
                        config = func.schedule_config
                        bound_func = func.__get__(self, self.__class__)
                        async def task_wrapper(f=bound_func):
                            await asyncio.to_thread(f)
                        scheduler_config = {k: v for k, v in config.items() if k != 'autostart'}
                        self.scheduler.add_job(task_wrapper, **scheduler_config)
                        logger.info(f'Task scheduled (Threaded): {plugin_dir.name} -> {item}')

                        if config.get('autostart', False):
                            self.pending_autostarts.append(bound_func)
                            logger.info(f'Task queued for autostart: {plugin_dir.name}')

            except Exception as e:
                logger.error(f'Failed to load plugin {plugin_dir.name}: {e}')

    async def on_ready(self):
        logger.info(f'Logged in as {self.user}')
        if not self.initialized:
            self.load_plugins()
            if not self.get_cog('DiscordJanitor'):
                try:
                    await self.add_cog(DiscordJanitor(self))
                    logger.info('DiscordJanitor Cog loaded successfully.')
                except Exception as e:
                    logger.error(f'Could not load DiscordJanitor: {e}')

            loop = asyncio.get_running_loop()

            if not self.scheduler.running:
                self.scheduler._eventloop = loop 
                self.scheduler.start()

            for func in self.pending_autostarts:
                logger.info(f'Autostart launch: {func.__name__}')
                asyncio.create_task(asyncio.to_thread(func))
            self.pending_autostarts.clear()
            try:
                self.whisper = await asyncio.to_thread(WhisperEngine, mode=cfg.whisper.mode, lang=cfg.whisper.language)
                logger.info('Whisper loaded.')
            except Exception as e:
                    logger.error(f'Could not load WhisperEngine: {e}')

            self.whisper_ready = True
            self.initialized = True
            asyncio.create_task(self.normalize_all_topics())
        else:
            logger.info('Reconnection detected, skipping initialization.')

        try:
            channel_name = cfg.bot.notification
            channel = discord.utils.get(self.get_all_channels(), name=channel_name)
            if channel:
                await channel.send(f'**A.L.I.S.U : System restarted**\nNotification server is back online.')
            else:
                logger.info(f'Unable to send notification: channel "{channel_name}" not found.')
        except Exception as e:
            logger.info(f'Error sending startup message: {e}')
        logger.info(f'{self.user} connected.')

    async def clean_channel(self, channel):
        try:
            old_ch = channel
            settings = {
                'name': old_ch.name,
                'topic': old_ch.topic,
                'position': old_ch.position,
                'nsfw': old_ch.nsfw,
                'slowmode_delay': old_ch.slowmode_delay,
                'category': old_ch.category,
                'overwrites': old_ch.overwrites
            }

            new_ch = await old_ch.clone(reason='Channel Clean & Parameter Migration')
            await new_ch.edit(
                topic=settings['topic'],
                position=settings['position'],
                nsfw=settings['nsfw'],
                slowmode_delay=settings['slowmode_delay']
            )

            await old_ch.delete()
            logger.info(f"Channel cleaned: '{settings['name']}'. Parameters successfully migrated from {old_ch.id} to {new_ch.id}.")
            return
        except Exception as e:
            logger.error(f'Error during channel clean/migration for {channel.id}: {e}')
            return

    async def command_help(self, m):
        readme = cfg.agents.help.replace('#lan#', cfg.lanip)
        await self.send_smart_split(
            channel=m.channel,
            text=readme
        )

    async def run_command(self, command, cwd=None):
        process = await asyncio.create_subprocess_shell(
            command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd
        )
        stdout, stderr = await process.communicate()
        return process.returncode, stdout.decode(), stderr.decode()

    def _parse_command_config(self, command_config):
        if isinstance(command_config, str):
            return command_config, None
        try:
            cmd = command_config.cmd if hasattr(command_config, 'cmd') else command_config.get('cmd')
            cwd = getattr(command_config, 'dir', None) or (command_config.get('dir', None) if isinstance(command_config, dict) else None)
            return cmd or str(command_config), cwd
        except:
            cmd = command_config.cmd if hasattr(command_config, 'cmd') else command_config.get('cmd')
            return cmd, None

    @staticmethod
    def _topic_feature_options(topic):
        _prompt, _model, _temperature, web_search, tools = owui.topic_params(topic or '')
        return web_search, tuple(tools)

    async def on_guild_channel_update(self, before, after):
        before_topic = getattr(before, 'topic', None) or ''
        after_topic = getattr(after, 'topic', None) or ''
        if before_topic == after_topic:
            return
        logger.info(f'Channel topic updated ({after.name}, {after.id}): {before_topic!r} -> {after_topic!r}')
        before_opts = self._topic_feature_options(before_topic)
        after_opts = self._topic_feature_options(after_topic)
        if before_opts == after_opts:
            return
        web_search, tools = after_opts
        summary = [f'websearch: {"on" if web_search else "off"}']
        if tools:
            summary.append(f'tools: {", ".join(tools)}')
        try:
            await after.send(f'Mise à jour du topic détectée — options actives : {", ".join(summary)}.')
        except Exception as e:
            logger.warning(f'Could not announce topic update on {after.id}: {e}')

    async def execute_command(self, m):
        parts = m.content.strip().split()
        cmd_key = parts[0].lower() if parts else ''
        if m.content == '!clean':
            await self.clean_channel(m.channel)
        elif m.content == '!reset':
            topic = getattr(m.channel, 'topic', '') or ''
            new_topic = owui.remove_token(topic)
            try:
                await m.channel.edit(topic=new_topic)
            except Exception as e:
                logger.error(f'!reset failed on {m.channel.id}: {e}')
                await self.send_smart_split(channel=m.channel, text=f'Erreur lors du reset du topic : {e}')
                return
            await self.send_smart_split(
                channel=m.channel,
                text='Token supprimé : une nouvelle conversation sera créée au prochain message.'
            )
        elif m.content == '!skillist':
            await self.send_smart_split(
                channel=m.channel,
                text=f'skillist'
            )
        elif m.content == '!saas':
            await self.send_smart_split(
                channel=m.channel,
                text=f'skillist'
            )
        elif cmd_key == '!tools':
            try:
                tools = await owui.list_tools()
            except Exception as e:
                logger.error(f'Tools listing failed: {e}')
                await self.send_smart_split(channel=m.channel, text=f'Erreur lors de la récupération des tools : {e}')
                return
            if not tools:
                await self.send_smart_split(channel=m.channel, text='Aucun tool disponible côté OpenWebUI.')
                return
            lines = ['Tools disponibles — à activer dans le topic du salon (`tools: id1, id2`) :']
            for tool in tools:
                description = tool['description']
                if len(description) > 120:
                    description = f'{description[:120]}…'
                suffix = f' — {description}' if description else ''
                lines.append(f'• `{tool["id"]}` : {tool["name"]}{suffix}')
            await self.send_smart_split(channel=m.channel, text='\n'.join(lines))
        elif cmd_key == '!topic':
            topic = getattr(m.channel, 'topic', '') or ''
            await self.send_smart_split(channel=m.channel, text=f'Options du topic :\n{topic or "(vide)"}')
        else:
            for command_name, command_config in vars(self.discord_cmdlist).items():
                if m.content.strip() == f'!{command_name}':
                    command, cwd = self._parse_command_config(command_config)
                    returncode, stdout, stderr = await self.run_command(command, cwd)
                    logger.info(f'Result: {returncode} | {stdout} | {stderr}')
                    await self.send_smart_split(
                        channel=m.channel,
                        text=f'Executed {command} :\n {stdout}'
                    )
                    return

            for info_name, info_text in vars(self.discord_infolist).items():
                if m.content.strip() == f'!{info_name}':
                    formated_info = info_text.replace('#wan#', self.wanip).replace('#lan#', cfg.lanip)
                    await self.send_smart_split(
                        channel=m.channel,
                        text=formated_info
                    )
                    return
            await self.command_help(m)

    async def transcribe_audio(self, m):
        text = None
        try:
            result = await llm.atranscribe(m.attachments[0].url)
            text = result['content']
        except Exception as e:
            logger.warning(f"Remote transcription failed: {e}")
            try:
                if not self.whisper_ready or self.whisper is None:
                    await m.channel.send(f'<@!{m.author.id}> Transcription failed, remote whisper KO and local whisper not init.')
                    return "Failed: local whisper not init."
                path = f'/tmp/{m.id}.ogg'
                await m.attachments[0].save(path)
                text = await asyncio.to_thread(self.whisper.transcribe, path)
                await m.channel.send(f'<@!{m.author.id}> Local transcription success {text}.')
                if path and os.path.exists(path):
                    os.remove(path)
            except Exception as e:
                await m.channel.send(f'<@!{m.author.id}> Local transcription failed. {e}')
                return "Failed: local whisper KO."
        if text:
            await m.channel.send(f'<@!{m.author.id}> Transcription success {text}.')
            return text
        else:
            await m.channel.send(f'<@!{m.author.id}> Transcription failed: no text returned.')
            return "Failed: no text returned."

    @staticmethod
    async def _read_text_attachment(attachment):
        if getattr(attachment, 'size', 0) > MAX_TEXT_FILE_SIZE:
            raise ValueError('Text files are limited to 1 MB.')

        data = await attachment.read()
        if len(data) > MAX_TEXT_FILE_SIZE:
            raise ValueError('Text files are limited to 1 MB.')
        try:
            text = data.decode('utf-8-sig')
        except UnicodeDecodeError as e:
            raise ValueError('The text file must use UTF-8 encoding.') from e
        if len(text) > MAX_TEXT_FILE_CHARS:
            text = text[:MAX_TEXT_FILE_CHARS] + '\n[File content truncated.]'
        return text

    async def process_attachments(self, m):
        transcriptions = []
        attachment_content = []
        image_parts = []
        has_text_file = False
        unsupported = []

        for attachment in m.attachments:
            attachment_type = classify_attachment(
                attachment.filename,
                attachment.content_type,
                is_voice_message=getattr(getattr(attachment, 'flags', None), 'voice_message', False)
            )
            try:
                if attachment_type == 'audio':
                    text = await self.transcribe_audio(m)
                    if text:
                        transcriptions.append(f'[Voice transcription: {attachment.filename}]\n{text}')
                elif attachment_type == 'pdf':
                    attachment_content.append(
                        f'[PDF attachment: {attachment.filename}]\n{attachment.url}'
                    )
                elif attachment_type == 'image':
                    data = await attachment.read()
                    if len(data) > MAX_IMAGE_BYTES:
                        raise ValueError('Images are limited to 10 MB.')
                    mime = attachment.content_type or IMAGE_MIME_TYPES.get(
                        Path(attachment.filename or '').suffix.lower(), 'image/png'
                    )
                    encoded = base64.b64encode(data).decode()
                    image_parts.append({
                        'type': 'image_url',
                        'image_url': {'url': f'data:{mime};base64,{encoded}'},
                    })
                    attachment_content.append(
                        f'[Attached image: {attachment.filename}]'
                    )
                elif attachment_type == 'text':
                    text = await self._read_text_attachment(attachment)
                    attachment_content.append(
                        f'[Attached text file: {attachment.filename}]\n'
                        f'{text}\n[/Attached text file: {attachment.filename}]'
                    )
                    has_text_file = True
                else:
                    unsupported.append(attachment.filename)
            except Exception as e:
                logger.warning('Could not process attachment %s: %s', attachment.filename, e)
                await m.channel.send(f'<@!{m.author.id}> Could not process `{attachment.filename}`: {e}')

        if unsupported:
            names = ', '.join(f'`{name}`' for name in unsupported)
            await m.channel.send(
                f'<@!{m.author.id}> Unsupported attachment type: {names}. '
                'This format can be handled by adding an attachment-specific handler.'
            )

        original_content = (m.content or '').strip()
        if original_content and has_text_file:
            original_content = f'[Original message]\n{original_content}\n[/Original message]'
        message_parts = transcriptions
        if original_content:
            message_parts.append(original_content)
        message_parts.extend(attachment_content)
        if message_parts:
            m.content = '\n\n'.join(message_parts)
        logger.info(f'Processed attachments for message {m.id}. Updated content length: {len(m.content)}\n{m.content}')
        return image_parts

    async def on_message(self, m):
        if m.content.startswith('!'):
            await self.execute_command(m)
            return

        if m.author == self.user:
            return

        ow_images = []
        if m.attachments:
            ow_images = await self.process_attachments(m)

        if m.channel.name.startswith('note-'):
            return

        async with m.channel.typing():
            logger.info(f'Channel {m.channel.name} : {self.plugin_name_list}')
            for plugin_name in self.plugin_name_list:
                if m.channel.name.startswith(plugin_name):
                    method_name = f'handle_{plugin_name}'
                    if hasattr(self, method_name):
                        await getattr(self, method_name)(m)
                        return

            ignore_prefixes = tuple(vars(cfg.bot.ignore_channel).values())
            if m.channel.name.startswith(ignore_prefixes):
                return

            if m.channel.name.startswith("skills"):
                await self.handle_skills(m)
            elif m.channel.name.startswith(cfg.bot.channels.os_prefix):
                await self.handle_channel_no_memory(m, image_parts=ow_images)
            else:
                await self.handle_channel(m, image_parts=ow_images)

    def _is_conversation_channel(self, channel):
        name = getattr(channel, 'name', '') or ''
        if name.startswith('note-') or name.startswith('skills'):
            return False
        if name.startswith(tuple(self.plugin_name_list)):
            return False
        ignore_prefixes = tuple(vars(cfg.bot.ignore_channel).values())
        if ignore_prefixes and name.startswith(ignore_prefixes):
            return False
        return True

    async def normalize_all_topics(self):
        """Force-complete default topic options (websearch/tools/prompt) on conversation channels."""
        updated = 0
        for channel in self.get_all_channels():
            if not isinstance(getattr(channel, 'topic', None), str):
                continue
            if not self._is_conversation_channel(channel):
                continue
            new_topic, changed = owui.normalize_topic(channel.topic)
            if not changed:
                continue
            try:
                await channel.edit(topic=new_topic)
                updated += 1
                logger.info(f'Topic defaults applied on {channel.name} ({channel.id}).')
            except Exception as e:
                logger.warning(f'Topic normalization skipped on {channel.name} ({channel.id}): {e}')
        logger.info(f'Topic defaults normalization done: {updated} channel(s) updated.')

    async def handle_channel(self, m, image_parts=None):
        content = (m.content or '').strip()
        if not content and not image_parts:
            return
        if not content:
            content = '[Image jointe]'

        topic = getattr(m.channel, 'topic', '') or ''
        try:
            chat_id, new_topic = await owui.resolve(topic, m.channel.name)
        except Exception as e:
            logger.error(f'Conversation setup failed: {e}')
            await m.channel.send(f'<@!{m.author.id}> Erreur conversation : {e}')
            return
        if new_topic:
            try:
                await m.channel.edit(topic=new_topic)
            except Exception as e:
                logger.error(f'Topic update failed on {m.channel.id}: {e}')

        normalized, changed = owui.normalize_topic(new_topic if new_topic else topic)
        if changed:
            try:
                await m.channel.edit(topic=normalized)
            except Exception as e:
                logger.warning(f'Topic normalization failed on {m.channel.id}: {e}')

        try:
            reply = await owui.ask(chat_id, topic, content, image_parts=image_parts)
        except Exception as e:
            logger.error(f'Conversation failed: {e}')
            await m.channel.send(f'<@!{m.author.id}> Erreur conversation : {e}')
            return

        if not reply:
            return
        await self.send_smart_split(channel=m.channel, text=reply)
        await self._maybe_send_choice_poll(m.channel, reply)

    async def handle_channel_no_memory(self, m, image_parts=None):
        await self.handle_channel(m, image_parts=image_parts)

    async def _send_poll_choice(self, channel, choice):
        try:
            topic = getattr(channel, 'topic', '') or ''
            await owui.forward_choice(topic, choice, channel_id=channel.id)
        except Exception as e:
            logger.error(f'Poll choice forwarding failed: {e}')


    _OPTION_LINE_RE = re.compile(r'^\s*(\d{1,2}|[A-Za-zA-Z])\s*[.)\]]\s+(\S.*)$')

    @classmethod
    def _extract_poll_options(cls, text):
        question_lines = []
        matches = []
        for line in (text or '').splitlines():
            match = cls._OPTION_LINE_RE.match(line)
            if match:
                matches.append((match.group(1), match.group(2).strip()))
            elif not matches:
                question_lines.append(line)
        if len(matches) < 2:
            return None, None
        best, current, prev_label = [], [], None
        for label, option_text in matches:
            if prev_label is not None and cls._is_next_label(prev_label, label):
                current.append((label, option_text))
            else:
                current = [(label, option_text)]
            if len(current) > len(best):
                best = list(current)
            prev_label = label
        if len(best) < 2:
            return None, None
        question = ' '.join(line.strip() for line in question_lines if line.strip())
        question = question[:POLL_QUESTION_MAX_CHARS] or 'Quelle option choisissez-vous ?'
        return question, best[:POLL_OPTION_MAX]

    @staticmethod
    def _is_next_label(prev, label):
        if prev.isdigit() and label.isdigit():
            return int(label) == int(prev) + 1
        if prev.isalpha() and label.isalpha():
            return ord(label.upper()) == ord(prev.upper()) + 1
        return False

    @staticmethod
    def _truncate_poll_text(text):
        if len(text) <= POLL_ANSWER_MAX_CHARS:
            return text
        return text[:POLL_ANSWER_MAX_CHARS - 1] + '…'

    async def _maybe_send_choice_poll(self, channel, reply):
        question, options = self._extract_poll_options(reply)
        if not options:
            return
        try:
            poll = discord.Poll(question=question, duration=POLL_DURATION)
            for _label, option_text in options:
                poll.add_answer(text=self._truncate_poll_text(option_text))
            poll.add_answer(text=POLL_CANCEL_OPTION, emoji='❌')
            message = await channel.send(poll=poll)
        except Exception as e:
            logger.error(f'Poll creation failed in channel {channel.id}: {e}')
            return
        stale = [mid for mid, info in self.active_polls.items() if info['channel_id'] == channel.id]
        for mid in stale:
            self.active_polls.pop(mid, None)
        self.active_polls[message.id] = {
            'channel_id': channel.id,
            'answers': {answer.id: answer.text for answer in poll.answers},
            'labels': {self._truncate_poll_text(option_text): label for label, option_text in options},
        }

    async def on_raw_poll_vote_add(self, raw):
        poll_info = self.active_polls.get(raw.message_id)
        if not poll_info or raw.channel_id != poll_info['channel_id']:
            return
        answer_text = poll_info['answers'].get(raw.answer_id)
        if answer_text is None:
            return
        if answer_text == POLL_CANCEL_OPTION:
            self.active_polls.pop(raw.message_id, None)
            try:
                await self.http.end_poll(raw.channel_id, raw.message_id)
            except Exception as e:
                logger.warning(f'Could not end cancelled poll {raw.message_id}: {e}')
            channel = self.get_channel(raw.channel_id)
            if channel:
                await channel.send('Sondage annulé.')
            return
        self.active_polls.pop(raw.message_id, None)
        try:
            channel = self.get_channel(raw.channel_id) or await self.fetch_channel(raw.channel_id)
        except Exception as e:
            logger.error(f'Poll vote: channel {raw.channel_id} unreachable: {e}')
            return
        label = poll_info['labels'].get(answer_text, '')
        choice = f'{label}) {answer_text}' if label else answer_text
        await self._send_poll_choice(channel, choice)

    async def on_message_delete(self, message):
        poll_info = self.active_polls.pop(message.id, None)
        if not poll_info:
            return
        channel = self.get_channel(poll_info['channel_id'])
        if channel:
            await channel.send('Sondage annulé.')

    async def handle_skills(self, m):
        result = await asyncio.to_thread(Utils.call_ask, m.content)
        if result:
            await self.send_smart_split(channel=m.channel, text=f'{result}')
        else:
            await m.channel.send('No skills found.')

    async def send_smart_split(self, channel, text, limit=1900, files=None):
        discord_files = files if files else []
        remaining = text if text else ''

        if not remaining:
            if discord_files:
                await channel.send(files=discord_files)
            return

        chunks = []
        in_code = False
        lang = ''

        while remaining:
            if len(remaining) <= limit:
                cut = len(remaining)
            else:
                cut = remaining.rfind('\n\n', 0, limit)
                if cut < limit * 0.5:
                    cut = remaining.rfind('\n', 0, limit)
                if cut < limit * 0.5:
                    cut = remaining.rfind(' ', 0, limit)
                cut = cut if cut != -1 else limit
            chunk, remaining = remaining[:cut], remaining[cut:]

            # Scan the ORIGINAL chunk fences to find the code state at its end.
            start_in_code, start_lang = in_code, lang
            end_in_code, end_lang = start_in_code, start_lang
            pos = chunk.find('```')
            while pos != -1:
                if not end_in_code:
                    nl = chunk.find('\n', pos)
                    end_lang = chunk[pos + 3:nl] if nl != -1 else chunk[pos + 3:].strip()
                    end_in_code = True
                else:
                    end_in_code = False
                    end_lang = ''
                pos = chunk.find('```', pos + 3)

            # Re-open the block at the start and close it at the end when needed,
            # so every sent chunk is self-contained valid markdown.
            prefix = f'```{start_lang}\n' if start_in_code else ''
            suffix = '\n```' if end_in_code else ''
            chunks.append(prefix + chunk + suffix)

            in_code, lang = end_in_code, end_lang

        for i, chunk in enumerate(chunks):
            is_last = (i == len(chunks) - 1)
            if is_last and discord_files:
                await channel.send(content=chunk, files=discord_files)
            else:
                await channel.send(content=chunk)
