"""Bounded, independently withdrawable public adapters. No native authority."""
from __future__ import annotations

import asyncio
import copy
import json
import re
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from time import monotonic
from urllib.parse import parse_qs, quote, urlencode, urlsplit
from uuid import UUID

DATA_CAP = 256 * 1024
IMAGE_CAP = 2 * 1024 * 1024
FIELDS = {
    "PlayerDB": {"username", "uuid"},
    "HyTags": {"username", "uuid", "badges", "history", "appearance_history", "availability", "social"},
    "Hyvatar": {"headshot", "body", "viewer", "cape", "cosmetics", "preview"},
    "HytaleONE": {"servers", "page"},
}
from pathlib import Path
HOSTS = json.loads(Path(__file__).with_name("htll_sources.json").read_text(encoding="utf8"))
DIRECTORY=HOSTS.pop("directory")
APPEARANCE = HOSTS.pop("appearance")
if any(not re.fullmatch(r"[a-z0-9.-]+", host) for host in [*HOSTS.values(), APPEARANCE]):
    raise ValueError("Invalid provider configuration")
COSMETIC_PATH = "/render/cosmetic/cape/Cape_Forest_Guardian.Green.Neck_Piece"
VISUALS = {"head":"", "body":"full/", "cape":"cape/", "viewer":"glb/"}
VISUAL_QUERY = {"head":"", "body":"size=256&rotate=-30", "cape":"size=256&rotate=180",
                "viewer":"rotate=45&bg=151914", "cosmetic":"rotate=25&size=256"}


def documented_route(url, cap):
    u = urlsplit(url)
    host = u.hostname
    if host == DIRECTORY:
        if not public_url(url,host) or cap!=DATA_CAP:return False
        if re.fullmatch(r"/servers/[0-9a-f-]{36}",u.path):return not u.query
        query=parse_qs(u.query,keep_blank_values=True)
        return (u.path=="/servers" and set(query)<={"patchline","page","q"} and
                query.get("patchline",["release"]) in (["release"],["pre-release"]) and
                all(len(values)==1 for values in query.values()) and
                bool(re.fullmatch(r"[1-9][0-9]{0,3}",query.get("page",["1"])[0])))
    if host == APPEARANCE:
        return (public_url(url, host) and cap == IMAGE_CAP
                and re.fullmatch(r"/(fullbody|headshot)/[A-Za-z0-9_]{3,16}", u.path)
                and re.fullmatch(r"size=(256|512)(&rotation=(-90|90|180))?", u.query))
    if host not in HOSTS.values() or not public_url(url,host):
        return False
    if host == HOSTS["PlayerDB"]:
        return cap==DATA_CAP and not u.query and bool(re.fullmatch(r"/api/player/hytale/[A-Za-z0-9_-]{1,36}",u.path))
    if host == HOSTS["HytaleONE"]:
        if cap==DATA_CAP and not u.query and re.fullmatch(r"/server/[a-zA-Z0-9_-]{1,100}",u.path):
            return True
        try:
            query = parse_qs(u.query,keep_blank_values=True,strict_parsing=True)
        except ValueError:
            return False
        return cap==DATA_CAP and u.path=="/api/v1/servers" and set(query)<={"q","limit","tag","page","country","sort"} and query.get("limit")==["5"] and all(len(v)==1 for v in query.values())
    if u.path==COSMETIC_PATH:
        return cap==IMAGE_CAP and u.query==VISUAL_QUERY["cosmetic"]
    for variant,prefix in VISUALS.items():
        if re.fullmatch(r"/render/"+prefix+r"[A-Za-z0-9_]{3,16}",u.path):
            return u.query==VISUAL_QUERY[variant] and cap==(DATA_CAP if variant=="viewer" else IMAGE_CAP)
    return False


def public_url(url, host):
    u = urlsplit(url)
    return (u.scheme == "https" and u.hostname == host and u.port in (None, 443)
            and u.username is None and u.password is None and not u.fragment)


