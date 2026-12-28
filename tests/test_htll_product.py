import base64,json,time,unittest,os
from types import SimpleNamespace
from unittest.mock import patch,AsyncMock
import discord
from discord.http import HTTPClient
from cogs.htll_product import FEATURES, RETIRED, Preferences, Stale, summarize, activity, card, TLL_GUILD_ID, OWNER_ID
from htll_b1 import utc
import main

class Store:
    data=None
    def available(self):return True
    def public_lookup(self,guild):return {"visibility":"public"}
    async def request(self,method,*,feature_file,payload=None):
        assert feature_file
        if method=="PUT":
            assert payload.get("sha")==("a"*40 if self.data else None)
            self.data=payload["content"]
            return 200,None,b""
        if not self.data:return 404,None,b""
        return 200,None,json.dumps(dict(content=self.data,sha="a"*40))

class ProductTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot=main.AuraBot()
        await self.bot.__aenter__()
        self.bot.settings=Store()
        self.bot._connection.application_id=123
        self.guild=discord.Object(id=TLL_GUILD_ID)
        with patch.dict(os.environ,{"HTLL_B1":json.dumps(dict(guild=TLL_GUILD_ID,owner=OWNER_ID))},clear=True):
            await self.bot.load_extension("cogs.hytale")
            await self.bot.load_extension("cogs.htll_product")
        self.product=self.bot.htll_product
        self.registry={}
        self.writes=0
        async def put(app,guild,*,payload):
            name=payload["name"]
            self.writes+=1
            self.registry[name]=dict(payload,application_id=str(app),guild_id=str(guild),
                id=self.registry.get(name,{}).get("id",str(100+self.writes)))
            return self.registry[name]
        async def remove(app,guild,command_id):
            del self.registry[next(k for k,v in self.registry.items() if int(v["id"])==command_id)]
        for key in [*RETIRED,"htll-admin","htll-chat","htll-events"]:
            await put(123,TLL_GUILD_ID,payload=dict(name=key,type=1))
        for name,fn in [("get_global_commands",AsyncMock(return_value=[])),
                       ("get_guild_commands",AsyncMock(side_effect=lambda *a:list(self.registry.values()))),
                       ("upsert_guild_command",put),("delete_guild_command",remove)]:
            self.enterContext(patch.object(self.bot.http,name,fn))
        await self.product.on_ready()
        self.assertTrue(self.product.available)
    async def asyncTearDown(self):
        await self.bot.close()
    async def test_reconcile(self):
        self.assertEqual(set(self.registry),{("htll-say" if k=="reply" else "htll-"+k) for k in [*FEATURES,"visibility","chat","admin","events"]})
        count=self.writes
        await self.product.reconcile(True)
        self.assertEqual(count,self.writes)
        self.assertFalse(any(c.name.startswith(("sb-","htll-")) for c in self.bot.tree.get_commands()))
        self.assertTrue(self.registry["htll-visibility"]["options"][0]["autocomplete"])
    async def test_in_place_say_rename(self):
        old = self.registry.pop("htll-say")
        self.registry["htll-reply"] = dict(old, name="htll-reply")

        async def edit(app, guild, command_id, payload):
            self.assertEqual(command_id, int(old["id"]))
            self.assertEqual(payload, {"name": "htll-say"})
            self.registry["htll-say"] = dict(self.registry.pop("htll-reply"), **payload)
            return self.registry["htll-say"]

        self.bot.http.edit_guild_command = AsyncMock(side_effect=edit)
        await self.product.reconcile(retire=True)
        self.assertNotIn("htll-reply", self.registry)
        self.assertEqual(self.registry["htll-say"], old)
        await self.product.reconcile(retire=True)
        self.bot.http.edit_guild_command.assert_awaited_once()

    async def test_access(self):
        p=self.product
        for key in FEATURES:
            self.assertTrue(p.permitted(key,OWNER_ID))
            self.assertFalse(p.permitted(key,3))
            self.assertFalse(p.prefs.get(key)["private"])
        await p.prefs.update("profile","private","members")
        await p.reconcile()
        self.assertIsNone(self.registry["htll-profile"]["default_member_permissions"])
        self.assertTrue(p.permitted("profile",3))
        self.assertIn("/htll-profile",str(p.guide_card(3).to_dict()))
        self.assertNotIn("/htll-admin",str(p.guide_card(OWNER_ID).to_dict()))
        fresh=Preferences(self.bot.settings,TLL_GUILD_ID)
        await fresh.update()
        self.assertTrue(fresh.get("profile")["private"])
        self.assertFalse(fresh.get("community")["private"])
        await p.prefs.update("profile",access="off")
        self.assertNotIn("/htll-profile",str(p.guide_card(OWNER_ID).to_dict()))
        self.assertFalse(p.permitted("profile",OWNER_ID))
    async def test_activity(self):
        view=dict(count=0,capacity=100,at=utc(time.time()),worlds={"x":dict(count=0,spectators=0,role="survival")})
        self.assertIn("0.0%",activity(card("HTLL"),view).description)
        view["count"]=3
        view["worlds"]["x"].update(count=3,spectators=1)
        self.assertIn("2 playing",activity(card("HTLL"),view).fields[0].value)
        view["worlds"]=None
        self.assertIsNone(summarize(view))
        view["at"]=utc(time.time()-20)
        with self.assertRaises(Stale):summarize(view)
    async def test_privacy(self):
        p=self.product
        i=SimpleNamespace(channel_id=1,guild_id=TLL_GUILD_ID,user=SimpleNamespace(id=3,bot=False),response=AsyncMock(),followup=AsyncMock())
        await p.run(i,"guide")
        i.response.send_message.assert_awaited_once()
        await p.prefs.update("guide","private","members")
        await p.run(i,"guide")
        self.assertTrue(i.followup.send.await_args.kwargs["ephemeral"])
        async def changed(*args,**kw):
            await p.prefs.update("guide","public")
            return {"content":"sensitive"}
        with patch.object(p,"present",changed):await p.run(i,"guide")
        self.assertNotIn("sensitive",str(i.followup.send.await_args))

