"""Очередь неразобранных операций. Повод для разбора вычисляет сам запрос, полного обхода разобранных нет.

Поводы: bank_rule — банк сам назвал платёж, а разбор этого ещё не учёл;
new — не разбиралась; error — был сбой; changed — изменилась сама операция или ответ владельца;
explained — появилось объяснение F5; undone — владелец отменил запись кода или сузил правило; owner_rule — новое правило владельца подходит к операции;
transfer — нашлась вторая половина перевода между своими
счетами или владелец отклонил эту пару; receipt — подтверждён чек; document — в Вере появилась та же сумма; rules — модель решала по прежним правилам.
"""
from __future__ import annotations

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, DateTime, Numeric, bindparam, text
from vera_shared.db.engine import get_session
from vera_shared.events.visibility import not_hidden_sql
from vera_shared.finance import auto_journal
from vera_shared.finance.explain_questions import SHOP
from vera_shared.finance.explain_rules import identifies
from vera_shared.finance.explain_view import OWNER_ANSWER
from vera_shared.finance.recipient_name import numbered
from vera_shared.inbox.finance_source import POSTINGS
from vera_shared.projects.source_identity import veranda_mail_pattern

from dashboard.console.financier import bank_rule, deps_plan
from dashboard.console.financier.deps import personal_event_sql, rows
from dashboard.console.financier.journal import (
    declined,
    explained_alone,
    in_pairs,
    refused_in,
    waiting_for_owner,
)
from dashboard.console.financier.matching import account_group
from dashboard.console.financier.suggestions import (
    MAX_ATTEMPTS,
    RETRY_AFTER,
    GroupAnswer,
    answer_key,
    rejections,
)
from dashboard.console.studio_team import repo

STATE = "finance_backlog"
DOCUMENT_DAYS = 34  # месяц операции и три дня вокруг неё
_FROM = ("FROM fin_transactions t JOIN fin_accounts a ON a.id = t.account_id"
         " LEFT JOIN financier_seen s ON s.subject = 'tx:' || CAST(t.id AS TEXT)"
         " WHERE a.provider_ref IN :refs AND t.op_type IN :kinds")
# Номера операций подставляются прямо в запрос: их число не ограничено числом параметров драйвера.
_LISTS = {"refs": {}, "kinds": {}, "ruled": {"type_": BigInteger(), "literal_execute": True},
          "renewed": {"type_": BigInteger(), "literal_execute": True}}
_LISTS["banked"] = _LISTS["paired"] = _LISTS["asked"] = _LISTS["only"] = _LISTS["ruled"]
_ONLY = " AND t.id IN :only"


async def state() -> dict[str, Any]:
    async with get_session() as s:
        return await repo.get_body(s, STATE, "self", lock=False) or {}


async def save_state(body: dict[str, Any]) -> None:
    async with get_session() as s:
        await repo.upsert(s, STATE, "self", body)
        await s.commit()


async def _by_rules(refs: set[str], only: Iterable[int] | None = None) -> dict[str, list[int]]:
    """Операции под живыми правилами владельца: `ruled` — все, `renewed` — где правило новее разбора
    или где отозванное правило подходило к операции, разобранной до отзыва. После разбора повод гаснет сам:
    каждая операция возвращается один раз, сколько бы ей ни было дней.

    Правила применяет код F5, как и при самом разборе: своей копии условий у очереди нет.
    """
    found: dict[str, list[int]] = {"ruled": [], "renewed": []}
    rules, gone = await deps_plan.owner_rules(), await deps_plan.revoked_rules()
    if not (rules or gone) or not refs:
        return found
    undone = await deps_plan.undone_rules()
    withdrawn = {tx_id for tx_id, _ in undone}
    async with get_session() as s:
        created = dict((await s.execute(text("SELECT id, created_at FROM fin_explain_rules WHERE NOT archived")
                                        .columns(created_at=DateTime()))).all())
        stmt, params = _bound(
            "SELECT t.id, t.account_id, t.at, t.amount, t.currency, t.counterparty_raw, t.description, t.op_type,"
            f" s.updated_at AS seen_at {_FROM}{'' if only is None else _ONLY}",
            {"refs": sorted(refs), "kinds": list(POSTINGS), "only": sorted(only or ())})
        operations = rows(await s.execute(stmt.columns(
            at=DateTime(timezone=True), amount=Numeric(38, 8), seen_at=DateTime()), params))
    for tx in operations:
        fits = [r for r in rules if deps_plan.by_rules(tx, [r])]
        if fits:
            # Подходящие правила с разными ответами операцию не объясняют, отменённое владельцем тоже.
            chosen = deps_plan.by_rules(tx, rules, gone, withdrawn)
            if chosen and (tx["id"], chosen.rule) not in undone:
                found["ruled"].append(tx["id"])
            if tx["seen_at"] and any(created.get(r.id) and created[r.id] > tx["seen_at"] for r in fits):
                found["renewed"].append(tx["id"])
                continue
        if tx["seen_at"] and any(r.revoked_at > tx["seen_at"] and deps_plan.by_rules(tx, [r])
                                 for r in gone):
            found["renewed"].append(tx["id"])
    return found


