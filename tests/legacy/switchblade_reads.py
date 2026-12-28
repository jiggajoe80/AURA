"""Owner-scoped commands. Reuse the live adapters, budgets and preference store."""
import asyncio
import logging
import re
import time
from datetime import datetime
from typing import Literal
from uuid import UUID

import discord
from discord import app_commands
from discord.ext import commands

from cogs.switchblade_qualification import publish_guild_command
from switchblade import GUILD
from switchblade_public import documented_route, IMAGE_CAP, DATA_CAP

log = logging.getLogger("Aura.reads")
GREEN = 0x24865B
View = Literal["head", "body", "viewer", "cape", "cosmetic"]


def stamp(iso):
    return discord.utils.format_dt(datetime.fromisoformat(iso), style="T")


def card(title, body):
    return discord.Embed(title=title, description=body, colour=GREEN)


def guide():
    e = card("Switchblade • Test guide", "Run one command at a time. Replies follow your saved visibility.")
    for title, text in [
        ("Start here", "/sb-check player:<name> search:<keyword> checks all three public providers and the live game."),
        ("PlayerDB", "/sb-player query:<name> gives a UUID. Paste the UUID into the same command to reverse it."),
        ("Hyvatar", "/sb-avatar player:<name> view:<choice> • head, body, viewer, cape or fixed cosmetic. Wait 5 seconds between requests."),
        ("HytaleONE", "/sb-servers search:<keyword> • optional page and tag. Wait 10 seconds between requests."),
        ("The Left Lair", "/sb-status combines AURA, RX2 and Hytale. Use /sb-community before and after joining for a fresh count."),
        ("Audience", "/sb-visibility checks the current mode. Choose private or public to change it. Only you can run these commands.")]:
        e.add_field(name=title, value=text, inline=False)
    return e


def identity(query):
    value = query.strip()
    if re.fullmatch(r"[A-Za-z0-9_]{3,16}", value):
        return value
    if re.fullmatch(r"[a-fA-F0-9-]{32,36}", value):
        return str(UUID(value))
    raise ValueError("Use a player name or UUID")


async def provider(public, name, query, **options):
    try:
        rows = await public.lookup(query, **options)
        return next((r for r in rows if r["source"] == name and r.get("fields")), None)
    except (ValueError, OSError, TypeError, KeyError):
        return None


def unavailable(name):
    return card(name, "No verified result. Check the spelling or try later. A missing result does not prove absence.")


async def player(public, query):
    row = await provider(public, "PlayerDB", identity(query), visual=False)
    if not row:
        return unavailable("PlayerDB")
    fields = row["fields"]
    e = card("Hytale player", "**" + discord.utils.escape_markdown(fields["username"]) + "**")
    e.add_field(name="UUID", value=chr(96) + fields["uuid"] + chr(96), inline=False)
    e.add_field(name="PlayerDB", value="Observed " + stamp(row["observed_at"]) + " • Public identity only")
    return e


async def avatar(public, player, view):
    if view != "cosmetic" and not re.fullmatch(r"[A-Za-z0-9_]{3,16}", player):
        raise ValueError("Invalid name")
    row = await provider(public, "Hyvatar", "Example" if view == "cosmetic" else player, visual=True, view=view)
    if not row:
        return unavailable("Hyvatar • " + view)
    url = row["fields"].get("viewer" if view == "viewer" else "preview")
    if not url or not documented_route(url, DATA_CAP if view == "viewer" else IMAGE_CAP):
        return unavailable("Hyvatar")
    note = ("Fixed Forest Guardian example. This is not a player inventory." if view == "cosmetic"
            else "Hyvatar may show a generic preview. Player appearance is unverified.")
    e = card("Hyvatar • " + view.title(), note)
    if view == "viewer":
        e.add_field(name="Interactive model", value=f"[Open the Hyvatar viewer]({url})")
    else:
        e.set_image(url=url)
        e.url = url
    return e


async def servers(public, search, page, tag):
    query = search.strip()
    if not re.fullmatch(r"[\w .-]{1,100}", query) or (tag and not re.fullmatch(r"[a-z0-9-]{1,32}", tag)):
        raise ValueError("Invalid filter")
    row = await provider(public, "HytaleONE", query, directory=True, page=page, tag=tag)
    if not row:
        return unavailable("HytaleONE")
    fields = row["fields"]
    listings = fields.get("servers", [])
    text = "\n".join("• " + discord.utils.escape_markdown(discord.utils.escape_mentions(x)) for x in listings)
    e = card("HytaleONE • Directory", text or "No matching listings on this page.")
    e.add_field(name="Page", value=fields.get("page", f"{page} requested • pagination unconfirmed"))
    e.add_field(name="Directory check", value=stamp(row["observed_at"]))
    e.set_footer(text="Provider counts only. Use /sb-community for the live TLL count.")
    return e


