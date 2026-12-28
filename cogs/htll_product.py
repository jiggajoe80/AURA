"""HTLL community commands and scoped guild registration."""
import asyncio
import base64
import io
import json
import logging
import os
import re
import struct
import time
from datetime import datetime, timezone
from typing import Literal
from uuid import UUID

import discord
from discord import app_commands as ac
from discord.ext import commands

from cogs.htll_chat import signature
from cogs.hytale import VERSION, TLL_GUILD_ID, OWNER_ID
from htll_b1 import wire_instant
from htll_dashboard import render_dashboard, render_ping, _players
from htll_publication import COMMANDS
from hytale_bridge import Operation
from switchblade_public import APPEARANCE, IMAGE_CAP, bind_public_lookup, public_get

log = logging.getLogger("Aura.HTLL")
SYSTEM = "System & Community"
PLAYERS = "Player Information"
PREFS = "Preferences"
FEATURES = {
    "ping": (SYSTEM, COMMANDS["htll-ping"]),
    "status": (SYSTEM, COMMANDS["htll-status"]),
    "community": (SYSTEM, "See connected players, world activity and spectators"),
    "profile": (PLAYERS, "Find a Hytale account by name or UUID and see its headshot"),
    "skin": (PLAYERS, "View a player's full outfit from a selected angle"),
    "servers": (PLAYERS, "Search public Hytale servers by keyword, page or tag"),
    "guide": (PREFS, "Explore the HTLL commands available to you"),
}
RETIRED = {"sb-" + key for key in (
    "status", "community", "qualify", "player", "avatar", "servers", "guide",
    "visibility", "check", "lookup", "lookup-settings")}
DEFAULT = {"enabled": True, "private": False, "members": False}
ANGLES = {"front": 0, "right": 90, "back": 180, "left": -90}
NO_MENTIONS = discord.AllowedMentions.none()


def require(condition):
    if not condition:
        raise ValueError("HTLL verification failed")


def card(title, text=""):
    embed = discord.Embed(title=title, description=text, colour=0x276749)
    return embed.set_footer(text="A.U.R.A. × HTLL")


def safe(text):
    return discord.utils.escape_markdown(discord.utils.escape_mentions(text))


class Stale(ValueError):
    pass


class Preferences:
    """Separate file keeps the adopted guild settings schema readable on rollback."""
    def __init__(self, settings, guild):
        self.settings = settings
        self.guild = str(guild)
        self.rows = {}
        self.lock = asyncio.Lock()
        self.persisted = False

    def get(self, name):
        return self.rows.get(name, DEFAULT).copy()

    async def read(self):
        status, _, body = await self.settings.request("GET", feature_file=True)
        if status == 404 and not self.persisted:
            require(self.settings.available())
            old = self.settings.public_lookup(int(self.guild))
            rows = {key: dict(DEFAULT, private=old["visibility"] == "private")
                    for key in FEATURES if key not in ("ping", "status", "guide")}
            return rows, None
        require(status == 200)
        entry = json.loads(body)
        doc = json.loads(base64.b64decode(entry["content"]))
        require(doc["version"] == 1 and doc["guild"] == self.guild)
        rows = doc["features"]
        require(isinstance(rows, dict) and re.fullmatch("[a-f0-9]{40}", entry["sha"]))
        for row in rows.values():
            require(set(row) == set(DEFAULT) and all(type(x) is bool for x in row.values()))
        self.persisted = True
        return rows, entry["sha"]

    async def update(self, name=None, mode=None, access=None):
        async with self.lock:
            rows, sha = await self.read()
            if name is None:
                self.rows = rows
                return
            require(name in FEATURES)
            row = rows.setdefault(name, DEFAULT.copy())
            if mode in ("public", "private"):
                row["private"] = mode == "private"
            if access:
                row["enabled"] = access != "off"
                if row["enabled"]:
                    row["members"] = access == "members"
            doc = dict(version=1, guild=self.guild, features=rows)
            payload = dict(branch="main", message="Update HTLL feature preferences",
                           content=base64.b64encode(json.dumps(doc, indent=2).encode()).decode())
            if sha:
                payload["sha"] = sha
            try:
                status, _, _ = await self.settings.request("PUT", payload=payload, feature_file=True)
                require(status in (200,201))
            finally:
                observed, confirmed = await self.read()
                require(confirmed and observed == rows)
                self.rows = observed


