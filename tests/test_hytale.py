import asyncio
from contextlib import asynccontextmanager
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID

import aiohttp
import discord

import main
from cogs.hytale import Config, Hytale, OWNER_ID, TLL_GUILD_ID
from htll_publication import COMMANDS, publish
from hytale_bridge import (
    BridgeClient, Detail, HttpsTransport, MAX_RESPONSE_BYTES,
    Operation, Origin, Outcome, Target,
)
from hytale_simulator import Simulator


OWNER = OWNER_ID
GUILD = TLL_GUILD_ID
OTHER = 820000000000000003
SECRET = "isolated-synthetic-token-with-no-authority-27"
ENABLED = {
    "AURA_HYTALE_OWNER_ID": str(OWNER),
    "AURA_HYTALE_GUILD_ID": str(GUILD),
    "AURA_HYTALE_ENABLED": "true",
    "AURA_HYTALE_BRIDGE_URL": "https://receiver.invalid/diagnostics",
    "AURA_HYTALE_BRIDGE_TOKEN": SECRET,
}
PUBLISH = {**ENABLED, "AURA_HYTALE_PUBLISH_COMMANDS": "true"}


def interaction(user=OWNER, guild=GUILD, *, admin=False):
    return SimpleNamespace(
        user=SimpleNamespace(id=user, guild_permissions=SimpleNamespace(administrator=admin)),
        guild_id=guild,
        response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
        followup=SimpleNamespace(send=AsyncMock()),
    )


async def invoke(cog, name, itx):
    await getattr(cog, name).callback(cog, itx)


