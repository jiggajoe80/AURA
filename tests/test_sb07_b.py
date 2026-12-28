import copy
import json
from json import dumps
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from uuid import uuid4

from switchblade import GUILD, OWNER, Preferences, as_wire_utc, community
from switchblade_host import PREFIX, BridgeBinding, isolated_probe, project_runtime, strict_json
from switchblade_local import LocalEventReceipts, LocalPreferences
from test_sb05 import UID, startup
from test_switchblade_candidate import V

GEN = "fixture-game"
RECEIVER = "SB11-I-R3-01"
NATIVE = "SB12-I-N2-01"
URL = "https://isolated.example/htll/v3"
ENV = {
    PREFIX + "_RELEASE": RECEIVER + "/" + NATIVE,
    PREFIX: "isolated", PREFIX + "_URL": URL,
    PREFIX + "_RECEIVER_REVISION": RECEIVER, PREFIX + "_NATIVE_REVISION": NATIVE,
    PREFIX + "_SOURCES": "native_session", PREFIX + "_OBSERVE_TOKEN": "a" * 32,
    PREFIX + "_INSPECT_TOKEN": "b" * 32, PREFIX + "_STATUS_TOKEN": "c" * 32,
    PREFIX + "_RELAY_TOKEN": "d" * 32, PREFIX + "_EVENTS_TOKEN": "e" * 32,
    PREFIX + "_ADMIN_TOKEN": "f" * 32,
}


class WireFixture:
    def __init__(self):
        self.session = Mock(close=AsyncMock())
        self.session.__aenter__ = AsyncMock(return_value=self.session)
        self.session.__aexit__ = AsyncMock(return_value=False)
        self.session.post.side_effect = self.post
        self.frames = []
        self.peer = True
        self.revision = RECEIVER
        self.fail_inspect = False

    def post(self, url, *, json, headers, allow_redirects):
        assert url == URL and allow_redirects is False
        operation = json["operation"]
        scope = {
            "capabilities.get": "OBSERVE", "runtime.extended": "OBSERVE", "player.resolve": "INSPECT",
            "smp.admit": "ADMIN", "operation.status": "STATUS", "chat.send": "RELAY",
        }[operation]
        assert headers["Authorization"] == "Bearer " + ENV[f"{PREFIX}_{scope}_TOKEN"]
        status = 403 if operation == "player.resolve" and self.fail_inspect else 200
        result = {
            "protocol_version": 3, "operation": operation, "request_id": json["request_id"],
            "observed_at": json["issued_at"], "outcome": "verified", "error": None,
        }
        if "operation_id" in json:
            result["operation_id"] = json["operation_id"]
        if operation == "capabilities.get":
            result["result"] = dict(
                receiver_revision=self.revision, native_revision=NATIVE if self.peer else None,
                game_generation=GEN if self.peer else None, protocols=[1, 2, 3],
                features=[dict(name=name, version=1, state="available") for name in (
                    "runtime.extended", "player.resolve", "smp.admit", "operation.status", "chat.send", "events.ack",
                )],
            )
        elif operation == "runtime.extended":
            cell = dict(state="current", value=3, observed_at=json["issued_at"], generation=GEN,
                        source="native_session", scope="all_connected", age_seconds=0)
            result["result"] = dict(population=cell, roster=dict(state="unknown", value=None),
                                    capacity=dict(state="unknown", value=None), occupancy=dict(state="unknown", value=None))
        elif operation == "player.resolve":
            result["result"] = dict(uuid=UID, username="Example", authority="native_session", connection="online")
        else:
            result["result"] = dict(stage="uncertain" if operation == "operation.status" else "verified")
        if operation == "smp.admit":
            self.frames.append({"request": copy.deepcopy(json), "reply": None, "status": None})
            raise TimeoutError()
        self.frames.append({"request": copy.deepcopy(json), "reply": None if status != 200 else copy.deepcopy(result),
                            "status": status})
        content = dumps(result).encode()
        async def read_chunks(_):
            yield content
        ctx = MagicMock()
        ctx.__aenter__.return_value = SimpleNamespace(
            status=status, content_type="application/json", content_length=len(content), headers={},
            content=SimpleNamespace(iter_chunked=read_chunks),
        )
        return ctx


