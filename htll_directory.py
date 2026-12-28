"""Directory results. Branch evidence and directory results are independently qualified."""
import asyncio, time, json, re, html
from datetime import datetime,timezone
from zoneinfo import ZoneInfo
from urllib.parse import urlencode
import discord
from htll_sources_local import DISCOVER,DISCOVER_DATE
from switchblade_public import public_get,HOSTS,DATA_CAP

origin="https://"+HOSTS["HytaleONE"]
lock=asyncio.Lock()
next_time=0
def check(ok):
    if not ok:raise ValueError("listing unavailable")
def clean(x):
    return discord.utils.escape_markdown(discord.utils.escape_mentions(" ".join(x.split()).replace("<","‹").replace(">","›")))
async def get(path):
    global next_time
    async with lock:
        check(next_time-time.monotonic()<2)
        await asyncio.sleep(max(0,next_time-time.monotonic()))
        next_time=time.monotonic()+1.2
        response=await public_get(origin+path,DATA_CAP)
        if response.status==429:
            retry=response.headers.get("retry-after","60")
            next_time=time.monotonic()+max(60,int(retry) if retry.isdigit() else 60)
        check(response.status==200)
        return response.body.decode("utf8")

def classify(row,page):
    versions=set(re.findall(r'"version":"(\d+\.\d+\.\d+(?:-pre\.\d+)?)","peakPlayers":',page))
    declared=bool(re.search(r'\bpre[- ]?release\b',row["name"],re.I))
    if len(versions)==1:
        v=versions.pop()
        if "-pre." in v:return "Pre-release","build label"
        if declared:return "Unverified","conflicting title and build"
        return "Release","build label"
    if declared:return "Pre-release","advertised only"
    return "Unverified","no branch evidence"

async def listing(row):
    try:
        page=await get("/server/"+row["slug"])
        m=re.search(r'<h1[^>]*>([^<]+)</h1>\s*<p[^>]*>([^<]+)</p>',page)
        check(m and html.unescape(m[1]).strip()==row["name"].strip())
        row["branch"],row["basis"]=classify(row,page)
        return clean(html.unescape(m[2]))[:800]
    except Exception:return None

def eastern(stamp):
    dt=datetime.fromisoformat(stamp)
    check(dt.tzinfo and dt.timestamp()<=time.time()+5)
    return dt.astimezone(ZoneInfo("America/New_York")).strftime("%b %d, %Y · %I:%M %p %Z")

