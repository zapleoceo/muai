"""Тип вопросов владельцу в карточке задачи."""
from __future__ import annotations

from vera_shared.db.models_room import RoomTaskAnswerRow, RoomTaskQuestionRow

Questions = list[tuple[RoomTaskQuestionRow, list[RoomTaskAnswerRow]]]
