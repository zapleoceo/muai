"""A short question that names a step of the owner but not its subject: «Удалить?», «Отправляем ему?», "Send it?".

What would be deleted, sent, opened or paid cannot be seen from it, so it stays with the owner. A question with a
subject, in the same sentence or beside it («Удалить лишнюю строку?», «Временная таблица в тесте. Удалить?»), is work and is
judged by the usual words of `pm_consent`, except a subject that is always the owner's (`_SUBJECT`). When to write and
whether to write at all («Отвечать сразу?», «Пишем?») is work too, unless a person is named («Ответить ему?»).
"""
from __future__ import annotations

import re

_DELETE = (r"удал(?:ить|я(?:ть|ем|ю)|им|ю|ение|яй|и)|стереть|стира(?:ть|ем|ю)|сотр(?:[её]м|у)|уничтож(?:ить|а(?:ть|ем)|им)|"
           r"снести|сносим|снес[её]м|очист(?:ить|им)|очища(?:ть|ем)|видал(?:ити|яти|яємо|имо)|"
           r"delet(?:e|ing)|remov(?:e|ing)|wipe|erase|purge")
_SEND = (r"отправ(?:ить|ля(?:ть|ем|ю)|им|лю|ка|ку)|отослать|отсыла(?:ть|ем|ю)|отошл(?:[её]м|ю)|послать|посыла(?:ть|ем|ю)|"
         r"пошл(?:[её]м|ю)|переслать|пересыла(?:ть|ем|ю)|перешл(?:[её]м|ю)|надіслати|відправ(?:ити|имо|ляти|ляємо)|send(?:ing)?")
_WRITE = r"(?:на)?писать|(?:на)?пиш(?:ем|у)|ответ(?:ить|им)|отвеча(?:ть|ем|ю)|reply|respond"
_PERSON = r"ему|ей|им|them|him|her"
_WHEN = r"сейчас|сразу|пока|потом|позже|сегодня|завтра|now|then|later|today|tomorrow|подождать|подожд[её]м|жд[её]м|wait"
_GRANT = (r"выда(?:ть|вать|[её]м|дим|ча|чу)|да(?:ть|[её]м|дим|вать)|предостав(?:ить|им|ля(?:ть|ем))|в?пус(?:тить|тим|ка(?:ть|ем))|"
          r"открыва(?:ть|ем)|открыть|откроем|видати|надати|grant(?:ing)?|give")
_PAY = r"о?пла(?:тить|тим|чу|та|ту|чива(?:ть|ем))|заплат(?:ить|им)|плат(?:им|ить)|pay(?:ing)?"
_TRANSFER = r"перевести|переводим|перевед[её]м"  # beside a subject it may be a translation, named money is seen anyway
_GRANT_ALONE = r"открыва(?:ть|ем)|открыть|откроем"  # «Открыть?» may be a page, so the access must be named
_ACCESS = r"доступ\w*|права?|access|permissions?"
_FILLER = (r"а|и|ну|так|да|нет|не|ли|или|либо|or|and|not|no|yes|мы|вы|ты|я|we|you|i|можно|можем|могу|нужно|надо|стоит|пора|"
           r"should|shall|can|could|may|must|do|to|мне|нам|вам|тебе|его|её|ее|их|это|этот|эту|эти|этого|вс[её]|все|"
           r"ему|ей|им|туда|сюда|it|this|that|these|them|him|her|all|the|сейчас|уже|теперь|тогда|сразу|пока|потом|позже|"
           r"сегодня|завтра|now|then|later|today|tomorrow|already|оставить|оставляем|оставим|подождать|подожд[её]м|жд[её]м|"
           r"keep|wait|leave|готово|готов|готова|сделано|done|ready|ok|okay|ок|пожалуйста|please|точно|навсегда|" + _ACCESS)
_STEP = re.compile("|".join((_DELETE, _SEND, _WRITE, _GRANT, _PAY, _TRANSFER)))
_WORDS = re.compile("|".join((_STEP.pattern, _FILLER)))
_SENDS, _WRITES = re.compile(f"{_SEND}|{_WRITE}"), re.compile(_WRITE)
_PERSONS, _TIMES = re.compile(_PERSON), re.compile(_WHEN)
_OPEN, _NAMED = re.compile(_GRANT_ALONE), re.compile(_ACCESS)
#: What makes the subject from another sentence the owner's: a person, an access, real data, a payment.
_SUBJECT = ((_SENDS, re.compile(r"письм|клиент|заказчик|партн[её]р|подрядчик|\bmail|letter|\bclient|customer")),
            (re.compile(_GRANT), re.compile(r"доступ|\bправ|парол|ключ|токен|секрет|access|permission|password|\bkey|token|secret")),
            (re.compile(_DELETE), re.compile(r"\bбаз[аеуы]\b|архив|б[эе]кап|аккаунт|письм|database|backup|account")),
            (re.compile(_PAY), re.compile("")))
#: What is made for a test may be deleted by the agents.
_TRIAL = re.compile(r"\bтест|временн|черновик|\btest|\btemp|draft")


def _bare(sentence: str) -> list[str] | None:
    """The steps of a sentence without a subject."""
    words = re.findall(r"[^\W_]+", sentence)
    steps = [word for word in words if _STEP.fullmatch(word)]
    if not steps or not all(_WORDS.fullmatch(word) for word in words):
        return None
    if all(_OPEN.fullmatch(step) for step in steps) and not any(_NAMED.fullmatch(word) for word in words):
        return None
    return steps


def _only_when(sentence: str, steps: list[str]) -> bool:
    """To send now or later, or just to write: nobody is named, so it is the order of work."""
    words = re.findall(r"[^\W_]+", sentence)
    return (all(_SENDS.fullmatch(step) for step in steps) and not any(_PERSONS.fullmatch(word) for word in words)
            and (all(_WRITES.fullmatch(step) for step in steps) or any(_TIMES.fullmatch(word) for word in words)))


def _owners(step: str, said: str) -> bool:
    if re.fullmatch(_DELETE, step) and _TRIAL.search(said):
        return False
    return any(verb.fullmatch(step) and subject.search(said) for verb, subject in _SUBJECT)


def asks_bare_step(sentences: list[str]) -> bool:
    """`sentences` are the lower-case sentences of one question. A subject from another sentence is judged with it."""
    rest = [part for part in sentences if not (words := re.findall(r"[^\W_]+", part))
            or not all(_WORDS.fullmatch(word) for word in words)]
    said = " ".join(rest)
    named = bool(said.strip(" .,!?;:—-"))
    return any(any(_owners(step, said) for step in steps) if named else not _only_when(part, steps)
               for part in sentences if (steps := _bare(part)))
