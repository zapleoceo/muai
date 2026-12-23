"""Финансовые входящие (reaction=to_finance): только чтение."""
from __future__ import annotations

from typing import Any

from sqlalchemy import bindparam, text
from vera_shared.db.engine import get_session
from vera_shared.inbox.finance_source import POSTINGS
from vera_shared.projects.source_identity import veranda_mail_pattern

from dashboard.console.financier import event_queue, flag, media_wait
from dashboard.console.financier.deps import has_table, personal_event_sql, rows
from dashboard.console.financier.suggestions import MAX_ATTEMPTS

# --- Входящие: финансовые входящие от диспетчера (reaction=to_finance), только чтение ----------
# inbox_items — копия KV (триггер 091); закрывает входящее путь диспетчера через KV, а не Финансист.
_UNSETTLED = (
    "tx_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM financier_seen seen"
    " WHERE seen.subject = 'inbox:' || CAST(i.id AS TEXT)"
    " AND (seen.outcome = 'done' OR seen.attempts >= :max_attempts))"
)


def _event_ref(sqlite: bool) -> str:
    # Guard the cast itself: a source reference may also contain opaque text or overflow BIGINT.
    return ("CAST(i.source_ref AS BIGINT)" if sqlite else
            "CASE WHEN i.source_ref ~ '^[0-9]{1,19}$' AND (length(i.source_ref) < 19"
            " OR i.source_ref <= '9223372036854775807') THEN CAST(i.source_ref AS BIGINT) END")


def _personal(session: Any) -> str:
    operator = "REGEXP" if session.get_bind().dialect.name == "sqlite" else "~"
    ref = _event_ref(operator == "REGEXP")
    return (
        f" AND (i.source = 'gmail' AND lower(coalesce(i.account, '')) {operator} :veranda_mail_pattern) IS NOT TRUE"
        " AND NOT EXISTS (SELECT 1 FROM events e WHERE i.source_kind = 'event'"
        f" AND e.id = {ref} AND NOT ({personal_event_sql(session)}))"
    )


async def finance_inbox(after_id: int = 0, limit: int = 20, *, refs: set[str] | None = None) -> list[dict[str, Any]]:
    """Брать новые входящие и финансовые квитанции без завершённого разбора."""
    cursor_predicate = "id > :after"
    if await has_table("financier_seen"):
        cursor_predicate += f" OR ({_UNSETTLED})"
    visible = ""
    binds = []
    values = {}
    if refs is not None:
        if not refs or not await has_table("fin_transactions"):
            return []
        visible = (" AND i.source_kind = 'transaction' AND EXISTS (SELECT 1 FROM fin_transactions t"
                   " JOIN fin_accounts a ON a.id = t.account_id WHERE t.id=i.tx_id"
                   " AND t.op_type IN :kinds AND a.provider_ref IN :refs)")
        binds = [bindparam("refs", expanding=True), bindparam("kinds", expanding=True)]
        values = {"refs": list(refs), "kinds": list(POSTINGS)}
    async with get_session() as s:
        return rows(await s.execute(text(
            "SELECT id, tx_id, summary, status FROM inbox_items i WHERE reaction = 'to_finance'"
            f"{visible}{_personal(s)} AND status <> 'closed' AND ({cursor_predicate}) ORDER BY id LIMIT :limit").bindparams(*binds),
            {**values, "after": after_id, "limit": limit, "max_attempts": MAX_ATTEMPTS,
             "veranda_mail_pattern": veranda_mail_pattern()}))


async def inbox_count() -> int:
    pending = _UNSETTLED if await has_table("financier_seen") else "tx_id IS NOT NULL"
    events = flag.enabled() and await has_table("console_studio_items")
    params = {"max_attempts": MAX_ATTEMPTS, "veranda_mail_pattern": veranda_mail_pattern()}
    async with get_session() as s:
        if events:
            ref = _event_ref(s.get_bind().dialect.name == "sqlite")
            # Lookup by the events PK. Preserve exact textual identity ("081" is not "81").
            pending = (f"((i.source_kind <> 'event' AND ({pending})) OR (i.source_kind = 'event'"
                       " AND i.task_id IS NULL AND i.status='decided' AND EXISTS"
                       f" (SELECT 1 FROM events e WHERE e.id = {ref} AND CAST(e.id AS TEXT)=i.source_ref"
                       " AND e.triage_status IS DISTINCT FROM 'hidden') AND NOT EXISTS"
                       " (SELECT 1 FROM console_studio_items d WHERE d.kind='finance_event_result'"
                       " AND d.id=i.source_ref AND d.body->>'decision' IS NOT NULL"
                       f" AND d.body->>'decision' <> '{media_wait.WAITING}')))")
        found = (await s.execute(text(
            "SELECT i.source_kind, i.source_ref FROM inbox_items i WHERE reaction = 'to_finance' AND status <> 'closed'"
            f"{_personal(s)} AND ({pending})"), params)).all()
        ids = [int(ref) for kind, ref in found if kind == "event"] if events else []
        return len(found) - (len(await event_queue.reports(s, ids=ids)) if ids else 0)
