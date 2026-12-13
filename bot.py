from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import time
from collections import defaultdict
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv

from core import Store, load_blueprint, split_teams, update_party
from provision import Provisioner, required_permissions

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / ".env")
LOG = logging.getLogger("aftershot")


async def reply(interaction, text=None, **kwargs):
    if interaction.response.is_done():
        return await interaction.followup.send(text, ephemeral=True, **kwargs)
    return await interaction.response.send_message(text, ephemeral=True, **kwargs)


def embed(bot, title, text=""):
    result = discord.Embed(title=title, description=text, colour=bot.color)
    result.set_footer(text=f"{bot.config['name']} • {bot.config['tagline']}")
    return result


class SafeView(discord.ui.View):
    async def on_error(self, interaction, error, item):
        LOG.error("Button failed", exc_info=(type(error), error, error.__traceback__))
        if isinstance(error, (ValueError, discord.Forbidden)):
            text = str(error) if isinstance(error, ValueError) else "Не хватает прав бота или его роль расположена слишком низко."
        else:
            text = "Не удалось выполнить действие. Подробности есть в консоли бота."
        await reply(interaction, text)


class RoleButton(discord.ui.Button):
    def __init__(self, bot, spec):
        super().__init__(label=spec["name"], custom_id=f"aftershot:role:{spec['key']}",
                         style=discord.ButtonStyle.secondary)
        self.bot, self.key = bot, spec["key"]

    async def callback(self, interaction):
        await interaction.response.defer(ephemeral=True)
        async with self.bot.locks[f"role:{interaction.user.id}:{self.key}"]:
            role = self.bot.provision.object(interaction.guild, "role", self.key)
            if not role or role.managed or role >= interaction.guild.me.top_role:
                raise ValueError("Роль ещё не создана или находится выше роли бота.")
            # Fetch current membership to make repeated clicks after reconnect predictable.
            member = await interaction.guild.fetch_member(interaction.user.id)
            if role in member.roles:
                await member.remove_roles(role, reason="AFTERSHOT: самостоятельный выбор роли")
                await reply(interaction, f"Роль {role.mention} убрана.")
            else:
                await member.add_roles(role, reason="AFTERSHOT: самостоятельный выбор роли")
                await reply(interaction, f"Роль {role.mention} добавлена.")


class RoleView(SafeView):
    def __init__(self, bot):
        super().__init__(timeout=None)
        for spec in bot.config["roles"]:
            if spec.get("self_assign"):
                self.add_item(RoleButton(bot, spec))


def party_embed(bot, party):
    title = "Сбор закрыт" if party.get("closed") else f"Собираем пачку • {party['game']}"
    result = embed(bot, title, f"Организатор: <@{party['host']}>\nКогда: {party['when']}")
    result.add_field(name=f"Идут • {len(party['players'])}/{party['slots']}",
                     value="\n".join(f"<@{uid}>" for uid in party["players"]) or "Пока никого", inline=False)
    result.add_field(name="Позже", value="\n".join(f"<@{uid}>" for uid in party["later"]) or "—", inline=False)
    return result


class PartyView(SafeView):
    def __init__(self, bot):
        super().__init__(timeout=None)
        self.bot = bot

    async def act(self, interaction, action):
        await interaction.response.defer(ephemeral=True)
        message_id = interaction.message.id
        async with self.bot.locks[f"party:{message_id}"]:
            key = f"party:{message_id}"
            party = self.bot.store.get(key)
            if not party or party["guild"] != interaction.guild_id:
                raise ValueError("Сбор не найден в базе бота.")
            updated = update_party(party, interaction.user.id, action)
            self.bot.store.set(key, updated)
            await interaction.message.edit(embed=party_embed(self.bot, updated),
                                           view=None if updated.get("closed") else PartyView(self.bot))
        await reply(interaction, "Сбор закрыт." if action == "close" else "Твой ответ сохранён.")

    @discord.ui.button(label="Иду", emoji="✅", style=discord.ButtonStyle.success, custom_id="aftershot:party:join")
    async def join(self, interaction, button):
        await self.act(interaction, "join")

    @discord.ui.button(label="Позже", emoji="🕒", custom_id="aftershot:party:later")
    async def later(self, interaction, button):
        await self.act(interaction, "later")

    @discord.ui.button(label="Пас", emoji="➖", custom_id="aftershot:party:leave")
    async def leave(self, interaction, button):
        await self.act(interaction, "leave")

    @discord.ui.button(label="Закрыть сбор", style=discord.ButtonStyle.danger, custom_id="aftershot:party:close")
    async def close_party(self, interaction, button):
        await self.act(interaction, "close")


