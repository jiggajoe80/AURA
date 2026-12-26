"""Explicitly bound, isolated AURA host for the existing Bridge/3 services."""
import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
import os
import re
from urllib.parse import urlsplit

import aiohttp

from hytale_bridge import HttpsTransport, Target, _invalid_json_constant, _unique_object
from switchblade import PreferencesUnavailable, discord_chat, wire_instant
from switchblade_receiver import Bridge3Port, SCOPES
from switchblade_services import CandidateServices

PREFIX = "AURA_SWITCHBLADE_BRIDGE3"
IDENTIFIER = re.compile(r"[A-Za-z0-9_.:-]{1,128}")


def strict_json(body):
    def check(value, level=0):
        if level > 12:
            raise ValueError("Bridge JSON nesting exceeds the limit")
        if isinstance(value, dict):
            for item in value.values():
                check(item, level + 1)
        elif isinstance(value, list):
            for item in value:
                check(item, level + 1)
        elif isinstance(value, float) and not math.isfinite(value):
            raise ValueError("Bridge JSON number is not finite")

    try:
        obj = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_object,
                         parse_constant=_invalid_json_constant)
        check(obj)
    except (UnicodeError, RecursionError, ValueError) as error:
        raise ValueError("Invalid Bridge JSON") from error
    if not isinstance(obj, dict):
        raise ValueError("Bridge JSON object required")
    return obj


@dataclass(frozen=True)
class BridgeBinding:
    targets: dict = field(repr=False)
    revisions: tuple[str, str]
    sources: frozenset[str]

    @classmethod
    def from_env(cls, env):
        if env.get(PREFIX) != "isolated":
            return None
        url = env.get(PREFIX + "_URL", "")
        receiver = env.get(PREFIX + "_RECEIVER_REVISION", "")
        native = env.get(PREFIX + "_NATIVE_REVISION", "")
        selection = env.get(PREFIX + "_RELEASE", "")
        if (not receiver or not native or receiver == native
                or selection != f"{receiver}/{native}"):
            return None
        sources = env.get(PREFIX + "_SOURCES", "").split(",")
        if not all(IDENTIFIER.fullmatch(value) for value in (receiver, native, *sources)):
            return None
        tokens = {
            scope: env[PREFIX + "_" + scope.upper() + "_TOKEN"]
            for scope in sorted(set(SCOPES.values()))
            if env.get(PREFIX + "_" + scope.upper() + "_TOKEN")
        }
        if "observe" not in tokens or len(set(tokens.values())) != len(tokens):
            return None
        targets = {scope: Target.from_values(url, token) for scope, token in tokens.items()}
        if any(target is None for target in targets.values()) or urlsplit(url).path != "/htll/v3":
            return None
        legacy = env.get("AURA_HYTALE_BRIDGE_URL", "")
        if legacy:
            try:
                def origin(value):
                    parts = urlsplit(value)
                    return parts.hostname, parts.port or 443
                if origin(url) == origin(legacy):
                    return None
            except ValueError:
                return None
        if env.get("AURA_HYTALE_BRIDGE_TOKEN") in tokens.values():
            return None
        return cls(targets, (receiver, native), frozenset(sources))


@dataclass(frozen=True)
class BridgeRequest:
    document: dict
    response_limit: int

    def body(self):
        return self.document


class ScopedHTTPS:
    def __init__(self, binding):
        self.transports = {scope: HttpsTransport(target) for scope, target in binding.targets.items()}
        self.scopes = frozenset(self.transports)
        self.active = 0

    async def __call__(self, scope, request, *, route_outcomes=None):
        operation = request.get("operation")
        if SCOPES.get(operation) != scope or scope not in self.scopes:
            raise PermissionError("Bridge scope unavailable")
        if route_outcomes is not None and (operation != "events.ack"
                or not re.fullmatch(r"[A-Za-z0-9_-]{2,4096}", route_outcomes)):
            raise ValueError("Invalid event outcome header")
        if len(json.dumps(request, allow_nan=False).encode("utf-8")) > 8192:
            raise ValueError("Bridge request exceeds the limit")
        issued, expires = map(wire_instant, (request.get("issued_at"), request.get("expires_at")))
        remaining = (expires - datetime.now(timezone.utc)).total_seconds()
        if not 0 < (expires - issued).total_seconds() <= 30 or remaining <= 0:
            raise ValueError("Bridge request deadline invalid or expired")
        if self.active >= 2:
            raise OSError("Bridge transport busy")
        cap = 262144 if operation == "runtime.extended" else 65536
        self.active += 1
        try:
            async with asyncio.timeout(min(5, remaining)):
                reply = await self.transports[scope].exchange(BridgeRequest(request, cap), route_outcomes=route_outcomes)
        except aiohttp.ClientError as error:
            raise OSError("Bridge transport failed") from error
        finally:
            self.active -= 1
        if reply.status in (401, 403) or 300 <= reply.status < 400:
            raise PermissionError("Bridge scope withdrawn")
        if reply.status != 200:
            raise OSError("Bridge transport unavailable")
        if reply.content_type != "application/json" or not 0 < len(reply.body) <= cap:
            raise ValueError("Bridge response exceeds its media or size limit")
        result = strict_json(reply.body)
        keys = {"protocol_version", "request_id", "operation", "observed_at", "outcome", "result", "error"}
        if "operation_id" in request:
            keys.add("operation_id")
        echoes = keys & {"protocol_version", "request_id", "operation", "operation_id"}
        if (set(result) != keys or type(result["protocol_version"]) is not int
                or any(result[k] != request[k] for k in echoes)):
            raise ValueError("Bridge response correlation failed")
        wire_instant(result["observed_at"])
        return result


