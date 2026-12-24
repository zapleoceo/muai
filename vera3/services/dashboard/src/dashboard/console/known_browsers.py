"""Address and browser of the owner's own verified Pult session. The pair is stored only as a hash."""
from __future__ import annotations

import hashlib
import ipaddress
import logging
import time
from datetime import datetime, timedelta

from fastapi import Request
from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)
KIND = "console_browser"
KEEP = timedelta(days=1)
REFRESH_S = 300
# https://www.cloudflare.com/ips: an address of the proxy itself instead of the visitor's.
CLOUDFLARE = tuple(ipaddress.ip_network(net) for net in (
    "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22", "141.101.64.0/18",
    "108.162.192.0/18", "190.93.240.0/20", "188.114.96.0/20", "197.234.240.0/22", "198.41.128.0/17",
    "162.158.0.0/15", "104.16.0.0/13", "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22",
    "2400:cb00::/32", "2606:4700::/32", "2803:f800::/32", "2405:b500::/32", "2405:8100::/32",
    "2a06:98c0::/29", "2c0f:f248::/32"))
_written: dict[str, float] = {}


def pair_id(address: str, browser: str) -> str | None:
    """None when the address is malformed or belongs to the Cloudflare proxy, or the browser is unknown."""
    try:
        ip = ipaddress.ip_address(address.strip())
    except ValueError:
        return None
    if not browser.strip() or any(ip in net for net in CLOUDFLARE if net.version == ip.version):
        return None
    return hashlib.sha256(f"{ip}|{browser.strip()}".encode()).hexdigest()


async def remember(request: Request) -> None:
    """Call only after the session check. The connection address is Cloudflare's, so only its header counts."""
    key = pair_id(request.headers.get("cf-connecting-ip", ""), request.headers.get("user-agent", ""))
    if key is None or time.monotonic() - _written.get(key, -REFRESH_S) < REFRESH_S:
        return
    try:
        await _save(key, utc_naive_now())
    except (SQLAlchemyError, OSError) as error:
        log.warning("console browser is not saved: %s", type(error).__name__)
        return
    if len(_written) > 100:
        _written.clear()
    _written[key] = time.monotonic()


async def _save(key: str, now: datetime) -> None:
    async with get_session() as db:
        await db.execute(delete(Item).where(
            Item.kind == KIND, Item.body["at"].as_string() < (now - KEEP).isoformat()))
        insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
        body = {"at": now.isoformat()}
        await db.execute(insert(Item).values(kind=KIND, id=key, body=body).on_conflict_do_update(
            index_elements=["kind", "id"], set_={"body": body}))
        await db.commit()


async def last_seen(address: str, browser: str) -> datetime | None:
    if (key := pair_id(address, browser)) is None:
        return None
    async with get_session() as db:
        item = await db.get(Item, (KIND, key))
        return datetime.fromisoformat(item.body["at"]) if item else None
