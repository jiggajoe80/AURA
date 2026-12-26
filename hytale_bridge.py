"""Read-only AURA/Hytale bridge protocol and HTTPS transport."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
import time
from enum import Enum
import json
import re
from typing import Mapping, Protocol
from urllib.parse import urlsplit
from uuid import uuid4

import aiohttp

from htll_snapshot import Snapshot, decode_snapshot


PROTOCOL_VERSION = 1
MAX_RESPONSE_BYTES = 8192
SNAPSHOT_PROTOCOL_VERSION = 2
MAX_SNAPSHOT_BYTES = 256 * 1024
REQUEST_TIMEOUT_SECONDS = 5.0
MAX_CONCURRENT_REQUESTS = 2
MAX_PENDING_REQUESTS = 4


class Operation(str, Enum):
    PING = "bridge.ping"
    STATUS = "bridge.status"
    SNAPSHOT = "runtime.snapshot"


class Outcome(str, Enum):
    SUCCESS = "success"
    FAILURE = "failure"
    UNAVAILABLE = "unavailable"
    UNCERTAIN = "uncertain"


class Detail(str, Enum):
    RECEIVER_REPORTED = "receiver_reported"
    AUTHENTICATION_REJECTED = "authentication_rejected"
    UNREACHABLE = "unreachable"
    TIMEOUT = "timeout"
    INVALID_RESPONSE = "invalid_response"
    INCOMPATIBLE_PROTOCOL = "incompatible_protocol"
    CORRELATION_MISMATCH = "correlation_mismatch"
    INTERRUPTED = "interrupted"
    BUSY = "busy"
    CLOSED = "closed"


class Origin(str, Enum):
    HTTPS = "https"
    SIMULATED = "simulated"


@dataclass(frozen=True)
class Target:
    url: str = field(repr=False)
    token: str = field(repr=False)

    @classmethod
    def from_values(cls, url: str, token: str) -> Target | None:
        # Configuration is operator-supplied. Interactions never select a URL.
        if not url or not token or any(not 33 <= ord(c) <= 126 for c in url):
            return None
        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError:
            return None
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.username is not None
            or parts.password is not None
            or "#" in url
            or "?" in url
            or chr(92) in url
            or not parts.path.startswith("/")
            or port == 0
            or not re.fullmatch(r"[A-Za-z0-9._~+/-]{32,256}={0,2}", token)
        ):
            return None
        return cls(url, token)


@dataclass(frozen=True)
class Request:
    request_id: str
    operation: Operation

    @property
    def version(self) -> int:
        return SNAPSHOT_PROTOCOL_VERSION if self.operation is Operation.SNAPSHOT else PROTOCOL_VERSION

    @property
    def response_limit(self) -> int:
        return MAX_SNAPSHOT_BYTES if self.operation is Operation.SNAPSHOT else MAX_RESPONSE_BYTES

    def body(self) -> dict:
        return {
            "protocol_version": self.version,
            "request_id": self.request_id,
            "operation": self.operation.value,
            "inputs": {},
        }


@dataclass(frozen=True)
class Result:
    request_id: str
    operation: Operation
    origin: Origin
    outcome: Outcome
    detail: Detail
    receiver: str | None = None
    elapsed_seconds: float | None = None
    snapshot: Snapshot | None = None


@dataclass(frozen=True)
class WireResponse:
    status: int
    content_type: str = ""
    body: bytes = field(default=b"", repr=False)


class Transport(Protocol):
    origin: Origin

    async def exchange(self, request: Request) -> WireResponse: ...


class HttpsTransport:
    origin = Origin.HTTPS

    def __init__(self, target: Target):
        self._target = target

    async def exchange(self, request: Request, *, route_outcomes: str | None = None) -> WireResponse:
        # Request-scoped sessions avoid networking and resource allocation on startup.
        timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS)
        headers = {
            "Authorization": f"Bearer {self._target.token}",
            "Accept": "application/json",
            "Accept-Encoding": "identity",
        }
        if route_outcomes is not None:
            headers["X-HTLL-Route-Outcomes"] = route_outcomes
        async with aiohttp.ClientSession(
            timeout=timeout, trust_env=False, auto_decompress=False,
        ) as session:
            async with session.post(
                self._target.url,
                json=request.body(),
                headers=headers,
                allow_redirects=False,
            ) as response:
                status = response.status
                if status != 200:
                    return WireResponse(status)
                if (
                    response.content_type != "application/json"
                    or response.headers.get("Content-Encoding", "identity").lower() != "identity"
                    or (
                        response.content_length is not None
                        and response.content_length > request.response_limit
                    )
                ):
                    return WireResponse(status)
                body = bytearray()
                async for chunk in response.content.iter_chunked(2048):
                    body.extend(chunk)
                    if len(body) > request.response_limit:
                        return WireResponse(status)
                return WireResponse(status, response.content_type, bytes(body))


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate JSON key")
        obj[key] = value
    return obj


def _invalid_json_constant(value):
    raise ValueError("Nonstandard JSON constant")


def _parse_response(request: Request, origin: Origin, wire: WireResponse) -> Result:
    def result(outcome: Outcome, detail: Detail, receiver: str | None = None) -> Result:
        return Result(request.request_id, request.operation, origin, outcome, detail, receiver)

    if wire.status in (401, 403):
        return result(Outcome.FAILURE, Detail.AUTHENTICATION_REJECTED)
    if wire.status == 429 or 500 <= wire.status <= 599:
        return result(Outcome.UNAVAILABLE, Detail.RECEIVER_REPORTED)
    invalid = result(Outcome.FAILURE, Detail.INVALID_RESPONSE)
    if wire.status != 200 or wire.content_type != "application/json":
        return invalid
    if len(wire.body) > request.response_limit:
        return invalid
    try:
        payload = json.loads(wire.body.decode("utf-8"), object_pairs_hook=_unique_object,
                             parse_constant=_invalid_json_constant)
    except (UnicodeError, ValueError, RecursionError):
        return invalid
    if not isinstance(payload, dict) or set(payload) != {
        "protocol_version", "request_id", "operation", "outcome", "result",
    }:
        return invalid
    if type(payload["protocol_version"]) is not int:
        return invalid
    if payload["protocol_version"] != request.version:
        return result(Outcome.FAILURE, Detail.INCOMPATIBLE_PROTOCOL)
    if payload["request_id"] != request.request_id or payload["operation"] != request.operation.value:
        return result(Outcome.UNCERTAIN, Detail.CORRELATION_MISMATCH)
    try:
        reported = Outcome(payload["outcome"])
    except (ValueError, TypeError):
        return invalid
    data = payload["result"]
    if reported is not Outcome.SUCCESS:
        return result(reported, Detail.RECEIVER_REPORTED) if data is None else invalid
    if request.operation is Operation.SNAPSHOT:
        snapshot = decode_snapshot(data, datetime.now(timezone.utc))
        return invalid if snapshot is None else replace(
            result(Outcome.SUCCESS, Detail.RECEIVER_REPORTED), snapshot=snapshot
        )
    if not isinstance(data, dict) or set(data) != {"receiver"}:
        return invalid
    receiver = data["receiver"]
    if receiver not in ("ready", "degraded"):
        return invalid
    return result(Outcome.SUCCESS, Detail.RECEIVER_REPORTED, receiver)


class BridgeClient:
    """Correlate bounded diagnostic requests using an injected transport."""

    def __init__(self, transport: Transport, *, timeout: float = REQUEST_TIMEOUT_SECONDS,
                 snapshot_transport: Transport | None = None):
        self._transport = transport
        self._snapshot_transport = snapshot_transport
        self._timeout = timeout
        self._slots = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)
        self._requests: set[asyncio.Task[Result]] = set()
        self._closed = False

    async def query(self, operation: Operation) -> Result:
        if not isinstance(operation, Operation):
            raise ValueError("Unsupported diagnostic operation")
        request = Request(str(uuid4()), operation)
        transport = self._transport_for(request)
        if self._closed or transport is None:
            return self._result(request, Outcome.UNAVAILABLE, Detail.CLOSED)
        if len(self._requests) >= MAX_PENDING_REQUESTS:
            return self._result(request, Outcome.UNAVAILABLE, Detail.BUSY)
        task = asyncio.create_task(self._query(request))
        self._requests.add(task)
        try:
            return await task
        finally:
            self._requests.discard(task)

    def _transport_for(self, request: Request) -> Transport | None:
        return self._snapshot_transport if request.operation is Operation.SNAPSHOT else self._transport

    async def _query(self, request: Request) -> Result:
        transport = self._transport_for(request)
        assert transport is not None
        dispatched = False
        try:
            async with asyncio.timeout(self._timeout):
                async with self._slots:
                    dispatched = True
                    started = time.monotonic()
                    wire = await transport.exchange(request)
                    elapsed = time.monotonic() - started
                    return replace(_parse_response(request, transport.origin, wire), elapsed_seconds=elapsed)
        except TimeoutError:
            outcome = Outcome.UNCERTAIN if dispatched else Outcome.UNAVAILABLE
            return self._result(request, outcome, Detail.TIMEOUT)
        except aiohttp.ClientConnectorError:
            return self._result(request, Outcome.UNAVAILABLE, Detail.UNREACHABLE)
        except aiohttp.ClientError:
            return self._result(request, Outcome.UNCERTAIN, Detail.INTERRUPTED)
        except OSError:
            return self._result(request, Outcome.UNCERTAIN, Detail.INTERRUPTED)

    def _result(self, request: Request, outcome: Outcome, detail: Detail) -> Result:
        transport = self._transport_for(request) or self._transport
        return Result(request.request_id, request.operation, transport.origin, outcome, detail)

    async def close(self) -> None:
        self._closed = True
        active = tuple(self._requests)
        for task in active:
            task.cancel()
        if active:
            await asyncio.gather(*active, return_exceptions=True)