def _known() -> str:
    """Операция объяснена: ответом владельца, записью F5 или живым правилом (при FINANCE_EXPLAIN=off записей F5 нет)."""
    return (f"CASE WHEN ({OWNER_ANSWER}) OR t.id IN :ruled"
            " OR EXISTS (SELECT 1 FROM fin_explanations y WHERE y.tx_id = t.id) THEN 1 ELSE 0 END AS known")


def _near(s: Any) -> str:
    """Сумма в Вере рядом с операцией по времени: разбор ищет чек в месяце операции и три дня вокруг неё. Границы дат
    дают индексу `ix_event_money_amount_time` прочитать немного строк."""
    if s.get_bind().dialect.name == "sqlite":
        return f"m.occurred_at BETWEEN datetime(t.at, '-{DOCUMENT_DAYS} days') AND datetime(t.at, '+{DOCUMENT_DAYS} days')"
    at, span = "(t.at AT TIME ZONE 'UTC')", f"interval '{DOCUMENT_DAYS} days'"
    return f"m.occurred_at BETWEEN {at} - {span} AND {at} + {span}"


def _due(s: Any) -> str:
    """Причина стоять в очереди или NULL."""
    visible = f"{not_hidden_sql('e')} AND {personal_event_sql(s)}"
    return (
        "SELECT t.id, t.at, CASE WHEN s.subject IS NULL THEN 'new' WHEN s.outcome <> 'done' THEN 'error'"
        " WHEN t.updated_at > s.updated_at THEN 'changed'"
        " WHEN EXISTS (SELECT 1 FROM fin_explanations x WHERE x.tx_id = t.id AND x.explained_at > s.updated_at) THEN 'explained'"
        f" WHEN EXISTS (SELECT 1 FROM fin_auto_journal j WHERE j.tx_id = t.id AND j.action IN {auto_journal.BY_OWNER}"
        " AND j.at > s.updated_at) THEN 'undone'"
        " WHEN t.id IN :renewed THEN 'owner_rule' WHEN t.id IN :paired THEN 'transfer'"
        " WHEN EXISTS (SELECT 1 FROM fin_tx_links l JOIN events e ON e.id = l.event_id"
        f" WHERE l.tx_id = t.id AND l.kind = 'receipt' AND {visible} AND NOT EXISTS (SELECT 1"
        " FROM financier_seen k WHERE k.subject = 'receipt:' || CAST(t.id AS TEXT) || ':'"
        " || CAST(l.event_id AS TEXT))) THEN 'receipt'"
        " WHEN EXISTS (SELECT 1 FROM event_money m JOIN events e ON e.id = m.event_id"
        f" WHERE m.amount = abs(t.amount) AND {_near(s)} AND upper(m.currency) = upper(t.currency)"
        f" AND m.created_at > s.updated_at AND {visible}) THEN 'document'"
        " WHEN t.id IN :banked THEN 'bank_rule'"
        " WHEN s.fingerprint LIKE 'm%' AND s.fingerprint NOT LIKE :version THEN 'rules' END AS reason,"
        f" {_known()},"
        " CASE WHEN (s.outcome <> 'done' AND s.attempts >= :attempts AND s.updated_at > :retry)"
        " OR EXISTS (SELECT 1 FROM financier_seen f WHERE f.subject = 'retry:tx:' || CAST(t.id AS TEXT)"
        " AND f.outcome <> 'done' AND f.attempts >= :attempts AND f.updated_at > :retry) THEN 1 ELSE 0 END AS held"
        f" {_FROM}")