class OwnerAndDiagnosticsTests(unittest.IsolatedAsyncioTestCase):
    async def test_owner_gets_public_ping_and_status(self):
        sim = Simulator()
        cog = Hytale(Mock(), Config.from_env(ENABLED), client=BridgeClient(sim))
        self.addAsyncCleanup(cog.cog_unload)
        for name, op in (("ping", Operation.PING), ("status", Operation.STATUS)):
            itx = interaction()
            await invoke(cog, name, itx)
            itx.response.defer.assert_awaited_once_with(ephemeral=False)
            itx.followup.send.assert_awaited_once()
            call = itx.followup.send.call_args
            self.assertFalse(call.kwargs["ephemeral"])
            self.assertEqual(call.kwargs["allowed_mentions"].to_dict(), {"parse": []})
            if name == "ping":
                self.assertEqual(call.kwargs["embed"].footer.text, "A.U.R.A. × HTLL | v0.2.2")
                self.assertIn("Simulated", call.kwargs["embed"].description)
            else:
                embeds = call.kwargs["embeds"]
                self.assertEqual(len(embeds), 1)
                self.assertIn("Simulated", embeds[0].fields[0].value)
                self.assertIn("Gameplay readiness    Unknown ⚪", embeds[0].fields[1].value)
            request = sim.requests[-1]
            self.assertEqual(request.operation, op)
            self.assertEqual(UUID(request.request_id).version, 4)
            self.assertEqual(request.body()["inputs"], {})
        self.assertNotEqual(sim.requests[0].request_id, sim.requests[1].request_id)

    async def test_nonowners_admin_and_wrong_context_are_denied(self):
        sim = Simulator()
        cog = Hytale(Mock(), Config.from_env(ENABLED), client=BridgeClient(sim))
        self.addAsyncCleanup(cog.cog_unload)
        for user, guild, admin in (
            (OTHER, GUILD, False), (OTHER, GUILD, True),
            (OWNER, OTHER, True), (OWNER, None, False),
        ):
            for command in ("ping", "status"):
                itx = interaction(user, guild, admin=admin)
                await invoke(cog, command, itx)
                itx.response.send_message.assert_awaited_once_with("Access denied.", ephemeral=True)
                itx.response.defer.assert_not_awaited()
                itx.followup.send.assert_not_awaited()
        self.assertEqual(sim.requests, [])

    async def test_environment_cannot_replace_owner_or_guild(self):
        config = Config.from_env({**ENABLED, "AURA_HYTALE_OWNER_ID": str(OTHER), "AURA_HYTALE_GUILD_ID": str(OTHER)})
        cog = Hytale(Mock(), config)
        wrong = interaction(OTHER, OTHER, admin=True)
        await invoke(cog, "status", wrong)
        wrong.response.send_message.assert_awaited_once_with("Access denied.", ephemeral=True)
        owner = interaction()
        await invoke(cog, "status", owner)
        self.assertFalse(owner.followup.send.call_args.kwargs["ephemeral"])
        self.assertIn("Secure Connection     Unknown ⚪", owner.followup.send.call_args.kwargs["embeds"][0].fields[0].value)

    async def test_disabled_and_missing_transport_remain_public_and_make_no_request(self):
        sim = Simulator()
        for env in (
            {**ENABLED, "AURA_HYTALE_ENABLED": "false"},
            {**ENABLED, "AURA_HYTALE_ENABLED": "TRUE"},
            {**ENABLED, "AURA_HYTALE_BRIDGE_TOKEN": ""},
            {**ENABLED, "AURA_HYTALE_BRIDGE_URL": "http://receiver.invalid/x"},
        ):
            config = Config.from_env(env)
            cog = Hytale(Mock(), config, client=BridgeClient(sim) if not config.enabled else None)
            self.addAsyncCleanup(cog.cog_unload)
            for command in ("ping", "status"):
                itx = interaction()
                await invoke(cog, command, itx)
                call = itx.followup.send.call_args
                self.assertFalse(call.kwargs["ephemeral"])
                if command == "ping":
                    self.assertIn("Secure Connection     Unknown ⚪", call.kwargs["embed"].description)
                else:
                    self.assertIn("Secure Connection     Unknown ⚪", call.kwargs["embeds"][0].fields[0].value)
        self.assertEqual(sim.requests, [])

    async def test_failure_diagnostics_and_secret_redaction(self):
        for fault in ("401", "unreachable", "incompatible", "wrong_id", "untrusted_data", "bad_json"):
            cog = Hytale(Mock(), Config.from_env(ENABLED), client=BridgeClient(Simulator(fault)))
            self.addAsyncCleanup(cog.cog_unload)
            itx = interaction()
            await invoke(cog, "status", itx)
            call = itx.followup.send.call_args
            body = str([e.to_dict() for e in call.kwargs["embeds"]])
            self.assertIn("Secure Connection     Unknown ⚪", call.kwargs["embeds"][0].fields[0].value)
            for forbidden in (SECRET, "synthetic-private-token-value", "authentication rejected", "request_id"):
                self.assertNotIn(forbidden, body)
            self.assertFalse(call.kwargs["ephemeral"])
        config = Config.from_env(ENABLED)
        self.assertNotIn(SECRET, repr(config))
        self.assertNotIn(ENABLED["AURA_HYTALE_BRIDGE_URL"], repr(config))
        client = SimpleNamespace(query=AsyncMock(side_effect=RuntimeError(SECRET)))
        cog = Hytale(Mock(), config, client=client)
        itx = interaction()
        with self.assertLogs("cogs.hytale", "WARNING") as log:
            await invoke(cog, "ping", itx)
        self.assertNotIn(SECRET, " ".join(log.output))
        self.assertNotIn(SECRET, itx.followup.send.call_args.kwargs["embed"].description)
        self.assertIn("Unknown", itx.followup.send.call_args.kwargs["embed"].description)

    def test_rejects_unsafe_configuration(self):
        for url in (
            "http://host.invalid/route", "https://user:pass@host.invalid/route",
            "https://host.invalid/route?token=fake", "https://host.invalid/route#x",
            "https://host.invalid:99999/route", "https://host.invalid:0/route",
            "https://host.invalid/route\r\n", "https://host.invalid",
            "https://host.invalid\\malformed/route",
        ):
            self.assertIsNone(Target.from_values(url, SECRET))
        for token in ("", "short", "a" * 31 + "\r\n", "a" * 260):
            self.assertIsNone(Target.from_values(ENABLED["AURA_HYTALE_BRIDGE_URL"], token))


class ClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_wire_outcomes_and_validation(self):
        for fault, outcome, detail in (
            ("healthy", Outcome.SUCCESS, Detail.RECEIVER_REPORTED),
            ("degraded", Outcome.SUCCESS, Detail.RECEIVER_REPORTED),
            ("401", Outcome.FAILURE, Detail.AUTHENTICATION_REJECTED),
            ("403", Outcome.FAILURE, Detail.AUTHENTICATION_REJECTED),
            ("429", Outcome.UNAVAILABLE, Detail.RECEIVER_REPORTED),
            ("503", Outcome.UNAVAILABLE, Detail.RECEIVER_REPORTED),
            ("302", Outcome.FAILURE, Detail.INVALID_RESPONSE),
            ("bad_json", Outcome.FAILURE, Detail.INVALID_RESPONSE),
            ("duplicate_key", Outcome.FAILURE, Detail.INVALID_RESPONSE),
            ("incompatible", Outcome.FAILURE, Detail.INCOMPATIBLE_PROTOCOL),
            ("wrong_id", Outcome.UNCERTAIN, Detail.CORRELATION_MISMATCH),
            ("wrong_operation", Outcome.UNCERTAIN, Detail.CORRELATION_MISMATCH),
            ("unreachable", Outcome.UNAVAILABLE, Detail.UNREACHABLE),
            ("interrupted", Outcome.UNCERTAIN, Detail.INTERRUPTED),
            ("failure", Outcome.FAILURE, Detail.RECEIVER_REPORTED),
            ("unavailable", Outcome.UNAVAILABLE, Detail.RECEIVER_REPORTED),
            ("uncertain", Outcome.UNCERTAIN, Detail.RECEIVER_REPORTED),
            ("untrusted_data", Outcome.FAILURE, Detail.INVALID_RESPONSE),
        ):
            with self.subTest(fault=fault):
                sim = Simulator(fault)
                client = BridgeClient(sim)
                result = await client.query(Operation.STATUS)
                self.assertEqual((result.outcome, result.detail), (outcome, detail))
                self.assertEqual(result.request_id, sim.requests[0].request_id)
                self.assertEqual(result.origin, Origin.SIMULATED)
                self.assertEqual(len(sim.requests), 1)
                await client.close()

    async def test_dispatch_timeout_is_uncertain_and_cleans_up(self):
        sim = Simulator(hold=asyncio.Event())
        client = BridgeClient(sim, timeout=0.05)
        self.addAsyncCleanup(client.close)
        result = await client.query(Operation.PING)
        self.assertEqual((result.outcome, result.detail), (Outcome.UNCERTAIN, Detail.TIMEOUT))
        self.assertEqual((sim.active, sim.finished), (0, 1))

    async def test_parallel_requests_keep_ids_and_bound_work(self):
        hold = asyncio.Event()
        sim = Simulator(hold=hold)
        client = BridgeClient(sim)
        self.addAsyncCleanup(client.close)
        ops = [Operation.PING, Operation.STATUS, Operation.STATUS, Operation.PING]
        pending = [asyncio.create_task(client.query(op)) for op in ops]
        try:
            await asyncio.wait_for(sim.entered.wait(), 1)
            overloaded = await client.query(Operation.STATUS)
            self.assertEqual(overloaded.detail, Detail.BUSY)
            self.assertEqual(sim.active, 2)
        finally:
            hold.set()
            results = await asyncio.gather(*pending)
        self.assertEqual(sim.peak_active, 2)
        self.assertEqual(len({r.request_id for r in results}), len(ops))
        self.assertEqual([r.operation for r in results], ops)
        self.assertEqual({r.request_id for r in results}, {r.request_id for r in sim.requests})

    async def test_close_cancels_inflight_work_and_rejects_new_work(self):
        sim = Simulator(hold=asyncio.Event())
        client = BridgeClient(sim)
        pending = asyncio.create_task(client.query(Operation.STATUS))
        await asyncio.wait_for(sim.entered.wait(), 1)
        await client.close()
        with self.assertRaises(asyncio.CancelledError):
            await pending
        self.assertEqual((sim.active, sim.finished), (0, 1))
        self.assertEqual((await client.query(Operation.PING)).detail, Detail.CLOSED)

    async def test_raw_or_mutating_operations_have_no_adapter(self):
        client = BridgeClient(Simulator())
        self.addAsyncCleanup(client.close)
        for operation in ("bridge.ping", "hytale.grant", "console", None):
            with self.assertRaises(ValueError):
                await client.query(operation)


class HttpsTransportTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    @asynccontextmanager
    async def _session(record, **options):
        record["options"] = options
        try:
            def post(url, *, json, headers, allow_redirects):
                record.update(url=url, payload=json, headers=headers, redirects=allow_redirects)
                return HttpsTransportTests._response(record)
            yield SimpleNamespace(post=post)
        finally:
            record["session_closed"] = True

    @staticmethod
    @asynccontextmanager
    async def _response(record):
        payload = record["payload"]
        reply = {
            "protocol_version": 1, "request_id": payload["request_id"],
            "operation": payload["operation"], "outcome": "success",
            "result": {"receiver": "ready"},
        }
        body = record.get("body", json.dumps(reply).encode())

        async def chunks(_):
            record["entered"].set()
            if "hold" in record:
                await record["hold"].wait()
            for i in range(0, len(body), 2048):
                yield body[i:i+2048]

        try:
            yield SimpleNamespace(
                status=record.get("status", 200),
                content_type=record.get("content_type", "application/json"),
                headers=record.get("response_headers", {}),
                content_length=record.get("content_length"),
                content=SimpleNamespace(iter_chunked=chunks),
            )
        finally:
            record["response_closed"] = True

    async def test_https_adapter_wire_auth_bounds_and_context_cleanup(self):
        target = Target.from_values(ENABLED["AURA_HYTALE_BRIDGE_URL"], SECRET)
        client = BridgeClient(HttpsTransport(target))
        self.addAsyncCleanup(client.close)
        for inputs, result_detail, result_outcome in (
            ({}, Detail.RECEIVER_REPORTED, Outcome.SUCCESS),
            ({"status": 401}, Detail.AUTHENTICATION_REJECTED, Outcome.FAILURE),
            ({"status": 307}, Detail.INVALID_RESPONSE, Outcome.FAILURE),
            ({"response_headers": {"Content-Encoding": "gzip"}}, Detail.INVALID_RESPONSE, Outcome.FAILURE),
            ({"content_type": "text/plain"}, Detail.INVALID_RESPONSE, Outcome.FAILURE),
            ({"content_length": MAX_RESPONSE_BYTES + 1}, Detail.INVALID_RESPONSE, Outcome.FAILURE),
            ({"body": b"x" * (MAX_RESPONSE_BYTES + 1)}, Detail.INVALID_RESPONSE, Outcome.FAILURE),
        ):
            with self.subTest(inputs=tuple(inputs)):
                record = {"entered": asyncio.Event(), **inputs}
                with patch("hytale_bridge.aiohttp.ClientSession", side_effect=lambda **kw: self._session(record, **kw)) as session:
                    result = await client.query(Operation.PING)
                session.assert_called_once()
                self.assertEqual((result.detail, result.outcome), (result_detail, result_outcome))
                self.assertEqual(result.origin, Origin.HTTPS)
                self.assertTrue(record["session_closed"] and record["response_closed"])
                self.assertEqual(record["url"], target.url)
                self.assertEqual(record["headers"]["Authorization"], "Bearer " + SECRET)
                self.assertFalse(record["redirects"])
                self.assertFalse(record["options"]["trust_env"])
                self.assertFalse(record["options"]["auto_decompress"])
                self.assertEqual(record["options"]["timeout"].total, 5.0)
                self.assertEqual(record["payload"], {"protocol_version": 1, "request_id": result.request_id,
                                                      "operation": "bridge.ping", "inputs": {}})
                self.assertNotIn(SECRET, repr(result))

    async def test_https_contexts_close_on_timeout(self):
        target = Target.from_values(ENABLED["AURA_HYTALE_BRIDGE_URL"], SECRET)
        client = BridgeClient(HttpsTransport(target), timeout=0.05)
        self.addAsyncCleanup(client.close)
        record = {"entered": asyncio.Event(), "hold": asyncio.Event()}
        with patch("hytale_bridge.aiohttp.ClientSession", side_effect=lambda **kw: self._session(record, **kw)):
            result = await client.query(Operation.STATUS)
        self.assertEqual((result.outcome, result.detail), (Outcome.UNCERTAIN, Detail.TIMEOUT))
        self.assertTrue(record["response_closed"] and record["session_closed"])