def owned_room(bot, member):
    channel = member.voice.channel if member.voice else None
    data = bot.store.get(f"room:{channel.id}") if channel else None
    if not data or data["owner"] != member.id:
        raise ValueError("Зайди в свою временную комнату. Управлять ею может её владелец.")
    return channel, data


class RoomModal(discord.ui.Modal):
    def __init__(self, bot, mode):
        super().__init__(title="Название комнаты" if mode == "name" else "Лимит участников")
        self.bot, self.mode = bot, mode
        self.value = discord.ui.TextInput(label="Новое название" if mode == "name" else "От 0 до 99 (0 — без лимита)",
                                          max_length=80 if mode == "name" else 2)
        self.add_item(self.value)

    async def on_submit(self, interaction):
        await interaction.response.defer(ephemeral=True)
        try:
            channel, _ = owned_room(self.bot, interaction.user)
            value = self.value.value.strip()
            if self.mode == "name":
                if not value:
                    raise ValueError("Название не может быть пустым.")
                await channel.edit(name=value, reason="AFTERSHOT: название личной комнаты")
            else:
                if not value.isascii() or not value.isdigit() or not 0 <= int(value) <= 99:
                    raise ValueError("Введи целое число от 0 до 99.")
                await channel.edit(user_limit=int(value), reason="AFTERSHOT: лимит личной комнаты")
            await reply(interaction, "Готово.")
        except (ValueError, discord.HTTPException) as error:
            await reply(interaction, str(error) if isinstance(error, ValueError) else "Discord отклонил изменение. Попробуй позже и проверь права бота.")


class RoomView(SafeView):
    def __init__(self, bot):
        super().__init__(timeout=None)
        self.bot = bot

    @discord.ui.button(label="Название", emoji="✏️", custom_id="aftershot:room:name")
    async def rename(self, interaction, button):
        owned_room(self.bot, interaction.user)
        await interaction.response.send_modal(RoomModal(self.bot, "name"))

    @discord.ui.button(label="Лимит", emoji="👥", custom_id="aftershot:room:limit")
    async def limit(self, interaction, button):
        owned_room(self.bot, interaction.user)
        await interaction.response.send_modal(RoomModal(self.bot, "limit"))

    async def set_locked(self, interaction, locked):
        await interaction.response.defer(ephemeral=True)
        channel, data = owned_room(self.bot, interaction.user)
        overwrite = channel.overwrites_for(interaction.guild.default_role)
        overwrite.connect = not locked
        await channel.set_permissions(interaction.guild.default_role, overwrite=overwrite,
                                      reason="AFTERSHOT: доступ в личную комнату")
        self.bot.store.set(f"room:{channel.id}", {**data, "locked": locked})
        await reply(interaction, "Вход закрыт. Уже подключённые игроки остаются. /room_allow — разрешить вход другу."
                    if locked else "Вход в комнату открыт.")

    @discord.ui.button(label="Закрыть", emoji="🔒", custom_id="aftershot:room:lock")
    async def lock_room(self, interaction, button):
        await self.set_locked(interaction, True)

    @discord.ui.button(label="Открыть", emoji="🔓", custom_id="aftershot:room:unlock")
    async def unlock_room(self, interaction, button):
        await self.set_locked(interaction, False)


