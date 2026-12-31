"""Read torrent index metadata through the Studio persona's own Hub grant."""

from __future__ import annotations

import json
import os
import re
from decimal import Decimal
from ipaddress import ip_address
from urllib.parse import parse_qs, urlsplit

import httpx
from fastapi import HTTPException
from vera_shared.redact_view import redact_view

PROFILE = "staff-torrent-search"
TOOL = "vera__torrent__search_torrents"
SIZE = re.compile(r"(\d+(?:[.,]\d+)?)\s*([kmgtкмгт](?:i|и)?[bб]|bytes?|байт)", re.I)
MAX_SIZE = re.compile(r"(?:до|не более|не больше|at most|up to|<=|≤)\s*" + SIZE.pattern, re.I)


def _search_terms(task: str) -> str:
    terms = MAX_SIZE.sub("", task)
    terms = re.sub(r"^В Download Station:\s*", "", terms)
    terms = re.sub(r"^(?:найди|нужен|нужна|нужно|find|search for)\s+", "", terms, flags=re.I)
    return " ".join(terms.split())


def query_for(task: str) -> str:
    if redact_view(task) != task:
        raise HTTPException(422, "Оставьте в запросе только общедоступные условия поиска")
    query = _search_terms(task)
    if not 2 <= len(query) <= 200 or not query.isprintable() or not any(c.isalnum() for c in query):
        raise HTTPException(422, "Укажите от 2 до 200 печатных знаков условий поиска")
    return query


def public_url(value: str, *, tracker: bool = False) -> bool:
    try:
        uri = urlsplit(value)
        host = (uri.hostname or "").rstrip(".")
        port = uri.port
        schemes = {"https", "http", "udp"} if tracker else {"https"}
        if (uri.scheme not in schemes or uri.username or uri.password or uri.fragment
                or uri.query or (not tracker and port not in (None, 443)) or "." not in host
                or host.endswith((".local", ".internal", ".localhost"))):
            return False
        try:
            return ip_address(host).is_global
        except ValueError:
            return bool(re.fullmatch(
                r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,63}", host, re.I,
            ))
    except ValueError:
        return False


def download_reference(row: dict) -> dict[str, str | None]:
    references: dict[str, str | None] = {"magnet_uri": None, "torrent_url": None}
    for key in references:
        value = row.get(key)
        if (not isinstance(value, str) or redact_view(value) != value
                or any(c.isspace() or ord(c) < 32 for c in value)):
            continue
        try:
            uri = urlsplit(value)
            if key == "magnet_uri":
                hashes = parse_qs(uri.query).get("xt", [])
                valid = (uri.scheme == "magnet" and not uri.netloc and not uri.path
                         and not uri.fragment and len(hashes) == 1 and bool(
                             re.fullmatch(r"urn:btih:(?:[0-9a-f]{40}|[a-z2-7]{32})", hashes[0], re.I)))
                valid = valid and set(parse_qs(uri.query)) <= {"xt", "dn", "tr"}
                valid = valid and not any(re.search(
                    r"(?:password|secret|token|api[_-]?key|bearer)[=: %]", name, re.I,
                ) for name in parse_qs(uri.query).get("dn", []))
                valid = valid and all(
                    public_url(url, tracker=True)
                    for url in parse_qs(uri.query).get("tr", [])
                )
            else:
                valid = public_url(value) and uri.path.endswith(".torrent") and not uri.query
        except ValueError:
            continue
        if valid:
            references[key] = value
    return references


def byte_count(match: re.Match) -> Decimal:
    unit = match[2].lower().translate(str.maketrans("кмгтиб", "kmgtib"))
    power = "kmgt".find(unit[0]) + 1
    return Decimal(match[1].replace(",", ".")) * (1024 if "i" in unit else 1000) ** power


def matches(task: str, row: dict) -> bool:
    if not isinstance(row.get("name"), str):
        return False
    terms = _search_terms(task)
    name = row["name"].casefold()
    for term in re.findall(r"[^\W_]+(?:[.+-][^\W_]+)*", terms.casefold()):
        if not re.search(r"(?<!\w)" + re.escape(term) + r"(?!\w|\.\d)", name):
            return False
    if SIZE.search(task) and row.get("size") is None:
        return False
    if bound := MAX_SIZE.search(task):
        size = SIZE.fullmatch(str(row["size"]).strip())
        return size is not None and byte_count(size) <= byte_count(bound)
    return True


async def queue_delivery(row: dict) -> dict:
    token = os.environ.get("NAS_QUEUE_PRODUCER_TOKEN")
    if not token:
        raise HTTPException(503, "Доступ агента к очереди NAS не настроен")
    reference = row.get("torrent_url")
    if not reference:
        hashes = parse_qs(urlsplit(row["magnet_uri"]).query).get("xt", [])
        if len(hashes) != 1 or not re.fullmatch(r"urn:btih:[0-9a-f]{40}", hashes[0], re.IGNORECASE):
            raise HTTPException(422, "Нет подтверждённого magnet для Download Station")
        reference = "magnet:?xt=" + hashes[0].lower()
    async with httpx.AsyncClient(timeout=15, follow_redirects=False) as client:
        try:
            response = await client.post(
                "https://dima.veranda.my/v1/nas-queue/jobs",
                headers={"Authorization": f"Bearer {token}"},
                json={"torrent_url": reference},
            )
            if response.status_code == 422:
                raise HTTPException(422, "Шлюз не подтвердил официальную раздачу для NAS")
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise HTTPException(502, "Шлюз не подтвердил постановку в очередь NAS") from exc
    return response.json()


async def context(task: str | list[str]) -> str:
    from dashboard.console.studio_team.torrent_batch import search_batch

    result = await search_batch(task)
    if not isinstance(task, str) or not task.startswith("В Download Station:"):
        return result
    data = json.loads(result)
    items = data["items"]
    if len(items) == 1 and items[0]["status"] != "error" and items[0]["download_reference"]:
        data["delivery"] = await queue_delivery(items[0]["candidate"])
    return json.dumps(data, ensure_ascii=False)
