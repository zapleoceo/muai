"""Разбор событий политикой и два шага прохода по очереди медиа: уборка и пересмотр.

`_verdicts` — окончательный судья и для доливки (`media_requeue_top_up`).
"""
from __future__ import annotations

from vera_shared import media_requeue_rows
from vera_shared.chat_activity import own_message_count
from vera_shared.media_policy import SKIP_NO_PARTICIPATION, media_skip_reason
from vera_shared.telegram_peer import peer_sql


async def _verdicts(rows: list[dict], min_own: int) -> dict[int, str | None]:
    """id события → причина пропуска (None = распознаём). Кэш на чат внутри."""
    out: dict[int, str | None] = {}
    for row in rows:
        own = await own_message_count(row["chat_id"])
        out[row["id"]] = media_skip_reason(
            row["media_kind"], row["chat_kind"],
            own_messages=own, min_own_messages=min_own)
    return out


async def sweep(min_own: int, dry_run: bool) -> dict[str, int]:
    """Шаг 1: выкинуть из очереди то, что политика не пропускает."""
    rows = await media_requeue_rows._rows(f"""
        SELECT id,
               {peer_sql()} AS chat_id,
               metadata->>'chat_kind'  AS chat_kind,
               metadata->>'media_kind' AS media_kind
        FROM events WHERE source = 'telegram' AND triage_status = 'media_pending'
    """)
    verdicts = await _verdicts(rows, min_own)
    drop = {eid: reason for eid, reason in verdicts.items() if reason is not None}
    counts: dict[str, int] = {}
    for reason in drop.values():
        counts[reason] = counts.get(reason, 0) + 1
    if drop and not dry_run:
        for reason in counts:
            counts[reason] = await media_requeue_rows._retag(
                         [eid for eid, r in drop.items() if r == reason],
                         status="pending",
                         set_meta={"media_skip_reason": reason,
                                   "needs_recognition": False})
    return counts


async def revisit(min_own: int, dry_run: bool) -> int:
    """Шаг 2: вернуть пропущенное по «нет участия», если участие появилось."""
    rows = await media_requeue_rows._rows(f"""
        SELECT id,
               {peer_sql()} AS chat_id,
               metadata->>'chat_kind'  AS chat_kind,
               metadata->>'media_kind' AS media_kind
        FROM events
        WHERE source = 'telegram' AND triage_status = 'done'
          AND metadata->>'media_skip_reason' = :reason
    """, reason=SKIP_NO_PARTICIPATION)
    verdicts = await _verdicts(rows, min_own)
    back = [eid for eid, reason in verdicts.items() if reason is None]
    if back and not dry_run:
        return await media_requeue_rows._retag(back, status="media_pending",
                     drop_keys=("media_skip_reason",),
                     set_meta={"needs_recognition": True})
    return len(back)