class StartupAndRegistrationTests(unittest.IsolatedAsyncioTestCase):
    async def boot(self, env, *, fail=False):
        bot = main.AuraBot()
        await bot.__aenter__()
        self.addAsyncCleanup(bot.__aexit__, None, None, None)
        bot.presence_pool = ["isolated presence"]
        names = []
        load = bot.load_extension

        async def load_and_record(name):
            names.append(name)
            if name == "cogs.hytale" and fail:
                raise ImportError(SECRET)
            await load(name)

        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(bot.settings, "refresh", AsyncMock()),
            patch.object(bot, "load_extension", side_effect=load_and_record),
            patch.object(main.settings_refresh, "start") as refresh_start,
            patch("aiohttp.ClientSession", side_effect=AssertionError("unexpected startup networking")) as network,
        ):
            await bot.setup_hook()
        network.assert_not_called()
        refresh_start.assert_called_once()
        self.assertEqual(names, [*main.INITIAL_EXTENSIONS, "cogs.hytale"])
        self.assertEqual(len(bot.tree.get_commands()), 23)
        self.assertTrue(set(main.INITIAL_EXTENSIONS).issubset(bot.extensions))
        return bot

    async def test_htll_loads_last_guild_only_and_unloads(self):
        bot = await self.boot(ENABLED)
        cog = bot.get_cog("Hytale")
        guild = discord.Object(id=GUILD)
        self.assertEqual({c.name for c in bot.tree.get_commands(guild=guild)}, set(COMMANDS))
        self.assertIs(bot.tree.get_command("htll-ping", guild=guild), cog.ping)
        self.assertIsNone(bot.tree.get_command("htll-ping"))
        self.assertIsNone(bot.tree.get_command("htll-status", guild=discord.Object(id=OTHER)))
        await bot.unload_extension("cogs.hytale")
        self.assertEqual(bot.tree.get_commands(guild=guild), [])
        self.assertEqual(len(bot.extensions), 15)

    async def test_absent_invalid_and_disabled_transport_allow_startup(self):
        for env in ({}, {"AURA_HYTALE_ENABLED": "true"}, {**ENABLED, "AURA_HYTALE_BRIDGE_TOKEN": "bad"}):
            bot = await self.boot(env)
            self.assertIsNone(bot.get_cog("Hytale")._client)
            await bot.close()

    async def test_listener_publication_is_optional_and_isolated(self):
        bot = await self.boot(ENABLED)
        cog = bot.get_cog("Hytale")
        self.assertIn(cog.sync_commands, bot.extra_events["on_ready"])
        with patch.dict(cog.sync_commands.__globals__, {"publish": AsyncMock()}) as runtime:
            await cog.sync_commands()
            runtime["publish"].assert_not_awaited()
        bot = await self.boot(PUBLISH)
        cog = bot.get_cog("Hytale")
        bot._connection.application_id = 999
        with patch.dict(cog.sync_commands.__globals__, {"publish": AsyncMock(side_effect=RuntimeError(SECRET))}) as runtime:
            with self.assertLogs(level="WARNING") as logs:
                await cog.sync_commands()
                await cog.sync_commands()
            runtime["publish"].assert_awaited_once()
            self.assertNotIn(SECRET, " ".join(logs.output))
        self.assertEqual(len(bot.tree.get_commands()), 23)

    async def test_failed_extension_preserves_ordinary_ready(self):
        bot = await self.boot(ENABLED, fail=True)
        with (
            patch.object(main, "bot", bot),
            patch.object(bot, "change_presence", AsyncMock()),
            patch.object(bot.tree, "sync", AsyncMock(return_value=[])) as sync,
            patch.object(main.autopost_loop, "is_running", return_value=False),
            patch.object(main.autopost_loop, "start") as autopost,
        ):
            await main.on_ready()
        sync.assert_awaited_once_with()
        autopost.assert_called_once()
        self.assertIsNone(bot.get_cog("Hytale"))


