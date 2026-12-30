"""Read publisher metadata through the Studio persona's own Hub grant."""

from __future__ import annotations

import json
import os
import re
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit

import httpx
from fastapi import HTTPException
from vera_shared.hub import agent_tools
from vera_shared.redact_view import redact_view

PROFILE = "staff-torrent-search"
TOOL = "vera__torrent__search_torrents"
PRODUCTS = re.compile(r"\b(ubuntu|debian|libreoffice|7-zip)\b", re.I)
DETAILS = re.compile(r"\b(?:lts|server|desktop|netinst|amd64|arm64|windows|x64|x86)\b", re.I)
VERSION = re.compile(r"\s+(?:v|версии?\s+)?(\d+(?:\.\d+){1,3})\b", re.I)
SIZE = re.compile(r"(\d+(?:[.,]\d+)?)\s*([kmgtкмгт](?:i|и)?[bб]|bytes?|байт)", re.I)
MAX_SIZE = re.compile(r"(?:до|не более|не больше|at most|up to|<=|≤)\s*" + SIZE.pattern, re.I)
HOSTS = {
    "releases.ubuntu.com", "cdimage.debian.org", "download.documentfoundation.org",
    "7-zip.org", "www.7-zip.org",
}


def query_for(task: str) -> str:
    if redact_view(task) != task:
        raise HTTPException(422, "Оставьте в запросе только общедоступные условия поиска")
    product = PRODUCTS.search(task)
    if not product:
        words = re.findall(r"[A-Za-z0-9][A-Za-z0-9.+-]*", task)
        if not words:
            raise HTTPException(422, "Укажите название раздачи")
        return " ".join(words)[:200]
    name = product.group().lower()
    terms = [name]
    version = VERSION.match(task, product.end())
    if name == "ubuntu" and version:
        terms.append(".".join(version.group(1).split(".")[:2]))
    elif version and name != "debian":
        terms.append(version.group(1))
    terms.extend(word.lower() for word in DETAILS.findall(task))
    return " ".join(dict.fromkeys(terms))


def download_reference(row: dict) -> dict[str, str]:
    magnet = row.get("magnet_uri")
    if isinstance(magnet, str):
        uri = urlsplit(magnet)
        hashes = parse_qs(uri.query).get("xt", [])
        if uri.scheme == "magnet" and any(
            re.fullmatch(r"urn:btih:(?:[0-9a-f]{40}|[a-z2-7]{32})", h, re.I) for h in hashes
        ):
            return {"magnet_uri": magnet}
    url = row.get("torrent_url")
    if not isinstance(url, str):
        return {}
    parsed = urlsplit(url)
    if (parsed.scheme == "https" and parsed.netloc == row["source"]
            and not parsed.query and not parsed.fragment
            and parsed.path.endswith("/" + str(row.get("name")) + ".torrent")):
        return {"torrent_url": url}
    return {}


def byte_count(match: re.Match) -> Decimal:
    unit = match[2].lower().translate(str.maketrans("кмгтиб", "kmgtib"))
    power = "kmgt".find(unit[0]) + 1
    return Decimal(match[1].replace(",", ".")) * (1024 if "i" in unit else 1000) ** power


def matches(task: str, row: dict) -> bool:
    if row.get("provenance") != "official_distribution" or row.get("source") not in HOSTS:
        return False
    name = row["name"].lower()
    product = PRODUCTS.search(task)
    if product and product.group().lower() not in name:
        return False
    if product:
        version = VERSION.match(task, product.end())
        if version and not re.search(r"(?<![.\d])" + re.escape(version[1]) + r"(?!\d)", name):
            return False
    for detail in DETAILS.findall(task):
        if detail.lower() != "lts" and detail.lower() not in name:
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
        if len(hashes) != 1 or not re.fullmatch(r"urn:btih:[0-9a-f]{40}", hashes[0], re.I):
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


async def context(task: str) -> str:
    reply = await agent_tools.call_tool("persona:" + PROFILE, TOOL, {"query": query_for(task)})
    if reply.get("isError") is not False:
        raise HTTPException(503, "Поиск раздач недоступен. Проверьте право профиля и состояние Хаба")
    try:
        data = json.loads(reply["content"][0]["text"])
        rows = [r for r in data["results"] if matches(task, r)]
        fields = ("name", "category", "size", "date", "seeders", "source", "provenance")
        with_reference = [
            {**{k: row.get(k) for k in fields}, **reference} for row in rows
            if (reference := download_reference(row))
        ]
        sources = data["sources"]
    except (AttributeError, IndexError, KeyError, TypeError, ValueError) as exc:
        raise HTTPException(502, "Хаб вернул неполные метаданные поиска") from exc
    delivery = {}
    if task.startswith("В Download Station:") and with_reference:
        delivery["delivery"] = await queue_delivery(with_reference[0])
    return json.dumps({**delivery, "results": with_reference, "sources": sources,
                       "matches_without_reference": len(rows) - len(with_reference)}, ensure_ascii=False)
