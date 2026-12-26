"""Explicit isolated Release B lifecycle shared by the bot and bench entrypoint."""
import argparse
import asyncio
from dataclasses import dataclass
import json
import os
from pathlib import Path
import sqlite3

import discord

from guild_settings import valid_id
from switchblade import GUILD, OWNER, INTENTS, Preferences, community, deliver_event, owner, validate_preferences
from switchblade_events import CursorConflict, EventHTTPS, ROUTE, cursor_identity
from switchblade_host import BridgeBinding, BridgeRuntime, PREFIX, strict_json
from switchblade_local import LocalEventReceipts, LocalPreferences

RENEW_AFTER = 54
BACKOFF = (1, 2, 4)


@dataclass(frozen=True)
class IsolatedConfig:
    state: Path
    cursor: tuple
    revision: int
    routes: dict
    preferences: dict
    events: bool
    native_chat: bool
    effects: bool
    private_channel: int | None
    discord_delivery: bool

    @classmethod
    def read(cls, filename):
        path = Path(filename)
        if not path.is_absolute() or path.is_symlink() or not path.is_file():
            raise ValueError("An exact isolated configuration file is required")
        with path.open("rb") as handle:
            body = handle.read(32769)
        if len(body) > 32768:
            raise ValueError("Isolated configuration exceeds the limit")
        doc = strict_json(body)
        if set(doc) != {"cursor", "route_revision", "routes", "preferences", "events", "native_chat", "effects",
                        "private_channel", "discord_delivery"}:
            raise ValueError("Invalid isolated application configuration")
        cursor, routes = doc["cursor"], doc["routes"]
        revision = doc["route_revision"]
        channel = doc["private_channel"]
        if (not isinstance(cursor, list) or len(cursor) != 2 or type(revision) is not int or revision <= 0
                or not isinstance(routes, dict) or len(routes) > 16
                or any(not ROUTE.fullmatch(k) or not valid_id(v) for k, v in routes.items())
                or len(set(routes.values())) != len(routes)
                or (channel is not None and not valid_id(channel))
                or any(type(doc[key]) is not bool for key in ("events", "native_chat", "effects", "discord_delivery"))
                or (doc["discord_delivery"] and (not doc["events"] or channel is None))):
            raise ValueError("Invalid isolated event routes or flags")
        # The named bench owns the disposable directory beside this configuration.
        state = path.parent / "state"
        if not state.is_dir() or state.is_symlink() or any(p.is_symlink() for p in (state / "application.sqlite", state / "events.sqlite")):
            raise ValueError("Isolated state directory is unavailable")
        return cls(state, cursor_identity(*cursor), revision, routes, validate_preferences(doc["preferences"]),
                   doc["events"], doc["native_chat"], doc["effects"], int(channel) if channel else None,
                   doc["discord_delivery"])


