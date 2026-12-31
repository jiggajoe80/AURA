"""Persistent source exclusions and views of the Discord Gateway emoji cache."""
import asyncio
import base64
import json
import re

from guild_settings import SettingsError, valid_id


class EmojiSources:
    def __init__(self, bot):
        self.bot = bot
        self.disabled = None
        self.lock = asyncio.Lock()

    async def _read(self):
        settings = self.bot.settings
        status, _, body = await settings.request("GET", emoji_file=True)
        if status == 404:
            # Establish that the token can read this repository before treating
            # a missing optional file as default enrollment.
            probe, _, _ = await settings.request("GET")
            if probe == 200:
                return frozenset(), None
        if status != 200:
            raise SettingsError(f"Emoji source read HTTP {status}")
        try:
            entry = json.loads(body)
            sha = entry["sha"]
            doc = json.loads(base64.b64decode(entry["content"]))
            ids = doc["disabled_guild_ids"]
            if (set(doc) != {"version", "disabled_guild_ids"} or
                    type(doc["version"]) is not int or doc["version"] != 1 or
                    not isinstance(ids, list) or not all(valid_id(x) for x in ids) or
                    not isinstance(sha, str) or not re.fullmatch("[0-9a-f]{40}", sha)):
                raise ValueError("Invalid document")
            return frozenset(ids), sha
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            raise SettingsError("Invalid emoji source settings") from exc

    async def initialize(self):
        async with self.lock:
            if self.disabled is None:
                self.disabled, _ = await self._read()

    async def set_enabled(self, guild_id, enabled):
        async with self.lock:
            current, sha = await self._read()
            self.disabled = current
            desired = current - {guild_id} if enabled else current | {guild_id}
            if desired == current:
                return
            data = json.dumps({"version": 1, "disabled_guild_ids": sorted(desired)}, indent=2)
            payload = {"branch": "main", "message": "Update AURA emoji sources",
                       "content": base64.b64encode(data.encode()).decode()}
            if sha:
                payload["sha"] = sha
            try:
                status, _, _ = await self.bot.settings.request("PUT", payload=payload, emoji_file=True)
            except SettingsError:
                status = None
            try:
                observed, _ = await self._read()
            except SettingsError:
                # The write may have succeeded. Suspend general custom emoji
                # until the saved preferences can be read again.
                self.disabled = None
                raise
            self.disabled = observed
            if (guild_id in observed) != (guild_id in desired):
                raise SettingsError(f"Emoji source write unconfirmed ({status})")

    def guilds(self):
        return sorted(self.bot.guilds, key=lambda guild: (guild.name.casefold(), guild.id))

    def enabled(self, guild):
        return self.disabled is not None and not guild.unavailable and str(guild.id) not in self.disabled

    def available_emojis(self, guild, *, external=True):
        # Discord's Gateway cache already reconciles guild and emoji updates.
        # Read the current cache after reaction policy and cooldown checks.
        found = {}
        for source in self.bot.guilds:
            if not self.enabled(source) or source.me is None:
                continue
            if guild is not None and not external and source.id != guild.id:
                continue
            for emoji in source.emojis:
                if emoji.available and emoji.is_usable():
                    found[emoji.id] = emoji
        return list(found.values())

