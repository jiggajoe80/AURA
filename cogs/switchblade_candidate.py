"""Optional local candidate. No publication or transport setup."""
import discord
import json
from discord import app_commands
from discord.ext import commands
from switchblade import GUILD, OWNER, SHAPES, PreferencesUnavailable, community, discord_chat
from uuid import NAMESPACE_URL, uuid5


class SwitchbladeCandidate(commands.Cog):
    def __init__(self, services):
        self.services = services

    @app_commands.command(name="sb-control", description="Change one Switchblade control at the observed revision")
    async def control(self, interaction: discord.Interaction, revision: int, control: str, value: str):
        if (interaction.user.id, interaction.guild_id) != (OWNER, GUILD):
            await interaction.response.send_message("Unavailable.", ephemeral=True)
            return
        try:
            if control == "visibility":
                change = {"visibility": value}
            elif control in ("chat_channels", "activity"):
                if value not in ("add", "remove"):
                    raise ValueError("Choose add or remove for this channel")
                change = {"route": (control, str(interaction.channel_id), value == "add")}
            else:
                if value not in ("on", "off"):
                    raise ValueError("Choose on or off")
                change = {"feature": control, "enabled": value == "on"}
            doc = self.services.preferences.change(OWNER, GUILD, revision, **change)
            result = f"Saved revision {doc['revision']}."
        except (ValueError, KeyError):
            result = "Control rejected. Check the current revision and value."
        await interaction.response.send_message(result, ephemeral=True)

    @app_commands.command(name="sb-operation", description="Submit a scoped owner operation or read its recorded disposition")
    async def operation(self, interaction: discord.Interaction, operation: str, inputs_json: str, confirm: bool = False):
        if (interaction.user.id, interaction.guild_id) != (OWNER, GUILD):
            await interaction.response.send_message("Unavailable.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        svc = self.services
        try:
            if len(inputs_json.encode()) > 8192 or operation not in {*SHAPES, "player.resolve"}:
                raise ValueError()
            def unique(pairs):
                if len(dict(pairs)) != len(pairs):
                    raise ValueError()
                return dict(pairs)
            inputs = json.loads(inputs_json, object_pairs_hook=unique)
            if not isinstance(inputs, dict):
                raise ValueError()
            key = str(uuid5(NAMESPACE_URL, f"discord:{GUILD}:{interaction.id}"))
            reply = await svc.operation(key=key, actor=OWNER, guild=GUILD, interaction=interaction.id,
                                        name=operation, inputs=inputs, prefs=svc.preferences.read(), confirm=confirm)
            result = format_operation(operation, reply)
        except (KeyError, TypeError, ValueError):
            result = "Request rejected. Check capability, target, precondition and generation."
        await interaction.followup.send(result, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @commands.Cog.listener()
    async def on_message(self, message):
        if not message.guild or message.guild.id != GUILD:
            return
        svc = self.services
        try:
            payload = discord_chat(svc.preferences.read(), guild=message.guild.id, channel=message.channel.id,
                                   message=message.id, sender=message.author.id, display=message.author.display_name,
                                   text=message.content, bot=message.author.bot, webhook=bool(message.webhook_id),
                                   command=message.content.lstrip().startswith(("!", "/")))
            if payload:
                await svc.submit_chat_once(payload)
        except (ValueError, OSError):
            return

    @app_commands.command(name="sb-lookup", description="Look up attributed public Hytale information")
    async def lookup(self, interaction: discord.Interaction, query: str, directory: bool = False, visual: bool = False,
                     view: str | None = None, page: int = 1, tag: str | None = None):
        svc = self.services
        try:
            doc = svc.preferences.read()
        except PreferencesUnavailable:
            doc = None
        if interaction.guild_id != GUILD or not doc or not doc["features"]["public_intelligence"] or (directory and (visual or view)):
            await interaction.response.send_message("Lookup unavailable.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=doc["visibility"] == "private")
        try:
            results = await svc.public.lookup(query,directory=directory,visual=bool(visual or view),view=view,page=page,tag=tag)
            latest = svc.preferences.read()
        except ValueError:
            results,latest = [],None
        if not latest or not latest["features"]["public_intelligence"] or latest["visibility"]!=doc["visibility"]:
            results = []
        embed = lookup_embed(results,directory=directory,visual=bool(visual or view))
        await interaction.followup.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())

    @app_commands.command(name="sb-community", description="Inspect qualified community observations")
    async def status(self, interaction: discord.Interaction):
        try:
            doc = self.services.preferences.read()
        except PreferencesUnavailable:
            doc = None
        if (interaction.user.id, interaction.guild_id) != (OWNER, GUILD) or not doc or not doc["features"]["extended_status"]:
            await interaction.response.send_message("Unavailable.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=doc["visibility"] == "private")
        snapshot = await self.services.snapshots.get()
        if not self.services.enabled("runtime.extended"):
            snapshot = None
        values = community(snapshot, self.services.generation, self.services.now(), doc)
        try:
            latest = self.services.preferences.read()
        except PreferencesUnavailable:
            latest = None
        if not latest or not latest["features"]["extended_status"] or latest["visibility"]!=doc["visibility"]:
            values = community(None,None,self.services.now(),doc)
        lines = [f"Players: {show_age(values['population'],values['population_age'])} / {display(values['capacity'])}"]
        if values["occupancy"] is not None:
            lines.append(f"Occupancy: {show_age(format(values['occupancy'],'.0%'),values['population_age'])}")
        lines.extend(f"{display(name)}: {show_age(value,values['roster_age'])}" for name,value in values["worlds"])
        await interaction.followup.send("\n".join(lines)[:1900], allowed_mentions=discord.AllowedMentions.none())


def display(value):
    if isinstance(value,list):
        value = "; ".join(str(item) for item in value) or "None observed"
    elif value is None:
        value = "Unknown"
    return discord.utils.escape_markdown(discord.utils.escape_mentions(str(value)))


def lookup_embed(results, *, directory=False, visual=False):
    title = "Hytale directory" if directory else "Hytale visual preview" if visual else "Public Hytale profile"
    embed = discord.Embed(title=title)
    for row in results:
        lines = [f"{key}: {display(value)}" for key,value in sorted(row["fields"].items()) if key not in {"preview","viewer"}]
        if "preview" in row["fields"]:
            lines += ["Generic preview possible; player appearance unverified", f"<{row['fields']['preview']}>"]
        if "viewer" in row["fields"]:
            lines += ["Optional external preview; appearance unverified",f"<{row['fields']['viewer']}>"]
        if lines:
            lines.append(f"Observed by adapter: {display(row['observed_at'])}")
        embed.add_field(name=row["source"],value="\n".join(lines)[:1024] or "Unavailable",inline=False)
    if not results:
        embed.description = "No qualified results available for this view."
    return embed


def show_age(value, age):
    if value is None:
        return "Unknown"
    return f"{display(value)} (last observed {age:.0f}s ago)" if age is not None and age>45 else display(value)


def format_operation(name, reply):
    if reply.get("prior_operation_id") and reply.get("outcome") == "verified":
        lines = ["Operation status: " + display(reply["result"]["stage"])]
    else:
        lines = [display(reply.get("outcome","unavailable"))]
    oid = reply.get("operation_id") or reply.get("prior_operation_id")
    if oid:
        lines.append(f"Operation: {display(oid)}")
    row = reply.get("result")
    if name == "player.resolve" and reply.get("outcome") == "unavailable":
        error = reply.get("error")
        code = error.get("code") if isinstance(error, dict) else None
        if code == "IDENTITY_CONFLICT":
            return "Ambiguous native identity. No target selected."
        if code == "TARGET_NOT_FOUND":
            return "Native identity unavailable. No verified online match."
        return "Native identity unavailable. No verified result."
    if not isinstance(row,dict):
        return "\n".join(lines)
    if name=="player.inspect" and reply.get("outcome")=="verified":
        lines.append(f"Target: {display(row['target_uuid'])}")
        for field in ("identity","effective_grants","groups","direct_whitelist","ban","restrictions"):
            item=row[field]
            value=item["value"] if item["state"]=="known" else item["state"]
            if field=="identity" and isinstance(value,dict):value=value["username"]
            if field=="ban" and isinstance(value,dict):
                value = ("Non-expiring ban" if value["expires_at"] is None else value["expires_at"]) if value["active"] else "No active ban"
            lines.append(f"{field.replace('_',' ')}: {display(value)} · {display(item['source'])}")
        if row["precondition"]:
            pre = row["precondition"]
            lines.append(f"Precondition {display(pre['reference'])} expires {display(pre['expires_at'])}")
    elif name in {"player.resolve","group.describe","whitelist.inspect","operation.status"} or reply.get("prior_operation_id"):
        for key in ("username","uuid","authority","connection","group_id","direct_whitelist","stage","verified_steps","evidence_ref"):
            value = row.get(key)
            if isinstance(value,(str,bool)) or isinstance(value,list) and all(isinstance(v,str) for v in value):
                lines.append(f"{key.replace('_',' ')}: {display(value)}")
        if name=="player.resolve" and reply.get("outcome")=="verified":
            lines.append(f"Source observation: {display(reply.get('observed_at'))}")
    return "\n".join(lines)[:1900]


async def setup(bot):
    cog = SwitchbladeCandidate(bot.switchblade_candidate_services)
    for cmd in cog.get_app_commands():
        app_commands.guilds(GUILD)(cmd)
    await bot.add_cog(cog)
