"""Предложения Финансиста о группе похожих операций: общий вопрос, его расширение и общий ответ владельца.

Перенесено из `suggestions` без изменений (пульт, этап 8). Строки те же (`financier_suggestions`), меняется только
то, что относится сразу к нескольким операциям группы.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import delete, select, update
from vera_shared.db.engine import get_session
from vera_shared.timeutil import utc_naive_now

from dashboard.console.financier import suggestions
from dashboard.console.financier.tables import refused_by_owner, suggestions_table
from dashboard.console.studio_team import state as st


async def group_open(similar: dict[str, Any], kinds: tuple[str, ...] = ("question", "explanation")) -> bool:
    """Есть ли открытая строка об этой группе, в которую войдёт новая операция (`widen_group`)."""
    t, ids = suggestions_table.c, set(similar["tx_ids"])
    async with st._use() as s:
        rows = (await s.execute(select(t.tx_id, t.payload).where(
            t.status == "open", t.kind.in_(kinds), t.tx_id.is_not(None)))).all()
    return any(_about(ids, tx_id, payload) for tx_id, payload in rows)


def _about(ids: set[int], tx_id: int, payload: dict[str, Any]) -> bool:
    return "similar" in payload and bool(ids.intersection([tx_id, *payload["similar"].get("tx_ids", ())]))


async def widen_group(similar: dict[str, Any], kinds: tuple[str, ...] = ("question", "explanation")) -> bool:
    """Новая операция группы входит в уже открытый вопрос или объяснение: решение владельца относится и к ней.

    Состав заменяется целиком, поэтому строки с операциями вне группы заранее отсеивает `pair_questions.join`.
    Получатель не назван: `kinds` только вопрос, объяснение остаётся своей операции. False: открытого нет.
    """
    widened = False
    t, ids = suggestions_table.c, set(similar["tx_ids"])
    async with st.atomic(), st._use() as s:  # строк несколько: общий замок вместо порядка их блокировки
        open_rows = (await s.execute(select(t.id, t.tx_id, t.payload).where(
            t.status == "open", t.kind.in_(kinds), t.tx_id.is_not(None)))).all()
        for ident, tx_id, payload in open_rows:
            if _about(ids, tx_id, payload):
                widened = True
                await s.execute(update(suggestions_table).where(t.id == ident, t.status == "open").values(
                    payload={**payload, "similar": json.loads(json.dumps(similar, default=str))}))
    return widened


@dataclass(frozen=True)
class GroupAnswer:
    """Последний ответ владельца в группе похожих операций."""

    tx_id: int
    explanation: str
    tx_ids: list[int]  # все операции группы
    rest: dict[str, Any] | None  # сводка ещё не объяснённых
    rejected_at: datetime | None = None  # владелец отказался распространять этот ответ на группу
    shared: bool = True  # покупка у названного магазина; перевод или номер карты вместо имени — нет, ответ остаётся своей операции

    @property
    def spreads(self) -> bool:
        return self.shared and self.rejected_at is None


def answer_key(group: str, explanation: str) -> str:
    return f"{group}:{suggestions.fingerprint(explanation)}"


async def rejections(keys: list[str]) -> dict[str, datetime]:
    """Какие из общих предложений владелец отклонил и когда."""
    if not keys:
        return {}
    t = suggestions_table.c
    async with get_session() as s:
        return dict((await s.execute(select(t.key, t.decided_at).where(
            t.kind == "explanation", refused_by_owner(), t.key.in_(keys)))).all())


async def share_answer(group: str, answer: GroupAnswer) -> bool:
    """Одно общее предложение: ответ владельца по одной операции — основание для остальных той же группы.

    Открытые вопросы и объяснения, заданные обо всей группе до ответа, и предложения с другим текстом снимаются.
    После отказа владельца предложения нет, а новый вопрос о группе остаётся. Решённые предложения не меняются.
    True: что-то снято.
    """
    t, key = suggestions_table.c, answer_key(group, answer.explanation)
    similar = answer.rest if answer.spreads else None
    async with st.atomic(), st._use() as s:  # как в `widen_group`
        opened = (await s.execute(select(t.id, t.kind, t.key, t.tx_id, t.payload).where(
            t.status == "open", t.kind.in_(("question", "explanation"))))).all()
        members = set(answer.tx_ids) if answer.spreads else set()
        stale = [r.id for r in opened if ((r.key.startswith(f"{group}:") or r.payload.get("answered_tx_id") in answer.tx_ids)
                                          and (r.key != key or not similar))
                 or (r.tx_id in members and "similar" in r.payload)]
        # Получатель не назван: предложение модели снимается только у самой операции с ответом, группу это не меняет.
        known = set() if answer.shared else set(answer.tx_ids).difference((answer.rest or {}).get("tx_ids", ()))
        own = [r.id for r in opened if r.kind == "explanation" and r.tx_id in known and r.key == str(r.tx_id)]
        if stale or own:
            await s.execute(delete(suggestions_table).where(t.id.in_([*stale, *own]), t.status == "open"))
        if similar:
            payload = json.loads(json.dumps({"explanation": answer.explanation, "source": "owner_answer",
                                             "answered_tx_id": answer.tx_id, "similar": similar}, default=str))
            stmt = suggestions._insert(s).values(kind="explanation", key=key, payload=payload, status="open",
                                                 created_at=utc_naive_now())
            await s.execute(stmt.on_conflict_do_update(
                index_elements=["kind", "key"], set_={"payload": stmt.excluded.payload}, where=t.status == "open"))
    return bool(stale)
