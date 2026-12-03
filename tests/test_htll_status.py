"""Sprint 03-A integration, renderer and v2 contract qualification."""
from copy import deepcopy
from datetime import datetime, timezone
import asyncio
from json import loads, dumps
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

import hytale_bridge as hb
from cogs.hytale import Config, Hytale
from htll_dashboard import render_dashboard as render_production_dashboard, render_ping, _duration, _restart
from htll_snapshot import decode_snapshot, Population, Snapshot
from test_hytale import ENABLED, invoke, interaction


FIXTURES = Path(__file__).with_name("htll_fixtures")
NOW = datetime(2026, 12, 2, 23, 0, tzinfo=timezone.utc)
STATUS_ENV = {**ENABLED, "AURA_HTLL_SNAPSHOT_URL": "https://receiver.invalid/htll/v2"}


def fixture(name):
    return loads((FIXTURES / name).read_text(encoding="utf-8"))


def sample():
    return fixture("Snapshot.Full.json")["result"]


def render_dashboard(*args, **kwargs):
    return render_production_dashboard(*args, version="0.2.2", **kwargs)


def flat(embeds):
    fields = {}
    for field in embeds[0].fields:
        if field.name in ("System Status", "Hytale Runtime"):
            for line in field.value.splitlines()[1:-1]:
                label, value = line.split("  ", 1)
                fields[label] = value.strip()
        elif field.name == "Community Activity":
            fields["Players online"] = field.value.split("\n", 1)[1]
        else:
            fields[field.name.split(" ", 1)[1]] = field.value
    return fields


