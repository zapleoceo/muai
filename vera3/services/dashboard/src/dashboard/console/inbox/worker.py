"""Проверяем готовые результаты триажа. Задержавшиеся и повторно доставленные события не теряются."""
from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, timedelta
from uuid import uuid4

from vera_shared.inbox import live_dispatcher
from vera_shared.inbox.policy import load_policy
from vera_shared.llm.client import LLMJobPending
from vera_shared.timeutil import utc_naive_now

from dashboard.console.inbox import (
    ci,
    context,
    dispatch,
    jobs,
    markers,
    mirror,
    repo,
    security,
    selection,
)
from dashboard.console.inbox import (
    routing_gate as gate,
)
from dashboard.console.inbox.policy import (
    VERANDA_REASON,
    Row,
    veranda_mail,
    visible,
    work,
)
from dashboard.console.inbox.project_sources import (
    is_veranda_sepay,
    known_inbox_project,
)
from dashboard.console.inbox.triage_mode import unified
from dashboard.console.studio_team import state as st

log = logging.getLogger(__name__)
BATCH = 20
OFF = frozenset({"off", "0", "false", "no"})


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
        await jobs.ensure_cutover()
        cfg = await st.find("inbox", "config")
        if not cfg or not cfg.get("enabled") or cfg.get("until", "") > st.clock():
            return None
        until = (utc_naive_now() + timedelta(minutes=4)).isoformat()
        # Не запускать новый разбор старого архива при первом развёртывании.
        cfg.setdefault("unified_since", utc_naive_now().isoformat())
        return await st.put("inbox", "config", {**cfg, "lock": uuid4().hex, "until": until})


async def _candidates(cfg: Row, chats: set[str], *, specialists_only: bool = False) -> list[Row]:
    since = datetime.fromisoformat(cfg["since"])
    pool = await repo.events(since=since, dispatch=True, unified_since=datetime.fromisoformat(cfg["unified_since"]),
                             specialists_only=specialists_only)
    boundary = (await st.find("inbox", "recovery") or {}).get("since")
    personal = [r for r in reversed(pool) if visible(r) and not work(r, chats)
                and (not boundary or r["received_at"] >= datetime.fromisoformat(boundary)
                     or (r.get("receipt") or {}).get("clarification"))]
    linked = await repo.existing([r["id"] for r in personal])
    rows = []
    waiting = 0
    for row in personal:
        ident = row["id"]
        if veranda_mail(row):
            facts: Row = {"project": "veranda", "project_rule": "veranda_mail", "save": True, "reaction": "memory"}
            await security.annotate(row, facts, budget=security.HINT_SECONDS)
            await dispatch.save_decision(ident, "memory", VERANDA_REASON, **await gate.stamped(row, facts))
        elif ident in linked:
            await dispatch.save_decision(ident, "action", "Уже есть карточка источника", linked[ident],
                                         **await gate.stamped(row, {}))
        elif markers.own_service_notice(row):
            await dispatch.save_decision(ident, "memory", "Служебное уведомление Веры", reaction="notice",
                                         **await gate.stamped(row, {}))
        elif is_veranda_sepay(row):
            await dispatch.save_decision(ident, "memory", "Veranda · штатное уведомление SePay об оплате",
                                         reaction="notice", project="veranda",
                                         policy=(await load_policy("veranda", "dispatcher")).receipt)
        elif ci.ci_notice(row):
            result = await ci.ci_result(row)
            if result["decision"] == "pending":
                if not row["receipt"]:
                    await repo.pending_ci(ident, {**result, "at": st.clock()})
                waiting += 1
            else:
                await dispatch.save_decision(ident, **await gate.stamped(row, result))
        else:
            # Каждое входящее читает агент-диспетчер и сам решает, что с ним делать.
            rows.append(row)
    cfg["pending"] = len(rows) + waiting
    if cfg.get("ids"):
        by_id = {r["id"]: r for r in rows}
        if all(n in by_id for n in cfg["ids"]):
            resume = [by_id[n] for n in cfg["ids"]]
            projects = {known_inbox_project(row) for row in resume}
            if len(projects) == 1 and (not cfg.get("job") or projects == {cfg.get("job_project")}):
                return resume
        cfg.pop("job", None)
        cfg.pop("job_project", None)
    if not rows:
        return []
    # Соседние сообщения одного диалога попадают в одну группу при разборе истории.
    first = {}
    for i, row in enumerate(rows):
        first.setdefault(context.thread(row), i)
    ordered = sorted(rows, key=lambda row: first[context.thread(row)])
    project = known_inbox_project(ordered[0])
    return [row for row in ordered if known_inbox_project(row) == project][:cfg.get("batch", BATCH)]


