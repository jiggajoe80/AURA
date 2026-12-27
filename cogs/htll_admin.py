"""Owner-only native operations. No command strings reach the server console."""
import discord,asyncio,logging,re,uuid,time
from discord import app_commands as ac
from discord.ext import commands
from typing import Literal
from cogs.htll_chat import register,permitted,OWNER,GUILD
from htll_b1 import uid,check,wire_instant,WRITES

log=logging.getLogger("Aura.HTLL.admin")
EVENTS=dict(zip("game.started game.stopped game.interrupted game.recovered game.restarted game.version game.ready bridge.interrupted player.arrived player.departed player.first_verified world.activity arena.population population.threshold events.gap".split(),
    ("Game started","Graceful shutdown","Game interrupted","Game recovered","Game restarted","Running version changed","Gameplay readiness","Bridge interrupted","Player arrived","Player departed","First verified visit","World activity","Arena population","Population milestone","Delivery gap")))
def event_message(e,escape):
    p=e["payload"]
    return "**HTLL • "+EVENTS[e["type"]]+"** · "+" · ".join(escape(str(p[k])) for k in
        ("state","display_name","world","count","old_version","new_version","threshold") if k in p)
def owner(i):
    return i.guild_id==GUILD and i.user.id==OWNER and not i.user.bot
def card(title,body):
    e=discord.Embed(title="HTLL • "+title,description=discord.utils.escape_mentions(str(body)[:3900]),colour=0x48ae60)
    return e.set_footer(text="A.U.R.A. × HTLL | Owner only")
def fmt(s):
    yes=lambda v:"Yes" if v else "No"
    return (f"Groups • {', '.join(s['groups']) or 'None'}\nDirect permissions • {', '.join(s['direct']) or 'None'}\n"
        f"Whitelist member • {yes(s['whitelist'])}   Join permission • {yes(s['join_permission'])}\n"
        f"Enforced • {yes(s['enforced'])}   Lock armed • {yes(s['locked'])}\n"
        f"SMP access • {yes(s['smp_access'])}   Banned • {yes(s['banned'])}   Permanent • {yes(s['permanent'])}\n"
        f"SMP and whitelist parity • {yes(s['parity'])}")
def result(r):
    text=f"{r['operation']} • {r['stage']}\nReference • {r['operation_id']}\nTarget • {r['target']}\n"
    text+="Verified • "+(", ".join(r["verified"]) or "No new changes")+"\nRemaining • "+(", ".join(r["remaining"]) or "None")
    if r.get("fallback_current") is False:text+="\nThe fallback still holds a previous save."
    if r["stage"] in ("partial","uncertain"):text+="\nHold further changes. Check status before reconciliation."
    return text+"\n"+("Current observation" if r.get("current") else "Last observation")+"\n"+fmt(r.get("current") or r["last"])
def explain(e):
    return {"PRIVILEGE_CONFLICT":"Protected account, direct grant or elevated group. Change held.",
        "PROVIDER_STATE_CONFLICT":"This change would conflict with the admission procedure or saved state.",
        "RESTRICTION_PRESENT":"An existing ban or restriction prevents this change.",
        "STALE_PRECONDITION":"The preview expired or state changed. Review again.",
        "DISPATCH_UNCERTAIN":"An unresolved operation exists. Check status.",
        "IDENTITY_CONFLICT":"The account changed during verification."}.get(str(e),"No verified result. The provider may be unavailable.")
class Confirm(discord.ui.View):
    def __init__(self,link,op,i,preview):
        super().__init__(timeout=24)
        self.link,self.op,self.inputs,self.ref=link,op,i,uid()
        self.expires=time.monotonic()+24
        self.used=False
        self.preview=preview
    async def interaction_check(self,i):return owner(i) and not self.used and time.monotonic()<self.expires
    @discord.ui.button(label="Confirm exact change",style=discord.ButtonStyle.danger)
    async def confirm(self,i,button):
        if not await self.interaction_check(i):return
        self.used=True;self.stop()
        await i.response.edit_message(embed=card("Checking outcome","Operation reference • "+self.ref),view=None)
        try:
            r=await self.link.request(self.op,self.inputs,interaction=i.id,oid=self.ref)
            body=result(r)
        except Exception as e:
            body=explain(e)+"\nDo not repeat. Use /htll-admin status with "+self.ref
        await i.edit_original_response(embed=card("Operation",body),view=None)
    @discord.ui.button(label="Cancel",style=discord.ButtonStyle.secondary)
    async def cancel(self,i,button):
        if not await self.interaction_check(i):return
        self.used=True;self.stop()
        await i.response.edit_message(embed=card("Cancelled","No change requested."),view=None)
