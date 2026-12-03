"""Render the fixed HTLL dashboard using validated and independent observations."""
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import re
import unicodedata

import discord

from hytale_bridge import Detail, Origin, Outcome, Result


UNKNOWN = "Unknown"
GREEN = "🟩"
YELLOW = "🟨"
RED = "🟥"
READINESS = {
    "greenlight": "Green Light 🟢",
    "yellow": "Yellow Light 🟡",
    "red": "Red Light 🔴",
}
NAMES_LIMIT = 1024


def _units(s):
    return len(s.encode("utf-16-le")) // 2


def _display_name(name):
    cleaned = "".join(ch for ch in name if not unicodedata.category(ch).startswith("C"))
    cleaned = " ".join(cleaned.split()).translate(str.maketrans({"@": "＠", "<": "‹", ">": "›"}))
    cleaned = re.sub(r"(?i)\b(https?|discord):", r"\1：", cleaned)
    if not cleaned:
        return None
    return discord.utils.escape_markdown(cleaned, ignore_links=False)


def _roster(names):
    if not names:
        return "0 · No players"
    heading = str(len(names))
    lines = []
    shown = 0
    for raw in names:
        name = _display_name(raw)
        if name is None:
            continue
        left = len(names) - shown - 1
        suffix = f"\n… {left} more name(s) not shown" if left else ""
        line = "\n• " + name
        if _units(heading + "".join(lines) + line + suffix) > NAMES_LIMIT:
            break
        lines.append(line)
        shown += 1
    left = len(names) - shown
    return heading + "".join(lines) + (f"\n… {left} more name(s) not shown" if left else "")


def _duration(seconds):
    if seconds is None:
        return UNKNOWN
    remaining = int(seconds)
    parts = []
    for suffix, unit in (("d", 86400), ("h", 3600), ("m", 60), ("s", 1)):
        value, remaining = divmod(remaining, unit)
        if value:
            parts.append(f"{value}{suffix}")
    return " ".join(parts) or "0s"


def _restart(stamp):
    if stamp is None:
        return UNKNOWN
    try:
        local = datetime.fromisoformat(stamp).astimezone(ZoneInfo("America/New_York"))
    except (ValueError, ZoneInfoNotFoundError):
        return UNKNOWN
    period = "a.m." if local.hour < 12 else "p.m."
    return f"{local:%m/%d/%y} - {local.hour % 12 or 12}:{local.minute:02} {period}"


def _indicator(value, dot=None):
    if value == UNKNOWN:
        return "Unknown ⚪"
    return f"{value} {dot}" if dot else str(value)


def _players(total, capacity):
    ratio = f"{_indicator(total if total is not None else UNKNOWN)} / {_indicator(capacity if capacity is not None else UNKNOWN)}"
    if total is None and capacity is None:
        return _indicator(UNKNOWN)
    if total is None or capacity is None:
        return ratio
    if total > capacity:
        return f"{ratio}\nUnknown ⚪"
    tenths = 1000 * total // capacity
    color = GREEN if tenths < 700 else YELLOW if tenths < 900 else RED
    filled = min(10, (10 * total + capacity - 1) // capacity)
    return f"{ratio}\n{color * filled}{'⬜' * (10 - filled)} · {tenths / 10:.1f}%"


def connectivity(result: Result | None):
    if result is None or result.outcome is not Outcome.SUCCESS:
        return UNKNOWN, UNKNOWN, UNKNOWN
    simulated = result.origin is Origin.SIMULATED
    relation = "Simulated (not verified)" if simulated else "Verified"
    receiver = (result.receiver or UNKNOWN).capitalize()
    if simulated:
        receiver = "Simulated · " + receiver
    elapsed = UNKNOWN
    if result.elapsed_seconds is not None:
        elapsed = f"{result.elapsed_seconds * 1000:.0f} ms"
        if simulated:
            elapsed += " (simulated)"
    return receiver, relation, elapsed


def _rows(rows):
    lines = [f"{name:<20}  {value}" for name, value in rows]
    return "```\n" + "\n".join(lines) + "\n```"


def render_ping(result, *, version):
    receiver, connection, latency = connectivity(result)
    if (result is not None and result.origin is Origin.HTTPS
            and result.outcome is Outcome.FAILURE and result.detail is Detail.RECEIVER_REPORTED):
        receiver = "Reported failure"
    color = {"Ready": "🟢", "Degraded": "🟡", "Reported failure": "🔴"}.get(receiver)
    embed = discord.Embed(title="HTLL Connection 🍀", colour=0x276749)
    embed.description = _rows([
        ("HTLL Receiver", _indicator(receiver, color)),
        ("Secure Connection", _indicator(connection, "🟢" if connection == "Verified" else None)),
        ("Bridge response time", _indicator(latency)),
    ])
    embed.set_footer(text=f"A.U.R.A. × HTLL | v{version}")
    return embed


def render_dashboard(bridge, elapsed_uptime, snapshot, *, version, runtime=None, simulated=False):
    receiver, connection, latency = connectivity(bridge)
    if connection == UNKNOWN and runtime is not None and runtime.outcome is Outcome.SUCCESS:
        _, connection, latency = connectivity(runtime)
        connection += " · runtime snapshot"
    fields = snapshot.fields if snapshot is not None else {}
    pop = snapshot.population if snapshot is not None else None
    process, listener, performance = (fields.get(k, UNKNOWN).capitalize()
                                      for k in ("process", "listener", "performance"))
    embed = discord.Embed(title="HTLL System Status 🍀", colour=0x276749)
    if simulated:
        embed.description = "Simulated fixture. Hytale telemetry is not production evidence."
    embed.add_field(name="System Status", value=_rows([
        ("A.U.R.A.", "Online 🟢"),
        ("AURA uptime", _indicator(_duration(elapsed_uptime))),
        ("HTLL Receiver", _indicator(receiver, {"Ready": "🟢", "Degraded": "🟡"}.get(receiver))),
        ("Secure Connection", _indicator(connection, "🟢" if connection.startswith("Verified") else None)),
        ("Bridge response time", _indicator(latency)),
    ]), inline=False)
    embed.add_field(name="Hytale Runtime", value=_rows([
        ("Hytale version", _indicator(fields.get("version", UNKNOWN))),
        ("Server process", _indicator(process, {"Running": "🟢", "Starting": "🟡", "Stopped": "🔴"}.get(process))),
        ("Game listener", _indicator(listener, {"Accepting": "🟢", "Unavailable": "🔴"}.get(listener))),
        ("Server uptime", _indicator(_duration(fields.get("uptime_seconds")))),
        ("Last restart", _indicator(_restart(fields.get("last_restart")))),
        ("Server performance", _indicator(performance, {"Healthy": "🟢", "Degraded": "🟡", "Poor": "🔴"}.get(performance))),
        ("Gameplay readiness", READINESS.get(fields.get("readiness"), _indicator(UNKNOWN))),
    ]), inline=False)
    embed.add_field(name="Community Activity", value="**Players online**\n" +
                    _players(fields.get("players_online"), fields.get("capacity")), inline=False)
    embed.add_field(name="⚔️ Currently Adventuring", value=_roster(pop.survival) if pop else _indicator(UNKNOWN), inline=False)
    embed.add_field(name="🎮 Currently Playing Mini-games", value=_roster(pop.lobby) if pop else _indicator(UNKNOWN), inline=False)
    embed.set_footer(text=f"A.U.R.A. × HTLL | v{version}")
    return [embed]