async def tick(*, specialists_only: bool = False) -> int:
    cfg = await _reserve()
    if not cfg:
        return 30
    delay = 30
    rows: list[Row] = []
    try:
        chats = await repo.work_chats()
        rows = await _candidates(cfg, chats, specialists_only=specialists_only)
        if rows:
            # A remembered project or changed rules may split an old thread batch.
            for row in rows:
                row["_review"] = await gate.prepare(row)
            version = rows[0]["_policy"].receipt
            rows = [row for row in rows if row["_policy"].receipt == version]
            if cfg.get("job") and (version != cfg.get("job_policy") or cfg.get("ids") != [r["id"] for r in rows]):
                cfg.pop("job", None)
            cfg["ids"] = [r["id"] for r in rows]
            await dispatch.process(rows, cfg.get("job"), cfg["lock"])
            cfg["pending"] -= len(rows)
            delay = 2
        cfg["detail"] = (f"Осталось разобрать {cfg['pending']} · контроль {selection.PM}"
                         if cfg["pending"] else f"Разбор включён · контроль {selection.PM}")
        for key in ("job", "job_project", "job_policy", "ids", "batch", "error"):
            cfg.pop(key, None)
    except LLMJobPending as exc:
        project = known_inbox_project(rows[0]) if rows else None
        cfg.update(job=exc.job_id, job_project=project, job_policy=rows[0]["_policy"].receipt,
                   detail="Диспетчер ждёт результат от Брокера")
    except Exception as exc:
        cfg.pop("job", None)
        cfg.pop("job_project", None)
        cfg.pop("ids", None)
        cfg.update(error=type(exc).__name__, detail="Повтор разбора через минуту · входящие сохранены",
                   batch=max(1, cfg.get("batch", BATCH) // 2))
        log.warning("inbox dispatch: %s", type(exc).__name__)
        delay = 60
        # Входящее не пропадает: до ответа агента оно видно во Входящих как ожидающее разбора.
        for row in rows:
            async with st.atomic():
                if await dispatch.legacy_owns_event(row["id"], cfg["lock"]):
                    await dispatch.save_decision(row["id"], "pending", "Агент-диспетчер недоступен · повтор разбора через минуту")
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
            delay = await tick(specialists_only=await live_dispatcher.active())
        except Exception as exc:
            log.warning("inbox poll: %s", type(exc).__name__)
            delay = 60
        await asyncio.sleep(delay)


async def _watch() -> None:
    """Keeps the pulse of the fallback and compares the mirror with inbox_items. Decides nothing."""
    compared = None
    while True:
        try:
            await mirror.pulse()
            now = utc_naive_now()
            if compared is None or now - compared >= mirror.EVERY:
                compared = now
                await mirror.compare()
        except Exception as exc:
            log.warning("inbox watch: %s", type(exc).__name__)
        await asyncio.sleep(30)


async def loop() -> None:
    from dashboard.console.inbox.server import serve

    async with asyncio.TaskGroup() as group:
        group.create_task(serve())
        if unified():
            group.create_task(_watch())
        elif os.environ.get("INBOX_LEGACY_TICK", "on").lower() not in OFF:
            group.create_task(_legacy())