@dataclass(frozen=True)
class PublicResponse:
    status: int
    headers: dict
    body: bytes


class PublicHTTPS:
    """Fixed-route public GET port opened only for an eligible lookup."""
    async def __aenter__(self):
        import aiohttp
        self.session = aiohttp.ClientSession(
            cookie_jar=aiohttp.DummyCookieJar(), trust_env=False, auto_decompress=False,
            timeout=aiohttp.ClientTimeout(total=5, connect=2, sock_read=3),
            headers={"User-Agent":"TheLeftLair-Switchblade/2 (community public lookups)",
                     "Accept-Encoding":"identity"},
        )
        return self

    async def __aexit__(self, *_):
        await self.session.close()

    async def __call__(self, url, cap):
        from aiohttp import ClientError
        if not documented_route(url,cap):
            raise ValueError("Public endpoint outside configured adapter")
        try:
            async with self.session.get(url,allow_redirects=False) as response:
                headers = {k.lower():v for k,v in response.headers.items()}
                if response.status!=200:
                    return PublicResponse(response.status,headers,b"")
                if response.content_length is not None and response.content_length>cap:
                    raise ValueError("Provider declared over-cap payload")
                if headers.get("content-encoding","identity").lower()!="identity":
                    raise ValueError("Unexpected compressed payload")
                body=bytearray()
                async for chunk in response.content.iter_chunked(8192):
                    if len(body)+len(chunk)>cap:
                        raise ValueError("Provider body exceeds cap")
                    body.extend(chunk)
                return PublicResponse(response.status,headers,bytes(body))
        except ClientError as error:
            raise OSError("Public provider request failed") from error


async def public_get(url, cap):
    async with PublicHTTPS() as transport:
        return await transport(url, cap)


class Throttled(ValueError):
    def __init__(self, seconds):
        self.seconds = seconds


def retry_delay(value, now):
    try:
        if value.isascii() and value.isdigit() and len(value) <= 12:
            return max(1, int(value))
        return max(1, (parsedate_to_datetime(value) - now).total_seconds())
    except (AttributeError, TypeError, ValueError, OverflowError):
        # Unknown Retry-After: require an explicit adapter reset.
        return float("inf")


def permitted_ttl(headers, maximum):
    control = headers.get("cache-control", "").lower()
    directives = {part.strip() for part in control.split(",")}
    if directives & {"no-store", "no-cache", "private", "must-revalidate"}:
        return 0
    if not directives & {"public"} and not any(i.startswith("max-age=") for i in directives):
        return 0   # No assumed permission to retain a response.
    limit = re.search(r"(?:^|,)\s*max-age=(\d+)", control)
    age = headers.get("age", "0")
    if not re.fullmatch(r"[0-9]{1,12}", age):
        return 0
    return min(maximum, max(0, int(limit[1]) - int(age))) if limit else 0