async def _params(refs: set[str], version: str, now: datetime, paired: Iterable[int],
                  only: Iterable[int] | None = None) -> dict[str, Any]:
    return {**await _by_rules(refs, only), "paired": sorted(paired), "refs": sorted(refs), "kinds": list(POSTINGS), "version": f"m{version}:%", "attempts": MAX_ATTEMPTS,
            "retry": now - RETRY_AFTER, "veranda_mail_pattern": veranda_mail_pattern()}


def _bound(sql: str, params: dict[str, Any]) -> Any:
    used = {k: v for k, v in params.items() if f":{k}" in sql}
    return text(sql).bindparams(*(bindparam(k, expanding=True, **_LISTS[k]) for k in used if k in _LISTS)), used


async def due(refs: set[str], version: str, now: datetime, *, fresh: datetime, after: int = 0,
              limit: int = 50, skip: set[int] | None = None, paired: Iterable[int] = (),
              banked: Iterable[int] | None = None, only: list[int] | None = None) -> list[int]:
    """Следующая пачка по кругу от курсора. Свежие новые операции разбирает дневной проход.

    `skip` — операции, которые ждут ответа модели: они не занимают места в пачке.
    `paired` — операции, у которых нашлась пара (`transfer_scan`): это отдельный повод для разбора.
    `banked` — то же для операций, которые назвал банк; None: сверить журнал целиком, для отчёта.
    `only` — ответить лишь об этих операциях, остальной журнал не читать.
    """
    if not refs:
        return []
    base = {**await _params(refs, version, now, paired, only), "only": only or [],
            "banked": await bank_rule.unreviewed(refs, only) if banked is None else sorted(banked)}
    async with get_session() as s:
        stmt, params = _bound(
            f"SELECT id FROM ({_due(s)}) q WHERE reason IS NOT NULL AND held = 0"
            " AND (reason NOT IN ('new', 'error') OR at < :fresh) AND id NOT IN :skip"
            f"{'' if only is None else ' AND id IN :only'}"
            " ORDER BY CASE WHEN id > :after THEN 0 ELSE 1 END, id LIMIT :limit",
            {**base, "fresh": fresh, "after": after, "limit": limit, "skip": sorted(skip or ())})
        return list((await s.execute(stmt.bindparams(
            bindparam("fresh", type_=DateTime(timezone=True)), bindparam("skip", expanding=True)), params)).scalars())


async def progress(refs: set[str], version: str, now: datetime, paired: Iterable[int] = (),
                   banked: Iterable[int] | None = None) -> dict[str, Any]:
    """`done` — объяснены, `unknown` — проверены, но объяснения нет, `left` — ждут разбора.

    `asked` — та часть `unknown`, о которой уже открыт вопрос или предложение. Об остальных нет ничего.
    """
    if not refs:
        return {"total": 0, "done": 0, "unknown": 0, "asked": 0, "left": 0, "reasons": {}}
    base = {**await _params(refs, version, now, paired), "banked": await bank_rule.unreviewed(refs) if banked is None else sorted(banked),
            "asked": sorted(await waiting_for_owner())}
    async with get_session() as s:
        stmt, params = _bound(
            "SELECT CASE WHEN held = 1 AND reason IS NOT NULL THEN 'retry_later'"
            " WHEN reason IS NOT NULL THEN reason WHEN known = 1 THEN '' WHEN id IN :asked THEN 'asked' ELSE 'unknown' END AS why, count(*) AS n"
            f" FROM ({_due(s)}) q GROUP BY 1", base)
        found = {why: int(n) for why, n in await s.execute(stmt, params)}
    done, asked = found.pop("", 0), found.pop("asked", 0)
    unknown = asked + found.pop("unknown", 0)
    left = sum(found.values())
    return {"total": done + unknown + left, "done": done, "unknown": unknown, "asked": asked, "left": left,
            "reasons": dict(sorted(found.items()))}


