"""Один набор проверок на все шесть входов записи в `events`.

Все шесть пишут через `vera_shared.ingest.writer`; здесь закреплено, что вход
не обходит его: NUL в каждом поле, которое вход несёт, не доходит до базы, а
повтор события не заводит вторую строку. Набор гоняется дважды — на SQLite
(`unit/test_event_writer.py`) и на Postgres
(`integration/test_event_writer_pg.py`): NUL отвергает именно Postgres.

Каждая проверка берёт глобальный engine, который поднял вызывающий тест.
"""
from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

from sqlalchemy import func, select
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.db.models_voice import VoiceCommandRow

NUL = "\x00"
AT = datetime(2026, 12, 26, 10, 0)
#: Поля строки, где текст мог бы пронести NUL.
_FIELDS = ("source", "source_event_id", "account", "category", "content_text",
           "transcript_text", "content_extra", "entity_hints", "metadata_",
           "triage_metadata")


def has_nul(value: Any) -> bool:
    if isinstance(value, str):
        return NUL in value
    if isinstance(value, dict):
        return any(has_nul(k) or has_nul(v) for k, v in value.items())
    if isinstance(value, list | tuple):
        return any(has_nul(item) for item in value)
    return False


async def rows_of(source: str) -> list[EventRow]:
    async with get_session() as s:
        return list((await s.execute(
            select(EventRow).where(EventRow.source == source).order_by(EventRow.id)
        )).scalars())


async def only_clean_row(source: str) -> EventRow:
    """Ровно одна строка источника, и ни в одном поле нет NUL."""
    rows = await rows_of(source)
    assert len(rows) == 1, f"{source}: строк {len(rows)}, повтор завёл дубль"
    row = rows[0]
    dirty = [name for name in _FIELDS if has_nul(getattr(row, name))]
    assert not dirty, f"{source}: NUL дошёл до {dirty}"
    return row


async def gateway_event() -> None:
    """POST /event/{source}: сервис шлюза → events_repo → write_event_once."""
    from gateway.events_service import ingest_raw_event
    from vera_shared.events.schema import RawEvent

    event = RawEvent(
        source="webhook", source_event_id="ev-1", occurred_at=AT,
        content_text=f"при{NUL}вет", account=f"acc{NUL}ount", category=f"chat{NUL}",
        content_extra={f"x{NUL}": f"extra{NUL}"},
        entity_hints=[{"type": "person", "identifier": f"id{NUL}", "name": f"Имя{NUL}"}],
        metadata={f"k{NUL}": f"v{NUL}", "nested": [f"a{NUL}"]})
    first = await ingest_raw_event(event)
    again = await ingest_raw_event(event)
    assert first["ok"] and first["deduped"] is False and first["event_id"]
    assert again == {"ok": True, "event_id": first["event_id"], "deduped": True}
    row = await only_clean_row("webhook")
    assert (row.content_text, row.account, row.category) == ("привет", "account", "chat")
    assert row.metadata_ == {"k": "v", "nested": ["a"]}
    assert row.triage_status == "pending"


def _voice_body():
    from gateway.voice import Utterance, VoiceSession

    return VoiceSession(
        started_at=AT, ended_at=AT.replace(minute=5), app=f"zoom{NUL}.exe",
        window_title=f"Созвон{NUL}", device_hint=f"наушники{NUL}",
        meeting_id=f"m{NUL}1",
        utterances=[Utterance(at=0.0, stream="mic", text=f"при{NUL}вет", speaker=f"Я{NUL}"),
                    Utterance(at=1.0, stream="system", text=f"да{NUL}", speaker=f"Ли{NUL}")])


async def voice_session() -> None:
    """POST /v1/voice/session: маршрут → write_event; повтор — и в самом писателе,
    и на предпроверке маршрута."""
    import gateway.voice as voice
    from gateway.voice_intake import voice_source_id

    body = _voice_body()
    distilled = {"summary": f"Итог{NUL}", "counterparts": [f"Ли{NUL}"],
                 "topics": [f"тема{NUL}"]}
    report = {"transcript_chars": 7, "windows": 1, "truncated": False, "distilled": True}
    src_id = voice_source_id(body.started_at, body.app, body.window_title)
    with patch.object(voice, "distill", AsyncMock(return_value=(distilled, report))), \
         patch.object(voice, "name_reference", AsyncMock(return_value=[])), \
         patch.object(voice, "check_internal_secret", lambda _secret: None):
        first = await voice._process(body, src_id)
        again = await voice._process(body, src_id)
        routed = await voice.ingest_voice_session(body, x_internal_secret="ok")
    assert first.ok and first.event_id and not first.deduped
    assert again.deduped and again.event_id is None
    assert routed.deduped
    row = await only_clean_row("voice")
    assert row.content_text.startswith("Итог")
    assert row.transcript_text == "привет\nда"


