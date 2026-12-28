"""Exercise an existing five-subcommand guild registration, not just a new installation."""
import copy
import unittest
from unittest.mock import AsyncMock,Mock
from types import SimpleNamespace
from discord.ext import commands
import discord
from cogs.htll_chat import Chat,register,signature,GUILD,OWNER

class Upgrade(unittest.IsolatedAsyncioTestCase):
    async def test_existing_chat(self):
        async with commands.Bot(command_prefix="!",intents=discord.Intents.all(),application_id=77) as bot:
            link=SimpleNamespace(guild=GUILD,owner=OWNER,close=AsyncMock())
            chat=Chat(bot,link)
            await bot.add_cog(chat,guild=discord.Object(id=GUILD))
            row=copy.deepcopy(chat.group.to_dict(bot.tree))
            row.update(application_id="77",guild_id=str(GUILD),id="555",default_member_permissions="0")
            row["options"]=row["options"][:5]
            self.assertEqual([v["name"] for v in row["options"]],["status","channel","clear","set","announce"])
            async def edit(app,guild,command_id,payload):
                self.assertEqual((app,guild,command_id),(77,GUILD,555))
                self.assertEqual(set(payload),{"options"})
                row.update(payload)
                return copy.deepcopy(row)
            bot.http.get_global_commands=AsyncMock(return_value=[])
            bot.http.get_guild_commands=AsyncMock(side_effect=lambda *a:[copy.deepcopy(row)])
            bot.http.edit_guild_command=AsyncMock(side_effect=edit)
            bot.http.upsert_guild_command=AsyncMock(side_effect=AssertionError("unexpected create"))
            chat.consume=AsyncMock()
            await chat.on_ready()
            self.assertTrue(chat.ready)
            self.assertEqual([v["name"] for v in row["options"]][-2:],["routing","user"])
            await register(bot,chat.group)
            bot.http.edit_guild_command.assert_awaited_once()
            i=SimpleNamespace(guild_id=GUILD,user=SimpleNamespace(id=OWNER),response=AsyncMock(),followup=AsyncMock())
            link.state=AsyncMock(return_value=dict(game_generation="launch",settings=dict(revision=5,chat_channels=["123"],features=dict(chat_enabled=True,hytale_to_discord=True,discord_to_hytale=True))))
            await chat.control(i,"status")
            self.assertIn("revision 5",i.followup.send.await_args.args[0])
            row["options"]=row["options"][:5]
            row["options"][0]["name"]="wrong"
            with self.assertRaises(ValueError):await register(bot,chat.group)
            bot.http.edit_guild_command.assert_awaited_once()
            await chat.shutdown()