class SetupView(SafeView):
    def __init__(self, bot, owner_id):
        super().__init__(timeout=300)
        self.bot, self.owner_id = bot, owner_id

    @discord.ui.button(label="Создать AFTERSHOT", style=discord.ButtonStyle.success)
    async def apply(self, interaction, button):
        if interaction.user.id != self.owner_id or interaction.user.id != interaction.guild.owner_id:
            return await reply(interaction, "Установка доступна владельцу сервера, открывшему предпросмотр.")
        lock = self.bot.locks["setup"]
        if lock.locked():
            return await reply(interaction, "Установка уже выполняется.")
        await interaction.response.defer()
        button.disabled = True
        await interaction.edit_original_response(view=self)
        async with lock:
            stage = "создание структуры"
            try:
                counts = await self.bot.provision.run(interaction.guild)
                stage = "публикация информационных панелей"
                await self.bot.publish_panels(interaction.guild)
                await self.bot.audit(interaction.guild, "Структура сервера создана или восстановлена.")
                await reply(interaction, f"Готово! Создано новых ролей: {counts['roles']}, категорий: {counts['categories']}, "
                            f"каналов: {counts['channels']}. Существующие объекты бота обновлены. Повторить можно через /setup.")
            except (ValueError, discord.HTTPException) as error:
                LOG.exception("Setup failed")
                details = str(error) if isinstance(error, ValueError) else f"Шаг «{stage}»: {error}"
                await reply(interaction, f"Установка остановлена: {details}\n"
                            "Созданное сохранено. Исправь указанную причину и повтори /setup — бот продолжит.")
        self.stop()


