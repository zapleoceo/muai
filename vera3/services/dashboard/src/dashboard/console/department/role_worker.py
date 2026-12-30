"""Events of server roles: prepare a request, wait for the answer, apply it. Failures repeat and stay visible."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from fastapi import HTTPException
from vera_shared.llm.agent_registry import CATALOG, TEMPLATES, prepare_payload
from vera_shared.llm.subscription_route import UNAVAILABLE, only_these, served_in
from vera_shared.llm.usage_receipts import save_receipt
from vera_shared.timeutil import owner_local, parse_iso_naive, utc_naive_now

from dashboard.console import studio_broker
from dashboard.console.department import roles, routing, sending, store
from dashboard.console.department.card_link import card_of
from dashboard.console.studio_team import state as st

log = logging.getLogger(__name__)
Row = dict[str, Any]
# error_code of the Broker (AIbroker docs/api.md and its run errors). A private event records only these,
# any other value may be free text.
KNOWN_CODES = (
    "subscription_disabled", "auth_refresh_failed", "quota_exhausted", "project_disabled", "tool_call_expired",
    "tool_not_called", "worker_restarted", "capacity_busy", "sent_call_not_retried", "cancelled", "internal_error",
    "billing_refused", "cli_error", "route_disabled", "model_unavailable", "invalid_json", "client_tool_protocol",
    "adapter_error", "adapter_unavailable", "attachment_invalid", "auth_failed", "budget_exhausted", "model_mismatch",
    "model_rerouted", "no_terminal_event", "resume_unsupported", "sandbox_unavailable", "service_unavailable",
    "settings_refused", "tool_invalid", UNAVAILABLE)
QUOTA_EXHAUSTED = "quota_exhausted"
QUOTA_PAUSE = 1800  # the longest sleep: a wrong or unknown reset must not stop the event for days


def active(row: Row) -> roles.Role | None:
    """The role that may work on this event now."""
    role = roles.ROLES.get(row["role"])
    return role if role and role.enabled() and role.takes(row) else None


def _pause(failures: int) -> int:
    return min(600, 15 * 2 ** min(6, failures - 1))


async def failed(row: Row, reason: str) -> None:
    """The same step again after a growing pause. The count and the reason stay in the event."""
    failures = row.get("failures", 0) + 1
    await sending.postpone(row, reason, _pause(failures), failures=failures, error=reason, waits=None)


async def _again(row: Row, reason: str, *, failure: bool = True, **updates: object) -> None:
    """A new model turn."""
    failures = row.get("failures", 0) + 1 if failure else 0
    async with st.atomic():
        if current := await store.current(row):
            await routing.record(current, "queued", "agent", reason, failures=failures,
                                 error=reason if failure else None, waits=None,
                                 due=sending.after(_pause(failures)) if failure else None, **updates)


async def _finish(row: Row, end: roles.Done | roles.Fail) -> None:
    async with st.atomic():
        if not (current := await store.current(row)):
            return
        if end.effect:
            await end.effect()
        if isinstance(end, roles.Fail):
            await routing.record(current, "failed", "error", end.reason, error=end.reason, due=None)
            return
        await routing.record(current, "done", "result", "Обработка завершена", answer=end.answer,
                             due=None, error=None, correction=None, failures=0)


async def payload(role: roles.Role, row: Row, request: roles.Request, ticket: str) -> Row:
    """The engine alone adds the agent instruction: the saved text and version from the registry."""
    template = TEMPLATES[role.id]
    first, *rest = request.messages
    if first["role"] != "system":
        first, rest = {"role": "system", "content": ""}, request.messages
    if template in first["content"]:
        raise ValueError("The engine adds the agent instruction, the role must not")
    messages = [{**first, "content": f"{template}\n{first['content']}"}, *rest]
    options = dict(request.options)
    if options.get("key_tier", "free") != "free":
        raise ValueError("A role never asks for a paid key")
    if role.billing == "free":
        options["key_tier"] = "free"
    elif role.billing == "subscription_only":
        options |= only_these(role.models)
    elif request.models:
        options |= only_these(request.models)
    else:
        options["no_paid"] = True
    return await prepare_payload(role.id, {
        "workflow": CATALOG[role.id][1], **options, "messages": messages, "priority": row["priority"],
        "trace_id": ticket, "labels": {"source": studio_broker.SOURCE}})


async def _ready(role: roles.Role) -> bool:
    try:
        return await studio_broker.queue_ready(role.queue, subscription=role.billing != "free", models=role.models)
    except HTTPException:
        return False


def _foreign(role: roles.Role, job: Row) -> bool:
    """The answer of a subscription-only role came from another queue or model."""
    return bool(role.models) and not served_in(job, role.queue, role.models)


async def _unprotected(role: roles.Role, row: Row) -> Row | None:
    """The stored call that may go out again but does not carry the ban of its role, for example of an older version."""
    call = await store.last_call(row["id"]) if role.models else None
    if not call or call["state"] != "sent":
        return None
    request = call["request"] or {}
    bound = {key: request.get(key) for key in only_these(role.models)} == only_these(role.models)
    return None if bound and call["target"] == {"queue": role.queue} else call


async def _refused(row: Row, exc: Exception) -> None:
    """The first POST was not accepted. An invalid request stays invalid, any other refusal may pass."""
    message = f"Запрос не отправлен. {reason(row, exc)}"
    if not isinstance(exc, studio_broker.BrokerError) or exc.status in sending.TEMPORARY or exc.kind == UNAVAILABLE:
        await _again(row, message)
        return
    async with st.atomic():
        if current := await store.current(row):
            await routing.record(current, "failed", "error", message, error=message)


async def _prepare(role: roles.Role, row: Row) -> None:
    outcome = await role.prepare(row)
    if isinstance(outcome, (roles.Done, roles.Fail)):
        await _finish(row, outcome)
        return
    if isinstance(outcome, roles.Wait):
        await sending.postpone(row, outcome.reason, outcome.seconds, error=None)
        return
    if not await _ready(role):
        await sending.postpone(row, f"Очередь {role.queue} пока не готова", sending.PAUSE, error=None)
        return
    row, call = await sending.reserve(row, memo=outcome.memo or row.get("memo") or {})
    target = {"queue": role.queue}

    async def post() -> Row:
        body = await payload(role, row, outcome, call["ticket"])
        await sending.hold(call)(body, target)
        return await studio_broker.post_job(body, call["ticket"], target)

    try:
        await sending.deliver(call, post)
    except sending.Superseded:
        raise
    except Exception as exc:
        async with st.atomic():
            last = await store.last_call(row["id"])
            if last["state"] == "sent":
                raise  # it may have reached the Broker: `recover` finds out
            await store.save_call({**last, "state": "refused"})
        await _refused(row, exc)


def _code(row: Row, job: Row) -> str:
    code = job.get("error_code")
    if row.get("private") and code and code not in KNOWN_CODES:
        code = "неизвестный код"
    return f" ({code})" if code else ""


def _quota_reset(job: Row) -> datetime | None:
    try:
        return parse_iso_naive(job["retry_at"])
    except (KeyError, AttributeError, TypeError, ValueError):
        return None


def quota_wait(job: Row) -> tuple[str, int]:
    """The same quota wait for roles, duties and ordinary Studio processes."""
    now, reset = utc_naive_now(), _quota_reset(job)
    if reset:
        message = f"Ждёт лимита подписки до {owner_local(reset):%d.%m %H:%M}"
        seconds = min(QUOTA_PAUSE, max(sending.PAUSE, int((reset - now) / timedelta(seconds=1)) + 1))
    else:
        message, seconds = "Ждёт лимита подписки, время сброса неизвестно", QUOTA_PAUSE
    return message, seconds


async def _out_of_quota(role: roles.Role, row: Row, job: Row) -> None:
    """Nothing has failed: the event stays in work without spending an attempt and asks again by itself.

    The text names the real reset, the sleep is short. The role may end the event instead of waiting."""
    message, seconds = quota_wait(job)
    if role.on_quota and isinstance(end := await role.on_quota(row, message), (roles.Done, roles.Fail)):
        await _finish(row, end)
        return
    async with st.atomic():
        if current := await store.current(row):
            await routing.record(current, "queued", "agent", message, due=sending.after(seconds), error=None,
                                 failures=0, waits=message)


async def _broken(role: roles.Role, row: Row, job: Row) -> None:
    """The Broker itself says the turn has failed. It is repeated a few times, a cancelled one never."""
    if job["status"] != "cancelled" and job.get("error_code") == QUOTA_EXHAUSTED:
        await _out_of_quota(role, row, job)
        return
    code = _code(row, job)
    broken = row.get("broken", 0) + 1
    if job["status"] != "cancelled" and broken <= sending.REPAIRS:
        await _again(row, f"Брокер не завершил запрос{code}", broken=broken)
        return
    state, message = (("cancelled", "Запуск отменён у Брокера") if job["status"] == "cancelled" else
                      ("failed", f"Брокер не завершил запрос {broken} раза подряд{code}"))
    async with st.atomic():
        if current := await store.current(row):
            await routing.record(current, state, "error", message, error=message, broken=broken)


async def _answer(role: roles.Role, row: Row) -> tuple[Row, Row] | None:
    """The stored reply of the turn. The Broker is asked only until the reply is saved."""
    call = await store.last_call(row["id"])
    if call["reply"]:
        return row, call["reply"]
    try:
        job = await studio_broker.job(call["job_id"])
    except studio_broker.BrokerError as exc:
        if exc.status == 404:
            await sending.lost(row, f"Результат запуска №{call['job_id']} недоступен. Сверьте его вручную")
        else:
            await sending.postpone(row, "Брокер не отдаёт результат, запрос состояния повторяется", sending.PAUSE)
        return None
    if job.get("status") not in ("done", "error", "cancelled", "failed"):
        return None
    # A private event keeps no free text of the Broker. The role still gets the whole reply.
    known = await studio_broker.registered(job) if row.get("private") else job
    if job["status"] != "done":
        if closed := await sending.close(row, "error", known):
            await _broken(role, closed, job)
        return None
    if not (closed := await sending.close(row, "done", known, reply=job)):
        return None
    await save_receipt(CATALOG[role.id][1], call["job_id"], known, agent=role.id, **await card_of(row))
    return closed, job


async def _apply(role: roles.Role, row: Row) -> None:
    if not (received := await _answer(role, row)):
        return
    row, job = received
    if _foreign(role, job):
        await _finish(row, roles.Fail("Ответила не та модель, ответ не использован"))
        return
    outcome = await role.apply(row, roles.Answer(job.get("text") or "", job))
    if isinstance(outcome, (roles.Done, roles.Fail)):
        await _finish(row, outcome)
    elif isinstance(outcome, roles.Wait):
        await sending.postpone(row, outcome.reason, outcome.seconds, error=None)
    elif outcome.memo is not None:
        await _again(row, outcome.reason, failure=False, memo=outcome.memo, correction=None)
    else:
        await _again(row, outcome.reason, correction=outcome.reason)


async def _permit(row: Row) -> None:
    if not active(row):
        raise sending.Superseded


def reason(row: Row, exc: Exception) -> str:
    """A private event names the kind of the error only: its text may quote the data. Broker refusals are our words."""
    if row.get("private") and not isinstance(exc, studio_broker.BrokerError):
        return f"Ошибка шага ({type(exc).__name__})"
    detail = getattr(exc, "detail", None)
    return detail if isinstance(detail, str) else f"Ошибка шага ({type(exc).__name__})"


async def step(row: Row) -> None:
    if not (role := active(row)):
        return
    try:
        if row["state"] == "queued":
            await _prepare(role, row)
        elif row["state"] == "running":
            await _apply(role, row)
        elif call := await _unprotected(role, row):
            await sending.give_up(call, "Прежний запрос не ограничен подпиской и не повторён. Сверьте запуск вручную")
        elif role.billing == "subscription_only" and not await _ready(role):  # the same request may go out again
            await sending.postpone(row, f"Очередь {role.queue} пока не готова", sending.PAUSE)
        else:
            await sending.recover(row, _permit)
    except sending.Superseded:
        raise
    except Exception as exc:
        log.warning("Role %s, event %s: %s", role.id, row["id"], type(exc).__name__)
        await failed(row, reason(row, exc))


async def intake() -> None:
    for role in list(roles.ROLES.values()):
        if role.intake and role.enabled():
            try:
                await role.intake()
            except Exception as exc:
                log.warning("Role %s intake: %s", role.id, type(exc).__name__)
