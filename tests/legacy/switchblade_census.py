"""Private on-demand census. One fresh discovery and sample per interaction."""
import asyncio
import logging
import os
from typing import Literal
from guild_settings import SettingsError
from datetime import datetime, timezone

import discord
from discord import app_commands
from discord.ext import commands

from cogs.switchblade_qualification import publish_guild_command
from switchblade import GUILD, OWNER, wire_instant
from switchblade_host import PREFIX

log = logging.getLogger("Aura.census")


async def read_census(runtime,bot=None):
    chat=bot and bot.get_cog("Chat")
    if chat and getattr(chat.link,"b2",None):
        try:
            info=await chat.link.request("b2.runtime",{})
            age=(datetime.now(timezone.utc)-wire_instant(info["at"])).total_seconds()
            if not -1<=age<=15:raise ValueError()
            lines=[f"Connected players: {info['count']}  |  Capacity: {info['capacity'] or 'Unknown'}",
                f"All worlds | <t:{int(wire_instant(info['at']).timestamp())}:T>"]
            if info["occupancy"] is not None:lines.append(f"Occupancy: {info['occupancy']}%")
            if info["worlds"] is None:lines.append("World breakdown unavailable.")
            else:
                for row in info["worlds"].values():
                    lines.append(f"{row['role'].title()}: {row['count']} (including {row['spectators']} spectators)")
            lines.append(f"Gameplay: {info['readiness']}  |  TPS: {info['tps'] if info['tps'] is not None else 'Unknown'}")
            return "\n".join(lines)[:1750]
        except Exception:pass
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
                    f"All worlds | <t:{int(wire_instant(population['observed_at']).timestamp())}:T>\n"
                    "Roster, capacity and occupancy unknown.")
    except (OSError, ValueError, KeyError, TypeError):
        runtime.port.withdraw()
        log.warning("Census unavailable. Observation withdrawn.")
        return "Population unavailable."


class PrivateCensus(commands.Cog):
    def __init__(self, bot, channel):
        self.bot = bot
        self.channel = channel
        self.visibility_hold = False
        self.toggle_ready = False
        self.attempted = False
        self.published = False
        self.lock = asyncio.Lock()

    def allowed(self):
        # Registration grants no data access. The callback checks the exact interaction.
        return 0 < self.channel < 2**64

    def preference(self):
        if self.visibility_hold:
            return None
        try:
            return self.bot.settings.public_lookup(GUILD)
        except SettingsError:
            return None

    def authorized(self, interaction):
        return (interaction.user.id, interaction.guild_id, interaction.channel_id) == (OWNER, GUILD, self.channel)

    @app_commands.command(name="sb-visibility", description="Check or set the default audience for Switchblade replies")
    @app_commands.default_permissions()
    @app_commands.guild_only()
    async def visibility(self, interaction: discord.Interaction, mode: Literal["public", "private"] | None = None):
        if not self.toggle_ready or not self.authorized(interaction) or self.lock.locked():
            await interaction.response.send_message("Visibility control unavailable here or busy.", ephemeral=True)
            return
        async with self.lock:
            await interaction.response.defer(ephemeral=True)
            try:
                if self.visibility_hold:
                    async with self.bot.settings.lock:
                        await self.bot.settings.read()
                    self.visibility_hold = False
                row = self.bot.settings.public_lookup(GUILD)
                if mode is not None:
                    await self.bot.settings.update_public_lookup(GUILD, row["revision"], row["enabled"], mode)
                    row = self.bot.settings.public_lookup(GUILD)
                    if row["visibility"] != mode:
                        raise SettingsError("Unconfirmed")
                result = "Switchblade replies: " + row["visibility"] + "."
            except SettingsError:
                self.visibility_hold = True
                result = "Visibility unavailable. Check the saved setting again before requesting a result."
            await interaction.followup.send(result, ephemeral=True)

    @commands.Cog.listener("on_ready")
    async def ready(self):
        if self.attempted:
            return
        self.attempted = True
        async with self.lock:
            await read_census(self.bot.switchblade_runtime)
        log.info("Switchblade reply mode=%s", (self.preference() or {}).get("visibility", "unavailable"))
        try:
            self.toggle_ready = await publish_guild_command(self.bot, self.visibility, self.allowed)
            log.info("sb-visibility verified=%s", self.toggle_ready)
        except (discord.HTTPException, KeyError, TypeError, ValueError, TimeoutError):
            log.warning("Visibility control held")
        try:
            self.published = await publish_guild_command(self.bot, self.population, self.allowed)
            log.info("Private census command verified=%s", self.published)
        except (discord.HTTPException, KeyError, TypeError, ValueError, TimeoutError):
            log.warning("Private census command held")

    @app_commands.command(name="sb-community", description="Check the current Hytale player count")
    @app_commands.default_permissions()
    @app_commands.guild_only()
    async def population(self, interaction: discord.Interaction):
        if not self.published or not self.authorized(interaction) or self.lock.locked():
            await interaction.response.send_message("Census unavailable here or busy.", ephemeral=True)
            return
        async with self.lock:
            row = self.preference()
            if row is None:
                await interaction.response.send_message("Visibility unavailable. Census withheld.", ephemeral=True)
                return
            private = row["visibility"] == "private"
            await interaction.response.defer(ephemeral=private)
            result = await read_census(self.bot.switchblade_runtime,self.bot)
            if self.preference() != row:
                result = "Settings changed. Census withheld."
            await interaction.followup.send(result, ephemeral=private, allowed_mentions=discord.AllowedMentions.none())


async def setup(bot):
    channel = int(os.environ[PREFIX + "_PRIVATE_CHANNEL"])
    cog = PrivateCensus(bot, channel)
    app_commands.guilds(GUILD)(cog.population)
    app_commands.guilds(GUILD)(cog.visibility)
    await bot.add_cog(cog)
