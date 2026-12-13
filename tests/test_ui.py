import unittest
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import discord

from bot import Aftershot, Features, PartyView, RoleView, RoomView, SetupView
from core import Store, load_blueprint


class UITests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.config = load_blueprint(Path(__file__).resolve().parents[1] / "blueprint.json")
        self.store = Store(":memory:")
        self.bot = Aftershot(self.config, self.store, guild_id=123)

    async def asyncTearDown(self):
        await self.bot.close()

    async def test_views_remain_dispatchable_after_restart(self):
        for cls in (RoleView, PartyView, RoomView):
            view = cls(self.bot)
            self.assertTrue(view.is_persistent())
            ids = [item.custom_id for item in view.children]
            self.assertEqual(len(ids), len(set(ids)))
        roles = RoleView(self.bot)
        self.assertEqual(len(roles.children), 5)
        self.assertFalse(any("admin" in item.custom_id or "owner" in item.custom_id for item in roles.children))

    async def test_setup_callback_rechecks_owner(self):
        view = SetupView(self.bot, 10)
        interaction = MagicMock()
        interaction.user.id = 20
        interaction.guild.owner_id = 10
        interaction.response.is_done.return_value = False
        interaction.response.send_message = AsyncMock()
        self.bot.provision.run = AsyncMock()
        await view.children[0].callback(interaction)
        self.bot.provision.run.assert_not_called()
        interaction.response.send_message.assert_awaited_once()

    async def test_all_commands_register_without_discord_login(self):
        await self.bot.add_cog(Features(self.bot))
        names = {cmd.name for cmd in self.bot.tree.get_commands()}
        self.assertEqual(names, {"setup", "party", "teams", "card", "award", "export", "help", "room_allow", "room_transfer"})
        self.assertFalse(self.bot.intents.message_content)
        self.assertFalse(self.bot.intents.presences)

    async def test_disconnect_saves_observed_time_and_stops_offline_counting(self):
        self.bot.voice_started[(123, 10)] = time.monotonic() - 120
        await self.bot.on_disconnect()
        self.assertGreaterEqual(self.store.get("voice:123:10"), 120)
        self.assertNotIn((123, 10), self.bot.voice_started)

    def available_guild(self, guild_id=123):
        guild = MagicMock(spec=discord.Guild)
        guild.id, guild.name, guild.unavailable = guild_id, "AFTERSHOT test", False
        self.bot._connection._guilds[guild_id] = guild
        return guild

    async def test_startup_does_not_sync_before_gateway_connection(self):
        self.bot.tree.sync = AsyncMock()
        self.bot.checkpoint.start = MagicMock()
        self.bot.command_retry.start = MagicMock()
        await self.bot.setup_hook()
        self.bot.tree.sync.assert_not_awaited()
        self.bot.command_retry.start.assert_called_once()
        self.assertEqual(len(self.bot.tree.get_commands(guild=discord.Object(id=123))), 9)

    async def test_wrong_guild_id_does_not_call_discord_or_change_target(self):
        self.available_guild(999)
        self.bot.tree.sync = AsyncMock()
        with self.assertLogs("aftershot", level="ERROR") as logs:
            self.assertFalse(await self.bot.sync_commands())
        self.bot.tree.sync.assert_not_awaited()
        self.assertEqual(self.bot.guild_id, 123)
        self.assertIn("GUILD_ID=999", " ".join(logs.output))

    async def test_forbidden_does_not_crash_and_retry_can_succeed(self):
        self.available_guild()
        response = MagicMock(status=403, reason="Forbidden")
        error = discord.Forbidden(response, {"code": 50001, "message": "Missing Access"})
        self.bot.tree.sync = AsyncMock(side_effect=[error, [object()]])
        with self.assertLogs("aftershot", level="ERROR") as logs:
            self.assertFalse(await self.bot.sync_commands())
        self.assertFalse(self.bot.commands_synced)
        self.assertIn("50001", " ".join(logs.output))
        self.assertTrue(await self.bot.sync_commands())
        self.assertTrue(self.bot.commands_synced)
        self.assertTrue(await self.bot.sync_commands())
        self.assertEqual(self.bot.tree.sync.await_count, 2)

    async def test_transient_api_failure_can_retry(self):
        self.available_guild()
        response = MagicMock(status=503, reason="Service unavailable")
        error = discord.HTTPException(response, {"code": 0, "message": "Unavailable"})
        self.bot.tree.sync = AsyncMock(side_effect=[error, []])
        with self.assertLogs("aftershot", level="ERROR"):
            self.assertFalse(await self.bot.sync_commands())
        self.assertTrue(await self.bot.sync_commands())

    async def test_inviting_later_registers_commands_without_restart(self):
        self.bot.tree.sync = AsyncMock(return_value=[])
        with self.assertLogs("aftershot", level="ERROR"):
            await self.bot.sync_commands()
        guild = self.available_guild()
        await self.bot.on_guild_join(guild)
        self.assertTrue(self.bot.commands_synced)
        self.bot.tree.sync.assert_awaited_once()

    async def test_invite_uses_current_app_target_guild_and_required_scopes(self):
        from urllib.parse import parse_qs, urlparse
        self.bot._connection.application_id = 987654321
        query = parse_qs(urlparse(self.bot.install_url()).query)
        self.assertEqual(query["client_id"], ["987654321"])
        self.assertEqual(query["guild_id"], ["123"])
        self.assertEqual(set(query["scope"][0].split()), {"bot", "applications.commands"})


if __name__ == "__main__":
    unittest.main()