async def diagnostics(bot):
    from cogs.hytale import Operation, VERSION, render_dashboard
    htll = bot.get_cog("Hytale")
    if htll is None:
        return unavailable("RX2")
    bridge, runtime = await asyncio.gather(htll._safe_query(Operation.STATUS), htll._safe_query(Operation.SNAPSHOT)
        if htll._config.snapshot_target is not None else asyncio.sleep(0))
    elapsed = max(0, time.monotonic() - bot.htll_started_monotonic)
    dashboard = render_dashboard(bridge, elapsed, runtime.snapshot if runtime else None,
                                 version=VERSION, runtime=runtime)[0]
    e = card("The Left Lair • Live status", "AURA and receiver diagnostics")
    for field in dashboard.fields[:2]:
        e.add_field(name=field.name, value=field.value, inline=False)
    return e


async def census(bot):
    from cogs.switchblade_census import read_census
    return card("Hytale • All worlds", await read_census(bot.switchblade_runtime,bot))


class OwnerReads(commands.Cog):
    def __init__(self, bot, gate, lookup):
        self.bot, self.gate, self.public = bot, gate, lookup.public
        self.verified = set()
        self.attempted = False

    @commands.Cog.listener("on_ready")
    async def register(self):
        if self.attempted:
            return
        self.attempted = True
        for cmd in self.get_app_commands():
            try:
                if await publish_guild_command(self.bot, cmd, self.gate.allowed):
                    self.verified.add(cmd.name)
                log.info("%s verified=%s", cmd.name, cmd.name in self.verified)
            except (discord.HTTPException, KeyError, TypeError, ValueError, TimeoutError):
                log.warning("%s publication held", cmd.name)

    async def run(self, interaction, name, *jobs):
        gate = self.gate
        if name not in self.verified or not gate.authorized(interaction) or gate.lock.locked():
            await interaction.response.send_message("Unavailable here or busy.", ephemeral=True)
            return
        async with gate.lock:
            row = gate.preference()
            if not row:
                await interaction.response.send_message("Visibility unavailable. Result withheld.", ephemeral=True)
                return
            private = row["visibility"] == "private"
            await interaction.response.defer(ephemeral=private)
            async def safely(label, call):
                try:
                    async with asyncio.timeout(13):
                        return await call()
                except Exception as exc:
                    log.warning("%s unavailable (%s)", label, type(exc).__name__)
                    return unavailable(label)
            embeds = await asyncio.gather(*(safely(label, job) for label, job in jobs))
            if gate.preference() != row or not gate.authorized(interaction):
                embeds = [card("Result withheld", "Settings changed. Run the command again.")]
            await interaction.followup.send(embeds=embeds, ephemeral=private, allowed_mentions=discord.AllowedMentions.none())

    @app_commands.command(name="sb-guide", description="See the Switchblade test commands and examples")
    @app_commands.default_permissions()
    @app_commands.guild_only()
    async def help_menu(self, interaction: discord.Interaction):
        await self.run(interaction, "sb-guide", ("Guide", lambda: asyncio.sleep(0, result=guide())))

    @app_commands.command(name="sb-player", description="Find a public Hytale profile by player name or UUID")
    @app_commands.default_permissions()
    @app_commands.guild_only()
    async def profile(self, interaction: discord.Interaction, query: str):
        await self.run(interaction, "sb-player", ("PlayerDB", lambda: player(self.public, query)))

    @app_commands.command(name="sb-avatar", description="Preview a head, body, 3D viewer, cape or fixed cosmetic example")
    @app_commands.default_permissions()
    @app_commands.guild_only()
    async def appearance(self, interaction: discord.Interaction, player: str, view: View = "head"):
        await self.run(interaction, "sb-avatar", ("Hyvatar", lambda: avatar(self.public, player, view)))

    @app_commands.command(name="sb-servers", description="Search the public Hytale server directory and see listed player counts")
    @app_commands.default_permissions()
    @app_commands.guild_only()
    async def directory(self, interaction: discord.Interaction, search: str, page: app_commands.Range[int, 1, 10000] = 1,
                        tag: str | None = None):
        await self.run(interaction, "sb-servers", ("HytaleONE", lambda: servers(self.public, search, page, tag)))

    @app_commands.command(name="sb-status", description="Check AURA, HTLL and the current installed Hytale population")
    @app_commands.default_permissions()
    @app_commands.guild_only()
    async def status(self, interaction: discord.Interaction):
        await self.run(interaction, "sb-status", ("RX2", lambda: diagnostics(self.bot)), ("Census", lambda: census(self.bot)))

    @app_commands.command(name="sb-check", description="Test three public providers and the live TLL player count together")
    @app_commands.default_permissions()
    @app_commands.guild_only()
    async def combined(self, interaction: discord.Interaction, player: str, search: str = "survival"):
        await self.run(interaction, "sb-check", ("PlayerDB", lambda: self.profile_card(player)),
                       ("Hyvatar", lambda: avatar(self.public, player, "head")),
                       ("HytaleONE", lambda: servers(self.public, search, 1, None)),
                       ("Census", lambda: census(self.bot)))

    async def profile_card(self, name):
        return await player(self.public, name)


async def setup(bot):
    gate = bot.get_cog("PrivateCensus")
    lookup = bot.get_cog("PrivateQualification")
    if gate and lookup and gate.channel == lookup.channel_id:
        cog = OwnerReads(bot, gate, lookup)
        for command in cog.get_app_commands():
            app_commands.guilds(GUILD)(command)
        await bot.add_cog(cog)
