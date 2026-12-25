"""Объяснения операций (миграция 106) и проход правил по личному контуру. fin_transactions не пишется."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import DateTime, bindparam, text

from vera_shared import flags
from vera_shared.db.engine import get_session
from vera_shared.finance import auto_journal
from vera_shared.finance.auto_journal import columns as _columns
from vera_shared.finance.auto_journal import row_lock
from vera_shared.finance.explain_rules import (
    Explained,
    OwnerRule,
    Tx,
    explain,
    identifies,
    recipient,
)
from vera_shared.finance.recipient_name import numbered
from vera_shared.finance.scope import (
    MONO_STORE,
    OWNER_DOC,
    OWNER_FIELD,
    POSTING_KINDS,
)
from vera_shared.timeutil import utc_naive_now

LOOKBACK_LIMIT = 500
RefsProvider = Callable[[], Awaitable[set[str]]]
OWNER_ANSWER = "t.status = 'explained' AND t.explained_by = 'owner'"


def enabled() -> bool:
    return flags.on("FINANCE_EXPLAIN")


async def storage_available(s) -> bool:
    if s.bind.dialect.name == "postgresql":
        return bool(await s.scalar(text("SELECT to_regclass('fin_explanations') IS NOT NULL")))
    return bool(await s.scalar(text("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'fin_explanations'")))


def explanation_join(available: bool) -> str:
    if not available:
        return ""
    # Правило владельца может записать explained_by='owner', но только ручная правка имеет edited_by_owner.
    return (" LEFT JOIN fin_explanations e ON e.tx_id = t.id AND ("
            f" NOT COALESCE(({OWNER_ANSWER}), false) OR "
            "(e.edited_by_owner AND (t.explained_at IS NULL OR e.explained_at > t.explained_at)))")


def explanation_field(column: str, available: bool) -> str:
    if available:
        return f"CASE WHEN e.tx_id IS NOT NULL THEN e.{column} ELSE t.{column} END"
    return f"t.{column}"


def _aware(at: datetime) -> datetime:
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _tx(r) -> Tx:
    return Tx(r.id, r.account_id, _aware(r.at), Decimal(str(r.amount)), r.currency, r.counterparty_raw, r.description,
              r.op_type)


PATTERN_MAX = 160  # длина fin_explain_rules.pattern: получатель длиннее целиком не хранится — правила нет
LEARNED = ("exact", "account_id", "rule_key", "version", "source_ref", "answered_at", "superseded_by", "revoked_at")
_READ = "id, pattern, explanation, direction, currency"
_READ_LEARNED = ", exact, account_id, version, source_ref, answered_at, revoked_at, superseded_by, archived"
_TIMES = {"answered_at": DateTime(), "revoked_at": DateTime()}
_LATER = ("op_type", "narrowed", "auto_from")  # колонки миграций 133 и 139


SHOP = "card"  # покупка по карте: получатель — магазин или сервис. У остальных операций получатель может быть человеком


def for_next(op_type: str, name: str | None) -> bool | None:
    """Может ли ответ стать правилом для следующих операций. True — магазин, False — перевод, None — правила не бывает."""
    if not name or len(recipient(name)) > PATTERN_MAX or numbered(name) or not identifies(name):
        return None
    return op_type == SHOP


async def _learning(s) -> bool:
    """Миграция 128 накатана: правило может хранить ответ владельца, версию и отзыв."""
    return set(LEARNED) <= await _columns(s, "fin_explain_rules")


async def _kinds(s) -> bool:
    """Миграция 133 накатана: правило помнит вид операции."""
    return "op_type" in await _columns(s, "fin_explain_rules")


async def learning_ready() -> bool:
    async with get_session() as s:
        return await _learning(s)


def _naive(at: datetime) -> datetime:
    return at.astimezone(UTC).replace(tzinfo=None) if at.tzinfo else at


def _rule(r) -> OwnerRule:
    m = r._mapping
    if "exact" not in m:
        return OwnerRule(m["id"], m["pattern"], m["explanation"], m["direction"], m["currency"])
    return OwnerRule(m["id"], m["pattern"], m["explanation"], m["direction"], m["currency"], exact=bool(m["exact"]),
                     account_id=m["account_id"], version=int(m["version"] or 1), source_ref=m["source_ref"],
                     answered_at=m["answered_at"], revoked_at=m["revoked_at"], op_type=m.get("op_type"),
                     narrowed=bool(m.get("narrowed", True)), auto_from=m.get("auto_from"))


async def _read(where: str, *, learned_only: bool = False) -> list:
    async with get_session() as s:
        if not await _learning(s):
            return [] if learned_only else (await s.execute(text(
                f"SELECT {_READ} FROM fin_explain_rules WHERE {where}"))).all()
        present = await _columns(s, "fin_explain_rules")
        kind = "".join(f", {name}" for name in _LATER if name in present)
        times = {**_TIMES, **({"auto_from": DateTime()} if "auto_from" in present else {})}
        return (await s.execute(text(f"SELECT {_READ}{_READ_LEARNED}{kind} FROM fin_explain_rules WHERE {where} ORDER BY id")
                                .columns(**times))).all()


async def rules() -> list[OwnerRule]:
    """Действующие правила. Отозванные и заменённые более поздним ответом лежат в истории с archived."""
    return [_rule(r) for r in await _read("NOT archived")]


async def revoked() -> list[OwnerRule]:
    """Отозванные владельцем правила с моментом отзыва: по ним очередь один раз возвращает их операции."""
    return [_rule(r) for r in await _read("revoked_at IS NOT NULL", learned_only=True)]


def rule_key(name: str, account_id: int, direction: str | None, currency: str | None, op_type: str | None = None) -> str:
    """Без вида операции ключ прежний: правила, записанные до миграции 133, его не меняют."""
    parts = [name, account_id, direction, currency, *([op_type] if op_type else [])]
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:32]


async def add_rule(pattern: str, explanation: str, direction: str | None = None, currency: str | None = None, *,
                   account_id: int | None = None, source_ref: str | None = None,
                   answered_at: datetime | None = None) -> int | None:
    """Единственная запись правила владельца.

    Без `source_ref` — прежнее правило по подстроке. С `source_ref` — правило из ответа владельца (миграция 128):
    получатель `pattern` целиком на счёте `account_id`, ссылка на ответ, его дата и версия. Действует последний по
    дате ответ: более поздний с другим текстом заменяет действующее правило (оно остаётся в истории), более ранний
    или данный до отзыва ложится в историю сразу. Повтор действующего ответа тоже ложится в историю: так каждый ответ
    записан один раз и заново не читается. Возвращает номер записанной строки или None: ответ уже записан, повторяет
    действующее правило, запись проиграла параллельной или хранилище без 128. Вида операции такая запись не знает, его хранит `add_answer`.
    """
    if source_ref is None:
        async with get_session() as s:
            ident = await s.scalar(text(
                "INSERT INTO fin_explain_rules (pattern, explanation, direction, currency)"
                " VALUES (:p, :e, :d, :c) RETURNING id"),
                {"p": pattern.strip(), "e": explanation, "d": direction, "c": currency})
            await s.commit()
        return ident
    name, words = recipient(pattern), " ".join(explanation.split())
    if not name or len(name) > PATTERN_MAX or account_id is None or answered_at is None or not words:
        raise ValueError("правилу из ответа нужны точный получатель, счёт, дата и текст ответа")
    async with get_session() as s:
        if not await _learning(s):
            return None
        ident = await _add_answer(s, name, words, direction, currency, account_id, source_ref, _naive(answered_at))
        await s.commit()
    return ident


async def add_answer(s, tx, explanation: str, answered_at: datetime) -> bool:
    """Владелец выбрал «и для следующих таких же»: правило пишется в транзакции самого ответа и действует
    только на операции того же вида. False — правила не бывает или вид хранить негде (нет миграции 133)."""
    if for_next(tx.op_type, tx.counterparty_raw) is None or not tx.amount:
        return False
    if not await _learning(s) or not await _kinds(s):
        return False
    await _add_answer(s, recipient(tx.counterparty_raw), explanation, "in" if tx.amount > 0 else "out", tx.currency,
                      tx.account_id, f"tx:{tx.id}@{answered_at.isoformat()}", answered_at, tx.op_type)
    return True


async def _add_answer(s, name: str, words: str, direction: str | None, currency: str | None, account_id: int,
                      source_ref: str, answered_at: datetime, op_type: str | None = None) -> int | None:
    # Прежнее правило того же получателя без вида операции новый ответ заменяет: иначе оно ожило бы после отзыва нового.
    key, before = rule_key(name, account_id, direction, currency, op_type), rule_key(name, account_id, direction, currency)
    if await s.scalar(text("SELECT id FROM fin_explain_rules WHERE source_ref = :r"), {"r": source_ref}):
        return None
    lock = " FOR UPDATE" if s.bind.dialect.name == "postgresql" else ""
    auto = await auto_journal.ready(s)
    rows = (await s.execute(text(
        f"SELECT id, explanation, archived, version, answered_at, revoked_at, rule_key{', narrowed' if auto else ''}"
        " FROM fin_explain_rules"
        f" WHERE rule_key IN (:k, :before) ORDER BY id{lock}").columns(**_TIMES), {"k": key, "before": before})).all()
    acting = [r for r in rows if not r.archived]
    live = next((r for r in acting if r.rule_key == key), None)
    repeated = live is not None and " ".join(live.explanation.split()) == words
    moments = [at for r in rows for at in (r.answered_at, r.revoked_at) if at is not None]
    acts = not repeated and (not moments or answered_at > max(moments))
    replaced = acting if acts else []
    for row in replaced:
        await s.execute(text("UPDATE fin_explain_rules SET archived = true WHERE id = :i"), {"i": row.id})
    more = {"op_type": op_type} if op_type else {}
    if auto:  # решение «только для счёта ответа» новая версия сохраняет, и после отзыва тоже
        gone = [r for r in rows if r.rule_key == key and r.revoked_at]
        last = live or max(gone, key=lambda r: r.revoked_at, default=None)
        more.update(auto_from=utc_naive_now(), narrowed=bool(last and last.narrowed))
    names, values = ("".join(f", {mark}{name}" for name in more) for mark in ("", ":"))
    ident = await s.scalar(text(
        "INSERT INTO fin_explain_rules (pattern, explanation, direction, currency, archived, created_at, exact,"
        f" account_id, rule_key, version, source_ref, answered_at, superseded_by{names})"
        f" VALUES (:p, :e, :d, :c, :old, :now, true, :acc, :k, :v, :r, :at, :by{values}) ON CONFLICT DO NOTHING RETURNING id"),
        {"p": name, "e": words, "d": direction, "c": currency, "old": not acts, "now": utc_naive_now(),
         "acc": account_id, "k": key, "v": max([int(r.version or 0) for r in rows] or [0]) + 1, "r": source_ref,
         "at": answered_at, "by": None if acts or not acting else (live or acting[0]).id, **more})
    # None: параллельная запись о том же получателе. Действующее правило держит `lock`, поэтому здесь его ещё не было
    for row in replaced if ident is not None else ():
        await s.execute(text("UPDATE fin_explain_rules SET superseded_by = :n WHERE id = :i"), {"n": ident, "i": row.id})
    return None if repeated else ident


async def revoke_rule(rule_id: int) -> bool:
    """Отзыв владельца: правило перестаёт объяснять операции, строка с ответом и версией остаётся в истории.

    Что код записал по нему сам (миграция 139), снимается в той же транзакции и остаётся в журнале `auto_journal`.
    Правило, заменённое более поздним ответом, тоже можно отозвать: его записи снимаются так же."""
    async with get_session() as s:
        learned = await _learning(s)
        stamp, live = (", revoked_at = :now", "revoked_at IS NULL AND (NOT archived OR superseded_by IS NOT NULL)"
                       ) if learned else ("", "NOT archived")
        result = await s.execute(text(f"UPDATE fin_explain_rules SET archived = true{stamp} WHERE id = :i AND {live}"),
                                 {"i": rule_id, "now": utc_naive_now()})
        if result.rowcount == 1:
            await auto_journal.withdraw_rule(s, f"owner_rule:{rule_id}")
        await s.commit()
    return result.rowcount == 1


async def narrow_rule(rule_id: int, narrowed: bool = True) -> bool:
    """Решение владельца о действующем правиле из ответа: только счёт из ответа (`narrowed`) или любой свой счёт.

    Сужение снимает записанное кодом на других счетах, расширение действует только на операции после него.
    False — правила нет, оно не из ответа или хранилище без миграции 139 (тогда правило и так только для своего счёта)."""
    async with get_session() as s:
        if not await auto_journal.ready(s):
            return False
        result = await s.execute(text(
            "UPDATE fin_explain_rules SET auto_from = CASE WHEN narrowed AND NOT :n THEN :now ELSE auto_from END,"
            " narrowed = :n WHERE id = :i AND NOT archived AND source_ref IS NOT NULL"),
            {"n": narrowed, "i": rule_id, "now": utc_naive_now()})
        if narrowed and result.rowcount == 1:
            await auto_journal.withdraw_rule(s, f"owner_rule:{rule_id}", other_accounts=True)
        await s.commit()
    return result.rowcount == 1


async def rule_history(limit: int = 200) -> list[dict]:
    """Правила из ответов владельца, свежие сверху: действующие, заменённые и отозванные."""
    found = await _read("source_ref IS NOT NULL", learned_only=True)
    out = []
    for r in sorted(found, key=lambda r: r.id, reverse=True)[:limit]:
        state = "revoked" if r.revoked_at else "superseded" if r.archived else "active"
        out.append({"id": r.id, "recipient": r.pattern, "explanation": r.explanation, "direction": r.direction,
                    "currency": r.currency, "account_id": r.account_id, "version": r.version,
                    "op_type": r._mapping.get("op_type"), "source_ref": r.source_ref, "answered_at": r.answered_at, "revoked_at": r.revoked_at,
                    "superseded_by": r.superseded_by, "state": state,
                    "narrowed": bool(r._mapping.get("narrowed", True))})
    return out


async def undone(tx_ids: list[int] | None = None) -> set[tuple[int, str]]:
    """Операции и правила, запись которых владелец отменил. Без списка — все. Без 139 пусто."""
    async with get_session() as s:
        return await auto_journal.undone(s, tx_ids) if await auto_journal.ready(s) else set()


async def narrowed_rules(s, rules: set[str]) -> dict[str, dict]:
    """Правила записей `owner_rule:<id>` для показа: номер, сужено ли оно до одного счёта и сколько записей снимет отзыв."""
    if not rules or not await auto_journal.ready(s):
        return {}
    rows = (await s.execute(text("SELECT id, narrowed FROM fin_explain_rules WHERE id IN :ids").bindparams(
        bindparam("ids", expanding=True)), {"ids": sorted(int(r.partition(":")[2]) for r in rules)})).all()
    count = dict((await s.execute(text(
        "SELECT rule, count(*) FROM fin_explanations WHERE rule IN :rules AND explained_by = :by AND NOT edited_by_owner"
        " GROUP BY rule").bindparams(bindparam("rules", expanding=True)),
        {"rules": sorted(rules), "by": auto_journal.BY_RULE})).tuples().all())
    return {(key := f"owner_rule:{r.id}"): {"id": r.id, "narrowed": bool(r.narrowed), "count": count.get(key, 0)}
            for r in rows}


async def explanation_of(tx_id: int) -> dict | None:
    """Служебное чтение одной записи без проверки контура — для тестов и записи; показ идёт через `visible_explanations`."""
    async with get_session() as s:
        row = (await s.execute(text(
            "SELECT status, explanation, explained_by, rule, confidence, linked_tx_id FROM fin_explanations WHERE tx_id = :t"),
            {"t": tx_id})).first()
    return dict(row._mapping) if row else None


async def visible_explanations(tx_ids: list[int], refs: set[str]) -> dict[int, dict]:
    """Объяснения для показа: счёт операции перепроверяется по текущему контуру при каждом чтении.

    Снят счёт или ключ — объяснение пропадает из показа (строка в таблице остаётся и вернётся вместе со счётом);
    связанная операция вне контура не раскрывается.
    """
    if not tx_ids or not refs:
        return {}
    async with get_session() as s:
        available = await storage_available(s)
        fields = ", ".join(f"{explanation_field(k, available)} AS {k}"
                           for k in ("status", "explanation", "explained_by", "confidence"))
        details = "e.rule, e.linked_tx_id" if available else "NULL AS rule, NULL AS linked_tx_id"
        present = "e.tx_id IS NOT NULL OR " if available else ""
        stmt = text(
            f"SELECT t.id AS tx_id, {fields}, {details} FROM fin_transactions t"
            f" JOIN fin_accounts a ON a.id = t.account_id{explanation_join(available)}"
            f" WHERE t.id IN :ids AND a.provider_ref IN :refs AND ({present}({OWNER_ANSWER}))"
        ).bindparams(bindparam("ids", expanding=True), bindparam("refs", expanding=True))
        rows = (await s.execute(stmt, {"ids": tx_ids, "refs": sorted(refs)})).all()
        linked = {r.linked_tx_id for r in rows if r.linked_tx_id}
        inside = set()
        if linked:
            inside = set((await s.execute(text(
                "SELECT t.id FROM fin_transactions t JOIN fin_accounts a ON a.id = t.account_id"
                " WHERE t.id IN :ids AND a.provider_ref IN :refs"
            ).bindparams(bindparam("ids", expanding=True), bindparam("refs", expanding=True)),
                {"ids": sorted(linked), "refs": sorted(refs)})).scalars())
    return {r.tx_id: {**{k: v for k, v in r._mapping.items() if k != "tx_id"},
                      "linked_tx_id": r.linked_tx_id if r.linked_tx_id in inside else None} for r in rows}


def _own_mono(alias: str, dialect: str) -> str:
    """`scope.is_own` в SQL."""
    marked = (f"{alias}.body->>'{OWNER_FIELD}'" if dialect == "postgresql"
              else f"json_extract({alias}.body, '$.{OWNER_FIELD}')")
    return f"{alias}.kind = '{MONO_STORE}' AND ({alias}.id = '{OWNER_DOC}' OR {marked} = '{OWNER_DOC}')"


def _live(alias: str, dialect: str) -> str:
    """Живой контур прямо в SQL вставки: счёт должен быть в нём именно сейчас, а не в переданном ранее наборе.

    Mono — ключ есть в `accounts` своего подключения (`scope.is_own`); Bybit — это текущий ключ (`bybit:<область>` самого
    свежего документа finance_bybit, как `fin_bybit_ref`). Те же источники, что у `finance.scope.confirmed_refs`.
    """
    pg = dialect == "postgresql"
    mono = (f"EXISTS (SELECT 1 FROM console_studio_items c WHERE {_own_mono('c', dialect)}"
            + (f" AND jsonb_exists(c.body->'accounts', substr({alias}.provider_ref, 6)))" if pg else
               f" AND json_extract(c.body, '$.accounts.' || substr({alias}.provider_ref, 6)) IS NOT NULL)"))
    last = "c.body->>'last_sync'" if pg else "json_extract(c.body, '$.last_sync')"
    bybit = (f"{alias}.provider_ref = (SELECT 'bybit:' || c.id FROM console_studio_items c"
             f" WHERE c.kind = 'finance_bybit' AND c.id NOT LIKE '%/%' ORDER BY {last} DESC LIMIT 1)")
    return f"(({alias}.provider_ref LIKE 'mono:%' AND {mono}) OR ({alias}.provider_ref LIKE 'bybit:%' AND {bybit}))"


LOCK_SCOPE = (
    "SELECT 1 FROM console_studio_items c WHERE c.kind = 'finance_mono'"
    " OR (c.kind = 'finance_bybit' AND c.id NOT LIKE '%/%') ORDER BY c.kind, c.id FOR SHARE"
)


async def _insert(s, tx_id: int, found: Explained, refs: set[str], run_id: str | None) -> bool:
    dialect = s.bind.dialect.name
    if dialect == "postgresql":
        # Строки контура берутся FOR SHARE до вставки: отзыв (UPDATE/DELETE документа) ждёт нашего коммита, а сама
        # вставка видит самое свежее закоммиченное состояние — окна READ COMMITTED между проверкой и записью нет.
        await s.execute(text(LOCK_SCOPE))
    stmt = text(
        "INSERT INTO fin_explanations (tx_id, status, explanation, explained_by, rule, confidence, linked_tx_id, run_id)"
        " SELECT t.id, 'explained', :e, :by, :r, :c, :l, :run FROM fin_transactions t"
        " JOIN fin_accounts a ON a.id = t.account_id"
        f" WHERE t.id = :t AND a.provider_ref IN :refs AND {_live('a', dialect)}"
        " AND (CAST(:l AS BIGINT) IS NULL OR EXISTS (SELECT 1 FROM fin_transactions lt JOIN fin_accounts la"
        f" ON la.id = lt.account_id WHERE lt.id = :l AND la.provider_ref IN :refs AND {_live('la', dialect)}))"
        " ON CONFLICT (tx_id) DO NOTHING"
    ).bindparams(bindparam("refs", expanding=True))
    result = await s.execute(stmt, {"t": tx_id, "e": found.explanation, "by": found.explained_by, "r": found.rule,
                                    "c": found.confidence, "l": found.linked_tx_id, "run": run_id,
                                    "refs": sorted(refs)})
    return bool(result.rowcount)  # записана ровно одна строка или ни одной


async def _write(s, tx_id: int, found: Explained, refs: set[str], run_id: str | None) -> bool:
    """Запись правила из ответа: правило, отмена и отказ владельца перепроверяются под блокировкой в этой же транзакции."""
    by_answer = found.explained_by == auto_journal.BY_RULE
    if by_answer and not await auto_journal.allowed(s, tx_id, found.rule):
        return False
    written = await _insert(s, tx_id, found, refs, run_id)
    if written and by_answer:
        await auto_journal.record(s, tx_id, found.rule, auto_journal.APPLIED, found.explanation, run_id)
    return written


async def _save(tx_id: int, found: Explained, refs: set[str], run_id: str | None = None, session=None) -> bool:
    """Первое объяснение остаётся: повтор прохода ничего не меняет. True — запись создана.

    Контур проверяется в самой вставке двумя способами: счёт в переданном `refs` и в живом источнике контура
    (`_live`) — отзыв между чтением и записью объяснения не оставляет. То же для связанной операции.
    """
    if not refs:
        return False
    if session is not None:  # вызывающий держит транзакцию (тест блокировки); коммит за ним
        return await _write(session, tx_id, found, refs, run_id)
    async with get_session() as s:
        written = await _write(s, tx_id, found, refs, run_id)
        await s.commit()
    return written


def _applies(rule: OwnerRule, tx: Tx) -> bool:
    """Само пишется только правило с отметкой «и для следующих» (у него записан вид операции) и только об операции
    позже ответа и наката 139: прошлые задним числом не меняются. Остальные правила из ответов предлагаются."""
    return (rule.op_type is not None and rule.answered_at is not None and rule.auto_from is not None
            and tx.at > max(_aware(rule.answered_at), _aware(rule.auto_from)))


def _decide(tx: Tx, others: list[Tx], owner_rules: list[OwnerRule], confirmed: frozenset[frozenset[int]],
            auto: bool, refused: set[int], revoked: list[OwnerRule]) -> Explained | None:
    """Что записать об операции. Правило из ответа — только при журнале 139, позже ответа и без отказа владельца;
    иначе ничего: более слабое правило по подстроке такую операцию тоже не объясняет."""
    found = explain(tx, others, owner_rules, confirmed, revoked, refused)
    learned = {f"owner_rule:{r.id}": r for r in owner_rules if r.source_ref}
    if found is None or found.rule not in learned:
        return found
    if not auto or not _applies(learned[found.rule], tx) or tx.id in refused:
        return None
    return Explained(found.explanation, auto_journal.BY_RULE, 1.0, found.rule)


_COLS = "t.id, t.account_id, t.at, t.amount, t.currency, t.counterparty_raw, t.description, t.op_type"
_KINDS = ", ".join(f"'{k}'" for k in POSTING_KINDS)
_BASE = ("FROM fin_transactions t JOIN fin_accounts a ON a.id = t.account_id WHERE a.provider_ref IN :refs"
         f" AND t.op_type IN ({_KINDS})")


_TODO = (f"NOT COALESCE(({OWNER_ANSWER}), false)"
         " AND NOT EXISTS (SELECT 1 FROM fin_explanations e WHERE e.tx_id = t.id)")


async def run_rules(refs: RefsProvider, limit: int = 100, confirmed: frozenset[frozenset[int]] = frozenset(),
                    run_id: str | None = None) -> int:
    """Правила по ещё не объяснённым проводкам личного контура. Возвращает число новых объяснений.

    `run_id` — метка прохода (по умолчанию новая): `rollback(run_id)` убирает только его строки. `refs` — функция, отдающая текущий контур (`dashboard…finance.scope.confirmed_refs`): читается в начале и
    заново перед каждой записью. `confirmed` — подтверждённые пары переводов (id операций); совпадение суммы и времени без подтверждения
    объяснением не становится. Контур проверяется до вызова правил: без `refs` ничего не читается.

    Правило из ответа с отметкой «и для следующих» с миграцией 139 пишется само (решение владельца 25.12, FIN-07):
    `explained_by='owner_rule'`, строка в журнале `auto_journal`, отмена владельцем `auto_journal.undo`, отзыв правила
    снимает всё записанное по нему. Условия — `_applies` и `auto_journal.allowed`. Без 139 ничего не пишется, Финансист
    предлагает. Операции, на которые владелец ответил сам, не читаются.

    Нет подходящего правила — строки нет: такая операция идёт дальше в `/context/transaction` и очередь.
    """
    run_id = run_id or uuid4().hex
    start = await refs()
    if not start:
        return 0
    owner_rules = await rules()
    if not owner_rules and not confirmed:
        return 0
    gone = await revoked()  # после действующих: отзыв между чтениями виден хотя бы в одном из них
    async with get_session() as s:
        columns = {"at": DateTime(timezone=True)}
        todo = (await s.execute(
            text(f"SELECT {_COLS} {_BASE} AND {_TODO}"
                 " ORDER BY t.at DESC LIMIT :limit").columns(**columns).bindparams(bindparam("refs", expanding=True)),
            {"refs": sorted(start), "limit": limit})).all()
        pool = (await s.execute(
            text(f"SELECT {_COLS} {_BASE} ORDER BY t.at DESC LIMIT :cap").columns(**columns)
            .bindparams(bindparam("refs", expanding=True)), {"refs": sorted(start), "cap": LOOKBACK_LIMIT})).all()
        auto = await auto_journal.ready(s)
        refused = await auto_journal.refused(s, [r.id for r in todo]) if auto else set()
    others = [_tx(r) for r in pool]
    created = 0
    for row in todo:
        found = _decide(_tx(row), others, owner_rules, confirmed, auto, refused, gone)
        if found and await _save(row.id, found, await refs(), run_id):  # контур перечитывается перед каждой записью
            created += 1
    return created


async def apply_rules_to(tx_id: int, refs: set[str], run_id: str | None = None) -> bool:
    """То же решение, что у `run_rules`, для одной операции при её разборе Финансистом: правило из ответа владельца
    записывается сразу, без вопроса и предложения. Переводы здесь не объясняются. True — запись создана."""
    if not refs:
        return False
    owner_rules = [r for r in await rules() if r.source_ref]
    if not owner_rules:
        return False
    gone = await revoked()
    async with get_session() as s:
        if not await auto_journal.ready(s):
            return False
        row = (await s.execute(
            text(f"SELECT {_COLS} {_BASE} AND t.id = :t AND {_TODO}")
            .columns(at=DateTime(timezone=True)).bindparams(bindparam("refs", expanding=True)),
            {"refs": sorted(refs), "t": tx_id})).first()
        if row is None:
            return False
        refused = await auto_journal.refused(s, [tx_id])
    found = _decide(_tx(row), [], owner_rules, frozenset(), True, refused, gone)
    return found is not None and await _save(tx_id, found, refs, run_id or uuid4().hex)


async def code_ready(tx_ids: list[int], refusal: str | None = None) -> bool:
    """Предварительная сверка `auto_journal.code_allowed` без блокировок: для выбора пути разбора."""
    async with get_session() as s:
        return await storage_available(s) and await auto_journal.code_allowed(s, tx_ids, refusal)


async def write_code(tx_ids: list[int], explanation: str, rule: str, refs: set[str], refusal: str | None = None) -> bool:
    """Код объясняет операцию сам (FIN-14): `explained_by='code'`, журнал и отмена те же, что у правил владельца.

    У перевода пишутся обе половины или ни одной. False — владелец успел решить иначе или счёт вышел из контура."""
    if not refs:
        return False
    ids, run_id = sorted(tx_ids), uuid4().hex
    async with get_session() as s:
        await auto_journal.lock_all(s, ids)
        if not await auto_journal.code_allowed(s, ids, refusal):
            return False
        for tx_id in ids:
            other = next((one for one in ids if one != tx_id), None)
            if not await _insert(s, tx_id, Explained(explanation, auto_journal.BY_CODE, 1.0, rule, other), refs, run_id):
                await s.rollback()
                return False
            await auto_journal.record(s, tx_id, rule, auto_journal.APPLIED, explanation, run_id)
        await s.commit()
    return True


async def owner_edit(tx_id: int, explanation: str) -> None:
    """Ручное объяснение владельца: заменяет автоматическое и больше не откатывается откатом прохода."""
    async with get_session() as s:
        if lock := row_lock(s):  # правка готовой строки объяснения сама операцию не блокирует
            await s.execute(text(f"SELECT id FROM fin_transactions WHERE id = :t{lock}"), {"t": tx_id})
        await s.execute(text(
            "INSERT INTO fin_explanations (tx_id, status, explanation, explained_by, confidence, edited_by_owner)"
            " VALUES (:t, 'explained', :e, 'owner', 1, true)"
            " ON CONFLICT (tx_id) DO UPDATE SET status = 'explained', explanation = EXCLUDED.explanation,"
            " explained_by = 'owner', rule = NULL, linked_tx_id = NULL, confidence = 1, run_id = NULL, edited_by_owner = true,"
            " explained_at = :at"), {"t": tx_id, "e": explanation, "at": utc_naive_now()})
        await s.commit()


async def rollback(run_id: str) -> int:
    """Откат прохода: убирает только строки этого `run_id`, которые владелец не правил руками.

    Правила владельца, ручные объяснения, строки других проходов и `fin_*` остаются. Записи по правилам из ответов
    отмечаются в журнале как отменённые: следующий проход их не повторит.
    """
    if not run_id:
        raise ValueError("run_id обязателен: откат всех объяснений не поддерживается")
    async with get_session() as s:
        gone = (await s.execute(text("DELETE FROM fin_explanations WHERE run_id = :r AND NOT edited_by_owner"
                                     " RETURNING tx_id, rule, explanation, explained_by"), {"r": run_id})).all()
        for row in gone:
            if row.explained_by in (auto_journal.BY_RULE, auto_journal.BY_CODE):
                await auto_journal.record(s, row.tx_id, row.rule, auto_journal.UNDONE, row.explanation, run_id)
        await s.commit()
    return len(gone)


async def owner_answer(tx_id: int) -> dict | None:
    """Ручной ответ владельца в самой операции (лента F6)."""
    async with get_session() as s:
        row = (await s.execute(text(
            f"SELECT t.status, t.explanation, t.explained_by FROM fin_transactions t WHERE t.id = :t AND {OWNER_ANSWER}"),
            {"t": tx_id})).first()
    return {**row._mapping, "rule": None} if row else None
