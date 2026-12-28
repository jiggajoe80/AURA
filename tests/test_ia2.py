"""Real R3 Python package, retained native bytes, synthetic network and clocks."""
import hashlib
import unittest
import json
import os
from pathlib import Path
import sys
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

from switchblade import GUILD, OWNER
from switchblade_application import IsolatedApplication, IsolatedConfig, main as run_app
from switchblade_host import BridgeBinding, BridgeRuntime, PREFIX
from test_sb05 import startup, fixture_channel
from test_sb07_b import ENV
from test_sb08 import Peer, config_file, context, event, decode_header
from switchblade_events import EventFrame

ROOT = Path(__file__).absolute().parents[4] / "I-R3"
PACKAGE = ROOT / "SB11-I-R3-01.pyz"
DIGEST = "afa7c7d2f7ba2a9f8e5fc1840fc8b27fd9c1490449b189d249bb1ac79827a624"
if not PACKAGE.is_file():
    raise unittest.SkipTest("Campaign I matched receiver fixture is absent")
if hashlib.sha256(PACKAGE.read_bytes()).hexdigest() != DIGEST:
    raise RuntimeError("Receiver pin mismatch")
manifest = ROOT / "SHA256SUMS"
if hashlib.sha256(manifest.read_bytes()).hexdigest() != "7a6922db175fe7dbe5d895863946ed2050eda8cb76593a506fc13828e9fcb9da":
    raise RuntimeError("Fixture manifest mismatch")
FRAMES = {name.replace(chr(92), "/"): digest.lower() for digest, name in
          (line.split("  ", 1) for line in manifest.read_text().splitlines())}


def frame_bytes(path):
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != FRAMES[path.relative_to(ROOT).as_posix()]:
        raise RuntimeError("Frame identity mismatch")
    return data


sys.path.insert(0, str(PACKAGE))
from discovery_r2 import Receiver, REVISION
from receiver22 import Journal
from runtime07 import BoundPeer, Identity
from stream08 import EventState
from wire import unpack, timestamp

SOURCE = "Universe.getPlayerCount"
DAN = "SB12-I-N2-01"
BINDING = {**ENV, PREFIX + "_RECEIVER_REVISION": REVISION,
           PREFIX + "_NATIVE_REVISION": DAN, PREFIX + "_SOURCES": SOURCE}
CHANNEL = 123456789012345678


class FixtureClock(datetime):
    instant = 0

    @classmethod
    def now(cls, tz=None):
        return datetime.fromtimestamp(cls.instant, tz)


class NativeReplay:
    def select(self, name):
        stem = ROOT / "native-byte-fixture" / name
        self.query = unpack(frame_bytes(Path(str(stem) + ".request.bin")))
        self.answer = frame_bytes(Path(str(stem) + ".response.bin"))
        result = unpack(self.answer)["result"]
        if name.startswith("population"):
            self.at = timestamp(result["population"]["observed_at"]) + 1
        else:
            self.at = timestamp(result["observed_at"]) if result else timestamp("2026-12-24T19:00:05Z")
        FixtureClock.instant = self.at

    def exchange(self, frame, deadline):
        assert unpack(frame) == self.query
        assert self.at < deadline
        return self.answer

    def withdraw(self):
        pass


