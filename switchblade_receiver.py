"""Application-owned Bridge/3 projection. The approved host injects scoped I/O.

No endpoints or credential acquisition. The injected exchange owns TLS, bytes,
strict JSON parsing and the authorized scope binding.
"""
import asyncio
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from switchblade import INTENTS, as_wire_utc, wire_instant


SCOPES = {
    **dict.fromkeys(INTENTS,"admin"),
    **dict.fromkeys(("player.resolve","player.inspect","group.describe","whitelist.inspect"),"inspect"),
    **dict.fromkeys(("capabilities.get","runtime.extended"),"observe"),
    "operation.status":"status","announcement.send":"announce","chat.send":"relay","events.ack":"events",
}
CAP_STATES = {"available","disabled","unqualified","unavailable"}


class Bridge3Port:
    contract = "G2.2"

    def __init__(self, exchange, *, now=lambda: datetime.now(timezone.utc), project_snapshot=None):
        self.exchange, self.now, self.project_snapshot = exchange, now, project_snapshot
        self._capabilities = {}
        self._expires = None
        self.verified_stream = None

    @property
    def capabilities(self):
        return self._capabilities if self._expires and self.now()<self._expires else {}

    async def request(self, request):
        scope = SCOPES.get(request.get("operation"))
        if scope is None:
            raise ValueError("Unknown Bridge/3 routing scope")
        return await self.exchange(scope,request)

    async def _observe(self, operation, inputs):
        now = self.now()
        q = dict(protocol_version=3,request_id=str(uuid4()),operation=operation,
                 issued_at=as_wire_utc(now),expires_at=as_wire_utc(now+timedelta(seconds=5)),inputs=inputs)
        r = await asyncio.wait_for(self.request(q),5)
        expected={"protocol_version","request_id","operation","outcome","observed_at","result","error"}
        if (not isinstance(r,dict) or set(r)!=expected
                or any(r[k]!=q[k] for k in ("protocol_version","request_id","operation"))
                or r["outcome"]!="verified" or r["error"] is not None
                or not isinstance(r["result"],dict)
                or not now-timedelta(seconds=5)<=wire_instant(r["observed_at"])<=now+timedelta(seconds=5)):
            raise ValueError("Unqualified observation response")
        return r["result"]

    async def refresh_capabilities(self):
        # Empty the prior cache during explicit re-negotiation; never revive stale observations.
        self._capabilities,self._expires = {},None
        doc = await self._observe("capabilities.get",{})
        fields = {"receiver_revision","native_revision","game_generation","protocols","features"}
        if (set(doc)!=fields or not isinstance(doc["receiver_revision"],str) or not doc["receiver_revision"]
                or any(doc[k] is not None and (not isinstance(doc[k],str) or not doc[k]) for k in ("native_revision","game_generation"))
                or not isinstance(doc["protocols"],list) or not all(type(n) is int for n in doc["protocols"])
                or len(set(doc["protocols"]))!=len(doc["protocols"]) or 3 not in doc["protocols"]
                or not isinstance(doc["features"],list) or len(doc["features"])>128):
            raise ValueError("Invalid capability view")
        names = set()
        for row in doc["features"]:
            if (not isinstance(row,dict) or set(row)!={"name","version","state"}
                    or not isinstance(row["name"],str) or not 1<=len(row["name"])<=64
                    or row["name"] in names or type(row["version"]) is not int or row["version"]<1
                    or not isinstance(row["state"],str) or row["state"] not in CAP_STATES):
                raise ValueError("Invalid capability detail")
            names.add(row["name"])
        self._capabilities,self._expires = doc,self.now()+timedelta(seconds=60)
        return doc

    async def snapshot(self):
        generation = self.capabilities.get("game_generation")
        if self.project_snapshot is None or not generation:
            raise PermissionError("Snapshot wire projection or generation unqualified")
        # The projection is bound to the reviewed receiver output, never guessed from v2 data.
        raw = await self._observe("runtime.extended",{"include_roster":True})
        result = self.project_snapshot(raw)
        if result.get("generation")!=generation or self.capabilities.get("game_generation")!=generation:
            raise PermissionError("Snapshot generation superseded")
        return result
