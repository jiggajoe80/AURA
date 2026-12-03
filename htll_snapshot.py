"""Validate the candidate read-only runtime snapshot without trusting free-form telemetry."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import re
from typing import Mapping


UTC = timezone.utc
MAX_PLAYERS = 512
TRANSITION_SECONDS = 30
FUTURE_SECONDS = 5
WORLD_NAMES = frozenset({"survival", "lobby"})

# Each observation is qualified independently. Readiness has stronger evidence
# requirements than the process and listener fields.
SPECS = {
    "version": (300, {"running_build"}),
    "process": (30, {"game_supervisor"}),
    "listener": (30, {"game_listener"}),
    "uptime_seconds": (30, {"instance_uptime"}),
    "last_restart": (300, {"instance_restart"}),
    "performance": (30, {"qualified_game_performance"}),
    "readiness": (30, {"verified_ready", "positive_availability", "confirmed_unavailable"}),
    "players_online": (20, {"connected_sessions"}),
    "capacity": (60, {"effective_capacity"}),
    "roster": (20, {"connected_world_membership"}),
}
READINESS = {
    "greenlight": "verified_ready",
    "yellow": "positive_availability",
    "red": "confirmed_unavailable",
}


@dataclass(frozen=True)
class Population:
    survival: tuple[str, ...]
    lobby: tuple[str, ...]


@dataclass(frozen=True)
class Snapshot:
    fields: Mapping[str, object]
    population: Population | None = None


def utc_stamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z", value
    ):
        return None
    try:
        return datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        return None


def bounded_int(value: object, low: int, high: int) -> bool:
    return type(value) is int and low <= value <= high


def tag(value: object, allowed) -> bool:
    return isinstance(value, str) and value in allowed


def valid_value(name, value, evidence, observed):
    if name == "version":
        return isinstance(value, str) and re.fullmatch(
            r"[0-9]{1,5}(?:\.[0-9]{1,5}){1,3}(?:-[A-Za-z0-9.]{1,20})?", value
        ) is not None
    if name == "process":
        return tag(value, ("running", "starting", "stopped"))
    if name == "listener":
        return tag(value, ("accepting", "unavailable"))
    if name == "uptime_seconds":
        return bounded_int(value, 0, 10 * 366 * 86400)
    if name == "last_restart":
        stamp = utc_stamp(value)
        return stamp is not None and stamp <= observed
    if name == "performance":
        return tag(value, ("healthy", "degraded", "poor"))
    if name == "readiness":
        return tag(value, READINESS) and READINESS[value] == evidence
    if name == "players_online":
        return bounded_int(value, 0, 100_000)
    if name == "capacity":
        return bounded_int(value, 1, 100_000)
    return isinstance(value, list) and len(value) <= MAX_PLAYERS


def _population(rows, total, observed):
    if len(rows) != total:
        return None
    groups = {"survival": [], "lobby": []}
    seen = set()
    for row in rows:
        if not isinstance(row, dict) or set(row) != {"session", "name", "world", "last_known"}:
            return None
        session, name, world, last = (row[k] for k in ("session", "name", "world", "last_known"))
        if (not isinstance(session, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", session)
                or session in seen or not isinstance(name, str) or not name.strip() or len(name) > 128):
            return None
        seen.add(session)
        if world is None:
            if not isinstance(last, dict) or set(last) != {"session", "world", "observed_at"}:
                return None
            t = utc_stamp(last["observed_at"])
            if (last["session"] != session or t is None or t > observed
                    or observed - t > timedelta(seconds=TRANSITION_SECONDS)):
                return None
            world = last["world"]
        elif last is not None:
            return None
        if not tag(world, WORLD_NAMES):
            return None
        groups[world].append(name)
    return Population(tuple(groups["survival"]), tuple(groups["lobby"]))


def decode_snapshot(result: object, now: datetime) -> Snapshot | None:
    """Reject incompatible envelopes, but retain independent valid observations."""
    if not isinstance(result, dict) or set(result) != {"observations"}:
        return None
    observations = result["observations"]
    if not isinstance(observations, dict) or observations.keys() - SPECS.keys():
        return None
    valid = {}
    for field, row in observations.items():
        if not isinstance(row, dict) or set(row) != {"state", "observed_at", "source", "value"}:
            continue
        if row["state"] != "verified":
            continue
        observed = utc_stamp(row["observed_at"])
        max_age, sources = SPECS[field]
        source, value = row["source"], row["value"]
        if (observed is None or not tag(source, sources)
                or not -FUTURE_SECONDS <= (now - observed).total_seconds() <= max_age
                or not valid_value(field, value, source, observed)):
            continue
        valid[field] = (value, observed)
    roster = valid.pop("roster", None)
    total = valid.get("players_online")
    population = None
    if roster is not None and total is not None and roster[1] == total[1]:
        population = _population(roster[0], total[0], roster[1])
    return Snapshot({key: value for key, (value, _) in valid.items()}, population)
