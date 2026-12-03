"""Render the fixed HTLL dashboard using validated and independent observations."""
from datetime import timedelta
import re
import unicodedata

import discord

from hytale_bridge import Origin, Outcome, Result


UNKNOWN = "Unknown"
GREEN = "🟩"
YELLOW = "🟨"
RED = "🟥"
READINESS = {
    "greenlight": "🟢 GREENLIGHT",
    "yellow": "🟡 YELLOW LIGHT",
    "red": "🔴 RED LIGHT",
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
    return str(timedelta(seconds=int(seconds))) if seconds is not None else UNKNOWN


def _occupancy(total, capacity):
    if total is None or capacity is None or total > capacity:
        return UNKNOWN
    tenths = 1000 * total // capacity
    if tenths < 700:
        color, label = GREEN, "Green"
    elif tenths < 900:
        color, label = YELLOW, "Yellow"
    else:
        color, label = RED, "Red"
    filled = min(10, (10 * total + capacity - 1) // capacity)
    return f"{color * filled}{'⬜' * (10 - filled)}\n{total} / {capacity} · {tenths / 10:.1f}% · {label}"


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


def _section(title, fields):
    embed = discord.Embed(title=title, colour=0x276749)
    for name, value in fields:
        embed.add_field(name=name, value=str(value), inline=False)
    return embed


def render_dashboard(bridge, elapsed_uptime, snapshot, *, runtime=None, simulated=False):
    receiver, connection, latency = connectivity(bridge)
    if connection == UNKNOWN and runtime is not None and runtime.outcome is Outcome.SUCCESS:
        _, connection, latency = connectivity(runtime)
        connection += " · runtime snapshot"
    fields = snapshot.fields if snapshot is not None else {}
    pop = snapshot.population if snapshot is not None else None
    total, capacity = fields.get("players_online"), fields.get("capacity")
    embeds = [
        _section("♣ The Left Lair | System Status", [
            ("A.U.R.A.", "Online · handled this interaction"),
            ("HTLL Receiver", receiver), ("Secure Connection", connection),
            ("Bridge response time", latency), ("AURA uptime", _duration(elapsed_uptime)),
        ]),
        _section("Hytale Runtime", [
            ("Hytale version", fields.get("version", UNKNOWN)),
            ("Server process", str(fields.get("process", UNKNOWN)).capitalize()),
            ("Game listener", str(fields.get("listener", UNKNOWN)).capitalize()),
            ("Server uptime", _duration(fields.get("uptime_seconds"))),
            ("Last restart", fields.get("last_restart", UNKNOWN)),
            ("Server performance", str(fields.get("performance", UNKNOWN)).capitalize()),
            ("Gameplay readiness", READINESS.get(fields.get("readiness"), "UNKNOWN")),
        ]),
        _section("Community Activity", [
            ("Total players online", total if total is not None else UNKNOWN),
            ("Actual configured maximum player capacity", capacity if capacity is not None else UNKNOWN),
            ("Dynamic occupancy bar", _occupancy(total, capacity)),
            ("Currently Adventuring", _roster(pop.survival) if pop is not None else UNKNOWN),
            ("Currently Playing Mini-games", _roster(pop.lobby) if pop is not None else UNKNOWN),
        ]),
    ]
    if simulated:
        embeds[0].description = "Simulated fixture. Hytale telemetry is not production evidence."
    return embeds
