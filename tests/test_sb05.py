import copy
import os
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import aiohttp
import discord

import legacy_host
from cogs.switchblade_qualification import qualification_config
from switchblade import GUILD, OWNER, restricted_request
from switchblade_public import DATA_CAP, PublicAdapter, PublicIntelligence, PublicResponse, documented_route, public_get
from test_switchblade_candidate import V

AT=datetime(2026,12,24,19,tzinfo=timezone.utc)
UID="12345678-1234-4234-8234-123456789abc"
CHANNEL = 820000000000000003
APPLICATION = 820000000000000004
QUALIFICATION_ENV = {
    "AURA_SWITCHBLADE_QUALIFICATION": "private",
    "AURA_SWITCHBLADE_QUALIFICATION_GUILD_ID": str(GUILD),
    "AURA_SWITCHBLADE_QUALIFICATION_CHANNEL_ID": str(CHANNEL),
    "AURA_SWITCHBLADE_QUALIFICATION_PROVIDERS": "PlayerDB,Hyvatar,HytaleONE",
}


def fixture_channel(*, public=False):
    channel = MagicMock(spec=discord.TextChannel)
    channel.type = discord.ChannelType.text
    channel.guild = SimpleNamespace(id=GUILD, me=SimpleNamespace(id=APPLICATION), default_role=object())
    channel.permissions_for.return_value = discord.Permissions(view_channel=True)
    channel.overwrites_for.return_value = discord.PermissionOverwrite(view_channel=public)
    channel.overwrites = {}
    return channel


def response_fixture(*chunks, status=200, headers=None, length=None):
    async def stream(_):
        for chunk in chunks:
            yield chunk

    response = SimpleNamespace(
        status=status, headers=headers or {}, content_length=length,
        content=SimpleNamespace(iter_chunked=stream),
    )
    context = MagicMock()
    context.__aenter__.return_value = response
    return context


async def startup(bot, env):
    import legacy_host as main

    with (patch.dict(os.environ, env, clear=True),
          patch.object(bot.settings, "refresh", AsyncMock()),
          patch.object(main.settings_refresh, "start")):
        await bot.setup_hook()


