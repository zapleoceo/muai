"""Department service catalog, input normalization, and typed execution of output actions."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any

from fastapi import HTTPException
from fastapi.encoders import jsonable_encoder
from pydantic import AfterValidator, BaseModel, Field, ValidationError
from vera_shared.beer_ai import CAPTION_LIMIT, caption_problem
from vera_shared.redact_view import redact_tree

from dashboard.console import studio, studio_broker
from dashboard.console.department import adapters as ops
from dashboard.console.department import (
    editor_brief,
    editor_cover,
    editor_media,
    memory,
    public_releases,
    reads,
    threads_tools,
)
from dashboard.console.studio_team import sources
from dashboard.console.studio_team.plans import Form

Row = dict[str, Any]


@dataclass(frozen=True)
class Tool:
    title: str
    run: Callable[..., Awaitable[Any]]
    form: type[BaseModel] = Form
    write: bool = False
    dated: bool = False  # needs the planned time of the event, which the agent cannot choose


def _caption(text: str) -> str:
    """Checked with the arguments: nothing is ordered yet, so the agent is asked to correct the text."""
    if problem := caption_problem(text):
        raise ValueError(problem)
    return text


class EditorialPost(Form):
    target: editor_media.Target
    caption: Annotated[str, AfterValidator(_caption), Field(description=(
        f"Видимый текст без адресов не больше {CAPTION_LIMIT} знаков UTF-16. Не удлиняй его ради объёма. "
        "Ссылки только в виде [название источника или события](https://адрес), без скобок в адресе. "
        "Пиши AI латиницей. Сначала подготовь текст, затем подробное задание на обложку по главной мысли. "
        "Голоса и комментарии Hacker News нужны для отбора, "
        "в тексте их не упоминай."))]


_SERVICES = {"office": "Офис", "vera": "Вера", "broker": "Брокер", "knowledge": "Центр правды",
             "editor": "Публичные источники", "threads": "Threads"}
_TOOLS = {
    "office.queue": Tool("Очередь задач", ops.queue, ops.Queue),
    "office.task": Tool("Карточка задачи", ops.task, ops.Task),
    "office.create_task": Tool("Создать задачу", ops.create_task, ops.CreateTask, write=True),
    "office.sla": Tool("Сроки приёма задач", reads.sla, ops.Sla),
    "office.activity": Tool("Активность Офиса", reads.activity),
    "office.executors": Tool("Сессии исполнителей и задачи", reads.executors),
    "office.guards": Tool("Правила Офиса, изменения и срабатывания", reads.guards),
    "office.sites": Tool("Аналитика сайта", reads.analytics, reads.SiteQuery),
    "office.cloudflare": Tool("Состояние подключения Cloudflare", reads.cloudflare),
    "vera.search": Tool("Поиск по памяти Веры", memory.search, memory.Search),
    "vera.event": Tool("Полный текст события по event_id", memory.event, memory.Event),
    "vera.sources": Tool("Состояние источников", sources.runtime),
    "vera.hub": Tool("Подключения хаба", sources.access),
    "vera.settings": Tool("Параметры обработки", studio.studio_settings),
    "vera.connections": Tool("Серверы и клиенты хаба MCP", reads.connections),
    "vera.hublog": Tool("Журнал вызовов хаба MCP", reads.hublog),
    "broker.usage": Tool("Расходы Веры", studio_broker.usage),
    "broker.pool": Tool("Состояние пула ключей", studio_broker.pool),
    "broker.models": Tool("Каталог моделей", studio_broker.models),
    "broker.jobs": Tool("Запуски агентов", studio_broker.jobs),
    "broker.job": Tool("Результат запуска Vera Studio", studio.studio_result, reads.JobQuery),
    "knowledge.list": Tool("Список документов", ops.list_documents),
    "knowledge.read": Tool("Прочитать документ", ops.read_document, ops.ReadDocument),
    "knowledge.save": Tool("Сохранить документ. Поля title и text показываются как простой текст. "
                           "Оставь названия источников без адресов и разметки ссылок.",
                           ops.save_document, ops.SaveDocument, write=True),
    "editor.text_photo": Tool("Подготовить выпуск BEER AI", editor_media.queue, EditorialPost, write=True,
                              dated=True),
    "editor.cover": Tool("Обложка выпуска BEER AI", editor_cover.cover, editor_cover.Order, write=True, dated=True),
    "editor.public_search": Tool(
        "Новости окна выпуска из проверенных лент, интерес к ним, текст страниц первоисточников (page) "
        "и состояние выпуска: окно, адресаты, прошлая отправка (delivery)", editor_brief.search, dated=True),
    "editor.release_notes": Tool("Опубликованные релизы публичного репозитория", public_releases.releases,
                                 public_releases.ReleaseQuery),
}
_INTERNAL = frozenset({
    "labels", "headers", "metadata", "internal", "session", "account", "digest", "request_id",
    "workflow", "fencing_token", "client_id", "authorization", "cookie", "credentials",
    "password", "api_key", "secret", "token",
})

for _name, _title, _run, _form, _write in threads_tools.entries():
    _TOOLS[_name] = Tool(_title, _run, _form, write=_write)


def catalog() -> list[Row]:
    return [
        {"id": source, "title": title, "tools": [
            {"id": key, "title": tool.title, "write": tool.write,
             "schema": tool.form.model_json_schema()}
            for key, tool in _TOOLS.items() if key.startswith(source + ".")
        ]} for source, title in _SERVICES.items()
    ]


def is_write(tool: str) -> bool:
    return _TOOLS[tool].write


def _public(data: Any) -> Any:
    if isinstance(data, dict):
        return {k: _public(v) for k, v in data.items()
                if not k.startswith("_") and k.lower().replace("-", "_") not in _INTERNAL}
    if isinstance(data, list):
        return [_public(v) for v in data]
    return data


def normalize(source: str, kind: str, payload: Row) -> Row:
    """Use one JSON shape for source events, including manual and scheduled inputs."""
    if (not isinstance(source, str) or not source.strip() or not isinstance(kind, str)
            or not kind.strip() or not isinstance(payload, dict)):
        raise HTTPException(422, "Проверьте источник, вид события и данные")
    return redact_tree({"source": source.strip(), "kind": kind.strip(),
                        "payload": _public(jsonable_encoder(payload))})


def validate(tool: str, args: Row, *, document_ids: list[str] | None = None) -> Row:
    spec = _TOOLS.get(tool) if isinstance(tool, str) else None
    if spec is None:
        raise HTTPException(422, "Неизвестный инструмент")
    try:
        params = spec.form.model_validate(args).model_dump()
    except ValidationError as error:
        fields = ", ".join(".".join(map(str, e["loc"]))
                           + (f": {e['ctx']['error']}" if e["type"] == "value_error" else "") for e in error.errors())
        raise HTTPException(422, f"Проверьте аргументы {tool} ({fields})") from error
    if document_ids is not None and tool in ("knowledge.read", "knowledge.save"):
        creating = tool == "knowledge.save" and params["rev"] == 0
        if not creating and params["id"] not in document_ids:
            raise HTTPException(403, "Документ не назначен сотруднику")
    return params


async def execute(tool: str, args: Row, request_id: str, *, document_ids: list[str] | None = None,
                  scheduled_at: datetime | None = None) -> Row:
    params = validate(tool, args, document_ids=document_ids)
    spec = _TOOLS[tool]
    if spec.write:
        if not isinstance(request_id, str) or not request_id.strip():
            raise HTTPException(422, "Укажите идентификатор операции")
        params["request_id"] = request_id
    if spec.dated:
        if scheduled_at is None:
            raise HTTPException(422, "У события нет планового времени выпуска")
        params["scheduled_at"] = scheduled_at
    if tool == "knowledge.list":
        params["document_ids"] = document_ids
    data = await spec.run(**params)
    payload = {"items": data} if isinstance(data, list) else jsonable_encoder(data)
    return normalize(tool.partition(".")[0], tool, payload)["payload"]
