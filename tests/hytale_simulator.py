"""In-process simulator used only by the offline qualification suite."""

import asyncio
import json

import aiohttp

from hytale_bridge import Origin, Outcome, Request, WireResponse


class Simulator:
    origin = Origin.SIMULATED

    def __init__(self, fault: str = "healthy", *, hold: asyncio.Event | None = None):
        self.fault = fault
        self.hold = hold
        self.requests: list[Request] = []
        self.active = 0
        self.peak_active = 0
        self.finished = 0
        self.entered = asyncio.Event()

    async def exchange(self, request: Request) -> WireResponse:
        self.requests.append(request)
        self.active += 1
        self.peak_active = max(self.active, self.peak_active)
        self.entered.set()
        try:
            if self.hold is not None:
                await self.hold.wait()
            if self.fault == "unreachable":
                raise aiohttp.ClientConnectorError(None, ConnectionRefusedError())
            if self.fault == "interrupted":
                raise aiohttp.ServerDisconnectedError()
            if self.fault == "bad_json":
                return WireResponse(200, "application/json", b"not-json")
            if self.fault in {"401", "403", "429", "503", "302"}:
                return WireResponse(int(self.fault))
            result = {
                "protocol_version": 2 if self.fault == "incompatible" else 1,
                "request_id": "other" if self.fault == "wrong_id" else request.request_id,
                "operation": "wrong" if self.fault == "wrong_operation" else request.operation.value,
                "outcome": Outcome.SUCCESS.value,
                "result": {"receiver": "ready"},
            }
            if self.fault == "degraded":
                result["result"] = {"receiver": "degraded"}
            if self.fault in {"failure", "unavailable", "uncertain"}:
                result["outcome"] = self.fault
                result["result"] = None
            if self.fault == "untrusted_data":
                result["result"] = {"receiver": "synthetic-private-token-value"}
            if self.fault == "duplicate_key":
                data = json.dumps(result).encode()
                return WireResponse(200, "application/json", b'{"outcome":"success",' + data[1:])
            return WireResponse(200, "application/json", json.dumps(result).encode())
        finally:
            self.active -= 1
            self.finished += 1
