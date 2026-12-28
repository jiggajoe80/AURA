"""Guild-only HTLL chat controls. Owner-managed channel policy."""
import asyncio, hashlib, logging, os, random, time, unicodedata
from typing import Literal
import aiohttp, discord
from discord import app_commands
from discord.ext import commands
from discord.http import Route
from htll_routes import allowed
from collections import OrderedDict
from htll_b1 import Link, FLAGS, check
from switchblade import GUILD, OWNER, discord_chat

log=logging.getLogger("Aura.HTLL.chat")
def safe(value,limit):
    value=unicodedata.normalize("NFC",value).strip()
    check(0<len(value)<=limit and value.isprintable() and not value.startswith(("/","!"))
          and not any(k in value for k in ("@","<#","<:","<a:","</")))
    return value

def game_chat_name(author):
    # Hytale can render decorative Discord nickname glyphs as question marks.
    for candidate in (author.display_name, author.name):
        try:
            name = safe(candidate, 80)
        except ValueError:
            continue
        if name.isascii() and not any(char in name for char in "[]<>"):
            return name
    return "Discord user"


def is_relay_post(message, bot_id):
    return (message.author.id == bot_id and not message.webhook_id
            and message.content.startswith("**[Hytale] "))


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
    if rows and group.name=="htll-chat" and signature(rows[0])!=signature(payload):
        old=rows[0]
        check(len(rows)==1 and old["application_id"]==str(app) and old["guild_id"]==str(GUILD)
              and old["description"]==payload["description"] and str(old["default_member_permissions"])=="0"
              and [o["name"] for o in old["options"]]==["status","channel","clear","set","announce"])
        written=await bot.http.edit_guild_command(app,GUILD,int(old["id"]),payload={"options":payload["options"]})
        check(written["id"]==old["id"])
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
    headers={"Authorization":"Bot "+os.environ["DISCORD_TOKEN"],"Accept-Encoding":"identity","User-Agent":f"DiscordBot (https://discordpy.readthedocs.io, {discord.__version__})"}
    data={"content":content,"allowed_mentions":{"parse":[]},"nonce":nonce,"enforce_nonce":True,"flags":4}
    async with link.http().post(url,json=data,headers=headers,allow_redirects=False,
            timeout=aiohttp.ClientTimeout(total=min(3,expiry-time.time()))) as r:
        if r.status in (400,401,403,404,429):return "suppressed"
        if r.status!=200:
            log.warning("HTLL relay POST returned HTTP %s",r.status)
            return "uncertain"
        try:
            body=await r.json()
        except (ValueError, aiohttp.ClientError) as exc:
            log.warning("HTLL relay receipt decode failed type=%s",type(exc).__name__)
            return "uncertain"
        verified=(body.get("channel_id")==str(channel.id) and body.get("id")
              and body.get("author",{}).get("id")==str(channel.guild.me.id)
              and body.get("content")==content)
        if verified and event["type"]=="chat.global" and hasattr(link,"receipts"):
            link.receipts[channel.id,int(body["id"])]=(event["game_generation"],hashlib.sha256(content.encode()).digest())
            while len(link.receipts)>2048:link.receipts.popitem(last=False)
        if not verified:
            log.warning("HTLL relay receipt did not match the posted message")
        return "delivered" if verified else "uncertain"

