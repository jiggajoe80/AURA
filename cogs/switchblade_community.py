"""Guild-scoped Release A member lookups and owner controls."""
import logging
import os
from typing import Literal

import discord
from discord import app_commands
from discord.ext import commands

from cogs.switchblade_candidate import lookup_embed
from cogs.switchblade_qualification import publish_guild_command
from guild_settings import SettingsError
from switchblade import GUILD, OWNER
from switchblade_public import HOSTS, bind_public_lookup

LOG = logging.getLogger(__name__)
Visibility = Literal["public", "private"]
Visual = Literal["head", "body", "viewer", "cape", "cosmetic"]


class CommunityLookup(commands.Cog):
    def __init__(self, bot, public):
        self.bot = bot
        self.public = public
        self.published = set()
        self.attempted = set()

    def preferences(self):
        try:
            return self.bot.settings.public_lookup(GUILD)
        except SettingsError:
            return None

    def enabled(self):
        row = self.preferences()
        return row is not None and row["enabled"]

    async def publish(self, command, allowed):
        if command.name in self.attempted or not allowed():
            return
        self.attempted.add(command.name)
        try:
            if await publish_guild_command(self.bot, command, allowed):
                self.published.add(command.name)
        except (discord.HTTPException, KeyError, TypeError, ValueError, TimeoutError):
            LOG.warning("Switchblade community command held. Verify its registry entry.")

    @commands.Cog.listener("on_ready")
    async def publish_commands(self):
        await self.publish(self.configure, lambda: self.preferences() is not None)
        await self.publish(self.lookup, self.enabled)

    @app_commands.command(name="sb-lookup-settings", description="Inspect or change Switchblade lookup visibility")
    @app_commands.default_permissions()
    @app_commands.guild_only()
    async def configure(self, interaction: discord.Interaction, revision: int | None = None,
                        enabled: bool | None = None, visibility: Visibility | None = None):
        if ((interaction.user.id, interaction.guild_id) != (OWNER, GUILD)
                or self.configure.name not in self.published):
            await interaction.response.send_message("Lookup settings unavailable.", ephemeral=True)
            return
        current = self.preferences()
        if current is None:
            await interaction.response.send_message("Lookup settings unavailable.", ephemeral=True)
            return
        if enabled is None and visibility is None:
            await interaction.response.send_message(
                f"Revision {current['revision']} · enabled {current['enabled']} · {current['visibility']}.",
                ephemeral=True,
            )
            return
        if revision != current["revision"]:
            await interaction.response.send_message("Read the current revision before changing settings.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            await self.bot.settings.update_public_lookup(
                GUILD, revision,
                current["enabled"] if enabled is None else enabled,
                current["visibility"] if visibility is None else visibility,
            )
            await self.publish(self.lookup, self.enabled)
        except SettingsError:
            await interaction.followup.send("Lookup settings change was not confirmed.", ephemeral=True)
            return
        current = self.preferences()
        if current is None:
            await interaction.followup.send("Read back the saved settings before continuing.", ephemeral=True)
            return
        status = "Disabled."
        if current["enabled"]:
            status = "Enabled." if self.lookup.name in self.published else "Enabled in settings. Guild registration is held."
        await interaction.followup.send(
            f"Revision {current['revision']} · {current['visibility']}. {status}", ephemeral=True,
        )

    @app_commands.command(name="sb-lookup", description="Look up attributed public Hytale information")
    @app_commands.guild_only()
    async def lookup(self, interaction: discord.Interaction, query: str, directory: bool = False,
                     view: Visual | None = None, page: int = 1, tag: str | None = None):
        row = self.preferences()
        member = interaction.user
        if (self.lookup.name not in self.published or row is None or not row["enabled"]
                or interaction.guild_id != GUILD or not isinstance(member, discord.Member)
                or member.guild.id != GUILD or member.bot
                or not interaction.permissions.view_channel or not interaction.permissions.use_application_commands
                or (directory and view is not None)):
            await interaction.response.send_message("Lookup unavailable.", ephemeral=True)
            return
        private = row["visibility"] == "private"
        await interaction.response.defer(ephemeral=private)
        results = []
        if self.preferences() == row:
            try:
                results = await self.public.lookup(query, directory=directory, visual=view is not None,
                                                   view=view, page=page, tag=tag)
            except (OSError, TypeError, ValueError):
                pass
        if self.preferences() != row:
            # A public defer fixes the original response's visibility. Discard it
            # rather than attempting to attach results under a changed policy.
            try:
                await interaction.delete_original_response()
            except discord.HTTPException:
                pass
            return
        await interaction.followup.send(
            embed=lookup_embed(results, directory=directory, visual=view is not None),
            ephemeral=private, allowed_mentions=discord.AllowedMentions.none(),
        )


async def setup(bot):
    if (os.getenv("AURA_SWITCHBLADE_COMMUNITY") != "enabled"
            or os.getenv("AURA_SWITCHBLADE_COMMUNITY_GUILD_ID") != str(GUILD)):
        return
    providers = os.getenv("AURA_SWITCHBLADE_COMMUNITY_PROVIDERS", "").split(",")
    if len(providers) != len(set(providers)) or not set(providers) <= HOSTS.keys():
        return
    public = bind_public_lookup(bot, providers)
    cog = CommunityLookup(bot, public)
    for command in (cog.lookup, cog.configure):
        app_commands.guilds(GUILD)(command)
    await bot.add_cog(cog)
