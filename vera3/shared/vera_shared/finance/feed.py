"""Лента транзакций и список разбора «неизвестных» (T1 §8.3, часть F6).

Читает fin_transactions, fin_tx_links и, когда доступны, объяснения F5. Ответ владельца остаётся в fin_transactions:
status unknown | needs_owner -> explained, explained_by=owner. Личный контур — как у обзора и Входящих
(`vera_shared.finance.scope.confirmed_refs`), проводки — как у FinanceSource.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from sqlalchemy import DateTime, bindparam, text

from vera_shared import flags
from vera_shared.db.engine import get_session
from vera_shared.finance import auto_journal, explain_answers, explain_questions, explain_view
from vera_shared.finance.explain_rules import PRESETS as PRESETS
from vera_shared.finance.explain_rules import TO_SELF as TO_SELF
from vera_shared.finance.scope import POSTING_KINDS
from vera_shared.text_limits import MAX_TEXT_CHARS
from vera_shared.timeutil import utc_naive_now

KINDS = ", ".join(f"'{k}'" for k in POSTING_KINDS)
STATUSES = ("explained", "unknown", "pending")  # unknown — вся очередь разбора; pending — ещё не разбиралась
# На что владелец может ответить. Не разбиравшаяся тоже: автоматический разбор может быть выключен
ANSWERABLE = ("unknown", "needs_owner", "pending")
SIGNS = {"in": "t.amount > 0", "out": "t.amount < 0"}
MAX_LIMIT = 200
MAX_EXPLANATION = MAX_TEXT_CHARS  # техническая граница поля, не доза
SOURCE_LABELS = {"mono": "Mono", "bybit": "Bybit"}


def enabled() -> bool:
    return flags.on("FINANCE_FEED")


def shown() -> bool:
    """Показывать ли ленту в Пульте."""
    return enabled()


async def _f5_available(s) -> bool:
    """Записанное объяснение видно всегда: правило из ответа владельца пишется и при FINANCE_EXPLAIN=off."""
    return await explain_view.storage_available(s)


_POSTINGS = " FROM fin_transactions t JOIN fin_accounts a ON a.id = t.account_id"
_CONTOUR = f"a.provider_ref IN :refs AND t.op_type IN ({KINDS})"


def _open(status: str) -> str:
    return f"({status}) IN ('unknown', 'needs_owner')"


def _answerable(status: str) -> str:
    return f"COALESCE({status}, 'pending') IN ({', '.join(repr(s) for s in ANSWERABLE)})"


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


def _view(r: Any, links: dict[int, list[dict]], rules: dict[str, dict]) -> dict[str, Any]:
    at = r.at if r.at.tzinfo else r.at.replace(tzinfo=UTC)
    return {"id": r.id, "at": at.isoformat(), "account": {"id": r.account_id, "name": r.account_name,
            "source": r.source, "label": SOURCE_LABELS.get(r.source, r.source)},
            "amount": str(r.amount), "currency": r.currency, "sign": "in" if r.amount > 0 else "out",
            "counterparty": r.counterparty_raw, "description": r.description, "category": r.category,
            "status": r.status or "pending", "explanation": r.explanation, "explained_by": r.explained_by,
            "confidence": r.confidence, "future": explain_questions.for_next(r.counterparty_raw), "links": links.get(r.id, []),
            # Записано кодом: запись можно отменить, правило из ответа — сузить до его счёта
            "auto_rule": {"id": None, "narrowed": True, "pair": r.rule if r.rule.startswith(auto_journal.TRANSFER) else None} if r.explained_by == auto_journal.BY_CODE
            else rules.get(r.rule) if r.explained_by == auto_journal.BY_RULE else None}


async def _rules(s, rows) -> dict[str, dict]:
    return await explain_view.narrowed_rules(s, {r.rule for r in rows if r.explained_by == auto_journal.BY_RULE and r.rule})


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
    async with get_session() as s:
        f5 = await _f5_available(s)
        effective_status = explain_view.explanation_field("status", f5)
        stmt = text(f"SELECT count(*){_POSTINGS}{explain_view.explanation_join(f5)}"
                    f" WHERE {_CONTOUR} AND {_open(effective_status)}").bindparams(bindparam("refs", expanding=True))
        return int(await s.scalar(stmt, {"refs": sorted(refs)}) or 0)


def _rows(f5: bool, where: list[str], tail: str = "", extra: str = ""):
    fields = ", ".join(f"{explain_view.explanation_field(k, f5)} AS {k}"
                       for k in ("status", "explanation", "explained_by", "confidence"))
    fields += ", e.rule" if f5 else ", NULL AS rule"
    return text(
        "SELECT t.id, t.account_id, t.at, t.amount, t.currency, t.counterparty_raw, t.description, t.category, t.op_type,"
        f" {fields}, a.name AS account_name, a.source{extra}{_POSTINGS}{explain_view.explanation_join(f5)}"
        f" WHERE {' AND '.join(where)} ORDER BY t.at DESC, t.id DESC{tail}"
    ).columns(at=DateTime(timezone=True))


async def named(refs: set[str], ids: set[int]) -> dict[int, dict[str, Any]]:
    """Названные операции личного контура по номеру. Чужих и удалённых в ответе нет."""
    if not refs or not ids:
        return {}
    async with get_session() as s:
        stmt = _rows(await _f5_available(s), [_CONTOUR, "t.id IN :ids"]).bindparams(
            bindparam("refs", expanding=True), bindparam("ids", expanding=True))
        rows = (await s.execute(stmt, {"refs": sorted(refs), "ids": sorted(ids)})).all()
        rules = await _rules(s, rows)
    return {r.id: _view(r, {}, rules) for r in rows}


async def review_mark(refs: set[str]) -> list[tuple]:
    """Only identifiers and decision status for invalidating the review queue."""
    if not refs:
        return []
    async with get_session() as s:
        f5 = await _f5_available(s)
        status = explain_view.explanation_field("status", f5)
        stmt = text(f"SELECT t.id, t.account_id, t.external_hash, {status} AS state"
                    f"{_POSTINGS}{explain_view.explanation_join(f5)}"
                    f" WHERE {_CONTOUR} AND {_open(status)} ORDER BY t.id").bindparams(bindparam("refs", expanding=True))
        return [tuple(row) for row in await s.execute(stmt, {"refs": sorted(refs)})]


async def everything(refs: set[str], *, review_only: bool = False) -> list[dict[str, Any]]:
    """Все операции личного контура, новые сверху, с ключом операции и ссылкой счёта: для общей истории и календаря."""
    if not refs:
        return []
    async with get_session() as s:
        f5 = await _f5_available(s)
        where = [_CONTOUR]
        if review_only:
            where.append(_open(explain_view.explanation_field("status", f5)))
        stmt = _rows(f5, where, extra=", t.external_hash, t.day, a.provider_ref").bindparams(
            bindparam("refs", expanding=True))
        rows = (await s.execute(stmt, {"refs": sorted(refs)})).all()
        links, rules = await _links(s, [r.id for r in rows]), await _rules(s, rows)
    return [{**_view(r, links, rules), "key": r.external_hash, "day": str(r.day), "ref": r.provider_ref} for r in rows]


async def page(refs: set[str], *, account_id: int | None = None, sign: str = "", status: str = "",
               before: str = "", limit: int = 50) -> dict[str, Any]:
    """Одна страница ленты, новые сверху; `next` — курсор следующей страницы или None."""
    if not refs:
        return {"items": [], "next": None}
    limit = max(1, min(limit, MAX_LIMIT))
    where = [_CONTOUR]
    args: dict[str, Any] = {"refs": sorted(refs), "limit": limit + 1}
    if account_id:
        where.append("t.account_id = :account")
        args["account"] = account_id
    if sign in SIGNS:
        where.append(SIGNS[sign])
    cur = parse_cursor(before)
    if cur:
        where.append("(t.at < :before_at OR (t.at = :before_at AND t.id < :before_id))")
        args["before_id"] = cur[1]
    async with get_session() as s:
        f5 = await _f5_available(s)
        effective_status = explain_view.explanation_field("status", f5)
        if status == "unknown":
            where.append(_open(effective_status))
        elif status == "explained":
            where.append(f"({effective_status}) = 'explained'")
        elif status == "pending":
            where.append(f"({effective_status}) IS NULL")
        stmt = _rows(f5, where, " LIMIT :limit").bindparams(bindparam("refs", expanding=True))
        if cur:
            args["before_at"] = _aware(s, cur[0])
        rows = (await s.execute(stmt, args)).all()
        shown_rows = rows[:limit]
        links, rules = await _links(s, [r.id for r in shown_rows]), await _rules(s, shown_rows)
    items = [_view(r, links, rules) for r in shown_rows]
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


async def classify(refs: set[str], tx_id: int, explanation: str, *, future: bool = True) -> bool:
    """Владелец разобрал одну операцию: explained/owner/1.0. Ответ запоминается правилом для таких же операций, прошлых
    и будущих (`explain_answers.add_answer`); `future=False` — ответ только об этой. Возвращает, есть ли правило. Проверка состояния и UPDATE — в одной транзакции:
    границы (личный контур, статус из ANSWERABLE) стоят в самом UPDATE, поэтому ответ из устаревшей вкладки
    не затирает уже разобранную запись. Нет такой в контуре — NotFound, уже разобрана — AlreadyDecided
    (транзакция откатывается, ничего не меняется). Пакетный разбор «похожих» здесь намеренно отсутствует."""
    explanation = " ".join(explanation.split())[:MAX_EXPLANATION]
    if not explanation:
        raise ValueError("Пустое объяснение")
    if not refs:
        raise NotFound(tx_id)
    args = {"text": explanation, "now": (now := utc_naive_now()), "id": tx_id, "refs": sorted(refs)}
    async with get_session() as s:
        # При FINANCE_EXPLAIN=off ответ владельца принимается и поверх записи правила: его слово сильнее.
        f5 = explain_view.enabled() and await _f5_available(s)
        effective_status = explain_view.explanation_field("status", f5)
        scoped = f"SELECT t.id{_POSTINGS}{explain_view.explanation_join(f5)} WHERE t.id = :id AND {_CONTOUR}"
        # Outer condition is rechecked under the transaction row lock when two requests race.
        done = (await s.execute(text(
            "UPDATE fin_transactions AS t SET status = 'explained', explanation = :text, explained_by = 'owner',"
            " confidence = 1.0, explained_at = :now, updated_at = :now"
            f" WHERE t.id IN ({scoped} AND {_answerable(effective_status)})"
            f" AND NOT COALESCE(({explain_view.OWNER_ANSWER}), false) RETURNING id, account_id, op_type, amount, currency, counterparty_raw"
        ).bindparams(bindparam("refs", expanding=True)), args)).first()
        if done:
            return future and await explain_answers.add_answer(s, done, explanation, now)
        known = await s.scalar(text(f"SELECT t.id{_POSTINGS} WHERE t.id = :id AND {_CONTOUR}"
                                    ).bindparams(bindparam("refs", expanding=True)), args)
    raise AlreadyDecided(tx_id) if known else NotFound(tx_id)
