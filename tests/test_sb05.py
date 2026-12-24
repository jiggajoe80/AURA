import copy
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from cogs.switchblade_qualification import PrivateQualification
from switchblade import GUILD, OWNER, restricted_request
from switchblade_public import PublicAdapter, PublicIntelligence, PublicResponse, documented_route
from test_switchblade_candidate import V

AT=datetime(2026,12,24,19,tzinfo=timezone.utc)
UID="12345678-1234-4234-8234-123456789abc"


class MatchedQualification(unittest.IsolatedAsyncioTestCase):
    async def test_private_owner_and_channel_enforced(self):
        public=SimpleNamespace(lookup=AsyncMock(return_value=[]))
        cog=PrivateQualification(public,777)
        def interaction(actor,channel,guild=GUILD):
            return SimpleNamespace(user=SimpleNamespace(id=actor),guild_id=guild,channel_id=channel,
                                   response=AsyncMock(),followup=AsyncMock())
        for case in (interaction(1,777),interaction(OWNER,778),interaction(OWNER,777,guild=1)):
            await cog.qualify.callback(cog,case,"Example")
            case.response.send_message.assert_awaited_once()
            case.followup.send.assert_not_awaited()
        public.lookup.assert_not_awaited()
        exact=interaction(OWNER,777)
        await cog.qualify.callback(cog,exact,"Example",directory=True,page=2,tag="survival")
        exact.response.defer.assert_awaited_once_with(ephemeral=True)
        self.assertTrue(exact.followup.send.await_args.kwargs["ephemeral"])
        public.lookup.assert_awaited_once_with("Example",directory=True,visual=False,view=None,page=2,tag="survival")

    async def test_private_qualification_boot_keeps_b_dormant(self):
        import discord
        import main
        async with main.AuraBot() as bot:
            bot.switchblade_private_qualification=(SimpleNamespace(lookup=AsyncMock()),777)
            with patch.object(bot.settings,"refresh",AsyncMock()),patch.object(main.settings_refresh,"start"):
                await bot.setup_hook()
            scope=bot.tree.get_commands(guild=discord.Object(id=GUILD))
            names={c.name for c in scope}
            self.assertTrue({"sb-qualify","htll-ping","htll-status"}<=names)
            self.assertTrue({"sb-operation","sb-community","sb-control","sb-lookup"}.isdisjoint(names))
            self.assertEqual(len(bot.tree.get_commands()),23)

    async def test_directory_projection_uses_observed_camel_case_and_time(self):
        body=b'{"pagination":{"page":2,"hasMore":true},"servers":[{"name":"Fixture A","playersOnline":null,"lastPingAt":"2026-12-24T18:59:00Z"},{"name":"Fixture B","playersOnline":0,"lastPingAt":"2026-12-24T18:59:05Z"}]}'
        get=AsyncMock(return_value=PublicResponse(200,{"content-type":"application/json"},body))
        public=PublicIntelligence({"HytaleONE":PublicAdapter("HytaleONE",get,now=lambda:AT)})
        values=(await public.lookup("Example",directory=True,page=2,tag="survival"))[0]["fields"]["servers"]
        self.assertIn("count unavailable",values[0])
        self.assertIn("Fixture B · 0 · as of 2026-12-24 18:59 UTC",values[1])
        self.assertIn("page=2&tag=survival",get.await_args.args[0])

    async def test_documented_body_cape_cosmetic_and_viewer(self):
        png=bytes.fromhex("89504e470d0a1a0a0000000d494844520000001000000010")+bytes(9)
        for variant in ("body","cape","cosmetic","viewer"):
            async def get(url,cap):
                self.assertTrue(documented_route(url,cap))
                return PublicResponse(200,{"content-type":"text/html"},b"<!DOCTYPE html><html>fixture</html>") if variant=="viewer" else PublicResponse(200,{"content-type":"image/png"},png)
            service=PublicIntelligence({"Hyvatar":PublicAdapter("Hyvatar",get,now=lambda:AT)})
            row=(await service.lookup("NPC",visual=True,view=variant))[0]
            self.assertIn("viewer" if variant=="viewer" else "preview",row["fields"])
        self.assertFalse(documented_route("https://hyvatar.io/render/glb/NPC?download=true",262144))

    async def test_matched_native_identity_correlation_and_no_public_fallback(self):
        prefs=copy.deepcopy(V["initial"]);prefs["features"]["administration"]=True
        caps={"game_generation":"fixture-g1","protocols":[3],"features":[{"name":"player.resolve","state":"available","version":1}]}
        row={"uuid":UID,"username":"Example","authority":"native_session","connection":"online"}
        for identity,expected in ((row,"verified"),(dict(row,connection="offline"),"unavailable"),(dict(row,authority="PlayerDB"),"unavailable"),(dict(row,username="Other"),"unavailable")):
            async def port(q):
                return dict(protocol_version=3,operation=q["operation"],request_id=q["request_id"],observed_at="2026-12-24T19:00:00Z",outcome="verified",result=identity,error=None)
            result=await restricted_request(port,prefs,caps,"fixture-g1",OWNER,GUILD,1,"player.resolve",{"username":"example"},now=AT)
            self.assertEqual(result["outcome"],expected)
