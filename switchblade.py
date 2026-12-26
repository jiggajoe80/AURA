"""Switchblade application candidate. All I/O is supplied by the host."""
from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

OWNER = 269630700058050562
GUILD = 1270856120377802793
FEATURES = set("public_intelligence extended_status administration announcements discord_to_hytale hytale_to_discord activity_reporting chat_enabled".split())
WIRE_UTC = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z")
HOST_EVENTS = frozenset("game.started game.stopped game.interrupted game.recovered game.restarted game.version bridge.interrupted events.gap".split())
NATIVE_REPORTS = frozenset("game.ready player.arrived player.departed player.first_verified world.activity arena.population population.threshold".split())
REPORT_IDS = dict(zip(
    "game.started game.stopped game.interrupted game.recovered game.restarted game.version game.ready bridge.interrupted player.arrived player.departed player.first_verified world.activity arena.population population.threshold events.gap".split(),
    (f"H{i:02}" for i in range(1,16)),
))


class PreferencesUnavailable(ValueError):
    pass


def owner(actor, guild):
    if (actor, guild) != (OWNER, GUILD):
        raise PermissionError("Owner in the designated guild required")


def validate_preferences(doc):
    if doc.get("schema_version") != 1 or type(doc.get("revision")) is not int or doc["revision"] < 1:
        raise ValueError("Unsupported settings revision")
    if doc.get("visibility") not in ("public", "private"):
        raise ValueError("Unknown visibility")
    if set(doc["features"]) != FEATURES or any(type(x) is not bool for x in doc["features"].values()):
        raise ValueError("Invalid feature controls")
    for key in ("chat_channels", "activity"):
        rows = doc["destinations"][key]
        if not isinstance(rows, list) or len(rows) > 64 or len(set(rows)) != len(rows):
            raise ValueError("Invalid destinations")
        if any(not isinstance(x, str) or not re.fullmatch(r"[1-9][0-9]{0,19}", x) for x in rows):
            raise ValueError("Invalid destination identity")
    if not isinstance(doc["worlds"], list) or len(doc["worlds"]) > 128:
        raise ValueError("Invalid world registry")
    ids = set()
    for world in doc["worlds"]:
        if not isinstance(world["id"], str) or world["id"] in ids or type(world["public"]) is not bool:
            raise ValueError("Invalid world")
        if not isinstance(world["label"], str) or not 1 <= len(world["label"]) <= 128 or type(world["order"]) is not int:
            raise ValueError("Invalid world presentation")
        ids.add(world["id"])
    reporting=doc["reporting"]
    categories, thresholds=reporting["categories"],reporting["population_thresholds"]
    if (not isinstance(categories,list) or any(not isinstance(c,str) or c not in REPORT_IDS.values() for c in categories)
            or len(set(categories))!=len(categories) or not isinstance(thresholds,list)
            or any(type(n) is not int or n<=0 for n in thresholds) or len(set(thresholds))!=len(thresholds)):
        raise ValueError("Invalid reporting configuration")
    return doc


class Preferences:
    """Storage implements read() and compare_and_swap(revision, document)."""
    def __init__(self, store):
        self.store = store

    def read(self):
        try:
            return validate_preferences(json.loads(self.store.read()))
        except (ValueError, KeyError, TypeError, AttributeError, OSError) as error:
            raise PreferencesUnavailable("Switchblade preferences are unavailable") from error

    def change(self, actor, guild, revision, *, feature=None, enabled=None, visibility=None, route=None):
        owner(actor, guild)
        doc = self.read()
        if doc["revision"] != revision:
            raise ValueError("Settings conflict")
        if feature is not None:
            if feature not in FEATURES or type(enabled) is not bool:
                raise ValueError("Unknown feature or state")
            doc["features"][feature] = enabled
        if visibility is not None:
            doc["visibility"] = visibility
        if route is not None:
            key, channel, add = route
            if key not in ("chat_channels", "activity") or type(add) is not bool:
                raise ValueError("Invalid route")
            rows = doc["destinations"][key]
            if add and channel not in rows:
                rows.append(channel)
            if not add and channel in rows:
                rows.remove(channel)
        doc["revision"] += 1
        validate_preferences(doc)
        if not self.store.compare_and_swap(revision, json.dumps(doc)):
            raise ValueError("Settings conflict")
        return doc


