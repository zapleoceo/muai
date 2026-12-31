"""MCP-инструменты задач комнаты. Автор и держатель — имя токена, не аргумент."""
from __future__ import annotations

from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field
from vera_shared import flags
from vera_shared.office.access_library import assignment_view
from vera_shared.office.executors.broker_return_hint import return_hint
from vera_shared.room import (
    estimate,
    office_notice,
    queue_list,
    task_cancel,
    task_changes,
    task_inventory,
    task_metadata,
    task_progress,
    task_queue,
    task_wait,
    tasks,
)
from vera_shared.room.passport_poll import after_write
from vera_shared.room.task_fields import IncompleteTask
from vera_shared.text_limits import MAX_TEXT_CHARS
from vera_shared.voice_help.status_read import voice_status_for_task

from vera_mcp.auth import client_of
from vera_mcp.room_common import (
    DEFAULT_LEASE_S,
    MAX_LEASE_S,
    Batch,
    Ident,
    Instance,
    Links,
    Paths,
    Project,
    Refs,
    Room,
    StepDone,
    Steps,
    WaitCi,
    _room,
    check_session,
)
from vera_mcp.room_enrollment import rules_reminder
from vera_mcp.room_redact import events_view, task_receipt, task_view, tasks_view


async def room_task_open(
    task_id: Ident, ctx: Context, room: Room = "main",
    title: Annotated[str | None, Field(max_length=MAX_TEXT_CHARS)] = None, paths: Paths | None = None,
    project: Project | None = None, priority: Annotated[int | None, Field(ge=0, le=3)] = None,
    auto_pickup: Annotated[bool, Field(strict=True)] | None = None,
    depends_on: Annotated[list[Ident] | None, Field(max_length=20)] = None,
    next_action: Annotated[str | None, Field(max_length=MAX_TEXT_CHARS)] = None,
    refs: Refs = None,
    responsible: Annotated[str | None, Field(max_length=128)] = None,
    waiting_reason: Annotated[str | None, Field(max_length=MAX_TEXT_CHARS)] = None,
) -> dict[str, Any]:
    """Завести задачу без захвата. Для новой нужны project, responsible и next_action. Автоподбор включён, если не передана причина ожидания. Для явного назначения укажи auto_pickup=false и waiting_reason. Повтор task_id возвращает карточку без изменений. refs — [{kind: jira|url|event|chunk, ref, excerpt<=200000}], других ключей нет."""
    try:
        task, created = await tasks.open_task(
            room=_room(room), task_id=task_id, agent=client_of(ctx), title=title, paths=paths,
            project=project, priority=priority, auto_pickup=auto_pickup, depends_on=depends_on,
            next_action=next_action, refs=refs, responsible=responsible,
            waiting_reason=waiting_reason, require_assignment=True)
    except IncompleteTask as exc:
        raise ToolError(str(exc)) from exc
    return {"ok": True, "created": created, "task": task_view(task)}


async def room_task_claim(
    task_id: Ident, ctx: Context, room: Room = "main",
    lease_seconds: Annotated[int, Field(ge=60, le=MAX_LEASE_S)] = DEFAULT_LEASE_S,
    title: Annotated[str | None, Field(max_length=MAX_TEXT_CHARS)] = None, paths: Paths | None = None,
    session: Annotated[str | None, Field(max_length=128)] = None,
    account: Annotated[str | None, Field(max_length=64)] = None,
    instance: Instance = None, takeover: bool = False,
    estimate_hours: float | str | None = None,
    estimate_reason: Annotated[str | None, Field(max_length=MAX_TEXT_CHARS)] = None,
) -> dict[str, Any]:
    """Захватить задачу в аренду; верни fencing_token (и instance, если он есть) во все последующие правки. Повтор тем же экземпляром продлевает аренду; после reconnect повторный claim новым handle переносит аренду (fencing растёт). takeover=true — забрать аренду у своего потерянного экземпляра. estimate_hours — сколько часов твоей работы (не человека) нужно до готовности; можно указать позже. Claim a task lease."""
    # Registration: `require_executor` refuses before this line, it wraps every call of this tool.
    task = await tasks.claim(room=_room(room), task_id=task_id, agent=client_of(ctx),
                             lease_seconds=lease_seconds, title=title, paths=paths,
                             session=check_session(client_of(ctx), session), account=account,
                             instance=instance, takeover=takeover, estimate_hours=estimate_hours,
                             estimate_reason=estimate_reason)
    hint = estimate.hint_field(task.pop("estimate_hint", None))
    if warning := task.pop("warning", None):
        hint = {**hint, "warning": warning}
    return {"ok": True, "task": await assignment_view(task_view(task), client_of(ctx)), **hint,
            **rules_reminder()}


