"""Предпросмотр исходящего сообщения по карточке. Адрес доставки инструменту не нужен."""
from __future__ import annotations

from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, StrictInt
from vera_shared import outgoing_editor, outgoing_format
from vera_shared.db.engine import get_session
from vera_shared.room.personal import is_personal
from vera_shared.room.task_errors import PersonalCard, TaskNotFound
from vera_shared.room.task_store import get_task_row
from vera_shared.telegram_text import hidden_links
from vera_shared.text_limits import MAX_TEXT_CHARS

from vera_mcp.room_caller import current_caller
from vera_mcp.room_common import Ident, Instance, Room, _room
from vera_mcp.room_message_format import add_figures, mail_parts, size_issue

Channel = Literal["telegram_bot", "telegram_user", "whatsapp", "zalo", "email",
                  "dashboard", "threads", "instagram", "github", "plain"]
Audience = Literal["owner", "team", "public", "external"]
Purpose = Literal["reply", "draft", "notification", "report", "question", "post", "approval"]
Text = Annotated[str, Field(min_length=1, max_length=MAX_TEXT_CHARS)]
Line = Annotated[str, Field(min_length=1, max_length=180, pattern=r"^[^\x00-\x1f\x7f]+$")]


class ChartItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: Annotated[str, Field(min_length=1, max_length=60, pattern=r"^[^\x00-\x1f\x7f]+$")]
    value: StrictInt | Annotated[FiniteFloat, Field(strict=True)]


async def _personal(room: str, task_id: str, channel: Channel) -> bool:
    caller = current_caller()
    if caller is None:
        raise ToolError("Нужна регистрация исполнителя в Офисе.")
    async with get_session() as db:
        card = await get_task_row(db, room, task_id)
        if card is None:
            raise TaskNotFound(room, task_id)
        personal = is_personal(card)
    if personal and not caller.personal:
        raise PersonalCard(task_id)
    if channel == "whatsapp" and not caller.personal:
        raise ToolError("not_allowed: Личный WhatsApp доступен только DOT и Дуэту.")
    return personal or channel in ("whatsapp", "zalo")


def _markup(channel: Channel) -> str:
    if channel in ("email", "dashboard", "telegram_bot"):
        return "html"
    if channel in ("telegram_user", "github"):
        return "markdown"
    return "plain"


async def room_task_prepare_message(
    task_id: Ident, channel: Channel, audience: Audience, purpose: Purpose, text: Text, ctx: Context,
    subject: Line | None = None, recipient_name: Line | None = None,
    chart_items: Annotated[list[ChartItem] | None, Field(min_length=1, max_length=20)] = None,
    caption: bool = False,
    locked: bool = False, ai: bool = False, anonymized: bool = False,
    room: Room = "main", instance: Instance = None,
) -> dict[str, Any]:
    """Подготовь сообщение Веры перед внешней отправкой. Инструмент ничего не отправляет.
    Укажи карточку, канал, аудиторию, цель и черновик. Для письма передай тему subject,
    используй html и plain как две версии письма. recipient_name только подпись, адрес выбирай отдельно.
    Для сравнения в отчёте или посте укажи chart_items с сопоставимыми числами value из источника
    и единицей измерения в каждой подписи label. Диаграмму или короткий список выберу по цели и месту.
    Для подписи к вложению Telegram укажи caption=true. Ссылки передавай на понятных словах.
    ai=true только для публичного либо обезличенного (anonymized=true) черновика без личных сведений.
    Личное, обращения к владельцу и согласованное готовятся локально. Для точного текста ставь locked=true.
    При ready=false устрани причину из warning. Проверь адрес и результат.
    Передавай готовый текст в room_task_outgoing с locked=true.
    Если нужны отдельные ссылки, прикрепи их до отправки, сам текст адресов не содержит."""
    personal = await _personal(_room(room), task_id, channel)
    if not text.strip():
        raise ToolError("Нужен непустой текст сообщения.")
    if locked and chart_items:
        raise ToolError("В согласованный текст нельзя добавлять график.")
    if channel == "email" and not (subject or "").strip():
        raise ToolError("Укажи тему письма в subject.")
    if subject and outgoing_format.link_fields(subject):
        raise ToolError("Перенеси ссылки из темы в текст письма.")
    if chart_items and any(not x.label.strip() or not x.label.isprintable()
                           or outgoing_format.link_fields(x.label) for x in chart_items):
        raise ToolError("Нужны однострочные подписи без ссылок.")
    markup = _markup(channel)
    links = outgoing_format.link_fields(text)
    use_ai = ai and not (personal or locked or audience == "owner") and (audience == "public" or anonymized)
    if use_ai:
        body = await outgoing_editor.edit(text, channel=channel, audience=audience, purpose=purpose, markup=markup)
    else:
        body = outgoing_editor.prepare(text, channel=channel, audience=audience, purpose=purpose,
                                       markup=markup, locked=locked)
    result: dict[str, Any] = {"channel": channel, "text": body, "links": links, "locked": True}
    if recipient_name:
        result["recipient_name"] = recipient_name
    if channel == "email":
        result.update(subject=subject, **mail_parts(body, locked))
    if chart_items:
        add_figures(result, [(item.label, item.value) for item in chart_items],
                    markup=markup, purpose=purpose, caption=caption)
    warnings = []
    if not result["text"].strip():
        warnings.append("В готовом сообщении нет текста.")
    if issue := size_issue(result["text"], channel, caption=caption):
        warnings.append(issue)
    if markup == "plain":
        try:
            outgoing_format.require_linkless(text)
        except ValueError:
            warnings.append("До отправки прикрепи ссылки из links отдельным полем, кнопкой или вложением.")
    if channel == "telegram_user" and [link[2] for link in hidden_links(result["text"])[1]] != [
            link["url"] for link in links]:
        warnings.append("Проверь ссылки Telegram. Нужны подписи на словах и адреса HTTPS без скобок.")
    result["ready"] = not warnings
    if warnings:
        result["warning"] = " ".join(warnings)
    return result
