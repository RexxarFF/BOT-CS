import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import discord

from core import Store, load_blueprint
from provision import Provisioner, required_permissions


class Role:
    def __init__(self, role_id, name, position, guild, managed=False):
        self.id, self.name, self.position, self.guild, self.managed = role_id, name, position, guild, managed

    def __hash__(self):
        return hash(self.id)

    def __eq__(self, other):
        return isinstance(other, Role) and self.id == other.id

    def __lt__(self, other):
        return self.position < other.position

    def __ge__(self, other):
        return self.position >= other.position

    async def edit(self, **kwargs):
        self.name = kwargs.get("name", self.name)
        return self


class Member:
    def __init__(self, guild, role):
        self.guild, self.role = guild, role
        self.guild_permissions = discord.Permissions.all()
        self.add_roles = AsyncMock()

    @property
    def top_role(self):
        return self.role


class Guild:
    def __init__(self):
        self.id = 100
        self.default_role = Role(100, "@everyone", 0, self)
        self.bot_role = Role(101, "AFTERSHOT integration", 1, self, managed=True)
        self.roles = [self.default_role, self.bot_role]
        self.me = Member(self, self.bot_role)
        self.owner = Member(self, self.default_role)
        self.channels, self.categories = [], []
        self.sequence = 1000
        self.edit = AsyncMock()
        self.create_role = AsyncMock(side_effect=self._role)
        self.create_category = AsyncMock(side_effect=self._category)
        self.create_text_channel = AsyncMock(side_effect=lambda **kw: self._channel(discord.TextChannel, **kw))
        self.create_voice_channel = AsyncMock(side_effect=lambda **kw: self._channel(discord.VoiceChannel, **kw))

    def next_id(self):
        self.sequence += 1
        return self.sequence

    async def _role(self, **kwargs):
        for role in self.roles:
            if role.position:
                role.position += 1
        role = Role(self.next_id(), kwargs["name"], 1, self)
        self.roles.append(role)
        return role

    async def fetch_roles(self):
        return list(self.roles)

    async def edit_role_positions(self, positions, **kwargs):
        for role, position in positions.items():
            if position >= self.me.top_role.position:
                raise AssertionError("Cannot move a role above the bot")
            role.position = position

    async def _category(self, **kwargs):
        category = MagicMock(spec=discord.CategoryChannel)
        category.id, category.name, category.channels = self.next_id(), kwargs["name"], []
        category.edit = AsyncMock(return_value=category)
        self.categories.append(category)
        self.channels.append(category)
        return category

    def _channel(self, kind, **kwargs):
        channel = MagicMock(spec=kind)
        channel.id, channel.name = self.next_id(), kwargs["name"]
        channel.edit = AsyncMock(return_value=channel)
        self.channels.append(channel)
        kwargs["category"].channels.append(channel)
        return channel

    def get_role(self, role_id):
        return next((r for r in self.roles if r.id == role_id), None)

    def get_channel(self, channel_id):
        return next((ch for ch in self.channels if ch.id == channel_id), None)


class ProvisionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.config = load_blueprint(Path(__file__).resolve().parents[1] / "blueprint.json")
        self.store = Store(":memory:")
        self.guild = Guild()
        self.provision = Provisioner(self.config, self.store)

    async def asyncTearDown(self):
        self.store.close()

    async def test_empty_guild_then_repeat_has_no_duplicates(self):
        first = await self.provision.run(self.guild)
        second = await self.provision.run(self.guild)
        self.assertEqual(first["roles"], 10)
        self.assertEqual(first["categories"], 9)
        self.assertGreater(first["channels"], 25)
        self.assertEqual(second, {"roles": 0, "categories": 0, "channels": 0})
        keys = [r["key"] for r in self.config["roles"]]
        ranked = [self.provision.object(self.guild, "role", key).position for key in keys]
        self.assertEqual(ranked, sorted(ranked, reverse=True))

    async def test_deleted_channel_is_recreated(self):
        await self.provision.run(self.guild)
        old = self.provision.object(self.guild, "channel", "chat")
        self.guild.channels.remove(old)
        for cat in self.guild.categories:
            if old in cat.channels:
                cat.channels.remove(old)
        counts = await self.provision.run(self.guild)
        self.assertEqual(counts, {"roles": 0, "categories": 0, "channels": 1})
        self.assertNotEqual(self.provision.object(self.guild, "channel", "chat").id, old.id)

    async def test_partial_failure_can_resume(self):
        original = self.guild.create_text_channel.side_effect
        calls = 0

        def fail_once(**kwargs):
            nonlocal calls
            calls += 1
            if calls == 3:
                raise RuntimeError("Simulated network failure")
            return original(**kwargs)

        self.guild.create_text_channel.side_effect = fail_once
        with self.assertRaises(RuntimeError):
            await self.provision.run(self.guild)
        self.guild.create_text_channel.side_effect = original
        await self.provision.run(self.guild)
        self.assertEqual(self.guild.create_role.call_count, len(self.config["roles"]))
        counts = await self.provision.run(self.guild)
        self.assertEqual(sum(counts.values()), 0)

    async def test_unowned_collision_is_rejected_before_mutations(self):
        name = self.config["roles"][1]["name"]
        self.guild.roles.append(Role(10000, name, 1, self.guild))
        with self.assertRaises(ValueError):
            await self.provision.run(self.guild)
        self.guild.create_role.assert_not_called()
        self.guild.edit.assert_not_called()

    async def test_private_and_readonly_permissions(self):
        await self.provision.run(self.guild)
        roles = {r["key"]: self.provision.object(self.guild, "role", r["key"]) for r in self.config["roles"]}
        private = self.provision.overwrites(self.guild, roles, private=True)
        self.assertFalse(private[self.guild.default_role].view_channel)
        self.assertTrue(private[roles["moderator"]].view_channel)
        self.assertTrue(private[self.guild.me].send_messages)
        self.assertNotIn(roles["player"], private)
        readonly = self.provision.overwrites(self.guild, roles, readonly=True)
        self.assertTrue(readonly[self.guild.default_role].view_channel)
        self.assertFalse(readonly[self.guild.default_role].send_messages)
        self.assertTrue(readonly[roles["admin"]].send_messages)
        self.assertFalse(readonly[self.guild.default_role].send_messages_in_threads)
        required = required_permissions(self.config)
        for overwrite in list(private.values()) + list(readonly.values()):
            allowed, denied = overwrite.pair()
            self.assertEqual((allowed.value | denied.value) & ~required.value, 0)
            # Discord restricts channel-level MANAGE_ROLES overwrites to administrators.
            self.assertIsNone(overwrite.manage_roles)

    async def test_invite_does_not_request_administrator_and_roles_fit_permissions(self):
        required = required_permissions(self.config)
        self.assertFalse(required.administrator)
        for role in self.config["roles"]:
            for name in role["permissions"]:
                self.assertTrue(getattr(required, name))
        self.assertTrue(all(not r["permissions"] for r in self.config["roles"] if r.get("self_assign")))

    async def test_full_install_without_administrator_obeys_channel_overwrite_limits(self):
        required = required_permissions(self.config)
        self.guild.me.guild_permissions = required
        original_category = self.guild.create_category.side_effect
        original_text = self.guild.create_text_channel.side_effect
        original_voice = self.guild.create_voice_channel.side_effect

        def guarded(create, kwargs):
            for overwrite in kwargs["overwrites"].values():
                allowed, denied = overwrite.pair()
                if overwrite.manage_roles is not None or (allowed.value | denied.value) & ~required.value:
                    response = MagicMock(status=400, reason="Bad Request")
                    raise discord.HTTPException(response, {"code": 50013, "message": "Missing Permissions"})
            return create(**kwargs)

        async def create_category(**kwargs):
            return await guarded(original_category, kwargs)

        self.guild.create_category.side_effect = create_category
        self.guild.create_text_channel.side_effect = lambda **kwargs: guarded(original_text, kwargs)
        self.guild.create_voice_channel.side_effect = lambda **kwargs: guarded(original_voice, kwargs)
        result = await self.provision.run(self.guild)
        self.assertEqual(result, {"roles": 10, "categories": 9, "channels": 29})
        self.assertFalse(required.administrator)

    async def test_missing_deny_permission_is_detected_before_mutation(self):
        permitted = required_permissions(self.config)
        permitted.mention_everyone = False
        self.guild.me.guild_permissions = permitted
        with self.assertRaisesRegex(ValueError, "mention_everyone"):
            await self.provision.run(self.guild)
        self.guild.create_role.assert_not_called()

    async def test_role_reorder_does_not_edit_other_integrations(self):
        unrelated = Role(9000, "Other bot integration", 1, self.guild, managed=True)
        self.guild.roles.append(unrelated)
        self.guild.bot_role.position = 2
        original = self.guild.edit_role_positions

        async def guarded(positions, **kwargs):
            self.assertNotIn(unrelated, positions)
            await original(positions, **kwargs)

        self.guild.edit_role_positions = guarded
        await self.provision.run(self.guild)

    async def test_400_missing_permissions_reports_failed_category_and_can_resume(self):
        original = self.guild.create_category.side_effect
        response = MagicMock(status=400, reason="Bad Request")
        error = discord.HTTPException(response, {"code": 50013, "message": "Missing Permissions"})
        self.guild.create_category.side_effect = error
        with self.assertRaisesRegex(ValueError, "категории ☁️ AFTERSHOT.*50013"):
            await self.provision.run(self.guild)
        self.guild.create_category.side_effect = original
        result = await self.provision.run(self.guild)
        self.assertEqual(result, {"roles": 0, "categories": 9, "channels": 29})


if __name__ == "__main__":
    unittest.main()