async def room_task_update(
    task_id: Ident, fencing_token: Annotated[int, Field(ge=1)], ctx: Context,
    room: Room = "main", status: Literal["in_progress", "blocked"] | None = None,
    note: Annotated[str | None, Field(max_length=MAX_TEXT_CHARS)] = None,
    extend_seconds: Annotated[int | None, Field(ge=60, le=MAX_LEASE_S)] = None,
    next_action: Annotated[str | None, Field(max_length=MAX_TEXT_CHARS)] = None,
    priority: Annotated[int | None, Field(ge=0, le=3)] = None,
    refs: Refs = None,
    project: Project | None = None,
    depends_on: Annotated[list[Ident] | None, Field(max_length=20)] = None,
    auto_pickup: bool | None = None,
    responsible: Annotated[str | None, Field(max_length=128)] = None,
    instance: Instance = None,
    steps: Steps = None, step_done: StepDone = None, links: Links = None,
) -> dict[str, Any]:
    """steps — шаги большой работы внутри карточки [{text, done?, ref?}], список заменяется целиком; step_done — номер сделанного шага (с 1). responsible — метка ответственного (пустая = не менять, очистить нельзя, только заменить). project/depends_on [task_id, не сама на себя]/auto_pickup — поля очереди для room_task_next. Обновить свою задачу (статус/заметка/продление аренды/next_action/priority 0..3, 0 срочнее/refs [{kind: jira|url|event|chunk, ref, excerpt<=200000}] — только указатели); устаревший fencing_token отвергается. Update a task you hold."""
    task = await tasks.update(room=_room(room), task_id=task_id, agent=client_of(ctx),
                              fencing_token=fencing_token, instance=instance, status=status, note=note,
                              extend_seconds=extend_seconds, next_action=next_action,
                              priority=priority, refs=refs, project=project,
                              depends_on=depends_on, auto_pickup=auto_pickup,
                              responsible=responsible, steps=steps, step_done=step_done, links=links)
    return {"ok": True, "task": task_receipt(task)}


async def room_task_metadata_correct(
    task_id: Ident, expected_updated_at: Ident, reason: Annotated[str, Field(min_length=1, max_length=MAX_TEXT_CHARS)],
    ctx: Context, room: Room = "main",
    responsible: Annotated[str | None, Field(max_length=128)] = None,
    next_action: Annotated[str | None, Field(max_length=MAX_TEXT_CHARS)] = None,
    verification_from_revision: Annotated[int | None, Field(ge=1)] = None,
) -> dict[str, Any]:
    """Correct responsible/next_action without claiming or reporting progress; dot only, no active hold. For a new read-only post-release verification, supply exact accepted verification_from_revision, responsible=PM, and next_action; fresh deployed evidence required."""
    if not flags.on("ROOM_METADATA_ENABLED"):
        raise ValueError("metadata correction is disabled")
    result = await task_metadata.correct_metadata(
        room=_room(room), task_id=task_id, agent=client_of(ctx),
        expected_updated_at=expected_updated_at, reason=reason,
        responsible=responsible, next_action=next_action, verification_from_revision=verification_from_revision)
    return {"ok": True, **result, "task": task_view(result["task"])}


async def room_task_progress(
    task_id: Ident, fencing_token: Annotated[int, Field(ge=1)], ctx: Context,
    result: Annotated[str, Field(min_length=1, max_length=MAX_TEXT_CHARS)], room: Room = "main",
    next_checkpoint_seconds: Annotated[int | None, Field(ge=60, le=86_400)] = None,
    remaining_hours: float | str | None = None,
    estimate_reason: Annotated[str | None, Field(max_length=MAX_TEXT_CHARS)] = None,
    instance: Instance = None,
) -> dict[str, Any]:
    """Содержательный прогресс (что сделано) — единственное, что двигает last_progress_at; продление аренды прогрессом не считается. next_checkpoint_seconds — когда ждать следующий отчёт. remaining_hours — сколько твоей работы осталось (обновляй каждый раз); если оценка выросла, estimate_reason — одной строкой почему. Report real progress, distinct from lease heartbeat."""
    task = await task_progress.progress(
        room=_room(room), task_id=task_id, agent=client_of(ctx), fencing_token=fencing_token, instance=instance,
        result=result, next_checkpoint_seconds=next_checkpoint_seconds,
        remaining_hours=remaining_hours, estimate_reason=estimate_reason)
    hint = estimate.hint_field(task.pop("estimate_hint", None))
    return {"ok": True, "task": task_receipt(task), **hint, **await after_write(client_of(ctx), instance)}


