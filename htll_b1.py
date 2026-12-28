"""Restricted global chat. Authenticated Bridge/3 POST and single-consumer SSE."""
import asyncio, base64, hashlib, json, re, time, uuid
from datetime import datetime, timezone
import aiohttp
from htll_routes import validate_routes, allowed
from switchblade import delivery_routes, wire_instant
from switchblade_host import strict_json, PREFIX
from hytale_bridge import Target

FLAGS=("chat_enabled","discord_to_hytale","hytale_to_discord")
SCOPES={"chat.send":"relay","announcement.send":"announce","events.ack":"events",
        "capabilities.get":"control","chat.settings.get":"control","chat.settings.set":"control"}
def check(ok):
    if not ok:raise ValueError("HTLL chat contract")
def uid():return str(uuid.uuid4())
def utc(t):return datetime.fromtimestamp(t,timezone.utc).isoformat().replace("+00:00","Z")
def enc(x):return base64.urlsafe_b64encode(json.dumps(x,separators=(",",":")).encode()).decode().rstrip("=")
def route(i):return hashlib.sha256(("chat/"+str(i)).encode()).hexdigest()[:32]
def validate(s):
    check(set(s)-{"channels"}=={"schema_version","revision","features","chat_channels"})
    validate_routes(s)
    check(type(s["revision"]) is int and 0<s["revision"]<2**63 and type(s["schema_version"]) is int and s["schema_version"]==1)
    check(set(s["features"])==set(FLAGS) and all(type(x) is bool for x in s["features"].values()))
    ids=s["chat_channels"]
    check(type(ids) is list and len(set(ids))==len(ids)<=16 and
          all(re.fullmatch("[1-9][0-9]{0,19}",i) and int(i)<2**64 for i in ids))
    return s

WRITES={"smp.admit","group.member.add","group.member.remove","whitelist.member.add","whitelist.member.remove","account.ban"}
B2={**dict.fromkeys(WRITES,"admin"),**dict.fromkeys(("b2.discovery","player.resolve","player.inspect","whitelist.inspect","group.describe"),"inspect"),
    "b2.configure":"configure","b2.routes":"delivery","operation.status":"status","b2.runtime":"telemetry"}