class PublicAdapter:
    """One provider. The host supplies a fixed-origin, cookie-free GET implementation."""
    def __init__(self, name, get, *, clock=monotonic, now=lambda: datetime.now(timezone.utc), view="head"):
        self.name, self.get, self.clock, self.now = name, get, clock, now
        self.allowed_hosts = {HOSTS[name]}
        self.view = view
        self.cache = OrderedDict()
        self.pending = {}
        self.lock = asyncio.Semaphore(1)
        self.next_request = float("-inf")
        self.cooldown = float("-inf")
        self.suspended = False

    def route(self, query, *, page=1, tag=None, view=None):
        if self.name == "PlayerDB":
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,36}", query):
                raise ValueError("Invalid identity query")
            return "https://" + HOSTS[self.name] + "/api/player/hytale/" + quote(query, safe=""), DATA_CAP
        if self.name == "HytaleONE":
            if (type(page) is not int or not 1<=page<=10000
                    or tag is not None and not re.fullmatch(r"[a-z0-9-]{1,32}",tag)):
                raise ValueError("Invalid directory filter")
            args={"q":query,"limit":5}
            if page != 1:
                args["page"]=page
            if tag is not None:
                args["tag"]=tag
            return "https://" + HOSTS[self.name] + "/api/v1/servers?" + urlencode(args), DATA_CAP
        if self.name == "Hyvatar":
            view=view or self.view
            if view=="cosmetic":
                return "https://hyvatar.io"+COSMETIC_PATH+"?"+VISUAL_QUERY[view],IMAGE_CAP
            if view in VISUALS and re.fullmatch(r"[A-Za-z0-9_]{3,16}",query):
                args=VISUAL_QUERY[view]
                url="https://hyvatar.io/render/"+VISUALS[view]+quote(query,safe="")+("?" + args if args else "")
                return url,DATA_CAP if view=="viewer" else IMAGE_CAP
        raise ValueError("Unqualified render route")

    def parse(self, reply, url, cap):
        observed = self.now()
        headers = {str(k).lower(): str(v) for k,v in reply.headers.items()}
        if reply.status == 429:
            raise Throttled(retry_delay(headers.get("retry-after", ""), observed))
        if reply.status in (401, 403) or 300 <= reply.status < 400:
            self.suspended = True
            raise PermissionError("Provider access held")
        if reply.status != 200:
            raise OSError("Provider unavailable")
        if type(reply.body) is not bytes or len(reply.body) > cap:
            raise ValueError("Body cap")
        media = headers.get("content-type", "").partition(";")[0].strip().lower()
        result = {"observed_at": observed.isoformat()}
        if self.name == "Hyvatar":
            if urlsplit(url).path.startswith("/render/glb/"):
                if media!="text/html" or not re.search(rb"(?i)<(?:!doctype\s+html|html)[\s>]",reply.body[:2048]):
                    raise ValueError("Unexpected viewer document")
                result["viewer"]=url
                return result,0
            if media != "image/png" or len(reply.body) < 33 or not reply.body.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0dIHDR"):
                raise ValueError("Invalid media signature")
            width = int.from_bytes(reply.body[16:20], "big")
            height = int.from_bytes(reply.body[20:24], "big")
            if not (1 <= width <= 1024 and 1 <= height <= 1024):
                raise ValueError("Media dimensions exceed cap")
            # Documented generic fallback makes a valid PNG insufficient for identity.
            result["preview"] = url
            return result, 0
        if media not in ("application/json",) and not media.endswith("+json"):
            raise ValueError("Unexpected media type")
        doc = json.loads(reply.body)
        if not isinstance(doc, dict):
            raise ValueError("Expected JSON object")
        if self.name == "PlayerDB":
            player = doc["data"]["player"]
            if doc.get("success") is not True or not isinstance(player["username"], str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", player["username"]):
                raise ValueError("Unproved identity result")
            requested = url.rsplit("/", 1)[-1]
            identifier = str(UUID(player["id"]))
            if requested.casefold() not in {identifier, player["username"].casefold()}:
                raise ValueError("Identity query mismatch")
            result.update(username=player["username"], uuid=identifier)
            return result, permitted_ttl(headers, 300)
        rows = doc["servers"]
        if not isinstance(rows, list) or len(rows) > 5:
            raise ValueError("Unexpected directory page")
        pagination = doc.get("pagination")
        if pagination is not None:
            requested_page = int(parse_qs(urlsplit(url).query).get("page", ["1"])[0])
            if (not isinstance(pagination, dict) or type(pagination.get("page")) is not int
                    or pagination["page"] != requested_page or type(pagination.get("hasMore")) is not bool):
                raise ValueError("Directory page mismatch")
            result["page"] = f"{requested_page} · " + ("more available" if pagination["hasMore"] else "last page")
        items = []
        for row in rows:
            name, count = row["name"], row["playersOnline"]
            if not isinstance(name, str) or not name.strip() or (count is not None and (type(count) is not int or count < 0)):
                raise ValueError("Unexpected listing")
            stamp = row.get("lastPingAt")
            time_label = ""
            if isinstance(stamp,str):
                at = datetime.fromisoformat(stamp)
                if at.utcoffset() is None or at>observed:
                    raise ValueError("Unexpected listing time")
                time_label = " · as of "+at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
            items.append(f"{name[:90]} · {count if count is not None else 'player count unavailable'}{time_label}")
        result["servers"] = items
        return result, permitted_ttl(headers, 60)

    async def _read(self, key, url, cap):
        try:
            async with self.lock:
                if self.suspended or self.clock() < max(self.cooldown, self.next_request):
                    raise OSError("Provider cooling down")
                self.next_request = self.clock() + (10 if self.name == "HytaleONE" else 5)
                try:
                    reply = await asyncio.wait_for(self.get(url, cap), 5)
                    record, ttl = self.parse(reply, url, cap)
                except Throttled as error:
                    self.cooldown = self.clock() + error.seconds
                    raise
                if ttl:
                    self.cache[key] = (self.clock() + ttl, record)
                    self.cache.move_to_end(key)
                    while len(self.cache) > 64:
                        self.cache.popitem(last=False)
                return record
        finally:
            self.pending.pop(key, None)

    async def __call__(self, query, *, page=1, tag=None, view=None):
        url, cap = self.route(query,page=page,tag=tag,view=view)
        key = url.casefold() if self.name=="PlayerDB" else url
        if self.suspended:
            raise PermissionError("Provider access held")
        cached = self.cache.get(key)
        if cached and cached[0] > self.clock():
            return copy.deepcopy(cached[1])
        self.cache.pop(key, None)
        if key not in self.pending:
            if self.pending:
                raise OSError("Provider busy")
            self.pending[key] = asyncio.create_task(self._read(key, url, cap))
            self.pending[key].add_done_callback(lambda job: job.exception() if not job.cancelled() else None)
        return copy.deepcopy(await asyncio.shield(self.pending[key]))


class PublicIntelligence:
    def __init__(self, providers):
        self.providers = {k:v for k,v in providers.items() if k in FIELDS}

    async def lookup(self, query, *, directory=False, visual=None, view=None, page=1, tag=None):
        if not isinstance(query, str) or not re.fullmatch(r"[\w .-]{1,100}", query):
            raise ValueError("Invalid lookup")

        async def read(name, adapter):
            try:
                request = adapter(query,page=page,tag=tag,view=view) if isinstance(adapter,PublicAdapter) else adapter(query)
                row = await asyncio.wait_for(request, 5.1)
                values = {}
                for key in FIELDS[name]:
                    value = row.get(key)
                    if value is None:
                        continue
                    if key == "uuid":
                        value = str(UUID(value))
                    elif name == "Hyvatar":
                        if not isinstance(value, str) or not any(public_url(value, host) for host in adapter.allowed_hosts):
                            continue
                    elif isinstance(value, list):
                        value = [v[:160] for v in value[:10] if isinstance(v, str)]
                    elif isinstance(value, str):
                        value = value[:240]
                    else:
                        continue
                    values[key] = value
                return {"source": name, "observed_at": row["observed_at"], "fields": values}
            except (KeyError, ValueError, TypeError, AttributeError, OSError, TimeoutError):
                return {"source": name, "fields": {}, "state": "unavailable"}

        def selected(name):
            if directory:
                return name == "HytaleONE"
            if visual is True:
                return name == "Hyvatar"
            return name != "HytaleONE" and (visual is None or name != "Hyvatar")

        return await asyncio.gather(*(read(k,v) for k,v in self.providers.items() if selected(k)))


def bind_public_lookup(bot, names):
    # Qualification and community surfaces share the same provider budget.
    adapters = getattr(bot, "switchblade_public_adapters", None)
    if adapters is None:
        adapters = bot.switchblade_public_adapters = {}
    for name in names:
        if name not in adapters:
            adapters[name] = PublicAdapter(name, public_get)
    return PublicIntelligence({name: adapters[name] for name in names})


