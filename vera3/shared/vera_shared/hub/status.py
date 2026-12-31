"""Состояние хаба для пульта: единственный источник числа «коннекторы N из M» (T1 §18.2 п.5)."""
from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable
from datetime import datetime
from typing import Any

from vera_shared.db.models_hub import HubCategoryRow, HubUpstreamRow
from vera_shared.hub.names import PROJECTS
from vera_shared.hub.repo_categories import list_categories
from vera_shared.hub.repo_upstreams import list_upstreams
from vera_shared.hub.spec import needs_secret
from vera_shared.hub.upstream_oauth import is_meta_ads_target

OTHER = {"id": "other", "title": "Без категории"}
NOT_CHECKED = "ещё не проверялся"
LOGIN, LOGIN_AGAIN = "нужно войти", "нужно войти заново"
# В health_error бывают текст ошибки апстрима (rpc) и подробности транспорта. Наружу —
# только вид ошибки и код HTTP: ни адресов (у auth_kind=url секрет и есть адрес), ни ответов.
_KIND_TEXT = {"timeout": "не ответил вовремя", "busy": "занят", "down": "недоступен",
              "protocol": "ответ не по протоколу MCP", "rpc": "вернул ошибку"}
_HTTP_CODE = re.compile(r"(?:HTTP |\()([1-5][0-9]{2})\b")


def public_error(health_error: str) -> str:
    kind, _, detail = (health_error or "").partition(":")
    text = _KIND_TEXT.get(kind.strip(), "недоступен")
    if "credentials" in detail:
        text = "отказал в доступе: проверьте ключ"
    if detail.strip().startswith("upstream needs scopes"):
        scopes = detail.partition(": ")[2]
        text = "ключ верный, не хватает прав" + (f": {scopes}" if scopes else "")
    code = _HTTP_CODE.search(detail) if kind.strip() == "down" else None
    return f"{text} (HTTP {code.group(1)})" if code else text


def connector_state(row: HubUpstreamRow) -> tuple[str, str]:
    """Операционное состояние, которое также использует каталог инструментов хаба."""
    if not row.enabled:
        return "off", ""
    if needs_secret(row.auth_kind) and not row.secret_enc:
        if row.auth_kind == "oauth":
            return "no_secret", LOGIN_AGAIN if row.last_ok_at else LOGIN
        return "no_secret", ""
    if (row.auth_kind == "oauth" and is_meta_ads_target(row.url)
            and row.health_error == "down: sign-in required"):
        return "no_secret", LOGIN_AGAIN
    if (row.transport == "stdio" and not row.command) or (
            row.transport == "http" and not row.url and row.auth_kind != "url"):
        return "off", "нет адреса или команды"
    if row.health == "ok":
        return "ok", ""
    if row.health == "unknown" or row.health_at is None:
        return "down", NOT_CHECKED
    error = public_error(row.health_error or row.health)
    if row.auth_kind == "oauth":
        error = error.replace("проверьте ключ", "войдите заново").replace("ключ верный", "вход выполнен")
    return "down", error


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() + "Z" if value else None


def connector_view(row: HubUpstreamRow) -> dict[str, Any]:
    state, error = connector_state(row)
    if state in {"ok", "down"} and (row.health_at is None or row.health in {
        "unknown", "disabled", "needs_config", "needs_secret", "needs_login",
    }):
        state, error = "pending", NOT_CHECKED
    return {"id": f"{row.project}/{row.slug}", "title": row.title or row.slug,
            "project": PROJECTS.get(row.project, row.project), "summary": row.summary,
            "direct_for": list(row.direct_for or []), "enabled": row.enabled, "state": state,
            "login": row.auth_kind == "oauth",
            "last_ok_at": _iso(row.last_ok_at), "checked_at": _iso(row.health_at),
            "latency_ms": row.latency_ms, "tools": row.tool_count, "error": error}


def build_status(categories: list[HubCategoryRow], rows: list[HubUpstreamRow]) -> dict[str, Any]:
    """Коннектор без категории или с удалённой попадает в «other»: в настоящую, если она есть."""
    out = [{"id": c.id, "title": c.title, "connectors": []} for c in categories]
    by_id = {group["id"]: group for group in out}
    fallback = by_id.get(OTHER["id"])
    if fallback is None:
        fallback = {**OTHER, "connectors": []}
    for row in rows:
        by_id.get(row.category_id or "", fallback)["connectors"].append(connector_view(row))
    if fallback["connectors"] and OTHER["id"] not in by_id:
        out.append(fallback)
    counts = Counter(v["state"] for g in out for v in g["connectors"])
    return {"total": len(rows), "connected": counts["ok"] + counts["down"] + counts["pending"],
            "ok": counts["ok"], "down": counts["down"], "pending": counts["pending"],
            "not_connected": counts["off"] + counts["no_secret"], "categories": out}


async def hub_status(*, visible: Callable[[str, str], bool] | None = None) -> dict[str, Any]:
    rows = await list_upstreams()
    if visible is not None:
        rows = [row for row in rows if visible(row.project, row.slug)]
    return build_status(await list_categories(), rows)
