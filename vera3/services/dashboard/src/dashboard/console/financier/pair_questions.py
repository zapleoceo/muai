"""Операцию из предложенной пары перевода второй раз не спрашивают: она выходит из открытого вопроса.

Состав вопроса меняет новая ревизия, прежняя строка закрывается кодом (`REVISION`) и остаётся в истории. Её ключ
освобождается, поэтому об операции можно спросить снова. Пара принята: операция в вопрос не возвращается. Пары больше
нет, потому что владелец её отклонил или она перестала быть верной: операция возвращается, когда снова разобрана.
Вопросы по тексту банка ведёт `text_questions`.
"""
from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select, update
from vera_shared.finance import repo

from dashboard.console.financier import (
    backlog_answers,
    backlog_queue,
    backlog_reads,
    suggestion_groups,
    suggestions,
)
from dashboard.console.financier.journal import (
    columns,
    in_pairs,
    named_in,
    naming,
    offered,
)
from dashboard.console.financier.matching import account_group
from dashboard.console.financier.tables import CLOSED, REVISION, suggestions_table
from dashboard.console.financier.text_groups import PREFIX
from dashboard.console.studio_team import state as st

MOVED = "moved:"  # операции закрытого вопроса ещё могут вернуться
PAST = "past:"  # возвращать нечего, строка только для истории
Row = dict[str, Any]


async def _questions(*where: Any) -> list[Row]:
    t = suggestions_table.c
    async with st._use() as s:
        found = await s.execute(columns().where(t.kind == "question", *where).order_by(t.id))
        return [dict(row) for row in found.mappings()]


async def _opened() -> list[Row]:
    t = suggestions_table.c
    return await _questions(t.status == "open", ~t.key.startswith(PREFIX))


async def operations(refs: set[str], ids: Iterable[int]) -> dict[int, Row]:
    wanted = sorted(ids)
    found = [tx for named in (True, False) for tx in await backlog_reads.operations(refs, named=named, only=wanted)]
    return {tx["id"]: tx for tx in sorted(found, key=lambda tx: tx["id"])}


async def whole(refs: set[str], row: Row) -> dict[int, Row] | None:
    """Все операции строки. None: часть сейчас не видна, например счёт на время выпал из личного контура.

    Такую строку проход не меняет: скрытая операция не вошла бы в новую ревизию и потерялась."""
    named = named_in(row)
    found = await operations(refs, named)
    return found if found.keys() == named else None


async def askable(s: Any, tx_ids: Iterable[int], closing: Iterable[int] = ()) -> bool:
    """Останется ли для вопроса ключ, когда строки `closing` закроются. Иначе `ask` вернёт None."""
    t = suggestions_table.c
    wanted = {str(ident) for ident in tx_ids}
    taken = await s.scalars(select(t.key).where(t.kind == "question", t.key.in_(wanted), t.id.not_in(list(closing))))
    return bool(wanted.difference(taken))


async def ask(s: Any, payload: Row, tx_ids: list[int], now: datetime) -> str | None:
    """Новая ревизия вопроса. None: о каждой из операций уже есть свой вопрос."""
    t = suggestions_table.c
    taken = set(await s.scalars(select(t.key).where(t.kind == "question", t.key.in_([str(i) for i in tx_ids]))))
    first = next((i for i in tx_ids if str(i) not in taken), None)
    if first is None:
        return None
    await s.execute(suggestions._insert(s).values(
        kind="question", key=str(first), tx_id=first, payload=json.loads(json.dumps(payload, default=str)),
        status="open", created_at=now).on_conflict_do_nothing())
    return str(first)


async def revise(row: Row, found: dict[int, Row], moved: set[int], now: datetime, reason: str = "transfer") -> None:
    """Закрыть строку и, если остались операции `found`, спросить о них. Решение владельца не меняется."""
    t = suggestions_table.c
    async with st._use() as s:
        closed: Row = {"at": now.isoformat(), "reason": reason, "next": None,
                       "moved": sorted(moved)}
        if not (await s.execute(update(suggestions_table).where(t.id == row["id"], t.status == "open").values(
                key=f"{MOVED if moved else PAST}{row['id']}:{row['key']}", status="rejected", decided_by=REVISION,
                decided_at=now, payload={**row["payload"], "closed": closed}))).rowcount:
            return
        if found:
            similar = backlog_answers.summary(list(found.values()))
            closed["next"] = await ask(s, {**row["payload"], "similar": similar}, list(found), now)
            await s.execute(update(suggestions_table).where(t.id == row["id"]).values(
                payload={**row["payload"], "closed": closed}))


async def join(refs: set[str], similar: Row, kinds: tuple[str, ...] = ("question", "explanation")) -> tuple[bool, Row | None]:
    """Новая операция группы входит в открытую строку о группе (`suggestion_groups.widen_group`).

    Строка, которая видна не вся или называет операции другой группы, не меняется: новый состав вытеснил бы их.
    Ответ: вошла ли операция и операции группы, которых в таких строках нет."""
    async with st.atomic():
        kept: set[int] = set()
        for row in await naming(sorted(similar["tx_ids"])):
            if row["status"] == "open" and row["kind"] in kinds and row["tx_id"] is not None and "similar" in row["payload"]:
                found = await whole(refs, row)
                if found is None or len({account_group(tx) for tx in found.values()}) > 1:
                    kept |= named_in(row)
        if not kept:
            return await suggestion_groups.widen_group(similar, kinds), similar
        rest = backlog_answers.summary(list((await operations(refs, set(similar["tx_ids"]) - kept)).values()))
        return bool(rest) and await suggestion_groups.widen_group(rest, kinds), rest