async def appearance(name, head=False, angle="front"):
    require(re.fullmatch("[A-Za-z0-9_]{3,16}", name))
    target = "headshot" if head else "fullbody"
    url = f"https://{APPEARANCE}/{target}/{name}?size={256 if head else 512}"
    if ANGLES[angle]:
        url += f"&rotation={ANGLES[angle]}"
    reply = await public_get(url, IMAGE_CAP)
    require(reply.status == 200 and reply.headers.get("content-type","").split(";")[0] == "image/png")
    data = reply.body
    require(data.startswith(b"\x89PNG\r\n\x1a\n") and data[12:16] == b"IHDR" and data[-8:-4] == b"IEND")
    require(all(32 <= size <= 2048 for size in struct.unpack(">II", data[16:24])))
    return discord.File(io.BytesIO(data), filename="htll.png")


def summarize(view):
    count, capacity = view["count"], view["capacity"]
    require(type(count) is int and count >= 0)
    require(capacity is None or type(capacity) is int and capacity > 0)
    age = time.time() - wire_instant(view["at"]).timestamp()
    if age > 15:
        raise Stale()
    require(age >= -1)
    worlds = view["worlds"]
    groups = {}
    if isinstance(worlds, dict):
        total = 0
        for item in worlds.values():
            role, n, spectators = item["role"], item["count"], item["spectators"]
            if role not in ("survival","minigame","arena") or not (type(n) is type(spectators) is int and 0 <= spectators <= n):
                return None
            total += n
            prior, watching = groups.get(role, (0, 0))
            groups[role] = prior + n, watching + spectators
        if total <= count:
            return groups
    return None


def activity(embed, view, dashboard=False):
    groups = summarize(view)
    at = int(wire_instant(view["at"]).timestamp())
    population = _players(view["count"], view["capacity"])
    if dashboard:
        embed.set_field_at(2, name="Community Activity", value="**Players online**\n" + population, inline=False)
        while len(embed.fields) > 3:
            embed.remove_field(3)
    else:
        embed.description = "**Players online**\n" + population
    for role, label in (("survival","⚔️ Survival"),("minigame","🎮 Mini-games"),("arena","🏟️ Arena")):
        text = "Breakdown unavailable"
        if groups and role in groups:
            n, watching = groups[role]
            text = f"{n-watching} playing · {watching} spectating"
        embed.add_field(name=label, value=text, inline=True)
    embed.add_field(name="All worlds", value=f"Observed <t:{at}:T> · <t:{at}:R>", inline=False)
    return embed


