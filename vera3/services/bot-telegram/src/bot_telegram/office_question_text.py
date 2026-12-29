"""The words of one question in the owner's chat."""
from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_room import RoomMessageRow
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.office import pm_engine
from vera_shared.redact_view import redact_view
from vera_shared.voice_help.send_policy import REPEAT_NOTE

from bot_telegram.office_receipts import HEADER

MAX_QUESTION = 3000  # one Telegram message also carries the title, the reason and the links


async def curator_reason(db: AsyncSession, reply_id: int | None) -> str:
    """Who confirmed that the work cannot go on without the owner, and why."""
    reply = await db.get(RoomMessageRow, reply_id) if reply_id else None
    if not reply:
        return ""
    text = " ".join(redact_view(reply.body).split())
    if len(text) > 320:
        text = text[:319].rstrip() + "…"
    return f"{pm_engine.PRIVATE_RECIPIENTS[reply.from_agent]}: нужно ваше решение. {text}"


def _own_words(question: Question, title: str | None, reason: str) -> tuple[str, str]:
    """PM has not written the text: the owner gets the title of the card and the question itself."""
    subject = " ".join(redact_view(title).split()) if title and title != question.task_id else ""
    if len(subject) > 84:
        subject = subject[:83].rstrip() + "…"
    prompt = " ".join(redact_view(question.question).split())
    if len(prompt) > MAX_QUESTION:
        prompt = prompt[:MAX_QUESTION].rsplit(" ", 1)[0] + " … Полностью вопрос в карточке."
    return subject or "Нужен ваш ответ", f"{reason}\n\n{prompt}" if reason else prompt


def question_body(question: Question, title: str | None, *, written: tuple[str, str] | None = None,
                  reminder: bool = False, reason: str = "", repeat: bool = False) -> str:
    """written: the title and the text of PM. The first and the last line are read back by `recover`."""
    subject, prompt = written or _own_words(question, title, reason)
    note = "Напоминание: вопрос ждёт ответа больше суток.\n\n" if reminder else ""
    return (f"{HEADER}{question.qid} · {subject}\n\n{REPEAT_NOTE if repeat else ''}{note}{prompt}"
            "\n\nОтветьте на это сообщение.")
