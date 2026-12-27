"""Guild-only HTLL chat controls. Only the configured owner can participate."""
import asyncio, hashlib, logging, os, random, time, unicodedata
from typing import Literal
import aiohttp, discord
from discord import app_commands
from discord.ext import commands
from discord.http import Route
from htll_b1 import Link, FLAGS, check
from switchblade import GUILD, OWNER, discord_chat

log=logging.getLogger("Aura.HTLL.chat")
def safe(value,limit):
    value=unicodedata.normalize("NFC",value).strip()
    check(0<len(value)<=limit and value.isprintable() and not value.startswith(("/","!"))
          and not any(k in value for k in ("@","<#","<:","<a:","</")))
    return value

def signature(command):
    def option(o):
        return (o["name"],o["type"],o["description"],bool(o.get("required")),
                bool(o.get("autocomplete")),sorted(o.get("channel_types",[])),
                [(c["name"],c["value"]) for c in o.get("choices",[])],
                [option(child) for child in o.get("options",[])],
                tuple(o.get(k) for k in ("min_value","max_value","min_length","max_length")))
    return option(command),str(command.get("default_member_permissions")),bool(command.get("nsfw"))

async def register(bot,group):
    app=bot.application_id
    check(app and group.name in ("htll-chat","htll-admin","htll-events") and not bot.tree.get_command(group.name))
    definition=group.to_dict(bot.tree)
    payload={k:definition[k] for k in ("name","type","description","options","nsfw")}
    check(str(definition["default_member_permissions"])=="0")
    payload["default_member_permissions"]="0"
    check(not any(row["name"]==group.name for row in await bot.http.get_global_commands(app)))
    async def existing():
        return [r for r in await bot.http.get_guild_commands(app,GUILD) if r["name"]==group.name]
    rows=await existing()
    if not rows:
        await bot.http.upsert_guild_command(app,GUILD,payload=payload)
        rows=await existing()
    check(len(rows)==1 and rows[0]["application_id"]==str(app) and
          rows[0].get("guild_id")==str(GUILD) and signature(rows[0])==signature(payload))
    log.info("Verified protected %s command id=%s",group.name,rows[0]["id"])

def text_channel(c):
    return isinstance(c,discord.TextChannel) and c.guild.id==GUILD and c.type==discord.ChannelType.text

def permitted(c):
    if not text_channel(c) or c.guild.me is None:return False
    p=c.permissions_for(c.guild.me)
    return p.view_channel and p.send_messages and p.read_message_history

async def publish_once(link,channel,event,expiry):
    if not permitted(channel) or expiry-time.time()<.3:return "suppressed"
    payload=event["payload"]
    def escape(text):
        return discord.utils.escape_markdown(text.replace("@","＠").replace("<","‹").replace(">","›"))
    if event["type"]=="chat.global":
        content=f"**[Hytale] {escape(payload['display_name'])}** · {escape(payload['text'])}"
    else:
        from cogs.htll_admin import event_message
        content=event_message(event,escape)
    nonce=hashlib.sha256(f"{event['event_id']}/{channel.id}".encode()).hexdigest()[:24]
    if len(content)>2000:return "suppressed"
    url=Route("POST","/channels/{channel_id}/messages",channel_id=channel.id).url
    # Separate one-shot POST. No automatic retries on errors or rate limits.
    headers={"Authorization":"Bot "+os.environ["DISCORD_TOKEN"],"User-Agent":f"DiscordBot (https://discordpy.readthedocs.io, {discord.__version__})"}
    data={"content":content,"allowed_mentions":{"parse":[]},"nonce":nonce,"enforce_nonce":True,"flags":4}
    async with link.http().post(url,json=data,headers=headers,allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=min(3,expiry-time.time()))) as r:
        if r.status in (400,401,403,404,429):return "suppressed"
        if r.status!=200:return "uncertain"
        body=await r.json()
        return "delivered" if (body.get("channel_id")==str(channel.id) and body.get("id")
              and body.get("author",{}).get("id")==str(channel.guild.me.id)
              and body.get("content")==content) else "uncertain"

