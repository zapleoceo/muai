"""Проверяем готовые результаты триажа. Задержавшиеся и повторно доставленные события не теряются."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from uuid import uuid4

from vera_shared.llm.client import LLMJobPending
from vera_shared.timeutil import utc_naive_now

from dashboard.console.inbox import (
    ci,
    context,
    dispatch,
    echo,
    payments,
    repo,
    selection,
)
from dashboard.console.inbox.policy import Row, classify, signals, visible, work
from dashboard.console.studio_team import state as st

log = logging.getLogger(__name__)
BATCH = 20


async def configure(enabled: bool, days: int = 7) -> Row:
    async with st.atomic():
        old = await st.find("inbox", "config") or {}
        if old.get("enabled") == enabled:
            return old
        since = old.get("since") or (utc_naive_now() - timedelta(days=days)).isoformat()
        return await st.put("inbox", "config", {"enabled": enabled, "since": since,
                                                "fast_dispatch": old.get("fast_dispatch", False),
                                                "fast_since": old.get("fast_since"),
                                                "fast_paused": old.get("fast_paused", False),
                                                "unified_since": old.get("unified_since") or utc_naive_now().isoformat(),
                                                "detail": "Разбираю входящие" if enabled else "Автопостановка выключена"})


async def _reserve() -> Row | None:
    async with st.atomic():
        cfg = await st.find("inbox", "config")
        if not cfg or not cfg.get("enabled") or cfg.get("until", "") > st.clock():
            return None
        until = (utc_naive_now() + timedelta(minutes=4)).isoformat()
        # Не запускать новый разбор старого архива при первом развёртывании.
        cfg.setdefault("unified_since", utc_naive_now().isoformat())
        return await st.put("inbox", "config", {**cfg, "lock": uuid4().hex, "until": until})


async def _candidates(cfg: Row, chats: set[str], notices: list[Row]) -> list[Row]:
    since = datetime.fromisoformat(cfg["since"])
    pool = await repo.events(since=since, dispatch=True, unified_since=datetime.fromisoformat(cfg["unified_since"]))
    personal = [r for r in reversed(pool) if visible(r) and not work(r, chats)]
    linked = await repo.existing([r["id"] for r in personal])
    rows = []
    waiting = 0
    for row in personal:
        ident = row["id"]
        if ident in linked:
            await dispatch.save_decision(ident, "action", "Уже есть карточка источника", linked[ident])
        elif (own := await echo.own_echo(row)) is not None:
            if own == "echo":
                # Наш же отчёт вернулся входящим: карточку не открываем, журнал доставки не трогаем.
                await dispatch.save_decision(ident, "memory", "Собственное отправленное сообщение · "
                                             "отчёт Офиса, карточка не создаётся")
            else:
                waiting += 1  # отправка идёт, квитанции ещё нет: решим на следующем проходе
        elif ci.ci_notice(row):
            result = await ci.ci_result(row)
            if result["decision"] == "pending":
                if not row["receipt"]:
                    await repo.pending_ci(ident, {**result, "at": st.clock()})
                waiting += 1
            else:
                await dispatch.save_decision(ident, **result)
        elif payments.payment_notice(row):
            notices.append(row)
        elif ((row["triage"] or {}).get("needs_action") is True or row["nature"] == "my_intent"
              or (row["source"] == "vera_chat" and (row["meta"] or {}).get("private") is True)
              or any(s.get("type") == "task" for s in signals(row))):
            rows.append(row)
        else:
            label, reason = classify({**row, "receipt": None}, chats)
            await dispatch.save_decision(ident, label, reason)
    cfg["pending"] = len(rows) + waiting
    if cfg.get("ids"):
        by_id = {r["id"]: r for r in rows}
        if all(n in by_id for n in cfg["ids"]):
            return [by_id[n] for n in cfg["ids"]]
        cfg.pop("job", None)
    # Соседние сообщения одного диалога попадают в одну группу при разборе истории.
    first = {}
    for i, row in enumerate(rows):
        first.setdefault(context.thread(row), i)
    return sorted(rows, key=lambda row: first[context.thread(row)])[:cfg.get("batch", BATCH)]


async def tick() -> int:
    cfg = await _reserve()
    if not cfg:
        return 30
    delay = 30
    try:
        notices: list[Row] = []
        chats = await repo.work_chats()
        rows = await _candidates(cfg, chats, notices)
        if rows:
            cfg["ids"] = [r["id"] for r in rows]
            await dispatch.process(rows, cfg.get("job"), cfg["lock"])
            cfg["pending"] -= len(rows)
            delay = 2
        for row in notices:
            if (await st.find("inbox", "config") or {}).get("lock") != cfg["lock"]:
                return 30
            await dispatch.save_decision(row["id"], **await payments.reconcile_payment(row, chats))
        cfg["detail"] = (f"Осталось разобрать {cfg['pending']} · контроль {selection.PM}"
                         if cfg["pending"] else f"Разбор включён · контроль {selection.PM}")
        for key in ("job", "ids", "batch", "error"):
            cfg.pop(key, None)
    except LLMJobPending as exc:
        cfg.update(job=exc.job_id, detail="Диспетчер ждёт результат от Брокера")
    except Exception as exc:
        cfg.pop("job", None)
        cfg.pop("ids", None)
        cfg.update(error=type(exc).__name__, detail="Повтор разбора через минуту · входящие сохранены",
                   batch=max(1, cfg.get("batch", BATCH) // 2))
        log.warning("inbox dispatch: %s", type(exc).__name__)
        delay = 60
    async with st.atomic():
        latest = await st.find("inbox", "config")
        if latest and latest.get("lock") == cfg.get("lock"):
            for key in ("fast_dispatch", "fast_paused", "fast_since"):
                if key in latest:
                    cfg[key] = latest[key]
            cfg.pop("until", None)
            cfg.pop("lock", None)
            await st.put("inbox", "config", {**cfg, "checked": st.clock()})
    return delay


async def _legacy() -> None:
    while True:
        try:
            delay = await tick()
        except Exception as exc:
            log.warning("inbox poll: %s", type(exc).__name__)
            delay = 60
        await asyncio.sleep(delay)


async def loop() -> None:
    from dashboard.console.inbox.server import serve

    async with asyncio.TaskGroup() as group:
        group.create_task(serve())
        group.create_task(_legacy())
