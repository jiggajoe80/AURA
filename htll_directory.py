"""Directory results. Branch evidence and directory results are independently qualified."""
import asyncio, time, json, re, html
from datetime import datetime,timezone
from zoneinfo import ZoneInfo
from urllib.parse import urlencode
import discord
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
    versions=set(re.findall(r'"version":"(\d+\.\d+\.\d+(?:-pre(?:\.\d+)+)?)","peakPlayers":',page))
    declared=bool(re.search(r'\bpre[- ]?release\b',row["name"],re.I))
    if len(versions)==1:
        v=versions.pop()
        if "-pre." in v:return "Pre-release","reported build"
        if declared:return "Unverified","conflicting title and build"
        return "Release","reported build"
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


from switchblade_public import DIRECTORY
tools_lock=asyncio.Lock()
tools_next=0
async def tools_get(path):
    global tools_next
    async with tools_lock:
        check(tools_next-time.monotonic()<3)
        await asyncio.sleep(max(0,tools_next-time.monotonic()))
        tools_next=time.monotonic()+1.2
        r=await public_get("https://"+DIRECTORY+path,DATA_CAP)
        if r.status==429:tools_next=time.monotonic()+max(60,int(r.headers.get("retry-after","60")))
        check(r.status==200 and "text/html" in r.headers.get("content-type",""))
        return r.body.decode("utf8")

def table(page,branch,n):
    check('patchline:"'+branch.lower()+'"' in page)
    paging=re.search(r'total:(\d+),featuredTotal:\d+,totalTracked:\d+,page:(\d+),pageSize:(\d+)',page)
    check(paging and int(paging[2])==n)
    rows=[]
    def plain(chunk):
        return " ".join(html.unescape(re.sub("<[^>]*>"," ",chunk)).split())
    for tr in re.findall(r"<tr\b[^>]*>(.*?)</tr>",page,re.S):
        fields=re.findall(r"<td\b[^>]*>(.*?)</td>",tr,re.S)
        if not fields:continue
        check(len(fields)==7)
        match=re.search(r'href="/servers/([a-f0-9-]{36})"[^>]*>(.*?)</a>',fields[1])
        check(match)
        name=plain(match[2])
        address=plain(fields[2]).strip().lower()
        check(name and address)
        region=plain(fields[4])
        row=dict(uid=match[1],name=name,address=address,branch=branch,basis="directory",
             tags=[plain(fields[3])],area=region,observed=datetime.now(timezone.utc).isoformat())
        for field,key in zip(fields[-2:],("likes","favorites")):
            count=plain(field).replace(",","")
            if count.isdigit():row[key]=int(count)
        rows.append(row)
    check(rows or int(paging[1])==0 or n>1)
    return rows,int(paging[1])>n*int(paging[3])

async def details(row):
    try:
        page=await tools_get("/servers/"+row["uid"])
        check('id:"'+row["uid"]+'"' in page)
        stamp=re.search(r'lastDataPointAt:"([^"]+)"',page)
        if stamp:row["stamp"]=eastern(stamp[1])
        m=re.search(r'hytaleCreatedAt:"[^"]+",description:("(?:[^"\\]|\\.)*")',page)
        if m:return clean(json.loads(m[1].replace("\\x3C","\\u003C")))[:800]
    except Exception:pass
    return None

def endpoint(row):
    host=row["address"].lower().strip().rstrip(".")
    if ":" not in host:host+=":"+str(row.get("port") or 5520)
    return host

