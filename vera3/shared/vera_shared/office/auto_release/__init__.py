"""Выпуск по зелёному CI без человека: слить, дождаться выкладки, закрыть карточку (docs/office-auto-release.md)."""
from __future__ import annotations

#: держатель карточки на время выпуска; не исполнитель и не проверяющий. Здесь, а не в config: имя знают все службы
#: Офиса, а переключатель читает только бот
NAME = "office-release"
#: Запись журнала о слитом и выложенном PR: её пишет cards.finish, читает office/delivered.py
ACTION = "auto_release"
DEPLOYED = "deployed"
#: Запись журнала о PR, сданном через room_task_qa_submit: её пишет room/qa_submit.py, читает cards.py
HAND_IN = "pr_handed_in"
