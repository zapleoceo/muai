"""A short question that names a step of the owner but not its subject: «Удалить?», «Отправляем ему?», "Send it?".

What would be deleted, sent, opened or paid cannot be seen from it, so it stays with the owner. A question with a
subject («Удалить лишнюю строку?») is work and is judged by the usual words of `pm_consent`.
"""
from __future__ import annotations

import re

_DELETE = (r"удал(?:ить|я(?:ть|ем|ю)|им|ю|ение|яй|и)|стереть|стира(?:ть|ем|ю)|сотр(?:[её]м|у)|уничтож(?:ить|а(?:ть|ем)|им)|"
           r"снести|сносим|снес[её]м|очист(?:ить|им)|очища(?:ть|ем)|видал(?:ити|яти|яємо|имо)|"
           r"delet(?:e|ing)|remov(?:e|ing)|wipe|erase|purge")
_SEND = (r"отправ(?:ить|ля(?:ть|ем|ю)|им|лю|ка|ку)|отослать|отсыла(?:ть|ем|ю)|отошл(?:[её]м|ю)|послать|посыла(?:ть|ем|ю)|"
         r"пошл(?:[её]м|ю)|переслать|пересыла(?:ть|ем|ю)|перешл(?:[её]м|ю)|(?:на)?писать|(?:на)?пиш(?:ем|у)|ответ(?:ить|им)|"
         r"отвеча(?:ть|ем|ю)|надіслати|відправ(?:ити|имо|ляти|ляємо)|send(?:ing)?|reply|respond")
_GRANT = (r"выда(?:ть|вать|[её]м|дим|ча|чу)|да(?:ть|[её]м|дим|вать)|предостав(?:ить|им|ля(?:ть|ем))|в?пус(?:тить|тим|ка(?:ть|ем))|"
          r"открыва(?:ть|ем)|открыть|откроем|видати|надати|grant(?:ing)?|give")
_PAY = r"о?пла(?:тить|тим|чу|та|ту|чива(?:ть|ем))|заплат(?:ить|им)|плат(?:им|ить)|перевести|переводим|перевед[её]м|pay(?:ing)?"
_GRANT_ALONE = r"открыва(?:ть|ем)|открыть|откроем"  # «Открыть?» may be a page, so the access must be named
_ACCESS = r"доступ\w*|права?|access|permissions?"
_FILLER = (r"а|и|ну|так|да|нет|не|ли|или|либо|or|and|not|no|yes|мы|вы|ты|я|we|you|i|можно|можем|могу|нужно|надо|стоит|пора|"
           r"should|shall|can|could|may|must|do|to|мне|нам|вам|тебе|его|её|ее|их|это|этот|эту|эти|этого|вс[её]|все|"
           r"ему|ей|им|туда|сюда|it|this|that|these|them|him|her|all|the|сейчас|уже|теперь|тогда|сразу|пока|потом|позже|"
           r"сегодня|завтра|now|then|later|today|tomorrow|already|оставить|оставляем|оставим|подождать|подожд[её]м|жд[её]м|"
           r"keep|wait|leave|готово|готов|готова|сделано|done|ready|ok|okay|ок|пожалуйста|please|точно|навсегда|" + _ACCESS)
_STEP = re.compile("|".join((_DELETE, _SEND, _GRANT, _PAY)))
_WORDS = re.compile("|".join((_DELETE, _SEND, _GRANT, _PAY, _FILLER)))
_OPEN, _NAMED = re.compile(_GRANT_ALONE), re.compile(_ACCESS)
#: What makes the subject from another sentence the owner's: «Письмо клиенту готово. Отправить?»
_SUBJECT = ((re.compile(_SEND), re.compile(r"письм|сообщени|клиент|заказчик|партн[её]р|подрядчик|mail|letter|message|client|customer")),
            (re.compile(_GRANT), re.compile(r"доступ|\bправ|парол|ключ|токен|секрет|access|permission|password|\bkey|token|secret")),
            (re.compile(_DELETE), re.compile(r"\bбаз[аеуы]\b|таблиц|\bданны|архив|б[эе]кап|аккаунт|истори|письм|"
                                             r"database|\btables?\b|backup|account|\bdata\b")),
            (re.compile(_PAY), re.compile("")))


def _bare(sentence: str) -> str | None:
    """The step of a sentence without a subject."""
    words = re.findall(r"[^\W_]+", sentence)
    steps = [word for word in words if _STEP.fullmatch(word)]
    if not steps or not all(_WORDS.fullmatch(word) for word in words):
        return None
    if all(_OPEN.fullmatch(step) for step in steps) and not any(_NAMED.fullmatch(word) for word in words):
        return None
    return " ".join(steps)


def asks_bare_step(sentences: list[str]) -> bool:
    """`sentences` are the lower-case sentences of one question. A subject from another sentence is judged with it."""
    rest = [part for part in sentences if not (words := re.findall(r"[^\W_]+", part))
            or not all(_WORDS.fullmatch(word) for word in words)]
    said = " ".join(rest)
    for step in filter(None, map(_bare, sentences)):
        if not said.strip(" .,!?;:—-"):
            return True
        if any(any(verb.fullmatch(word) for word in step.split()) and subject.search(said) for verb, subject in _SUBJECT):
            return True
    return False
