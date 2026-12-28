import asyncio
import base64
import json
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord

from guild_settings import Settings, SettingsError
from switchblade import GUILD, OWNER
from test_sb05 import QUALIFICATION_ENV, startup

ENV = {
    "AURA_SWITCHBLADE_COMMUNITY": "enabled",
    "AURA_SWITCHBLADE_COMMUNITY_GUILD_ID": str(GUILD),
    "AURA_SWITCHBLADE_COMMUNITY_PROVIDERS": "PlayerDB,Hyvatar,HytaleONE",
}


def interaction(actor=123, guild=GUILD):
    member = MagicMock(spec=discord.Member)
    member.id, member.guild, member.bot = actor, SimpleNamespace(id=guild), False
    return SimpleNamespace(user=member, guild_id=guild,
                           permissions=discord.Permissions(view_channel=True, use_application_commands=True),
                           response=AsyncMock(), followup=AsyncMock(), delete_original_response=AsyncMock())


class Source:
    def __init__(self):
        self.document = {"schema_version": 1, "guilds": {}}
        self.sha = "a" * 40
        self.conflict = False
        self.writes = 0

    async def request(self, method, *, etag=None, payload=None):
        if method == "GET":
            content = base64.b64encode(json.dumps(self.document).encode()).decode()
            return 200, None, json.dumps({"sha": self.sha, "content": content}).encode()
        self.writes += 1
        if self.conflict:
            self.conflict = False
            self.document["switchblade_public"][str(GUILD)] = {"revision": 2, "enabled": True, "visibility": "public"}
            self.sha = "c" * 40
            return 409, None, b""
        if payload["sha"] != self.sha:
            return 409, None, b""
        self.document = json.loads(base64.b64decode(payload["content"]))
        self.sha = "b" * 40
        return 200, None, b""


class DurableLookupSettings(unittest.IsolatedAsyncioTestCase):
    async def test_owner_visibility_survives_readback_and_conflict(self):
        source = Source()
        first, restarted = Settings(), Settings()
        first.request = restarted.request = source.request
        await first.read()
        self.assertFalse(first.public_lookup(GUILD)["enabled"])
        await first.update_public_lookup(GUILD, 0, True, "private")
        await restarted.read()
        self.assertEqual(restarted.public_lookup(GUILD), {"enabled": True, "visibility": "private", "revision": 1})
        self.assertEqual(source.document["guilds"], {})
        source.conflict = True
        with patch("guild_settings.asyncio.sleep", new=AsyncMock()), self.assertRaises(SettingsError):
            await restarted.update_public_lookup(GUILD, 1, False, "private")
        self.assertEqual(source.writes, 2)
        self.assertEqual(restarted.public_lookup(GUILD)["revision"], 2)

    async def test_invalid_and_stale_lookup_never_replaces_ordinary_settings(self):
        settings = Settings()
        settings.doc = {"schema_version": 1, "guilds": {}, "switchblade_public": {str(GUILD): "bad"}}
        settings.checked = time.monotonic()
        with self.assertRaises(SettingsError):
            settings.public_lookup(GUILD)
        self.assertTrue(settings.get(GUILD)["silent"])
        settings.doc.pop("switchblade_public")
        settings.checked -= 901
        with self.assertRaises(SettingsError):
            settings.public_lookup(GUILD)


class CommunityStartup(unittest.IsolatedAsyncioTestCase):
    async def test_no_community_commands_without_valid_explicit_host(self):
        import legacy_host as main
        for env in ({}, {**ENV, "AURA_SWITCHBLADE_COMMUNITY_GUILD_ID": "1"}):
            async with main.AuraBot() as bot:
                await startup(bot, env)
                self.assertIsNone(bot.get_cog("CommunityLookup"))
                self.assertEqual(len(bot.tree.get_commands()), 23)

    async def test_private_and_community_share_provider_budgets(self):
        import legacy_host as main
        async with main.AuraBot() as bot:
            await startup(bot, {**ENV, **QUALIFICATION_ENV})
            private = bot.get_cog("PrivateQualification").public
            community = bot.get_cog("CommunityLookup").public
            for provider, adapter in private.providers.items():
                self.assertIs(adapter, community.providers[provider])

    async def test_guild_publication_member_permissions_and_inflight_visibility(self):
        import legacy_host as main
        source = Source()
        async with main.AuraBot() as bot:
            bot.settings.request = source.request
            await bot.settings.read()
            rows = [{"name": "htll-status"}]

            async def upsert(app, guild, *, payload):
                self.assertEqual(guild, GUILD)
                record = dict(payload, id=str(100 + len(rows)), application_id=str(app), guild_id=str(guild))
                rows.append(record)
                return record

            with (patch.object(bot._connection, "application_id", 456),
                  patch.object(bot.http, "get_global_commands", AsyncMock(return_value=[])),
                  patch.object(bot.http, "get_guild_commands", AsyncMock(side_effect=lambda *_: list(rows))),
                  patch.object(bot.http, "upsert_guild_command", AsyncMock(side_effect=upsert))):
                await startup(bot, ENV)
                cog = bot.get_cog("CommunityLookup")
                self.assertIsNone(bot.get_cog("SwitchbladeCandidate"))
                self.assertEqual(set(cog.public.providers), {"PlayerDB", "Hyvatar", "HytaleONE"})
                await cog.publish_commands()
                self.assertEqual([r["name"] for r in rows], ["htll-status", "sb-lookup-settings"])
                denied = interaction()
                await cog.configure.callback(cog, denied, 0, True, "public")
                denied.response.send_message.assert_awaited_once()
                operator = interaction(OWNER)
                await cog.configure.callback(cog, operator, 0, True, "public")
                await cog.publish_commands()
                self.assertEqual([r["name"] for r in rows], ["htll-status", "sb-lookup-settings", "sb-lookup"])
                self.assertEqual([r["default_member_permissions"] for r in rows[1:]], ["0", None])
                self.assertEqual(len(bot.tree.get_commands()), 23)

                member, outsider, nonmember = interaction(), interaction(guild=1), interaction()
                nonmember.user = SimpleNamespace(id=123)
                cog.public.lookup = AsyncMock(return_value=[])
                for wrong in (outsider, nonmember):
                    await cog.lookup.callback(cog, wrong, "Example")
                    wrong.response.send_message.assert_awaited_once_with("Lookup unavailable.", ephemeral=True)
                cog.public.lookup.assert_not_awaited()
                await cog.lookup.callback(cog, member, "Example")
                member.response.defer.assert_awaited_once_with(ephemeral=False)
                self.assertFalse(member.followup.send.await_args.kwargs["ephemeral"])

                entered, release = asyncio.Event(), asyncio.Event()
                async def delayed(*args, **kwargs):
                    entered.set()
                    await release.wait()
                    return []
                cog.public.lookup.side_effect = delayed
                in_flight = interaction()
                pending = asyncio.create_task(cog.lookup.callback(cog, in_flight, "Example"))
                await entered.wait()
                await cog.configure.callback(cog, interaction(OWNER), 1, None, "private")
                release.set()
                await pending
                in_flight.followup.send.assert_not_awaited()
                in_flight.delete_original_response.assert_awaited_once()
                cog.public.lookup.side_effect = None
                private = interaction()
                await cog.lookup.callback(cog, private, "Example")
                private.response.defer.assert_awaited_once_with(ephemeral=True)
                self.assertTrue(private.followup.send.await_args.kwargs["ephemeral"])
                self.assertEqual(source.document["switchblade_public"][str(GUILD)]["revision"], 2)
