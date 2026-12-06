"""Какой предварительный ответ дать на голосовую команду: по сути или «передала Dot».

Маршрут не меняется: задача всегда уходит исполнителю (см. `preliminary`).
Арифметика, общий факт, перевод, справка — мозг отвечает сразу сам (живой замер
06.12.2026: 3 мин 24 с на «17 в квадрате сколько» у исполнителя). Классификатор
консервативен: свежие внешние факты (`external_facts`), поручения про dot, личная
память и любой глагол действия — только короткое «передала Dot».
"""
from __future__ import annotations

import re

from vera_shared.voice_help.fact_route import external_facts
from vera_shared.voice_help.policy import routes_to_dot

#: Ответ мозга «не мне»: по сути не отвечаем, только «передала Dot».
QUICK_DECLINE = "NEED_EXECUTOR"
QUICK_MAX_CHARS = 160
QUICK_MAX_WORDS = 24

_LEAD = re.compile(
    r"^(?:\s*(?:вера|срочно|мне нужна помощь|подскажи(?:те)?|скажи(?:те)?|пожалуйста)"
    r"\s*[,:.!—-]?\s*)+", re.I)
_ACTION = re.compile(
    r"(?<!\w)(?:напиш|отправ|пошли|перешли|ответь|позвон|созда|сдела|закаж|куп|оплат|"
    r"удал|откро|откры|запуст|задепло|депло|провер|найди|поищи|посмотр|напомн|постав|"
    r"запиш|запомн|добав|измен|исправ|почин|обнов|закро|закры|отмен|заброн|сохран|"
    r"скача|загруз|включ|выключ|передай|назнач|разбер|глянь|прочита|прочти|спрос|узнай|"
    r"send|write|create|delete|open|deploy|check|remind|book|buy|pay)\w*", re.I)
_PERSONAL = re.compile(
    r"(?<!\w)(?:мо[йяеёи]\w*|наш\w*|у меня|у нас|нам|нас|мы|я|помни\w*|вспомн\w*|"
    r"обсужда\w*|договор\w*|решили|говорил\w*|писал\w*|my|our|we|remember)(?!\w)", re.I)
_VOLATILE = re.compile(
    r"(?<!\w)(?:сейчас|сегодня|вчера|завтра|текущ\w*|актуальн\w*|последн\w*|"
    r"now|today|yesterday|tomorrow|current|latest|стоит|стоимост\w*|цен[аыуе]\w*|"
    r"курс\w*|price|cost|rate)(?!\w)", re.I)
_ARITHMETIC = re.compile(
    r"\d.*(?:[-+*/×÷^=]|плюс|минус|умнож|раздел|делить|квадрат|куб|степен|корень|"
    r"процент|plus|minus|times|divided|squared|root|percent)"
    r"|(?:корень|квадрат|куб|процент|root|squared).*\d", re.I)
_QUESTION = re.compile(
    r"(?<!\w)(?:сколько|чему равн\w*|что так\w*|что значит|что означает|кто так\w*|"
    r"кто был\w*|кто написал|кто изобр\w*|как переводится|как будет|как сказать|"
    r"как пишется|переведи|перевод|когда был\w*|когда родил\w*|где находится|"
    r"столица|почему|зачем|объясни|какой|какая|какое|какие|"
    r"what|who|how many|how much|translate|why|define)(?!\w)", re.I)
_TRANSLATE_MONEY = re.compile(r"(?<!\w)переведи\w*\s+(?:\d|деньг|сумм|на карт|на сч)", re.I)


def quick_text(instruction: str) -> str:
    """Поручение без обращения и служебного «срочно»."""
    return _LEAD.sub("", instruction or "").strip()


def quick_question(instruction: str) -> bool:
    """Короткий вопрос, на который мозг ответит сам, без действий во внешнем мире."""
    text = quick_text(instruction)
    if not text or len(text) > QUICK_MAX_CHARS or len(text.split()) > QUICK_MAX_WORDS:
        return False
    if external_facts(text) or routes_to_dot(text) or _TRANSLATE_MONEY.search(text):
        return False
    if _ACTION.search(_QUESTION.sub(" ", text)) or _PERSONAL.search(text) or _VOLATILE.search(text):
        return False
    return bool(_ARITHMETIC.search(text) or _QUESTION.search(text) or text.endswith("?"))


def quick_declined(answer: str) -> bool:
    """Мозг сам признал, что вопрос не для быстрого ответа (или ответа нет)."""
    return not answer.strip() or QUICK_DECLINE in answer