def instant(s):
    t = datetime.fromisoformat(s)
    if t.tzinfo is None:
        raise ValueError("Offset required")
    return t


def wire_instant(s):
    if not isinstance(s, str) or WIRE_UTC.fullmatch(s) is None:
        raise ValueError("Canonical UTC required")
    return instant(s)


def as_wire_utc(value):
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Offset required")
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def canonical_uuid(value, *, version=None):
    try:
        parsed = UUID(value)
        return str(parsed) == value and (version is None or parsed.version == version)
    except (ValueError, TypeError, AttributeError):
        return False


class SharedSnapshot:
    def __init__(self, fetch, monotonic):
        self.fetch, self.clock = fetch, monotonic
        self.lock = asyncio.Lock()
        self.next_slot = float("-inf")
        self.value = None

    def invalidate(self):
        self.value = None
        self.next_slot = float("-inf")

    async def get(self):
        async with self.lock:
            if self.clock() >= self.next_slot:
                self.next_slot = self.clock() + 60
                try:
                    self.value = await asyncio.wait_for(self.fetch(), 5)
                except (TimeoutError, OSError) as error:
                    if isinstance(error, PermissionError):
                        self.value = None
                    # A missed poll never updates original acquisition timestamps.
                except ValueError:
                    self.value = None
            return self.value


def observation_age(row, generation, now, cap):
    if (not isinstance(row, dict) or not generation or row.get("generation") != generation
            or row.get("conflict") or row.get("invalidated") or not row.get("source")):
        return None
    try:
        age = (now - wire_instant(row.get("observed_at"))).total_seconds()
    except (ValueError, TypeError):
        return None
    return age if 0 <= age <= cap else None


def community(snapshot, generation, now, prefs):
    """Project matched G2.2 observations. Transport adapter must supply per-field provenance."""
    result = {"population": None, "capacity": None, "occupancy": None, "worlds": [],
              "population_age": None, "roster_age": None}
    if not isinstance(snapshot, dict) or not generation or snapshot.get("generation") != generation or snapshot.get("invalidated"):
        return result
    pop, roster, cap = (snapshot.get(key) for key in ("population","roster","capacity"))
    pop_age = observation_age(pop, generation, now, 75)
    roster_age = observation_age(roster, generation, now, 75)
    cap_age = observation_age(cap, generation, now, 60)
    if cap_age is not None and cap.get("kind") == "effective" and type(cap.get("value")) is int and cap["value"] > 0:
        result["capacity"] = cap["value"]
    if pop_age is not None and pop.get("complete") is True and type(pop.get("value")) is int and pop["value"] >= 0:
        result.update(population=pop["value"],population_age=pop_age)
        if (result["capacity"] and isinstance(pop.get("scope"), str) and pop["scope"]
                and pop["scope"] == cap.get("scope") and pop["value"] <= cap["value"]):
            result["occupancy"] = pop["value"] / cap["value"]
    if roster_age is None or roster.get("compatible") is not True:
        return result
    members = roster.get("sessions")
    if not isinstance(members,list) or len(members)>512:
        return result
    seen, worlds = set(), {}
    for member in members:
        if not isinstance(member,dict):
            return result
        session, world = member.get("session"), member.get("world")
        if not isinstance(session,str) or not session or session in seen or not isinstance(world,str) or not world or member.get("generation") != generation:
            return result
        seen.add(session)
        worlds[world] = worlds.get(world,0)+1
    result["roster_age"] = roster_age
    result["worlds"] = [(rule["label"],worlds.get(rule["id"],0))
                        for rule in sorted(prefs["worlds"],key=lambda w:w["order"]) if rule["public"]]
    return result