class Aftershot(commands.Bot):
    def __init__(self, config=None, store=None, guild_id=None):
        self.config = config or load_blueprint(ROOT / "blueprint.json")
        self.guild_id = guild_id if guild_id is not None else int(os.getenv("GUILD_ID", "0"))
        intents = discord.Intents.none()
        intents.guilds = True
        intents.voice_states = True
        intents.members = os.getenv("ENABLE_MEMBERS_INTENT", "false").lower() == "true"
        super().__init__(command_prefix=commands.when_mentioned, intents=intents,
                         allowed_mentions=discord.AllowedMentions.none(),
                         activity=discord.Game(f"{self.config['name']} | /help"))
        self.color = int(self.config["color"].lstrip("#"), 16)
        self.store = store or Store(str(ROOT / os.getenv("DATA_PATH", "data/aftershot.sqlite3")))
        self.provision = Provisioner(self.config, self.store)
        self.locks = defaultdict(asyncio.Lock)
        self.voice_started = {}
        self.commands_synced = False
        self.last_sync_problem = None

    async def setup_hook(self):
        if not self.guild_id:
            raise ValueError("Укажи GUILD_ID в .env — ID своего Discord-сервера.")
        self.add_view(RoleView(self))
        self.add_view(PartyView(self))
        self.add_view(RoomView(self))
        await self.add_cog(Features(self))
        target = discord.Object(id=self.guild_id)
        self.tree.copy_global_to(guild=target)
        self.tree.on_error = self.command_error
        self.checkpoint.start()
        # Guild membership is available after the gateway connects. Missing access
        # must not abort login before the user can invite the bot to the server.
        self.command_retry.start()

    def install_url(self):
        if self.application_id is None:
            return "https://discord.com/developers/applications"
        return discord.utils.oauth_url(self.application_id,
                                       permissions=required_permissions(self.config),
                                       guild=discord.Object(id=self.guild_id),
                                       scopes=("bot", "applications.commands"))

    def sync_problem(self, key, message, *args):
        if self.last_sync_problem != key:
            LOG.error(message, *args)
            self.last_sync_problem = key

    async def sync_commands(self):
        async with self.locks["commands-sync"]:
            if self.commands_synced:
                return True
            guild = self.get_guild(self.guild_id)
            if guild is None:
                available = ", ".join(f"{g.name} (GUILD_ID={g.id})" for g in self.guilds) or "нет серверов"
                self.sync_problem(
                    ("guild-missing", available),
                    "Боту недоступен сервер GUILD_ID=%s. Доступные серверы: %s. "
                    "Проверь, что GUILD_ID — ID сервера, а не канала или приложения. "
                    "Пригласи именно этого бота через Guild Install: %s. "
                    "Бот остаётся онлайн; после приглашения повторит регистрацию. "
                    "Если меняешь GUILD_ID в .env или панели хостинга — перезапусти процесс.",
                    self.guild_id, available, self.install_url())
                return False
            if guild.unavailable:
                return False
            try:
                registered = await self.tree.sync(guild=discord.Object(id=self.guild_id))
            except discord.Forbidden as error:
                self.sync_problem(
                    ("forbidden", error.code),
                    "Discord отклонил регистрацию команд на сервере %s (код %s: %s). "
                    "Проверь GUILD_ID и установку приложения на этот сервер. "
                    "Повтори Guild Install для текущего приложения с bot + applications.commands: %s. "
                    "Бот продолжает работу и повторит регистрацию через 2 минуты.",
                    self.guild_id, error.code, error.text, self.install_url())
                return False
            except discord.HTTPException as error:
                self.sync_problem(("http", error.status, error.code),
                                  "Не удалось зарегистрировать команды (HTTP %s, Discord %s). "
                                  "Повторная попытка через 2 минуты.", error.status, error.code)
                return False
            self.commands_synced = True
            self.last_sync_problem = None
            LOG.info("Зарегистрировано команд: %s на сервере %s. Владелец может выполнить /setup.",
                     len(registered), self.guild_id)
            return True

    @tasks.loop(minutes=2)
    async def command_retry(self):
        await self.sync_commands()

    @command_retry.before_loop
    async def before_command_retry(self):
        await self.wait_until_ready()

    async def on_guild_join(self, guild):
        if guild.id == self.guild_id:
            await self.sync_commands()

    async def on_guild_remove(self, guild):
        if guild.id == self.guild_id:
            self.commands_synced = False
            self.last_sync_problem = None

    async def command_error(self, interaction, error):
        original = getattr(error, "original", error)
        if isinstance(original, (ValueError, app_commands.CheckFailure)):
            message = str(original) or "Эта команда тебе недоступна."
        elif isinstance(original, discord.Forbidden):
            message = "Не хватает прав бота. Проверь разрешения и положение его роли."
        else:
            message = "Команда не выполнена. Подробности в консоли бота."
            LOG.error("Command failed", exc_info=(type(original), original, original.__traceback__))
        await reply(interaction, message)

    async def channel(self, guild, key):
        cid = self.store.get(f"{guild.id}:channel:{key}")
        if not cid:
            return None
        try:
            return guild.get_channel(cid) or await guild.fetch_channel(cid)
        except discord.NotFound:
            return None

    async def audit(self, guild, text):
        try:
            channel = await self.channel(guild, "logs")
            if channel:
                await channel.send(embed=embed(self, "Служебная запись", text))
        except discord.HTTPException:
            LOG.warning("Could not write audit log")

    async def panel(self, guild, key, title, text, view=None):
        channel = await self.channel(guild, key)
        if not channel:
            raise ValueError(f"Не найден канал панели: {key}")
        state_key = f"{guild.id}:panel:{key}"
        message_id = self.store.get(state_key)
        if message_id:
            try:
                message = await channel.fetch_message(message_id)
                await message.edit(embed=embed(self, title, text), view=view)
                return
            except discord.NotFound:
                pass
        message = await channel.send(embed=embed(self, title, text), view=view)
        self.store.set(state_key, message.id)

    async def publish_panels(self, guild):
        await self.panel(guild, "welcome", f"Ты в {self.config['name']}",
                         "Выбирай игровые роли, заходи в голосовой и собирай команду.\n"
                         "💬 Общение — основной чат.\n🎯 Кто играет — сбор пачки через /party.\n➕ Создать комнату — личный голосовой.")
        await self.panel(guild, "info", "Один сервер. Своя команда.",
                         "**Общение**\nУважай участников. Без травли, угроз, спама и публикации чужих личных данных.\n\n"
                         "**Голосовые**\nНе мешай играющим: согласуй музыку и громкие звуки. Отошёл — переходи в AFK.\n\n"
                         "**Игра**\nИграем честно. Ошибки обсуждаем по делу. Спорные моменты разбираем спокойно.\n\n"
                         "**Роли**\nИгры и уведомления выбираются кнопками. Руководство и CORE назначает владелец.\n\n"
                         "**Команды**\n/help — все возможности бота.")
        await self.panel(guild, "roles", "Выбери свои роли",
                         "Кнопка добавляет роль, повторное нажатие убирает её.\n"
                         "PLAYER — участник; CS2 и FPS — игры; НА СБОР и НОЧНАЯ СМЕНА — добровольные уведомления.", RoleView(self))
        await self.panel(guild, "room_panel", "Твоя комната",
                         "Зайди в «➕・создать-комнату». Бот создаст комнату и переместит тебя.\n"
                         "Кнопки ниже работают, пока ты находишься в своей комнате.\n"
                         "/room_allow — разрешить вход участнику.\n/room_transfer — передать владение.\n"
                         "Когда комната опустеет, бот удалит её.", RoomView(self))
        await self.panel(guild, "commands", "AFTERSHOT • команды",
                         "/party — сбор команды с кнопками.\n/teams — случайные команды из твоего голосового.\n"
                         "/card — время в голосовых и награды.\n/award — выдать награду (руководство).\n"
                         "/room_allow, /room_transfer — управление своей комнатой.\n/setup — структура (владелец).\n"
                         "/export — резервная копия схемы и ID объектов (владелец).")

    async def on_ready(self):
        LOG.info("Online as %s | guild %s", self.user, self.guild_id)
        await self.sync_commands()
        guild = self.get_guild(self.guild_id)
        if not guild:
            return
        # Restore empty-room cleanup after a process restart.
        for key, data in self.store.scan("room:"):
            if data["guild"] != guild.id:
                continue
            channel = guild.get_channel(int(key.split(":")[1]))
            if not channel:
                self.store.delete(key)
            elif not channel.members:
                try:
                    await channel.delete(reason="AFTERSHOT: пустая временная комната после запуска")
                    self.store.delete(key)
                except discord.HTTPException:
                    LOG.exception("Room cleanup failed")
        for channel in guild.voice_channels:
            if channel.id == self.store.get(f"{guild.id}:channel:afk"):
                continue
            for member in channel.members:
                if not member.bot:
                    self.voice_started.setdefault((guild.id, member.id), time.monotonic())

    async def on_disconnect(self):
        # Do not count time while the bot cannot observe voice membership.
        for key in list(self.voice_started):
            self.flush_voice(key, stop=True)

    async def on_member_join(self, member):
        if member.guild.id != self.guild_id or member.bot:
            return
        try:
            role = self.provision.object(member.guild, "role", "player")
            if role:
                await member.add_roles(role, reason="AFTERSHOT: новый участник")
            channel = await self.channel(member.guild, "welcome")
            if channel:
                await channel.send(embed=embed(self, "К нам подключился игрок", f"{member.mention}, добро пожаловать! Выбери роли и залетай в голосовой."))
        except discord.HTTPException:
            LOG.exception("Welcome failed")

    def flush_voice(self, key, stop=False):
        started = self.voice_started.get(key)
        if started is None:
            return
        now = time.monotonic()
        state_key = f"voice:{key[0]}:{key[1]}"
        self.store.set(state_key, self.store.get(state_key, 0) + max(0, now - started))
        if stop:
            self.voice_started.pop(key, None)
        else:
            self.voice_started[key] = now

    @tasks.loop(seconds=60)
    async def checkpoint(self):
        for key in list(self.voice_started):
            self.flush_voice(key)

    @checkpoint.before_loop
    async def before_checkpoint(self):
        await self.wait_until_ready()

    async def close(self):
        self.command_retry.cancel()
        self.checkpoint.cancel()
        for key in list(self.voice_started):
            self.flush_voice(key, stop=True)
        await super().close()
        self.store.close()

    async def on_voice_state_update(self, member, before, after):
        if member.guild.id != self.guild_id or member.bot or before.channel == after.channel:
            return
        guild = member.guild
        key = (guild.id, member.id)
        afk = self.store.get(f"{guild.id}:channel:afk")
        self.flush_voice(key, stop=True)
        if after.channel and after.channel.id != afk:
            self.voice_started[key] = time.monotonic()
        try:
            if before.channel:
                async with self.locks[f"room-clean:{before.channel.id}"]:
                    row_key = f"room:{before.channel.id}"
                    data = self.store.get(row_key)
                    if data and not before.channel.members:
                        try:
                            await before.channel.delete(reason="AFTERSHOT: комната опустела")
                        except discord.NotFound:
                            pass
                        self.store.delete(row_key)
            generator_id = self.store.get(f"{guild.id}:channel:generator")
            if after.channel and after.channel.id == generator_id:
                async with self.locks[f"room-create:{member.id}"]:
                    if not member.voice or member.voice.channel.id != generator_id:
                        return
                    # Reuse an existing owned room instead of creating unlimited rooms.
                    room = None
                    for row_key, data in self.store.scan("room:"):
                        if data["owner"] == member.id and data["guild"] == guild.id:
                            room = guild.get_channel(int(row_key.split(":")[1]))
                            if room:
                                break
                    if not room:
                        category = self.provision.object(guild, "category", "temp")
                        if not category:
                            raise ValueError("Не найдена категория временных комнат.")
                        overwrites = dict(category.overwrites)
                        overwrites[member] = discord.PermissionOverwrite(view_channel=True, connect=True, speak=True)
                        room = await guild.create_voice_channel(name=f"🎮・{member.display_name}"[:100], category=category,
                                                                overwrites=overwrites, user_limit=5,
                                                                reason="AFTERSHOT: временная комната")
                        self.store.set(f"room:{room.id}", {"guild": guild.id, "owner": member.id, "locked": False})
                    try:
                        await member.move_to(room, reason="AFTERSHOT: личная комната")
                    except discord.HTTPException:
                        if not room.members:
                            await room.delete(reason="AFTERSHOT: не удалось переместить владельца")
                            self.store.delete(f"room:{room.id}")
                        raise
        except (discord.HTTPException, ValueError):
            LOG.exception("Voice event failed")
            await self.audit(guild, "Ошибка управления временной комнатой. Проверь права бота и консоль.")


