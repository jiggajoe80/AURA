"""Separately bound, dormant-by-default private Release A qualification cog."""
import discord
from discord import app_commands
from discord.ext import commands

from cogs.switchblade_candidate import lookup_embed
from switchblade import GUILD, OWNER


class PrivateQualification(commands.Cog):
    def __init__(self, public, channel_id):
        if type(channel_id) is not int or channel_id<=0:
            raise ValueError("Exact verified private channel binding required")
        self.public,self.channel_id=public,channel_id

    @app_commands.command(name="sb-qualify",description="Private owner-only Switchblade Release A check")
    @app_commands.default_permissions()
    async def qualify(self, interaction: discord.Interaction, query: str, directory: bool=False,
                      view: str | None=None, page: int=1, tag: str | None=None):
        if ((interaction.user.id,interaction.guild_id,interaction.channel_id)!=(OWNER,GUILD,self.channel_id)
                or (directory and view is not None)):
            await interaction.response.send_message("Qualification unavailable here.",ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            rows=await self.public.lookup(query,directory=directory,visual=view is not None,view=view,page=page,tag=tag)
        except (OSError,ValueError,TypeError):
            rows=[]
        await interaction.followup.send(embed=lookup_embed(rows,directory=directory,visual=view is not None),
                                        ephemeral=True,allowed_mentions=discord.AllowedMentions.none())


async def setup(bot):
    # Only an explicitly verified host binding can supply this pair.
    public,channel_id=bot.switchblade_private_qualification
    cog=PrivateQualification(public,channel_id)
    app_commands.guilds(GUILD)(cog.qualify)
    await bot.add_cog(cog)