def available(caps, name, generation):
    return bool((name == "operation.status" or (generation and caps.get("game_generation") == generation))
                and 3 in caps.get("protocols", []) and
                any(f.get("name") == name and f.get("version") == 1 and f.get("state") == "available"
                    for f in caps.get("features", [])))


MEMBER = {"target_uuid", "precondition", "generation"}
SHAPES = {
    "player.inspect": {"target_uuid"}, "group.describe": {"group_id"}, "whitelist.inspect": {"target_uuid"},
    "operation.status": {"operation_id"}, "smp.admit": MEMBER | {"current_name"},
    "account.ban": MEMBER | {"current_name"}, "group.member.add": MEMBER | {"group_id"},
    "group.member.remove": MEMBER | {"group_id"}, "whitelist.member.add": MEMBER,
    "whitelist.member.remove": MEMBER, "announcement.send": {"text", "generation"},
}
INTENTS = frozenset(name for name, fields in SHAPES.items() if "precondition" in fields)


def inspection_result(doc, now, *, target, generation, requested_intent):
    names = {"identity","effective_grants","groups","direct_whitelist","ban","restrictions"}
    if not isinstance(doc,dict) or set(doc) != names|{"target_uuid","generation","observed_at","precondition"} or doc["target_uuid"] != target:
        raise ValueError("Invalid restricted inspection")
    if doc["generation"] not in (None,generation):
        raise ValueError("Inspection generation changed")
    seen = wire_instant(doc["observed_at"]) if doc["observed_at"] is not None else None
    if seen and seen > now:
        raise ValueError("Inspection time is in the future")
    for name in names:
        cell = doc[name]
        if not isinstance(cell,dict) or set(cell) != {"state","value","source","observed_at"}:
            raise ValueError("Invalid inspection cell")
        state,value,source,at = (cell[k] for k in ("state","value","source","observed_at"))
        if state not in {"known","unknown","unavailable"}:
            raise ValueError("Invalid inspection state")
        if source is not None and (not isinstance(source,str) or not 1<=len(source)<=128):
            raise ValueError("Invalid evidence source")
        if at is not None and wire_instant(at) > now:
            raise ValueError("Cell time is in the future")
        if state != "known":
            if value is not None:
                raise ValueError("Unqualified data cannot advertise a value")
            continue
        if source is None or at is None:
            raise ValueError("Known data requires provenance")
        if name == "identity":
            ok = isinstance(value,dict) and set(value)=={"username"} and isinstance(value["username"],str) and 1<=len(value["username"])<=128
        elif name == "direct_whitelist":
            ok = type(value) is bool
        elif name == "ban":
            ok = isinstance(value,dict) and set(value)=={"active","expires_at"} and type(value["active"]) is bool
            if ok and value["expires_at"] is not None:
                ok = value["active"] and wire_instant(value["expires_at"]) > now
        else:
            ok = isinstance(value,list) and len(value)<=128 and all(isinstance(v,str) and 1<=len(v)<=128 for v in value)
        if not ok:
            raise ValueError("Invalid inspection value")
    if doc["precondition"] is not None:
        pre = doc["precondition"]
        if (not requested_intent or not generation or doc["generation"] != generation or seen is None
                or not isinstance(pre,dict) or set(pre)!={"reference","expires_at"}
                or not isinstance(pre["reference"],str) or not 1<=len(pre["reference"])<=128
                or not now < wire_instant(pre["expires_at"]) <= seen+timedelta(seconds=30)
                or any(doc[name]["state"] != "known" for name in names)):
            raise ValueError("Unusable write precondition")
    return doc


