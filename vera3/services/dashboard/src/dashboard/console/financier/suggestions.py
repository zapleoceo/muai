"""Предложения Финансиста владельцу и память о разобранном (миграция 108).

Финансист денежных фактов не пишет: ни оплату платежа плана, ни связь с чеком, ни объяснение.
Он предлагает; применяет владелец. Отклонённое (`reject`) помнится по (kind, key) и не создаётся снова.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from vera_shared.db.engine import get_session
from vera_shared.finance import auto_journal
from vera_shared.timeutil import utc_naive_now

from dashboard.console.financier.deps import Unavailable, has_table
from dashboard.console.financier.journal import naming
from dashboard.console.financier.tables import (
    refused_by_owner,
    seen_table,
    suggestions_table,
)
from dashboard.console.studio_team import state as st

KINDS = ("plan_paid", "event_link", "explanation", "obligation", "question")
MAX_ATTEMPTS = 3
RETRY_AFTER = timedelta(hours=24)
NO_JOURNAL = Unavailable("F8", "миграция 108 не накатана")


def fingerprint(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts, default=str, sort_keys=True).encode()).hexdigest()[:32]


def _insert(s: Any) -> Any:
    return (pg_insert if s.bind.dialect.name == "postgresql" else sqlite_insert)(suggestions_table)


async def suggest(kind: str, key: str, payload: dict[str, Any], *, tx_id: int | None = None,
                  target_id: int | None = None, confidence: float | None = None) -> bool | Unavailable:
    """True — новое предложение. Повтор, отклонённое владельцем и занятые операция/платёж/чек — False."""
    if kind not in KINDS:
        raise ValueError(f"неизвестный вид предложения {kind!r}")
    if not await has_table("financier_suggestions"):
        return NO_JOURNAL
    async with st._use() as s:
        stmt = _insert(s).values(kind=kind, key=key[:200], tx_id=tx_id, target_id=target_id,
                                 payload=json.loads(json.dumps(payload, default=str)),
                                 confidence=confidence, status="open", created_at=utc_naive_now())
        result = await s.execute(stmt.on_conflict_do_nothing())
    return bool(result.rowcount)


async def available(kind: str, key: str, *, tx_id: int | None = None, target_id: int | None = None,
                    **_: Any) -> bool | Unavailable:
    """Примет ли хранилище такое предложение сейчас. Те же условия, что у `suggest` и `ask_owner`."""
    if not await has_table("financier_suggestions"):
        return NO_JOURNAL
    t = suggestions_table.c
    taken = (t.kind == kind) & (t.key == key[:200])
    if kind == "question":
        taken &= t.status != "open"
    elif kind == "plan_paid":
        taken |= (t.kind == kind) & (t.status != "rejected") & ((t.tx_id == tx_id) | (t.target_id == target_id))
    async with st._use() as s:
        return (await s.execute(select(t.id).where(taken).limit(1))).first() is None


async def spoken_for(kind: str, tx_id: int | None) -> bool:
    """Об операции уже открыто объяснение, а предлагается вопрос, или наоборот, либо она уже в общем вопросе.

    Предложение по тексту банка (`bank:`) не считается: его и вопрос рядом сверяет `bank_offers`, снять могут и его."""
    if kind not in ("question", "explanation") or tx_id is None:
        return False
    return any(row["kind"] != kind or row["key"] != str(tx_id) and "similar" in row["payload"]
               for row in await naming([tx_id]) if row["status"] == "open" and row["kind"] in ("question", "explanation")
               and not row["key"].startswith("bank:"))


async def apply(write: dict[str, Any]) -> None:
    """Сохранить предложение, которое модель выбрала во время разбора."""
    if await spoken_for(write["kind"], write.get("tx_id")):
        return
    if write["kind"] == "question":
        await ask_owner(write["tx_id"], write["payload"])
    else:
        await suggest(**write)


class Changed(LookupError):
    """Решение относилось бы не к тому, что владелец прочитал."""


def content_mark(row: dict[str, Any]) -> str:
    """Отпечаток всего, что владелец видит в предложении: о чём оно и что в нём сказано."""
    return fingerprint(*(row[name] for name in ("kind", "key", "tx_id", "target_id", "payload")))


async def reject(suggestion_id: int, by: str = "owner", *, seen: str | None = None,
                 check: Callable[[dict[str, Any]], Awaitable[None]] | None = None) -> bool | Unavailable:
    """Решение владельца «нет»: строка остаётся с `rejected`, поэтому её не предложат снова.

    `check` и сверка с `seen` (`content_mark` прочитанного) идут под блокировкой строки: ошибка — строка открыта."""
    if not await has_table("financier_suggestions"):
        return NO_JOURNAL
    t = suggestions_table.c
    async with get_session() as s:
        row = (await s.execute(select(suggestions_table).where(
            t.id == suggestion_id, t.status == "open").with_for_update())).mappings().first()
        if row is None:
            return False
        if check is not None:
            await check(dict(row))
        if seen is not None and content_mark(dict(row)) != seen:
            raise Changed(suggestion_id)
        await s.execute(update(suggestions_table).where(t.id == suggestion_id).values(
            status="rejected", decided_at=utc_naive_now(), decided_by=by[:64]))
        if row["key"].startswith(RULE_PREFIX):  # проход F5 мог записать правило, пока предложение было открыто
            await auto_journal.undo_in(s, row["tx_id"])
        elif row["key"].startswith((auto_journal.TRANSFER, "bank:")):  # или сам код
            named = row["payload"].get("tx_ids") or (row["payload"].get("similar") or {}).get("tx_ids", [])
            await auto_journal.lock_all(s, named)
            for tx_id in named:
                await auto_journal.undo_in(s, tx_id, by=(auto_journal.BY_CODE,))
        await s.commit()
    return True


async def ask_owner(tx_id: int, payload: dict[str, Any]) -> bool | Unavailable:
    """Keep one open question per transaction and preserve owner decisions."""
    if not await has_table("financier_suggestions"):
        return NO_JOURNAL
    async with st._use() as s:
        stmt = _insert(s).values(kind="question", key=str(tx_id), tx_id=tx_id, payload=payload,
                                 status="open", created_at=utc_naive_now())
        result = await s.execute(stmt.on_conflict_do_update(
            index_elements=["kind", "key"], set_={"payload": stmt.excluded.payload},
            where=suggestions_table.c.status == "open"))
        return bool(result.rowcount)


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
    if not await has_table("financier_suggestions"):
        return widened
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
    return f"{group}:{fingerprint(explanation)}"


async def withdraw(kind: str, key: str) -> bool:
    """Снять одно открытое предложение. Решённое владельцем не меняется."""
    t = suggestions_table.c
    async with st._use() as s:
        return bool((await s.execute(delete(suggestions_table).where(
            t.kind == kind, t.key == key, t.status == "open"))).rowcount)


async def rejections(keys: list[str]) -> dict[str, datetime]:
    """Какие из общих предложений владелец отклонил и когда."""
    if not keys or not await has_table("financier_suggestions"):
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
    if not await has_table("financier_suggestions"):
        return False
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
            stmt = _insert(s).values(kind="explanation", key=key, payload=payload, status="open",
                                     created_at=utc_naive_now())
            await s.execute(stmt.on_conflict_do_update(
                index_elements=["kind", "key"], set_={"payload": stmt.excluded.payload}, where=t.status == "open"))
    return bool(stale)


RULE_PREFIX = "owner_rule:"


async def rule_offer(tx_id: int, rule: dict[str, Any] | None) -> bool:
    """Операцию объясняет правило из ответа владельца — одно открытое предложение `explanation` со ссылкой на ответ.

    Ключ `owner_rule:<правило>:<операция>`: повтор ничего не добавляет, отклонённое не возвращается. Правило
    сменилось или отозвано — прежнее открытое предложение этой операции снимается. Решённые не меняются.
    True — создано новое.
    """
    if not await has_table("financier_suggestions"):
        return False
    t = suggestions_table.c
    key = f"{RULE_PREFIX}{rule['rule_id']}:{tx_id}" if rule and rule.get("source_ref") else ""
    async with st._use() as s:  # внутри записи движка — в той же транзакции, что и отметка разбора
        await s.execute(delete(suggestions_table).where(
            t.kind == "explanation", t.tx_id == tx_id, t.status == "open", t.key.startswith(RULE_PREFIX, autoescape=True),
            t.key != key))
        made = False
        if key:
            payload = json.loads(json.dumps({
                "explanation": rule["explanation"], "source": "owner_rule", "rule_id": rule["rule_id"],
                "version": rule["version"], "answer": rule["source_ref"], "answered_at": rule["answered_at"]},
                default=str))
            result = await s.execute(_insert(s).values(
                kind="explanation", key=key, tx_id=tx_id, payload=payload, confidence=1.0, status="open",
                created_at=utc_naive_now()).on_conflict_do_nothing())
            made = bool(result.rowcount)
    return made


async def remember_receipts(tx_id: int, event_ids: set[int], print_: str) -> None:
    if not event_ids or not await has_table("financier_seen"):
        return
    async with st._use() as s:
        factory = pg_insert if s.bind.dialect.name == "postgresql" else sqlite_insert
        stmt = factory(seen_table).values([
            {"subject": f"receipt:{tx_id}:{event_id}", "fingerprint": print_, "outcome": "done",
             "updated_at": utc_naive_now()} for event_id in sorted(event_ids)
        ])
        await s.execute(stmt.on_conflict_do_nothing(index_elements=["subject"]))


async def open_list(limit: int = 100) -> list[dict[str, Any]] | Unavailable:
    if not await has_table("financier_suggestions"):
        return NO_JOURNAL
    async with get_session() as s:
        rows = await s.execute(select(suggestions_table).where(suggestions_table.c.status == "open")
                               .order_by(suggestions_table.c.id.desc()).limit(limit))
        return [dict(r) for r in rows.mappings()]


async def open_with(kind: str, prefix: str, *, after: int, limit: int) -> list[dict[str, Any]]:
    """Открытые предложения вида, чей ключ начинается с `prefix`, от старых к новым, после номера `after`."""
    t = suggestions_table.c
    async with get_session() as s:
        found = await s.execute(select(suggestions_table).where(
            t.status == "open", t.kind == kind, t.key.startswith(prefix), t.id > after).order_by(t.id).limit(limit))
        return [dict(r) for r in found.mappings()]


async def reviewed_by_code(subjects: list[str]) -> list[str]:
    """Что из перечисленного разобрано без модели: снова разобрать это ничего не стоит и ничего не теряет."""
    t = seen_table.c
    async with st._use() as s:
        return list((await s.execute(select(t.subject).where(
            t.subject.in_(subjects), t.outcome == "done", t.fingerprint.startswith("d:")))).scalars())


async def count(kind: str | None = None) -> int:
    found = await open_list(1000)
    return 0 if isinstance(found, Unavailable) else sum(1 for r in found if kind in (None, r["kind"]))


async def seen(subject: str) -> dict[str, Any] | None:
    if not await has_table("financier_seen"):
        return None
    async with st._use() as s:
        row = (await s.execute(select(seen_table).where(seen_table.c.subject == subject))).mappings().first()
    return dict(row) if row else None


async def seen_at(subjects: list[str]) -> dict[str, datetime]:
    """Когда разобрано каждое из перечисленного."""
    if not subjects or not await has_table("financier_seen"):
        return {}
    t = seen_table.c
    async with get_session() as s:
        return dict((await s.execute(select(t.subject, t.updated_at).where(
            t.subject.in_(subjects), t.outcome == "done"))).all())


async def failure_subject(tx_id: int) -> str:
    """Где считаются сбои: сбой повторного разбора не стирает прежний подтверждённый результат."""
    memory = await seen(f"tx:{tx_id}")
    return f"retry:tx:{tx_id}" if memory and memory["outcome"] == "done" else f"tx:{tx_id}"


async def settled_before(subjects: list[str], moment: datetime) -> list[str]:
    """Что из перечисленного разобрано раньше указанного времени."""
    if not await has_table("financier_seen"):
        return []
    t = seen_table.c
    async with get_session() as s:
        return list((await s.execute(select(t.subject).where(
            t.subject.in_(subjects), t.outcome == "done", t.updated_at < moment))).scalars())


async def forget(subjects: list[str]) -> None:
    """Вернуть в очередь: отметки разбора нет, операция снова новая."""
    if subjects:
        async with st._use() as s:
            await s.execute(delete(seen_table).where(seen_table.c.subject.in_(subjects)))


def _core(print_: str) -> str:
    # Перед отпечатком может стоять отметка способа разбора (`d:` или `m<версия правил>:`), вход она не меняет.
    return print_.rsplit(":", 1)[-1]


def settled(memory: dict[str, Any] | None, print_: str) -> bool:
    """Разбирать снова не нужно: тот же вход уже разобран, или сбоев с ним больше предела."""
    if memory is None or _core(memory["fingerprint"]) != _core(print_):
        return False
    return memory["outcome"] == "done" or memory["attempts"] >= MAX_ATTEMPTS


async def remember(subject: str, print_: str, outcome: str, *, at: datetime | None = None) -> None:
    """`at` — начало разбора: сведения, пришедшие во время него, остаются поводом для пересмотра."""
    if not await has_table("financier_seen"):
        return
    before = await seen(subject)
    attempts = 0 if outcome == "done" else (before["attempts"] if before and before["fingerprint"] == print_ else 0) + 1
    values = {"fingerprint": print_, "attempts": attempts, "outcome": outcome,
              "updated_at": at or utc_naive_now()}
    async with st._use() as s:
        if before is None:
            await s.execute(insert(seen_table).values(subject=subject, **values))
        else:
            await s.execute(update(seen_table).where(seen_table.c.subject == subject).values(**values))
