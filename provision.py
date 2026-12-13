"""Resumable provisioning. Existing unrelated Discord objects are not adopted."""
from __future__ import annotations

import discord


BASE_PERMISSIONS = ["view_channel", "send_messages", "read_message_history", "add_reactions",
                    "embed_links", "attach_files", "connect", "speak", "stream", "use_voice_activation",
                    "use_application_commands", "create_public_threads", "create_private_threads", "send_messages_in_threads"]
BOT_EXTRA = ["manage_guild", "manage_channels", "manage_roles", "manage_messages", "move_members",
             "mute_members", "deafen_members", "moderate_members", "kick_members", "ban_members", "view_audit_log",
             "mention_everyone"]


def permissions(names):
    return discord.Permissions(**{name: True for name in names})


def required_permissions(config):
    names = set(BASE_PERMISSIONS + BOT_EXTRA)
    for role in config["roles"]:
        names.update(role["permissions"])
    return permissions(names)


class Provisioner:
    def __init__(self, config, store):
        self.config, self.store = config, store
        self.stage = "проверка прав"

    def object(self, guild, kind, key):
        snowflake = self.store.get(f"{guild.id}:{kind}:{key}")
        return guild.get_role(snowflake) if kind == "role" else guild.get_channel(snowflake)

    def remember(self, guild, kind, key, obj):
        self.store.set(f"{guild.id}:{kind}:{key}", obj.id)
        return obj

    def preflight(self, guild):
        me = guild.me
        if not me:
            raise ValueError("Не удалось определить роль бота. Попробуй после подключения.")
        needed = required_permissions(self.config)
        missing = [name for name, enabled in needed if enabled and not getattr(me.guild_permissions, name)]
        if missing:
            labels = {"mention_everyone": "Упоминать @everyone, @here и все роли (mention_everyone)"}
            raise ValueError("Боту не хватает прав: " + ", ".join(labels.get(name, name) for name in missing)
                             + ". Открой настройки сервера → Роли → интеграционная роль бота → Права. "
                             "Разрешения и порядок его декоративной роли 🤖 AFTERSHOT не заменяют интеграционную роль.")
        if me.top_role == guild.default_role:
            raise ValueError("Подними интеграционную роль бота на самый верх в настройках сервера → Роли.")
        for spec in self.config["roles"]:
            role = self.object(guild, "role", spec["key"])
            if role and (role.managed or role >= me.top_role):
                raise ValueError(f"Роль {role.name} должна находиться ниже роли бота.")
        # No adoption by name: prevents claiming an unrelated role or changing an existing private channel.
        for kind, specs in (("role", self.config["roles"]), ("category", self.config["categories"])):
            collection = guild.roles if kind == "role" else guild.categories
            for spec in specs:
                managed = self.object(guild, kind, spec["key"])
                if any(obj.name == spec["name"] and (not managed or obj.id != managed.id) for obj in collection):
                    raise ValueError(f"Уже существует посторонний объект «{spec['name']}». Переименуй его или измени blueprint.json.")
        for cat in self.config["categories"]:
            parent = self.object(guild, "category", cat["key"])
            if not parent:
                continue
            for spec in cat["channels"]:
                managed = self.object(guild, "channel", spec["key"])
                if any(ch.name == spec["name"] and (not managed or ch.id != managed.id) for ch in parent.channels):
                    raise ValueError(f"В категории уже есть посторонний канал «{spec['name']}».")

    def overwrites(self, guild, roles, private=False, readonly=False):
        common = dict(view_channel=True, read_message_history=True, use_application_commands=True,
                      connect=True, speak=True, stream=True, use_voice_activation=True,
                      send_messages=not readonly, add_reactions=True, embed_links=True, attach_files=True,
                      create_public_threads=not readonly, create_private_threads=False,
                      send_messages_in_threads=not readonly,
                      mention_everyone=False)
        result = {guild.default_role: discord.PermissionOverwrite(**common)}
        if private:
            result[guild.default_role] = discord.PermissionOverwrite(view_channel=False, connect=False)
        for key in ("owner", "admin", "moderator"):
            result[roles[key]] = discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                                            read_message_history=True, connect=True, speak=True)
        # Member overwrite, not a cosmetic role, so the bot cannot lock itself out.
        result[guild.me] = discord.PermissionOverwrite(view_channel=True, send_messages=True,
                                                        read_message_history=True, embed_links=True,
                                                        attach_files=True, connect=True, manage_channels=True,
                                                        move_members=True)
        return result

    async def run(self, guild):
        self.stage = "проверка прав"
        try:
            return await self._run(guild)
        except discord.HTTPException as error:
            hint = ""
            if error.code == 50013:
                hint = (" Проверь права интеграционной роли бота и подними её выше управляемых ролей. "
                        "Если на сервере требуется 2FA для модерации, проверь 2FA владельца приложения.")
            raise ValueError(f"Шаг «{self.stage}»: Discord {error.code}, {error.text}.{hint}") from error

    async def _run(self, guild):
        self.preflight(guild)
        roles, channels = {}, {}
        counts = {"roles": 0, "categories": 0, "channels": 0}
        for spec in self.config["roles"]:
            self.stage = f"создание или обновление роли {spec['name']}"
            role = self.object(guild, "role", spec["key"])
            kwargs = dict(name=spec["name"], colour=discord.Colour(int(spec["color"].lstrip("#"), 16)),
                          permissions=permissions(spec["permissions"]), hoist=spec.get("hoist", False),
                          mentionable=False, reason="AFTERSHOT: структура сервера")
            if role is None:
                role = await guild.create_role(**kwargs)
                self.remember(guild, "role", spec["key"], role)
                counts["roles"] += 1
            else:
                role = await role.edit(**kwargs)
            roles[spec["key"]] = role
        # Place our roles below the bot, above the other editable roles. Preserve unrelated relative order.
        # REST role creation and gateway cache updates can arrive in either order.
        self.stage = "порядок ролей"
        fresh_roles = await guild.fetch_roles()
        top = discord.utils.get(fresh_roles, id=guild.me.top_role.id)
        if top is None:
            raise ValueError("Не найдена интеграционная роль бота. Повтори установку после подключения.")
        owned = {r.id for r in roles.values()}
        other = sorted((r for r in fresh_roles if r.id not in owned and r != guild.default_role and r < top),
                       key=lambda r: r.position)
        # Move only our roles; integrations belonging to other apps must not be edited.
        ordered = list(reversed(list(roles.values())))
        await guild.edit_role_positions(positions={role: len(other) + i + 1 for i, role in enumerate(ordered)},
                                        reason="AFTERSHOT: порядок ролей")
        if guild.owner:
            self.stage = "выдача OWNER владельцу сервера"
            await guild.owner.add_roles(roles["owner"], reason="AFTERSHOT: владелец сервера")
        self.stage = "выдача декоративной роли боту"
        await guild.me.add_roles(roles["bot"], reason="AFTERSHOT: оформление роли бота")
        for index, cat_spec in enumerate(self.config["categories"]):
            self.stage = f"создание или обновление категории {cat_spec['name']}"
            category = self.object(guild, "category", cat_spec["key"])
            private = cat_spec.get("private", False)
            kw = dict(name=cat_spec["name"], position=index,
                      overwrites=self.overwrites(guild, roles, private=private), reason="AFTERSHOT: категория")
            if category is None:
                category = await guild.create_category(**kw)
                self.remember(guild, "category", cat_spec["key"], category)
                counts["categories"] += 1
            else:
                category = await category.edit(**kw)
            for position, spec in enumerate(cat_spec["channels"]):
                self.stage = f"создание или обновление канала {spec['name']}"
                channel = self.object(guild, "channel", spec["key"])
                cls = discord.TextChannel if spec["type"] == "text" else discord.VoiceChannel
                if channel and not isinstance(channel, cls):
                    raise ValueError(f"Тип сохранённого канала {spec['name']} изменён. Верни исходный тип.")
                kwargs = dict(name=spec["name"], category=category, position=position,
                              overwrites=self.overwrites(guild, roles, private=private, readonly=spec.get("readonly", False)),
                              reason="AFTERSHOT: канал")
                if spec["type"] == "text":
                    kwargs.update(topic=spec.get("topic", ""), slowmode_delay=spec.get("slowmode", 0))
                else:
                    kwargs.update(user_limit=spec.get("limit", 0), bitrate=64000)
                if channel is None:
                    create = guild.create_text_channel if spec["type"] == "text" else guild.create_voice_channel
                    channel = await create(**kwargs)
                    self.remember(guild, "channel", spec["key"], channel)
                    counts["channels"] += 1
                else:
                    channel = await channel.edit(**kwargs)
                channels[spec["key"]] = channel
        self.stage = "название сервера и AFK"
        await guild.edit(name=self.config["name"], afk_channel=channels["afk"], afk_timeout=300,
                         reason="AFTERSHOT: название и AFK")
        return counts