async def options(i,current,field):
    if not owner(i):return []
    try:
        admin=i.client.get_cog("Administration")
        async with asyncio.timeout(2):
            data=await admin.link.request("b2.discovery",{},interaction=i.id)
        choices=[(x,x) for x in data.get(field,[])] if field!="recent" else [
            (f"{r['operation']} • {r['stage']} • {r['id'][:8]}",r["id"]) for r in data[field]]
        return [ac.Choice(name=n,value=v) for n,v in choices if len(n)<=100 and len(v)<=100 and current.lower() in n.lower()][:25]
    except Exception:return []
async def players(i:discord.Interaction,current:str):return await options(i,current,"players")
async def groups(i:discord.Interaction,current:str):return await options(i,current,"manageable")
async def catalogue(i:discord.Interaction,current:str):return await options(i,current,"groups")
async def history(i:discord.Interaction,current:str):return await options(i,current,"recent")
async def worlds(i:discord.Interaction,current:str):return await options(i,current,"worlds")

class Administration(commands.Cog):
    menu=ac.Group(name="htll-admin",description="Inspect Hytale accounts and manage admission",guild_only=True,default_permissions=discord.Permissions.none())
    group=ac.Group(name="group",description="Native group membership",parent=menu)
    whitelist=ac.Group(name="whitelist",description="Individual join grants",parent=menu)
    events=ac.Group(name="htll-events",description="Manage game notifications and world classifications",guild_only=True,default_permissions=discord.Permissions.none())
    def __init__(self,bot,link):
        self.bot,self.link=bot,link
        self.ready=set();self.started=False
    @commands.Cog.listener()
    async def on_ready(self):
        if self.started:return
        self.started=True
        for cmd in (self.menu,self.events):
            try:
                async with asyncio.timeout(20):await register(self.bot,cmd)
                self.ready.add(cmd.name)
            except Exception:log.warning("Registration held for %s",cmd.name)
    async def run(self,i,op,player=None,group=None,ref=None):
        if not owner(i) or self.menu.name not in self.ready:
            return await i.response.send_message("Unavailable.",ephemeral=True)
        await i.response.defer(ephemeral=True)
        async def call(name,**kw):return await self.link.request(name,kw,interaction=i.id)
        view=None
        try:
            if op=="operation.status":body=result(await call(op,operation_id=ref))
            elif op=="group.describe":
                r=await call(op,group_id=group)
                body=f"{r['group']} • {len(r['members'])} members\nParent • {r.get('parent') or 'None'}\nEffective grants • "+", ".join(r["effective"])+"\n"+"\n".join(r["members"])
            else:
                player=player.strip()
                query={"username":player} if re.fullmatch("[a-zA-Z0-9_]{1,32}",player) else {"uuid":str(uuid.UUID(player))}
                p=await call("player.resolve",**query)
                values=dict(target_uuid=p["uuid"])
                if group:values["group_id"]=group
                r=await call("player.inspect" if op in WRITES else op,**values,**({"intended_operation":op} if op in WRITES else {}))
                check(r["identity"]["name"]==p["name"] and r["identity"]["uuid"]==p["uuid"] and r["generation"]==p["generation"])
                body=f"{p['name']} • {p['uuid']}\n{p['authority']} • "+("Online" if p["online"] else "Offline")+"\n"+fmt(r["state"])
                if op in WRITES:
                    values.update(precondition=r["precondition"],generation=r["generation"])
                    if op in ("account.ban","smp.admit"):values["current_name"]=p["name"]
                    body+="\nRequested • "+op+"\nSteps • "+(", ".join(r["steps"]) or "Verify existing state")
                    if op=="account.ban":body+="\nPermanent ban and disconnect if connected."
                    body+="\nConfirm within 24 seconds."
                    view=Confirm(self.link,op,values,body)
        except Exception as e:body=explain(e)
        await i.followup.send(embed=card(op,body),ephemeral=True,**({"view":view} if view else {}))

    @menu.command(name="approve",description="Preview Universal SMP admission or reconcile missing steps")
    @ac.autocomplete(player=players)
    async def menu_approve(self,i:discord.Interaction,player:str):
        await self.run(i,"smp.admit",player)

    @menu.command(name="ban",description="Preview a permanent ban and disconnect")
    @ac.autocomplete(player=players)
    async def menu_ban(self,i:discord.Interaction,player:str):
        await self.run(i,"account.ban",player)

    @menu.command(name="inspect",description="Resolve an account and inspect effective access")
    @ac.autocomplete(player=players)
    async def menu_inspect(self,i:discord.Interaction,player:str):
        await self.run(i,"player.inspect",player)

    @group.command(name="inspect",description="Inspect a native group")
    @ac.autocomplete(group_id=catalogue)
    async def group_inspect(self,i:discord.Interaction,group_id:str):
        await self.run(i,"group.describe",group=group_id)

    @whitelist.command(name="inspect",description="Inspect direct membership and effective join permission")
    @ac.autocomplete(player=players)
    async def whitelist_inspect(self,i:discord.Interaction,player:str):
        await self.run(i,"whitelist.inspect",player)

    @group.command(name="add",description="Preview individual group membership change")
    @ac.autocomplete(player=players,group_id=groups)
    async def group_add(self,i:discord.Interaction,player:str,group_id:str):
        await self.run(i,"group.member.add",player,group=group_id)

    @group.command(name="remove",description="Preview individual group membership change")
    @ac.autocomplete(player=players,group_id=groups)
    async def group_remove(self,i:discord.Interaction,player:str,group_id:str):
        await self.run(i,"group.member.remove",player,group=group_id)

    @whitelist.command(name="add",description="Preview individual whitelist membership change")
    @ac.autocomplete(player=players)
    async def whitelist_add(self,i:discord.Interaction,player:str):
        await self.run(i,"whitelist.member.add",player)

    @whitelist.command(name="remove",description="Preview individual whitelist membership change")
    @ac.autocomplete(player=players)
    async def whitelist_remove(self,i:discord.Interaction,player:str):
        await self.run(i,"whitelist.member.remove",player)

    @menu.command(name="status",description="Review a previous operation without repeating it")
    @ac.autocomplete(operation=history)
    async def status(self,i:discord.Interaction,operation:str):
        await self.run(i,"operation.status",ref=operation)
    async def configure(self,i,section=None,key=None,value=None):
        if not owner(i) or self.events.name not in self.ready:
            return await i.response.send_message("Unavailable.",ephemeral=True)
        await i.response.defer(ephemeral=True)
        try:
            s=(await self.link.request("b2.discovery",{},interaction=i.id))["settings"]
            if section:
                if section=="thresholds":value=sorted(set(int(x.strip()) for x in value.split(",") if x.strip()))
                s=await self.link.request("b2.configure",dict(section=section,key=key,value=value,revision=s["revision"]),interaction=i.id)
                check((await self.link.request("b2.discovery",{},interaction=i.id))["settings"]==s)
            body=f"Revision {s['revision']}\n"+("\n".join(f"{EVENTS[k]} → <#{v}>" for k,v in s["routes"].items()) or "Publication off")
            body+="\nMilestones • "+(", ".join(map(str,s["thresholds"])) or "Off")+"\n"+"\n".join(f"{k} • {v}" for k,v in s["registry"].items())
        except Exception:body="Settings unverified. Use status before another change."
        await i.followup.send(embed=card("Notifications",body),ephemeral=True,allowed_mentions=discord.AllowedMentions.none())
    @events.command(name="status",description="Review active routes, worlds and thresholds")
    async def event_status(self,i:discord.Interaction):await self.configure(i)
    @events.command(name="route",description="Enable an event for a channel, or omit the channel to disable it")
    @ac.choices(event=[ac.Choice(name=v,value=k) for k,v in EVENTS.items()])
    async def route(self,i:discord.Interaction,event:str,channel:discord.TextChannel=None):
        if channel and not permitted(channel):return await i.response.send_message("Channel unavailable.",ephemeral=True)
        await self.configure(i,"event",event,str(channel.id) if channel else None)
    @events.command(name="world",description="Classify a discovered world")
    @ac.autocomplete(world=worlds)
    async def world(self,i:discord.Interaction,world:str,role:Literal["survival","minigame","arena","technical","hidden"]):
        await self.configure(i,"world",world,role)
    @events.command(name="milestones",description="Set comma-separated population thresholds, or omit to clear")
    async def thresholds(self,i:discord.Interaction,counts:str=""):
        await self.configure(i,"thresholds","population",counts)

async def setup(bot):
    link=bot.get_cog("Chat").link
    check(link.b2 and (link.owner,link.guild)==(OWNER,GUILD))
    await bot.add_cog(Administration(bot,link),guild=discord.Object(id=GUILD))
