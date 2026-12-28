"""Integrated owner publication and visibility. No real Discord or settings writes."""
import asyncio
import unittest
from unittest.mock import AsyncMock,patch
import discord
from test_sb05 import QUALIFICATION_ENV, CHANNEL, APPLICATION, startup, fixture_channel
from test_sb07_a import Source, interaction
from switchblade import GUILD,OWNER
from switchblade_host import PREFIX
from guild_settings import Settings, SettingsError

class Visibility(unittest.IsolatedAsyncioTestCase):
    async def test_selected_channel_and_saved_owner_toggle(self):
        import legacy_host as main
        def invoke(user=OWNER,channel=CHANNEL):
            i=interaction(user)
            i.channel_id=channel
            return i
        env={**QUALIFICATION_ENV,PREFIX:"isolated", PREFIX+"_SOURCES":"Universe.getPlayerCount",
             PREFIX+"_URL":"https://fixture.invalid:18444/htll/v3",PREFIX+"_OBSERVE_TOKEN":"x"*96,
             PREFIX+"_RECEIVER_REVISION":"rx",PREFIX+"_NATIVE_REVISION":"dan",
             PREFIX+"_RELEASE":"rx/dan",PREFIX+"_PRIVATE_CHANNEL":str(CHANNEL)}
        channel=fixture_channel(public=True)
        channel.overwrites={discord.Object(id=777):discord.PermissionOverwrite(view_channel=True)}
        rows=[]
        async def upsert(app,guild,*,payload):
            self.assertEqual((app,guild,payload["default_member_permissions"]),(APPLICATION,GUILD,"0"))
            rows.append(dict(payload,id=str(10+len(rows)),application_id=str(app),guild_id=str(guild)))
            return rows[-1]
        source=Source()
        async with main.AuraBot() as bot:
            bot.settings.request=source.request
            await bot.settings.read()
            with (patch.object(bot,"get_channel",return_value=channel),
                  patch.object(bot._connection,"application_id",APPLICATION),
                  patch.object(bot.http,"get_global_commands",AsyncMock(return_value=[])),
                  patch.object(bot.http,"get_guild_commands",AsyncMock(side_effect=lambda *_:list(rows))),
                  patch.object(bot.http,"upsert_guild_command",AsyncMock(side_effect=upsert)),
                  patch("cogs.switchblade_census.read_census",AsyncMock(return_value="Connected players: 0")) as sample):
                await startup(bot,env)
                c=bot.get_cog("PrivateCensus")
                q=bot.get_cog("PrivateQualification")
                sample = AsyncMock(return_value="Connected players: 0")
                self.enterContext(patch.dict(c.ready.__func__.__globals__, {"read_census": sample}))
                await asyncio.gather(c.ready(),q.publish_command())
                self.assertEqual({r["name"] for r in rows},{"sb-visibility","sb-community","sb-qualify"})
                self.assertTrue(c.published and q.published and c.toggle_ready)
                self.assertEqual(source.writes,0)
                self.assertEqual(c.preference()["visibility"],"public")
                for denied in [invoke(1),invoke(channel=1)]:
                    await c.visibility.callback(c,denied,"private")
                    await c.population.callback(c,denied)
                    await q.qualify.callback(q,denied,"Example")
                    self.assertEqual(denied.response.send_message.await_count,3)
                    denied.response.defer.assert_not_awaited()
                self.assertEqual(source.writes,0)
                with patch.object(q.public,"lookup",AsyncMock(return_value=[])):
                    for mode in (None,"private","public"):
                        toggle=invoke()
                        await c.visibility.callback(c,toggle,mode)
                        toggle.response.defer.assert_awaited_once_with(ephemeral=True)
                        self.assertTrue(toggle.followup.send.await_args.kwargs["ephemeral"])
                        self.assertIn(mode or "public",toggle.followup.send.await_args.args[0])
                        restart=Settings()
                        restart.request=source.request
                        await restart.read()
                        self.assertEqual(restart.public_lookup(GUILD)["visibility"],mode or "public")
                        self.assertFalse(restart.public_lookup(GUILD)["enabled"])
                        for command,cog,args in [(c.population,c,()),(q.qualify,q,("Example",))]:
                            i=invoke()
                            await command.callback(cog,i,*args)
                            i.response.defer.assert_awaited_once_with(ephemeral=mode=="private")
                            self.assertEqual(i.followup.send.await_args.kwargs["ephemeral"],mode=="private")
                with patch.object(bot.settings,"update_public_lookup",side_effect=SettingsError()):
                    await c.visibility.callback(c,invoke(),"private")
                self.assertIsNone(c.preference())
                blocked=invoke()
                await c.population.callback(c,blocked)
                blocked.response.defer.assert_not_awaited()
                self.assertTrue(blocked.response.send_message.await_args.kwargs["ephemeral"])
                self.assertEqual(sample.await_count,4)
                await c.visibility.callback(c,invoke())
                self.assertEqual(c.preference()["visibility"],"public")