def identity_result(result, lookup, observed, now):
    """Consume only the correlated, approved four-field Bridge/3 projection."""
    if not isinstance(result,dict) or set(result)!={"uuid","username","authority","connection"}:
        raise ValueError("Unexpected native identity fields")
    username=result["username"]
    if (not canonical_uuid(result["uuid"]) or not isinstance(username,str)
            or not re.fullmatch(r"[A-Za-z0-9_]{1,64}",username)
            or result["authority"] not in ("native_session","native_profile")
            or result["connection"] not in ("online","offline","unknown")
            or (result["authority"]=="native_session" and result["connection"]!="online")):
        raise ValueError("Unproved native identity")
    if "uuid" in lookup and lookup["uuid"]!=result["uuid"]:
        raise ValueError("Native UUID mismatch")
    if "username" in lookup and lookup["username"].casefold()!=username.casefold():
        raise ValueError("Native username mismatch")
    if not now-timedelta(seconds=30)<=observed<=now+timedelta(seconds=5):
        raise ValueError("Native identity source time out of range")


async def restricted_request(send_once, prefs, caps, generation, actor, guild, interaction, op, inputs, operation_id=None, *, now=None):
    owner(actor, guild)
    feature = "announcements" if op == "announcement.send" else "administration"
    if not isinstance(op, str) or not isinstance(inputs, dict):
        raise ValueError("Invalid operation")
    if not prefs["features"][feature] or not available(caps, op, generation):
        raise ValueError("Capability unavailable")
    keys = SHAPES.get(op)
    if op == "player.inspect" and "intended_operation" in inputs:
        intended = inputs["intended_operation"]
        if intended not in INTENTS:
            raise ValueError("Unknown inspection intent")
        keys = keys | {"intended_operation"}
        if intended.startswith("group.member."):
            keys |= {"group_id"}
    if op == "player.resolve" and set(inputs) in ({"username"}, {"uuid"}):
        keys = set(inputs)
    if keys is None or set(inputs) != keys or any(not isinstance(v, str) or not v.strip() for v in inputs.values()):
        raise ValueError("Invalid operation inputs")
    for name in ("uuid", "target_uuid", "operation_id"):
        if name in inputs and not canonical_uuid(inputs[name],version=4 if name=="operation_id" else None):
            raise ValueError("Noncanonical UUID")
    write = "generation" in inputs
    if write and (inputs["generation"] != generation or not canonical_uuid(operation_id,version=4)):
        raise ValueError("Current generation and stable operation ID required")
    if not write and operation_id is not None:
        raise ValueError("Read must not carry write identity")
    if op == "announcement.send" and (len(inputs["text"]) > 1000 or len(inputs["text"].encode()) > 4000):
        raise ValueError("Announcement too long")
    now = now if now is not None else datetime.now(timezone.utc)
    request = dict(protocol_version=3, request_id=str(uuid4()), operation=op, inputs=dict(inputs),
                   actor=dict(guild_id=str(guild), user_id=str(actor), interaction_id=str(interaction)),
                   issued_at=as_wire_utc(now), expires_at=as_wire_utc(now+timedelta(seconds=30)))
    if write:
        request["operation_id"] = operation_id
    if len(json.dumps(request).encode()) > 8192:
        raise ValueError("Request too large")
    try:
        reply = await asyncio.wait_for(send_once(request), 5)
        if not isinstance(reply, dict) or any(reply.get(k) != request[k] for k in ("protocol_version","request_id","operation")):
            raise ValueError("Uncorrelated response")
        reply_fields = {"protocol_version","request_id","operation","observed_at","outcome","result","error"}
        if write:
            reply_fields.add("operation_id")
        if set(reply) != reply_fields:
            raise ValueError("Invalid response envelope")
        if (reply.get("outcome") not in {"verified","already_satisfied","accepted","running","partial","uncertain","rejected","conflict","unavailable","unsupported","expired"}
                or "result" not in reply or "error" not in reply
                or len(json.dumps(reply).encode()) > 65536):
            raise ValueError("Invalid response")
        if reply["outcome"] in {"verified","already_satisfied"} and (reply["error"] is not None or not isinstance(reply["result"],dict)):
            raise ValueError("Verified response lacks typed evidence")
        observed = wire_instant(reply.get("observed_at"))
        # Native identity carries source acquisition time, not a proxy receipt stamp.
        oldest = 30 if op=="player.resolve" and reply["outcome"]=="verified" else 5
        if not now-timedelta(seconds=oldest) <= observed <= now+timedelta(seconds=30):
            raise ValueError("Uncorrelated response time")
        if (write and reply.get("operation_id") != operation_id) or (not write and "operation_id" in reply):
            raise ValueError("Uncorrelated operation")
        if op == "operation.status" and reply["outcome"] == "verified":
            status = reply["result"]
            if (status.get("evidence_ref", inputs["operation_id"]) != inputs["operation_id"]
                    or not isinstance(status.get("stage"), str)):
                raise ValueError("Uncorrelated operation status")
        if op == "player.inspect" and reply["outcome"] == "verified":
            inspection_result(reply["result"], max(now,observed), target=inputs["target_uuid"],
                              generation=generation, requested_intent=inputs.get("intended_operation"))
        if op == "player.resolve":
            if reply["outcome"] == "verified":
                identity_result(reply["result"], inputs, observed, now)
            elif reply["outcome"] == "unavailable" and reply["result"] is None:
                error = reply["error"]
                if not isinstance(error, dict) or error.get("code") not in ("TARGET_NOT_FOUND", "IDENTITY_CONFLICT"):
                    raise ValueError("Unqualified identity failure")
            else:
                raise ValueError("Unexpected identity outcome")
        return reply
    except (TimeoutError, OSError, ValueError):
        return {"outcome": "uncertain" if write else "unavailable", "operation_id": operation_id}


