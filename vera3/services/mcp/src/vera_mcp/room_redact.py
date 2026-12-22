"""Маскирование свободного текста в выдаче комнаты. Идентификаторы, статусы,
fencing_token, аренда, время и ссылки не трогаются: хранится и сверяется сырое,
по ним работают идемпотентность и координатор."""
from __future__ import annotations

from collections.abc import Collection
from typing import Any

from vera_shared.redact_view import redact_fields

_MESSAGE_TEXT = ("body",)
_TASK_TEXT = ("title", "note", "next_action", "last_progress_text", "waiting_reason")
_EVENT_TEXT = ("text",)
_QUESTION_TEXT = ("question",)
# Свободный текст внутри event.data: до/после правки метаданных, заметка, причина, передача.
_DATA_TEXT = ("next_action", "title", "note", "reason", "result", "question", "text")
# Личная карточка и входящая без подтверждения: номер, статус, проект, время и держатель. Список
# разрешающий: новое поле карточки остаётся закрытым, пока его сюда не добавят.
_OPEN_TASK = ("task_id", "room", "status", "project", "lease_holder", "holder_session", "lease_until",
              "updated_at", "last_progress_at", "next_checkpoint_at", "waiting_until")
_OPEN_MESSAGE = ("id", "room", "message_id", "from", "session", "to", "task_id", "in_reply_to", "status", "at")
_OPEN_EVENT = ("id", "room", "task_id", "at", "kind", "agent", "session")
_OPEN_QUESTION = ("qid", "room", "task_id", "status", "asked_by", "asked_at", "acked_at")
PRIVATE_NOTICE = ("Текст закрыт: карточка личная или создана по сообщению без подтверждения источника. Он доступен "
                  "держателю, назначенному ответственному, Дуэту, DOT и исполнителю с допуском.")


def _refs(refs: Any) -> Any:
    if not isinstance(refs, list):
        return refs
    return [redact_fields(r, ("excerpt",)) if isinstance(r, dict) else r for r in refs]


def _sealed(item: dict[str, Any], allowed: tuple[str, ...]) -> dict[str, Any]:
    return {key: item[key] for key in allowed if key in item} | {"private": True}


def _pickup(m: dict[str, Any]) -> bool:
    """Адресный запрос сервера называет только сессию и номер карточки."""
    return m.get("from") == "office_dashboard" and str(m.get("message_id") or "").startswith("inbox-issue-")


def message_view(m: dict[str, Any], max_body_chars: int = 0, hidden: Collection[str] = ()) -> dict[str, Any]:
    if m.get("task_id") in hidden and not _pickup(m):
        # truncated=False: дочитывать нечего, курсор может идти дальше.
        return {**_sealed(m, _OPEN_MESSAGE), "body": PRIVATE_NOTICE, "truncated": False}
    out = redact_fields(m, _MESSAGE_TEXT)
    body = out["body"]
    truncated = max_body_chars > 0 and len(body) > max_body_chars
    return {**out, "body": body[:max_body_chars] if truncated else body,
            "truncated": truncated}


def messages_view(items: list[dict[str, Any]], max_body_chars: int = 0, hidden: Collection[str] = ()
                  ) -> list[dict[str, Any]]:
    return [message_view(m, max_body_chars, hidden) for m in items]


def task_view(t: dict[str, Any] | None, hidden: Collection[str] = ()) -> dict[str, Any] | None:
    if t is None:
        return None
    if t.get("task_id") in hidden:
        return _sealed(t, _OPEN_TASK)
    out = redact_fields(t, _TASK_TEXT)
    if "refs" in t:
        out["refs"] = _refs(t["refs"])
    if "answered_questions" in t:  # выдача claim: текст вопроса и ответов владельца
        out["answered_questions"] = questions_view(t["answered_questions"] or [])
    return out


def tasks_view(items: list[dict[str, Any]], hidden: Collection[str] = ()) -> list[dict[str, Any]]:
    return [task_view(t, hidden) for t in items]


def _data(data: Any) -> Any:
    if not isinstance(data, dict):
        return data
    out = redact_fields(data, _DATA_TEXT)
    for side in ("before", "after"):
        if isinstance(data.get(side), dict):
            out[side] = redact_fields(data[side], _DATA_TEXT)
    if "refs" in data:
        out["refs"] = _refs(data["refs"])
    return out


def events_view(items: list[dict[str, Any]], *, private: bool = False) -> list[dict[str, Any]]:
    if private:
        return [_sealed(e, _OPEN_EVENT) for e in items]
    return [{**redact_fields(e, _EVENT_TEXT), "data": _data(e.get("data"))} if "data" in e
            else redact_fields(e, _EVENT_TEXT) for e in items]


def question_view(q: dict[str, Any]) -> dict[str, Any]:
    masked = redact_fields(q, _QUESTION_TEXT)
    if "answers" in q:
        masked["answers"] = [redact_fields(a, ("text",)) for a in q["answers"] or []]
    return masked


def questions_view(items: list[dict[str, Any]], *, private: bool = False) -> list[dict[str, Any]]:
    if private:
        return [_sealed(q, _OPEN_QUESTION) for q in items]
    return [question_view(q) for q in items]