class IsolatedApplication:
    def __init__(self, runtime, binding, config, *, bot=None):
        if config.discord_delivery and bot is None:
            raise ValueError("Discord delivery requires the explicitly bound bot host")
        self.runtime, self.config = runtime, config
        self.bot = bot
        self.store = LocalPreferences(config.state / "application.sqlite", config.preferences)
        self.preferences = Preferences(self.store)
        self.event_wire = EventHTTPS(binding, runtime.port.exchange) if config.events and "events" in binding.targets else None
        self.receipts = None
        self.task = None
        self.closing = False
        self.event_state = "disabled"
        self.bound_services = None
        self.started = False
        self.last_generation = None
        self.generation_seen = False
        self.discovery_lock = asyncio.Lock()
        self.population_lock = asyncio.Lock()
        self.snapshot_binding = None
        try:
            if config.events and self.event_wire is None:
                raise ValueError("Events scope is missing")
            if self.event_wire:
                self.receipts = LocalEventReceipts(config.state / "events.sqlite", *config.cursor,
                                                   self.event_wire.acknowledge)
                self.receipts.bind_routes(config.revision, config.routes)
                self.store.db.execute("""
                    CREATE TABLE IF NOT EXISTS isolated_outbox (
                        event_id TEXT NOT NULL, channel TEXT NOT NULL, body TEXT NOT NULL,
                        PRIMARY KEY(event_id, channel))
                """)
                if config.discord_delivery:
                    self.store.db.execute("""
                        CREATE TABLE IF NOT EXISTS isolated_discord_receipts (
                            event_id TEXT NOT NULL, channel TEXT NOT NULL, message_id TEXT NOT NULL,
                            PRIMARY KEY(event_id, channel))
                    """)
        except (OSError, ValueError, sqlite3.Error):
            if self.receipts:
                self.receipts.close()
            self.store.close()
            raise

    async def start(self, *, enable_event_worker=True):
        if self.closing:
            raise PermissionError("Isolated application is closing")
        if self.started:
            if self.task is not None and self.task.done():
                raise PermissionError("Isolated event task stopped. Reconcile before restarting.")
            return
        await self.runtime.start()
        if self.closing:
            raise PermissionError("Isolated application is closing")
        self.bound_services = self.runtime.services(self.preferences, self.store)
        self.started = True
        if self.event_wire and enable_event_worker:
            self.task = asyncio.create_task(self.run_events(), name="switchblade-isolated-events")

    def services(self):
        if self.closing or self.bound_services is None:
            raise PermissionError("Isolated application is unavailable")
        return self.bound_services

    async def qualified_services(self):
        services = self.services()
        async with self.discovery_lock:
            if not services.capabilities and (self.task is None or self.task.done()):
                await self.runtime.start()
        return services

    async def population(self, *, actor, guild):
        owner(actor, guild)
        services = await self.qualified_services()
        prefs = self.preferences.read()
        if not prefs["features"]["extended_status"]:
            raise PermissionError("Population observation disabled")
        async with self.population_lock:
            port = self.runtime.port
            binding = (services.generation, port.withdrawal)
            if self.snapshot_binding != binding:
                services.snapshots.invalidate()
                self.snapshot_binding = binding
            snapshot = None
            if services.generation and services.enabled("runtime.extended"):
                snapshot = await services.snapshots.get()
            if (self.closing or not services.enabled("runtime.extended")
                    or (services.generation, port.withdrawal) != binding):
                services.snapshots.invalidate()
                snapshot = None
            if self.closing or self.preferences.read() != prefs:
                raise PermissionError("Population view withdrawn")
            values = community(snapshot, services.generation, services.now(), prefs)
            if values["population"] is not None:
                cell = snapshot["population"]
                values["evidence"] = {
                    "source": cell["source"], "scope": cell["scope"],
                    "observed_at": cell["observed_at"], "generation": services.generation,
                    "request_id": snapshot["request_id"],
                    "receiver_revision": services.capabilities["receiver_revision"],
                    "native_revision": services.capabilities["native_revision"],
                }
            return values

    async def operation(self, *, key, actor, guild, interaction, name, inputs, confirm=False):
        owner(actor, guild)
        if type(interaction) is not int or not valid_id(str(interaction)):
            raise ValueError("Invalid interaction identity")
        if not isinstance(name, str) or not isinstance(inputs, dict):
            raise ValueError("Invalid operation")
        if (name in INTENTS or name == "announcement.send") and not self.config.effects:
            # Recovery can consult a pre-existing reservation with effects off.
            # Never create a reservation or dispatch the original intent here.
            prior = self.store.prior("interaction:" + key, name, inputs)
            if prior is None:
                raise PermissionError("Prepared effects are held")
            services = await self.qualified_services()
            return await services.recover_status(prior, actor, guild, interaction, self.preferences.read())
        services = await self.qualified_services()
        return await services.operation(key=key, actor=actor, guild=guild, interaction=interaction,
                                        name=name, inputs=inputs, prefs=self.preferences.read(), confirm=confirm)

    async def chat(self, **message):
        return await self.runtime.submit_chat(await self.qualified_services(), **message)

    def discord_route(self, channel):
        if not self.config.discord_delivery or not self.bot.is_ready() or channel not in self.config.routes.values():
            return None
        current = self.bot.get_channel(int(channel))
        if not isinstance(current, discord.TextChannel) or current.guild.id != GUILD or current.guild.me is None:
            return None
        permissions = current.permissions_for(current.guild.me)
        return current if permissions.view_channel and permissions.send_messages else None

    async def handle_frame(self, frame):
        services = self.services()
        if not services.enabled("events.stream") or not services.enabled("events.ack"):
            return "withdrawn"
        if frame.revision > self.config.revision:
            raise ValueError("Unknown event route revision")
        targets = self.config.routes if frame.revision == self.config.revision else {}
        if frame.revision == self.config.revision and not frame.routes.keys() <= self.config.routes.keys():
            raise ValueError("Unrecognized opaque event route")
        event = frame.event
        if event.get("type") == "chat.global" and not self.config.native_chat:
            targets = {}
        if self.config.discord_delivery:
            targets = {key: channel for key, channel in targets.items() if self.discord_route(channel) is not None}

        async def publish(channel, body, *, mentions):
            if self.closing or not services.enabled("events.stream") or mentions:
                raise PermissionError("Isolated presentation withdrawn")
            if self.config.discord_delivery:
                route = self.discord_route(channel)
                if route is None:
                    raise PermissionError("Isolated Discord route withdrawn")
                try:
                    result = await route.send(body, allowed_mentions=discord.AllowedMentions.none())
                except discord.HTTPException as error:
                    raise OSError("Presentation receipt unavailable") from error
                with self.store.db:
                    self.store.db.execute("INSERT INTO isolated_discord_receipts VALUES (?,?,?)",
                                          (event["event_id"], channel, str(result.id)))
            else:
                with self.store.db:
                    self.store.db.execute("INSERT INTO isolated_outbox VALUES (?,?,?)", (event["event_id"], channel, body))

        interrupts_generation = (event.get("origin") == "receiver" and event.get("game_generation") is None
                                 and event.get("type") in ("game.stopped", "game.interrupted", "game.restarted"))
        generation_withdrawn = False

        def withdraw_generation():
            nonlocal generation_withdrawn
            self.runtime.port.withdraw_generation()
            generation_withdrawn = True

        state = await deliver_event(event, self.preferences, self.receipts, publish,
                                    generation=lambda: services.generation, now=services.now, authenticated=True,
                                    route_plan=frame.routes, route_revision=frame.revision, targets=targets,
                                    on_valid=withdraw_generation if interrupts_generation else None)
        if generation_withdrawn:
            return "generation_hold"
        return state

    async def lease(self):
        local = await self.receipts.cursor()
        pending = self.receipts.pending()
        try:
            async with self.event_wire.open(local) as frames:
                if pending is not None:
                    state = await self.receipts.retry_pending()
                    return "retry" if state == "ack_unconfirmed" else "reconciled"
                async for frame in frames:
                    state = await self.handle_frame(frame)
                    if state == "ack_unconfirmed":
                        return "retry"
                    if state in ("gap", "invalid", "held_preferences", "withdrawn", "generation_hold"):
                        return state
        except CursorConflict as conflict:
            if pending is None or conflict.cursor != (local[0], local[1] + 1):
                return "cursor_hold"
            event = pending[0]
            if (event["epoch"], event["sequence"]) != conflict.cursor:
                return "cursor_hold"
            state = await self.receipts.retry_pending()
            return "retry" if state == "ack_unconfirmed" else "reconciled"
        return "retry"

    async def run_events(self, *, lease_seconds=RENEW_AFTER, backoff=BACKOFF):
        attempts = 0
        try:
            while not self.closing:
                caps = self.runtime.port.capabilities or await self.runtime.start()
                generation = caps.get("game_generation")
                if self.generation_seen and generation != self.last_generation:
                    self.event_state = "generation_hold"
                    return
                self.last_generation, self.generation_seen = generation, True
                services = self.services()
                if not services.enabled("events.stream") or not services.enabled("events.ack"):
                    self.event_state = "withdrawn"
                    return
                self.event_state = "streaming"
                lease_time = asyncio.timeout(lease_seconds)
                try:
                    async with lease_time:
                        result = await self.lease()
                except PermissionError:
                    self.runtime.port.withdraw_scope("events")
                    self.event_state = "withdrawn"
                    return
                except (TimeoutError, OSError):
                    result = "renew" if lease_time.expired() else "retry"
                if result in ("renew", "reconciled"):
                    attempts = 0
                elif result != "retry":
                    self.event_state = result
                    return
                elif attempts >= len(backoff):
                    self.event_state = "interruption_hold"
                    return
                else:
                    delay = backoff[attempts]
                    attempts += 1
                    await asyncio.sleep(delay)
                await self.runtime.start()
        except PermissionError:
            self.event_state = "withdrawn"
        except (TimeoutError, OSError):
            self.event_state = "discovery_hold"
        except (KeyError, ValueError, TypeError, sqlite3.Error):
            self.event_state = "evidence_hold"
        finally:
            if self.closing:
                self.event_state = "closed"

    async def close(self):
        if self.closing:
            return
        self.closing = True
        try:
            if self.task:
                self.task.cancel()
                await asyncio.gather(self.task, return_exceptions=True)
            await self.runtime.close()
        finally:
            if self.receipts:
                self.receipts.close()
            self.store.close()


