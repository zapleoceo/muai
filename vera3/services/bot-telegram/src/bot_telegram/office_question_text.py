"""The words of one question in the owner's chat."""
from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared.db.models_room import RoomMessageRow
from vera_shared.db.models_room import RoomTaskQuestionRow as Question
from vera_shared.office import pm_engine
from vera_shared.office.machine_leads import TITLES
from vera_shared.redact_view import redact_view
from vera_shared.voice_help.send_policy import REPEAT_NOTE

from bot_telegram.office_receipts import HEADER

MAX_QUESTION = 3000  # one Telegram message also carries the title, the reason and the links


MAX_WORDS = 320


async def _words(db: AsyncSession, reply_id: int | None, note: str) -> str:
    reply = await db.get(RoomMessageRow, reply_id) if reply_id else None
    if not reply:
        return ""
    text = " ".join(redact_view(reply.body).split())
    if len(text) > MAX_WORDS:
        text = text[:MAX_WORDS - 1].rstrip() + "…"
    computer = pm_engine.lead_of(reply.in_reply_to)
    name = f"Куратор {TITLES.get(computer, computer)}" if computer else pm_engine.PRIVATE_RECIPIENTS[reply.from_agent]
    return f"{name}{note} {text}"


async def curator_words(db: AsyncSession, confirmed_id: int | None, advice_id: int | None) -> str:
    """Who confirmed that the work cannot go on without the owner and why, then the last advice."""
    found = (await _words(db, confirmed_id, ": нужно ваше решение."), await _words(db, advice_id, " советует:"))
    return "\n\n".join(filter(None, found))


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
    """written: the title and the text of PM. The first and the last line are read back by `recover`.

    PM writes the question anew and may drop what a curator said, so his words always follow the text of PM."""
    subject, prompt = written or _own_words(question, title, reason)
    if written and reason:
        prompt = f"{prompt}\n\n{reason}"
    note = "Напоминание: вопрос ждёт ответа больше суток.\n\n" if reminder else ""
    return (f"{HEADER}{question.qid} · {subject}\n\n{REPEAT_NOTE if repeat else ''}{note}{prompt}"
            "\n\nОтветьте на это сообщение.")