async def close_single(tx_ids: list[int], now: datetime) -> None:
    """Вопросы о самих операциях закрываются сразу, общие сверяет проход очереди."""
    for row in await _questions(suggestions_table.c.status == "open", suggestions_table.c.tx_id.in_(tx_ids)):
        if "similar" not in row["payload"]:
            await revise(row, {}, named_in(row), now)


async def close_covered(tx_id: int, now: datetime) -> None:
    """Операция вошла в открытый вопрос или объяснение на всю группу: её прежний отдельный вопрос закрывается.

    Обе строки перечитаны под блокировкой. Группу успели закрыть или сузить либо владелец уже ответил об операции:
    отдельный вопрос остаётся."""
    t = suggestions_table.c
    async with st.atomic(), st._use() as s:
        ids = [row["id"] for row in await naming([tx_id]) if row["status"] == "open"]
        if len(ids) < 2:
            return
        found = await s.execute(columns().where(t.id.in_(ids), t.status == "open").order_by(t.id).with_for_update())
        rows = [dict(row) for row in found.mappings()]
        if (any(tx_id in (row["payload"].get("similar") or {}).get("tx_ids", ()) for row in rows)
                and not await repo.owner_answered(s, [tx_id], "id")):
            for row in rows:
                if row["kind"] == "question" and row["tx_id"] == tx_id and "similar" not in row["payload"]:
                    await revise(row, {}, named_in(row), now)


async def _release(refs: set[str], now: datetime) -> None:
    """Убрать операции из пар и те, на которые владелец ответил отдельно от группы (`settled_alone`)."""
    opened = await _opened()
    ids = sorted({ident for row in opened for ident in named_in(row)})
    held = await in_pairs(ids)
    alone = {ident for ident, tx in (await operations(refs, ids)).items()
             if backlog_answers.settled_alone(tx)}
    for row in opened:
        moved = named_in(row) & (held | alone if "similar" in row["payload"] else held)
        if not moved:
            continue
        found = await whole(refs, row)
        if found is not None:
            left = {ident: tx for ident, tx in found.items() if ident not in moved}
            await revise(row, left, moved, now, "transfer" if moved & held else "settled")


async def _covered(ids: list[int]) -> set[int]:
    """Об операции уже спрошено или решено: вопрос, принятое предложение либо открытое общее."""
    return {ident for row in await naming(ids) if row["kind"] == "question" or row["status"] == "accepted"
            or row["status"] == "open" and "similar" in row["payload"] for ident in named_in(row)}


async def _give_back(refs: set[str], row: Row, back: dict[int, Row], now: datetime) -> None:
    """Операции возвращаются в открытый вопрос, где остались их соседи, иначе вопрос задаётся снова."""
    home = next((one for one in await _opened() if "similar" in one["payload"] and named_in(one) & named_in(row)), None)
    if home and (found := await whole(refs, home)) is not None:
        await revise(home, dict(sorted((found | back).items())), set(), now, "revision")
        return
    payload = {k: v for k, v in row["payload"].items() if k != "closed"}
    if "similar" in payload:
        payload["similar"] = backlog_answers.summary(list(back.values()))
    async with st._use() as s:
        await ask(s, payload, list(back), now)


async def returning(tx_id: int) -> bool:
    """Вопрос об операции закрыла пара перевода, и он ещё вернётся прежним (`_return`): новый не нужен."""
    t = suggestions_table.c
    return any(row["status"] == CLOSED and tx_id in row["payload"]["closed"]["moved"]
               for row in await _questions(t.key.startswith(MOVED)))


async def _return(refs: set[str], version: str, now: datetime, paired: Iterable[int]) -> None:
    t = suggestions_table.c
    closed = [row for row in await _questions(t.key.startswith(MOVED)) if row["status"] == CLOSED]
    ids = sorted({ident for row in closed for ident in row["payload"]["closed"]["moved"]})
    if not ids:
        return
    found = await operations(refs, ids)
    due = set(await backlog_queue.due(refs, version, now, fresh=now.replace(tzinfo=UTC), limit=len(ids),
                                      paired=paired, only=ids))
    ready = {ident for ident, tx in found.items() if tx["outcome"] == "done" and ident not in due}
    waits = await in_pairs(ids, "open") | await offered(ids)
    for row in closed:
        moved = set(row["payload"]["closed"]["moved"])
        covered = await _covered(sorted(moved)) - waits  # пара или объяснение ещё открыты: решит владелец
        back = {ident: found[ident] for ident in sorted((moved & ready) - waits - covered)
                if not found[ident]["known"]}
        left = sorted(moved - covered - (ready - waits))
        if back:
            await _give_back(refs, row, back, now)
        if left != sorted(moved):
            payload = {**row["payload"], "closed": {**row["payload"]["closed"], "moved": left}}
            async with st._use() as s:
                await s.execute(update(suggestions_table).where(t.id == row["id"]).values(
                    payload=payload, key=row["key"] if left else PAST + row["key"].removeprefix(MOVED)))


async def refresh(refs: set[str], version: str, now: datetime, paired: Iterable[int] = ()) -> None:
    """Сверить открытые вопросы с парами. Повтор без перемен ничего не пишет."""
    if refs:
        async with st.atomic():  # как в `text_questions.refresh`: два прохода не вернут операцию дважды
            await _release(refs, now)
            await _return(refs, version, now, paired)