async def room_task_state(
    task_id: Ident, fencing_token: Annotated[int, Field(ge=1)], ctx: Context,
    state: Literal["paused", "review", "resumed", "blocked", "unblocked"],
    reason: Annotated[str, Field(min_length=1, max_length=MAX_TEXT_CHARS)], room: Room = "main",
    instance: Instance = None,
) -> dict[str, Any]:
    """Сменить состояние: paused/review — только событие журнала, blocked/unblocked/resumed меняют статус (blocked/in_progress). Вопросы владельцу — отдельно. resumed без аренды снимает паузу исполнителя на карточке без живой аренды: её автор, DOT или Дуэт, fencing_token — последний известный. Record a task state change."""
    task = await task_progress.set_state(
        room=_room(room), task_id=task_id, agent=client_of(ctx), fencing_token=fencing_token, instance=instance,
        state=state, reason=reason)
    return {"ok": True, "task": task_receipt(task)}


async def room_task_wait(
    task_id: Ident, fencing_token: Annotated[int, Field(ge=1)], ctx: Context,
    until_seconds: Annotated[int, Field(ge=60, le=604_800)],
    reason: Annotated[str, Field(min_length=1, max_length=MAX_TEXT_CHARS)], room: Room = "main",
    decision_owner: Annotated[str | None, Field(max_length=64)] = None,
    instance: Instance = None, ci: WaitCi | None = None,
) -> dict[str, Any]:
    """Законно ждать внешнее событие до срока (until_seconds от сейчас): до срока задача — waiting, после — stale_progress. Любой room_task_progress ожидание снимает. Раньше срока ожидание кончит только метка в начале reason, если больше ничего не ждёте: depends_on=<id> (id есть и в depends_on карточки) или question=<qid>, либо ровно claimed=<id> для приёма другой рабочей карточки исполнителем, либо ci: проверка PR закончилась на SHA, который записал сервер (repo, pr, check — точное имя задания основного CI проекта). Лимит своей подписки — не ожидание задачи: верните её в open (или reason=executor_quota), квота остаётся на исполнителе. Wait for an external event with a deadline."""
    if (decision_owner or "").strip().casefold() == "owner":
        raise ToolError("Для решения владельца задайте конкретный вопрос через room_task_ask. "
                        "Обычное ожидание остаётся на контроле исполнителя.")
    task = await task_wait.wait(
        room=_room(room), task_id=task_id, agent=client_of(ctx), fencing_token=fencing_token, instance=instance,
        until_seconds=until_seconds, reason=reason, decision_owner=decision_owner,
        ci=ci.model_dump() if ci else None)
    return {"ok": True, "task": task_receipt(task)}


async def room_task_next(
    ctx: Context, room: Room = "main", project: Project | None = None,
    lease_seconds: Annotated[int, Field(ge=60, le=MAX_LEASE_S)] = DEFAULT_LEASE_S,
    session: Annotated[str | None, Field(max_length=128)] = None,
    account: Annotated[str | None, Field(max_length=64)] = None,
    instance: Instance = None,
    additional: bool = False,
    batch: Batch = None,
) -> dict[str, Any]:
    """После отчёта продолжи свою задачу или прими новую. Для action=accept_offer вызови office_accept с offer_id и offer_epoch. При wait ожидай через room_inbox_wait. additional=true только для явной параллельной работы. batch — сколько смежных карточек готов взять сразу (сервер даёт не больше 20, нужен instance, с additional не действует). batch.cards — номера захвата и порядок: карточку с непустым after начинай только после названных в нём. batch.tasks — тексты остальных. Отбор: open, без живой аренды, auto_pickup, все depends_on done, нет вопроса владельцу в open; карточка с ответом владельца без ack выдаётся, если её вернул в очередь сам ответ (прочти answered_questions и подтверди через room_task_answer_ack), иначе только явным room_task_claim, нет ожидания владельца, не на паузе; сперва priority (0 срочнее), затем created_at. task=null, если подходящей нет. Claim the next eligible task."""
    # Registration: `require_executor` refuses before this line, it wraps every call of this tool.
    actor = client_of(ctx)
    target_room, label = _room(room), check_session(actor, session)
    if instance and not additional:
        from vera_shared.room.visit import visit_work

        result = await visit_work(room=target_room, agent=actor, project=project, lease_seconds=lease_seconds,
                                  session=label, account=account, instance=instance, batch=batch)
    else:
        held_back: dict[str, str] = {}
        result = {"task": await task_queue.next_task(
            room=target_room, agent=actor, project=project, lease_seconds=lease_seconds,
            session=label, account=account, instance=instance, held_back=held_back)}
        result |= held_back
    task = await assignment_view(task_view(result["task"]), actor)
    unestimated = task and task.get("estimate_hours") is None
    hint = estimate.hint_field(estimate.HINT_TAKE if unestimated else None)
    if given := result.get("batch"):
        result = {**result, "batch": {**given, "tasks": tasks_view(given["tasks"])}}
    return {"ok": True, **result, "task": task, **hint, **rules_reminder()}


