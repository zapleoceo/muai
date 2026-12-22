"""Контракт частного коннектора. Пинг не становится событием памяти."""
import pytest
from fastapi import HTTPException
from gateway.events import WhatsappStatus, whatsapp_status
from sqlalchemy import select
from vera_shared.db.models import EventRow
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.ingest.authorship import resolve_author
from vera_shared.timeutil import utc_naive_now


@pytest.mark.asyncio
async def test_whatsapp_ping_and_sender(sqlite_db):
    assert resolve_author("whatsapp", {"sender_id": "42", "author_role": "counterparty"}) == ("whatsapp", "user:42")
    assert resolve_author("whatsapp", {}) is None
    body = WhatsappStatus(state="connected", updated_at=utc_naive_now().isoformat() + "Z", reason="private")
    with pytest.raises(HTTPException) as err:
        await whatsapp_status(body, None)
    assert err.value.status_code == 401
    for n in (2, 1):
        body.pending = n
        await whatsapp_status(body, "test-internal-secret")
    async with sqlite_db() as s:
        row = (await s.scalars(select(ConsoleStudioItemRow))).one()
        assert row.body["pending"] == 1 and "reason" not in row.body
        assert await s.scalar(select(EventRow.id)) is None