def discord_chat(prefs, *, guild, channel, message, sender, display, text, bot=False, webhook=False, command=False):
    f = prefs["features"]
    if (guild != GUILD or not f["chat_enabled"] or not f["discord_to_hytale"] or
            str(channel) not in prefs["destinations"]["chat_channels"] or bot or webhook or command):
        return None
    if not text.strip() or len(text) > 500 or len(text.encode()) > 2000:
        return None
    return dict(message_id=str(message), origin="discord", channel_id=str(channel), sender_id=str(sender),
                display_name=display[:128], text=text, audience="tll_public")


def delivery_routes(event, prefs, *, generation, epoch, settled, now):
    fields = {"event_version","event_id","sequence","epoch","game_generation","type",
              "occurred_at","expires_at","origin","audience","payload"}
    if (not isinstance(event,dict) or set(event)!=fields or type(event["event_version"]) is not int
            or event["event_version"]!=1 or not canonical_uuid(event["event_id"],version=4)
            or type(event["sequence"]) is not int or not 0<event["sequence"]<2**63
            or not isinstance(event["epoch"],str) or not event["epoch"]):
        return "invalid", []
    kind, event_generation = event["type"], event["game_generation"]
    if not isinstance(kind,str):
        return "invalid", []
    host = kind in HOST_EVENTS
    audience = "tll_public" if kind=="chat.global" else "tll_activity"
    if (not host and kind not in NATIVE_REPORTS and kind != "chat.global") or event["audience"]!=audience or event["origin"]!=("receiver" if host else "hytale"):
        return "invalid", []
    if not (host and event_generation is None) and (not generation or event_generation != generation):
        return "invalid", []
    payload = event["payload"]
    if host:
        expected = {"prior_epoch","expected","observed"} if kind=="events.gap" else {"state","evidence_time"}
        if kind=="game.restarted":
            expected.add("previous_generation")
        if kind=="game.version":
            expected.update(("old_version","new_version"))
    elif kind=="chat.global":
        expected = {"session","display_name","text","message_id"}
    elif kind.startswith("player."):
        expected = {"display_name","session","world"}
        if kind=="player.first_verified":
            expected.add("evidence_ref")
    elif kind=="game.ready":
        expected = {"state","evidence_time"}
    else:
        expected = {"count","threshold"} if kind=="population.threshold" else {"world","count"}
    if (not isinstance(payload,dict) or set(payload)!=expected
            or any(not ((type(v) is int and v>=0) if k in {"count","threshold","expected","observed"}
                        else (isinstance(v,str) and v.strip() and len(v)<=(500 if k=="text" else 128))) for k,v in payload.items())):
        return "invalid", []
    try:
        at, expires = wire_instant(event["occurred_at"]), wire_instant(event["expires_at"])
        if "evidence_time" in payload and wire_instant(payload["evidence_time"])>now:
            return "invalid", []
    except (ValueError,TypeError):
        return "invalid", []
    if not at<=now or not at<expires:
        return "invalid", []
    if event["epoch"] != epoch or event["sequence"] > settled+1:
        return "gap", []
    if event["sequence"] <= settled:
        return "settled", []
    if kind=="events.gap":
        return "gap", []
    if now>=expires or (kind=="chat.global" and (now-at).total_seconds()>30):
        return "expired", []
    f = prefs["features"]
    if event["type"] == "chat.global":
        ok = f["chat_enabled"] and f["hytale_to_discord"]
        key = "chat_channels"
    else:
        categories = prefs["reporting"]["categories"]
        ok = f["activity_reporting"] and (REPORT_IDS[kind] in categories or kind in categories)
        key = "activity"
    return "eligible" if ok else "suppressed", list(prefs["destinations"][key]) if ok else []