class Registry:
    def __init__(self):
        self.global_rows = [{"id": "1", "name": "ordinary", "type": 1}]
        self.guild_rows = [{"id": "2", "name": "local", "type": 1}]
        self.writes = []

    async def get_global_commands(self, app):
        return [dict(row) for row in self.global_rows]

    async def get_guild_commands(self, app, guild):
        return [dict(row) for row in self.guild_rows]

    async def upsert_guild_command(self, app, guild, *, payload):
        self.writes.append(("POST", payload["name"]))
        row = {**payload, "id": str(len(self.guild_rows) + 10), "application_id": str(app), "guild_id": str(guild)}
        self.guild_rows.append(row)
        return row

    async def request(self, route, *, json):
        assert route.method == "PATCH"
        command_id = int(route.url.rsplit("/", 1)[-1])
        payload = json
        self.writes.append(("PATCH", command_id))
        row = next(row for row in self.guild_rows if row["id"] == str(command_id))
        row.update(payload)
        return row


class PublicationTests(unittest.IsolatedAsyncioTestCase):
    async def test_populated_scope_keeps_other_commands_and_is_idempotent(self):
        http = Registry()
        before = dict(http.guild_rows[0])
        results = await publish(http, 999, GUILD, {})
        self.assertEqual([r.outcome for r in results], ["created", "created"])
        self.assertEqual(http.guild_rows[0], before)
        self.assertEqual(http.writes, [("POST", "htll-ping"), ("POST", "htll-status")])
        results = await publish(http, 999, GUILD, {})
        self.assertEqual([r.outcome for r in results], ["already-verified", "already-verified"])
        self.assertEqual(len(http.writes), 2)

    async def test_unowned_collision_stops_only_affected_command(self):
        http = Registry()
        http.guild_rows.append({"id": "8", "name": "htll-ping", "type": 1, "description": "other"})
        results = await publish(http, 999, GUILD, {})
        self.assertEqual([r.outcome for r in results], ["collision", "created"])
        self.assertEqual(http.writes, [("POST", "htll-status")])
        self.assertEqual(http.guild_rows[1]["description"], "other")

    async def test_known_owned_id_is_edited_in_place(self):
        http = Registry()
        http.guild_rows.append({"id": "8", "name": "htll-ping", "type": 1, "application_id": "999", "guild_id": str(GUILD)})
        results = await publish(http, 999, GUILD, {"htll-ping": "8"})
        self.assertEqual((results[0].outcome, results[0].command_id), ("updated", "8"))
        self.assertEqual(http.writes[0], ("PATCH", 8))

    async def test_global_collision_and_stale_owned_id_are_held(self):
        http = Registry()
        http.global_rows.append({"id": "9", "name": "htll-ping", "type": 1})
        results = await publish(http, 999, GUILD, {"htll-status": "10"})
        self.assertEqual([r.outcome for r in results], ["collision", "owned-id-mismatch"])
        self.assertEqual(http.writes, [])

    async def test_unrelated_registry_drift_stops_remaining_publication(self):
        http = Registry()
        original = http.upsert_guild_command

        async def concurrent_edit(*args, **kwargs):
            row = await original(*args, **kwargs)
            http.guild_rows[0]["description"] = "changed concurrently"
            return row

        http.upsert_guild_command = concurrent_edit
        with self.assertRaisesRegex(RuntimeError, "reconciliation"):
            await publish(http, 999, GUILD, {})
        self.assertEqual(len(http.writes), 1)
