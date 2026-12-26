"""Guild-local isolated owner handlers. This cog never publishes commands."""
import discord
from discord import app_commands
from discord.ext import commands

from cogs.switchblade_candidate import display, format_operation, show_age
from cogs.switchblade_qualification import verified_private_channel
from switchblade import GUILD, OWNER
from switchblade_host import strict_json


class SwitchbladeIsolated(commands.Cog):
    def __init__(self, bot, application):
        self.bot = bot
        self.application = application
        self.channel_id = application.config.private_channel

    def permitted(self, interaction):
        return ((interaction.user.id, interaction.guild_id, interaction.channel_id) == (OWNER, GUILD, self.channel_id)
                and verified_private_channel(self.bot, self.channel_id))

    async def send_private(self, interaction, body):
        if self.permitted(interaction):
            await interaction.followup.send(body[:1900], ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
        else:
            await interaction.followup.send("Isolated qualification unavailable.", ephemeral=True)

    @app_commands.command(name="sb-community", description="Inspect isolated Switchblade population")
    @app_commands.default_permissions()
    @app_commands.guild_only()
    async def population(self, interaction: discord.Interaction):
        if not self.permitted(interaction):
            await interaction.response.send_message("Isolated qualification unavailable.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            values = await self.application.population(actor=interaction.user.id, guild=interaction.guild_id)
            lines = [f"Players: {show_age(values['population'], values['population_age'])} / {display(values['capacity'])}"]
            if "evidence" in values:
                evidence = values["evidence"]
                lines.append(f"Source: {evidence['source']} · {evidence['scope']} · {evidence['observed_at']}")
            if values["occupancy"] is not None:
                lines.append(f"Occupancy: {show_age(format(values['occupancy'], '.0%'), values['population_age'])}")
            lines.extend(f"{display(name)}: {show_age(count, values['roster_age'])}" for name, count in values["worlds"])
            body = "\n".join(lines)
        except (OSError, ValueError, KeyError):
            body = "Isolated population unavailable."
        await self.send_private(interaction, body)

    @app_commands.command(name="sb-operation", description="Inspect or submit an isolated Switchblade operation")
    @app_commands.default_permissions()
    @app_commands.guild_only()
    async def operation(self, interaction: discord.Interaction, operation: str, inputs_json: str, confirm: bool = False):
        if not self.permitted(interaction):
            await interaction.response.send_message("Isolated qualification unavailable.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            body = inputs_json.encode("utf-8")
            if len(body) > 8192 or not self.permitted(interaction):
                raise ValueError("Isolated request unavailable")
            reply = await self.application.operation(
                key=str(interaction.id), actor=interaction.user.id, guild=interaction.guild_id,
                interaction=interaction.id, name=operation, inputs=strict_json(body), confirm=confirm,
            )
            result = format_operation(operation, reply)
        except (OSError, ValueError, KeyError):
            result = "Isolated request held. Check scope, target and current qualification."
        await self.send_private(interaction, result)

    @commands.Cog.listener()
    async def on_message(self, message):
        if (not message.guild or message.guild.id != GUILD
                or self.application.discord_route(str(message.channel.id)) != message.channel):
            return
        try:
            await self.application.chat(guild=message.guild.id, channel=message.channel.id, message=message.id,
                                        sender=message.author.id, display=message.author.display_name,
                                        text=message.content, bot=message.author.bot, webhook=bool(message.webhook_id),
                                        command=message.content.lstrip().startswith(("!", "/")))
        except (OSError, ValueError):
            return


async def setup(bot):
    application = bot.switchblade_application
    cog = SwitchbladeIsolated(bot, application)
    for command in cog.get_app_commands():
        app_commands.guilds(GUILD)(command)
    await bot.add_cog(cog)
