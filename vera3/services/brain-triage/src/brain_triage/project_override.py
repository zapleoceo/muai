"""Детерминированный оверрайд `events.project` по папкам/аккаунтам —
источник истины `project_membership` (см. docs/domain-model.md). Побеждает
LLM-догадку для известных чатов/ящиков и ручных заметок. Вызывается из
process_pending() после каждого triage-батча, в своей отдельной сессии/
транзакции — не должен делить транзакцию с записью triage-статуса или
эмбеддингов."""
from __future__ import annotations

from sqlalchemy import select, text
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.projects.source_identity import (
    is_sepay_sender,
    veranda_mail_pattern,
    veranda_mail_sql,
)

from brain_triage.config import CHAT_CANON


async def apply_project_override(batch_ids: list[int]) -> None:
    if not batch_ids:
        return
    async with get_session() as s:
        telegram = await s.execute(select(EventRow.id, EventRow.metadata_).where(
            EventRow.id.in_(batch_ids),
            EventRow.source == "telegram",
        ))
        sepay_ids = [event_id for event_id, meta in telegram if is_sepay_sender("telegram", meta)]
        await s.execute(text(f"""
            UPDATE events e SET project = pm.project
            FROM project_membership pm
            WHERE e.id = ANY(:ids) AND pm.kind='chat' AND e.source='telegram'
              AND e.metadata->>'chat_id' IS NOT NULL
              AND {CHAT_CANON} = pm.key::bigint
              AND e.project IS DISTINCT FROM pm.project
        """), {"ids": batch_ids})
        # Аккаунт — ключ на любой источник, не только на почту. Значения по
        # источникам не пересекаются (рабочий ящик `…@itstep.org` у gmail,
        # `<пространство>/<пользователь>` у slack, `userbot` у telegram), поэтому
        # шаблон membership бьёт ровно туда, куда заведён.
        #
        # Slack сюда попал по прямому правилу владельца: вся переписка в
        # рабочем пространстве — itstep. Догадка модели там systematically
        # врала на коротких репликах: «)))» и «згоден» уезжали в family и
        # personal, 174 события из 815.
        await s.execute(text("""
            UPDATE events e SET project = pm.project
            FROM project_membership pm
            WHERE e.id = ANY(:ids) AND pm.kind='account'
              AND e.account ILIKE pm.key
              AND e.project IS DISTINCT FROM pm.project
        """), {"ids": batch_ids})
        # Для Telegram сбрасываем неподтверждённую догадку вне membership.
        # SePay классифицируется отдельно по подтверждённому отправителю.
        await s.execute(text(f"""
            UPDATE events e SET project = 'other'
            WHERE e.id = ANY(:ids) AND e.source='telegram'
              AND e.project IN ('itstep','veranda')
              AND e.id <> ALL(:sepay_ids)
              AND (e.metadata->>'chat_id') IS NOT NULL
              AND {CHAT_CANON} NOT IN (
                  SELECT key::bigint FROM project_membership WHERE kind='chat')
        """), {"ids": batch_ids, "sepay_ids": sepay_ids})
        # Ручные заметки (source='manual', напр. саммари созвонов, дневные
        # апдейты) несут явный metadata.project_hint от автора — сильнее
        # LLM-догадки по тексту. 'stepan' маппится в 'itstep': Stepan —
        # продукт IT STEP Jakarta, не отдельный проект.
        await s.execute(text("""
            UPDATE events e SET project = 'itstep'
            WHERE e.id = ANY(:ids) AND e.source='manual'
              AND e.metadata->>'project_hint' IN ('itstep', 'stepan')
              AND e.project IS DISTINCT FROM 'itstep'
        """), {"ids": batch_ids})
        # A recipient alias may be delivered to a different, personal mailbox.
        await s.execute(text(f"""
            UPDATE events e SET project = 'veranda'
            WHERE e.id = ANY(:ids) AND e.project IS DISTINCT FROM 'veranda'
              AND {veranda_mail_sql("e")}
              AND NOT EXISTS (
                  SELECT 1 FROM project_membership pm
                  WHERE pm.project='itstep' AND pm.kind='account' AND e.account ILIKE pm.key
              )
        """), {"ids": batch_ids, "veranda_mail_pattern": veranda_mail_pattern()})
        if sepay_ids:
            await s.execute(text(f"""
                WITH expected AS (
                    SELECT e.id, CASE WHEN EXISTS (
                        SELECT 1 FROM project_membership pm
                        WHERE pm.project='itstep' AND CASE pm.kind
                            WHEN 'chat' THEN {CHAT_CANON} = pm.key::bigint
                            WHEN 'account' THEN e.account ILIKE pm.key
                            ELSE false
                        END
                    ) THEN 'itstep' ELSE 'veranda' END AS project
                    FROM events e WHERE e.id = ANY(:ids)
                )
                UPDATE events e SET project = expected.project
                FROM expected
                WHERE e.id = expected.id AND e.project IS DISTINCT FROM expected.project
            """), {"ids": sepay_ids})
