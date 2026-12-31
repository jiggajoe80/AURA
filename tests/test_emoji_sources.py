import base64
import json
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import discord
from cogs.emoji import EmojiCog
from cogs.emoji_ids import EmojiIDs
from cogs.emoji_sources import EmojiSources
from guild_settings import SettingsError, DEFAULT
from switchblade import GUILD, OWNER


class Store:
    def __init__(self):
        self.ids = None

    async def request(self, method, *, emoji_file=False, payload=None):
        if not emoji_file:
            return 200, None, b""
        if method == "PUT":
            assert payload.get("sha") == ("a" * 40 if self.ids is not None else None)
            self.ids = json.loads(base64.b64decode(payload["content"]))["disabled_guild_ids"]
            return 200, None, b""
        if self.ids is None:
            return 404, None, b""
        encoded = base64.b64encode(json.dumps({"version": 1, "disabled_guild_ids": self.ids}).encode())
        return 200, None, json.dumps({"sha": "a" * 40, "content": encoded.decode()}).encode()


def guild(gid, *emojis):
    return NS(id=gid, name="Same Name", unavailable=False, emojis=list(emojis), me=object())


def emoji(eid, usable=True):
    return NS(id=eid, name="original", available=True, is_usable=lambda: usable)


class EmojiLibraryTests(unittest.IsolatedAsyncioTestCase):
    async def test_source_enrollment_changes_and_persistence(self):
        local, remote = guild(1, emoji(1)), guild(2, emoji(1), emoji(2), emoji(3, False))
        bot = NS(guilds=[local, remote], settings=Store())
        sources = EmojiSources(bot)
        self.assertEqual(sources.available_emojis(None), [])
        await sources.initialize()
        self.assertEqual({e.id for e in sources.available_emojis(None)}, {1, 2})
        self.assertEqual([e.id for e in sources.available_emojis(local, external=False)], [1])
        await sources.set_enabled("2", False)
        restarted = EmojiSources(bot)
        await restarted.initialize()
        self.assertFalse(restarted.enabled(remote))
        self.assertEqual([e.id for e in restarted.available_emojis(None)], [1])
        await restarted.set_enabled("2", True)
        self.assertEqual(bot.settings.ids, [])
        bot.guilds.append(guild(3, emoji(4)))
        remote.emojis[1].name = "renamed"
        local.emojis[0].available = False
        self.assertEqual({e.name for e in restarted.available_emojis(None)}, {"original", "renamed"})
        remote.unavailable = True
        self.assertEqual([e.id for e in restarted.available_emojis(None)], [4])
        bot.guilds.pop()
        self.assertEqual(restarted.available_emojis(None), [])

    async def test_unknown_preference_write_suspends_custom_until_read(self):
        store = Store()
        sources = EmojiSources(NS(settings=store, guilds=[]))
        await sources.initialize()
        store.request = AsyncMock(side_effect=[(404,None,b""), (200,None,b""), SettingsError("timeout"),
                                               SettingsError("read failed")])
        with self.assertRaises(SettingsError):
            await sources.set_enabled("2", False)
        self.assertIsNone(sources.disabled)

    async def test_owner_only_and_duplicate_names(self):
        a, b = guild(1), guild(2)
        bot = NS(guilds=[a, b], settings=Store())
        sources = EmojiSources(bot)
        await sources.initialize()
        bot.get_cog = lambda _: NS(sources=sources)
        cog = EmojiIDs(bot)
        inter = NS(guild_id=GUILD, user=NS(id=OWNER, bot=False))
        choices = await cog.source_lookup(inter, "same")
        self.assertEqual({choice.value for choice in choices}, {"1", "2"})
        self.assertEqual(len({choice.name for choice in choices}), 2)
        inter.guild_id += 1
        self.assertEqual(await cog.source_lookup(inter, "same"), [])

    async def test_reactions_use_destination_policy_and_keep_event_bucket(self):
        local, remote = guild(1), guild(2, emoji(22))
        row = {**DEFAULT, "emoji_enabled": True, "selected_channel_ids": ["100"],
               "prob_user_message": 1, "rate_user_seconds": 0, "rate_channel_seconds": 0}
        bot = NS(guilds=[local, remote], emojis=[], settings=NS(get=lambda _: row), user=object())
        cog = EmojiCog(bot)
        cog.sources.disabled = frozenset()
        cog._audit_log = AsyncMock()
        channel = Mock(spec=discord.TextChannel)
        channel.id = 100
        channel.permissions_for.return_value = discord.Permissions(
            view_channel=True, read_message_history=True, add_reactions=True, external_emojis=True)
        msg = NS(guild=local, channel=channel, author=NS(id=10, bot=False), add_reaction=AsyncMock())
        with patch("cogs.emoji.random.choice", side_effect=lambda options: options[-1]):
            await cog.on_message(msg)
            self.assertIs(msg.add_reaction.await_args.args[0], remote.emojis[0])
            channel.permissions_for.return_value.external_emojis = False
            await cog.on_message(msg)
            self.assertIsInstance(msg.add_reaction.await_args.args[0], str)
            calls = msg.add_reaction.await_count
            channel.id = 101
            await cog.on_message(msg)
            msg.author.bot = True
            channel.id = 100
            await cog.on_message(msg)
            self.assertEqual(msg.add_reaction.await_count, calls)
        self.assertEqual(cog.sample_bucket(local, "event_soon")[:2], (2, 2))
