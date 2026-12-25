"""Предварительный ответ Веры на голосовую команду и его проверка исполнителем.

Решение владельца 06.12.2026: Вера отвечает сразу сама (одно сообщение, ≤10 с),
а задача всё равно уходит исполнителю — на проверку и дополнение. Исполнитель
закрывает задачу `done`:

* первая строка текста ровно `CONFIRM_MARK` — предварительный ответ верен,
  второго сообщения нет (`confirm_preliminary`, исход `CONFIRMED_OUTCOME`);
* иначе дополнение/исправление — `owner_result`, уходит владельцу одним
  сообщением через обычную квитанцию исполнителя. Сам note владельцу не уходит.

Подтверждать можно только реально доставленный (`sent` с message_id) ответ по
сути (`ANSWER`). «Завела задачу для Dot» (`HANDOFF`) и неясная отправка — не ответ:
владелец получает `owner_result`, сам предварительный ответ или строку со ссылкой на карточку.
Квитанция — ключ `PRELIMINARY_KEY` в `voice_command_queue.source`, отдельный от
`delivery` финала исполнителя (те же `claim`/`settle`).
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from vera_shared.redact import redact_secrets
from vera_shared.voice_help.delivery_claim import update_source
from vera_shared.voice_help.fact_route import PREFIX as FRESH_PREFIX
from vera_shared.voice_help.fact_route import fresh_answer

PRELIMINARY_KEY = "preliminary"
CONFIRM_MARK = "VERA_PRELIMINARY_CONFIRMED"
CONFIRMED_OUTCOME = "preliminary_confirmed"
ANSWER, HANDOFF = "answer", "handoff"
#: Строки протокола исполнителя; владельцу их не показываем ни по какому пути.
INTERNAL_MARKERS = (FRESH_PREFIX.strip(), CONFIRM_MARK)
PREVIEW_CHARS = 400
TEXT_CHARS = 3000


#: Открыто окно IT STEP: ни цитаты, ни обещания исполнителя, пока тема поручения неизвестна.
NEUTRAL_ACK = "Запрос приняла, отвечу здесь."


def handoff_text(instruction: str) -> str:
    return (f"Поняла: «{redact_secrets(instruction)[:200]}». "
            "Завела срочную задачу для Dot, результат пришлю сюда.")


def internal_marker(text: str) -> bool:
    """Служебный маркер протокола в тексте для владельца — такое не отправляется."""
    return any(line.lstrip().startswith(INTERNAL_MARKERS) for line in (text or "").splitlines())


def clean_protocol(text: str) -> str:
    """Текст исполнителя без строк протокола: формальность правит текст, а не прячет ответ."""
    answer = fresh_answer(text)
    if answer is not None:
        text = f"{text[:text.index(INTERNAL_MARKERS[0])]}\n{answer}"
    return "\n".join(line.replace(CONFIRM_MARK, "").rstrip() for line in text.splitlines()
                     if line.replace(CONFIRM_MARK, "").strip() or CONFIRM_MARK not in line).strip()


def confirms_preliminary(text: str) -> bool:
    lines = (text or "").strip().splitlines()
    return bool(lines) and lines[0].strip() == CONFIRM_MARK


def confirmable(source: dict[str, Any] | None) -> bool:
    prelim = (source or {}).get(PRELIMINARY_KEY)
    if not isinstance(prelim, dict):
        return False
    message_id = prelim.get("message_id")
    return (prelim.get("kind") == ANSWER and prelim.get("state") == "sent"
            and type(message_id) is int and message_id > 0)


def preliminary_note(prelim: dict[str, Any] | None) -> str:
    """Строка для задачи в комнате: что владелец уже получил и как закрыть задачу."""
    if not prelim:
        return ""
    text = redact_secrets(str(prelim.get("text") or ""))
    if len(text) > PREVIEW_CHARS:
        text = text[:PREVIEW_CHARS - 1] + "…"
    if confirmable({PRELIMINARY_KEY: prelim}):
        return (f"Вера уже отправила владельцу предварительный ответ: «{text}». "
                "Проверь и при необходимости дополни. Верно — done с первой строкой "
                f"{CONFIRM_MARK} (владельцу ничего не уйдёт). Нужна правка или "
                "дополнение — done с ответом в owner_result, он уйдёт владельцу одним сообщением.")
    return ("Вера сообщила владельцу только, что поручение принято (ответа по сути нет "
            "или его доставка не подтверждена). Выполни и закрой done с ответом в owner_result; "
            f"{CONFIRM_MARK} здесь не годится.")


async def confirm_preliminary(command_id: str, state: str, now: datetime,
                              outcome: str = CONFIRMED_OUTCOME) -> bool:
    """Владелец ответ уже получил: закрыть строку без второй отправки и без delivery."""
    return await update_source(command_id, {"execution_outcome": outcome},
                               only_state=state, help_state="closed", status="done",
                               answered_at=now, instruction="", updated_at=now)