class MatchedQualification(unittest.IsolatedAsyncioTestCase):
    async def test_default_and_incomplete_startup_keep_qualification_and_b_dormant(self):
        import legacy_host as main

        for env in ({}, {"AURA_SWITCHBLADE_QUALIFICATION": "private"}):
            async with main.AuraBot() as bot:
                with patch("aiohttp.ClientSession") as session:
                    await startup(bot, env)
                session.assert_not_called()
                self.assertIsNone(bot.get_cog("PrivateQualification"))
                names = {command.name for command in bot.tree.get_commands(guild=discord.Object(id=GUILD))}
                self.assertEqual(names, {"htll-ping", "htll-status"})
                self.assertEqual(len(bot.tree.get_commands()), 23)

    def test_invalid_configuration_is_rejected(self):
        for key, value in (
            ("QUALIFICATION", "true"), ("QUALIFICATION_GUILD_ID", "1"),
            ("QUALIFICATION_CHANNEL_ID", "0"), ("QUALIFICATION_CHANNEL_ID", "9" * 20),
            ("QUALIFICATION_PROVIDERS", ""), ("QUALIFICATION_PROVIDERS", "PlayerDB,HyTags"),
            ("QUALIFICATION_PROVIDERS", "PlayerDB,PlayerDB"),
        ):
            with self.subTest(key=key, value=value):
                self.assertIsNone(qualification_config({**QUALIFICATION_ENV, f"AURA_SWITCHBLADE_{key}": value}))
        self.assertEqual(qualification_config({
            **QUALIFICATION_ENV, "AURA_SWITCHBLADE_QUALIFICATION_PROVIDERS": "Hyvatar",
        }), (CHANNEL, ["Hyvatar"]))

    async def test_configured_startup_binds_real_transport_and_private_command(self):
        import legacy_host as main

        def interaction(actor=OWNER, channel=CHANNEL, guild=GUILD):
            return SimpleNamespace(user=SimpleNamespace(id=actor), guild_id=guild, channel_id=channel,
                                   response=AsyncMock(), followup=AsyncMock())

        channel = fixture_channel()
        guild_rows = [{"name": "htll-ping"}]

        async def upsert(app, guild, *, payload):
            self.assertEqual((app, guild), (APPLICATION, GUILD))
            self.assertEqual(payload["default_member_permissions"], "0")
            created = dict(payload, id="12345", application_id=str(app), guild_id=str(guild))
            guild_rows.append(created)
            return created

        session = Mock(close=AsyncMock())
        session.get.side_effect = [
            response_fixture(
                b'{"success":true,"data":{"player":{"username":"Example","id":"',
                UID.encode() + b'"}}}',
                headers={"Content-Type": "application/json"},
            ),
            response_fixture(
                b'{"servers":[{"name":"Fixture","playersOnline":0}]}',
                headers={"Content-Type": "application/json"},
            ),
            response_fixture(
                bytes.fromhex("89504e470d0a1a0a0000000d494844520000001000000010") + bytes(9),
                headers={"Content-Type": "image/png"},
            ),
        ]
        async with main.AuraBot() as bot:
            with (
                patch.object(bot, "get_channel", return_value=channel),
                patch.object(bot._connection, "application_id", APPLICATION),
                patch.object(bot.http, "get_global_commands", AsyncMock(return_value=[])),
                patch.object(bot.http, "get_guild_commands", AsyncMock(side_effect=lambda *_: list(guild_rows))),
                patch.object(bot.http, "upsert_guild_command", AsyncMock(side_effect=upsert)) as publish,
                patch("aiohttp.ClientSession", return_value=session) as constructor,
            ):
                await startup(bot, QUALIFICATION_ENV)
                cog = bot.get_cog("PrivateQualification")
                self.assertEqual(set(cog.public.providers), {"PlayerDB", "Hyvatar", "HytaleONE"})
                self.assertIn(cog.publish_command, bot.extra_events["on_ready"])
                scope = bot.tree.get_commands(guild=discord.Object(id=GUILD))
                self.assertEqual({command.name for command in scope}, {"sb-qualify", "htll-ping", "htll-status"})
                self.assertEqual(len(bot.tree.get_commands()), 23)
                constructor.assert_not_called()
                publish.assert_not_called()
                before = interaction()
                await cog.qualify.callback(cog, before, "Example")
                before.response.send_message.assert_awaited_once_with("Qualification unavailable here.", ephemeral=True)

                for callback in bot.extra_events["on_ready"]:
                    await callback()
                await cog.publish_command()
                publish.assert_awaited_once()
                for case in (interaction(actor=1), interaction(channel=1), interaction(guild=1)):
                    await cog.qualify.callback(cog, case, "Example")
                    case.response.send_message.assert_awaited_once_with("Qualification unavailable here.", ephemeral=True)
                constructor.assert_not_called()

                exact = interaction()
                await cog.qualify.callback(cog, exact, "Example")
                exact.response.defer.assert_awaited_once_with(ephemeral=True)
                reply = exact.followup.send.await_args.kwargs
                self.assertTrue(reply["ephemeral"])
                self.assertIn(UID, reply["embed"].fields[0].value)
                session.get.assert_called_once_with("https://playerdb.co/api/player/hytale/Example", allow_redirects=False)
                session.close.assert_awaited_once()
                options = constructor.call_args.kwargs
                self.assertIsInstance(options["cookie_jar"], aiohttp.DummyCookieJar)
                self.assertFalse(options["trust_env"])
                self.assertFalse(options["auto_decompress"])
                self.assertEqual((options["timeout"].total, options["timeout"].connect, options["timeout"].sock_read), (5, 2, 3))
                self.assertNotIn("Authorization", options["headers"])

                directory = interaction()
                await cog.qualify.callback(cog, directory, "Example", directory=True, page=2, tag="survival")
                reply = directory.followup.send.await_args.kwargs
                self.assertTrue(reply["ephemeral"])
                self.assertIn("Fixture · 0", reply["embed"].fields[0].value)
                self.assertIn("page=2&tag=survival", session.get.call_args.args[0])

                visual = interaction()
                await cog.qualify.callback(cog, visual, "NPC", view="body")
                reply = visual.followup.send.await_args.kwargs
                self.assertTrue(reply["ephemeral"])
                self.assertIn("Generic preview possible", reply["embed"].fields[0].value)
                session.get.assert_called_with("https://hyvatar.io/render/full/NPC?size=256&rotate=-30", allow_redirects=False)
                self.assertEqual(session.close.await_count, 3)

                channel.overwrites = {discord.Object(id=1): discord.PermissionOverwrite(view_channel=True)}
                widened = interaction()
                await cog.qualify.callback(cog, widened, "Example")
                widened.response.send_message.assert_awaited_once_with("Qualification unavailable here.", ephemeral=True)
                self.assertEqual(constructor.call_count, 3)

    async def test_public_channel_and_global_collision_prevent_registration(self):
        import legacy_host as main

        for channel, global_rows in (
            (fixture_channel(public=True), []), (fixture_channel(), [{"name": "sb-qualify"}]),
        ):
            async with main.AuraBot() as bot:
                with (
                    patch.object(bot, "get_channel", return_value=channel),
                    patch.object(bot._connection, "application_id", APPLICATION),
                    patch.object(bot.http, "get_global_commands", AsyncMock(return_value=global_rows)),
                    patch.object(bot.http, "get_guild_commands", AsyncMock(return_value=[])),
                    patch.object(bot.http, "upsert_guild_command", AsyncMock()) as publish,
                ):
                    await startup(bot, QUALIFICATION_ENV)
                    cog = bot.get_cog("PrivateQualification")
                    await cog.publish_command()
                    self.assertFalse(cog.published)
                    publish.assert_not_awaited()

    async def test_transport_caps_redirects_timeouts_and_withdrawal(self):
        session = Mock(close=AsyncMock())
        identity_url = "https://playerdb.co/api/player/hytale/Example"
        with patch("aiohttp.ClientSession", return_value=session):
            for response in (
                response_fixture(length=DATA_CAP + 1),
                response_fixture(b"x" * DATA_CAP, b"x"),
                response_fixture(headers={"Content-Encoding": "gzip"}),
            ):
                session.get.return_value = response
                with self.assertRaises(ValueError):
                    await public_get(identity_url, DATA_CAP)
            session.get.side_effect = aiohttp.ServerTimeoutError("fixture")
            with self.assertRaises(OSError):
                await public_get(identity_url, DATA_CAP)
            session.get.side_effect = None
            session.get.return_value = response_fixture(status=302, headers={"Location": "https://invalid.example"})
            player = PublicAdapter("PlayerDB", public_get)
            directory = AsyncMock(return_value={"observed_at": AT.isoformat(), "servers": ["Fixture"]})
            service = PublicIntelligence({"PlayerDB": player, "HytaleONE": directory})
            for _ in range(2):
                self.assertEqual((await service.lookup("Example"))[0]["state"], "unavailable")
            self.assertTrue(player.suspended)
            self.assertEqual((await service.lookup("Example", directory=True))[0]["fields"]["servers"], ["Fixture"])
            self.assertEqual(session.get.call_count, 5)
            with self.assertRaises(ValueError):
                await public_get("https://invalid.example/Example", DATA_CAP)
            self.assertEqual(session.get.call_count, 5)
            self.assertEqual(session.close.await_count, 6)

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
