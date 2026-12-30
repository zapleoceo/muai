"""Register the built-in connector without changing any existing row or grants."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.dialects import postgresql, sqlite

from vera_shared.db.engine import get_session
from vera_shared.db.models_hub import HubUpstreamRow as Upstream
from vera_shared.hub.spec import UpstreamSpec
from vera_shared.instagram import COMMAND


async def ensure_connector() -> str:
    spec = UpstreamSpec(
        project="vera", slug="instagram", title="Instagram", transport="stdio",
        command=list(COMMAND), auth_kind="none", timeout_s=120, max_concurrency=1,
        cache_ttl_s=0, summary="Посты, комментарии и сообщения Instagram редактора BEER AI",
    ).validate()
    async with get_session() as db:
        dialect = postgresql if db.get_bind().dialect.name == "postgresql" else sqlite
        stmt = dialect.insert(Upstream).values(**vars(spec)).on_conflict_do_nothing(
            index_elements=["project", "slug"]
        )
        await db.execute(stmt)
        row = (await db.execute(select(
            Upstream.command, Upstream.transport, Upstream.auth_kind, Upstream.enabled,
            Upstream.auth_header, Upstream.url, Upstream.secret_enc.is_not(None).label("has_secret"),
        ).where(Upstream.project == spec.project, Upstream.slug == spec.slug))).one()
        if (row.command != spec.command or row.transport != spec.transport
                or row.auth_kind != spec.auth_kind or row.auth_header or row.url or row.has_secret):
            return "Вход выполнен. В Хабе уже есть другое подключение vera/instagram. Проверьте его настройки."
        if not row.enabled:
            return "Вход выполнен. Коннектор Instagram в Хабе выключен."
        return ""
