import asyncio
import unittest
from unittest.mock import AsyncMock,patch
from uuid import UUID
import discord
from test_sb05 import QUALIFICATION_ENV,CHANNEL,APPLICATION,startup
from test_sb07_a import Source,interaction
from switchblade import GUILD,OWNER
from switchblade_host import PREFIX

class Reads(unittest.IsolatedAsyncioTestCase):
    async def test_owner_suite(self):
        import legacy_host as main
        env={**QUALIFICATION_ENV,PREFIX:"isolated",PREFIX+"_SOURCES":"Universe.getPlayerCount",
             PREFIX+"_URL":"https://fixture.invalid:18444/htll/v3",PREFIX+"_OBSERVE_TOKEN":"x"*96,
             PREFIX+"_RECEIVER_REVISION":"rx",PREFIX+"_NATIVE_REVISION":"dan",
             PREFIX+"_RELEASE":"rx/dan",PREFIX+"_PRIVATE_CHANNEL":str(CHANNEL)}
        rows=[]
        async def add(app,guild,*,payload):
            self.assertEqual((app,guild,payload["default_member_permissions"]),(APPLICATION,GUILD,"0"))
            rows.append(dict(payload,id=str(100+len(rows)),application_id=str(app),guild_id=str(guild)))
            return rows[-1]
        uid="12345678-1234-4234-8234-123456789abc"
        async def fetch(query,**kw):
            if kw.get("directory"):
                name,fields="HytaleONE",{"servers":["Server • 0","Server B • player count unavailable"],"page":"2"}
            elif kw.get("visual"):
                name="Hyvatar"
                from switchblade_public import PublicAdapter
                provider=bot.get_cog("PrivateQualification").public.providers[name]
                url,_=provider.route(query,view=kw["view"])
                fields={"viewer" if kw["view"]=="viewer" else "preview":url}
            else:
                name,fields="PlayerDB",{"username":"Sample","uuid":uid}
            return [dict(source=name,fields=fields,observed_at="2026-12-27T00:00:00Z")]
        def invoke(user=OWNER,channel=CHANNEL):
            i=interaction(user)
            i.channel_id=channel
            return i
        async with main.AuraBot() as bot:
            bot.settings.request=Source().request
            await bot.settings.read()
            with (patch.object(bot._connection,"application_id",APPLICATION),
                  patch.object(bot.http,"get_global_commands",AsyncMock(return_value=[])),
                  patch.object(bot.http,"get_guild_commands",AsyncMock(side_effect=lambda *_:list(rows))),
                  patch.object(bot.http,"upsert_guild_command",AsyncMock(side_effect=add))):
                await startup(bot,env)
                cog=bot.get_cog("OwnerReads")
                self.assertIsNotNone(cog)
                await cog.register()
                await cog.register()
                self.assertEqual(cog.verified,{"sb-check","sb-player","sb-avatar","sb-servers","sb-status","sb-guide"})
                self.assertEqual(len(rows),6)
                self.assertEqual(len(bot.tree.get_commands()),23)
                for cmd in cog.get_app_commands():
                    self.assertIsNone(bot.tree.get_command(cmd.name))
                    self.assertIs(bot.tree.get_command(cmd.name,guild=discord.Object(id=GUILD)),cmd)
                for i in (invoke(user=5),invoke(channel=5)):
                    await cog.combined.callback(cog,i,"Sample")
                    self.assertTrue(i.response.send_message.await_args.kwargs["ephemeral"])
                    i.response.defer.assert_not_awaited()
                with (patch.object(cog.public,"lookup",side_effect=fetch),
                      patch("cogs.switchblade_census.read_census",AsyncMock(return_value="Connected players: 0"))):
                    async def run(command,*args,private=False):
                        i=invoke()
                        await command.callback(cog,i,*args)
                        i.response.defer.assert_awaited_once_with(ephemeral=private)
                        reply=i.followup.send.await_args.kwargs
                        self.assertEqual(reply["ephemeral"],private)
                        return reply["embeds"]
                    self.assertGreater(len((await run(cog.help_menu))[0].fields),4)
                    for q in ("Sample",UUID(uid).hex,uid):
                        self.assertIn(uid,(await run(cog.profile,q))[0].fields[0].value)
                    for v in ("body","cape","head","cosmetic","viewer"):
                        img=(await run(cog.appearance,"Sample",v))[0]
                        self.assertIn("hyvatar.io",img.fields[0].value if v=="viewer" else img.image.url)
                    self.assertIn("Server • 0",(await run(cog.directory,"survival",2,"pvp"))[0].description)
                    status=await run(cog.status)
                    self.assertEqual(len(status[0].fields),2)
                    self.assertIn("players: 0",status[1].description)
                    await bot.settings.update_public_lookup(GUILD,0,False,"private")
                    self.assertEqual(len(await run(cog.combined,"Sample",private=True)),4)
                    with patch.object(cog.public,"lookup",side_effect=OSError()):
                        cards=await run(cog.combined,"Sample",private=True)
                        self.assertIn("players: 0",cards[-1].description)
                        self.assertIn("No verified",cards[0].description)
                    with patch.object(cog.gate,"preference",side_effect=[{"visibility":"private"},None]):
                        cards=await run(cog.profile,"Sample",private=True)
                        self.assertEqual(cards[0].title,"Result withheld")
