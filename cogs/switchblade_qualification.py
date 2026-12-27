"""Explicit host binding for private, dormant-by-default Release A qualification."""
import asyncio
import logging
import os
import re

import discord
from discord import app_commands
from discord.ext import commands

from cogs.switchblade_candidate import lookup_embed
from switchblade import GUILD, OWNER
from switchblade_public import HOSTS, bind_public_lookup

logger = logging.getLogger(__name__)


def qualification_config(env):
    """Accept only an exact guild, valid channel snowflake and explicit provider set."""
    if (env.get("AURA_SWITCHBLADE_QUALIFICATION") != "private"
            or env.get("AURA_SWITCHBLADE_QUALIFICATION_GUILD_ID") != str(GUILD)):
        return None
    channel = env.get("AURA_SWITCHBLADE_QUALIFICATION_CHANNEL_ID", "")
    if not re.fullmatch(r"[1-9][0-9]{16,19}", channel) or int(channel) >= 2**64:
        return None
    providers = env.get("AURA_SWITCHBLADE_QUALIFICATION_PROVIDERS", "").split(",")
    if len(providers) != len(set(providers)) or not set(providers) <= HOSTS.keys():
        return None
    return int(channel), providers


def option_signature(options):
    return [
        (option.get("name"), option.get("description"), option.get("type"),
         option.get("required", False), bool(option.get("autocomplete")),
         [(choice["name"], choice["value"]) for choice in option.get("choices", [])],
         *(option.get(key) for key in ("min_value", "max_value", "min_length", "max_length")))
        for option in options
    ]


def matches_command(row, payload, application_id):
    return (
        row.get("application_id") == str(application_id)
        and row.get("guild_id", str(GUILD)) == str(GUILD)
        and row.get("type") == payload["type"]
        and row.get("name") == payload["name"]
        and row.get("description") == payload["description"]
        and row.get("default_member_permissions") == payload["default_member_permissions"]
        and not row.get("nsfw")
        and option_signature(row.get("options", [])) == option_signature(payload["options"])
        and isinstance(row.get("id"), str) and row["id"].isdigit()
    )


async def publish_guild_command(bot, command, allowed):
    application_id = bot.application_id
    guild = discord.Object(id=GUILD)
    if (not application_id or not allowed()
            or bot.tree.get_command(command.name, guild=guild) is not command
            or bot.tree.get_command(command.name) is not None):
        return False
    definition = command.to_dict(bot.tree)
    payload = {key: definition[key] for key in ("name", "description", "type", "options", "nsfw")}
    permissions = definition["default_member_permissions"]
    payload["default_member_permissions"] = None if permissions is None else str(permissions)
    http = bot.http
    async with asyncio.timeout(15):
        if any(row["name"] == command.name for row in await http.get_global_commands(application_id)):
            raise ValueError("Global command collision")
        before = await http.get_guild_commands(application_id, GUILD)
        existing = [row for row in before if row["name"] == command.name]
        if existing:
            if len(existing) != 1 or not matches_command(existing[0], payload, application_id):
                raise ValueError("Guild command collision")
            return allowed()
        if not allowed():
            return False
        written = await http.upsert_guild_command(application_id, GUILD, payload=payload)
        after = await http.get_guild_commands(application_id, GUILD)
        exact = [row for row in after if row["name"] == command.name]
        if (len(exact) != 1 or exact[0].get("id") != written.get("id")
                or not matches_command(exact[0], payload, application_id)):
            raise ValueError("Guild command readback mismatch")
        return allowed()


def verified_private_channel(bot, channel_id):
    channel = bot.get_channel(channel_id)
    if (not isinstance(channel, discord.TextChannel) or channel.type != discord.ChannelType.text
            or channel.guild.id != GUILD):
        return False
    guild = channel.guild
    if (guild.me is None or not channel.permissions_for(guild.me).view_channel
            or channel.overwrites_for(guild.default_role).view_channel is not False):
        return False
    allowed_ids = {OWNER, guild.me.id}
    return not any(
        target.id not in allowed_ids and permissions.view_channel is True
        for target, permissions in channel.overwrites.items()
    )


class PrivateQualification(commands.Cog):
    def __init__(self, bot, public, channel_id):
        self.bot = bot
        self.public = public
        self.channel_id = channel_id
        self.published = False
        self.publication_attempted = False

    def integrated(self):
        cog = self.bot.get_cog("PrivateCensus")
        return cog if cog is not None and cog.channel == self.channel_id else None

    def private_channel(self):
        return self.integrated() is not None or verified_private_channel(self.bot, self.channel_id)

    @commands.Cog.listener("on_ready")
    async def publish_command(self):
        if self.publication_attempted:
            return
        self.publication_attempted = True
        try:
            self.published = await publish_guild_command(self.bot, self.qualify, self.private_channel)
            logger.info("sb-qualify verified=%s", self.published)
        except (discord.HTTPException, KeyError, TypeError, ValueError, TimeoutError):
            logger.warning("Private Switchblade command held. Verify the guild registry before retrying.")

    @app_commands.command(name="sb-qualify",description="Owner only · Look up public Hytale information")
    @app_commands.default_permissions()
    @app_commands.guild_only()
    async def qualify(self, interaction: discord.Interaction, query: str, directory: bool=False,
                      view: str | None=None, page: int=1, tag: str | None=None):
        if ((interaction.user.id, interaction.guild_id, interaction.channel_id) != (OWNER, GUILD, self.channel_id)
                or not self.published or not self.private_channel() or (directory and view is not None)):
            await interaction.response.send_message("Qualification unavailable here.",ephemeral=True)
            return
        integrated = self.integrated()
        if integrated is not None:
            if integrated.lock.locked():
                await interaction.response.send_message("Switchblade is busy.", ephemeral=True)
                return
            async with integrated.lock:
                row = integrated.preference()
                if row is None:
                    await interaction.response.send_message("Visibility unavailable. Lookup withheld.", ephemeral=True)
                    return
                await self.lookup(interaction, query, directory, view, page, tag, row, integrated)
        else:
            await self.lookup(interaction, query, directory, view, page, tag, None, None)

    async def lookup(self, interaction, query, directory, view, page, tag, row, integrated):
        private = row is None or row["visibility"] == "private"
        await interaction.response.defer(ephemeral=private)
        try:
            rows=await self.public.lookup(query,directory=directory,visual=view is not None,view=view,page=page,tag=tag)
        except (OSError,ValueError,TypeError):
            rows=[]
        if not self.private_channel() or (integrated and integrated.preference() != row):
            rows=[]
        await interaction.followup.send(embed=lookup_embed(rows,directory=directory,visual=view is not None),
                                        ephemeral=private,allowed_mentions=discord.AllowedMentions.none())


async def setup(bot):
    binding = qualification_config(os.environ)
    if binding is None:
        logger.warning("Private Switchblade qualification configuration is incomplete or invalid.")
        return
    channel_id, providers = binding
    public = bind_public_lookup(bot, providers)
    cog = PrivateQualification(bot, public, channel_id)
    app_commands.guilds(GUILD)(cog.qualify)
    await bot.add_cog(cog)