class Features(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    async def cog_app_command_check(self, interaction):
        return interaction.guild_id == self.bot.guild_id

    @app_commands.command(name="setup", description="Предпросмотр и создание структуры AFTERSHOT")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    async def setup_server(self, interaction):
        if interaction.user.id != interaction.guild.owner_id:
            raise ValueError("Структуру устанавливает владелец сервера.")
        self.bot.provision.preflight(interaction.guild)
        config = self.bot.config
        channels = sum(len(c["channels"]) for c in config["categories"])
        await reply(interaction, embed=embed(self.bot, "Установка AFTERSHOT",
                    f"Название сервера станет **{config['name']}**.\n"
                    f"Ролей: **{len(config['roles'])}** • Категорий: **{len(config['categories'])}** • Каналов: **{channels}**\n\n"
                    "Бот настроит права своих объектов, порядок ролей, AFK и панели. Повторная установка восстановит их по ID.\n"
                    "Посторонние каналы и роли сохраняются. Общий порядок категорий изменится.\n"
                    "Копия схемы перед изменениями: /export. Продолжить — кнопкой ниже."),
                    view=SetupView(self.bot, interaction.user.id))

    @app_commands.command(name="party", description="Собрать команду с кнопками участия")
    @app_commands.guild_only()
    @app_commands.describe(game="Например, CS2", slots="Общее число игроков вместе с тобой", when="Когда играем",
                           ping="Уведомить добровольно подписавшихся", night="При ping уведомить НОЧНУЮ СМЕНУ вместо НА СБОР")
    @app_commands.checks.cooldown(1, 120, key=lambda i: (i.guild_id, i.user.id))
    async def party(self, interaction, game: app_commands.Range[str, 1, 40] = "CS2",
                    slots: app_commands.Range[int, 2, 10] = 5, when: app_commands.Range[str, 1, 100] = "Сейчас",
                    ping: bool = False, night: bool = False):
        await interaction.response.defer(ephemeral=True)
        channel = await self.bot.channel(interaction.guild, "looking")
        if not channel:
            raise ValueError("Сначала владелец должен выполнить /setup.")
        if not channel.permissions_for(interaction.user).view_channel:
            raise ValueError("У тебя нет доступа к каналу сборов.")
        party = {"guild": interaction.guild_id, "host": interaction.user.id, "game": game,
                 "slots": slots, "when": when, "players": [interaction.user.id], "later": [], "closed": False}
        # Persist state before attaching buttons. A crash before saving cannot leave live broken buttons.
        message = await channel.send(embed=party_embed(self.bot, party))
        self.bot.store.set(f"party:{message.id}", party)
        await message.edit(view=PartyView(self.bot))
        note = ""
        if ping:
            async with self.bot.locks["party-ping"]:
                last = self.bot.store.get(f"{interaction.guild_id}:last_ping", 0)
                role = self.bot.provision.object(interaction.guild, "role", "night" if night else "party_ping")
                if time.time() - last < 900:
                    note = " Уведомление пропущено: общий интервал — 15 минут."
                elif role:
                    # Make only this opt-in role mentionable for the duration of the send.
                    previous = role.mentionable
                    try:
                        await role.edit(mentionable=True, reason="AFTERSHOT: добровольное уведомление")
                        await channel.send(f"{role.mention} Собираем команду: {message.jump_url}",
                                           allowed_mentions=discord.AllowedMentions(everyone=False, users=False, roles=[role]))
                        self.bot.store.set(f"{interaction.guild_id}:last_ping", time.time())
                    finally:
                        await role.edit(mentionable=previous, reason="AFTERSHOT: уведомление отправлено")
        await reply(interaction, f"Сбор создан: {message.jump_url}{note}")

    @app_commands.command(name="teams", description="Разделить участников твоего голосового на две команды")
    @app_commands.guild_only()
    async def teams(self, interaction):
        channel = interaction.user.voice.channel if interaction.user.voice else None
        if not channel:
            raise ValueError("Сначала зайди в голосовой канал.")
        a, b = split_teams([m.id for m in channel.members if not m.bot])
        result = embed(self.bot, "Команды готовы", "Случайное разделение. Игроки сами переходят в каналы команд.")
        result.add_field(name="⚔️ Команда А", value="\n".join(f"<@{uid}>" for uid in a))
        result.add_field(name="🛡️ Команда Б", value="\n".join(f"<@{uid}>" for uid in b))
        await interaction.response.send_message(embed=result)

    @app_commands.command(name="room_allow", description="Разрешить участнику вход в твою комнату")
    @app_commands.guild_only()
    async def room_allow(self, interaction, member: discord.Member):
        await interaction.response.defer(ephemeral=True)
        channel, _ = owned_room(self.bot, interaction.user)
        overwrite = channel.overwrites_for(member)
        overwrite.view_channel, overwrite.connect = True, True
        await channel.set_permissions(member, overwrite=overwrite, reason="AFTERSHOT: приглашение в комнату")
        await reply(interaction, f"{member.mention} может войти в {channel.mention}.")

    @app_commands.command(name="room_transfer", description="Передать свою комнату участнику внутри неё")
    @app_commands.guild_only()
    async def room_transfer(self, interaction, member: discord.Member):
        await interaction.response.defer(ephemeral=True)
        channel, _ = owned_room(self.bot, interaction.user)
        async with self.bot.locks[f"room-transfer:{channel.id}"]:
            channel, data = owned_room(self.bot, interaction.user)
            if member.bot or not member.voice or member.voice.channel.id != channel.id:
                raise ValueError("Выбери участника, который сейчас находится в этой комнате.")
            if member.id == interaction.user.id:
                raise ValueError("Ты уже владелец комнаты.")
            await channel.set_permissions(member, view_channel=True, connect=True, speak=True,
                                          reason="AFTERSHOT: новый владелец комнаты")
            self.bot.store.set(f"room:{channel.id}", {**data, "owner": member.id})
        await reply(interaction, f"Комната передана {member.mention}.")

    @app_commands.command(name="card", description="Голосовая активность и награды участника")
    @app_commands.guild_only()
    async def card(self, interaction, member: discord.Member | None = None):
        member = member or interaction.user
        key = (interaction.guild_id, member.id)
        self.bot.flush_voice(key)
        seconds = int(self.bot.store.get(f"voice:{interaction.guild_id}:{member.id}", 0))
        awards = self.bot.store.get(f"awards:{interaction.guild_id}:{member.id}", [])
        result = embed(self.bot, member.display_name,
                       f"В голосовых: **{seconds // 3600} ч {(seconds % 3600) // 60} мин**\n"
                       f"Наград: **{len(awards)}**\n\n" + ("\n".join(awards[-8:]) or "Первая награда ещё впереди."))
        result.set_thumbnail(url=member.display_avatar.url)
        await interaction.response.send_message(embed=result)

    @app_commands.command(name="award", description="Выдать игроку награду и опубликовать её")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_messages=True)
    @app_commands.choices(award=[app_commands.Choice(name=x, value=x) for x in
                                ["🏆 MVP вечера", "🔥 Клатчер", "💰 Министр эко", "💥 Флешка своим"]])
    async def award(self, interaction, member: discord.Member, award: str):
        allowed = {self.bot.store.get(f"{interaction.guild_id}:role:{k}") for k in ("owner", "admin", "moderator")}
        if interaction.user.id != interaction.guild.owner_id and not any(r.id in allowed for r in interaction.user.roles):
            raise ValueError("Награды выдаёт руководство сервера.")
        choices = {"🏆 MVP вечера", "🔥 Клатчер", "💰 Министр эко", "💥 Флешка своим"}
        if award not in choices:
            raise ValueError("Выбери награду из списка.")
        await interaction.response.defer(ephemeral=True)
        channel = await self.bot.channel(interaction.guild, "achievements")
        if not channel:
            raise ValueError("Сначала выполни /setup.")
        key = f"awards:{interaction.guild_id}:{member.id}"
        values = self.bot.store.get(key, [])
        values.append(f"{award} • <t:{int(time.time())}:d>")
        self.bot.store.set(key, values)
        await channel.send(embed=embed(self.bot, award, f"Награда достаётся {member.mention}!\nВыдал: {interaction.user.mention}"))
        await reply(interaction, "Награда выдана.")

    @app_commands.command(name="export", description="Скачать схему и ID созданных объектов")
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    async def export(self, interaction):
        if interaction.user.id != interaction.guild.owner_id:
            raise ValueError("Экспорт доступен владельцу сервера.")
        guild = interaction.guild
        payload = {"blueprint": self.bot.config, "managed_state": dict(self.bot.store.scan(f"{guild.id}:")),
                   "server_before": {"name": guild.name, "afk_channel_id": guild.afk_channel.id if guild.afk_channel else None,
                                     "afk_timeout": guild.afk_timeout},
                   "note": "Это схема и ID, а не резервная копия сообщений и не автоматический откат."}
        data = io.BytesIO(json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"))
        await reply(interaction, file=discord.File(data, filename="AFTERSHOT-structure.json"))

    @app_commands.command(name="help", description="Все команды AFTERSHOT")
    @app_commands.guild_only()
    async def help_command(self, interaction):
        await reply(interaction, embed=embed(self.bot, "AFTERSHOT • помощь",
                    "**Собраться**\n/party — создать сбор. /teams — разделить голосовой на команды.\n\n"
                    "**Личная комната**\nЗайди в канал создания, затем используй кнопки управления.\n"
                    "/room_allow — разрешить вход. /room_transfer — передать комнату.\n\n"
                    "**Участники**\n/card — голосовая активность и награды. Игры и уведомления — в выборе ролей.\n\n"
                    "**Руководство**\n/award — награда. /setup — структура. /export — схема и ID."))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token or token == "PASTE_BOT_TOKEN_HERE":
        raise SystemExit("Создай .env по образцу .env.example и укажи DISCORD_TOKEN. Токен вводится только локально.")
    Aftershot().run(token, log_handler=None)