class Chat(commands.Cog):
    group=app_commands.Group(name="htll-chat",description="Manage global Hytale chat and owner announcements",
                             default_permissions=discord.Permissions.none(),guild_only=True)
    def __init__(self,bot,link):
        self.bot,self.link=bot,link
        self.lock=asyncio.Lock()
        self.ready=False
        self.attempted=False
        self.task=None
        self.inflight=0
        self.since=time.time()
        self.connected=True
    @commands.Cog.listener()
    async def on_ready(self):
        self.since=time.time()
        self.connected=True
        if self.attempted:return
        self.attempted=True
        try:
            async with asyncio.timeout(20):await register(self.bot,self.group)
            self.ready=True
            self.task=asyncio.create_task(self.consume(),name="HTLL chat")
        except Exception:log.warning("HTLL chat registration held")
    @commands.Cog.listener()
    async def on_disconnect(self):
        self.connected=False
        self.since=time.time()
    @commands.Cog.listener()
    async def on_resumed(self):
        self.since=time.time()
        self.connected=True
    async def shutdown(self):
        self.ready=False
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task,return_exceptions=True)
        await self.link.close()
    async def cog_unload(self):
        await self.shutdown()
    async def consume(self):
        delay=1
        while self.ready:
            try:
                await self.bot.wait_until_ready()
                self.link.opened=time.time()
                state=await self.link.state()
                log.info("HTLL B1 restricted, revision=%s native=%s",state["settings"]["revision"],bool(state["game_generation"]))
                await self.link.stream(state,self.handle)
            except Exception:
                if delay==1:log.warning("HTLL chat stream withdrawn")
            await asyncio.sleep(delay+random.random())
            delay=1 if time.time()-self.link.opened>40 else min(20,delay*2)
    async def handle(self,frame):
        async def send(cid,event,expiry):
            if not self.connected or not self.bot.is_ready():return "suppressed"
            return await publish_once(self.link,self.bot.get_channel(cid),event,expiry)
        # Serialize owner changes against fan-out and ACK, never against ordinary AURA work.
        async with self.lock:
            outcomes=await self.link.settle(frame,send)
            log.info("HTLL chat settled seq=%s outcomes=%s",frame["event"]["sequence"],sorted(outcomes.values()))
    async def control(self,interaction,action,value=None):
        if (not self.ready or interaction.guild_id!=self.link.guild or interaction.user.id!=self.link.owner):
            await interaction.response.send_message("Unavailable.",ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        result="Could not verify the change. Check status before taking further action."
        try:
            async with asyncio.timeout(20),self.lock:
                state=await self.link.state()
                s=state["settings"]
                ids=s["chat_channels"]
                changed=False
                if action in ("add","remove"):
                    check(text_channel(value))
                    cid=str(value.id)
                    if action=="add":
                        check(permitted(value))
                        if cid not in ids:
                            check(len(ids)<16)
                            ids.append(cid)
                            changed=True
                    elif cid in ids:
                        ids.remove(cid)
                        changed=True
                elif action=="clear":
                    changed=bool(ids)
                    ids.clear()
                elif action in FLAGS:
                    changed=s["features"][action]!=value
                    s["features"][action]=value
                elif action=="announce":
                    result="No verified game connection. Nothing sent."
                    if state["game_generation"]:
                        result="Use plain text without mentions or commands. Nothing sent."
                        msg=safe(value,1000)
                        result="Delivery uncertain. Do not repeat the announcement."
                        outcome=await self.link.request("announcement.send",dict(text=msg,generation=state["game_generation"]),
                            generation=state["game_generation"],revision=s["revision"],interaction=interaction.id)
                        if outcome=="accepted":result="Hytale accepted the global announcement. Client receipt is unconfirmed."
                        if outcome=="rejected":result="Announcement rejected."
                if action!="announce":
                    if changed:
                        s["revision"]+=1
                        await self.link.change(interaction.id,s)
                    def show(k):return "on" if s["features"][k] else "off"
                    result=(f"Owner test · revision {s['revision']} · game {'connected' if state['game_generation'] else 'unavailable'}\n"
                        f"Master {show(FLAGS[0])} · Discord → Hytale {show(FLAGS[1])} · Hytale → Discord {show(FLAGS[2])}\n"
                        "Channels "+(", ".join(f"<#{i}>" for i in ids) or "none")+
                        "\nOnly your messages relay. Game sends are global. Announcements are separate.")
        except Exception:log.warning("HTLL owner action unverified")
        await interaction.followup.send(result,ephemeral=True,allowed_mentions=discord.AllowedMentions.none())
    @group.command(name="status",description="Check routes, master, directions and game connection")
    async def status(self,interaction:discord.Interaction):
        await self.control(interaction,"status")
    @group.command(name="channel",description="Add or remove a participating text channel")
    async def channel(self,interaction:discord.Interaction,action:Literal["add","remove"],channel:discord.TextChannel):
        await self.control(interaction,action,channel)
    @group.command(name="clear",description="Remove every chat route, including deleted channels")
    async def clear(self,interaction:discord.Interaction,confirm:Literal["remove all"]):
        await self.control(interaction,"clear")
    @group.command(name="set",description="Set the master or one independent conversation direction")
    async def switch(self,interaction:discord.Interaction,control:Literal["master","Discord to Hytale","Hytale to Discord"],enabled:bool):
        await self.control(interaction,dict(zip(("master","Discord to Hytale","Hytale to Discord"),FLAGS))[control],enabled)
    @group.command(name="announce",description="Send an owner announcement to everyone in Hytale, independent of chat switches")
    async def announce(self,interaction:discord.Interaction,text:app_commands.Range[str,1,1000]):
        await self.control(interaction,"announce",text)

    @commands.Cog.listener()
    async def on_message(self,message):
        if (not self.ready or not self.connected or not self.bot.is_ready() or not text_channel(message.channel) or
            not message.guild or message.guild.id!=self.link.guild or message.author.id!=self.link.owner or
            message.author.bot or message.webhook_id or message.type!=discord.MessageType.default or
            message.attachments or message.stickers or message.edited_at or not permitted(message.channel)
            or self.inflight>=4):return
        created=message.created_at.timestamp()
        if created<max(self.since,time.time()-6) or created>time.time()+1:return
        self.inflight+=1
        attempted=False
        try:
            text=safe(message.content,500)
            name=safe(message.author.display_name,80)
            check(not any(x in name for x in "[]<>"))
            async with asyncio.timeout(10):
                state=await self.link.state()
                gen=state["game_generation"]
                s=state["settings"]
                if not gen:return
                payload=discord_chat(dict(features=s["features"],destinations=s),guild=message.guild.id,
                    channel=message.channel.id,message=message.id,sender=message.author.id,display=name,
                    text=text,bot=False,webhook=False,command=False)
                if payload is None:return
                await asyncio.sleep(.25)
                async with self.lock:
                    latest=await message.channel.fetch_message(message.id)
                    if (latest.edited_at or latest.content!=message.content or latest.author.id!=message.author.id or
                        latest.webhook_id or latest.attachments or not permitted(message.channel) or
                        not self.connected or created<self.since or not self.bot.is_ready() or time.time()-created>10):return
                    attempted=True
                    disposition=await self.link.request("chat.send",payload,revision=s["revision"],generation=gen)
                    log.info("HTLL chat to game %s",disposition)
        except Exception:
            if attempted:log.warning("HTLL chat to game uncertain")
        finally:self.inflight-=1

async def setup(bot):
    link=Link(os.environ)
    check((link.guild,link.owner)==(GUILD,OWNER) and bot.intents.message_content and bot.intents.guild_messages)
    await bot.add_cog(Chat(bot,link),guild=discord.Object(id=link.guild))