async def deliver_event(event, preferences, journal, publish, *, generation, now, authenticated=False,
                        route_plan=None, route_revision=None, targets=None, on_valid=None):
    """Journal is an injected 04-owned contract, contacted only on a verified stream."""
    if not authenticated:
        return "invalid"
    epoch, cursor = await journal.cursor()
    try:
        doc = preferences.read()
    except PreferencesUnavailable:
        return "held_preferences"
    time_now = now if callable(now) else lambda: now
    current_generation = generation if callable(generation) else lambda: generation
    state, routes = delivery_routes(event, doc, generation=current_generation(), epoch=epoch, settled=cursor, now=time_now())
    if state == "settled":
        return await journal.replay_status(event)
    if state in ("gap","invalid"):
        return state
    if on_valid is not None and state != "expired":
        on_valid()
    payload = event["payload"]
    if event["type"] == "chat.global":
        body = f"{payload['display_name']}: {payload['text']}"
    else:
        body = " · ".join(str(v) for v in (event["type"],payload.get("display_name"),payload.get("world")) if v)
    if route_plan is None:
        destinations = await journal.destinations(event, routes, doc["revision"])
    else:
        destinations = await journal.destinations(event, sorted(route_plan), route_revision, wire_plan=route_plan)
    outcomes = {}
    for route in destinations:
        try:
            fresh = preferences.read()
            fresh_state, active = delivery_routes(event, fresh,generation=current_generation(),epoch=epoch,settled=cursor,now=time_now())
        except PreferencesUnavailable:
            fresh_state = "held_preferences"
            active = []
        previous = await journal.reserve_delivery(event, route)
        if previous:
            outcomes[route] = previous
            continue
        target = route if targets is None else targets.get(route)
        upstream = "eligible" if route_plan is None else route_plan[route]
        if upstream != "eligible" or fresh_state == "expired" or target not in active:
            terminal = upstream if upstream != "eligible" else "expired" if fresh_state == "expired" else "suppressed"
            await journal.finish_delivery(event, route, terminal)
            outcomes[route] = terminal
            continue
        try:
            await asyncio.wait_for(publish(target, body[:1900], mentions=False), 5)
            disposition = "delivered"
        except (TimeoutError, OSError):
            disposition = "uncertain"
        await journal.finish_delivery(event, route, disposition)
        outcomes[route] = disposition
    return await journal.settle(event, outcomes, state)