class Results(discord.ui.View):
    def __init__(self,product,user,search="",tag=None,region=None,sort="rating",branch="All"):
        super().__init__(timeout=180)
        self.product,self.user=product,user
        self.private=product.prefs.get("servers")["private"]
        self.index=0
        self.items=[]
        self.more=True
        self.page=0
        self.branch=branch
        self.seen=set()
        self.partial=False
        self.home_checked=False
        self.search=search.strip().lower()
        self.guard=asyncio.Lock()
        self.args=dict(limit=5,sort=sort)
        check(sort in ("rating","players","newest"))
        if search:
            check(re.fullmatch(r"[\w .-]{1,100}",search))
            self.args.update(q=search)
        if tag:
            check(re.fullmatch("[a-z0-9-]{1,32}",tag))
            self.args.update(tag=tag)
        self.area=None
        if region and region.casefold() in {"na east","na west","south america","europe central","europe east","europe west"}:
            self.area=region.casefold()
        elif region:
            check(re.fullmatch("[a-z]{2}",region.lower()))
            self.args.update(country=region.lower())
    async def home(self):
        from hytale_bridge import Operation
        from htll_sources_local import COMMUNITY
        if self.area and self.area not in [t.casefold() for t in COMMUNITY["tags"]]:return None
        if "country" in self.args or ("tag" in self.args and self.args["tag"] not in COMMUNITY["tags"]):return None
        if not any(self.search in name.lower() for name in [COMMUNITY["name"],*COMMUNITY["aliases"]]):return None
        cog=self.product.bot.get_cog("Hytale")
        try:
            view=await self.product.native()
            if not view:raise ValueError("no observation")
            branch,basis=COMMUNITY["branch"],"owner-confirmed"
            try:
                runtime=await cog._safe_query(Operation.SNAPSHOT)
                build=runtime.snapshot.fields["version"]
                if re.fullmatch(r"\d+\.\d+\.\d+(-pre\.\d+)?",build):
                    branch="Pre-release" if "-pre." in build else "Release"
                    basis="running build"
            except Exception:pass
            if self.branch not in ("All",branch):return None
            return dict(name=COMMUNITY["name"],slug="local:community",branch=branch,basis=basis,
                observed=view["at"],playersOnline=view["count"],playersMax=view["capacity"],
                blurb=COMMUNITY["blurb"],tags=COMMUNITY["tags"],likes=COMMUNITY["likes"],favorites=COMMUNITY["favorites"],snapshot=True)
        except Exception:
            if self.branch in ("All",COMMUNITY["branch"]):
                return dict(COMMUNITY,snapshot=True,basis="Discover snapshot")
            return None

    async def fetch(self):
        candidate=None
        if not self.home_checked:
            self.home_checked=True
            candidate=await self.home()
            if "country" not in self.args and self.branch!="Release":
                for row in DISCOVER:
                    if row["slug"]=="local:community":continue
                    if self.area and self.area not in [t.casefold() for t in row["tags"]]:continue
                    if self.search not in row["name"].lower() or ("tag" in self.args and self.args["tag"] not in row["tags"]):continue
                    self.items.append(dict(row,basis="Discover snapshot",snapshot=True))
        try:
            if self.area:self.more=False
            else:await self.external()
        except Exception:
            self.partial=True
            self.more=False
            if not candidate and not self.items:raise
        if candidate and not any(x["name"].casefold()==candidate["name"].casefold() for x in self.items):
            self.items.append(candidate)
        if self.page==1:
            self.items.sort(key=lambda r:bool(r.get("snapshot")))
            if self.args["sort"]=="players":self.items.sort(key=lambda r:r.get("playersOnline") if type(r.get("playersOnline")) is int else -1,reverse=True)

    async def external(self):
        args=dict(self.args,page=self.page+1)
        pre=self.branch=="Pre-release" and not self.search
        if pre:
            args.update(q=("pre-release","prerelease","pre release")[self.page],page=1)
        q=urlencode(args)
        data=json.loads(await get("/api/v1/servers?"+q))
        paging=data["pagination"]
        check(paging["page"]==args["page"] and type(paging["hasMore"]) is bool and len(data["servers"])<=5)
        seen=self.seen
        fresh=[]
        for row in data["servers"]:
            check(re.fullmatch("[a-zA-Z0-9_-]{1,100}",row["slug"]) and row["name"].strip())
            check("country" not in self.args or row["country"]==self.args["country"])
            check("tag" not in self.args or self.args["tag"] in row["tags"])
            if row["slug"] not in seen:
                row["observed"]=datetime.now(timezone.utc).isoformat()
                seen.add(row["slug"])
                if any(r.get("snapshot") and r["name"].casefold()==row["name"].casefold() for r in self.items):continue
                if self.branch!="All":
                    row["blurb"]=await listing(row)
                    if row.get("branch")!=self.branch:continue
                fresh.append(row)
        self.items.extend(fresh)
        self.page+=1
        self.more=self.page<3 if pre else paging["hasMore"] and self.page<10000
    async def render(self,index):
        for _ in range(1):
            if index>=len(self.items) and self.more:await self.fetch()
        if index>=len(self.items):
            self.index=len(self.items)
            self.previous.disabled=not self.items
            self.next.disabled=not self.more
            msg="No more matches in this batch." if self.more else "No further matching listings."
            if self.partial:msg="Directory temporarily unavailable."
            return discord.Embed(title="HTLL Servers 🍀",description=msg+" Branch coverage is partial."+(" Choose Next to continue." if self.more else ""),colour=0x276749)
        check(0<=index<len(self.items))
        row=self.items[index]
        if "blurb" not in row:row["blurb"]=await listing(row)
        def number(k):
            v=row.get(k)
            return str(v) if type(v) is int and v>=0 else "—"
        tags=" · ".join(clean(t) for t in row.get("tags") or [])[:450]
        lines=[tags or "Tags unavailable","Country · "+clean((row.get("country") or "—").upper())+f"   |   Branch · {row.get('branch','Unverified')} ({row.get('basis','unknown')})",
               "**Players**  "+number("playersOnline")+" / "+number("playersMax")]
        if row.get("snapshot"):lines.append("Discover snapshot · "+DISCOVER_DATE)
        for key in ("likes","favorites"):
            if number(key)!="—":lines.append(key.title()+" · "+number(key))
        if self.partial:lines.append("External directory unavailable")
        if row.get("observed"):lines.append("Players observed · "+eastern(row["observed"]))
        if row.get("lastPingAt"):lines.append("Last server check · "+eastern(row["lastPingAt"]))
        lines.extend(["━━━━━━━━━━━━━━━━━━",row["blurb"] or "Description unavailable."])
        embed=discord.Embed(title=clean(row["name"])[:240],description="\n".join(lines),colour=0x276749)
        embed.set_footer(text=f"A.U.R.A. × HTLL  ·  Result {index+1}  ·  Partial directory coverage")
        self.index=index
        self.previous.disabled=index==0
        self.next.disabled=index+1==len(self.items) and not self.more
        return embed
    async def move(self,i,delta):
        def ok():
            return (i.user.id==self.user and i.guild_id==self.product.guild and self.product.permitted("servers",self.user)
                    and self.private==self.product.prefs.get("servers")["private"] and self.guard.locked()==False)
        if not ok():
            return await i.response.send_message("Run your own search or wait for the current result.",ephemeral=True)
        async with self.guard:
            await i.response.defer()
            before=self.index
            try:
                embed=await self.render(min(before+delta,len(self.items)))
                check(self.product.permitted("servers",self.user) and self.private==self.product.prefs.get("servers")["private"])
                await i.edit_original_response(embed=embed,view=self,allowed_mentions=discord.AllowedMentions.none())
            except Exception:
                self.index=before
                await i.followup.send("Result unavailable. Try a fresh search.",ephemeral=True)
    @discord.ui.button(label="Previous",style=discord.ButtonStyle.secondary)
    async def previous(self,i,b):await self.move(i,-1)
    @discord.ui.button(label="Next",style=discord.ButtonStyle.primary)
    async def next(self,i,b):await self.move(i,1)




