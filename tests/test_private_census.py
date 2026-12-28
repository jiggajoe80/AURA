import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock, patch

import discord
import legacy_host
from cogs.switchblade_census import read_census
from switchblade import GUILD
from switchblade_host import PREFIX
from test_sb05 import startup, CHANNEL


class CensusTests(unittest.IsolatedAsyncioTestCase):
    async def test_private_only(self):
        import legacy_host as main
        env = {PREFIX: "isolated", PREFIX+"_SOURCES": "Universe.getPlayerCount",
               PREFIX+"_URL": "https://fixture.invalid:18444/htll/v3",
               PREFIX+"_OBSERVE_TOKEN": "z"*48, PREFIX+"_RECEIVER_REVISION": "rx",
               PREFIX+"_NATIVE_REVISION": "dan", PREFIX+"_RELEASE": "rx/dan",
               PREFIX+"_PRIVATE_CHANNEL": str(CHANNEL)}
        async with main.AuraBot() as bot:
            with patch("aiohttp.ClientSession") as http:
                await startup(bot, env)
                http.assert_not_called()
            guild = discord.Object(id=GUILD)
            self.assertIsNone(bot.tree.get_command("sb-community"))
            self.assertIsNone(bot.tree.get_command("sb-operation", guild=guild))
            self.assertIsNotNone(bot.tree.get_command("sb-community", guild=guild))

    async def test_zero_loss_recovery(self):
        runtime = Mock()
        runtime.start = AsyncMock(return_value={"game_generation": "launch", "features": [
            {"name": "runtime.extended", "state": "available", "version": 1}]})
        cell = {"value": 0, "observed_at": datetime.now(timezone.utc).isoformat().replace("+00:00","Z"),
                "source":"Universe.getPlayerCount", "generation": "launch"}
        snapshot = {"request_id": "trace", "population": cell}
        runtime.port.snapshot = AsyncMock(side_effect=[
            snapshot, OSError(), dict(snapshot, population=dict(cell, generation="other")),
            dict(snapshot, population=dict(cell, observed_at="2020-01-01T00:00:00Z")), snapshot])
        self.assertIn("players: 0", await read_census(runtime))
        for _ in range(3):
            self.assertEqual(await read_census(runtime), "Population unavailable.")
        self.assertEqual(runtime.port.withdraw.call_count, 3)
        self.assertIn("players: 0", await read_census(runtime))