async def unexplained(refs: set[str]) -> set[int]:
    """Операции, которые не объяснил ни владелец, ни его правило, ни F5."""
    ruled = await _by_rules(refs)
    async with get_session() as s:
        stmt, params = _bound(f"SELECT id FROM (SELECT t.id, {_known()} {_FROM}) q WHERE known = 0",
                              {"refs": sorted(refs), "kinds": list(POSTINGS), **ruled})
        return set((await s.execute(stmt, params)).scalars())


async def unnamed(refs: set[str], *, after: int = 0, limit: int) -> list[int]:
    """Номера операций без контрагента после `after`."""
    if not refs:
        return []
    stmt, params = _bound(f"SELECT t.id {_FROM} AND coalesce(trim(t.counterparty_raw), '') = '' AND t.id > :after ORDER BY t.id LIMIT :limit",
                          {"refs": sorted(refs), "kinds": list(POSTINGS), "after": after, "limit": limit})
    async with get_session() as s:
        return list((await s.execute(stmt, params)).scalars())


async def operations(refs: set[str], *, named: bool, only: Iterable[int] | None = None) -> list[dict[str, Any]]:
    """Операции с контрагентом (`named`) или без него, с ответом владельца, если он есть. `only` — лишь эти."""
    only = None if only is None else sorted(only)
    if not refs or only == []:
        return []
    ruled = await _by_rules(refs, only)
    async with get_session() as s:
        stmt, params = _bound(
            "SELECT t.id, t.account_id, t.at, t.day, t.amount, t.currency, t.counterparty_raw, t.description, t.op_type, t.explained_at,"
            " s.outcome,"
            f" CASE WHEN {OWNER_ANSWER} THEN t.explanation END AS explanation, {_known()} {_FROM}"
            f" AND coalesce(trim(t.counterparty_raw), '') {'<>' if named else '='} ''{'' if only is None else _ONLY} ORDER BY t.id",
            {"refs": sorted(refs), "kinds": list(POSTINGS), "only": only or [], **ruled})
        return rows(await s.execute(stmt.columns(
            at=DateTime(timezone=True), amount=Numeric(38, 8), explained_at=DateTime()), params))


_members: ContextVar[dict[str, list[int]] | None] = ContextVar("financier_group_members", default=None)


@contextmanager
def one_reading() -> Iterator[None]:
    """Один проход: журнал делится на группы один раз, дальше из базы читаются только операции нужной группы.

    Запоминаются лишь номера. Объяснения, правила и отметки каждый раз свежие, поэтому своё же решение, принятое
    минуту назад, проход видит и второй раз об этих операциях не решает."""
    token = _members.set({})
    try:
        yield
    finally:
        _members.reset(token)


async def _group(refs: set[str], tx: dict[str, Any]) -> list[dict[str, Any]]:
    """Операции группы, в которую входит `tx`, в нынешнем состоянии."""
    group, known = account_group(tx), _members.get()
    if not group:
        return []
    if known is None or tx["id"] not in known.get(group, ()):  # не проход, журнал ещё не прочитан или операция новее
        return (await groups(refs)).get(group, [])
    return [row for row in await operations(refs, named=True, only=known[group]) if account_group(row) == group]


async def groups(refs: set[str]) -> dict[str, list[dict[str, Any]]]:
    """Операции по группам. Правило группы одно, `account_group`, SQL его не повторяет."""
    found: dict[str, list[dict[str, Any]]] = {}
    for row in await operations(refs, named=True):
        group = account_group(row)
        if group:
            found.setdefault(group, []).append(row)
    if (known := _members.get()) is not None:
        known.clear()
        known.update({group: [row["id"] for row in alike] for group, alike in found.items()})
    return found


