"""Репозиторий апстримов хаба. Секрет попадает сюда открытым только на запись."""
from __future__ import annotations

from sqlalchemy import select

from vera_shared.db.engine import get_session
from vera_shared.db.models_hub import HubUpstreamRow
from vera_shared.hub.google_connectors import google_access
from vera_shared.hub.names import HubNameError
from vera_shared.hub.repo_oauth import discard_pending_login
from vera_shared.hub.secrets import seal
from vera_shared.hub.spec import UpstreamSpec, takes_key
from vera_shared.hub.upstream_oauth import is_meta_ads_target
from vera_shared.timeutil import utc_naive_now


async def list_upstreams() -> list[HubUpstreamRow]:
    async with get_session() as session:
        rows = await session.execute(
            select(HubUpstreamRow).order_by(HubUpstreamRow.project, HubUpstreamRow.slug))
        return list(rows.scalars())


async def save_upstream(spec: UpstreamSpec, upstream_id: int | None = None,
                        secret: str | None = None) -> int:
    """Создать или обновить. `secret=None` — оставить прежний; пустая строка — тоже.
    Введённый ключ сохраняется всегда, стирает его только `forget_secret`.

    Вход OAuth выдан одному адресу: смена адреса или вида входа его стирает."""
    spec.validate()
    if secret and not takes_key(spec.auth_kind):
        raise HubNameError(f"{spec.auth_kind}: this sign-in type takes no key")
    async with get_session() as session:
        row = await session.get(HubUpstreamRow, upstream_id) if upstream_id else None
        if upstream_id and row is None:
            raise LookupError(f"upstream {upstream_id} not found")
        if row is None:
            row = HubUpstreamRow(project=spec.project, slug=spec.slug)
            session.add(row)
        before = (row.auth_kind, row.url)
        google_before = google_access(row.project, row.slug)
        for key in ("project", "slug", "title", "transport", "url", "command", "auth_kind",
                    "auth_header", "enabled", "hint", "timeout_s", "max_concurrency",
                    "category_id", "summary", "direct_for", "cache_ttl_s"):
            setattr(row, key, getattr(spec, key))
        if spec.torrent_sources is not None:
            row.torrent_sources = list(spec.torrent_sources)
        moved = before != (spec.auth_kind, spec.url) and "oauth" in (before[0], spec.auth_kind)
        changed_google = google_before is not google_access(spec.project, spec.slug)
        if secret:
            row.secret_enc = seal(secret)
        elif spec.auth_kind == "none" or moved or changed_google:
            row.secret_enc = None
        row.updated_at = utc_naive_now()
        await session.flush()
        new_id = row.id
        await session.commit()
        return new_id


async def forget_secret(upstream_id: int) -> None:
    """Стереть ключ или вход; остальные настройки остаются."""
    async with get_session() as session:
        row = await session.get(HubUpstreamRow, upstream_id, with_for_update=True)
        if row is None:
            raise LookupError(f"upstream {upstream_id} not found")
        if row.auth_kind == "oauth" and (
            google_access(row.project, row.slug) is not None or is_meta_ads_target(row.url)
        ):
            await discard_pending_login(session, row.id)
        row.secret_enc, row.updated_at = None, utc_naive_now()


async def set_upstream_enabled(project: str, slug: str, enabled: bool) -> None:
    """Change only the owner's switch. A newly enabled connector needs a fresh health check."""
    async with get_session() as session:
        row = await session.scalar(select(HubUpstreamRow).where(
            HubUpstreamRow.project == project, HubUpstreamRow.slug == slug,
        ).with_for_update())
        if row is None:
            raise LookupError(f"upstream {project}/{slug} not found")
        if row.enabled != enabled:
            row.enabled = enabled
            row.health, row.health_error, row.health_at = "unknown", "", None
            row.updated_at = utc_naive_now()


async def set_health(upstream_id: int, health: str, error: str = "",
                     tool_count: int | None = None, latency_ms: int | None = None) -> None:
    async with get_session() as session:
        row = await session.get(HubUpstreamRow, upstream_id)
        if row is None:
            return
        now = utc_naive_now()
        row.health, row.health_error, row.health_at = health, error[:200], now
        if health == "ok":
            row.last_ok_at = now
        if latency_ms is not None:
            row.latency_ms = latency_ms
        if tool_count is not None:
            row.tool_count = tool_count
        await session.commit()

