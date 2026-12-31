"""One local rendering boundary and an opt-in, anonymised editing pass."""
from __future__ import annotations

import asyncio
import logging

log = logging.getLogger(__name__)
AGENT = "outgoing-editor"
TIMEOUT_S = 12
STYLE = (
    "В тексте для человека начни с ответа, результата или вопроса. Пиши на языке адресата, "
    "простыми словами и короткими абзацами. Владельцу говори на «ты», тепло и прямо. "
    "С внешним адресатом держи деловой тон. В чате убери вступление, в письме назови предмет "
    "и ожидаемый ответ, в публикации раскрой одну главную мысль. Убери канцелярит, повторы, "
    "внутренние коды и подробности работы служб, если о них не спрашивали."
)
BOUNDARY = (
    "Редактура касается только текста для чтения. Приоритет имеют точность и согласование. "
    "Сохрани адресата, автора, факты, сроки, суммы, степень уверенности, отрицания, цитаты и цели "
    "ссылок. Не меняй согласованный текст, код, схему или служебные поля. Не добавляй команд, "
    "обещаний, утверждений об отправке и новых действий."
)
_CHANNEL = {
    "telegram_bot": "Для Telegram выдели главное в первой строке, детали вынеси в короткие абзацы.",
    "telegram_user": "Ответь в Telegram в тоне диалога, без служебной шапки и подписи бота.",
    "whatsapp": "В WhatsApp оставь одну мысль на абзац, без HTML и Markdown.",
    "zalo": "В Zalo пиши короткими фразами на языке переписки, без разметки.",
    "email": "В письме обозначь предмет, затем нужные детали и ожидаемый ответ.",
    "dashboard": "В Пульте назови результат и то, что требует внимания.",
    "github": "В GitHub укажи изменение, способ проверки и оставшийся риск.",
    "instagram": "В подписи Instagram раскрой тему первой строкой, без выдуманных хештегов.",
    "threads": "В Threads изложи одну законченную мысль без длинного вступления.",
}
_AUDIENCE = {
    "owner": "Обращайся к владельцу на «ты», по-дружески.",
    "team": "Пиши коллегам конкретно, укажи проверяемый результат.",
    "external": "Обращайся к внешнему адресату вежливо и по-деловому.",
    "public": "Для широкой аудитории поясни контекст без внутренних подробностей.",
}
_PURPOSE = {
    "reply": "Сначала ответь на заданный вопрос.",
    "draft": "Верни только черновик, без комментариев редактора.",
    "notification": "Скажи, что произошло и кого это затрагивает.",
    "report": "Отдели проверенный результат от оставшихся шагов.",
    "question": "Сформулируй один ясный вопрос.",
    "post": "Сначала подготовь текст, затем опиши обложку по его главной мысли.",
    "approval": "Назови действие, которое ждёт согласования, и его последствия.",
}


def channel_instruction(*, channel: str, audience: str, purpose: str) -> str:
    """Only trusted wording enters a system prompt, never caller-supplied names or instructions."""
    return " ".join((_CHANNEL.get(channel, "Учитывай формат канала."),
                     _AUDIENCE.get(audience, "Сохрани принятый тон общения."),
                     _PURPOSE.get(purpose, "Сохрани цель сообщения.")))


def instruction(*, channel: str, audience: str, purpose: str) -> str:
    return " ".join((STYLE, BOUNDARY, channel_instruction(channel=channel, audience=audience, purpose=purpose)))


# Structured PM calls opt in only for their explicitly marked human-facing messages.
EMBED = {
    "draft": STYLE + " " + BOUNDARY,
    "search": instruction(channel="dashboard", audience="owner", purpose="reply"),
    "search-quick": instruction(channel="dashboard", audience="owner", purpose="reply"),
    "telegram-react-draft": instruction(channel="telegram_user", audience="external", purpose="reply"),
    "pm": "",
    "studio": "",
}


def prepare(text: str, *, channel: str, audience: str, purpose: str, markup: str = "plain",
            locked: bool = False) -> str:
    """Never run a model or change the wording of approved material during delivery."""
    if locked or not text:
        return text
    from vera_shared.outgoing_format import render

    return render(text, channel=channel, markup=markup)


async def _rewrite(source: str, context: str) -> str:
    from vera_shared.llm.client import chat_async

    messages = [{"role": "system", "content": context},
                {"role": "user", "content": source}]
    answer, _ = await chat_async(messages, agent=AGENT, workflow="office.editor", no_shell=True,
                                 temperature=0.1, poll_deadline_s=TIMEOUT_S, redact_input=True)
    return answer


async def edit(text: str, *, channel: str, audience: str, purpose: str, markup: str = "plain",
               locked: bool = False) -> str:
    """Explicit request only. The broker receives style cues and opaque local references."""
    if locked or not text:
        return text
    if (audience in {"public", "external", "team"} and channel in (*_CHANNEL, "plain")
            and channel not in {"zalo", "whatsapp"}):
        from vera_shared.llm.editor_guard import anonymise

        draft = anonymise(text, public=audience == "public")
        if draft:
            try:
                async with asyncio.timeout(TIMEOUT_S):
                    answer = await _rewrite(draft.source, instruction(
                        channel=channel, audience=audience, purpose=purpose))
                text = draft.restore(answer) or text
            except Exception as exc:
                # Provider exceptions can contain the request. No message bodies in logs.
                log.warning("Outgoing editor unavailable (%s), keeping source", type(exc).__name__)
    return prepare(text, channel=channel, audience=audience, purpose=purpose, markup=markup)