def _claude_row(turns: int) -> SimpleNamespace:
    return SimpleNamespace(session_id="s-1", project_dir=f"D--proj{NUL}", cwd=f"D:/p{NUL}",
                           git_branch=f"master{NUL}", started_at=AT, ended_at=AT,
                           turn_count=turns)


async def claude_session() -> None:
    """Выжимка сессии Claude: claude_session_repo → write_event(update=…, where=…)."""
    from gateway.claude_session_service import store_summary

    distilled = {"summary": f"Сделали{NUL}", "topics": [f"тема{NUL}"]}
    report = {"windows": 1, "distilled": True}
    first = await store_summary(_claude_row(2), distilled, report)
    same = await store_summary(_claude_row(2), distilled, report)
    more = await store_summary(_claude_row(3), {**distilled, "summary": "Дописали"}, report)
    assert first and same is None and more == first
    row = await only_clean_row("claude_chat")
    assert row.content_text.startswith("Дописали") and row.metadata_["turns"] == 3


async def ingest_batch() -> None:
    """Ингесторы: insert_events — пачка; начальный статус media_pending сохраняется."""
    from vera_shared.ingest import insert_events

    spec = {"source": "telegram", "source_event_id": f"chat:1{NUL}", "occurred_at": AT,
            "account": f"userbot{NUL}", "category": "chat",
            "content_text": f"[photo]{NUL}", "content_extra": {"a": f"b{NUL}"},
            "entity_hints": [{"identifier": f"u{NUL}"}],
            "metadata_": {f"media{NUL}": "photo"}, "triage_status": "media_pending"}
    first = await insert_events([spec])
    again = await insert_events([spec])
    assert len(first) == 1 and again == []
    row = await only_clean_row("telegram")
    assert row.source_event_id == "chat:1" and row.account == "userbot"
    assert row.triage_status == "media_pending"


async def memory_fact() -> None:
    """Память: remember_fact → store.insert_fact_row → add_event в транзакции."""
    from vera_shared.memory.agent_memory import AGENT_MEMORY_SOURCE
    from vera_shared.memory.remember import remember_fact

    text = f"Ли платит{NUL} до пятницы"
    first = await remember_fact(text, context=f"из письма{NUL}", tags=[f"деньги{NUL}"],
                                trusted=False)
    again = await remember_fact(text, context=f"из письма{NUL}", tags=[f"деньги{NUL}"],
                                trusted=False)
    assert first.hidden and not first.deduped
    assert again.deduped and again.event_id == first.event_id
    row = await only_clean_row(AGENT_MEMORY_SOURCE)
    assert row.content_text == "Ли платит до пятницы"
    assert row.triage_status == "hidden"


async def voice_command() -> None:
    """Голосовое поручение: create_command → add_event + строка очереди одной транзакцией."""
    from vera_shared.voice_commands import SOURCE, create_command

    kwargs = {"app": f"chrome{NUL}", "window_title": f"Meet{NUL}",
              "source": {"session_id": f"s{NUL}"},
              "fragment": [{"start": 0.0, "end": 1.0, "text": f"Вера{NUL}"}]}
    first = await create_command("vc-nul", f"купи{NUL} хлеб", AT, **kwargs)
    again = await create_command("vc-nul", f"купи{NUL} хлеб", AT, **kwargs)
    assert first[1] is False and first[0]
    assert again == (first[0], True)
    row = await only_clean_row(SOURCE)
    assert row.content_text.endswith("купи хлеб")
    async with get_session() as s:
        queued = (await s.execute(select(VoiceCommandRow))).scalars().all()
        assert len(queued) == 1
        assert queued[0].instruction == "купи хлеб" and not has_nul(queued[0].source)
        assert (await s.execute(select(func.count()).select_from(EventRow))).scalar_one() == 1


#: Шесть входов. Имя — для id параметризации.
CASES = {
    "gateway-event": gateway_event,
    "voice-session": voice_session,
    "claude-session": claude_session,
    "ingest-batch": ingest_batch,
    "memory-fact": memory_fact,
    "voice-command": voice_command,
}
