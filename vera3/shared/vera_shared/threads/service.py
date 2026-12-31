"""Connect, refresh and revoke the owner's Threads account."""
from __future__ import annotations

import hashlib
import secrets
import time
from typing import Any

from vera_shared.hub.repo_upstreams import list_upstreams, save_upstream
from vera_shared.hub.spec import UpstreamSpec
from vera_shared.threads import repo
from vera_shared.threads.api import ThreadsAPI, ThreadsError, authorize_url, safe_result
from vera_shared.threads.publish import finish, publish


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


async def start(browser: str) -> str:
    app_version, app = await repo.snapshot(repo.APP)
    if not app:
        raise ThreadsError("Сначала сохраните секретный ключ Threads")
    generation, _ = await repo.snapshot(repo.GRANT)
    state = secrets.token_urlsafe(32)
    await repo.swap("threads_state:" + _hash(state)[:40], 0, {
        "browser": _hash(browser), "expires": time.time() + 600,
        "app_version": app_version, "generation": generation,
    })
    return authorize_url(state)


async def complete(state: str, browser: str, code: str, api: ThreadsAPI) -> None:
    name = "threads_state:" + _hash(state)[:40]
    version, intent = await repo.snapshot(name)
    if (not intent or intent["browser"] != _hash(browser)
            or intent["expires"] < time.time() or not await repo.swap(name, version, None)):
        raise ThreadsError("Вход устарел или уже использован; нажмите Подключить Threads")
    app_version, app = await repo.snapshot(repo.APP)
    if not app or app_version != intent["app_version"]:
        raise ThreadsError("Ключ изменён; начните вход заново")
    grant = await api.exchange(code, app["secret"])
    now = time.time()
    grant.update(issued_at=now, expires_at=now + grant.pop("expires_in"))
    if not await repo.swap(repo.GRANT, intent["generation"], grant, app_version=app_version):
        raise ThreadsError("Подключение было отменено; начните вход заново")
    await ensure_connector()


async def ensure_connector() -> None:
    # Keep the existing connector's switch and agent grants on reauthorization.
    if any((u.project, u.slug) == ("vera", "threads") for u in await list_upstreams()):
        return
    await save_upstream(UpstreamSpec(
        project="vera", slug="threads", title="Threads", transport="stdio",
        command=["python", "-m", "vera_hub.threads_mcp"], auth_kind="none", cache_ttl_s=0,
        summary="Личный профиль владельца: посты от его имени, ответы и статистика Threads",
    ))


async def refresh(api: ThreadsAPI) -> bool:
    version, grant = await repo.snapshot(repo.GRANT)
    now = time.time()
    if not grant or grant["expires_at"] - now > 7 * 86400:
        return False
    if grant["expires_at"] <= now:
        raise ThreadsError("Threads token expired; reconnect in the console")
    if now - grant["issued_at"] < 86400:
        return False
    renewed = await api.refresh(grant["access_token"], grant["user_id"])
    renewed.update(issued_at=now, expires_at=now + renewed.pop("expires_in"))
    return await repo.swap(repo.GRANT, version, renewed)


async def revoke(user_id: str) -> None:
    while True:
        version, grant = await repo.snapshot(repo.GRANT)
        if grant and grant["user_id"] != user_id:
            return
        if await repo.swap(repo.GRANT, version, None):
            return


async def call(operation: str, args: dict[str, Any], api: ThreadsAPI, *, locked: bool = False) -> dict[str, Any]:
    _, grant = await repo.snapshot(repo.GRANT)
    if not grant or grant["expires_at"] <= time.time():
        raise ThreadsError("Подключите Threads в Пульте")
    token = grant["access_token"]
    if operation == "publish":
        body = await publish(api, token, args, locked=locked)
    elif operation == "publish_container":
        body = await finish(api, token, str(args.get("container_id", "")))
    else:
        body = await api.call(operation, args, token)
    return safe_result(body, token)


async def probe(api: ThreadsAPI) -> dict[str, Any]:
    profile = await call("profile", {}, api)
    posts = await call("posts", {"limit": 3}, api)
    rows = posts.get("data", [])[:3]
    for row in rows:
        row["insights"] = await call("insights", {"post_id": row["id"]}, api)
    return {"profile": profile, "posts": rows}
