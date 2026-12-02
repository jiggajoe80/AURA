"""Per-command publication for the AURA HTLL guild diagnostics."""

from dataclasses import dataclass
from typing import Mapping

from discord.http import Route

COMMANDS = {
    "htll-ping": "AURA HTLL: Verify the private Hytale bridge round trip",
    "htll-status": "AURA HTLL: Inspect integration and Hytale liveness evidence",
}


def _matches(row: dict, name: str, description: str, app: int, guild: int) -> bool:
    return (
        row.get("name") == name and row.get("type") == 1
        and row.get("description") == description
        and row.get("application_id") == str(app)
        and row.get("guild_id", str(guild)) == str(guild)
        and row.get("default_member_permissions") == "0"
        and not row.get("options") and not row.get("nsfw")
        and not row.get("name_localizations") and not row.get("description_localizations")
        and isinstance(row.get("id"), str) and row["id"].isdigit()
    )


def _unrelated(rows: list[dict], name: str) -> dict:
    return {
        row["id"]: {k: v for k, v in row.items() if k != "version"}
        for row in rows if row["name"] != name or row["type"] != 1
    }


@dataclass(frozen=True)
class Publication:
    name: str
    outcome: str
    command_id: str | None = None


async def publish(http, app: int, guild: int, owned_ids: Mapping[str, str]) -> list[Publication]:
    results = []
    for name, description in COMMANDS.items():
        global_before = await http.get_global_commands(app)
        before = await http.get_guild_commands(app, guild)
        existing = [row for row in before if row["name"] == name and row["type"] == 1]
        owned = owned_ids.get(name)
        if any(row["name"] == name for row in global_before) or len(existing) > 1:
            results.append(Publication(name, "collision"))
            continue
        if owned and (not existing or existing[0]["id"] != owned):
            results.append(Publication(name, "owned-id-mismatch"))
            continue
        if existing and _matches(existing[0], name, description, app, guild):
            results.append(Publication(name, "already-verified", existing[0]["id"]))
            continue
        if existing and (
            not owned or existing[0].get("application_id") != str(app)
            or existing[0].get("guild_id", str(guild)) != str(guild)
        ):
            results.append(Publication(name, "collision"))
            continue

        payload = {
            "name": name, "description": description, "options": [],
            "default_member_permissions": "0", "nsfw": False,
            "name_localizations": None, "description_localizations": None,
        }
        if existing:
            # discord.py 2.4 edit_guild_command filters out default_member_permissions.
            route = Route("PATCH", "/applications/{application_id}/guilds/{guild_id}/commands/{command_id}",
                          application_id=app, guild_id=guild, command_id=int(owned))
            written = await http.request(route, json=payload)
        else:
            written = await http.upsert_guild_command(app, guild, payload={**payload, "type": 1})
        after = await http.get_guild_commands(app, guild)
        global_after = await http.get_global_commands(app)
        matches = [row for row in after if row["name"] == name and row["type"] == 1]
        if (
            len(matches) != 1 or not _matches(matches[0], name, description, app, guild)
            or matches[0]["id"] != written.get("id")
            or (existing and matches[0]["id"] != owned)
            or _unrelated(before, name) != _unrelated(after, name)
            or _unrelated(global_before, "") != _unrelated(global_after, "")
        ):
            raise RuntimeError("HTLL command publication requires registry reconciliation")
        results.append(Publication(name, "updated" if existing else "created", matches[0]["id"]))
    return results