class Results(discord.ui.View):
    def __init__(self,product,user,search="",tag=None,region=None,sort="rating",branch="All"):
        super().__init__(timeout=180)
        self.product,self.user=product,user
        self.private=product.prefs.get("servers")["private"]
        self.index=0
        self.items=[]
        self.more=True
        self.page=0
        self.toolpages={key:1 for key in ("Release","Pre-release") if branch in ("All",key)}
        self.one_more=True
        self.targets={}
        self.branch=branch
        self.seen=set()
        self.partial=False
        self.probe=0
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
        if region:
            check(re.fullmatch("[a-z]{2}",region.lower()))
            self.args.update(country=region.lower())

    async def fetch(self):
        self.partial=False
        fresh=[]
        good=False
        if "country" in self.args:
            self.toolpages.clear()
        for branch,n in list(self.toolpages.items()):
            try:
                args={} if branch=="Release" else dict(patchline=branch.lower())
                if n>1:args["page"]=n
                if self.search:args["q"]=self.args["q"]
                rows,more=table(await tools_get("/servers"+("?"+urlencode(args) if args else "")),branch,n)
                good=True
                if more:self.toolpages[branch]+=1
                else:del self.toolpages[branch]
                for row in rows:
                    if "tag" in self.args and self.args["tag"] not in row["tags"][0].lower():continue
                    key=endpoint(row)
                    if key in self.targets:
                        existing=self.targets[key]
                        if "uid" not in existing:existing.update(row)
                        elif existing["branch"]!=branch:existing["branch"]="Release + Pre-release"
                        continue
                    self.targets[key]=row
                    fresh.append(row)
            except Exception:
                self.partial=True
                del self.toolpages[branch]
        if self.one_more:
            try:
                args=dict(self.args,page=self.page+1)
                pre=self.branch=="Pre-release" and not self.search and self.probe<3
                if pre:args.update(q=("pre-release","prerelease","pre release")[self.probe],page=1)
                data=json.loads(await get("/api/v1/servers?"+urlencode(args)))
                paging=data["pagination"]
                check(paging["page"]==args["page"] and type(paging["hasMore"]) is bool and len(data["servers"])<=5)
                good=True
                for row in data["servers"]:
                    check(re.fullmatch("[a-zA-Z0-9_-]{1,100}",row["slug"]) and row["name"].strip())
                    check("country" not in self.args or row["country"]==self.args["country"])
                    check("tag" not in self.args or self.args["tag"] in row["tags"])
                    if row["slug"] in self.seen:continue
                    self.seen.add(row["slug"])
                    key=endpoint(row)
                    row["observed"]=datetime.now(timezone.utc).isoformat()
                    if key in self.targets:
                        dest=self.targets[key]
                        for k in ("playersOnline","playersMax","country","lastPingAt","slug"):
                            if k in row:dest[k]=row[k]
                        dest["tags"]=list(dict.fromkeys(dest["tags"]+row["tags"]))
                        continue
                    if self.branch!="All":
                        row["blurb"]=await listing(row)
                        if row.get("branch")!=self.branch:continue
                    self.targets[key]=row
                    fresh.append(row)
                if pre:self.probe+=1
                else:self.page+=1
                self.one_more=pre or (paging["hasMore"] and self.page<10000)
            except Exception:
                self.partial=True
                self.one_more=False
        check(good)
        if self.args["sort"]=="players":
            fresh.sort(key=lambda r:r.get("playersOnline") if type(r.get("playersOnline")) is int else -1,reverse=True)
        self.items.extend(fresh)
        self.more=bool(self.toolpages) or self.one_more
    async def render(self,index):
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
        if "blurb" not in row:
            if "uid" in row:
                row["blurb"]=await details(row)
                if not row.get("slug"):
                    try:
                        data=json.loads(await get("/api/v1/servers?"+urlencode(dict(q=row["name"][:100],limit=5))))
                        match=next(r for r in data["servers"] if endpoint(r)==endpoint(row))
                        for k in ("playersOnline","playersMax","lastPingAt","country"):row[k]=match.get(k)
                    except Exception:pass
            else:row["blurb"]=await listing(row)
        def number(k):
            v=row.get(k)
            return str(v) if type(v) is int and v>=0 else "—"
        tags=" · ".join(clean(t) for t in row.get("tags") or [])[:450]
        lines=[tags or "Tags unavailable",clean(row.get("area") or (row.get("country") or "Region unknown").upper())+f"   |   Branch · {row.get('branch','Unverified')} ({row.get('basis','unknown')})",
               "**Players**  "+number("playersOnline")+" / "+number("playersMax")]
        for key in ("likes","favorites"):
            if number(key)!="—":lines.append(key.title()+" · "+number(key))
        if row.get("stamp"):lines.append("Directory sample · "+row["stamp"])
        if self.partial:lines.append("One directory could not be verified")
        if row.get("observed"):lines.append("Observed · "+eastern(row["observed"]))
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





