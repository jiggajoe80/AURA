import asyncio
import base64
import copy
from datetime import datetime, timedelta, timezone
import json
from json import dumps
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from uuid import uuid4

import discord

from switchblade import GUILD, OWNER, as_wire_utc
from switchblade_application import IsolatedApplication, IsolatedConfig
from switchblade_events import EventFrame, frames
from switchblade_host import BridgeBinding, BridgeRuntime, PREFIX
from test_sb05 import fixture_channel, startup
from test_sb07_b import ENV, GEN, RECEIVER, NATIVE
from test_switchblade_candidate import V


def event(sequence=1, kind="bridge.interrupted"):
    now = datetime.now(timezone.utc)
    native_chat = kind == "chat.global"
    payload = ({"session": "fixture-session", "display_name": "Fixture", "text": "Test", "message_id": "fixture-message"}
               if native_chat else {"state": "unavailable", "evidence_time": as_wire_utc(now)})
    return dict(event_version=1, event_id=str(uuid4()), epoch="fixture", sequence=sequence,
                game_generation=GEN if native_chat else None, type=kind,
                occurred_at=as_wire_utc(now), expires_at=as_wire_utc(now+timedelta(seconds=25)),
                origin="hytale" if native_chat else "receiver",
                audience="tll_public" if native_chat else "tll_activity", payload=payload)


def chunked(chunks):
    async def read(_):
        for chunk in chunks:
            yield chunk
    return SimpleNamespace(iter_chunked=read)


def sse(row):
    return (b"event: htll-event\r\ndata: " + json.dumps(row, separators=(",", ":")).encode() + b"\r\n\r\n")


def context(status, media, chunks):
    manager = MagicMock()
    manager.__aenter__.return_value = SimpleNamespace(
        status=status, content_type=media, content_length=None, headers={}, content=chunked(chunks),
    )
    return manager


def decode_header(value):
    return json.loads(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)))


class Peer:
    def __init__(self, frame):
        self.frame = frame
        self.server_cursor = 0
        self.lose_first_ack = True
        self.ack_requests = []
        self.gets = []
        self.known = None
        self.generation = GEN
        self.session = Mock()
        self.session.__aenter__ = AsyncMock(return_value=self.session)
        self.session.__aexit__ = AsyncMock(return_value=False)
        self.session.get.side_effect = self.get
        self.session.post.side_effect = self.post

    def get(self, url, *, headers, allow_redirects):
        assert url == "https://isolated.example/htll/v3/events" and not allow_redirects
        assert headers["Authorization"] == "Bearer " + ENV[PREFIX + "_EVENTS_TOKEN"]
        cursor = decode_header(headers["X-HTLL-Cursor"])
        self.gets.append(cursor)
        if cursor != ["fixture", self.server_cursor]:
            return context(409, "application/json",
                           [json.dumps(dict(epoch="fixture", sequence=self.server_cursor)).encode()])
        packet = b": heartbeat\n\n" + sse(self.frame) if self.server_cursor == 0 else b": heartbeat\n\n"
        return context(200, "text/event-stream", [packet[:17], packet[17:]])

    def post(self, url, *, json, headers, allow_redirects):
        assert url == "https://isolated.example/htll/v3" and not allow_redirects
        operation = json["operation"]
        scope = "EVENTS" if operation == "events.ack" else "OBSERVE"
        assert headers["Authorization"] == "Bearer " + ENV[f"{PREFIX}_{scope}_TOKEN"]
        if operation == "capabilities.get":
            result = dict(
                receiver_revision=RECEIVER, native_revision=NATIVE, game_generation=self.generation, protocols=[3],
                features=[dict(name=op, version=1, state="available") for op in
                          ("runtime.extended", "events.stream", "events.ack")],
            )
        elif operation == "runtime.extended":
            cell = dict(state="current", value=3, observed_at=json["issued_at"], generation=self.generation,
                        source="native_session", scope="all_connected", age_seconds=0)
            unknown = dict(state="unknown", value=None)
            result = dict(population=cell, roster=unknown, capacity=unknown, occupancy=unknown)
        else:
            assert operation == "events.ack"
            outcomes = decode_header(headers["X-HTLL-Route-Outcomes"])
            logical = (json["inputs"], outcomes)
            self.ack_requests.append(dict(request=json, outcomes=outcomes))
            if self.known is None:
                self.known = logical
                self.server_cursor = json["inputs"]["sequence"]
                if self.lose_first_ack:
                    self.lose_first_ack = False
                    raise TimeoutError()
                state = json["inputs"]["disposition"]
            else:
                assert self.known == logical
                state = "duplicate"
            result = dict(disposition=state, epoch="fixture", sequence=self.server_cursor)
        body = dict(protocol_version=3, operation=operation, request_id=json["request_id"], outcome="verified",
                    error=None, observed_at=json["issued_at"], result=result)
        return context(200, "application/json", [dumps(body).encode()])


