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
         r"доступ|\bправа\b|парол|\bключ(?:и|а|ей)?\b|токен|секрет|\baccess|permission|password|\bkeys?\b|token|secret|"
         # only as the thing itself: «функция чтения документов» and «тест отзывов» are code
         r"\bдокументы\b|\bотзывы\b|\bзаметки\b|\bмедкарты\b|\bdocuments\b|\breviews\b|\bnotes\b")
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
#: a recognized suffix describing its own name is cut out with it. Any unexpected residue stays and is judged. An import moves data, so it is not a part here.
#: «Таблица формы» keeps what the form collected, so it is not a part either.
_PART_WORD = (r"кнопк(?:а|и|у|ой|е|ок)|вкладк(?:а|и|у|ой|е|ок)|иконк(?:а|и|у|ой|е|ок)|знач(?:ок|ки|ка|ков)|"
              r"заголов(?:ок|ки|ка|ков)|шапк(?:а|и|у|ой|е)|надпис(?:ь|и|ей)|подпис(?:ь|и|ей)|"
              r"функци(?:я|и|ю|ей|й)|метод(?:а|ы|ов)?|класс(?:а|ы|ов)?|модул(?:ь|я|и|ей)|"
              r"переменн(?:ая|ую|ой|ые|ых)|констант(?:а|у|ы)?|(?<!в )(?<!для )(?<!из )тест(?:а|ы|ов|е|ам|ах)?")
_OF_DATA = r"(?:таблиц[ыи]?|баз[ыи]?|данных|истори[ий]|писем|файлов|фото)\b"
_OF_ACTION = (r"(?:чтения|записи|загрузки|выгрузки|поиска|сортировки|фильтрации|проверки|обновления|вывода|показа|"
              r"отображения|отправки|удаления|импорта)")
#: A file of the code: it is named by the repository, the code, a test or a name with the extension of code.
_CODE_FILE = (r"файл\w* (?:(?:с|со|из|в) )?(?:репозитори\w*|код\w*|тест\w*)|файл\w* [^\s«»\"]*\.(?:py|js|css|sh)\b|"
              r"\bfiles? (?:(?:in|from|of|with) )?(?:the )?(?:repo\w*|code|tests?)\b|\bfiles? [\w./-]*\.(?:py|js|css|sh)\b")
#: Do not let a malformed opening quote scan through another opening quote or a whole question.
_QUOTED = r' «[^«»]*»| "[^"]*"'
_PART = re.compile(
    rf"(?<!не )(?<!not )\b(?:{_CODE_FILE}|(?:{_PART_WORD})\b(?:{_QUOTED}|(?: {_OF_ACTION})? {_OF_DATA})?|"
    r"таблиц(?:а|у|ы|е|ей)? (?:интерфейса|экрана|макета|разметки|в[её]рстки)\b|"
    rf"(?:(?:history|table|data|email|mail|photo|file|code|documents|reviews|notes) )?(?:(?:button|header|label|icon|tab|function|method|class|module)s?\b|tests?\b(?! (?:database|accounts?|data|rows?|tables?)\b))"
    rf"(?:{_QUOTED})?)")
#: Only explicit function words, action words and harmless UI modifiers may remain. Never use a generic noun or
#: adjective rule: it could hide another object, including one absent from the sensitive-data vocabulary.
_UI_MODIFIERS = re.compile(
    r"как|что|в|во|на|из|с|со|для|по|у|вместе|также|плюс|такой|такая|такое|the|a|an|of|in|on|with|for|also|plus|"
    r"лишн(?:ий|яя|ее|ие|юю|его)|стар(?:ый|ая|ое|ые|ую|ого)|ненужн(?:ый|ая|ое|ые|ую)|"
    r"неиспользуем(?:ый|ая|ое|ые|ую)|используется|используются|нужен|нужна|нужно|нужны|"
    r"old|unused|redundant|unnecessary|obsolete|used|needed|is|are|be")
_UI_PUNCT = re.compile(r"[\s.,!?;:()\[\]…—–&+/=\-]*")
_UI_SENSITIVE = re.compile(rf"{_DATA}|\b(?:{_PERSON}|навсегда|forever|permanent)\b")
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


def without_parts(text: str) -> str:
    """Mask a recognized interface/code object together with its own name, not the surrounding question."""
    return _PART.sub(" ", text)


def part_question(text: str) -> tuple[str, bool | None]:
    """Return the mask and whether all named objects are interface/code parts (None if there are no parts).

    The entire residue is checked, in either order and across punctuation. Only an explicit allowlist of
    harmless words may be left; an unexpected object or malformed name never enables the exemption.
    """
    rest, count = _PART.subn(" ", text)
    if not count:
        return text, None
    words = re.findall(r"[^\W_]+", rest)
    pure = (all(_WORDS.fullmatch(word) or _UI_MODIFIERS.fullmatch(word) for word in words)
            and not _UI_SENSITIVE.search(rest)
            and bool(_UI_PUNCT.fullmatch(re.sub(r"[^\W_]+", "", rest))))
    return rest, pure


def names_data(text: str) -> bool:
    """Real data is named. A question with nothing but recognized parts is exempt. Any other one is judged as it was
    written, by the data vocabulary: an unknown word beside a part («Удалить функцию parse_rows?») is not data.
    """
    _, pure = part_question(text)
    if pure:
        return False
    return bool(_DATA_RE.search(_TRIAL.sub(" ", text)))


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