class Chat(commands.Cog):
    group=app_commands.Group(name="htll-chat",description="Manage global Hytale chat and owner announcements",
                             default_permissions=discord.Permissions.none(),guild_only=True)
    def __init__(self,bot,link):
        self.bot,self.link=bot,link
        link.receipts=OrderedDict()
        self.routes=set()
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
        except Exception as exc:
            log.error("HTLL chat registration held type=%s code=%s",type(exc).__name__,getattr(exc,"code",None))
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
                self.routes=set(state["settings"]["chat_channels"])
                log.info("HTLL routing ready channels=%d",len(self.routes))
                log.info("HTLL policy=%s revision=%s native=%s",state.get('chat_policy'),state["settings"]["revision"],bool(state["game_generation"]))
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
                        s.get("channels",{}).pop(cid,None)
                        changed=True
                elif action=="clear":
                    changed=bool(ids)
                    ids.clear()
                    if "channels" in s:s["channels"].clear()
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
                    self.routes=set(ids)
                    def show(k):return "on" if s["features"][k] else "off"
                    result=(f"Global chat · revision {s['revision']} · game {'connected' if state['game_generation'] else 'unavailable'}\n"
                        f"Master {show(FLAGS[0])} · Automatic Discord → Hytale {show(FLAGS[1])} · Hytale → Discord {show(FLAGS[2])}\n"
                        "Channels "+(", ".join(f"<#{i}>" for i in ids) or "none")+
                        "\nUse /htll-chat routing for each channel. Game sends are global. Announcements are separate.")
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


    @group.command(name="routing",description="View or update a designated channel. Omitted switches stay unchanged.")
    async def routing(self,interaction:discord.Interaction,channel:discord.TextChannel,
                      incoming:bool=None,auto:bool=None,native:bool=None,slash:bool=None,members:bool=None):
        await self.policy(interaction,channel,dict(incoming=incoming,auto=auto,native=native,slash=slash,members=members))

    @group.command(name="user",description="Override member participation or return a user to the channel default")
    async def user(self,interaction:discord.Interaction,channel:discord.TextChannel,member:discord.Member,
                   action:Literal["grant","deny","inherit"]):
        await self.policy(interaction,channel,{},member,action)

    async def policy(self,i,channel,changes,member=None,action=None):
        if not self.ready or i.guild_id!=self.link.guild or i.user.id!=self.link.owner or not text_channel(channel):
            return await i.response.send_message("Unavailable.",ephemeral=True)
        await i.response.defer(ephemeral=True)
        try:
            async with self.lock:
                state=await self.link.state()
                s=state["settings"]
                cid=str(channel.id)
                check(state.get("chat_policy")=="AB-R2" and cid in s["chat_channels"])
                row=s.setdefault("channels",{}).setdefault(cid,{})
                before=repr(row)
                row.update({k:v for k,v in changes.items() if v is not None})
                if member:
                    check(not member.bot and member.id!=self.link.owner and member.guild.id==self.link.guild)
                    users=row.setdefault("users",{})
                    if action=="inherit":users.pop(str(member.id),None)
                    else:users[str(member.id)]=action=="grant"
                if repr(row)!=before:
                    s["revision"]+=1
                    await self.link.change(i.id,s)
                owner=str(self.link.owner)
                lines=[f"<#{cid}> · verified revision {s['revision']}"]
                for key,label in [("incoming","From game"),("auto","Automatic"),("native","Discord replies"),("slash","/htll-reply")]:
                    lines.append(label+" · "+("on" if allowed(s,cid,key,owner,owner) else "off"))
                lines.append("Members · "+("on" if row.get("members") else "off"))
                lines.append("Individual overrides")
                lines.extend(("Grant " if yes else "Deny ")+f"<@{u}>" for u,yes in row.get("users",{}).items())
                lines.append("Master gates every route. Slash also requires Visibility access. All game sends are global.")
        except Exception:
            lines=["Could not verify. Check the channel designation and routing before another change."]
        for offset in range(0,len(lines),40):
            await i.followup.send("\n".join(lines[offset:offset+40]),ephemeral=True,allowed_mentions=discord.AllowedMentions.none())

    async def forward(self,channel,author,source,content,kind,message=None):
        if (not self.ready or not self.connected or not self.bot.is_ready() or not permitted(channel)
                or author.bot or self.inflight>=4):return "unavailable"
        self.inflight+=1
        attempted=False
        stage="input"
        try:
            text=safe(content,500)
            name=game_chat_name(author)
            async with asyncio.timeout(10):
                stage="policy"
                state=await self.link.state()
                gen=state["game_generation"]
                s=state["settings"]
                if not gen or not allowed(s,str(channel.id),kind,str(author.id),str(self.link.owner)):return "disabled"
                if kind!="auto" or author.id!=self.link.owner:check(state.get("chat_policy")=="AB-R2")
                payload=discord_chat(dict(features=dict(s["features"],discord_to_hytale=True),destinations=s),
                    guild=channel.guild.id,channel=channel.id,message=source,sender=author.id,display=name,text=text)
                check(payload is not None)
                if message:await asyncio.sleep(.25)
                async with self.lock:
                    if message:
                        stage="reply readback"
                        latest=await channel.fetch_message(source)
                        check(not latest.edited_at and latest.content==content and latest.author.id==author.id
                            and not latest.webhook_id and not latest.attachments and not latest.stickers
                            and latest.type==message.type and latest.created_at.timestamp()>=max(self.since,time.time()-10))
                        if kind=="native":
                            ref=latest.reference
                            stage="reference"
                            check(ref and ref.channel_id in (None,channel.id)
                                  and ref.message_id==message.reference.message_id)
                            receipt=self.link.receipts.get((channel.id,ref.message_id))
                            check(receipt and receipt[0]==gen)
                            original=await channel.fetch_message(ref.message_id)
                            stage="relay provenance"
                            check(original.channel.id==channel.id and is_relay_post(original,channel.guild.me.id)
                                  and not original.edited_at
                                  and hashlib.sha256(original.content.encode()).digest()==receipt[1])
                    else:
                        check(self.bot.htll_product.permitted("reply",author.id))
                    check(permitted(channel) and self.connected and self.bot.is_ready())
                    stage="game dispatch"
                    attempted=True
                    return await self.link.request("chat.send",payload,revision=s["revision"],generation=gen,chat_mode=kind)
        except Exception as exc:
            if kind=="native":
                log.warning("HTLL native reply held stage=%s type=%s",stage,type(exc).__name__)
            return "uncertain" if attempted else "unavailable"
        finally:self.inflight-=1

    @commands.Cog.listener()
    async def on_message(self,message):
        if (not self.ready or str(message.channel.id) not in self.routes or not text_channel(message.channel) or not message.guild or message.guild.id!=self.link.guild
                or message.author.bot or message.webhook_id or message.attachments or message.stickers or message.edited_at
                or not permitted(message.channel) or message.type not in (discord.MessageType.default,discord.MessageType.reply)):return
        created=message.created_at.timestamp()
        if created<max(self.since,time.time()-6) or created>time.time()+1:return
        kind="native" if message.type==discord.MessageType.reply else "auto"
        if kind=="native":
            ref=message.reference
            if not ref or ref.channel_id not in (None,message.channel.id):return
            if (message.channel.id,ref.message_id) not in self.link.receipts:
                original=ref.resolved
                if isinstance(original,discord.Message) and is_relay_post(original,self.bot.user.id):
                    log.info("HTLL native reply held without a current relay receipt")
                return
        result=await self.forward(message.channel,message.author,message.id,message.content,kind,message)
        if result in ("accepted","uncertain","rejected"):log.info("HTLL chat to game %s",result)

async def setup(bot):
    link=Link(os.environ)
    check((link.guild,link.owner)==(GUILD,OWNER) and bot.intents.message_content and bot.intents.guild_messages)
    await bot.add_cog(Chat(bot,link),guild=discord.Object(id=link.guild))


