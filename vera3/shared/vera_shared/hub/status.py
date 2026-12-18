"""Состояние хаба для пульта: единственный источник числа «коннекторы N из M» (T1 §18.2 п.5)."""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from vera_shared.db.models_hub import HubCategoryRow, HubUpstreamRow
from vera_shared.hub.names import PROJECTS
from vera_shared.hub.repo_categories import list_categories
from vera_shared.hub.repo_upstreams import list_upstreams
from vera_shared.hub.spec import needs_secret

OTHER = {"id": "other", "title": "Без категории"}
NOT_CHECKED = "ещё не проверялся"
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
    code = _HTTP_CODE.search(detail) if kind.strip() == "down" else None
    return f"{text} (HTTP {code.group(1)})" if code else text


def connector_state(row: HubUpstreamRow) -> tuple[str, str]:
    """(state, error): ok | down | off | no_secret — как в контракте /hub/status."""
    if not row.enabled:
        return "off", ""
    if needs_secret(row.auth_kind) and not row.secret_enc:
        return "no_secret", ""
    if (row.transport == "stdio" and not row.command) or (
            row.transport == "http" and not row.url and row.auth_kind != "url"):
        return "off", "нет адреса или команды"
    if row.health == "ok":
        return "ok", ""
    if row.health == "unknown" or row.health_at is None:
        return "down", NOT_CHECKED
    return "down", public_error(row.health_error or row.health)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() + "Z" if value else None


def connector_view(row: HubUpstreamRow) -> dict[str, Any]:
    state, error = connector_state(row)
    return {"id": f"{row.project}/{row.slug}", "title": row.title or row.slug,
            "project": PROJECTS.get(row.project, row.project), "summary": row.summary,
            "direct_for": list(row.direct_for or []), "state": state,
            "last_ok_at": _iso(row.last_ok_at), "checked_at": _iso(row.health_at),
            "latency_ms": row.latency_ms, "tools": row.tool_count, "error": error}


def build_status(categories: list[HubCategoryRow], rows: list[HubUpstreamRow]) -> dict[str, Any]:
    known = {c.id for c in categories}
    groups: dict[str, list[dict[str, Any]]] = {c.id: [] for c in categories}
    groups[OTHER["id"]] = []
    for row in rows:
        key = row.category_id if row.category_id in known else OTHER["id"]
        groups[key].append(connector_view(row))
    out = [{"id": c.id, "title": c.title, "connectors": groups[c.id]} for c in categories]
    if groups[OTHER["id"]]:
        out.append({**OTHER, "connectors": groups[OTHER["id"]]})
    views = [v for g in out for v in g["connectors"]]
    return {"total": len(views), "ok": sum(v["state"] == "ok" for v in views),
            "categories": out}


async def hub_status() -> dict[str, Any]:
    return build_status(await list_categories(), await list_upstreams())