class Product(commands.Cog):
    def __init__(self, bot, guild, owner):
        self.bot, self.guild, self.owner = bot, guild, owner
        self.prefs = Preferences(bot.settings, guild)
        self.public = bind_public_lookup(bot, ["PlayerDB","HytaleONE"])
        self.ready = set()
        self.started = False
        self.busy = asyncio.Semaphore(4)
        self.registration = asyncio.Lock()
        self.changing = asyncio.Lock()
        self.available = False

    def permitted(self, key, user):
        row = self.prefs.get(key)
        return (self.available and key in self.ready and row["enabled"]
                and (user == self.owner or row["members"]))

    def guide_card(self, user):
        embed = card("HTLL Command Guide 🍀", "Explore The Left Lair through A.U.R.A.")
        for section in (SYSTEM, PLAYERS, PREFS):
            lines = [f"**/htll-{name}** · {description}" for name,(group,description) in FEATURES.items()
                     if section == group and self.permitted(name, user)]
            if section == PREFS and user == self.owner and "visibility" in self.ready:
                lines.append("**/htll-visibility** · Manage access and reply privacy")
            if lines:
                embed.add_field(name=section, value="\n".join(lines), inline=False)
        return embed

    async def reconcile(self, retire=False):
        async with self.registration:
            app, guild, http = self.bot.application_id, self.guild, self.bot.http
            global_names = {r["name"] for r in await http.get_global_commands(app)}
            async def inventory():
                rows = await http.get_guild_commands(app, guild)
                require(all(r["application_id"] == str(app) and r.get("guild_id",str(guild)) == str(guild) for r in rows))
                return {r["name"]:r for r in rows if r["type"] == 1}
            current = await inventory()
            expected = {}
            for key in [*FEATURES, "visibility"]:
                name = "htll-" + key
                require(name not in global_names)
                command = self.bot.tree.get_command(name, guild=discord.Object(id=guild))
                definition = command.to_dict(self.bot.tree)
                payload = {k:definition[k] for k in ("name","description","type","options","nsfw")}
                row = self.prefs.get(key)
                payload["default_member_permissions"] = None if row["members"] and row["enabled"] else "0"
                existing = current.get(name)
                if existing and signature(existing) != signature(payload):
                    require(existing["description"] == payload["description"])
                if not existing or signature(existing) != signature(payload):
                    written = await http.upsert_guild_command(app, guild, payload=payload)
                    require(not existing or written["id"] == existing["id"])
                expected[name] = payload
            observed = await inventory()
            require(all(signature(observed[n]) == signature(p) for n,p in expected.items()))
            self.ready = {*FEATURES,"visibility"}
            if retire:
                for name in sorted(RETIRED & observed.keys()):
                    await http.delete_guild_command(app, guild, int(observed[name]["id"]))
                final = await inventory()
                require(not (RETIRED & final.keys()))
                require(all(signature(final[n]) == signature(p) for n,p in expected.items()))
                require(all(final[n]["id"] == r["id"] for n,r in current.items() if n not in RETIRED))
            log.info("HTLL guild verified %s retired=%s", sorted(expected), sorted(RETIRED & current.keys()))

    @commands.Cog.listener()
    async def on_ready(self):
        if self.started:
            return
        self.started = True
        try:
            await self.prefs.update()
            await self.reconcile(retire=True)
            self.available = True
        except Exception:
            log.exception("HTLL product initialization held")
            return
        try:
            view = await self.native()
            if view:
                log.info("HTLL live telemetry verified count=%d capacity=%s groups=%s listener=%s tps=%s readiness=%s",
                         view["count"], view["capacity"], sorted(summarize(view) or {}), view["listener"],
                         view["tps"], view["readiness"])
            else:
                log.warning("HTLL telemetry unavailable")
        except Exception as exc:
            log.warning("HTLL telemetry held (%s)",type(exc).__name__)

    async def native(self):
        try:
            link = self.bot.get_cog("Chat").link
            view = await link.request("b2.runtime", {})
            require(view["generation"] and view["generation"] == (await link.state())["game_generation"])
            summarize(view)
            return view
        except Stale:
            raise
        except Exception:
            return None

    async def status_card(self):
        cog = self.bot.get_cog("Hytale")
        bridge, runtime, view = await asyncio.gather(cog._safe_query(Operation.STATUS),
            cog._safe_query(Operation.SNAPSHOT) if cog._config.snapshot_target else asyncio.sleep(0), self.native(), return_exceptions=True)
        if isinstance(bridge, Exception): bridge = None
        if isinstance(runtime, Exception): runtime = None
        stale = isinstance(view, Stale)
        if isinstance(view, Exception): view = None
        fields = dict(runtime.snapshot.fields) if runtime and runtime.snapshot else {}
        if view and fields.get("process") not in ("stopped","starting"):
            from htll_snapshot import Snapshot
            fields.update(players_online=view["count"], capacity=view["capacity"])
            fields["listener"] = "Bound" if view["listener"] else "Unavailable"
            if view["tps"] is not None:
                fields["performance"] = f"{view['tps']:.1f} ticks/s"
            fields["readiness"] = {"greenlight":"greenlight","yellow light":"yellow","red light":"red"}.get(view["readiness"])
            snapshot = Snapshot(fields)
        else:
            view = None
            snapshot = runtime.snapshot if runtime else None
        embed = render_dashboard(bridge, time.monotonic()-self.bot.htll_started_monotonic,
                                 snapshot, version=VERSION, runtime=runtime)[0]
        if stale:
            embed.add_field(name="Community observation",value="Stale · waiting for a fresh reading")
        return activity(embed, view, True) if view else embed

    async def present(self, key, user, query="", angle="front", page=1, tag=None):
        if key == "guide":
            return {"embed": self.guide_card(user)}
        if key == "ping":
            result = await self.bot.get_cog("Hytale")._safe_query(Operation.PING)
            return {"embed": render_ping(result, version=VERSION)}
        if key == "status":
            return {"embed": await self.status_card()}
        if key == "community":
            view = await self.native()
            embed = card("HTLL Community 🍀", "Live population unavailable. Try again shortly.")
            if view:
                activity(embed, view)
            return {"embed": embed}
        query = query.strip()
        if key == "servers":
            row, = await self.public.lookup(query, directory=True, page=page, tag=tag)
            fields = row["fields"]
            items = fields["servers"]
            stamp = int(datetime.fromisoformat(row["observed_at"]).timestamp())
            embed = card("HTLL Server Search 🍀", f"HytaleONE · Page {fields.get('page',page)} · Checked <t:{stamp}:R>")
            for item in items:
                title, _, info = item.partition(" · ")
                embed.add_field(name=safe(title), value="Players · " + safe(info), inline=False)
            if not items:
                embed.description += "\nNo matches. Try a broader search."
            return {"embed": embed}
        row, = await self.public.lookup(query, visual=False)
        name = row["fields"]["username"]
        identifier = str(UUID(row["fields"]["uuid"]))
        require(query.casefold() in (name.casefold(), identifier))
        stamp = int(datetime.fromisoformat(row["observed_at"]).timestamp())
        profile = key == "profile"
        embed = card("HTLL Player Profile 🍀" if profile else "HTLL Player Skin 🍀",
                     f"**{safe(name)}**\nPlayerDB · Checked <t:{stamp}:R>")
        if profile:
            embed.add_field(name="Hytale UUID", value=f"`{identifier}`", inline=False)
        try:
            image = await appearance(name, head=profile, angle=angle)
        except Exception:
            embed.add_field(name="Appearance unavailable", value="Try again later.", inline=False)
            return {"embed": embed}
        if profile:
            embed.set_thumbnail(url="attachment://htll.png")
        else:
            embed.set_image(url="attachment://htll.png")
        embed.description += "\n" + ("Headshot" if profile else angle.title()+" view") + " · hytl.skin (may be cached)"
        return {"embed": embed, "file": image}

    async def run(self, interaction, key, **kwargs):
        user = interaction.user.id
        if (interaction.guild_id != self.guild or interaction.user.bot or not self.permitted(key,user)):
            return await interaction.response.send_message("This feature is unavailable to you.", ephemeral=True)
        private = self.prefs.get(key)["private"]
        await interaction.response.defer(ephemeral=private)
        try:
            async with asyncio.timeout(16):
                async with self.busy:
                    result = await self.present(key, user, **kwargs)
        except Stale:
            result = {"content":"The last observation is stale. Try again shortly."}
        except Exception as exc:
            log.warning("HTLL %s unavailable (%s)", key, type(exc).__name__)
            result = {"content":"Information unavailable. Check the input or try again in 10 seconds."}
        if not self.permitted(key,user) or self.prefs.get(key)["private"] != private:
            result = {"content":"Preferences changed. Please try again."}
        await interaction.followup.send(**result, ephemeral=private, allowed_mentions=NO_MENTIONS)

    @ac.command(name="htll-community", description=FEATURES["community"][1])
    @ac.default_permissions()
    @ac.guild_only()
    async def community(self, interaction: discord.Interaction):
        await self.run(interaction,"community")

    @ac.command(name="htll-profile", description=FEATURES["profile"][1])
    @ac.default_permissions()
    @ac.guild_only()
    @ac.describe(player="Hytale username or UUID")
    async def profile(self, interaction: discord.Interaction, player:str):
        await self.run(interaction,"profile",query=player)

    @ac.command(name="htll-skin", description=FEATURES["skin"][1])
    @ac.default_permissions()
    @ac.guild_only()
    @ac.describe(player="Hytale username or UUID", angle="Select a view, including the back for equipped capes")
    async def skin(self, interaction: discord.Interaction, player:str,
                   angle:Literal["front","right","back","left"]="front"):
        await self.run(interaction,"skin",query=player,angle=angle)

    @ac.command(name="htll-servers", description=FEATURES["servers"][1])
    @ac.default_permissions()
    @ac.guild_only()
    @ac.describe(search="Keyword or server name", tag="Optional lowercase directory tag")
    async def servers(self, interaction: discord.Interaction, search:str, page:ac.Range[int,1,10000]=1, tag:str=None):
        await self.run(interaction,"servers",query=search,page=page,tag=tag)

    @ac.command(name="htll-guide", description=FEATURES["guide"][1])
    @ac.default_permissions()
    @ac.guild_only()
    async def guide(self, interaction: discord.Interaction):
        await self.run(interaction,"guide")

    @ac.command(name="htll-visibility",description="View all preferences or set access and reply privacy for one feature")
    @ac.default_permissions()
    @ac.guild_only()
    @ac.describe(feature="Choose a command",mode="Who can see the reply",access="Who can use this command")
    async def visibility(self, interaction: discord.Interaction, feature:str=None,
                         mode:Literal["public","private"]=None, access:Literal["off","owner","members"]=None):
        if interaction.guild_id != self.guild or interaction.user.id != self.owner or interaction.user.bot:
            return await interaction.response.send_message("Owner only.",ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        if (feature and feature not in FEATURES) or (not feature and (mode or access)):
            return await interaction.followup.send("Choose a feature from the list.",ephemeral=True)
        if mode or access:
            async with self.changing:
                self.available = False
                try:
                    await self.prefs.update(feature, mode, access)
                    await self.reconcile()
                    self.available = True
                except Exception as exc:
                    log.warning("HTLL preference verification held (%s)", type(exc).__name__)
                    return await interaction.followup.send("Could not verify the change. Features paused pending verification. Reapply to reconcile.",ephemeral=True)
        if not self.available:
            return await interaction.followup.send("Preferences unverified. Features paused.",ephemeral=True)
        embed = card("HTLL Preferences 🍀","Access controls use. Public replies follow your channel permissions.")
        for name in FEATURES:
            row = self.prefs.get(name)
            audience = ("Members" if row["members"] else "Owner") if row["enabled"] else "Off"
            embed.add_field(name="/htll-"+name,value=audience+" · "+("Private" if row["private"] else "Public"))
        await interaction.followup.send(embed=embed,ephemeral=True)

    @visibility.autocomplete("feature")
    async def choices(self, interaction: discord.Interaction, current: str):
        if interaction.guild_id != self.guild or interaction.user.id != self.owner:
            return []
        return [ac.Choice(name="/htll-"+k,value=k) for k in FEATURES if current.lower() in "/htll-"+k][:25]


async def setup(bot):
    cfg = json.loads(os.environ["HTLL_B1"])
    guild, owner = int(cfg["guild"]), int(cfg["owner"])
    require((guild,owner) == (TLL_GUILD_ID,OWNER_ID))
    cog = Product(bot,guild,owner)
    await bot.add_cog(cog,guild=discord.Object(id=guild))
    bot.htll_product = cog