async def main(args):
    binding = BridgeBinding.from_env(os.environ)
    if binding is None:
        raise PermissionError("Explicit isolated Bridge/3 binding required")
    config = IsolatedConfig.read(args.config)
    app = IsolatedApplication(BridgeRuntime(binding), binding, config)
    try:
        await app.start(enable_event_worker=args.command == "events")
        if args.command == "events":
            if app.task is None:
                raise ValueError("Isolated event worker disabled")
            try:
                async with asyncio.timeout(args.seconds):
                    await asyncio.shield(app.task)
            except TimeoutError:
                pass
            return {"event_state": app.event_state, "cursor": await app.receipts.cursor()}
        if args.command == "population":
            return await app.population(actor=OWNER, guild=GUILD)
        if args.command == "chat":
            return {"outcome": await app.chat(**strict_json(args.inputs.encode()))}
        return await app.operation(key=str(args.interaction), actor=OWNER, guild=GUILD,
                                   interaction=args.interaction, name=args.name,
                                   inputs=strict_json(args.inputs.encode()), confirm=args.confirm)
    finally:
        await app.close()


def parse_arguments():
    parser = argparse.ArgumentParser(description="Run an explicitly authorized isolated Switchblade session")
    parser.add_argument("--config", required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("population")
    events = commands.add_parser("events")
    events.add_argument("--seconds", type=int, choices=range(1, 301), default=60, metavar="1-300")
    chat = commands.add_parser("chat")
    chat.add_argument("--inputs", required=True)
    operation = commands.add_parser("operation")
    operation.add_argument("--name", required=True)
    operation.add_argument("--inputs", required=True)
    operation.add_argument("--interaction", required=True, type=int)
    operation.add_argument("--confirm", action="store_true")
    return parser.parse_args()


if __name__ == "__main__":
    try:
        print(json.dumps(asyncio.run(main(parse_arguments())), allow_nan=False))
    except (OSError, ValueError, KeyError, TimeoutError, sqlite3.Error):
        raise SystemExit("The isolated operation was held. Inspect the authorized fixture evidence.") from None
