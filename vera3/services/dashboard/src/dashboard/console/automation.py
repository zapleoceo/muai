"""Единый центр автоматизации: один перечень правил «по времени» и «по событию» и одно управление ими.

Нового диспетчера здесь нет. Правила остаются там, где их исполняет штатное ядро:
обязанности отдела (`dep_duty`, запуск `routing.due` и слушатель событий) и процессы Студии (`plan`, запуск
`scheduler.due`). Модуль собирает их в общий вид, включает/ставит на паузу/правит через те же функции и записи
(та же ревизия `rev`, те же проверки), запускает пробу и показывает общий журнал. Циклы Пульта, службы,
внешние правила DOT/Duet и подписки MCP показаны только для чтения: переключателей, которых нет, не рисуется.
"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import Field
from sqlalchemy import select
from vera_shared import flags, media_requeue
from vera_shared.control import get_control
from vera_shared.db.engine import get_session
from vera_shared.db.models_room_events import RoomEventSubscriptionRow
from vera_shared.timeutil import parse_iso_naive, utc_naive_now

from dashboard import watchdog_loop
from dashboard.console import session
from dashboard.console.actions import require_same_origin
from dashboard.console.agents_dispatcher import dispatcher_runtime
from dashboard.console.department import api as department
from dashboard.console.department import listener, routing, store
from dashboard.console.finance import bybit_worker, mono_sync
from dashboard.console.finance import service as finance_service
from dashboard.console.financier import flag as financier_flag
from dashboard.console.studio_team import api as studio
from dashboard.console.studio_team import engine, plans, schedule, scheduler
from dashboard.console.studio_team import state as st

router = APIRouter(prefix="/console/api/automation", dependencies=[Depends(session.require_console)])
WRITE = [Depends(require_same_origin)]
Key = Annotated[str, Path(pattern=r"^[a-zA-Z0-9_-]{1,128}$")]
Row = dict[str, Any]
LOOPS = {  # имя цикла в `background.specs` → (название, где взять частоту)
    "room-watchdog": ("Сторож задач Room", watchdog_loop.INTERVAL_S),
    "prompt-nightly": ("Ночной разбор правил агентов", None),
    "office-telemetry": ("Телеметрия Офиса", None),
    "inbox-worker": ("Разбор входящих", None),
    "finance-inbox": ("Финансовые входящие", None),
    "studio-worker": ("Исполнитель Студии: расписания, обязанности, события", scheduler.INTERVAL_S),
    "finance-bybit": ("Финансы: Bybit", None),
    "finance-bybit-ledger": ("Финансы: книга Bybit", bybit_worker.LEDGER_EVERY),
    "finance-mono": ("Финансы: Monobank", mono_sync.INTERVAL),
    "finance-fx": ("Финансы: курсы", None),
    "finance-poster": ("Финансы: Poster", None),
    "financier": ("Финансист", None),
}
#: Циклы других служб и внешние правила. Значения взяты из кода и docs, живой проверки у Пульта нет.
SERVICES = [
    ("service:mcp-events", "Доставка событий MCP подписчикам", 5, "vera3/services/mcp/src/vera_mcp/events_loop.py", "docs/mcp-events.md"),
    ("service:mcp-code-review", "Проверка кода Офисом через MCP", 3600,
     "vera3/services/mcp/src/vera_mcp/qa_worker.py",
     "по границе часа UTC; срочные сдачи могут разбудить цикл раньше; новые сдачи могут идти в ОТК Пульта"),
    ("service:gmail-poll", "Опрос почтовых ящиков Gmail", 10, "vera3/services/ingestor-gmail/src/ingestor_gmail/mailbox_poll.py", "GMAIL_POLL_S"),
    ("service:slack-poll", "Опрос Slack", 300, "vera3/services/ingestor-slack/src/ingestor_slack/poller.py", "SLACK_POLL_S"),
    ("service:claude-session-worker", "Разбор очереди сессий Claude Code", 30,
     "vera3/services/gateway/src/gateway/claude_session_worker.py", "пауза при отсутствии работы; при лимите действует отдельная отсрочка"),
    ("service:telegram-react", "Реакции Telegram-бота", 5, "vera3/services/bot-telegram/src/bot_telegram/react_loop.py", ""),
    ("service:voice-worker", "Обработка голосовых поручений", 2,
     "vera3/services/bot-telegram/src/bot_telegram/voice_worker.py", "при настроенном владельце, пауза при отсутствии работы"),
    ("service:office-questions", "Доставка вопросов Офиса владельцу", 10,
     "vera3/services/bot-telegram/src/bot_telegram/office_questions.py",
     "при настроенном владельце; 10 с без подходящего вопроса, 1 с после обработки кандидата"),
    ("service:voice-dispatch", "Передача голосовых поручений и задач Веранды", 2,
     "vera3/services/bot-telegram/src/bot_telegram/dispatcher.py", "ограниченная очередь при настроенном владельце"),
    ("service:office-dispatch-shadow", "Теневой подбор исполнителей Офиса", 1,
     "vera3/shared/vera_shared/office/dispatch/live.py", "только при OFFICE_DISPATCH=shadow"),
    ("service:office-broker", "Исполнение поручений Офиса через Брокер", 2,
     "vera3/services/bot-telegram/src/bot_telegram/office_broker.py",
     "при OFFICE_DISPATCH=shadow и настроенном исполнителе; 2 с в рабочем цикле, повтор подключения через 30 с"),
    ("service:duet-approval", "Проверка подтверждений отправки Duet", 3,
     "vera3/services/bot-telegram/src/bot_telegram/duet_approval.py", "при настроенном согласовании отправки"),
    ("service:office-waiting", "Напоминания об ожидающих карточках Офиса", 7200, "vera3/services/bot-telegram/src/bot_telegram/office_waiting.py", ""),
    ("service:triage-poll", "Разбор очереди событий", 5, "vera3/services/brain-triage/src/brain_triage/worker.py",
     "TRIAGE_POLL_INTERVAL_S при пустой очереди"),
    ("service:triage-watchdog", "Возврат зависших событий в очередь разбора", 60,
     "vera3/services/brain-triage/src/brain_triage/background_loops.py", ""),
    ("service:triage-retry", "Повтор разбора событий после ошибки", 120,
     "vera3/services/brain-triage/src/brain_triage/retry_loop.py", ""),
    ("service:triage-reembed", "Индексация событий без вектора", 600,
     "vera3/services/brain-triage/src/brain_triage/reembed.py", "TRIAGE_REEMBED_INTERVAL_S"),
    ("service:triage-pair-stats", "Проверка свежести статистики контактов", 600,
     "vera3/services/brain-triage/src/brain_triage/pair_stats_loop.py", "пересчёт при устаревании"),
    ("service:triage-links", "Связи событий с сущностями", 60,
     "vera3/services/brain-triage/src/brain_triage/links_loop.py", "TRIAGE_LINKS_INTERVAL_S"),
    ("service:triage-pair-roles", "Уточнение ролей по истории переписки", 1800,
     "vera3/services/brain-triage/src/brain_triage/pair_roles_loop.py", "при TRIAGE_PAIR_ROLES_ENABLED"),
    ("service:triage-knowledge", "Обновление очереди знаний", 10,
     "vera3/services/brain-triage/src/brain_triage/knowledge_loop.py", "при включённом KNOWLEDGE_QUEUE"),
    ("service:triage-facts", "Разбор фактов из очереди знаний", 10,
     "vera3/services/brain-triage/src/brain_triage/facts_loop.py",
     "при включённой очереди знаний и настроенных правилах и дате разбора фактов"),
    ("service:triage-relations", "Извлечение связей из событий", 10,
     "vera3/services/brain-triage/src/brain_triage/relations_loop.py", "пауза при пустой очереди"),
    ("service:media-poll", "Разбор очереди фото и аудио", 3,
     "vera3/services/media-worker/src/media_worker/__main__.py", "MEDIA_POLL_S при пустой очереди"),
    ("service:office-alarms", "Проверка сигналов Офиса", 5,
     "vera3/services/bot-telegram/src/bot_telegram/office_alarms.py", "при настроенном владельце"),
    ("service:owner-mail", "Доставка уведомлений о почте", 2,
     "vera3/services/bot-telegram/src/bot_telegram/owner_mail_worker.py", "при настроенном владельце"),
    ("service:office-closures", "Проверка завершённых задач Офиса", 10,
     "vera3/services/bot-telegram/src/bot_telegram/office_closures.py", "при настроенном владельце"),
    ("service:office-closure-notices", "Доставка итогов задач Офиса", 10,
     "vera3/services/bot-telegram/src/bot_telegram/office_notice_worker.py", "при включённом новом пути доставки"),
    ("service:broker-catalog", "Брокер: ночное обновление каталога моделей", 86400,
     "AIbroker/src/aibroker/services/nightly_catalog.py",
     "раз в сутки после CATALOG_REFRESH_HOUR_ICT, в проде 03:00; до трёх попыток за ночь; итог в журнале Брокера, catalog.nightly"),
]
MEDIA_UPKEEP_ID = "service:media-upkeep"
MEDIA_UPKEEP_TITLE = "Обслуживание очереди медиа"
EXTERNAL = [
    {"id": "external:dot-room", "title": "DOT проверяет комнату Офиса", "agent": "dot", "kind": "time",
     "trigger": "каждые 10 минут", "enabled": None, "source": "docs/duet-wake.md",
     "note": "Внешнее правило DOT. Управление и фактический запуск из Пульта недоступны."},
    {"id": "external:duet-hourly", "title": "Облачная задача Duet: обход комнаты", "agent": "claude-duet", "kind": "time",
     "trigger": "раз в час", "enabled": None, "source": "docs/duet-wake.md",
     "note": "Расписание задано в claude.ai/code/routines. Управление и фактический запуск из Пульта недоступны."},
    {"id": "external:duet-wake", "title": "Немедленная побудка Duet из Офиса", "agent": "claude-duet", "kind": "event",
     "trigger": "сообщение DOT (request, question, blocked) и срочный голосовой вопрос", "enabled": False,
     "source": "docs/duet-wake.md",
     "note": "С 24.12.2026 расписание вызова выключено владельцем, включать нельзя. Состояние по документации, не по живой проверке."},
]


class Switch(plans.Form):
    enabled: bool
    rev: int = Field(ge=0)


class Probe(plans.Form):
    request_id: str = Field(pattern=r"^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$")


def _iso(value: datetime | None) -> str | None:
    return value.replace(tzinfo=UTC).isoformat() if value else None


def _last(row: Row | None) -> Row | None:
    return {"at": row["at"], "state": row["state"], "trigger": row.get("trigger")} if row else None


def _schedule(data: Row) -> Row:
    return {"kind": data.get("trigger") or data["kind"], **{k: data.get(k) for k in schedule.FIELDS},
            "tz": data.get("tz") or "UTC+7"}


def _duty_rule(duty: Row, names: dict[str, str], last: dict[str, Row], enabled_scheduler: bool) -> Row:
    timed = duty["source"] == "schedule"
    source = f"Время · {duty.get('tz') or 'UTC+7'}" if timed else f"{duty['source']} · {duty['kind']}"
    return {
        "id": f"duty:{duty['id']}", "origin": "duty", "key": duty["id"], "rev": duty["rev"],
        "title": duty["title"], "agent": duty["agent"], "agent_name": names.get(duty["agent"], duty["agent"]),
        "kind": "time" if timed else "event", "enabled": duty["enabled"],
        "state": "on" if duty["enabled"] else "paused",
        "schedule": _schedule(duty) if timed else None,
        "event": None if timed else {"source": duty["source"], "kind": duty["kind"], "match": duty.get("match", {})},
        "source": source, "instruction": duty["prompt"], "priority": duty["priority"],
        "audience": duty.get("audience", "shared"),
        "last": _last(last.get(f"duty:{duty['id']}")),
        "next": duty.get("next") if duty["enabled"] and timed and enabled_scheduler else None,
        "note": "Планировщик выключен: запуск по времени не идёт" if timed and duty["enabled"] and not enabled_scheduler
        else "",
        "editable": True, "can_toggle": True, "can_test": True,
    }


def _plan_rule(plan: Row, names: dict[str, str], last: dict[str, Row], enabled_scheduler: bool) -> Row:
    steps = plan["steps"]
    return {
        "id": f"plan:{plan['id']}", "origin": "plan", "key": plan["id"], "rev": plan["rev"],
        "title": plan["title"], "agent": steps[0]["agent"],
        "agent_name": " → ".join(names.get(s["agent"], s["agent"]) for s in steps),
        "kind": "time", "enabled": plan["enabled"], "state": "on" if plan["enabled"] else "paused",
        "schedule": _schedule(plan),
        "event": None, "source": f"Процесс Студии · {plan.get('tz') or 'UTC+7'}",
        "instruction": "\n\n".join(s["prompt"] for s in steps), "priority": plan["priority"], "audience": "shared",
        "last": _last(last.get(f"plan:{plan['id']}")),
        "next": plan.get("next") if plan["enabled"] and enabled_scheduler else None,
        "note": "Планировщик выключен: запуск по времени не идёт" if plan["enabled"] and not enabled_scheduler
        else "Процесс из нескольких этапов правится в разделе «Процессы»" if len(steps) > 1 else
        "Процесс Студии правится в разделе «Процессы»",
        "editable": False, "can_toggle": True, "can_test": True,
    }


def _loops() -> list[Row]:
    from dashboard import background  # поздний импорт: модуль тянет весь Пульт

    where = "службе vera3-pult-worker" if not background.runs_in_console() else "процессе Пульта"
    sources = [(spec.name, where) for spec in background.specs(asyncio.Event())]
    if not finance_service.runs_in_console():
        names = ["finance-bybit", "finance-bybit-ledger", "finance-mono", "finance-fx", "finance-poster"]
        if financier_flag.enabled():
            names.append("financier")
        sources.extend((name, "службе vera3-finance по настройке FINANCE_SYNC") for name in names)
    rules = []
    for name, location in sources:
        title, every = LOOPS.get(name, (name, None))
        rules.append({
            "id": f"loop:{name}", "origin": "loop", "key": name, "title": title, "agent": "system",
            "agent_name": "Пульт", "kind": "time", "enabled": None, "state": "system",
            "schedule": {"kind": "interval", "seconds": every, "tz": "UTC+7"} if every else None,
            "event": None, "source": f"Цикл в {location}", "instruction": "", "priority": None, "audience": "shared",
            "last": None, "next": None, "editable": False, "can_toggle": False, "can_test": False,
            "note": "Цикл задан кодом и не управляется из Пульта. Частота " + (f"{every} с." if every else
                                                                          "задана в самом цикле."),
        })
    return rules


def _services() -> list[Row]:
    return [{"id": rid, "origin": "service", "key": rid, "title": title, "agent": "system", "agent_name": "Служба",
             "kind": "time", "enabled": None, "state": "system",
             "schedule": {"kind": "interval", "seconds": every, "tz": "UTC+7"}, "event": None,
             "source": "Цикл службы · " + path, "instruction": "", "priority": None, "audience": "shared",
             "last": None, "next": None, "editable": False, "can_toggle": False, "can_test": False,
             "note": "Интервал по умолчанию из кода" + (f" ({hint})" if hint else "")
             + ". Живого состояния и управления из Пульта нет."}
            for rid, title, every, path, hint in SERVICES]


async def _media_upkeep_receipt(now: datetime) -> datetime | None:
    value = await get_control(media_requeue.LAST_RUN_KEY)
    try:
        finished = parse_iso_naive(value)
    except ValueError:
        return None
    return finished if finished <= now else None


async def _media_upkeep_rule() -> Row:
    now = utc_naive_now()
    finished = await _media_upkeep_receipt(now)
    due = finished + media_requeue.EVERY if finished else None
    return {"id": MEDIA_UPKEEP_ID, "origin": "service", "key": MEDIA_UPKEEP_ID, "title": MEDIA_UPKEEP_TITLE,
            "agent": "system", "agent_name": "Служба", "kind": "time", "enabled": None, "state": "system",
            "schedule": {"kind": "interval", "seconds": int(media_requeue.EVERY.total_seconds()), "tz": "UTC+7"},
            "event": None, "source": "Цикл службы · media-worker", "instruction": "", "priority": None,
            "audience": "shared", "last": {"at": _iso(finished), "state": "done"} if finished else None,
            "next": _iso(due) if due and due > now else None, "editable": False, "can_toggle": False,
            "can_test": False, "note": "Срок проверяется раз в 10 мин. Квитанция общая для службы и ручного запуска."}


async def _dispatcher_rule() -> Row:
    async with get_session() as db:
        runtime = await dispatcher_runtime(db, utc_naive_now())
    mode = runtime["requested_mode"]
    server = runtime.get("mode") == "live"
    alive = runtime.get("alive") is True
    server_error = mode == "live" and runtime["server_fresh_error"]
    if mode == "paused" and server and alive:
        note = "Владелец запросил паузу. Сервер ещё обрабатывает входящие."
    elif mode == "paused" and runtime["owner_pause_confirmed"]:
        note = "Серверный диспетчер приостановлен владельцем."
    elif mode == "paused":
        note = "Владелец запросил паузу. Подтверждения от сервера нет."
    elif mode != "live":
        note = "Рабочий режим серверного диспетчера выключен."
    elif server and alive:
        note = "Рабочий сигнал серверного диспетчера подтверждён."
    elif server_error:
        note = "Серверный диспетчер сообщил об ошибке."
        if runtime.get("mode") == "legacy" and alive:
            note += " Входящие разбирает Пульт."
    elif runtime.get("mode") == "legacy" and alive:
        note = "Нет свежего сигнала сервера. Входящие разбирает Пульт."
    else:
        note = "Нет свежего подтверждения работы серверного диспетчера."
    finished = runtime["server_last_result_at"]
    return {"id": "service:inbox-dispatcher", "origin": "service", "key": "inbox-dispatcher",
            "title": "Обработка входящих серверным диспетчером", "agent": "system", "agent_name": "Служба",
            "kind": "event", "state": "system", "enabled": None, "schedule": None,
            "event": {"source": "inbox", "kind": "incoming"}, "source": "Очередь входящих",
            "instruction": "", "priority": None, "audience": "shared", "note": note,
            "runtime_status": "failed" if server_error else None,
            "last": {"at": _iso(finished), "state": "done"} if finished else None,
            "next": None, "editable": False, "can_toggle": False, "can_test": False}


def _external() -> list[Row]:
    return [{"origin": "external", "key": item["id"], "agent_name": item["agent"], "state": "external",
             "schedule": None, "event": None, "instruction": "", "priority": None, "audience": "shared",
             "last": None, "next": None, "editable": False, "can_toggle": False, "can_test": False,
             "origin_note": item["source"], **item} for item in EXTERNAL]


async def _subscriptions() -> list[Row]:
    async with get_session() as s:
        found = (await s.execute(select(RoomEventSubscriptionRow).order_by(RoomEventSubscriptionRow.created_at))).scalars().all()
    now = utc_naive_now()
    rules = []
    for r in found:
        expired = r.expires_at is not None and r.expires_at <= now
        state = "paused" if r.status != "active" else ("expired" if expired else "on")
        rules.append({
            "id": f"subscription:{r.id}", "origin": "subscription", "key": r.id,
            "title": f"Подписка MCP · {r.event_name}", "agent": r.principal, "agent_name": r.principal,
            "kind": "event", "enabled": state == "on", "state": state,
            "schedule": None, "event": {"source": "room:" + r.room, "kind": r.event_name,
                                        "match": {"kinds": r.kinds, **({"task_id": r.task_id} if r.task_id else {})}},
            "source": f"Комната {r.room} · {r.event_name}", "instruction": "", "priority": None,
            "audience": "shared", "last": None, "next": None, "editable": False, "can_toggle": False,
            "can_test": False, "expires_at": _iso(r.expires_at),
            "note": "Подписка внешнего принципала: адрес и секрет не показываются. Её продлевает и снимает владелец подписки.",
        })
    return rules


def _duty_of(event: Row) -> str | None:
    """Обязанность события: привязанная движком или названная в данных пробы."""
    if event.get("duty"):
        return str(event["duty"])
    payload = event.get("data", {}).get("payload", {})
    return str(payload["duty"]) if event["source"] == "owner" and event["kind"] == "test" and payload.get("duty") else None


async def _last_runs() -> dict[str, Row]:
    """Последний запуск каждого правила: события отдела по обязанности и запуски Студии по процессу."""
    found: dict[str, Row] = {}
    for event in await store.rows(500):
        duty = _duty_of(event)
        if duty and f"duty:{duty}" not in found:
            found[f"duty:{duty}"] = {"at": event.get("started_at") or event["created"],
                                              "state": event["state"], "trigger": event["source"]}
    for run in await st.recent_runs():
        if f"plan:{run['plan']}" not in found:
            found[f"plan:{run['plan']}"] = {"at": run["at"], "state": run["state"], "trigger": run["trigger"]}
    return found


async def registry() -> list[Row]:
    team = await studio.directory()
    names = {a["agent_def_id"]: a["name"] for a in team["agents"]}
    hidden = team["templates"]
    last = await _last_runs()
    on = scheduler.schedule_enabled()
    rules = [_duty_rule(d, names, last, on) for d in team["duties"]]
    rules += [_plan_rule(p, names, last, on) for p in team["plans"]
              if p["trigger"] != "manual" and p["id"] not in hidden["plans"]]
    return [*rules, *_loops(), *_services(), await _media_upkeep_rule(), await _dispatcher_rule(),
            *_external(), *await _subscriptions()]


def _counts(rules: list[Row]) -> Row:
    return {"all": len(rules), "time": sum(r["kind"] == "time" for r in rules),
            "event": sum(r["kind"] == "event" for r in rules),
            "on": sum(r["enabled"] is True for r in rules),
            "paused": sum(r["enabled"] is False and r["state"] != "expired" for r in rules)}


@router.get("")
async def overview() -> Row:
    rules = await registry()
    team = await studio.directory()
    members = [{"id": a["agent_def_id"], "name": a["name"], "active": a["active"]} for a in team["agents"]
               if a["agent_def_id"] not in team["templates"]["agents"]]
    return {"rules": rules, "counts": _counts(rules), "agents": members, "events": listener.events(),
            "time_kinds": list(schedule.TIME_KINDS), "scheduler_enabled": scheduler.schedule_enabled(),
            "loops_mode": flags.mode("PULT_LOOPS"), "now": st.clock()}


@router.post("/rules/duty/{key}", dependencies=WRITE)
async def save_duty(key: Key, body: department.Duty) -> Row:
    """Создание и правка правила: те же проверки и та же ревизия, что у обязанности отдела."""
    return await department.save_duty(key, body)


@router.post("/rules/{origin}/{key}/enabled", dependencies=WRITE)
async def switch(origin: Literal["duty", "plan"], key: Key, body: Switch) -> Row:
    if origin == "duty":
        duty = await st.require(routing.DUTY, key)
        if duty["rev"] != body.rev:
            raise HTTPException(409, "Запись изменилась. Обновите страницу")
        fields = {k: duty[k] for k in ("title", "agent", "source", "kind", "priority", "prompt")}
        fields["match"] = duty.get("match", {})
        extra = {k: duty[k] for k in ("audience", *schedule.FIELDS) if duty.get(k) is not None}
        return await department.save_duty(key, department.Duty(rev=body.rev, enabled=body.enabled, **fields, **extra))
    async with st.atomic():
        plan = await st.require("plan", key)
        if plan["rev"] != body.rev or plan.get("archived") or plan["trigger"] == "manual":
            raise HTTPException(409, "Процесс изменился. Обновите страницу")
        plan = {**plan, "enabled": body.enabled}
        if body.enabled:
            await plans.validate(plan, await plans.roster())
        plan["next"] = plans.prepare_schedule(plan)
        return await st.edit("plan", key, body.rev, plan)


@router.post("/rules/{origin}/{key}/test", dependencies=WRITE)
async def test_run(origin: Literal["duty", "plan"], key: Key, body: Probe) -> Row:
    """Один пробный запуск по просьбе владельца. Повтор того же `request_id` возвращает ту же квитанцию."""
    if origin == "plan":
        async with st.atomic():
            plan = await st.require("plan", key)
            if plan.get("archived") or plan["trigger"] == "manual":
                raise HTTPException(409, "Процесс не относится к автоматизации")
            await plans.validate(plan, await plans.roster())
            run = await engine.enqueue(plan, str(uuid5(NAMESPACE_URL, f"automation-test:{key}:{UUID(body.request_id)}")), "test")
        return {"id": run["id"], "state": run["state"], "journal": "run"}
    duty = await st.require(routing.DUTY, key)
    agent = await plans.current(duty["agent"])
    if not agent["active"]:
        raise HTTPException(409, f"Включите агента «{agent.get('name', duty['agent'])}»")
    # id=None: проба не зависит от паузы и ревизии правила (движок сверяет их только у привязанных обязанностей).
    # Связь с правилом лежит в данных события, по ней журнал и «последний запуск» находят правило.
    fixed = {"agent": duty["agent"], "id": None, "rev": 0, "title": "Проба · " + duty["title"],
             "prompt": duty["prompt"]}
    event = await routing.accept("owner", "test", f"{key}:{body.request_id}", {"duty": key, "test": True},
                                 fixed=fixed, priority="interactive")
    return {"id": event["id"], "state": event["state"], "journal": "event"}


@router.get("/journal")
async def journal() -> Row:
    """Единый журнал: события отдела (по событию, проба, поручения) и запуски процессов Студии."""
    lines = []
    for event in await store.rows(100):
        if event["source"] == "schedule" and event["kind"] == "plan":
            continue  # этот запуск виден строкой своего процесса
        lines.append({"id": event["id"], "journal": "event", "at": event["at"], "rule": _duty_of(event) and f"duty:{_duty_of(event)}",
                      "agent": event.get("agent"), "source": event["source"], "kind": event["kind"], "state": event["state"],
                      "message": event["trace"][-1]["message"] if event["trace"] else ""})
    for run in await st.recent_runs():
        lines.append({"id": run["id"], "journal": "run", "at": run["at"], "rule": f"plan:{run['plan']}",
                      "agent": run["steps"][run["index"]]["agent"] if run.get("steps") else None, "source": run["trigger"],
                      "kind": "plan", "state": run["state"],
                      "message": run["events"][-1]["message"] if run.get("events") else run["title"]})
    if finished := await _media_upkeep_receipt(utc_naive_now()):
        lines.append({"id": MEDIA_UPKEEP_ID, "journal": "service", "at": _iso(finished),
                      "rule": MEDIA_UPKEEP_ID, "agent": "system", "source": "service",
                      "kind": "service", "state": "done", "message": MEDIA_UPKEEP_TITLE})
    lines.sort(key=lambda line: (line["at"] or "", line["id"]), reverse=True)
    return {"lines": lines[:120]}
