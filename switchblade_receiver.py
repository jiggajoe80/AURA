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
    "operation.status":"status","announcement.send":"announce","chat.send":"relay",
    "events.ack":"events","events.stream":"events",
}
CAP_STATES = {"available","disabled","unqualified","unavailable"}


class Bridge3Port:
    contract = "G2.2"

    def __init__(self, exchange, *, now=lambda: datetime.now(timezone.utc), project_snapshot=None,
                 expected_revisions=None):
        self.exchange, self.now, self.project_snapshot = exchange, now, project_snapshot
        self.expected_revisions = expected_revisions
        self.withdrawal = 0
        self._capabilities = {}
        self._expires = None
        self.verified_stream = None

    @property
    def capabilities(self):
        return self._capabilities if self._expires and self.now()<self._expires else {}

    def withdraw(self):
        self._capabilities, self._expires = {}, None
        self.verified_stream = None

    def withdraw_scope(self, scope):
        if scope == "observe":
            self.withdrawal += 1
        if self._capabilities:
            self._capabilities["features"] = [
                row for row in self._capabilities["features"] if SCOPES.get(row["name"]) != scope
            ]

    def withdraw_generation(self):
        self.withdrawal += 1
        if self._capabilities:
            self._capabilities["game_generation"] = None
            self._capabilities["native_revision"] = None
            self._capabilities["features"] = [
                row for row in self._capabilities["features"]
                if row["name"] in ("capabilities.get", "operation.status", "events.ack", "events.stream")
            ]

    async def request(self, request):
        scope = SCOPES.get(request.get("operation"))
        if scope is None:
            raise ValueError("Unknown Bridge/3 routing scope")
        try:
            reply = await self.exchange(scope,request)
            if isinstance(reply, dict) and isinstance(reply.get("error"), dict):
                if (reply["error"].get("code") == "GENERATION_CHANGED" or
                        (request["operation"] == "runtime.extended" and reply["outcome"] != "verified")):
                    self.withdraw_generation()
            return reply
        except PermissionError:
            # A rejected scope is distinct from a failed receiver-wide negotiation.
            self.withdraw_scope(scope)
            raise
        except (OSError, TimeoutError, ValueError):
            if scope in ("observe", "inspect"):
                self.withdraw_generation()
            raise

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
        result = r["result"]
        if operation == "runtime.extended":
            return result, q["request_id"]
        return result

    async def refresh_capabilities(self):
        # Empty the prior cache during explicit re-negotiation; never revive stale observations.
        prior = self.capabilities.get("game_generation")
        prior_population = any(row["name"] == "runtime.extended" and row["state"] == "available"
                               for row in self.capabilities.get("features", ()))
        self.withdraw()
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
        if self.expected_revisions is not None:
            receiver, native = self.expected_revisions
            if (doc["receiver_revision"] != receiver
                    or doc["native_revision"] not in (None, native)
                    or (doc["game_generation"] and not doc["native_revision"])):
                raise ValueError("Unqualified peer revision or generation")
            scopes = getattr(self.exchange, "scopes", ())
            doc["features"] = [
                row for row in doc["features"]
                if SCOPES.get(row["name"]) in scopes
                and (doc["game_generation"] or row["name"] in ("capabilities.get", "operation.status", "events.ack", "events.stream"))
            ]
        population = any(row["name"] == "runtime.extended" and row["state"] == "available"
                         for row in doc["features"])
        if prior != doc["game_generation"] or prior_population != population:
            self.withdrawal += 1
        self._capabilities,self._expires = doc,self.now()+timedelta(seconds=60)
        return doc

    async def snapshot(self):
        generation = self.capabilities.get("game_generation")
        if self.project_snapshot is None or not generation:
            raise PermissionError("Snapshot wire projection or generation unqualified")
        # The projection is bound to the reviewed receiver output, never guessed from v2 data.
        raw, request_id = await self._observe("runtime.extended",{"include_roster":True})
        result = self.project_snapshot(raw)
        if self.expected_revisions is not None:
            result["request_id"] = request_id
        if result.get("generation")!=generation or self.capabilities.get("game_generation")!=generation:
            raise PermissionError("Snapshot generation superseded")
        return result
