"""Owner-scoped Hytale diagnostics for AURA."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import os
import time
from urllib.parse import urlsplit
from typing import Mapping

import discord
from discord import app_commands
from discord.ext import commands

from htll_publication import COMMANDS, publish
from hytale_bridge import BridgeClient, HttpsTransport, Operation, Origin, Outcome, Target
from htll_dashboard import connectivity, render_dashboard


VERSION = "0.2.1"
OWNER_ID = 269630700058050562
TLL_GUILD_ID = 1270856120377802793
GUILD_SYNC_TIMEOUT_SECONDS = 15.0
logger = logging.getLogger(__name__)


def snapshot_target(env, primary):
    if primary is None:
        return None
    target = Target.from_values(env.get("AURA_HTLL_SNAPSHOT_URL", ""), primary.token)
    if target is None:
        return None
    source, candidate = urlsplit(primary.url), urlsplit(target.url)
    if (candidate.path != "/htll/v2"
            or (source.hostname, source.port or 443) != (candidate.hostname, candidate.port or 443)):
        return None
    return target


@dataclass(frozen=True)
class Config:
    enabled: bool
    publish_commands: bool
    target: Target | None
    owned_ids: Mapping[str, str]
    snapshot_target: Target | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Config:
        keys = {"htll-ping": "AURA_HTLL_PING_COMMAND_ID", "htll-status": "AURA_HTLL_STATUS_COMMAND_ID"}
        target = Target.from_values(
            env.get("AURA_HYTALE_BRIDGE_URL", ""),
            env.get("AURA_HYTALE_BRIDGE_TOKEN", ""),
        )
        return cls(
            enabled=env.get("AURA_HYTALE_ENABLED", "") == "true",
            publish_commands=env.get("AURA_HYTALE_PUBLISH_COMMANDS", "") == "true",
            target=target,
            snapshot_target=snapshot_target(env, target),
            owned_ids={name: env[key] for name, key in keys.items() if env.get(key)},
        )


class Hytale(commands.Cog):
    def __init__(
        self, bot: commands.Bot, config: Config, *, client: BridgeClient | None = None,
    ):
        self._bot = bot
        self._config = config
        self._client = client
        self._sync_attempted = False

    @app_commands.command(name="htll-ping", description=COMMANDS["htll-ping"])
    @app_commands.default_permissions()
    async def ping(self, interaction: discord.Interaction) -> None:
        await self._diagnose(interaction, Operation.PING)

    @app_commands.command(name="htll-status", description=COMMANDS["htll-status"])
    @app_commands.default_permissions()
    async def status(self, interaction: discord.Interaction) -> None:
        await self._diagnose(interaction, Operation.STATUS)

    async def _safe_query(self, operation):
        if not self._config.enabled or self._client is None:
            return None
        try:
            result = await self._client.query(operation)
            if result.origin is Origin.HTTPS:
                logger.info("HTLL %s request %s: %s", operation.value, result.request_id, result.outcome.value)
            return result
        except Exception:
            logger.warning("HTLL diagnostic failed unexpectedly.")
            return None

    async def _diagnose(self, interaction: discord.Interaction, operation: Operation) -> None:
        if interaction.user.id != OWNER_ID or interaction.guild_id != TLL_GUILD_ID:
            await interaction.response.send_message("Access denied.", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=False)
        mentions = discord.AllowedMentions.none()
        if operation is Operation.PING:
            result = await self._safe_query(operation)
            receiver, connection, latency = connectivity(result)
            if result is None or result.outcome is not Outcome.SUCCESS:
                text = f"HTLL v{VERSION} ping · Secure connection: Unknown"
            else:
                text = (f"HTLL v{VERSION} ping · Receiver: {receiver} · Secure connection: {connection}"
                        f" · Bridge response time: {latency}")
            await interaction.followup.send(text, ephemeral=False, allowed_mentions=mentions)
            return

        if self._config.snapshot_target is not None:
            bridge, runtime = await asyncio.gather(
                self._safe_query(Operation.STATUS), self._safe_query(Operation.SNAPSHOT)
            )
        else:
            bridge, runtime = await self._safe_query(Operation.STATUS), None
        started = getattr(self._bot, "htll_started_monotonic", None)
        uptime = max(0.0, time.monotonic() - started) if type(started) is float else None
        embeds = render_dashboard(
            bridge, uptime, runtime.snapshot if runtime else None,
            version=VERSION, runtime=runtime,
            simulated=runtime is not None and runtime.origin is Origin.SIMULATED,
        )
        await interaction.followup.send(embeds=embeds, ephemeral=False, allowed_mentions=mentions)

    @commands.Cog.listener("on_ready")
    async def sync_commands(self) -> None:
        """Reconcile only HTLL commands once per process."""
        config = self._config
        if self._sync_attempted or not config.publish_commands:
            return
        self._sync_attempted = True
        guild = discord.Object(id=TLL_GUILD_ID)
        try:
            handlers = (self.ping, self.status)
            if not self._bot.application_id or any(
                self._bot.tree.get_command(cmd.name, guild=guild) is not cmd for cmd in handlers
            ):
                logger.warning("HTLL publication held because the application or local bindings differ.")
                return
            async with asyncio.timeout(GUILD_SYNC_TIMEOUT_SECONDS):
                results = await publish(self._bot.http, self._bot.application_id, guild.id, config.owned_ids)
            for result in results:
                logger.info("HTLL publication %s %s id=%s", result.name, result.outcome, result.command_id)
        except Exception:
            logger.warning("HTLL publication stopped. Verify the live registry before retrying.")

    async def cog_unload(self) -> None:
        if self._client is not None:
            await self._client.close()


async def setup(bot: commands.Bot) -> None:
    config = Config.from_env(os.environ)
    client = None
    if config.enabled and config.target is not None:
        snapshot = HttpsTransport(config.snapshot_target) if config.snapshot_target else None
        client = BridgeClient(HttpsTransport(config.target), snapshot_transport=snapshot)
    cog = Hytale(bot, config, client=client)
    for command in (cog.ping, cog.status):
        app_commands.guilds(TLL_GUILD_ID)(command)
    await bot.add_cog(cog)
