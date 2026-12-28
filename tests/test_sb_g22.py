import asyncio
import copy
import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import legacy_host
from cogs.switchblade_candidate import SwitchbladeCandidate
from switchblade import GUILD, OWNER, Preferences, as_wire_utc, community, delivery_routes, instant, restricted_request
from switchblade_fixture import FixtureJournal
from switchblade_local import LocalPreferences
from switchblade_public import PublicAdapter, PublicIntelligence, PublicResponse
from switchblade_receiver import Bridge3Port
from switchblade_services import CandidateServices
from test_switchblade_candidate import INPUTS, V

FX = json.loads((INPUTS/"G22.Fixtures.json").read_text())["cases"]
AT = datetime(2026,12,24,15,tzinfo=timezone.utc)
GEN = "gen-fixture-01"
UID = "12345678-1234-4234-8234-123456789abc"


def response(body, *, status=200, media="application/json", **headers):
    return PublicResponse(status, {"content-type":media, **headers}, json.dumps(body).encode())


class DetachedQualification(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = LocalPreferences(":memory:",copy.deepcopy(V["initial"]))
        self.addCleanup(self.store.close)
        self.pref = Preferences(self.store)
        self.doc = self.pref.read()

    async def test_disabled_composition_has_no_default_provider_or_receiver(self):
        get=AsyncMock()
        svc=CandidateServices(self.pref,self.store,public_get=get)
        self.assertEqual(await svc.public.lookup("Example",visual=False),[])
        self.assertEqual(await svc.consume_event({},authenticated=False),"unavailable")
        get.assert_not_awaited()
        self.assertFalse(any(svc.preferences.read()["features"].values()))

    async def test_identity_coalesces_and_requires_match(self):
        clock=[0.]
        get=AsyncMock(return_value=response({"success":True,"data":{"player":{"username":"Example","id":UID}}},
                                            **{"cache-control":"public,max-age=120"}))
        adapter=PublicAdapter("PlayerDB",get,clock=lambda:clock[0],now=lambda:AT)
        app=PublicIntelligence({"PlayerDB":adapter})
        rows=await asyncio.gather(*(app.lookup("Example",visual=False) for _ in range(10)))
        self.assertEqual(get.await_count,1)
        self.assertEqual(rows[0][0]["fields"],dict(username="Example",uuid=UID))
        self.assertEqual((await app.lookup("example",visual=False))[0]["fields"]["uuid"], UID)
        clock[0]=121
        self.assertEqual((await app.lookup("Other",visual=False))[0]["state"],"unavailable")
        get.assert_awaited_with("https://playerdb.co/api/player/hytale/Other",262144)

    async def test_directory_quota_and_no_cache_assumption(self):
        clock=[0.]
        get=AsyncMock(side_effect=[
            response({},status=429,**{"retry-after":"120"}),
            response({"servers":[{"name":"Fixture A","playersOnline":None},{"name":"Fixture B","playersOnline":0}]}),
        ])
        adapter=PublicAdapter("HytaleONE",get,clock=lambda:clock[0],now=lambda:AT)
        public=PublicIntelligence({"HytaleONE":adapter})
        self.assertEqual((await public.lookup("rpg",directory=True))[0]["state"],"unavailable")
        clock[0]=119
        await public.lookup("rpg",directory=True)
        self.assertEqual(get.await_count,1)
        clock[0]=120
        listings=(await public.lookup("rpg",directory=True))[0]["fields"]["servers"]
        self.assertEqual(listings,["Fixture A · player count unavailable","Fixture B · 0"])
        clock[0]=131
        get.side_effect=None
        get.return_value=response({},status=403)
        await public.lookup("rpg",directory=True)
        clock[0]=300
        await public.lookup("rpg",directory=True)
        self.assertEqual(get.await_count,3)

    async def test_render_is_on_demand_and_never_proves_player_identity(self):
        png=bytes.fromhex("89504e470d0a1a0a0000000d494844520000001000000010")+bytes(9)
        visual=AsyncMock(return_value=PublicResponse(200,{"content-type":"image/png"},png))
        lookup=AsyncMock(return_value=response({"success":True,"data":{"player":{"username":"Example","id":UID}}}))
        public=PublicIntelligence(dict(PlayerDB=PublicAdapter("PlayerDB",lookup),Hyvatar=PublicAdapter("Hyvatar",visual)))
        self.assertEqual(len(await public.lookup("Example",visual=False)),1)
        visual.assert_not_awaited()
        fields=(await public.lookup("Example",visual=True))[0]["fields"]
        self.assertEqual(fields,{"preview":"https://hyvatar.io/render/Example"})
        lookup.assert_awaited_once()

    async def test_private_lookup_and_corrupt_preferences_fail_closed(self):
        self.pref.change(OWNER,GUILD,1,feature="public_intelligence",enabled=True,visibility="private")
        svc=CandidateServices(self.pref,self.store)
        cog=SwitchbladeCandidate(svc)
        interaction=SimpleNamespace(guild_id=GUILD,response=AsyncMock(),followup=AsyncMock())
        await cog.lookup.callback(cog,interaction,"Example")
        interaction.response.defer.assert_awaited_once_with(ephemeral=True)
        self.assertIn("No qualified",interaction.followup.send.await_args.kwargs["embed"].description)
        with self.store.db:
            self.store.db.execute("UPDATE prefs SET body='invalid' WHERE id=1")
        interaction.response.reset_mock()
        await cog.lookup.callback(cog,interaction,"Example")
        interaction.response.send_message.assert_awaited_once_with("Lookup unavailable.",ephemeral=True)

    def test_all_g22_freshness_cases(self):
        for c in (c for c in FX if c["boundary"]=="freshness"):
            with self.subTest(c=c["id"]):
                context=c["context"]; gen=context["current_generation"]
                def cell(key):
                    row=c["input"][key]
                    return {**row,"observed_at":as_wire_utc(AT-timedelta(seconds=row["age_seconds"])),"scope":"TLL"}
                population=dict(cell("population"),complete=True)
                roster=dict(cell("roster"),sessions=[dict(session="a",world="default.arena",generation=gen)])
                view=community(dict(generation=gen,population=population,roster=roster,capacity=cell("capacity")),gen,AT,self.doc)
                def state(age):
                    return "unknown" if age is None else "last_observed" if age>45 else "current"
                self.assertEqual(state(view["population_age"]),c["expect"]["population"])
                self.assertEqual(state(view["roster_age"]),c["expect"]["roster"])
                self.assertEqual(view["capacity"] is not None,c["expect"]["capacity_known"])
                self.assertEqual(state(view["population_age"]) if view["occupancy"] is not None else "unknown",c["expect"]["occupancy"])

    async def test_missed_poll_keeps_age_and_invalidation_drops_evidence(self):
        from switchblade import SharedSnapshot
        clock=[0.]
        fetch=AsyncMock(side_effect=[{"original":1},TimeoutError(),PermissionError()])
        state=SharedSnapshot(fetch,lambda:clock[0])
        self.assertEqual(await state.get(),{"original":1})
        clock[0]=60
        self.assertEqual(await state.get(),{"original":1})
        clock[0]=120
        self.assertIsNone(await state.get())

    async def test_response_identity_and_missing_echo_retain_uncertainty(self):
        self.doc["features"]["administration"]=True
        operation="group.member.add"
        caps=dict(game_generation=GEN,protocols=[3],features=[dict(name=operation,version=1,state="available")])
        for c in (c for c in FX if c["boundary"]=="bridge.response"):
            async def send(q):
                self.assertTrue(q["issued_at"].endswith("Z") and q["expires_at"].endswith("Z"))
                row=copy.deepcopy(c["input"])
                if row["request_id"]==c["context"]["request"]["request_id"]:
                    row["request_id"]=q["request_id"]
                row["observed_at"]=q["issued_at"]
                return row
            wire=AsyncMock(side_effect=send)
            declared=c["context"]["request"]
            out=await restricted_request(wire,self.doc,caps,GEN,OWNER,GUILD,23,operation,declared["inputs"],declared["operation_id"],now=AT)
            self.assertEqual(out["outcome"],c["expect"]["disposition"],c["id"])
            wire.assert_awaited_once()

    async def test_repeat_mutation_queries_status_even_without_native_generation(self):
        caps=dict(game_generation=GEN,protocols=[3],features=[
            dict(name=op,version=1,state="available") for op in ("smp.admit","operation.status")])
        ops=[]
        async def request(q):
            ops.append(copy.deepcopy(q))
            if q["operation"]=="smp.admit":raise TimeoutError()
            return dict(protocol_version=3,operation=q["operation"],request_id=q["request_id"],
                        observed_at=q["issued_at"],outcome="verified",result={"stage":"uncertain"},error=None)
        receiver=SimpleNamespace(capabilities=caps,contract="G2.2",request=request)
        svc=CandidateServices(self.pref,self.store,receiver=receiver,now=lambda:AT)
        self.doc["features"]["administration"]=True
        arg=dict(key="stable",actor=OWNER,guild=GUILD,interaction=42,name="smp.admit",
                 inputs=dict(target_uuid=UID,current_name="Example",precondition="P",generation=GEN),
                 prefs=self.doc,confirm=True)
        r=await svc.operation(**arg)
        self.assertEqual(r["outcome"],"uncertain")
        caps["game_generation"]=None
        caps["features"][0]["state"]="unavailable"
        r=await svc.operation(**arg)
        self.assertEqual([q["operation"] for q in ops],["smp.admit","operation.status"])
        self.assertEqual(r["prior_operation_id"],ops[0]["operation_id"])
        self.assertNotIn("operation_id",ops[1])
        self.assertEqual(ops[1]["inputs"]["operation_id"],ops[0]["operation_id"])

    async def test_restricted_inspection_vectors(self):
        self.doc["features"]["administration"]=True
        caps=dict(game_generation=GEN,protocols=[3],features=[dict(name="player.inspect",version=1,state="available")])
        for c in (c for c in FX if c["boundary"]=="inspection"):
            with self.subTest(c=c["id"]):
                inputs=c["input"]["request"]["inputs"]
                now=instant(c["context"].get("now","2026-12-24T15:00:05Z"))
                async def send(q):
                    return dict(protocol_version=3,operation=q["operation"],request_id=q["request_id"],
                                observed_at=q["issued_at"],outcome="verified",result=c["input"]["result"],error=None)
                if c["id"]=="03-missing-group":
                    with self.assertRaises(ValueError):
                        await restricted_request(send,self.doc,caps,GEN,OWNER,GUILD,1,"player.inspect",inputs,now=now)
                    continue
                r=await restricted_request(send,self.doc,caps,GEN,OWNER,GUILD,1,"player.inspect",inputs,now=now)
                self.assertEqual(r["outcome"],"unavailable" if c["id"] in ("03-untrusted-result","03-stale") else "verified")

    async def test_stream_auth_null_origin_and_generation(self):
        self.pref.change(OWNER,GUILD,1,feature="activity_reporting",enabled=True,route=("activity","123",True))
        settings=self.pref.read()
        settings["reporting"]["categories"]=["H08"]
        receiver=SimpleNamespace(contract="G2.2",capabilities=dict(protocols=[3],game_generation=GEN,
                               features=[dict(name="events.ack",version=1,state="available")]))
        journal=FixtureJournal("epoch-fixture",1)
        pub=AsyncMock()
        svc=CandidateServices(SimpleNamespace(read=lambda:settings),self.store,receiver=receiver,
                              journal=journal,publish=pub,now=lambda:AT+timedelta(seconds=5))
        host=next(c["input"] for c in FX if c["id"]=="04-host-null")
        self.assertEqual(await svc.consume_event(host,authenticated=False),"unavailable")
        self.assertEqual(await svc.consume_event(dict(host,origin="hytale"),authenticated=True),"invalid")
        self.assertEqual(await svc.consume_event(dict(host,game_generation="old"),authenticated=True),"invalid")
        self.assertEqual(await svc.consume_event(host,authenticated=True),"delivered")
        self.assertEqual(await svc.consume_event(host,authenticated=True),"delivered")
        self.assertEqual(await svc.consume_event(dict(host,event_id=str(uuid4())),authenticated=True),"gap")
        pub.assert_awaited_once()

    async def test_stream_stops_before_post_gap_publication(self):
        host=copy.deepcopy(next(c["input"] for c in FX if c["id"]=="04-host-null"))
        settings=self.pref.read()
        settings["features"]["activity_reporting"]=True
        settings["reporting"]["categories"]=["H08"]
        settings["destinations"]["activity"]=["123"]
        class Stream:
            authenticated=True
            closed=False
            async def _read(self):
                try:
                    yield host
                    yield dict(host,event_id=str(uuid4()),sequence=4)
                    raise AssertionError("Stream must stop at gap")
                finally:
                    self.closed=True
            def __aiter__(self):
                return self._read()
        stream=Stream()
        receiver=SimpleNamespace(contract="G2.2",verified_stream=stream,
                                 capabilities=dict(protocols=[3],game_generation=None,
                                   features=[dict(name="events.ack",version=1,state="available")]))
        pub=AsyncMock()
        journal=FixtureJournal(host["epoch"],1)
        svc=CandidateServices(SimpleNamespace(read=lambda:settings),self.store,receiver=receiver,
                              journal=journal,publish=pub,now=lambda:AT+timedelta(seconds=5))
        self.assertEqual(await svc.consume_stream(Stream()),["unavailable"])
        self.assertEqual(await svc.consume_stream(stream),["delivered","gap"])
        self.assertTrue(stream.closed)
        self.assertEqual(journal.sequence,2)
        pub.assert_awaited_once()

    async def test_bridge_scope_negotiation_snapshot_and_withdrawal(self):
        now=[AT]
        async def exchange(scope,q):
            self.assertEqual(scope,"observe")
            self.assertEqual(q["issued_at"],as_wire_utc(now[0]))
            if q["operation"]=="capabilities.get":
                result=copy.deepcopy(V["capability_result"])
            else:
                self.assertEqual(q["inputs"],{"include_roster":True})
                result={"generation":V["capability_result"]["game_generation"]}
            return dict(protocol_version=3,request_id=q["request_id"],operation=q["operation"],
                        outcome="verified",observed_at=q["issued_at"],result=result,error=None)
        wire=AsyncMock(side_effect=exchange)
        port=Bridge3Port(wire,now=lambda:now[0],project_snapshot=lambda raw:raw)
        self.assertFalse(port.capabilities)
        await port.refresh_capabilities()
        svc=CandidateServices(self.pref,self.store,receiver=port)
        self.assertTrue(svc.enabled("runtime.extended"))
        self.assertEqual(await svc.snapshot(),{"generation":V["capability_result"]["game_generation"]})
        now[0]+=timedelta(seconds=60)
        self.assertFalse(svc.enabled("runtime.extended"))
        with self.assertRaises(PermissionError):
            await svc.snapshot()
        self.assertEqual(wire.await_count,2)

    async def test_bridge_rejects_snapshot_when_no_qualified_projection(self):
        wire=AsyncMock()
        port=Bridge3Port(wire,now=lambda:AT)
        with self.assertRaises(PermissionError):
            await port.snapshot()
        wire.assert_not_awaited()

    async def test_discord_chat_reservation_survives_app_restart(self):
        async def wire(q):
            self.assertEqual(q["operation"],"chat.send")
            self.assertNotIn("actor",q)
            raise TimeoutError()
        send=AsyncMock(side_effect=wire)
        receiver=SimpleNamespace(contract="G2.2",request=send,capabilities=dict(
            protocols=[3],game_generation=GEN,features=[dict(name="chat.send",version=1,state="available")]))
        with TemporaryDirectory(dir=Path.cwd()) as tmp:
            path=Path(tmp)/"settings.sqlite"
            store=LocalPreferences(path,V["initial"])
            try:
                first=CandidateServices(Preferences(store),store,receiver=receiver,now=lambda:AT)
                self.assertEqual(await first.submit_chat_once(V["chat_inputs"]),"uncertain")
            finally:
                store.close()
            store=LocalPreferences(path,V["initial"])
            try:
                resumed=CandidateServices(Preferences(store),store,receiver=receiver,now=lambda:AT)
                self.assertEqual(await resumed.submit_chat_once(V["chat_inputs"]),"status-only")
                with self.assertRaises(ValueError):
                    await resumed.submit_chat_once(dict(V["chat_inputs"],text="Changed"))
            finally:
                store.close()
        send.assert_awaited_once()

    async def test_detached_candidate_cog_stays_guild_local_when_loaded_explicitly(self):
        import discord
        import main
        async with main.AuraBot() as bot:
            bot.switchblade_candidate_services=CandidateServices(self.pref,self.store)
            with patch.object(bot.settings,"refresh",AsyncMock()),patch.object(main.settings_refresh,"start"):
                await bot.setup_hook()
            self.assertIsNone(bot.get_cog("SwitchbladeCandidate"))
            await bot.load_extension("cogs.switchblade_candidate")
            names={c.name for c in bot.tree.get_commands(guild=discord.Object(id=GUILD))}
            self.assertTrue({"sb-lookup","sb-community","sb-control","sb-operation","htll-ping","htll-status"}<=names)
            self.assertEqual(len(bot.tree.get_commands()),23)
