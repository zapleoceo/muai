"""Выпуск по зелёному CI без человека: слить, дождаться выкладки, закрыть карточку (docs/office-auto-release.md)."""
from __future__ import annotations

#: держатель карточки на время выпуска; не исполнитель и не проверяющий. Здесь, а не в config: имя знают все службы
#: Офиса, а переключатель читают только бот и mcp
NAME = "office-release"
#: строка в сообщении слияния. Токен сервера выпущен на учётку владельца, автор слияния на GitHub их не различает
SIGNED = f"Слил сервер: {NAME}"
#: Запись журнала о слитом и выложенном PR: её пишет cards.finish, читает office/delivered.py
ACTION = "auto_release"
DEPLOYED = "deployed"
#: Запись журнала о PR, сданном через room_task_qa_submit: её пишет room/qa_submit.py, читает cards.py.
#: sha в ней есть, только если PR сдан сразу в автовыпуск: иначе версию называет заявка qa_submitted
HAND_IN = "pr_handed_in"
#: Возврат из выпуска с подтверждённым прежним держателем.
RETURN_AUTHOR = "release_return_author"
HAND_IN_ENDS = ("claimed", "handoff_accept", "resumed", "unblocked", "blocked", "paused", "released", "recovered")