class Link:
    def __init__(self,env):
        b=strict_json(env["HTLL_B1"].encode())
        check(set(b)=={"guild","owner","tokens","receiver","native"})
        self.guild,self.owner=int(b["guild"]),int(b["owner"])
        check(0<self.guild<2**64 and 0<self.owner<2**64 and self.guild!=self.owner)
        self.rx,self.dan=b["receiver"],b["native"]
        check((self.rx,self.dan)==("RX-B1.1","DAN-B1.1"))
        self.tokens=b["tokens"]
        self.url=env[PREFIX+"_URL"]
        check(self.url.endswith("/htll/v3") and set(self.tokens)==set(SCOPES.values()) and
              len(set(self.tokens.values()))==4)
        for token in self.tokens.values():
            check(re.fullmatch("[a-f0-9]{96}",token) and Target.from_values(self.url,token)
                  and token not in (env.get(PREFIX+"_OBSERVE_TOKEN"),env.get("AURA_HYTALE_BRIDGE_TOKEN")))
        self.b2={}
        if env.get("HTLL_B2"):
            try:
                secrets=strict_json(env["HTLL_B2"].encode())
                check(set(secrets)==set(B2.values()) and len(set(secrets.values()))==len(secrets))
                for value in secrets.values():
                    check(re.fullmatch("[a-f0-9]{96}",value) and value not in self.tokens.values()
                        and value not in (env.get(PREFIX+"_OBSERVE_TOKEN"),env.get("AURA_HYTALE_BRIDGE_TOKEN")))
                self.b2=secrets
            except Exception:pass
        self.session=None
        self.cursor=None
        self.opened=time.time()
    def http(self):
        if not self.session:
            self.session=aiohttp.ClientSession(connector=aiohttp.TCPConnector(limit=6),
                cookie_jar=aiohttp.DummyCookieJar(),trust_env=False,auto_decompress=False)
        return self.session
    async def close(self):
        if self.session:await self.session.close()
    def headers(self,scope):
        return {"Authorization":"Bearer "+(self.b2 if scope in self.b2 else self.tokens)[scope],"Accept-Encoding":"identity"}
    async def request(self,op,inputs,*,interaction=None,revision=None,generation=None,outcomes=None,oid=None,chat_mode="auto"):
        start=time.time()
        q=dict(protocol_version=3,operation=op,request_id=uid(),issued_at=utc(start),
               expires_at=utc(start+7),inputs=inputs)
        h=self.headers(B2[op] if op in B2 else SCOPES[op])
        if op in WRITES:
            check(oid and str(uuid.UUID(oid))==oid)
            q["operation_id"]=oid
        if interaction is not None:
            q["actor"]=dict(user_id=str(self.owner),guild_id=str(self.guild),interaction_id=str(interaction))
        if op in ("chat.send","announcement.send"):
            q["operation_id"]=uid()
            h.update({"X-HTLL-Guild":str(self.guild),"X-HTLL-Generation":generation,
                      "X-HTLL-Revision":str(revision)})
        if op=="chat.send":h["X-HTLL-Chat-Mode"]=chat_mode
        if op=="capabilities.get":h["X-HTLL-B1"]=self.rx
        if outcomes is not None:h["X-HTLL-Route-Outcomes"]=enc(outcomes)
        body=json.dumps(q,ensure_ascii=False,separators=(",",":")).encode()
        check(len(body)<=8192)
        h["Content-Type"]="application/json"
        async with self.http().post(self.url,data=body,headers=h,allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=4)) as response:
            check(response.status==200 and response.content_type=="application/json"
                  and response.content_length is not None and 0<response.content_length<=65536)
            doc=strict_json(await response.content.readexactly(response.content_length))
        expected={k:q[k] for k in ("protocol_version","operation","request_id","operation_id") if k in q}
        check(set(doc)==set(expected)|{"observed_at","result","error","outcome"} and
              all(doc[k]==v for k,v in expected.items()) and
              start-5<=wire_instant(doc["observed_at"]).timestamp()<=time.time()+5 and time.time()<start+7)
        if op in B2:
            if doc["outcome"]=="rejected":raise ValueError(doc["error"]["code"])
            check(type(doc["result"]) is dict and doc["outcome"] in ("verified","already_satisfied","partial","uncertain"))
            if op in WRITES:
                check(doc["result"]["operation_id"]==oid and doc["result"]["stage"]==doc["outcome"])
            return doc["result"]
        if "operation_id" in q:
            if doc["outcome"]=="accepted" and doc["result"]=={"accepted":True} and doc["error"] is None:
                return "accepted"
            if doc["outcome"] in ("rejected","conflict","unavailable") and doc["error"] and doc["result"] is None:
                return "rejected"
            return "uncertain"
        check(doc["outcome"]=="verified" and doc["error"] is None and type(doc["result"]) is dict)
        return doc["result"]
    async def state(self):
        doc=await self.request("capabilities.get",{})
        g=doc["game_generation"]
        check(doc["receiver_revision"]==self.rx and doc["restricted"] is True)
        check((g is None and doc["native_revision"] is None) or
              (doc["native_revision"]==self.dan and str(uuid.UUID(g,version=4))==g))
        validate(doc["settings"])
        check(type(doc["sequence"]) is int and doc["sequence"]>=0 and isinstance(doc["epoch"],str) and doc["epoch"])
        return doc
    async def change(self,interaction,proposed):
        result=await self.request("chat.settings.set",validate(proposed),interaction=interaction)
        check(result["settings"]==proposed)
        fresh=await self.request("chat.settings.get",{},interaction=interaction)
        check(fresh["settings"]==proposed)
    async def stream(self,state,handle):
        self.cursor=[state["epoch"],state["sequence"]]
        headers=self.headers("events")
        headers["X-HTLL-Cursor"]=enc(self.cursor)
        async with self.http().get(self.url+"/events",headers=headers,allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=None,connect=5,sock_read=45)) as r:
            check(r.status==200 and r.content_type=="text/event-stream")
            while True:
                line=await r.content.readline()
                if line==b": heartbeat\r\n":
                    check(await r.content.readline()==b"\r\n")
                    continue
                check(line==b"event: htll-event\r\n")
                data=await r.content.readline()
                check(data.startswith(b"data: ") and len(data)<=12288 and await r.content.readline()==b"\r\n")
                await handle(strict_json(data[6:]))
    async def settle(self,frame,publish):
        e,plan=frame["event"],frame["routes"]
        ep,last=self.cursor
        check(e["epoch"]==ep and e["sequence"]==last+1 and (e["type"]=="chat.global" or bool(self.b2))
              and type(plan) is dict and 0<len(plan)<=16 and type(frame["route_revision"]) is int)
        state=await self.state()
        s=state["settings"]
        check((state["epoch"],state["sequence"])==(ep,last))
        chat=e["type"]=="chat.global"
        if chat:
            mode,ids=delivery_routes(e,dict(features=s["features"],destinations=s),
                generation=e["game_generation"],epoch=ep,settled=last,now=datetime.now(timezone.utc))
            check(mode in ("eligible","suppressed","expired") and e["payload"]["message_id"]==e["event_id"])
            routes={route(i):int(i) for i in ids if allowed(s,i,"incoming",None,None)}
        else:
            check(e["audience"]=="tll_activity")
            s=await self.request("b2.routes",{})
            cid=s["routes"].get(e["type"])
            mode="eligible" if cid else "suppressed"
            routes={hashlib.sha256(f"activity/{e['type']}/{cid}".encode()).hexdigest()[:32]:int(cid)} if cid else {}
        expiry=wire_instant(e["expires_at"]).timestamp()
        at=wire_instant(e["occurred_at"]).timestamp()
        check(0<expiry-at<=(30.001 if chat else 60.001))
        async def one(key,status):
            check(status in ("eligible","suppressed","expired","uncertain"))
            if status!="eligible":return status
            if expiry<=time.time() or at<self.opened:return "expired"
            if (mode!="eligible" or key not in routes or s["revision"]!=frame["route_revision"] or
                    e["game_generation"] not in (None,state["game_generation"])):return "suppressed"
            try:
                return await publish(routes[key],e,expiry)
            except Exception:return "uncertain"
        values=await asyncio.gather(*(one(k,v) for k,v in plan.items()))
        outcomes=dict(zip(plan,values))
        disposition=next(x for x in ("uncertain","delivered","expired","suppressed") if x in values)
        ack=dict(epoch=ep,sequence=last+1,event_id=e["event_id"],destination="chat" if chat else "activity",disposition=disposition)
        proof=await self.request("events.ack",ack,outcomes=outcomes)
        check(proof["sequence"]==last+1 and proof["epoch"]==ep and proof["disposition"] in (disposition,"duplicate"))
        self.cursor=[ep,last+1]
        return outcomes
