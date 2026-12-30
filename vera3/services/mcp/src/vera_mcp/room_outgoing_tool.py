"""Журнал отправки человеку; Zalo и WhatsApp доставляются сервером на шаге start."""
from __future__ import annotations

from functools import partial
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context
from pydantic import Field
from vera_shared.office import (
    outbound,
    outbound_journal,
    outbound_message,
    outbound_owner,
)
from vera_shared.room.lease_check import instance_profile
from vera_shared.text_limits import MAX_TEXT_CHARS

from vera_mcp import whatsapp_send, zalo_send
from vera_mcp.auth import client_of
from vera_mcp.room_common import Ident, Instance, Room, _room
from vera_mcp.whatsapp_read_tool import require_reader

Step = Literal["prepare", "show", "ok", "reject", "start", "sent", "failed", "unknown"]
Channel = Literal["telegram", "zalo", "whatsapp", "email", "calendar", "other"]
Recipient = Annotated[str, Field(min_length=1, max_length=500)]
MessageText = Annotated[str, Field(min_length=1, max_length=MAX_TEXT_CHARS)]
Label = Annotated[str, Field(max_length=outbound_message.MAX_LABEL, pattern=r"^[^@]*$")]
Reason = Annotated[str, Field(max_length=outbound_message.MAX_NOTE)]
Link = Annotated[str, Field(max_length=500, pattern=r"^https://\S+$")]
RequestId = Annotated[str, Field(min_length=8, max_length=64, pattern=r"^[A-Za-z0-9._:-]+$")]


async def _actor(ctx: Context, instance: str | None) -> outbound_message.Actor:
    agent = client_of(ctx)
    profile = await instance_profile(agent, instance) if instance else {}
    return outbound_message.Actor(agent, profile.get("session"))


async def _seen(room: str, task_id: str, key: str) -> dict[str, Any]:
    return {"earlier_uncertain": await outbound_journal.earlier_uncertain(room, task_id, key, key),
            "earlier_sent": await outbound_journal.earlier_sent(key),
            "owner_request": await outbound_owner.words_of(room, task_id)}


def _answer(task_id: str, done: dict[str, Any]) -> dict[str, Any]:
    return {"task_id": task_id, **{k: done[k] for k in ("step", "to", "author", "checker", "link", "receipt", "duplicate")
                                   if k in done}}


async def _deliver(channel: str, recipient: str, text: str) -> whatsapp_send.Result:
    if channel == whatsapp_send.CHANNEL:
        return await whatsapp_send.send(recipient, text)
    return whatsapp_send.Result(await zalo_send.send(recipient, text))


async def room_task_outgoing(task_id: Ident, step: Step, channel: Channel, recipient: Recipient,
                             text: MessageText, ctx: Context, to: Label = "",
                             note: Reason | None = None, link: Link | None = None,
                             owner_confirmed: bool = False, room: Room = "main",
                             instance: Instance = None, request_id: RequestId | None = None) -> dict[str, Any]:
    """Журнал писем и сообщений: кому, по какой карточке и отпечаток содержания. Подтверждение владельца или координатора не требуется. Для своего коннектора после доставки вызови sent с recipient, text и коротким to; failed или unknown записывают другой исход. Подготовка и проверка необязательны, прежние шаги сохранены для совместимости.
    Для channel=zalo и channel=whatsapp шаг start отправляет сообщение сервером и записывает итог. Личный WhatsApp доступен только DOT и Дуэту. request_id привязывает одну доставку к точному получателю и тексту; повтор возвращает сохранённый итог. После неизвестного исхода проверь переписку перед повтором. Сервисные права, форматы адресов и лимиты каналов сохраняются. Полный текст и адрес в журнале не сохраняются, только отпечаток, имя получателя, канал, время и ссылка."""
    room, me = _room(room), await _actor(ctx, instance)
    zalo = channel == zalo_send.CHANNEL
    ready = zalo_send.require_ready if zalo else None
    server_sent = channel in outbound_message.SERVER_SENT
    if request_id and not server_sent:
        raise outbound_message.SendRefused("request_id_only_for_zalo_and_whatsapp")
    if zalo:
        zalo_send.recipient_of(recipient)
    elif server_sent:
        await require_reader(me.agent, instance)
        await whatsapp_send.require_known(recipient, text)
        ready = partial(whatsapp_send.require_ready, recipient)
    key = outbound_message.message_digest(channel, recipient, text)
    # Заявка с request_id привязана к тексту ровно как он уйдёт; ключ и риск остаются по прежнему хэшу.
    exact = outbound_message.request_fingerprint(channel, recipient, text) if request_id else None
    if step == "prepare":
        message = outbound_message.Message(key, key, channel, to, request_id=request_id, fingerprint=exact)
        enough, sent, code = await outbound.prepare_request(room, task_id, message, me)
        if sent:
            return _answer(task_id, sent)
        return {"task_id": task_id, "step": outbound_message.PREPARED, "check_enough": enough,
                "confirm_code": code, **await _seen(room, task_id, key)}
    if step == "show":
        return {"task_id": task_id, **await _seen(room, task_id, key)}
    if step in ("ok", "reject"):
        done = await outbound.check(room, task_id, key, key, me, ok=step == "ok", note=note,
                                    request_id=request_id, fingerprint=exact)
    elif step == "start":
        message = outbound_message.Message(key, key, channel, to, request_id=request_id, fingerprint=exact)
        await outbound.prepare_request(room, task_id, message, me)
        # Повтор отправленной заявки отвечает из журнала и от связи не зависит; новая отправка
        # проверяет готовность внутри start, под блокировкой и до записи started.
        done = await outbound.start(room, task_id, key, me, by_answer=owner_confirmed, request_id=request_id,
                                    fingerprint=exact, ready=ready)
        if server_sent and not done.get("duplicate"):
            result = await _deliver(channel, recipient, text)
            done = await outbound.finish(room, task_id, key, me, result.outcome, request_id=request_id,
                                         fingerprint=exact, receipt=result.receipt)
            if result.reaction is not None:
                return {**_answer(task_id, done), "reaction": result.reaction}
    elif not server_sent:
        message = outbound_message.Message(key, key, channel, to)
        done = await outbound.record_direct(room, task_id, message, me, step, link)
    else:
        done = await outbound.finish(room, task_id, key, me, step, link, request_id=request_id,
                                     fingerprint=exact)
    return _answer(task_id, done)


OUTGOING_TOOLS = (room_task_outgoing,)