class IsolatedHost(unittest.IsolatedAsyncioTestCase):
    async def test_bench_entrypoint_performs_only_read_only_discovery_and_snapshot(self):
        fixture = WireFixture()
        with patch("aiohttp.ClientSession", return_value=fixture.session):
            report = await isolated_probe(BridgeBinding.from_env(ENV))
        self.assertEqual([row["request"]["operation"] for row in fixture.frames],
                         ["capabilities.get", "runtime.extended"])
        self.assertEqual(report["snapshot_fields"], {"population": True, "roster": False, "capacity": False})

    async def test_default_and_invalid_binding_remain_dormant(self):
        import legacy_host as main
        for env in ({}, {**ENV, PREFIX + "_URL": "https://isolated.example/htll/v3?x=y"}):
            async with main.AuraBot() as bot:
                await startup(bot, env)
                self.assertFalse(hasattr(bot, "switchblade_runtime"))
                self.assertEqual(len(bot.tree.get_commands()), 23)
        self.assertIsNone(BridgeBinding.from_env({**ENV, PREFIX + "_STATUS_TOKEN": ENV[PREFIX + "_OBSERVE_TOKEN"]}))

    async def test_normal_host_scoped_reads_snapshot_withdrawal_and_status(self):
        import legacy_host as main
        settings = copy.deepcopy(V["initial"])
        settings["features"]["administration"] = True
        fixture = WireFixture()
        with TemporaryDirectory(dir=Path.cwd()) as temp, patch("aiohttp.ClientSession", return_value=fixture.session) as session:
            store = LocalPreferences(Path(temp) / "operations.sqlite", settings)
            try:
                async with main.AuraBot() as bot:
                    await startup(bot, ENV)
                    runtime = bot.switchblade_runtime
                    self.assertIsNone(bot.get_cog("SwitchbladeCandidate"))
                    session.assert_not_called()
                    await runtime.start()
                    services = runtime.services(Preferences(store), store)
                    snapshot = await services.snapshots.get()
                    now = datetime.now(timezone.utc)
                    visible = community(snapshot, GEN, now, settings)
                    self.assertEqual((visible["population"], visible["capacity"]), (3, None))
                    self.assertEqual((await services.snapshots.get()), snapshot)
                    args = dict(key="identity", actor=OWNER, guild=GUILD, interaction=23, name="player.resolve",
                                inputs={"username": "example"}, prefs=settings, confirm=False)
                    self.assertEqual((await services.operation(**args))["result"]["uuid"], UID)
                    fixture.fail_inspect = True
                    self.assertEqual((await services.operation(**args))["outcome"], "unavailable")
                    self.assertFalse(services.enabled("player.resolve"))
                    self.assertTrue(services.enabled("operation.status"))

                    change = dict(args, key="one-effect", name="smp.admit",
                                  inputs=dict(target_uuid=UID, current_name="Example", precondition="ref", generation=GEN),
                                  confirm=True)
                    lost = await services.operation(**change)
                    self.assertEqual(lost["outcome"], "uncertain")
                    fixture.peer = False
                    await runtime.start()
                    self.assertFalse(services.enabled("runtime.extended"))
                    self.assertTrue(services.enabled("operation.status"))
                    recovered = await services.operation(**change)
                    self.assertEqual(recovered["prior_operation_id"], lost["operation_id"])
                    self.assertEqual(recovered["result"]["stage"], "uncertain")
                    writes = [frame for frame in fixture.frames if frame["request"]["operation"] == "smp.admit"]
                    self.assertEqual(len(writes), 1)
                    self.assertEqual(fixture.frames[-1]["request"]["inputs"], {"operation_id": lost["operation_id"]})
                    selected = {"wire": "G2.2 / SB05-M1", "evidence": "synthetic scoped HTTPS",
                                "frames": fixture.frames}
                    print("SB07_BRIDGE_FIXTURE " + json.dumps(selected, separators=(",", ":")), flush=True)
                    fixture.revision = "other"
                    with self.assertRaises(ValueError):
                        await runtime.start()
                    self.assertFalse(runtime.port.capabilities)
                self.assertTrue(runtime.closed)
            finally:
                store.close()

    async def test_bound_chat_and_durable_event_receipts_do_not_republish_after_ack_loss(self):
        import legacy_host as main
        settings = copy.deepcopy(V["initial"])
        settings["features"].update(chat_enabled=True, discord_to_hytale=True, hytale_to_discord=True)
        settings["destinations"]["chat_channels"] = ["100"]
        fixture = WireFixture()
        with TemporaryDirectory(dir=Path.cwd()) as temp, patch("aiohttp.ClientSession", return_value=fixture.session):
            store = LocalPreferences(Path(temp) / "operations.sqlite", settings)
            ack = AsyncMock(side_effect=[TimeoutError(), True])
            path = Path(temp) / "events.sqlite"
            pub = AsyncMock()
            try:
                async with main.AuraBot() as bot:
                    await startup(bot, ENV)
                    runtime = bot.switchblade_runtime
                    await runtime.start()
                    now = datetime.now(timezone.utc)
                    event = dict(event_version=1, event_id=str(uuid4()), sequence=2, epoch="fixture", game_generation=GEN,
                                 type="chat.global", occurred_at=as_wire_utc(now), expires_at=as_wire_utc(now+timedelta(seconds=20)),
                                 origin="hytale", audience="tll_public",
                                 payload=dict(session="s1", display_name="Example", text="Fixture message", message_id="m1"))

                    class Stream:
                        authenticated = True

                        async def __aiter__(self):
                            yield event

                    for expected in ("ack_unconfirmed", "delivered"):
                        journal = LocalEventReceipts(path, "fixture", 1, ack)
                        try:
                            services = runtime.services(Preferences(store), store, journal=journal, publish=pub)
                            self.assertEqual(await runtime.consume_events(services, Stream()), [expected])
                            self.assertEqual(await journal.cursor(), ("fixture", 2 if expected == "delivered" else 1))
                        finally:
                            journal.close()
                    pub.assert_awaited_once()
                    self.assertEqual(ack.await_count, 2)
                    message = dict(guild=GUILD, channel=100, message=100, sender=200, display="Example", text="Fixture")
                    service = runtime.services(Preferences(store), store)
                    self.assertEqual(await runtime.submit_chat(service, **dict(message, channel=888)), "suppressed")
                    self.assertEqual(await runtime.submit_chat(service, **message), "verified")
                    self.assertEqual(await runtime.submit_chat(service, **message), "status-only")
                    self.assertEqual(sum(row["request"]["operation"] == "chat.send" for row in fixture.frames), 1)
                    print("SB07_EVENT_FIXTURE " + json.dumps({
                        "evidence": "synthetic stream with persisted local receipts",
                        "event": event, "ack_after_restart": "delivered", "publications": 1,
                    }, separators=(",", ":")), flush=True)
            finally:
                store.close()

    def test_strict_json_and_independent_evidence_projection(self):
        for bad in (b'{"a":1,"a":2}', b'{"a":1e999}', b'{"a":NaN}', b'[]',
                    b'{"a":' + b'[' * 13 + b'0' + b']' * 13 + b'}'):
            with self.assertRaises(ValueError):
                strict_json(bad)
        now = datetime.now(timezone.utc)
        count = dict(state="last_observed", value=3, observed_at=as_wire_utc(now-timedelta(seconds=50)),
                     generation=GEN, source="native_session", scope="all_connected", age_seconds=50)
        raw = dict(population=count, roster=dict(count, generation="old"),
                   capacity=dict(count, source="unverified"), occupancy=dict(value=0.12))
        snap = project_runtime(raw, GEN, {"native_session"})
        public = community(snap, GEN, now, V["initial"])
        self.assertEqual((public["population"], public["population_age"]), (3, 50))
        self.assertEqual((public["capacity"], public["occupancy"], public["worlds"]), (None, None, []))
        self.assertIsNone(community(snap, GEN, now+timedelta(seconds=26), V["initial"])["population"])
