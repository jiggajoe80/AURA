"""Local composition for independently qualified Switchblade ports.

The host opts in by supplying these services. Construction binds only fixture
ports. No credentials, endpoints for native calls, or background loops here.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from time import monotonic
from uuid import uuid4

from switchblade import SharedSnapshot, as_wire_utc, deliver_event, restricted_request, wire_instant
from switchblade_public import PublicAdapter, PublicIntelligence


class CandidateServices:
    def __init__(self, preferences, reservations, *, public_get=None, qualified_public=(),
                 receiver=None, journal=None, publish=None, clock=monotonic,
                 now=lambda: datetime.now(timezone.utc)):
        self.preferences = preferences
        self.reservations = reservations
        self.receiver = receiver
        self.journal, self.publish = journal, publish
        self.now = now
        self.event_lock = asyncio.Lock()
        names = ("PlayerDB","Hyvatar","HytaleONE")
        self.public = PublicIntelligence({
            name: PublicAdapter(name, public_get, clock=clock, now=now)
            for name in names if public_get is not None and name in qualified_public
        })
        self.snapshots = SharedSnapshot(self.snapshot, clock)

    @property
    def capabilities(self):
        return getattr(self.receiver,"capabilities",{})

    @property
    def generation(self):
        return self.capabilities.get("game_generation")

    def enabled(self, op):
        # Capability view is supplied by an authenticated host and must bind G2.2.
        features = self.capabilities.get("features", ())
        return (getattr(self.receiver,"contract",None) == "G2.2"
                and 3 in self.capabilities.get("protocols", [])
                and any(f.get("name")==op and f.get("version")==1 and f.get("state")=="available" for f in features))

    async def snapshot(self):
        if not self.enabled("runtime.extended") or not self.generation:
            raise PermissionError("Snapshot source withdrawn")
        gid = self.generation
        snapshot = await self.receiver.snapshot()
        if self.generation != gid or not self.enabled("runtime.extended"):
            raise PermissionError("Snapshot source changed")
        return snapshot

    async def request(self, request):
        op = request["operation"]
        if not self.enabled(op):
            raise PermissionError("Receiver capability withdrawn")
        generation = self.generation
        withdrawal = getattr(self.receiver, "withdrawal", None)
        reply = await self.receiver.request(request)
        if op != "operation.status" and (self.generation != generation or not self.enabled(op)
                or getattr(self.receiver, "withdrawal", None) != withdrawal):
            raise PermissionError("Receiver capability changed while the request was in flight")
        return reply

    async def recover_status(self, operation_id, actor, guild, interaction, prefs):
        uncertain = {"outcome": "uncertain", "prior_operation_id": operation_id}
        if not self.enabled("operation.status") or not prefs["features"]["administration"]:
            return uncertain
        try:
            reply = await restricted_request(
                self.request, prefs, self.capabilities, self.generation, actor, guild, interaction,
                "operation.status", {"operation_id": operation_id}, now=self.now(),
            )
        except (ValueError, OSError):
            return uncertain
        if reply.get("outcome") != "verified":
            return uncertain
        return dict(reply, prior_operation_id=operation_id)

    async def operation(self, *, key, actor, guild, interaction, name, inputs, prefs, confirm):
        # Mint the local reservation only after the caller, feature and shape check.
        from switchblade import INTENTS, SHAPES, owner
        owner(actor,guild)
        write = name in INTENTS or name=="announcement.send"
        operation_id = None
        if write:
            feature = "announcements" if name=="announcement.send" else "administration"
            reservation="interaction:"+key
            operation_id=self.reservations.prior(reservation,name,inputs)
            created=False
            if operation_id is None:
                if (not confirm or set(inputs)!=SHAPES[name] or not prefs["features"][feature]
                        or not self.enabled(name) or self.generation!=inputs["generation"]):
                    raise ValueError("Operation unavailable or not confirmed")
                operation_id,created = self.reservations.claim(reservation,name,inputs)
            if not created:
                return await self.recover_status(operation_id, actor, guild, interaction, prefs)
        return await restricted_request(self.request,prefs,self.capabilities,self.generation,
                                        actor,guild,interaction,name,inputs,operation_id,now=self.now())

    async def submit_chat_once(self, payload):
        if not self.enabled("chat.send") or not self.generation:
            return "unavailable"
        if payload["origin"]!="discord" or payload["audience"]!="tll_public":
            return "rejected"
        operation_id, created = self.reservations.claim("message:"+payload["message_id"],"chat.send",payload)
        if not created:
            return "status-only"
        now = self.now()
        q = dict(protocol_version=3,request_id=str(uuid4()),operation_id=operation_id,
                 operation="chat.send",issued_at=as_wire_utc(now),
                 expires_at=as_wire_utc(now+timedelta(seconds=30)),inputs=payload)
        try:
            r = await asyncio.wait_for(self.request(q),5)
            if any(r.get(k)!=q[k] for k in ("protocol_version","request_id","operation","operation_id")):
                return "uncertain"
            if not now-timedelta(seconds=5)<=wire_instant(r.get("observed_at"))<=now+timedelta(seconds=30):
                return "uncertain"
            outcome = r.get("outcome")
            return outcome if outcome in {"verified","accepted","rejected","conflict","uncertain","unavailable","expired","unsupported"} else "uncertain"
        except (TimeoutError,OSError,ValueError,AttributeError):
            return "uncertain"

    async def consume_event(self, event, *, authenticated):
        if (not authenticated or self.journal is None or self.publish is None
                or not self.enabled("events.ack")):
            return "unavailable"
        async with self.event_lock:
            return await deliver_event(event,self.preferences,self.journal,self.publish,
                                       generation=lambda:self.generation,now=self.now,authenticated=True)

    async def consume_stream(self, stream, *, max_events=64, max_seconds=45):
        """One bounded host-driven session, no polling, reconnect or implicit replay."""
        if not 1<=max_events<=1024 or not 0<max_seconds<=45:
            raise ValueError("Invalid stream budget")
        if stream is not getattr(self.receiver,"verified_stream",None) or not getattr(stream,"authenticated",False):
            return ["unavailable"]
        outcomes = []
        records = aiter(stream)
        try:
            async with asyncio.timeout(max_seconds):
                for _ in range(max_events):
                    try:
                        event = await anext(records)
                    except StopAsyncIteration:
                        break
                    state = await self.consume_event(event,authenticated=stream.authenticated)
                    outcomes.append(state)
                    if state in ("gap","invalid","unavailable","held_preferences","ack_unconfirmed"):
                        break
        except (TimeoutError,OSError):
            outcomes.append("interrupted")
        except (ValueError,sqlite3.Error):
            outcomes.append("invalid")
        finally:
            close=getattr(records,"aclose",None)
            if close:
                try:
                    await asyncio.wait_for(close(),2)
                except (TimeoutError,OSError):
                    outcomes.append("cleanup-unverified")
        return outcomes
