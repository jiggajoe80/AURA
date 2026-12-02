"""Owner-scoped Hytale diagnostics for AURA."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import os
from typing import Mapping

import discord
from discord import app_commands
from discord.ext import commands

from htll_publication import COMMANDS, publish
from hytale_bridge import BridgeClient, Detail, HttpsTransport, Operation, Origin, Outcome, Target


VERSION = "0.1.1"
OWNER_ID = 269630700058050562
TLL_GUILD_ID = 1270856120377802793
GUILD_SYNC_TIMEOUT_SECONDS = 15.0
logger = logging.getLogger(__name__)
FOOTER = "\nHytale runtime liveness unqualified. Administrative mutations disabled."

OUTCOMES = {
    Outcome.FAILURE: "Receiver reported failure.",
    Outcome.UNAVAILABLE: "Bridge unavailable.",
    Outcome.UNCERTAIN: "Outcome uncertain.",
}
DETAILS = {
    Detail.AUTHENTICATION_REJECTED: "Bridge authentication rejected.",
    Detail.UNREACHABLE: "Bridge unreachable.",
    Detail.TIMEOUT: "Bridge request timed out.",
    Detail.INVALID_RESPONSE: "Invalid bridge response.",
    Detail.INCOMPATIBLE_PROTOCOL: "Incompatible bridge protocol.",
    Detail.CORRELATION_MISMATCH: "Bridge response identifiers did not match.",
    Detail.INTERRUPTED: "Bridge connection interrupted.",
    Detail.BUSY: "Bridge diagnostic capacity is busy.",
    Detail.CLOSED: "Bridge client is closed.",
}


@dataclass(frozen=True)
class Config:
    enabled: bool
    publish_commands: bool
    target: Target | None
    owned_ids: Mapping[str, str]

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Config:
        keys = {"htll-ping": "AURA_HTLL_PING_COMMAND_ID", "htll-status": "AURA_HTLL_STATUS_COMMAND_ID"}
        return cls(
            enabled=env.get("AURA_HYTALE_ENABLED", "") == "true",
            publish_commands=env.get("AURA_HYTALE_PUBLISH_COMMANDS", "") == "true",
            target=Target.from_values(
                env.get("AURA_HYTALE_BRIDGE_URL", ""),
                env.get("AURA_HYTALE_BRIDGE_TOKEN", ""),
            ),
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

    async def _diagnose(self, interaction: discord.Interaction, operation: Operation) -> None:
        config = self._config
        if interaction.user.id != OWNER_ID or interaction.guild_id != TLL_GUILD_ID:
            await interaction.response.send_message("Access denied.", ephemeral=True)
            return

        heading = f"HTLL v{VERSION}. Owner and TLL guild verified."
        if not config.enabled:
            await interaction.response.send_message(
                heading + "\nIntegration disabled." + FOOTER, ephemeral=True,
            )
            return
        if self._client is None:
            await interaction.response.send_message(
                heading + "\nBridge not configured. Check the dedicated HTTPS settings." + FOOTER,
                ephemeral=True,
            )
            return

        heading += " Soft ping passed. Integration enabled. Bridge configuration present."
        await interaction.response.defer(ephemeral=True)
        try:
            result = await self._client.query(operation)
        except Exception:
            # Exception details may include a URL, token, or remote response.
            logger.warning("Hytale bridge diagnostic failed unexpectedly.")
            await interaction.followup.send(
                heading + "\nDiagnostic outcome uncertain." + FOOTER, ephemeral=True,
            )
            return

        origin = "Simulator" if result.origin is Origin.SIMULATED else "Hard ping (HTTPS receiver)"
        if result.outcome is Outcome.SUCCESS:
            action = "Ping round trip" if operation is Operation.PING else "Status query"
            summary = f"{origin}: {action} succeeded. Receiver {result.receiver}."
        else:
            summary = f"{origin}: {OUTCOMES[result.outcome]}"
            detail = DETAILS.get(result.detail)
            if detail:
                summary += f" {detail}"
        if result.origin is Origin.SIMULATED:
            summary += " Simulation only."
        await interaction.followup.send(
            f"{heading}\n{summary}\nRequest {result.request_id}." + FOOTER,
            ephemeral=True,
        )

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
        client = BridgeClient(HttpsTransport(config.target))
    cog = Hytale(bot, config, client=client)
    for command in (cog.ping, cog.status):
        app_commands.guilds(TLL_GUILD_ID)(command)
    await bot.add_cog(cog)
