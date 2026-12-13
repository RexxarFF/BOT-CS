import unittest
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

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


if __name__ == "__main__":
    unittest.main()