async def answers(refs: set[str]) -> dict[str, GroupAnswer]:
    """Группы, где владелец объяснил хотя бы одну операцию, с последним ответом и его отказом, если он был. Только чтение."""
    result, gone = {}, await deps_plan.revoked_rules()
    undone = {tx_id for tx_id, _ in await deps_plan.undone_rules()}  # о них отдельный вопрос, общий ответ не для них
    for group, found in (await groups(refs)).items():
        given = [r for r in found if r["explanation"]]
        if given:
            last = max(given, key=lambda r: (r["explained_at"] or datetime.min, r["id"]))
            result[group] = GroupAnswer(last["id"], last["explanation"], [r["id"] for r in found],
                                        summary([r for r in found if not r["known"] and r["id"] not in undone]), _revoked_at(last, gone),
                                        _one_purpose(last) and not _differ(given))
    # Отказы, данные до разделения групп по счетам и видам операций, записаны с прежним ключом и остаются в силе.
    keys = {group: [answer_key(g, a.explanation) for g in (group, group.partition("#")[0], group.partition("@")[0])] for group, a in result.items()}
    rejected = await rejections([key for pair in keys.values() for key in pair])
    return {group: replace(a, rejected_at=next((rejected[k] for k in keys[group] if k in rejected), a.rejected_at))
            for group, a in result.items()}


def _one_purpose(tx: dict[str, Any]) -> bool:
    """Ответ об одной покупке подходит остальным у того же магазина. Переводы одного человека бывают за разное."""
    return tx["op_type"] == SHOP and identifies(tx["counterparty_raw"])


def _differ(given: list[dict[str, Any]]) -> bool:
    """Об операциях с номером заказа владелец отвечал по-разному: общего ответа у продавца нет."""
    return any(numbered(r["counterparty_raw"]) for r in given) and len({" ".join(r["explanation"].split()).casefold() for r in given}) > 1


def _revoked_at(answer: dict[str, Any], gone: list[Any]) -> datetime | None:
    """Когда владелец отозвал правило с этим же текстом для этого получателя и счёта. Отзыв относится ко всем таким
    ответам, данным до него, из какого бы из них ни было взято правило: на группу они не распространяются."""
    words, given = " ".join(answer["explanation"].split()), answer["explained_at"] or datetime.min
    return max((r.revoked_at for r in gone if r.exact and r.explanation == words and given <= r.revoked_at
                and deps_plan.by_rules(answer, [r])), default=None)


def settled_alone(tx: dict[str, Any]) -> bool:
    """Объяснена сама по себе: перевод, получатель не назван, вместо него номер карты или рядом номер заказа. Остальных операций группы ответ не касается."""
    return bool(tx["known"]) and (numbered(tx["counterparty_raw"]) or not _one_purpose(tx))


async def remainder(refs: set[str], tx: dict[str, Any]) -> tuple[dict[str, Any] | None, bool]:
    """Операции группы, о которых ещё можно спрашивать, и был ли по другим её операциям отказ отвечать."""
    found = await _group(refs, tx)
    ids = [r["id"] for r in found]
    refused = await refused_in(ids)
    gone = refused | await in_pairs(ids) | {r["id"] for r in found if settled_alone(r)}
    if not identifies(tx["counterparty_raw"]):
        gone |= await explained_alone(ids)  # объяснение одной операции других не касается, о них спрашивают дальше
    if numbered(tx["counterparty_raw"]):
        gone |= await declined(ids)
    return summary([r for r in await bank_rule.askable(found) if r["id"] not in gone]), bool(refused)


async def similar(refs: set[str], tx: dict[str, Any], offered: set[int] | None = None) -> dict[str, Any] | None:
    """Операции той же группы: ответ на одну относится ко всем. Уже вошедшие в предложения `bank_rule`, в пары
    переводов и те, о которых владелец отвечать отказался, не считаются."""
    if offered is None:
        return (await remainder(refs, tx))[0]
    found = await _group(refs, tx)
    ids = [r["id"] for r in found]
    gone = offered | await refused_in(ids) | await in_pairs(ids) | {r["id"] for r in found if settled_alone(r)}
    return summary([r for r in found if r["id"] not in gone])


def summary(found: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not found:
        return None
    amounts, days = [abs(r["amount"]) for r in found], [r["day"] for r in found]
    return {"count": len(found), "amount_min": min(amounts), "amount_max": max(amounts),
            "first_day": min(days), "last_day": max(days), "tx_ids": [r["id"] for r in found]}
