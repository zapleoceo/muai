"""Лента транзакций и список разбора «неизвестных» (T1 §8.3, часть F6).

Читает и правит только fin_transactions (колонки status/explanation/explained_by/confidence из 094) и
fin_tx_links; новых таблиц нет. Объясняет операции F5 (правила, очередь), здесь владелец разбирает остаток:
status unknown | needs_owner -> explained, explained_by=owner. Личный контур — как у обзора и Входящих
(`vera_shared.finance.scope.confirmed_refs`), проводки — как у FinanceSource.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import DateTime, bindparam, text

from vera_shared.db.engine import get_session
from vera_shared.timeutil import utc_naive_now

POSTINGS = ("statement", "card", "deposit", "withdrawal")
KINDS = ", ".join(f"'{k}'" for k in POSTINGS)
REVIEW = ("unknown", "needs_owner")
STATUSES = ("explained", "unknown", "pending")  # unknown — вся очередь разбора; pending — ещё не разбиралась
SIGNS = {"in": "t.amount > 0", "out": "t.amount < 0"}
MAX_LIMIT = 200
MAX_EXPLANATION = 300
SOURCE_LABELS = {"mono": "Mono", "bybit": "Bybit"}
# Быстрые ответы «в одно нажатие»; «Другое» — свой текст. Список только для интерфейса.
PRESETS = ("Еда и кафе", "Транспорт", "Подписки и сервисы", "Дом и быт", "Перевод между своими", "Доход", "Налоги и сборы")


def enabled() -> bool:
    value = os.getenv("FINANCE_FEED", "off").strip().lower() or "off"
    if value not in ("off", "on"):
        raise ValueError(f"FINANCE_FEED={value!r}: ожидается off или on")
    return value == "on"


def shown() -> bool:
    """Неверное значение флага — как off: интерфейс не ломаем."""
    try:
        return enabled()
    except ValueError:
        return False


def _aware(s, moment: datetime) -> datetime:
    # at — timestamptz: PostgreSQL ждёт время с поясом, SQLite хранит без него.
    return moment.replace(tzinfo=UTC) if s.bind.dialect.name == "postgresql" else moment.replace(tzinfo=None)


def parse_cursor(value: str) -> tuple[datetime, int] | None:
    if not value:
        return None
    stamp, _, ident = value.rpartition("|")
    try:
        at = datetime.fromisoformat(stamp)
        return (at.astimezone(UTC).replace(tzinfo=None) if at.tzinfo else at), int(ident)
    except ValueError:
        return None


def _cursor(at: datetime, ident: int) -> str:
    moment = at.astimezone(UTC).replace(tzinfo=None) if at.tzinfo else at
    return f"{moment.isoformat()}|{ident}"


def _view(r: Any, links: dict[int, list[dict]]) -> dict[str, Any]:
    at = r.at if r.at.tzinfo else r.at.replace(tzinfo=UTC)
    return {"id": r.id, "at": at.isoformat(), "account": {"id": r.account_id, "name": r.account_name,
            "source": r.source, "label": SOURCE_LABELS.get(r.source, r.source)},
            "amount": str(r.amount), "currency": r.currency, "sign": "in" if r.amount > 0 else "out",
            "counterparty": r.counterparty_raw, "description": r.description, "category": r.category,
            "status": r.status or "pending", "explanation": r.explanation, "explained_by": r.explained_by,
            "confidence": r.confidence, "links": links.get(r.id, [])}


async def accounts(refs: set[str]) -> list[dict[str, Any]]:
    if not refs:
        return []
    stmt = text("SELECT id, source, name, currency FROM fin_accounts WHERE provider_ref IN :refs ORDER BY source, name"
                ).bindparams(bindparam("refs", expanding=True))
    async with get_session() as s:
        rows = (await s.execute(stmt, {"refs": sorted(refs)})).all()
    return [{"id": r.id, "name": r.name, "source": r.source, "currency": r.currency} for r in rows]


async def review_count(refs: set[str]) -> int:
    if not refs:
        return 0
    stmt = text("SELECT count(*) FROM fin_transactions t JOIN fin_accounts a ON a.id = t.account_id"
                f" WHERE a.provider_ref IN :refs AND t.op_type IN ({KINDS}) AND t.status IN ('unknown', 'needs_owner')"
                ).bindparams(bindparam("refs", expanding=True))
    async with get_session() as s:
        return int(await s.scalar(stmt, {"refs": sorted(refs)}) or 0)


async def page(refs: set[str], *, account_id: int | None = None, sign: str = "", status: str = "",
               before: str = "", limit: int = 50) -> dict[str, Any]:
    """Одна страница ленты, новые сверху; `next` — курсор следующей страницы или None."""
    if not refs:
        return {"items": [], "next": None}
    limit = max(1, min(limit, MAX_LIMIT))
    where = [f"a.provider_ref IN :refs AND t.op_type IN ({KINDS})"]
    args: dict[str, Any] = {"refs": sorted(refs), "limit": limit + 1}
    if account_id:
        where.append("t.account_id = :account")
        args["account"] = account_id
    if sign in SIGNS:
        where.append(SIGNS[sign])
    if status == "unknown":
        where.append("t.status IN ('unknown', 'needs_owner')")
    elif status == "explained":
        where.append("t.status = 'explained'")
    elif status == "pending":
        where.append("t.status IS NULL")
    cur = parse_cursor(before)
    if cur:
        where.append("(t.at < :before_at OR (t.at = :before_at AND t.id < :before_id))")
        args["before_id"] = cur[1]
    stmt = text(
        "SELECT t.id, t.account_id, t.at, t.amount, t.currency, t.counterparty_raw, t.description, t.category,"
        " t.status, t.explanation, t.explained_by, t.confidence, a.name AS account_name, a.source"
        " FROM fin_transactions t JOIN fin_accounts a ON a.id = t.account_id"
        f" WHERE {' AND '.join(where)} ORDER BY t.at DESC, t.id DESC LIMIT :limit"
    ).columns(at=DateTime(timezone=True)).bindparams(bindparam("refs", expanding=True))
    async with get_session() as s:
        if cur:
            args["before_at"] = _aware(s, cur[0])
        rows = (await s.execute(stmt, args)).all()
        shown_rows = rows[:limit]
        links = await _links(s, [r.id for r in shown_rows])
    items = [_view(r, links) for r in shown_rows]
    nxt = _cursor(shown_rows[-1].at, shown_rows[-1].id) if len(rows) > limit else None
    return {"items": items, "next": nxt}


async def _links(s, ids: list[int]) -> dict[int, list[dict]]:
    if not ids:
        return {}
    stmt = text("SELECT tx_id, event_id, kind FROM fin_tx_links WHERE tx_id IN :ids ORDER BY event_id"
                ).bindparams(bindparam("ids", expanding=True))
    out: dict[int, list[dict]] = {}
    for r in (await s.execute(stmt, {"ids": ids})).all():
        out.setdefault(r.tx_id, []).append({"event_id": r.event_id, "kind": r.kind})
    return out


class NotFound(LookupError):
    """Операции нет или она вне личного контура."""


class AlreadyDecided(LookupError):
    """Операция уже разобрана (например, в другой вкладке): чужой ответ не затираем."""


_SCOPE = ("op_type IN (" + KINDS + ") AND account_id IN (SELECT id FROM fin_accounts WHERE provider_ref IN :refs)")
_OPEN = "status IN ('unknown', 'needs_owner')"


async def _similar_ids(s, refs: set[str], tx_id: int) -> tuple[bool, list[int]]:
    """(операция найдена в контуре, id других неразобранных с тем же контрагентом и знаком)."""
    row = (await s.execute(text(
        f"SELECT t.id, t.amount, t.counterparty_raw FROM fin_transactions t WHERE t.id = :id AND {_SCOPE}"
    ).bindparams(bindparam("refs", expanding=True)), {"id": tx_id, "refs": sorted(refs)})).first()
    if row is None:
        return False, []
    who = (row.counterparty_raw or "").strip().casefold()
    if not who:
        return True, []
    op = ">" if row.amount > 0 else "<"
    found = (await s.execute(text(
        f"SELECT t.id, t.counterparty_raw FROM fin_transactions t WHERE t.id <> :id AND {_SCOPE}"
        f" AND {_OPEN} AND amount {op} 0"
    ).bindparams(bindparam("refs", expanding=True)), {"id": tx_id, "refs": sorted(refs)})).all()
    return True, [r.id for r in found if (r.counterparty_raw or "").strip().casefold() == who]


async def similar_count(refs: set[str], tx_id: int) -> int:
    if not refs:
        raise NotFound(tx_id)
    async with get_session() as s:
        ok, ids = await _similar_ids(s, refs, tx_id)
    if not ok:
        raise NotFound(tx_id)
    return len(ids)


async def classify(refs: set[str], tx_id: int, explanation: str, similar: bool = False) -> list[int]:
    """Владелец разобрал операцию: explained/owner/1.0. По умолчанию — только эта запись; `similar=True` —
    ещё и другие неразобранные с тем же контрагентом и знаком (отдельное подтверждённое действие).
    Границы (личный контур, статус unknown|needs_owner) стоят в самом UPDATE: ответ из устаревшей вкладки
    не затирает уже подтверждённую запись. Возвращает id, изменённые на самом деле."""
    explanation = " ".join(explanation.split())[:MAX_EXPLANATION]
    if not explanation:
        raise ValueError("Пустое объяснение")
    if not refs:
        raise NotFound(tx_id)
    now = utc_naive_now()
    async with get_session() as s:
        ok, others = await _similar_ids(s, refs, tx_id)
        if not ok:
            raise NotFound(tx_id)
        ids = [tx_id, *(others if similar else [])]
        done = (await s.execute(text(
            "UPDATE fin_transactions SET status = 'explained', explanation = :text, explained_by = 'owner',"
            " confidence = 1.0, explained_at = :now, updated_at = :now"
            f" WHERE id IN :ids AND {_SCOPE} AND {_OPEN} RETURNING id"
        ).bindparams(bindparam("ids", expanding=True), bindparam("refs", expanding=True)),
            {"text": explanation, "now": now, "ids": ids, "refs": sorted(refs)})).scalars().all()
    if tx_id not in done:
        raise AlreadyDecided(tx_id)
    return sorted(done)