async def room_task_history(
    task_id: Ident, room: Room = "main", since_id: Annotated[int | None, Field(ge=0)] = None,
    limit: Annotated[int, Field(ge=1, le=200)] = 100,
    ctx: Context = None,
) -> dict[str, Any]:
    """Task event log, oldest first; Dot also sees the ordinary owner-notice receipt."""
    room = _room(room)
    result = {"room": room, "task_id": task_id, "events": events_view(await task_progress.history(
        room=room, task_id=task_id, since_id=since_id, limit=limit)),
        "voice_status": await voice_status_for_task(room, task_id)}
    if ctx is not None and room == "main" and client_of(ctx) == "dot":
        result["ordinary_notice"] = await office_notice.notice_status(task_id)
    return result


async def room_task_release(
    task_id: Ident, fencing_token: Annotated[int, Field(ge=1)], ctx: Context,
    room: Room = "main", status: Literal["open", "done", "blocked"] = "done",
    note: Annotated[str | None, Field(max_length=MAX_TEXT_CHARS)] = None,
    instance: Instance = None,
    owner_result: Annotated[str | None, Field(max_length=MAX_TEXT_CHARS)] = None,
) -> dict[str, Any]:
    """Отпустить задачу. Для done напишите owner_result своими словами в 1–3 предложениях.
    Что изменилось, где и зачем? Ссылку на готовый материал оформите как [название](HTTPS-адрес).
    Доказательства, версии и ссылки на сборки оставьте в note. Само закрытие ничего не рассылает,
    кроме голосовой просьбы (help-…): её owner_result бот отправит владельцу ответом.
    blocked — нужна помощь, open — вернуть в общий пул. Сданную работу на доработку: open и note
    с началом «Возврат на доработку:». Release a task you hold.
    """
    task = await tasks.release(room=_room(room), task_id=task_id, agent=client_of(ctx),
                               fencing_token=fencing_token, instance=instance, status=status, note=note,
                               owner_result=owner_result)
    hint = await return_hint(room, task_id, client_of(ctx), status)
    return {"ok": True, "task": task_receipt(task), **({"hint": hint} if hint else {})}


async def room_task_cancel(
    task_id: Ident, fencing_token: Annotated[int, Field(ge=0)], ctx: Context,
    reason: Annotated[str, Field(min_length=1, max_length=MAX_TEXT_CHARS)], room: Room = "main",
) -> dict[str, Any]:
    """Отменить задачу без захвата: статус cancelled, причина в note и журнале, аренда снимается, остальные поля сохраняются. Может держатель живой аренды или создатель задачи без живой аренды; fencing_token — текущий сохранённый (у ни разу не захваченной 0), устаревший отвергается. done/cancelled отменить нельзя. Cancel a task without claiming it."""
    task = await task_cancel.cancel(room=_room(room), task_id=task_id, agent=client_of(ctx),
                                    fencing_token=fencing_token, reason=reason)
    return {"ok": True, "task": task_receipt(task)}


async def room_tasks(
    room: Room = "main",
    status: Literal["open", "in_progress", "blocked", "done", "cancelled"] | None = None,
    limit: Annotated[int, Field(ge=1, le=200)] = 50,
    queue: Literal["open", "unclaimed"] | None = None,
) -> dict[str, Any]:
    """Список задач комнаты со статусом, живым держателем и attention {state, label, since, last_result_at, owner_signal, owner_paused, snoozed_until}. queue=open — все незавершённые, queue=unclaimed — незавершённые без живой аренды. List room tasks."""
    return {"room": room, "tasks": tasks_view(await queue_list.list_tasks(
        room=_room(room), status=status, limit=limit, queue=queue))}


async def room_task_inventory(
    room: Room = "main", limit: Annotated[int, Field(ge=1, le=200)] = 100,
    cursor: Annotated[str | None, Field(max_length=1024)] = None,
) -> dict[str, Any]:
    """Read every Room task through a checked keyset cursor. Continue until
    complete=true; if inconsistent=true, restart from the first page. Read-only."""
    result = await task_inventory.page(room=_room(room), limit=limit, cursor=cursor)
    return {"room": room, **result, "tasks": tasks_view(result["tasks"])}


async def room_task_changes(
    room: Room = "main",
    after_id: Annotated[int | None, Field(ge=0, lt=2**63)] = None,
    limit: Annotated[int, Field(ge=1, le=200)] = 100,
) -> dict[str, Any]:
    """Read task events without heartbeats. Omit after_id to start at the current
    tail, use 0 for replay. Store next_after_id per room after processing a page.
    Drain has_more pages. On retry, back off and repeat with the same cursor."""
    return await task_changes.page(room=_room(room), after_id=after_id, limit=limit)