class MatchedApp(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd())))
        self.path = config_file(self.directory, private=str(CHANNEL), enable_events=False)
        settings = json.loads(self.path.read_bytes())
        settings["preferences"]["features"]["administration"] = True
        self.path.write_text(json.dumps(settings), encoding="utf-8")
        self.native = NativeReplay()
        self.native.select("population-without-effective-capacity")
        identity = Identity(DAN, str(uuid4()), "fixture-g1", "2026-12-24T18:00:00Z",
                            frozenset({"session.snapshot", "runtime.extended", "player.resolve"}))
        self.peer = BoundPeer(self.native, identity, lambda: identity, lambda: self.native.at)
        with patch("runtime07.uuid.uuid4", return_value=UUID(self.native.query["request_id"])):
            self.peer.activate(self.native.at + 3.5)
            self.peer.collect(1, self.native.at + 3.5)
        journal = Journal(":memory:")
        events = EventState(":memory:", "fixture", 0)
        self.addCleanup(journal.connection.close)
        self.addCleanup(events.conn.close)
        keys = {scope: BINDING[PREFIX + "_" + scope.upper() + "_TOKEN"].encode()
                for scope in ("observe", "inspect", "events", "status")}
        self.server = Receiver(journal, keys, (str(GUILD), str(OWNER)), lambda: self.native.at,
                               self.peer, None, {SOURCE}, set(), self.peer.sample,
                               {"runtime.extended", "player.resolve"}, events=events,
                               event_operations={"events.stream", "events.ack"})
        self.transport = Peer(None)
        self.transport.session.post.side_effect = self.post
        self.enterContext(patch("aiohttp.ClientSession", return_value=self.transport.session))
        for module in ("switchblade_receiver", "switchblade_services", "switchblade_host"):
            self.enterContext(patch(module + ".datetime", FixtureClock))
        self.change = None
        self.env = {**BINDING, PREFIX + "_CONFIG": str(self.path)}
        self.enterContext(patch.dict(os.environ, self.env, clear=True))

    def post(self, url, *, json, headers, allow_redirects):
        import json as codec
        self.assertEqual(url, BINDING[PREFIX + "_URL"])
        self.assertFalse(allow_redirects)
        credential = headers["Authorization"].removeprefix("Bearer ").encode()
        with patch("receiver22.uuid.uuid4", return_value=UUID(self.native.query["request_id"])):
            response = self.server("POST", "/htll/v3", codec.dumps(json).encode(), credential)
        doc = codec.loads(response)
        if self.change:
            self.change(doc)
        native_id = (self.native.query["request_id"] if doc["operation"] in
                     ("player.resolve", "runtime.extended") else None)
        print("R3", doc["operation"], doc["request_id"], doc["outcome"], native_id, doc["observed_at"])
        return context(200, "application/json", [codec.dumps(doc).encode()])

    async def population(self):
        return await run_app(SimpleNamespace(command="population", config=str(self.path)))

    async def test_census_entrypoint_zero_staleness_and_provenance(self):
        first = await self.population()
        self.assertEqual(first["population"], 3)
        self.assertIsNone(first["capacity"])
        self.assertIsNone(first["occupancy"])
        self.assertIsNone(first["roster_age"])
        self.assertEqual(first["evidence"]["observed_at"], "2026-12-26T07:27:13.998232Z")
        self.assertEqual(first["evidence"]["source"], SOURCE)
        self.assertEqual(first["evidence"]["receiver_revision"], REVISION)
        self.assertEqual(first["evidence"]["native_revision"], DAN)
        print("CENSUS", json.dumps(first))
        def zero(doc):
            if doc["operation"] == "runtime.extended":
                doc["result"]["population"]["value"] = 0
        self.change = zero
        self.assertEqual((await self.population())["population"], 0)
        self.change = None
        self.native.at += 50
        FixtureClock.instant = self.native.at
        self.assertGreater((await self.population())["population_age"], 45)
        self.native.at += 30
        FixtureClock.instant = self.native.at
        self.assertIsNone((await self.population())["population"])

    async def test_normal_bot_private_census_and_identity(self):
        import legacy_host as main
        async with main.AuraBot() as bot:
            await startup(bot, self.env)
            await bot.start_isolated_switchblade()
            cog = bot.get_cog("SwitchbladeIsolated")
            self.assertEqual(len(bot.tree.get_commands()), 23)
            def interaction():
                return SimpleNamespace(id=12345, user=SimpleNamespace(id=OWNER),
                                       guild_id=GUILD, channel_id=CHANNEL,
                                       response=AsyncMock(), followup=AsyncMock())
            with patch.object(bot, "get_channel", return_value=fixture_channel()):
                user = interaction()
                await cog.population.callback(cog, user)
                self.assertIn(SOURCE, user.followup.send.await_args.args[0])
                for case, expected in (("identity-name-case", "Example"), ("identity-uuid", "Example"),
                                       ("offline-unavailable", "No verified online match"),
                                       ("identity-ambiguous", "Ambiguous native identity")):
                    self.native.select(case)
                    user = interaction()
                    await cog.operation.callback(cog, user, "player.resolve", json.dumps(self.native.query["inputs"]))
                    result = user.followup.send.await_args
                    self.assertTrue(result.kwargs["ephemeral"])
                    self.assertIn(expected, result.args[0])
                    if expected == "Example":
                        self.assertIn("2026-12-24T19:00:00Z", result.args[0])
                    print("HANDLER", case, expected)
        self.assertTrue(cog.application.runtime.closed)

    async def test_strict_discovery_and_source_rejection(self):
        for field, value in (("receiver_revision", "SB11-I-R2-01"), ("native_revision", "other")):
            self.change = lambda doc: doc["result"].update({field: value})
            with self.assertRaises(ValueError):
                await self.population()
        for field, value in (("scope", "configured"), ("generation", "wrong"), ("source", "PlayerDB")):
            def replace(doc):
                if doc["operation"] == "runtime.extended":
                    doc["result"]["population"][field] = value
            self.change = replace
            self.assertIsNone((await self.population())["population"])

    async def test_missing_inspect_and_withdrawal_of_cached_state(self):
        env = dict(self.env)
        del env[PREFIX + "_INSPECT_TOKEN"]
        binding = BridgeBinding.from_env(env)
        app = IsolatedApplication(BridgeRuntime(binding), binding, IsolatedConfig.read(self.path))
        self.addAsyncCleanup(app.close)
        await app.start()
        self.assertFalse(app.services().enabled("player.resolve"))
        self.assertEqual((await app.population(actor=OWNER, guild=GUILD))["population"], 3)
        self.peer.withdraw()
        await app.runtime.start()
        self.assertIsNone((await app.population(actor=OWNER, guild=GUILD))["population"])
        self.assertTrue(app.services().enabled("operation.status"))
        self.assertTrue(app.services().enabled("events.ack"))

    async def test_bad_credential_scope_and_identity_correlation(self):
        self.native.select("identity-name-case")
        self.assertIsNone(BridgeBinding.from_env({**self.env, PREFIX + "_RECEIVER_REVISION": "other"}))
        self.assertIsNone(BridgeBinding.from_env({**self.env, PREFIX + "_INSPECT_TOKEN":
                                                  self.env[PREFIX + "_OBSERVE_TOKEN"]}))
        args = SimpleNamespace(command="operation", name="player.resolve", interaction=12345,
                               config=str(self.path), confirm=False, inputs='{"username":"example"}')
        for key, value in (("authority", "PlayerDB"), ("username", "Other"), ("uuid", "unknown")):
            def tamper(doc):
                if doc["operation"] == "player.resolve":
                    doc["result"][key] = value
            self.change = tamper
            self.assertEqual((await run_app(args))["outcome"], "unavailable")
        def corrupt(doc):
            if doc["operation"] == "player.resolve":
                doc["request_id"] = str(uuid4())
        self.change = corrupt
        self.assertEqual((await run_app(args))["outcome"], "unavailable")

    async def test_scope_loss_and_generation_replacement(self):
        binding = BridgeBinding.from_env(self.env)
        app = IsolatedApplication(BridgeRuntime(binding), binding, IsolatedConfig.read(self.path))
        self.addAsyncCleanup(app.close)
        await app.start()
        self.assertEqual((await app.population(actor=OWNER, guild=GUILD))["population"], 3)
        def changed(doc):
            if doc["operation"] == "capabilities.get":
                doc["result"]["game_generation"] = "different"
        self.change = changed
        await app.runtime.start()
        self.assertIsNone((await app.population(actor=OWNER, guild=GUILD))["population"])
        self.change = None
        await app.runtime.start()
        self.assertEqual((await app.population(actor=OWNER, guild=GUILD))["population"], 3)
        self.transport.session.post.side_effect = OSError("fixture receiver unavailable")
        with self.assertRaises(OSError):
            await app.runtime.start()
        self.assertFalse(app.services().capabilities)
        self.transport.session.post.side_effect = None
        self.transport.session.post.return_value = context(403, "application/json", [])
        with self.assertRaises(PermissionError):
            await app.population(actor=OWNER, guild=GUILD)
        self.assertFalse(app.services().enabled("runtime.extended"))

    async def test_restart_status_only_no_effect_credential(self):
        env = dict(self.env)
        del env[PREFIX + "_ADMIN_TOKEN"]
        binding = BridgeBinding.from_env(env)
        config = IsolatedConfig.read(self.path)
        inputs = {"generation": "fixture-g1", "current_name": "Example",
                  "target_uuid": str(uuid4()), "precondition": "test"}
        first = IsolatedApplication(BridgeRuntime(binding), binding, config)
        try:
            oid, created = first.store.claim("interaction:12345", "smp.admit", inputs)
            self.assertTrue(created)
        finally:
            await first.close()
        app = IsolatedApplication(BridgeRuntime(binding), binding, config)
        self.addAsyncCleanup(app.close)
        await app.start()
        response = await app.operation(key="12345", actor=OWNER, guild=GUILD, interaction=12345,
                                       name="smp.admit", inputs=inputs, confirm=False)
        self.assertEqual(response, {"outcome": "uncertain", "prior_operation_id": oid})
        operations = [call.kwargs["json"]["operation"] for call in self.transport.session.post.call_args_list]
        self.assertEqual(operations, ["capabilities.get", "operation.status"])


