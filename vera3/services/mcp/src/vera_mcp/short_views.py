"""Короткие ответы Офиса: в них только то, что нужно для следующего шага."""
from __future__ import annotations

from typing import Any

from vera_shared.room.task_steps import steps_count

from vera_mcp.tool_names import new_names

TITLE_CHARS, NEXT_CHARS, MESSAGE_CHARS = 80, 100, 180
PASSPORT_DUE = "Обнови паспорт через room_executor_report: модель, компьютер, лимиты."


def cut(text: str | None, limit: int) -> str:
    flat = " ".join((text or "").split())
    return flat if len(flat) <= limit else flat[:limit - 1].rstrip() + "…"


def filled(fields: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in fields.items() if value not in (None, "", [], {})}


def card_line(task: dict[str, Any]) -> str:
    """id | название | статус | держатель | следующий шаг, у карточки с шагами в конце «шаги сделано/всего»"""
    holder = (task.get("holder_session") or task["lease_holder"]) if task.get("lease_holder") else "свободна"
    count = steps_count(task.get("steps"))
    return " | ".join((task["task_id"], cut(task.get("title"), TITLE_CHARS) or "без названия",
                       task["status"], holder, cut(task.get("next_action"), NEXT_CHARS) or "шаг не указан",
                       *([f"шаги {count}"] if count else [])))


def short_question(question: dict[str, Any]) -> dict[str, Any]:
    return filled({"qid": question["qid"], "status": question.get("status"), "question": question["question"],
                   "answers": [answer["text"] for answer in question.get("answers") or []]})


def taken_card(task: dict[str, Any]) -> dict[str, Any]:
    """Карточка, которую агент только что взял: по ней он сразу начинает работу."""
    return filled({
        "task_id": task["task_id"], "title": task["title"], "project": task["project"],
        "status": task["status"], "fencing_token": task["fencing_token"], "lease_until": task["lease_until"],
        "next_step": task["next_action"], "brief": task.get("brief"), "steps": task.get("steps"), "estimate_hours": task.get("estimate_hours"),
        "pm_work_estimate": task.get("pm_work_estimate"),
        "answers": [short_question(q) for q in task.get("answered_questions") or []],
        "access": (task.get("access_guide") or {}).get("url")})


def taken_batch(batch: dict[str, Any] | None) -> dict[str, Any]:
    if not batch:
        return {}
    return {"batch": {**batch, "rule": new_names(batch["rule"]), "tasks": [taken_card(task) for task in batch["tasks"]]}}


def short_message(message: dict[str, Any]) -> dict[str, Any]:
    return filled({"id": message["id"], "from": message.get("session") or message["from"], "to": message["to"],
                   "task_id": message["task_id"], "status": message["status"],
                   "text": message["body"], "cut": message.get("truncated") or None})


def passport_hint(result: dict[str, Any]) -> dict[str, str]:
    return {"passport": PASSPORT_DUE} if result.get("passport_request") else {}