def project_runtime(document, generation, sources):
    """Convert the pinned receiver's verified display cells to AURA's freshness input."""
    if not generation or set(document) != {"population", "roster", "capacity", "occupancy"}:
        raise ValueError("Unqualified runtime projection")
    projected = {"generation": generation}
    for name in ("population", "roster", "capacity"):
        cell = document[name]
        projected[name] = None
        if not isinstance(cell, dict) or cell.get("state") not in ("current", "last_observed"):
            continue
        if (set(cell) != {"state", "value", "observed_at", "generation", "source", "scope", "age_seconds"}
                or cell["generation"] != generation or not isinstance(cell["source"], str)
                or cell["source"] not in sources or not wire_identifier(cell["scope"])):
            continue
        age = cell["age_seconds"]
        if (type(age) not in (int, float) or not 0 <= age <= (60 if name == "capacity" else 75)
                or (cell["state"] == "last_observed") != (name != "capacity" and age > 45)):
            continue
        if cell["source"] == "Universe.getPlayerCount" and (
                name != "population" or cell["scope"] != "all_connected"):
            continue
        try:
            wire_instant(cell["observed_at"])
        except ValueError:
            continue
        value = cell["value"]
        row = {key: cell[key] for key in ("observed_at", "generation", "source", "scope")}
        if name == "roster":
            if not isinstance(value, list) or len(value) > 512:
                continue
            sessions = []
            for member in value:
                if (not isinstance(member, dict)
                        or set(member) != {"session", "display", "world", "transition", "generation"}
                        or member["generation"] != generation or type(member["transition"]) is not bool
                        or not wire_identifier(member["session"])
                        or not (wire_identifier(member["world"]) or
                                (member["world"] is None and member["transition"]))):
                    break
                sessions.append({key: member[key] for key in ("session", "world", "generation")})
            if len(sessions) != len(value) or len({member["session"] for member in sessions}) != len(sessions):
                continue
            # A transition without a world cannot establish complete world counts.
            if any(member["world"] is None for member in sessions):
                continue
            row.update(sessions=sessions, compatible=True)
        elif type(value) is not int or value < 0:
            continue
        elif name == "capacity":
            # This exact receiver projection emits a known capacity only after
            # verifying the independent effective-capacity evidence cell.
            row.update(value=value, kind="effective")
        else:
            row.update(value=value, complete=True)
        projected[name] = row
    return projected


def wire_identifier(value):
    return isinstance(value, str) and value.strip() and value.isprintable() and len(value.encode("utf-8")) <= 128


class BridgeRuntime:
    """Dormant host until the isolated runner explicitly starts and negotiates it."""
    def __init__(self, binding):
        self.port = Bridge3Port(ScopedHTTPS(binding), expected_revisions=binding.revisions,
                                project_snapshot=lambda raw: project_runtime(
                                    raw, self.port.capabilities.get("game_generation"), binding.sources))
        self.lock = asyncio.Lock()
        self.closed = False

    async def start(self):
        async with self.lock:
            if self.closed:
                raise PermissionError("Isolated bridge is closed")
            prior_stream = self.port.verified_stream
            if prior_stream is not None:
                raise PermissionError("End the isolated event session before re-negotiating")
            return await self.port.refresh_capabilities()

    def services(self, preferences, reservations, *, journal=None, publish=None):
        if self.closed or not self.port.capabilities:
            raise PermissionError("Isolated receiver not negotiated")
        return CandidateServices(preferences, reservations, receiver=self.port, journal=journal, publish=publish)

    async def submit_chat(self, services, **message):
        if self.closed or services.receiver is not self.port:
            return "unavailable"
        try:
            payload = discord_chat(services.preferences.read(), **message)
        except PreferencesUnavailable:
            return "unavailable"
        return "suppressed" if payload is None else await services.submit_chat_once(payload)

    async def consume_events(self, services, stream):
        # The paired runner binds the receiver-verified stream, reconciled
        # cursor/journal and synthetic destination. No guessed HTTP stream ABI.
        async with self.lock:
            if (self.closed or services.receiver is not self.port or not services.enabled("events.ack")
                    or services.journal is None or services.publish is None
                    or not getattr(stream, "authenticated", False) or self.port.verified_stream is not None):
                raise PermissionError("Isolated event route is unqualified")
            self.port.verified_stream = stream
            try:
                return await services.consume_stream(stream)
            finally:
                self.port.verified_stream = None

    async def close(self):
        self.closed = True
        self.port.withdraw()
        async with self.lock:
            self.port.withdraw()


async def isolated_probe(binding):
    """Gated bench entrypoint. Discover peers and request at most one read-only snapshot."""
    runtime = BridgeRuntime(binding)
    try:
        capabilities = await runtime.start()
        report = {"capabilities": capabilities}
        if any(row["name"] == "runtime.extended" and row["version"] == 1 and row["state"] == "available"
               for row in capabilities["features"]):
            snapshot = await runtime.port.snapshot()
            report["snapshot_fields"] = {
                name: snapshot[name] is not None for name in ("population", "roster", "capacity")
            }
        return report
    finally:
        await runtime.close()


if __name__ == "__main__":
    configuration = BridgeBinding.from_env(os.environ)
    if configuration is None:
        raise SystemExit("Explicit isolated Bridge/3 scope and binding required.")
    try:
        print(json.dumps(asyncio.run(isolated_probe(configuration)), allow_nan=False))
    except (OSError, ValueError, TimeoutError):
        raise SystemExit("Isolated Bridge/3 observation could not be qualified.") from None
