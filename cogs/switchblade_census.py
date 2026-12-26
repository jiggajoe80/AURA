"""Private on-demand census. One fresh discovery and sample per interaction."""
import asyncio
import logging
import os
from datetime import datetime, timezone

import discord
from discord import app_commands
from discord.ext import commands

from cogs.switchblade_qualification import publish_guild_command, verified_private_channel
from switchblade import GUILD, OWNER, wire_instant
from switchblade_host import PREFIX

log = logging.getLogger("Aura.census")


async def read_census(runtime):
    try:
        async with asyncio.timeout(11):
            capabilities = await runtime.start()
            if not any(item["name"] == "runtime.extended" and item["state"] == "available"
                       and item["version"] == 1 for item in capabilities["features"]):
                raise ValueError("Census unavailable")
            snapshot = await runtime.port.snapshot()
            population = snapshot["population"]
            if not population or population["generation"] != capabilities["game_generation"]:
                raise ValueError("Population unavailable")
            age = (datetime.now(timezone.utc) - wire_instant(population["observed_at"])).total_seconds()
            if not -1 <= age <= 20 or population["source"] != "Universe.getPlayerCount":
                raise ValueError("Source unavailable")
            log.info("Verified request=%s generation=%s source_utc=%s population=%s",
                     snapshot["request_id"], population["generation"],
                     population["observed_at"], population["value"])
            return (f"Connected players: {population['value']}\n"
                    f"All worlds · {population['observed_at']}\n"
                    "Roster, capacity and occupancy unknown.")
    except (OSError, ValueError, KeyError, TypeError):
        runtime.port.withdraw()
        log.warning("Census unavailable. Observation withdrawn.")
        return "Population unavailable."


class PrivateCensus(commands.Cog):
    def __init__(self, bot, channel):
        self.bot = bot
        self.channel = channel
        self.attempted = False
        self.published = False
        self.lock = asyncio.Lock()

    def allowed(self):
        return verified_private_channel(self.bot, self.channel)

    @commands.Cog.listener("on_ready")
    async def ready(self):
        if self.attempted:
            return
        self.attempted = True
        async with self.lock:
            await read_census(self.bot.switchblade_runtime)
        try:
            self.published = await publish_guild_command(self.bot, self.population, self.allowed)
            log.info("Private census command verified=%s", self.published)
        except (discord.HTTPException, KeyError, TypeError, ValueError, TimeoutError):
            log.warning("Private census command held")

    @app_commands.command(name="sb-community", description="Check current Hytale population privately")
    @app_commands.default_permissions()
    @app_commands.guild_only()
    async def population(self, interaction: discord.Interaction):
        if (not self.published or (interaction.user.id, interaction.guild_id, interaction.channel_id)
                != (OWNER, GUILD, self.channel) or not self.allowed() or self.lock.locked()):
            await interaction.response.send_message("Census unavailable here.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        async with self.lock:
            result = await read_census(self.bot.switchblade_runtime)
        if self.allowed():
            await interaction.followup.send(result, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


async def setup(bot):
    channel = int(os.environ[PREFIX + "_PRIVATE_CHANNEL"])
    cog = PrivateCensus(bot, channel)
    app_commands.guilds(GUILD)(cog.population)
    await bot.add_cog(cog)
