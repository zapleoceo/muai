"""Проверяем готовые результаты триажа. Задержавшиеся и повторно доставленные события не теряются."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from uuid import uuid4

from vera_shared.llm.client import LLMJobPending
from vera_shared.timeutil import utc_naive_now

from dashboard.console.inbox import context, dispatch, repo
from dashboard.console.inbox.policy import Row, visible, work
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
                                                "detail": "Разбираю входящие" if enabled else "Автопостановка выключена"})


async def _reserve() -> Row | None:
    async with st.atomic():
        cfg = await st.find("inbox", "config")
        if not cfg or not cfg.get("enabled") or cfg.get("until", "") > st.clock():
            return None
        until = (utc_naive_now() + timedelta(minutes=4)).isoformat()
        return await st.put("inbox", "config", {**cfg, "lock": uuid4().hex, "until": until})


async def _candidates(cfg: Row) -> list[Row]:
    since = datetime.fromisoformat(cfg["since"])
    pool = await repo.events(since=since, dispatch=True)
    chats = await repo.work_chats()
    rows = [r for r in pool if visible(r) and not work(r, chats)]
    linked = await repo.existing([r["id"] for r in rows])
    for ident in linked:
        await dispatch.enqueue(ident)
    rows = [r for r in rows if r["id"] not in linked]
    cfg["pending"] = len(rows)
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
        rows = await _candidates(cfg)
        if rows:
            cfg["ids"] = [r["id"] for r in rows]
            await dispatch.process(rows, cfg.get("job"), cfg["lock"])
            cfg["pending"] -= len(rows)
            delay = 2
        cfg["detail"] = (f"Осталось разобрать {cfg['pending']} · контроль {dispatch.PM}"
                         if cfg["pending"] else f"Разбор включён · контроль {dispatch.PM}")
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
            cfg.pop("until", None)
            cfg.pop("lock", None)
            await st.put("inbox", "config", {**cfg, "checked": st.clock()})
    return delay


async def loop() -> None:
    while True:
        try:
            delay = await tick()
        except Exception as exc:
            log.warning("inbox poll: %s", type(exc).__name__)
            delay = 60
        await asyncio.sleep(delay)