def config_file(root, *, private=None, enable_events=True, discord_delivery=False):
    prefs = copy.deepcopy(V["initial"])
    prefs["features"].update(activity_reporting=True, extended_status=True, chat_enabled=True, hytale_to_discord=True)
    prefs["reporting"]["categories"] = ["H08"]
    prefs["destinations"]["activity"] = ["100"]
    prefs["destinations"]["chat_channels"] = ["100"]
    file = root / "isolated.json"
    file.write_text(json.dumps(dict(cursor=["fixture", 0], route_revision=1, routes={"alpha": "100", "removed": "200"},
                                    preferences=prefs, events=enable_events, native_chat=False, effects=False,
                                    private_channel=private, discord_delivery=discord_delivery)), encoding="utf-8")
    (root / "state").mkdir(exist_ok=True)
    return file


class StreamTests(unittest.IsolatedAsyncioTestCase):
    async def test_route_binding_uses_exact_discord_channel_and_persists_message_id(self):
        row = dict(event=event(), route_revision=1, routes={"alpha": "eligible", "removed": "eligible"})
        peer = Peer(row)
        peer.lose_first_ack = False
        channel = fixture_channel()
        channel.permissions_for.return_value = discord.Permissions(view_channel=True, send_messages=True)
        channel.send = AsyncMock(return_value=SimpleNamespace(id=428))
        bot = SimpleNamespace(is_ready=lambda: True, get_channel=lambda identifier: channel if identifier == 100 else None)
        binding = BridgeBinding.from_env(ENV)
        with TemporaryDirectory(dir=Path.cwd()) as directory, patch("aiohttp.ClientSession", return_value=peer.session):
            path = config_file(Path(directory), private="123456789012345678", discord_delivery=True)
            config = IsolatedConfig.read(path)
            app = IsolatedApplication(BridgeRuntime(binding), binding, config, bot=bot)
            try:
                await app.start(enable_event_worker=False)
                frame = EventFrame.decode(json.dumps(row).encode())
                self.assertEqual(await app.handle_frame(frame), "delivered")
                self.assertEqual(await app.handle_frame(frame), "delivered")
                channel.send.assert_awaited_once()
                self.assertFalse(channel.send.await_args.kwargs["allowed_mentions"].everyone)
                self.assertEqual(app.store.db.execute("SELECT channel,message_id FROM isolated_discord_receipts").fetchall(),
                                 [("100", "428")])
                self.assertEqual(peer.ack_requests[0]["outcomes"], {"alpha": "delivered", "removed": "suppressed"})
            finally:
                await app.close()

    async def test_bounded_reconnect_and_generation_change_withdraw_event_lease(self):
        binding = BridgeBinding.from_env(ENV)
        for change_generation, expected in ((False, "interruption_hold"), (True, "generation_hold")):
            peer = Peer(dict(event=event(), route_revision=1, routes={}))
            peer.server_cursor = 0

            def no_events(*args, **kwargs):
                if change_generation:
                    peer.generation = "replacement"
                return context(200, "text/event-stream", [b": heartbeat\n\n"])

            peer.session.get.side_effect = no_events
            with TemporaryDirectory(dir=Path.cwd()) as directory, patch("aiohttp.ClientSession", return_value=peer.session):
                config = IsolatedConfig.read(config_file(Path(directory)))
                app = IsolatedApplication(BridgeRuntime(binding), binding, config)
                try:
                    await app.start(enable_event_worker=False)
                    await app.run_events(lease_seconds=1, backoff=(0, 0))
                    self.assertEqual(app.event_state, expected)
                    self.assertEqual(peer.session.get.call_count, 1 if change_generation else 3)
                    self.assertFalse(app.event_wire.active)
                finally:
                    await app.close()

    async def test_denied_stream_withdraws_events_but_keeps_independent_reads(self):
        binding = BridgeBinding.from_env(ENV)
        peer = Peer(dict(event=event(), route_revision=1, routes={}))
        peer.session.get.side_effect = None
        peer.session.get.return_value = context(403, "application/json", [])
        with TemporaryDirectory(dir=Path.cwd()) as directory, patch("aiohttp.ClientSession", return_value=peer.session):
            config = IsolatedConfig.read(config_file(Path(directory)))
            app = IsolatedApplication(BridgeRuntime(binding), binding, config)
            try:
                await app.start(enable_event_worker=False)
                await app.run_events()
                self.assertEqual(app.event_state, "withdrawn")
                self.assertFalse(app.services().enabled("events.ack"))
                self.assertTrue(app.services().enabled("runtime.extended"))
                peer.session.get.assert_called_once()
            finally:
                await app.close()

    async def test_authenticated_stop_withdraws_cached_population_without_waiting_for_renewal(self):
        binding = BridgeBinding.from_env(ENV)
        row = dict(event=event(kind="game.stopped"), route_revision=1, routes={})
        peer = Peer(row)
        peer.lose_first_ack = False
        with TemporaryDirectory(dir=Path.cwd()) as directory, patch("aiohttp.ClientSession", return_value=peer.session):
            config = IsolatedConfig.read(config_file(Path(directory)))
            app = IsolatedApplication(BridgeRuntime(binding), binding, config)
            try:
                await app.start(enable_event_worker=False)
                self.assertEqual((await app.population(actor=OWNER, guild=GUILD))["population"], 3)
                self.assertEqual(await app.lease(), "generation_hold")
                self.assertIsNone((await app.population(actor=OWNER, guild=GUILD))["population"])
                self.assertEqual(await app.receipts.cursor(), ("fixture", 1))
            finally:
                await app.close()

    async def test_sse_split_expiry_cap_and_malformed(self):
        row = dict(event=event(), route_revision=1, routes={"alpha": "eligible"})
        packet = sse(row)
        self.assertEqual([frame async for frame in frames(chunked([packet[:14], packet[14:-1], packet[-1:]]))],
                         [EventFrame.decode(json.dumps(row).encode())])
        for data in (b"event: not-htll\n\n", packet[:-1], b"data: " + b"x" * 13000):
            with self.assertRaises(ValueError):
                [frame async for frame in frames(chunked([data]))]
        async def stalled(_):
            yield b"event:"
            await asyncio.sleep(.2)
        with self.assertRaises(TimeoutError):
            [frame async for frame in frames(SimpleNamespace(iter_chunked=stalled), silence=.02)]

    async def test_real_client_persists_route_outcomes_and_recovers_lost_ack_on_reopen(self):
        row = dict(event=event(), route_revision=1, routes={"alpha": "eligible", "removed": "eligible"})
        peer = Peer(row)
        binding = BridgeBinding.from_env(ENV)
        with TemporaryDirectory(dir=Path.cwd()) as directory, patch("aiohttp.ClientSession", return_value=peer.session):
            config = IsolatedConfig.read(config_file(Path(directory)))
            for expected, sequence in (("retry", 0), ("reconciled", 1)):
                app = IsolatedApplication(BridgeRuntime(binding), binding, config)
                try:
                    await app.start(enable_event_worker=False)
                    self.assertEqual(await app.lease(), expected)
                    self.assertEqual(await app.receipts.cursor(), ("fixture", sequence))
                    self.assertEqual(app.store.db.execute("SELECT channel FROM isolated_outbox").fetchall(), [("100",)])
                    self.assertEqual(app.receipts.pending() is None, sequence == 1)
                finally:
                    await app.close()
            self.assertEqual(peer.gets, [["fixture", 0], ["fixture", 0]])
            self.assertEqual(len(peer.ack_requests), 2)
            self.assertNotEqual(peer.ack_requests[0]["request"]["request_id"], peer.ack_requests[1]["request"]["request_id"])
            self.assertEqual(peer.ack_requests[1]["outcomes"], {"alpha": "delivered", "removed": "suppressed"})
            print("SB08_SSE_FIXTURE " + json.dumps({
                "grade": "isolated controlled HTTPS transport fixture", "frame": row,
                "get_cursors": peer.gets, "ack": peer.ack_requests, "publications": 1,
            }, separators=(",", ":")), flush=True)

    async def test_empty_and_unqualified_native_routes_settle_without_publication(self):
        binding = BridgeBinding.from_env(ENV)
        for plan in ({}, {"alpha": "eligible"}):
            row = dict(event=event(kind="chat.global"), route_revision=1, routes=plan)
            peer = Peer(row)
            peer.lose_first_ack = False
            with TemporaryDirectory(dir=Path.cwd()) as directory, patch("aiohttp.ClientSession", return_value=peer.session):
                config = IsolatedConfig.read(config_file(Path(directory)))
                app = IsolatedApplication(BridgeRuntime(binding), binding, config)
                try:
                    await app.start(enable_event_worker=False)
                    self.assertEqual(await app.handle_frame(EventFrame.decode(json.dumps(row).encode())), "suppressed")
                    self.assertEqual(await app.receipts.cursor(), ("fixture", 1))
                    self.assertEqual(app.store.db.execute("SELECT count(*) FROM isolated_outbox").fetchone(), (0,))
                    self.assertEqual(peer.ack_requests[0]["request"]["inputs"]["disposition"], "suppressed")
                finally:
                    await app.close()

    async def test_foreign_cursor_holds_without_guessing(self):
        peer = Peer(dict(event=event(), route_revision=1, routes={}))
        peer.server_cursor = 3
        binding = BridgeBinding.from_env(ENV)
        with TemporaryDirectory(dir=Path.cwd()) as directory, patch("aiohttp.ClientSession", return_value=peer.session):
            config = IsolatedConfig.read(config_file(Path(directory)))
            app = IsolatedApplication(BridgeRuntime(binding), binding, config)
            try:
                await app.start(enable_event_worker=False)
                self.assertEqual(await app.lease(), "cursor_hold")
                self.assertEqual(await app.receipts.cursor(), ("fixture", 0))
                self.assertFalse(peer.ack_requests)
            finally:
                await app.close()

    async def test_dormant_and_explicit_application_startup_owner_privacy_and_shutdown(self):
        import legacy_host as main
        peer = Peer(dict(event=event(), route_revision=1, routes={}))
        channel_id = 123456789012345678
        with TemporaryDirectory(dir=Path.cwd()) as directory, patch("aiohttp.ClientSession", return_value=peer.session) as constructor:
            path = config_file(Path(directory), private=str(channel_id), enable_events=False)
            async with main.AuraBot() as bot:
                await startup(bot, {})
                self.assertIsNone(bot.get_cog("SwitchbladeIsolated"))
            async with main.AuraBot() as bot:
                await startup(bot, {**ENV, PREFIX + "_CONFIG": str(path)})
                constructor.assert_not_called()
                app = bot.switchblade_application
                cog = bot.get_cog("SwitchbladeIsolated")
                self.assertEqual(len(bot.tree.get_commands()), 23)
                self.assertEqual({c.name for c in bot.tree.get_commands(guild=discord.Object(id=GUILD))},
                                 {"htll-status", "htll-ping", "sb-operation", "sb-community"})
                self.assertIn(bot.start_isolated_switchblade, bot.extra_events["on_ready"])
                await bot.start_isolated_switchblade()
                with patch.object(bot, "get_channel", return_value=fixture_channel()):
                    def interaction(actor):
                        return SimpleNamespace(user=SimpleNamespace(id=actor), guild_id=GUILD, channel_id=channel_id,
                                               response=AsyncMock(), followup=AsyncMock())
                    denied = interaction(1)
                    await cog.population.callback(cog, denied)
                    denied.response.send_message.assert_awaited_once()
                    allowed = interaction(OWNER)
                    await cog.population.callback(cog, allowed)
                    allowed.response.defer.assert_awaited_once_with(ephemeral=True)
                    self.assertIn("Players: 3", allowed.followup.send.await_args.args[0])
                    self.assertTrue(allowed.followup.send.await_args.kwargs["ephemeral"])
                    with self.assertRaises(PermissionError):
                        await app.operation(key="bad", actor=OWNER, guild=GUILD, interaction=42,
                                            name="smp.admit", inputs={}, confirm=True)
            self.assertTrue(app.closing)
            self.assertTrue(app.runtime.closed)
