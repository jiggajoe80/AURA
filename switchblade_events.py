"""Bounded HTTPS event transport for the proposed SB-08 Bridge/3 supplement."""
import asyncio
import base64
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import re
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import aiohttp

from switchblade import as_wire_utc, wire_instant
from switchblade_host import strict_json

EVENT_CAP = 8192
FRAME_CAP = 12288
SILENCE = 45
ROUTE = re.compile(r"[a-zA-Z0-9_-]{1,64}")
PLAN_STATES = {"eligible", "suppressed", "expired"}
TERMINAL = {"delivered", "suppressed", "expired", "uncertain"}


def compact(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True).encode()


def header(value):
    return base64.urlsafe_b64encode(compact(value)).rstrip(b"=").decode("ascii")


def cursor_identity(epoch, sequence):
    if (not isinstance(epoch, str) or not epoch.isprintable() or not 1 <= len(epoch.encode()) <= 128
            or type(sequence) is not int or not 0 <= sequence < 2**63):
        raise ValueError("Invalid event cursor")
    return epoch, sequence


@dataclass(frozen=True)
class EventFrame:
    event: dict
    revision: int
    routes: dict

    @classmethod
    def decode(cls, body):
        doc = strict_json(body)
        if set(doc) != {"event", "route_revision", "routes"}:
            raise ValueError("Invalid event transport envelope")
        event, revision, routes = doc["event"], doc["route_revision"], doc["routes"]
        if (not isinstance(event, dict) or len(compact(event)) > EVENT_CAP
                or type(revision) is not int or revision <= 0 or not isinstance(routes, dict) or len(routes) > 16
                or any(not ROUTE.fullmatch(k) or not isinstance(v, str) or v not in PLAN_STATES for k, v in routes.items())):
            raise ValueError("Invalid event route plan")
        return cls(event, revision, routes)


class CursorConflict(ValueError):
    def __init__(self, cursor):
        super().__init__("Receiver cursor requires reconciliation")
        self.cursor = cursor


async def frames(content, silence=SILENCE):
    """Parse only the matched SSE frame and heartbeat, with a whole-frame deadline."""
    reader = aiter(content.iter_chunked(4096))
    block = bytearray()
    data = None
    started = False
    length = 0
    loop = asyncio.get_running_loop()
    deadline = loop.time() + silence
    while True:
        try:
            async with asyncio.timeout_at(deadline):
                chunk = await anext(reader)
        except StopAsyncIteration:
            if started or block:
                raise ValueError("Truncated SSE frame")
            return
        block.extend(chunk)
        while (newline := block.find(b"\n")) >= 0:
            length += newline + 1
            if length > FRAME_CAP or loop.time() >= deadline:
                raise ValueError("SSE frame limit exceeded")
            line = bytes(block[:newline]).removesuffix(b"\r")
            del block[:newline + 1]
            if not line:
                if started:
                    if data is None:
                        raise ValueError("Missing SSE event data")
                    row = EventFrame.decode(data)
                    started, data, length = False, None, 0
                    yield row
                    deadline = loop.time() + silence
                else:
                    length = 0
            elif line == b": heartbeat" and not started:
                deadline = loop.time() + silence
                length = 0
            elif line == b"event: htll-event" and not started:
                started = True
            elif line.startswith(b"data: ") and started and data is None:
                data = line[6:]
            else:
                raise ValueError("Unexpected SSE field")
        if length + len(block) > FRAME_CAP:
            raise ValueError("SSE frame limit exceeded")


async def read_cursor(response):
    if response.content_type != "application/json":
        raise ValueError("Invalid event cursor media")
    body = bytearray()
    async with asyncio.timeout(5):
        async for chunk in response.content.iter_chunked(1024):
            body.extend(chunk)
            if len(body) > 1024:
                raise ValueError("Invalid event cursor response")
    result = strict_json(bytes(body))
    if set(result) != {"epoch", "sequence"}:
        raise ValueError("Unexpected cursor response")
    return cursor_identity(result["epoch"], result["sequence"])


class EventHTTPS:
    def __init__(self, binding, exchange):
        self.target = binding.targets["events"]
        self.exchange = exchange
        self.active = False
        self.withdrawn = False

    @asynccontextmanager
    async def open(self, cursor):
        if self.active or self.withdrawn:
            raise PermissionError("Event lease unavailable")
        headers = {"Authorization": f"Bearer {self.target.token}", "Accept": "text/event-stream",
                   "Accept-Encoding": "identity", "X-HTLL-Cursor": header(cursor_identity(*cursor))}
        url = urlunsplit(urlsplit(self.target.url)._replace(path="/htll/v3/events"))
        self.active = True
        try:
            timeout = aiohttp.ClientTimeout(total=None, connect=5, sock_read=SILENCE)
            async with aiohttp.ClientSession(timeout=timeout, trust_env=False, auto_decompress=False,
                                             cookie_jar=aiohttp.DummyCookieJar()) as session:
                async with session.get(url, headers=headers, allow_redirects=False) as response:
                    if response.status in (401, 403) or 300 <= response.status < 400:
                        self.withdrawn = True
                        raise PermissionError("Event scope withdrawn")
                    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                        raise ValueError("Unexpected event content encoding")
                    if response.status == 409:
                        raise CursorConflict(await read_cursor(response))
                    if response.status != 200:
                        raise OSError("Event stream unavailable")
                    if response.content_type != "text/event-stream":
                        raise ValueError("Unexpected event response media")
                    yield frames(response.content)
        except aiohttp.ClientError as error:
            raise OSError("Event transport interrupted") from error
        finally:
            self.active = False

    async def acknowledge(self, event, outcomes, disposition):
        if self.withdrawn:
            raise PermissionError("Event scope withdrawn")
        if (len(outcomes) > 16 or any(not ROUTE.fullmatch(k) or v not in TERMINAL for k, v in outcomes.items())
                or disposition not in TERMINAL):
            raise ValueError("Invalid terminal route map")
        now = datetime.now(timezone.utc)
        inputs = {name: event[name] for name in ("event_id", "epoch", "sequence")}
        inputs.update(disposition=disposition, destination="chat" if event["type"] == "chat.global" else "activity")
        request = dict(protocol_version=3, request_id=str(uuid4()), operation="events.ack",
                       issued_at=as_wire_utc(now), expires_at=as_wire_utc(now + timedelta(seconds=5)), inputs=inputs)
        try:
            reply = await self.exchange("events", request, route_outcomes=header(outcomes))
        except PermissionError:
            self.withdrawn = True
            raise
        observation = wire_instant(reply["observed_at"])
        result = reply["result"]
        if (reply["outcome"] != "verified" or reply["error"] is not None
                or not now-timedelta(seconds=5) <= observation <= now+timedelta(seconds=5)
                or not isinstance(result, dict) or set(result) != {"disposition", "epoch", "sequence"}
                or cursor_identity(result["epoch"], result["sequence"]) != (event["epoch"], event["sequence"])
                or result["disposition"] not in (disposition, "duplicate")):
            raise ValueError("Unverified event acknowledgement")
        return True
