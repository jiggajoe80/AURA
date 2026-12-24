"""Offline composition root. Never passed to production startup."""
import copy
import json
from datetime import datetime, timezone
from time import monotonic
from uuid import uuid4
from switchblade import GUILD, Preferences, SharedSnapshot, as_wire_utc
from switchblade_local import LocalPreferences
from switchblade_public import PublicIntelligence


class RecordedProvider:
    def __init__(self, rows, allowed_hosts=()):
        self.rows = rows
        self.allowed_hosts = set(allowed_hosts)

    async def __call__(self, query):
        result = self.rows.get(query.casefold())
        if result is None:
            raise OSError("Fixture provider unavailable")
        return copy.deepcopy(result)


class FixtureServices:
    def __init__(self, path, vectors, providers):
        self.store = LocalPreferences(path, vectors["initial"])
        self.preferences = Preferences(self.store)
        self.public = PublicIntelligence(providers)
        self.vectors = vectors
        self.capabilities = copy.deepcopy(vectors["capability_result"])
        self.generation = self.capabilities["game_generation"]
        self.snapshots = SharedSnapshot(self.snapshot, monotonic)
        self.chat = {}
        self.store.db.execute("CREATE TABLE IF NOT EXISTS interactions (key TEXT PRIMARY KEY, intent TEXT, operation TEXT)")
        self.store.db.commit()
        self.responses = {}

    def now(self):
        return datetime.now(timezone.utc)

    async def snapshot(self):
        return copy.deepcopy(self.vectors["snapshot_result"])

    def reserve(self, key, operation, inputs):
        intent = json.dumps([operation, inputs],sort_keys=True)
        with self.store.db:
            self.store.db.execute("INSERT OR IGNORE INTO interactions VALUES (?,?,?)",(key,intent,str(uuid4())))
            recorded, oid = self.store.db.execute("SELECT intent,operation FROM interactions WHERE key=?",(key,)).fetchone()
        if recorded != intent:
            raise ValueError("Interaction conflict")
        return oid

    async def request(self, req):
        # Deterministic local receiver substitute; no native effects.
        oid = req.get("operation_id")
        response = dict(protocol_version=3, operation=req["operation"], request_id=req["request_id"],
                        observed_at=as_wire_utc(self.now()),outcome="unsupported",result=None,error={"code":"UNSUPPORTED"})
        if oid:
            response["operation_id"] = oid
        if req["operation"] in self.responses:
            response.update(copy.deepcopy(self.responses[req["operation"]]))
        return response

    async def submit_chat_once(self, payload):
        ident = (GUILD,payload["message_id"])
        if ident in self.chat and self.chat[ident] != payload:
            raise ValueError("Message identity conflict")
        self.chat.setdefault(ident,copy.deepcopy(payload))


class FixtureJournal:
    """Single-process receiver test double; pending reservations mean uncertain on replay."""
    def __init__(self, epoch, sequence):
        self.epoch, self.sequence = epoch, sequence
        self.events = {}
        self.receipts = {}
        self.routes = {}
        self.settled = {}

    async def cursor(self):
        return self.epoch,self.sequence

    async def destinations(self,event,routes,revision):
        seq = event["sequence"]
        identity = json.dumps(event,sort_keys=True)
        if self.events.setdefault(seq,identity) != identity:
            raise ValueError("Sequence conflict")
        return self.routes.setdefault(seq,tuple(routes))

    async def reserve_delivery(self,event,route):
        key = event["event_id"],route
        previous = self.receipts.get(key)
        self.receipts.setdefault(key,"uncertain")
        return previous

    async def finish_delivery(self,event,route,state):
        self.receipts[event["event_id"],route] = state

    async def replay_status(self,event):
        identity=json.dumps(event,sort_keys=True)
        return self.settled.get(event["sequence"],"gap") if self.events.get(event["sequence"])==identity else "gap"

    async def settle(self,event,outcomes,state):
        self.sequence = event["sequence"]
        self.events.setdefault(event["sequence"],json.dumps(event,sort_keys=True))
        if "uncertain" in outcomes.values():
            result="uncertain"
        else:
            result="delivered" if "delivered" in outcomes.values() else "suppressed"
        self.settled[event["sequence"]]=result
        return result