class SnapshotTests(unittest.TestCase):
    def test_full_partial_empty_and_stale_evidence(self):
        full = decode_snapshot(sample(), NOW)
        self.assertEqual(full.population, Population(("River Fox",), ("Harbor Owl",)))
        self.assertEqual(full.fields["readiness"], "greenlight")
        self.assertEqual(full.fields["capacity"], 80)
        partial = decode_snapshot(fixture("Snapshot.Partial.json")["result"], NOW)
        self.assertEqual(partial.fields, {"process": "running", "players_online": 0, "capacity": 120})
        self.assertIsNone(partial.population)
        self.assertEqual(decode_snapshot({"observations": {}}, NOW).fields, {})
        self.assertIsNone(decode_snapshot({"observations": {"alien": {}}}, NOW))

    def test_bad_fields_are_isolated_and_false_values_do_not_pass(self):
        payload = sample()
        rows = payload["observations"]
        rows["players_online"]["value"] = True
        rows["capacity"]["source"] = ["non-string"]
        rows["process"]["value"] = {"unexpected": "text"}
        rows["performance"]["value"] = "Raw secret, https://private.invalid"
        rows["last_restart"]["value"] = "2026-12-03T01:00:00Z"
        rows["listener"]["observed_at"] = "2026-12-02T23:01:00Z"
        data = decode_snapshot(payload, NOW)
        self.assertEqual(data.fields, {"version": "0.8.0-pre.7", "uptime_seconds": 7200, "readiness": "greenlight"})
        self.assertIsNone(data.population)

    def test_gameplay_readiness_cannot_be_inferred_from_process_or_listener(self):
        for state, evidence, expected in (
            ("greenlight", "verified_ready", "Green Light 🟢"),
            ("yellow", "positive_availability", "Yellow Light 🟡"),
            ("red", "confirmed_unavailable", "Red Light 🔴"),
            ("greenlight", "game_supervisor", "Unknown ⚪"),
            ("red", "verified_ready", "Unknown ⚪"),
        ):
            with self.subTest(state=state, evidence=evidence):
                data = sample()
                data["observations"]["readiness"].update(value=state, source=evidence)
                view = flat(render_dashboard(None, 4, decode_snapshot(data, NOW)))
                self.assertEqual(view["Gameplay readiness"], expected)
                self.assertEqual(view["Secure Connection"], "Unknown ⚪")

    def test_unreconciled_rosters_keep_independent_total(self):
        def variant(change):
            data = sample()
            change(data["observations"])
            return decode_snapshot(data, NOW)
        for change in (
            lambda o: o["roster"]["value"][1]["last_known"].update(session="wrong-session"),
            lambda o: o["roster"]["value"][1]["last_known"].update(observed_at="2026-12-02T22:58:00Z"),
            lambda o: o["roster"]["value"][1]["last_known"].update(world=["lobby"]),
            lambda o: o["roster"]["value"].pop(),
            lambda o: o["roster"]["value"][1].update(session="fixture-a"),
            lambda o: o["roster"]["value"][0].update(world="other"),
            lambda o: o["roster"].update(observed_at="2026-12-02T22:59:59Z"),
        ):
            with self.subTest(case=change):
                data = variant(change)
                self.assertIsNone(data.population)
                view = flat(render_dashboard(None, 4, data))
                self.assertEqual(view["Players online"].splitlines()[0], "2 / 80")
                self.assertEqual(view["Currently Adventuring"], "Unknown ⚪")
                self.assertEqual(view["Currently Playing Mini-games"], "Unknown ⚪")

    def test_zero_requires_actual_zero_and_empty_roster_evidence(self):
        payload = sample()
        payload["observations"]["players_online"]["value"] = 0
        payload["observations"]["roster"]["value"] = []
        fields = flat(render_dashboard(None, None, decode_snapshot(payload, NOW)))
        self.assertEqual(fields["Players online"].splitlines()[0], "0 / 80")
        self.assertEqual(fields["Currently Adventuring"], "0 · No players")
        self.assertEqual(fields["Currently Playing Mini-games"], "0 · No players")

    def test_exact_layout_and_unknowns(self):
        embeds = render_dashboard(None, None, None)
        self.assertEqual(len(embeds), 1)
        embed = embeds[0]
        self.assertEqual(embed.title, "HTLL System Status 🍀")
        self.assertEqual(embed.footer.text, "A.U.R.A. × HTLL | v0.2.2")
        self.assertEqual([f.name for f in embed.fields], [
            "System Status", "Hytale Runtime", "Community Activity",
            "⚔️ Currently Adventuring", "🎮 Currently Playing Mini-games",
        ])
        view = flat(embeds)
        self.assertEqual(list(view)[:12], [
            "A.U.R.A.", "AURA uptime", "HTLL Receiver", "Secure Connection",
            "Bridge response time", "Hytale version", "Server process", "Game listener",
            "Server uptime", "Last restart", "Server performance", "Gameplay readiness",
        ])
        self.assertEqual(view.pop("A.U.R.A."), "Online 🟢")
        self.assertEqual(set(view.values()), {"Unknown ⚪"})

    def test_human_time_and_eastern_daylight_saving(self):
        for value, expected in ((0,"0s"),(132,"2m 12s"),(12545,"3h 29m 5s"),(196920,"2d 6h 42m")):
            self.assertEqual(_duration(value), expected)
        self.assertEqual(_restart("2026-12-03T16:09:45.167Z"), "12/03/26 - 11:09 a.m.")
        self.assertEqual(_restart("2026-07-03T16:09:45Z"), "07/03/26 - 12:09 p.m.")
        self.assertEqual(_restart("2026-03-08T06:59:05Z"), "03/08/26 - 1:59 a.m.")
        self.assertEqual(_restart("2026-03-08T07:00:05Z"), "03/08/26 - 3:00 a.m.")

    def test_ping_embed_status_and_measured_latency(self):
        for outcome, detail, value, expected in (
            (hb.Outcome.SUCCESS, hb.Detail.RECEIVER_REPORTED, "ready", "Ready 🟢"),
            (hb.Outcome.SUCCESS, hb.Detail.RECEIVER_REPORTED, "degraded", "Degraded 🟡"),
            (hb.Outcome.FAILURE, hb.Detail.RECEIVER_REPORTED, None, "Reported failure 🔴"),
            (hb.Outcome.FAILURE, hb.Detail.AUTHENTICATION_REJECTED, None, "Unknown ⚪"),
        ):
            result = hb.Result("fixture", hb.Operation.PING, hb.Origin.HTTPS, outcome, detail, value, 0.477)
            embed = render_ping(result, version="0.2.2")
            self.assertEqual((embed.title, embed.footer.text), ("HTLL Connection 🍀", "A.U.R.A. × HTLL | v0.2.2"))
            rows = embed.description.splitlines()[1:-1]
            self.assertEqual([r[:22].strip() for r in rows],
                             ["HTLL Receiver", "Secure Connection", "Bridge response time"])
            self.assertEqual(rows[0][22:], expected)
            if outcome is hb.Outcome.SUCCESS:
                self.assertEqual([r[22:] for r in rows[1:]], ["Verified 🟢", "477 ms"])
            else:
                self.assertEqual([r[22:] for r in rows[1:]], ["Unknown ⚪", "Unknown ⚪"])
            self.assertNotIn("authentication", embed.description.lower())
        self.assertEqual(render_ping(None, version="0.2.2").description.count("Unknown ⚪"), 3)

    def test_production_style_partial_keeps_qualified_values(self):
        data = Snapshot({"version":"0.8.0-pre.8","process":"running","readiness":"yellow"})
        view = flat(render_dashboard(None, 132, data))
        self.assertEqual((view["Hytale version"],view["Server process"],view["Gameplay readiness"]),
                         ("0.8.0-pre.8","Running 🟢","Yellow Light 🟡"))
        self.assertEqual((view["Game listener"],view["Players online"],view["AURA uptime"]),
                         ("Unknown ⚪","Unknown ⚪","2m 12s"))
        for values, expected in (({"players_online":2},"2 / Unknown ⚪"),({"capacity":80},"Unknown ⚪ / 80")):
            self.assertEqual(flat(render_dashboard(None,132,Snapshot(values)))["Players online"],expected)

    def test_occupancy_uses_capacity_and_percent_bands(self):
        for count, cap, label, percent in (
            (34, 50, "🟩", "68.0%"), (35, 50, "🟨", "70.0%"),
            (89, 100, "🟨", "89.0%"), (89_999, 100_000, "🟨", "89.9%"),
            (90, 100, "🟥", "90.0%"),
            (300, 300, "🟥", "100.0%"), (325, 300, "Unknown ⚪", ""),
        ):
            view = flat(render_dashboard(None, 1, Snapshot({"players_online": count, "capacity": cap})))
            self.assertIn(label, view["Players online"])
            self.assertIn(percent, view["Players online"])

    def test_large_population_and_user_content_limits(self):
        names = (("@everyone <@111> **name** https://fixture.invalid " + "🌟" * 95),) * 120
        view = render_dashboard(None, None, Snapshot({"players_online": 240, "capacity": 300}, Population(names, names)))
        encoded = dumps([embed.to_dict() for embed in view], ensure_ascii=False)
        self.assertNotIn("@everyone", encoded)
        self.assertNotIn("<@111>", encoded)
        self.assertNotIn("**name**", encoded)
        self.assertNotIn("https://fixture.invalid", encoded)
        self.assertLess(sum(len(e) for e in view), 6000)
        for field in view[0].fields[-2:]:
            self.assertLessEqual(len(field.value.encode("utf-16-le")) // 2, 1024)
            self.assertRegex(field.value, r"^120\n")
            listed = sum(line.startswith("• ") for line in field.value.splitlines())
            self.assertIn(f"{120 - listed} more name(s) not shown", field.value)

    def test_snapshot_configuration_must_share_origin_and_use_distinct_route(self):
        self.assertIsNotNone(Config.from_env(STATUS_ENV).snapshot_target)
        for url in (
            "https://different.invalid/htll/v2", "https://receiver.invalid:8443/htll/v2",
            "https://receiver.invalid/htll/v1", "https://receiver.invalid/htll/v2?a=b",
            "https://user@receiver.invalid/htll/v2", "http://receiver.invalid/htll/v2",
        ):
            self.assertIsNone(Config.from_env({**STATUS_ENV, "AURA_HTLL_SNAPSHOT_URL": url}).snapshot_target)


class FakeReceiver:
    origin = hb.Origin.SIMULATED

    def __init__(self, fixture_name, fault=None):
        self.requests = []
        self.fixture_name = fixture_name
        self.fault = fault

    async def exchange(self, request):
        self.requests.append(request)
        if self.fault == "timeout":
            await asyncio.sleep(10)
        if self.fault == "connection":
            raise OSError("private fixture text")
        if self.fault == "auth":
            return hb.WireResponse(401)
        if self.fault == "oversize":
            return hb.WireResponse(200, "application/json", b"x" * (request.response_limit + 1))
        payload = fixture(self.fixture_name)
        payload["request_id"] = request.request_id
        payload["operation"] = request.operation.value
        if self.fault == "mismatch":
            payload["request_id"] = "wrong"
        if self.fault == "wrong-version":
            payload["protocol_version"] = 99
        if self.fault == "bad-json":
            return hb.WireResponse(200, "application/json", b"{")
        if self.fault == "v1-extra":
            payload["result"]["observations"] = {}
        return hb.WireResponse(200, "application/json", dumps(payload).encode())


class RuntimeIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.clock = patch("hytale_bridge.datetime")
        self.clock.start().now.return_value = NOW
        self.addCleanup(self.clock.stop)

    def make(self, v1=None, v2=None):
        v1 = v1 or FakeReceiver("V1.Status.json")
        v2 = v2 or FakeReceiver("Snapshot.Full.json")
        client = hb.BridgeClient(v1, snapshot_transport=v2, timeout=0.04)
        self.addAsyncCleanup(client.close)
        return client, v1, v2

    async def test_combined_public_payload_with_separate_v1_and_v2_operations(self):
        client, v1, v2 = self.make()
        cog = Hytale(SimpleNamespace(htll_started_monotonic=0.0), Config.from_env(STATUS_ENV), client=client)
        itx = interaction()
        await invoke(cog, "status", itx)
        kwargs = itx.followup.send.call_args.kwargs
        self.assertEqual(kwargs["allowed_mentions"].to_dict(), {"parse": []})
        self.assertFalse(kwargs["ephemeral"])
        view = flat(kwargs["embeds"])
        self.assertIn("Simulated", view["Secure Connection"])
        self.assertIn("River Fox", view["Currently Adventuring"])
        self.assertIn("Harbor Owl", view["Currently Playing Mini-games"])
        self.assertEqual(v1.requests[0].version, 1)
        self.assertEqual(v2.requests[0].version, 2)
        self.assertNotEqual(v1.requests[0].request_id, v2.requests[0].request_id)
        self.assertEqual(v2.requests[0].body()["operation"], "runtime.snapshot")
        self.assertNotEqual(view["AURA uptime"], "Unknown ⚪")

    async def test_ping_never_requests_snapshot(self):
        client, v1, v2 = self.make()
        cog = Hytale(Mock(), Config.from_env(STATUS_ENV), client=client)
        itx = interaction()
        await invoke(cog, "ping", itx)
        self.assertEqual([v.operation for v in v1.requests], [hb.Operation.PING])
        self.assertEqual(v2.requests, [])
        self.assertIn("Bridge response time", itx.followup.send.call_args.kwargs["embed"].description)

    async def test_snapshot_failures_keep_v1_connectivity_and_preserve_privacy(self):
        for fault in ("timeout", "connection", "auth", "mismatch", "wrong-version", "bad-json", "oversize"):
            with self.subTest(fault=fault):
                client, _, _ = self.make(v2=FakeReceiver("Snapshot.Full.json", fault))
                cog = Hytale(Mock(), Config.from_env(STATUS_ENV), client=client)
                itx = interaction()
                await invoke(cog, "status", itx)
                view = flat(itx.followup.send.call_args.kwargs["embeds"])
                self.assertIn("Simulated", view["Secure Connection"])
                self.assertEqual(view["Hytale version"], "Unknown ⚪")
                self.assertEqual(view["Gameplay readiness"], "Unknown ⚪")
                self.assertNotIn("private fixture", str(view))

    async def test_v1_failure_does_not_discard_qualified_snapshot(self):
        client, _, _ = self.make(v1=FakeReceiver("V1.Status.json", "auth"))
        cog = Hytale(Mock(), Config.from_env(STATUS_ENV), client=client)
        itx = interaction()
        await invoke(cog, "status", itx)
        view = flat(itx.followup.send.call_args.kwargs["embeds"])
        self.assertEqual(view["HTLL Receiver"], "Unknown ⚪")
        self.assertIn("runtime snapshot", view["Secure Connection"])
        self.assertIn("Green Light", view["Gameplay readiness"])
        self.assertEqual(view["Players online"].splitlines()[0], "2 / 80")
        self.assertNotIn("authentication", str(view).lower())

    async def test_v1_extra_fields_still_invalid_and_no_fallback_to_new_route(self):
        client, v1, v2 = self.make(v1=FakeReceiver("V1.Status.json", "v1-extra"))
        self.assertEqual((await client.query(hb.Operation.STATUS)).detail, hb.Detail.INVALID_RESPONSE)
        self.assertEqual(len(v1.requests), 1)
        self.assertEqual(len(v2.requests), 0)

    async def test_v2_correlation_errors_and_distinct_repeated_requests(self):
        for fault, detail in (("mismatch", hb.Detail.CORRELATION_MISMATCH),
                              ("wrong-version", hb.Detail.INCOMPATIBLE_PROTOCOL)):
            client, _, v2 = self.make(v2=FakeReceiver("Snapshot.Full.json", fault))
            r1,r2 = await asyncio.gather(client.query(hb.Operation.SNAPSHOT), client.query(hb.Operation.SNAPSHOT))
            self.assertEqual((r1.detail,r2.detail), (detail,detail))
            self.assertNotEqual(r1.request_id, r2.request_id)
            self.assertEqual(len(v2.requests), 2)

    async def test_v1_and_v2_share_the_concurrency_budget(self):
        gate = asyncio.Event()
        entered = asyncio.Event()
        active = peak = 0
        class BlockingReceiver(FakeReceiver):
            async def exchange(self, request):
                nonlocal active, peak
                active += 1
                peak = max(peak, active)
                if active == 2:
                    entered.set()
                try:
                    await gate.wait()
                    return await super().exchange(request)
                finally:
                    active -= 1
        client = hb.BridgeClient(BlockingReceiver("V1.Status.json"),
                                 snapshot_transport=BlockingReceiver("Snapshot.Full.json"), timeout=1.0)
        self.addAsyncCleanup(client.close)
        tasks=[asyncio.create_task(client.query(op)) for op in (hb.Operation.STATUS, hb.Operation.SNAPSHOT) * 2]
        try:
            await asyncio.wait_for(entered.wait(), 0.5)
            self.assertEqual((await client.query(hb.Operation.PING)).detail, hb.Detail.BUSY)
        finally:
            gate.set()
            results = await asyncio.gather(*tasks)
        self.assertEqual(peak, 2)
        self.assertEqual(len({r.request_id for r in results}), 4)

    async def test_v2_rejects_duplicate_keys_and_nonstandard_json(self):
        req = hb.Request("fixture-request", hb.Operation.SNAPSHOT)
        for raw in (b'{"a":1,"a":2}', b'{"a":NaN}'):
            result = hb._parse_response(req, hb.Origin.SIMULATED, hb.WireResponse(200, "application/json", raw))
            self.assertEqual(result.detail, hb.Detail.INVALID_RESPONSE)

    async def test_uptime_uses_stable_local_milestone(self):
        client, _, _ = self.make()
        bot = SimpleNamespace(htll_started_monotonic=80.0)
        cog = Hytale(bot, Config.from_env(ENABLED), client=client)
        for t, result in ((100.0, "20s"), (110.0, "30s")):
            itx = interaction()
            with patch("cogs.hytale.time.monotonic", return_value=t):
                await invoke(cog, "status", itx)
            self.assertEqual(flat(itx.followup.send.call_args.kwargs["embeds"])["AURA uptime"], result)
        self.assertEqual(bot.htll_started_monotonic, 80.0)
