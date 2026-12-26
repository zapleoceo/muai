"""A short question that names a step of the owner but not its subject: «Удалить?», «Отправляем ему?», "Send it?".

What would be deleted, sent, opened or paid cannot be seen from it, so it stays with the owner. A question with a
subject, in the same sentence or beside it («Удалить лишнюю строку?», «Временная таблица в тесте. Удалить?»), is work and is
judged by the usual words of `pm_consent`, except a subject that is always the owner's (`_SUBJECT`): real data that cannot
be brought back, a file, a message, an access or a key, a payment, a client or a person called by name. A part of the
interface or of the code (`_PART`: «Кнопка «История»», «Функция чтения таблицы») is work even with a word of data in its
name; a verb beside it («Тест создал аккаунты») names data again. When to write and
whether to write at all («Отвечать сразу?», «Пишем?») is work too, unless a person is named («Ответить ему?»);
«Send now?» names one time only, so it asks to send.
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
#: Data that cannot be brought back, and an access or a key. «Подсказка для пользователей» is a text of the product.
_DATA = (r"\bбаз[аеуы]\b|архив|б[эе]кап|резервн|акк?аунт|уч[её]тн|письм|\bписем\b|\be-?mails?\b|\bletters\b|"
         r"переписк|\bчат(?:ы|ов)?\b|\bистори|таблиц|контакты|"
         r"(?<!тип )(?<!формат )\bданны|(?<!для )\bпользовател|(?<!для )\bклиент(?:ы|ов|а|ам|ами|ах)\b|заказчик|"
         r"\bпрод[аеу]?\b|продакш|\bсерверы?\b|database|backup|account|\bdata\b|\busers?\b|\btables?\b|\bcustomers?\b|"
         r"\bclients\b|\bhistory\b|\bprod(?:uction)?\b|"
         r"\bфото|\bвидео(?!звон)|\bфайл(?:ы|ов|ам|ами|ах)?\b|\bphotos\b|\bvideos\b|\bfiles?\b|договор|контракт|contract|"
         r"звонк|\bсообщени(?:я|й|ям|ями|ях)\b|голосов|\bmessages\b|\bvoice|\brecordings?\b|"
         r"доступ|\bправа\b|парол|\bключ(?:и|а|ей)?\b|токен|секрет|\baccess|permission|password|\bkeys?\b|token|secret")
_DATA_RE = re.compile(_DATA)
#: What makes the subject from another sentence the owner's: a person, an access, real data, a payment.
_SUBJECT = ((_SENDS, re.compile(r"письм|клиент|заказчик|партн[её]р|подрядчик|\bmail|letter|\bclient|customer")),
            (re.compile(_GRANT), re.compile(r"доступ|\bправ|парол|ключ|токен|секрет|access|permission|password|\bkey|token|secret")),
            (re.compile(_DELETE), _DATA_RE),
            (re.compile(_PAY), re.compile("")))
#: Whose data it is: «Черновики писем клиентов» are the clients' mail, the word is never cut out with the thing before it.
_OWNED = r"(?:клиентов|пользователей|заказчиков|партн[её]ров|людей|сотрудников|clients|customers|users)\b"
#: What is made for a test may be deleted by the agents: the thing itself is cut out, what stands beside it still counts.
_NEXT = rf"(?: (?!(?:и|а|или|с|из|на|в|and|or|with|from|of|in|on)\b|{_OWNED})\w+)"
_TRIAL = re.compile(
    rf"(?<!не )(?<!not )\b(?:тестов(?:ы[йемх]|ая|ую|о[ей]|ого)|временн(?:ы[йемх]|ая|ую|о[ей]|ого)|test|temp(?:orary)?)"
    rf"(?: (?:копи|верси|выгрузк|copy)\w*)?{_NEXT}?|\bчерновик\w*{_NEXT}{{0,2}}|\bdraft{_NEXT}?|"
    r"\b\w+ (?:для|из|в|for|from|in) (?:the |a )?(?:тест\w*|tests?\b)")
#: A part of the interface or of the code: «Заголовок таблицы», «Кнопка «История»», «Функция чтения таблицы», «Тест базы»,
#: «Таблица интерфейса», "The history button". Deleting it loses no data, so DOT and Duet decide. Only its name in quotes or
#: one word of data in the genitive right after it («таблицы», «базы») is cut out with it: a verb or anything else beside it
#: («Тест создал аккаунты», «Метод собрал данные») stays and is judged. An import moves data, so it is not a part here.
#: «Таблица формы» keeps what the form collected, so it is not a part either.
_PART_WORD = (r"кнопк(?:а|и|у|ой|е|ок)|вкладк(?:а|и|у|ой|е|ок)|иконк(?:а|и|у|ой|е|ок)|знач(?:ок|ки|ка|ков)|"
              r"заголов(?:ок|ки|ка|ков)|шапк(?:а|и|у|ой|е)|надпис(?:ь|и|ей)|подпис(?:ь|и|ей)|"
              r"функци(?:я|и|ю|ей|й)|метод(?:а|ы|ов)?|класс(?:а|ы|ов)?|модул(?:ь|я|и|ей)|"
              r"переменн(?:ая|ую|ой|ые|ых)|констант(?:а|у|ы)?|тест(?:а|ы|ов|е|ам|ах)?")
_OF_DATA = r"(?:таблиц[ыи]?|баз[ыи]?|данных|истори[ий])\b"
_OF_ACTION = (r"(?:чтения|записи|загрузки|выгрузки|поиска|сортировки|фильтрации|проверки|обновления|вывода|показа|"
              r"отображения)")
#: The words right after a part describe the part itself: «Функция отправки писем», «Кнопка удаления файлов», «Иконка фото».
#: They are at most two, never a verb, an adjective, a preposition, a conjunction or the owner of the data («клиентов»).
_VERB_END = ("л", "ла", "ло", "ли", "ть", "ти", "чь", "ся", "сь")
_VERBISH = _VERB_END + ("ет", "ит", "ут", "ют", "ат", "ят", "ёт", "ён")
_ADJECTIVE = ("ая", "яя", "ое", "ее", "ый", "ий", "ой", "ые", "ие", "ую", "юю")
_STOP = (r"(?:и|а|или|с|со|вместе|and|or|with|не|ни|в|во|на|за|для|из|по|от|к|о|об|при|у|без|над|под|как|что|уже|тоже|"
         r"ещё|еще|очень|больше|сам\w*|вс[её]|это\w*|так|там|тут)")


def _not_ending(*endings: str) -> str:
    """The word that was read up to here does not end with any of `endings`."""
    return "".join(f"(?<!{end})" for end in endings)


_DESCRIBING = rf"(?!{_STOP}\b)(?!{_OWNED})[а-яё_\d]+(?!\w){_not_ending(*_VERBISH, *_ADJECTIVE)}"
#: A file of the code: it is named by the repository, the code, a test or a name with the extension of code.
_CODE_FILE = (r"файл\w* (?:(?:с|со|из|в) )?(?:репозитори\w*|код\w*|тест\w*)|файл\w* [^\s«»\"]*\.(?:py|js|css|sh)\b|"
              r"\bfiles? (?:(?:in|from|of|with) )?(?:the )?(?:repo\w*|code|tests?)\b|\bfiles? [\w./-]*\.(?:py|js|css|sh)\b")
_NOT_PREFIX = r"(?:(?:delet|remov|dropp|wip|eras|purg|send)\w*|and|or|with|the|an?|to|now)"
_PART = re.compile(
    rf"(?<!не )(?<!not )\b(?:{_CODE_FILE}|(?:{_PART_WORD})\b(?: «[^»]*»| \"[^\"]*\"|(?: {_OF_ACTION})? {_OF_DATA}|"
    rf"(?: {_DESCRIBING}){{1,2}})?|"
    r"таблиц(?:а|у|ы|е|ей)? (?:интерфейса|экрана|макета|разметки|в[её]рстки)\b|"
    rf"(?:(?!{_NOT_PREFIX}\b)[a-z-]+ )?(?:button|header|label|icon|tab|function|method|class|module|test)s?\b)")
#: Another thing is named after a part: «Удалить кнопку «История» и отзывы гостей?». It is not a part itself, so what it
#: is cannot be seen, and the question goes to the owner. After «и», «с», «вместе с», «and», «with» only a verb is no thing;
#: after a comma an adjective or a verb is not a thing too («Кнопка «История», лишняя»).
_JOIN = re.compile(r"\s*(?:,\s*(?:(?:и|а|с|со|and|with)\s+)?|(?:и|с|со|вместе с|and|with)\s+)(?=[\w«\"])")
_ADJECTIVES = "|".join(_ADJECTIVE)
_ITEM = re.compile(rf"(?:(?:the|an?|эт\w+) )?(?:\w+(?:{_ADJECTIVES}) )?(?:{_PART.pattern})")
_THING = re.compile(rf"[«\"]|(?!(?:не|ни|как|что)\b)\w+(?!\w){_not_ending(*_VERB_END)}")
_THING_AFTER_COMMA = re.compile(
    rf"[«\"]|(?!(?:не|ни|как|что)\b)\w+(?!\w){_not_ending(*_VERBISH, *_ADJECTIVE)}")
#: A person outside the team, called by name: «Сообщение Марии», «Текст для Ивана», "The note to Maria".
_TEAM = (r"(?:Вер(?:[аеуы]|ой)\b|Пульт|Офис|Дот|Дуэт|Клод|Кодекс|Брокер|Диспетчер|Финансист|Телеграм|Слак|Джир|Гитхаб|"
         r"Vera|Pult|Office|DOT|Duet|Claude|Codex|Broker|PM|Telegram|Slack|Jira|GitHub|Git|Postgres|API)\w*\b")
_NAME = re.compile(
    rf"(?<=\S )(?<!\bв )(?<!\bво )(?<!\bо )(?<!\bоб )(?<!\bк )(?<!\bна )(?<!\bпо )(?<!\bпри )(?!{_TEAM})[А-ЯЁІЇЄ][а-яёіїє]+[уюеиії]\b|"
    rf"\b(?:для|с|со|for|to|with) (?!{_TEAM})[А-ЯЁІЇЄA-Z][а-яёіїєa-z]+\b|"
    rf"^(?!{_TEAM})[А-ЯЁІЇЄ][а-яёіїє]+[уюеиії] (?=(?:сообщени|ответ|текст|письм|отч[её]т|файл|ссылк|документ|смет)\w*)")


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
    """To send now or later, or just to write: nobody is named, so it is the order of work.
    «Send now?» names one time only: it asks to send, not when."""
    words = re.findall(r"[^\W_]+", sentence)
    times = {word for word in words if _TIMES.fullmatch(word)}
    return (all(_SENDS.fullmatch(step) for step in steps) and not any(_PERSONS.fullmatch(word) for word in words)
            and (all(_WRITES.fullmatch(step) for step in steps) or len(times) > 1))


def _beside(tail: str) -> bool:
    """Another thing that is not a part stands after a part, joined to it: `tail` is the text right after the part."""
    joined = _JOIN.match(tail)
    if not joined:
        return False
    rest = tail[joined.end():]
    if _ITEM.match(rest):
        return False
    return bool((_THING_AFTER_COMMA if joined.group().lstrip().startswith(",") else _THING).match(rest))


def _cut_parts(text: str) -> tuple[str, bool]:
    """`text` without the parts and whether another thing is joined to one of them."""
    joined = False

    def cut(found: re.Match[str]) -> str:
        nonlocal joined
        joined = joined or _beside(found.string[found.end():])
        return " "

    return _PART.sub(cut, text), joined


def without_parts(text: str) -> str:
    """`text` in lower case without the parts of the interface and of the code it names (`_PART`) and their names.
    Deleting them is work; what stands beside them, a verb or real data, stays to be judged."""
    return _cut_parts(text)[0]


def names_data(text: str) -> bool:
    """`text` in lower case names real data, a file, a message, an access or a key (`_DATA`) beside the parts of the
    interface and of the code and beside what is made for a test: «удалить кнопку «история» и файлы клиентов?».
    It also names a thing that is not a part and is joined to one («удалить кнопку «история» и отзывы гостей?»):
    the list of data is never complete, so any other thing there is the owner's. Both orders of the cut are read:
    «delete test accounts» cuts the test first, «delete the email test» cuts the part first."""
    trial_first, joined_first = _cut_parts(_TRIAL.sub(" ", text))
    part_first, joined_after = _cut_parts(text)
    return all(joined or _DATA_RE.search(rest)
               for rest, joined in ((trial_first, joined_first), (_TRIAL.sub(" ", part_first), joined_after)))


def _owners(step: str, said: str, named: bool) -> bool:
    if named and _SENDS.fullmatch(step):
        return True
    if re.fullmatch(_DELETE, step):
        return names_data(said)
    return any(verb.fullmatch(step) and subject.search(said) for verb, subject in _SUBJECT)


def asks_bare_step(sentences: list[str]) -> bool:
    """`sentences` are the sentences of one question as they were written: a name is known by its capital letter.
    A subject from another sentence is judged with the step."""
    plain = [part.casefold() for part in sentences]
    rest = [at for at, part in enumerate(plain) if not (words := re.findall(r"[^\W_]+", part))
            or not all(_WORDS.fullmatch(word) for word in words)]
    said = " ".join(plain[at] for at in rest)
    person = any(_NAME.search(sentences[at]) for at in rest)
    subject = bool(said.strip(" .,!?;:—-"))
    return any(any(_owners(step, said, person) for step in steps) if subject else not _only_when(part, steps)
               for part in plain if (steps := _bare(part)))
