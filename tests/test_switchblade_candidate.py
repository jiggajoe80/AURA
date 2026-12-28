import asyncio
import copy
import json
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4
from switchblade import *
from switchblade_local import LocalPreferences
from switchblade_public import PublicIntelligence
import legacy_host
from cogs.switchblade_candidate import SwitchbladeCandidate

# These two package inputs are explicitly bound by SB-10/Inputs.sha256.
INPUTS = Path(__file__).parent/"switchblade_inputs"
V = json.loads((INPUTS/"Vectors.json").read_text())
CASES = json.loads((INPUTS/"Gate1.Cases.json").read_text())


class Candidate(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.p = copy.deepcopy(V["initial"])
        self.store = LocalPreferences(":memory:", self.p)
        self.addCleanup(self.store.close)
        self.pref = Preferences(self.store)

    def test_owner_settings_and_conflict(self):
        with self.assertRaises(PermissionError):
            self.pref.change(0,GUILD,1,visibility="private")
        v = self.pref.change(OWNER,GUILD,1,visibility="private",route=("chat_channels","123",True))
        self.assertEqual(Preferences(self.store).read(), v)
        with self.assertRaises(ValueError):
            self.pref.change(OWNER,GUILD,1,visibility="public")
        with self.assertRaises(ValueError):
            self.pref.change(OWNER,GUILD,2,route=("activity","bad",True))
        self.assertEqual(self.pref.read()["revision"],2)

    async def test_shared_freshness(self):
        g=V["snapshot_result"]["generation"]; at=V["snapshot_result"]["observed_at"]
        cell=dict(generation=g,observed_at=at,source="fixture",scope="TLL")
        fixture=dict(generation=g,population=dict(cell,value=3,complete=True),
                     capacity=dict(cell,value=25,kind="effective"))
        now=[0]; fetch=AsyncMock(return_value=fixture)
        shared=SharedSnapshot(fetch,lambda:now[0])
        await asyncio.gather(*(shared.get() for _ in range(100)))
        for age in (20,21,45,46,59):
            now[0]=age
            snap=await shared.get()
            s=community(snap,g,instant(at)+timedelta(seconds=now[0]),self.p)
            self.assertEqual(s["population"],3)
            self.assertEqual(s["population_age"],age)
            self.assertEqual(s["capacity"],25)
        self.assertEqual(fetch.await_count,1)
        now[0]=60
        await shared.get()
        self.assertEqual(fetch.await_count,2)

    async def test_uncertain_and_disabled(self):
        caps=copy.deepcopy(V["capability_result"]); gen=caps["game_generation"]
        send=AsyncMock(side_effect=TimeoutError); op="smp.admit"; oid=str(uuid4())
        self.p["features"]["administration"]=True
        async def request():
            return await restricted_request(send,self.p,caps,gen,OWNER,GUILD,42,op,V["admit"]["inputs"],oid)
        with self.assertRaises(ValueError): await request()
        send.assert_not_awaited()
        next(f for f in caps["features"] if f["name"]==op)["state"]="available"
        self.assertEqual((await request())["outcome"],"uncertain")
        send.assert_awaited_once()

    async def test_partial_public_and_ui(self):
        async def get(q): return {"username":"Example","observed_at":"fixture"}
        providers=PublicIntelligence({"PlayerDB":get,"HyTags":AsyncMock(side_effect=TimeoutError)})
        self.p["features"]["public_intelligence"]=True
        from types import SimpleNamespace
        svc=SimpleNamespace(public=providers,preferences=SimpleNamespace(read=lambda:self.p))
        cog=SwitchbladeCandidate(svc)
        interaction=SimpleNamespace(guild_id=GUILD,response=AsyncMock(),followup=AsyncMock())
        await cog.lookup.callback(cog, interaction,"Example",False)
        fields=interaction.followup.send.await_args.kwargs["embed"].fields
        self.assertIn("Example",fields[0].value)
        self.assertEqual(fields[1].value,"Unavailable")

    def test_chat_and_event(self):
        self.p["features"].update(chat_enabled=True,discord_to_hytale=True,activity_reporting=True)
        self.p["destinations"].update(chat_channels=["123"],activity=["123","456"])
        args=dict(guild=GUILD,channel=123,message=1,sender=2,display="Alice",text="Hi")
        self.assertIsNone(discord_chat(self.p,bot=True,**args))
        self.assertEqual(discord_chat(self.p,**args)["origin"],"discord")
        e=V["event"]; self.p["reporting"]["categories"]=[e["type"]]
        args=dict(generation=e["game_generation"],epoch=e["epoch"],now=instant(e["occurred_at"]))
        self.assertEqual(delivery_routes(e,self.p,settled=e["sequence"]-1,**args),("eligible",["123","456"]))
        self.assertEqual(delivery_routes(e,self.p,settled=e["sequence"],**args),("settled",[]))
        self.assertEqual(delivery_routes(e,self.p,settled=e["sequence"]-2,**args),("gap",[]))