class RouteRecovery(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory(dir=Path.cwd())))
        self.config = IsolatedConfig.read(config_file(self.directory))
        self.binding = BridgeBinding.from_env(ENV)
        self.row = event()
        self.at = timestamp(self.row["occurred_at"])
        self.events = EventState(":memory:", "fixture", 0)
        self.addCleanup(self.events.conn.close)
        self.events.submit(self.row, ["alpha", "removed"], 1, self.at, "receiver", None)
        self.peer = Peer(None)
        self.enterContext(patch("aiohttp.ClientSession", return_value=self.peer.session))
        self.acks = []
        self.original_post = self.peer.post
        self.peer.session.post.side_effect = self.post

    def post(self, url, *, json, headers, allow_redirects):
        if json["operation"] != "events.ack":
            return self.original_post(url, json=json, headers=headers, allow_redirects=allow_redirects)
        self.assertEqual(headers["Authorization"], "Bearer " + ENV[PREFIX + "_EVENTS_TOKEN"])
        outcomes = decode_header(headers["X-HTLL-Route-Outcomes"])
        self.acks.append((json["inputs"], outcomes))
        receipt = self.events.acknowledge(json["inputs"], outcomes, self.at)
        self.peer.server_cursor = receipt["sequence"]
        if len(self.acks) == 1:
            raise TimeoutError("reply lost after receiver commit")
        import json as codec
        response = dict(protocol_version=3, operation="events.ack", request_id=json["request_id"],
                        observed_at=json["issued_at"], outcome="verified", result=receipt, error=None)
        return context(200, "application/json", [codec.dumps(response).encode()])

    def offer(self, active, delay=0):
        _, data = self.events.plan(self.at + delay, active, None)
        return EventFrame.decode(data.split(b"data: ", 1)[1].strip())

    async def opened(self):
        app = IsolatedApplication(BridgeRuntime(self.binding), self.binding, self.config)
        self.addAsyncCleanup(app.close)
        await app.start(enable_event_worker=False)
        return app

    async def test_inflight_uncertainty_narrowing_exact_ack_after_reopen(self):
        first = await self.opened()
        original = self.offer({"alpha", "removed"})
        await first.receipts.destinations(self.row, sorted(original.routes), 1, wire_plan=original.routes)
        await first.receipts.reserve_delivery(self.row, "alpha")
        await first.close()
        second = await self.opened()
        narrowed = self.offer(set())
        self.assertEqual(await second.handle_frame(narrowed), "ack_unconfirmed")
        self.assertEqual(self.acks[0][1], {"alpha": "uncertain", "removed": "suppressed"})
        self.assertEqual(await second.receipts.cursor(), ("fixture", 0))
        self.assertEqual(self.events.committed(), ("fixture", 1))
        await second.close()
        third = await self.opened()
        self.assertEqual(await third.lease(), "reconciled")
        self.assertEqual(self.acks[0], self.acks[1])
        self.assertIsNone(third.receipts.pending())
        self.assertEqual(await third.receipts.cursor(), self.events.committed())
        self.assertEqual(third.store.db.execute("SELECT count(*) FROM isolated_outbox").fetchone()[0], 0)
        print("R3 replay", self.acks, "publications=0")

    async def test_expiry_narrowing_rejects_widening_or_identity_change(self):
        app = await self.opened()
        original = self.offer({"alpha", "removed"})
        expired = self.offer(set(), 30)
        for frame in (original, expired):
            await app.receipts.destinations(self.row, sorted(frame.routes), 1, wire_plan=frame.routes)
        self.assertEqual(set(expired.routes.values()), {"expired"})
        await app.close()
        reopened = await self.opened()
        for revision, plan in ((1, original.routes), (2, expired.routes), (1, {"alpha": "expired"})):
            with self.assertRaises(ValueError):
                await reopened.receipts.destinations(self.row, sorted(plan), revision, wire_plan=plan)
        with self.assertRaises(ValueError):
            await reopened.receipts.destinations(dict(self.row, event_id=str(uuid4())),
                                                  sorted(expired.routes), 1, wire_plan=expired.routes)
        self.assertEqual(await reopened.handle_frame(expired), "ack_unconfirmed")
        self.assertEqual(self.acks[0][1], expired.routes)
        self.assertEqual(await reopened.lease(), "reconciled")
        self.assertEqual(self.acks[0], self.acks[1])
