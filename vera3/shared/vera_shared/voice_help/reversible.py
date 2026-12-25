"""Явно безобидна ли просьба: по словам самого поручения, без модели.

Список разрешений, а не запретов: перечислить всё опасное нельзя. Безобидны чтение, личная
справка и записи для себя. Каждая часть просьбы должна сама начинаться с такого дела, а каждое
её слово быть знакомым: словарь `harmless_words`, описательная форма глагола, прилагательное или имя.
Незнакомое слово может быть приказом, поэтому считается необратимым: лишний вопрос стоит
минуту, а деньги, письмо человеку и удаление назад не вернуть.
"""
from __future__ import annotations

import re

from vera_shared.voice_help.harmless_words import (
    NAMES,
    NOT_THING,
    PLAIN,
    THING,
    TIME,
    TOPIC,
)

_LEAD = r"(?:(?:вера|пожалуйста|слушай|срочно|быстро|быстренько|ну|а|и|потом|затем|ещё|еще|также) )*"
_SELF = r"(?:мне|себе)"
_ADJ = r"\w+(?:ый|ий|ую|юю|ое|ые|(?<![аеи]н)ие)"
_NOTE = r"(?:спис(?:ок|к\w+)|план\w*|заметк\w+|черновик\w*|конспект\w*|сводк\w+|отч[её]т\w*|обзор\w*|подборк\w+|саммари|резюме)"
_ABOUT = (r"(?:что|как|како\w+|каки\w+|где|когда|кто|кому|чей|сколько|почему|зачем|про|о|об|логи?|календар\w+|задач\w+|"
          r"погод\w+|новост\w+|письм\w+|расход\w*|доход\w*|выручк\w+|касс\w+|курс\w*|остатк\w+|статус\w*|статистик\w+|"
          r"метрик\w+|расписани\w+|встреч\w+|меню|цен\w+|" + _NOTE + ")")
#: Чтение: сказанное дальше только уточняет, что читать.
_READ = re.compile(
    rf"{_LEAD}(?:"
    r"(?:найди|поищи|посмотри|глянь|просмотри|посчитай|подсчитай|сосчитай|проверь|прочитай|прочти|сравни|выясни|"
    r"проанализируй)(?:те)?\b"
    r"|(?:что|где|когда|кто|(?:во )?сколько|как|како[йе]|какая|какие|каков\w*|какого|какую|почему|зачем|откуда|чей|есть ли|"
    r"погода|курс|расписание|календарь)\b)")
#: То, что можно показать и другому человеку: годится только «мне» или сразу предмет.
_TELL = re.compile(
    rf"{_LEAD}(?:"
    rf"(?:покажи|расскажи|объясни|напиши|пришли|отправь|перешли|скинь|скажи|подскажи|озвучь)(?:те)? мне\b(?! на )"
    rf"|(?:покажи|расскажи|объясни|подскажи)(?:те)? (?:{_ADJ} )?{_ABOUT}\b"
    rf"|напиши(?:те)? {_NOTE}\b"
    rf"|(?:сделай|создай|составь|подготовь|собери|набросай|дай)(?:те)? (?:{_SELF} )?(?:{_ADJ} )?{_NOTE}\b"
    r"|переведи(?:те)? (?:мне )?(?:(?:этот|эту|это|текст|фразу|слово|статью|абзац) ){1,2}на \w+(?:ский|цкий)$)")
#: Запись для себя: содержание записи — не приказ.
_MEMO = re.compile(
    rf"{_LEAD}(?:напомни(?:те)? (?:мне\b|про |о |об |что |завтра |через |в |(?=[а-яё-]+(?:ть|ти|чь)(?:ся)?\b))"
    rf"|(?:запиши|запомни)(?:те)? (?:{_SELF} )?(?:\w+(?:ую|юю) )?(?:идею|мысль|заметку|что|в заметки)\b"
    rf"|добавь(?:те)? (?:{_SELF} )?в (?:мой )?(?:список (?:покупок|дел|задач)|заметки)\b)")
_SPLIT = re.compile(r"[,.;:!?\n—–]+|\s(?:и|а|но|или|потом|затем|после чего|plus|and)\s")
_SUBORDINATE = re.compile(r"(?:что|кто|где|когда|как|како\w+|какая|какие|сколько|почему|котор\w+|чем|если|есть ли|\w+ ли)\b")
_SECRET = re.compile(r"парол|токен|секрет|\bключ(?:и|а|ей|ом)?\b|\bpin\b|\bпин|\bcvv|password|token|secret|"
                     r"тысяч|\d\s*(?:руб|долл|дол|донг|грн|евро|usd|k\b|к\b)|\bсотк|пят[её]рк|\bкарту\b|кошел")
#: Приказ без глагола: «фото на сайт», «бота в бан».
_INTO = re.compile(r"\b(?:в|на) (?:общий |рабочий )?(?:чат|группу|канал|телегу|директ|сайт|почту|прод|корзину|диск|сервер|"
                   r"бан|мусор|архив|ребут)\b|\bдля всех\b")
#: Дательный падеж: кому, а не о чём.
_GIVEN = re.compile(r"(?:клиент|сотрудник|поставщик|стоматолог|врач|мастер|гост|работник|собак|кот"
                    r"|конкурент|банк|магазин|отел|ресторан|склад|школ|аптек|кухн|гостиниц|веранд)(?:у|ю|е|ам|ям)")
_DATIVE = re.compile(r"[А-ЯЁ][а-яё]+(?:е|у|ю|ии|ому)")
#: Место, где запись прочтут другие: «в чат», «в общей группе», «на канал». «Про чат» — тема, не место.
_ROOM = re.compile(r"(?:[a-zа-яё]+-)?(?:чат|чатик|групп|канал|бесед|конф)(?:а|у|е|ы|и|ой|ом|ам|ах|ами)?")
#: Комната в дательном падеже без предлога — адресат: «напомни завтра группе».
_ROOM_GIVEN = re.compile(r"(?:[a-zа-яё]+-)?(?:(?:чат|чатик|канал)(?:у|ам)|(?:групп|бесед|конф)(?:е|ам))")
#: Куда: «в чат», «в группы», а не где: «в чате».
_ROOM_TARGET = re.compile(r"(?:[a-zа-яё]+-)?(?:(?:чат|чатик|канал)[ыи]?|(?:групп|бесед|конф)[уы])")
#: Мессенджер или личка: «напомни в телеграме» — может быть, другому, «напомни мне в телеграме» — себе.
_MESSENGER = re.compile(r"(?:телеграмм?|в[ао](?:тс|цс)апп?|вайбер|слак|инстаграмм?|директ|мессенджер)[ае]?|(?:телег|личк)[уие]"
                        r"|тг|лс|зало|telegram|whatsapp|viber|zalo|slack|instagram")
_INTO_PLACE = frozenset(("в", "во", "на", "через"))

#: Действие, названное существительным. Безобидно, только когда о нём спрашивают.
_ACTION = re.compile(r"(?:деплой|рестарт|перезапуск|откат|заказы?|бронь|переводы?|возврат|запуск"
                     r"|(?:оплат|отмен|покупк|отправк|выкатк|доставк)[ау]|[а-яё]+(?:[еаи]ние|[бвдзклмнпрстфц]ия))")
_ACCUSED = re.compile(r"деплой|рестарт|перезапуск|откат|заказы?|бронь|переводы?|[а-яё]+ку|оплату|отмену")
_MINE = {**dict.fromkeys(("мой", "наш", "этот"), re.compile(r"деплой|рестарт|перезапуск|откат|заказ|перевод")),
         **dict.fromkeys(("моя", "наша", "эта"), re.compile(r"[а-яё]+[акт]а|бронь"))}
#: После них стоит предмет, а не приказ. «В» и «на» сюда не входят: «бота в бан».
_ABOUT_WHAT = frozenset("о об обо про от у из для с со по за без до после при к ко".split())
_GOVERNS = _ABOUT_WHAT | {"в", "во", "на", "через", "над", "под", "между", "перед", "около"}
_THEME = frozenset("о об обо про".split())
#: Вопрос о том, как сделать: «где купить», «что можно приготовить». Только в самом начале части.
_HOW = re.compile(r"(?:что|чего|где|куда|когда|как|(?:во )?сколько|чем|зачем)(?: можно)?")
#: Что может стоять перед действием, о котором спрашивают: «посмотри почему вчера упал деплой».
_HAPPENED = re.compile(r" *(?:[а-яё]+[ийь] )?(?:(?:почему|когда|как|где|вчера|сегодня|опять|снова|уже|не) )* *")
#: Формы, которыми не приказывают: «упал», «работает», «последние».
_TELLS = re.compile(r"[а-яё]+(?:[аеиоуыя]л(?:а|о)?|(?:а|я|у|е)[её]т|[аяуюе]ют)(?:ся|сь)?|[а-яё]+[аеиуюя]тся")
_KIND = re.compile(r"[а-яё]+(?:ый|ая|яя|ое|нее|шее|ые|ых|ого|ую|юю|ым|ыми|ший|щий|кий|ний|кие|ние(?<!ение)(?<!ание)|шие|щие|щей|йшей|нной|ской|льной|их)")
_DOING = re.compile(r"[а-яё]*(?:[а-яё][аеиоуыя]ть|[вн]ести|(?:мо|бере|ле|сте|же|дости|стри)чь)(?:ся)?")
#: Приказы, которые только похожи на неопределённую форму.
_ANSWER = frozenset("ответь встреть приветь заметь отметь пометь наметь трать потрать закоммить задонать".split())
#: Приказы кончаются на «и», «й», «ь» и «те», неопределённая форма на «ть», «ти», «чь». Такое слово
#: должно быть знакомым всегда: ни предлог перед ним, ни заглавная буква его не оправдывают.
_ORDERLIKE = re.compile(r"[а-яё-]+(?:(?<!и)и|й|ь|[ийь]те|[йь]ся|[иь]сь)")
_WHEN = re.compile(r"в|во|на|за|до|к|через|после|и|надо|нужно|что|не|мне|\d{1,2}")


def _thing(word: str) -> bool:
    return word not in NOT_THING and any(kind.fullmatch(word) for kind in (TOPIC, TIME, THING))


def _known(word: str) -> bool:
    return word in PLAIN or _thing(word) or (word.isdecimal() and len(word) <= 2)


def _doing(word: str) -> bool:
    return bool(_DOING.fullmatch(word)) and not _known(word) and word not in _ANSWER


def _telling(word: str) -> bool:
    return not _known(word) and bool(_TELLS.fullmatch(word))


def _after(word: str, before: str) -> bool:
    """Слово после предлога: предмет, имя или место, но не приказ и не само действие."""
    low = word.casefold()
    if before in _THEME and _ACTION.fullmatch(low) and not low.endswith("ь"):
        return True
    if before not in _ABOUT_WHAT and not (before in ("в", "на") and word != low):
        return False
    return not _ACTION.fullmatch(low) and (not _ORDERLIKE.fullmatch(low) or (word != low and bool(NAMES.fullmatch(low))))


def _harmless(word: str, before: str, after: str, start: str) -> bool:
    """Одно слово просьбы о чтении; `start` — всё, что сказано в этой части до него."""
    low = word.casefold()
    if _ACTION.fullmatch(low) and low not in PLAIN and not _thing(low):
        return (_after(word, before) or before == "ли" or (before in _MINE and bool(_MINE[before].fullmatch(low)))
                or (" " not in start and not _known(start) and bool(_ACCUSED.fullmatch(low)))
                or bool(_telling(before) and _HAPPENED.fullmatch(f"{start.rpartition(' ')[0]} "))
                or bool(_telling(after) and _HAPPENED.fullmatch(f"{start} ")))
    if _known(low):
        return not _GIVEN.fullmatch(low) or before in _GOVERNS
    if _doing(low) and _HOW.fullmatch(start):
        return True
    if _after(word, before) or (word != low and before and NAMES.fullmatch(low) and not _DATIVE.fullmatch(word)):
        return True
    return bool(_TELLS.fullmatch(low) or _KIND.fullmatch(low) or (after == "ли" and not _ORDERLIKE.fullmatch(low)))


def _all_harmless(raw: str, skip: int = 0) -> bool:
    """`skip` — длина уже опознанного начала части."""
    words = re.findall(r"[\w-]+", raw)
    low = [*(word.casefold() for word in words), ""]
    known = len(re.findall(r"[\w-]+", raw[:skip]))
    lead = len(re.findall(r"\w+", re.match(_LEAD, raw.casefold()).group()))  # type: ignore[union-attr]
    return not _INTO.search(raw.casefold()) and all(
        _harmless(words[n], low[n - 1] if n else "", low[n + 1], " ".join(low[lead:n]))
        for n in range(known, len(words)))


def _addressee(word: str, before: str) -> bool:
    """Похоже на того, кому напомнить: «клиентам», «всем», «Олегу». Неоднозначное считается адресатом."""
    low = word.casefold()
    if before in _GOVERNS or _MESSENGER.fullmatch(low) or low in ("мне", "там", "сам", "все", "кому", "чему") or (low[-1] in "ую" and before[-2:] in ("ую", "юю")):
        return False
    if (low in ("всем", "нам", "вам", "им", "ей", "тебе", "ему", "каждому") or _GIVEN.fullmatch(low) or _ROOM_GIVEN.fullmatch(low)
            or re.fullmatch(r"[а-яё]+[ая]м", low)):
        return True
    return (not _known(low) and not _KIND.fullmatch(low) and not _ROOM.fullmatch(low)
            and bool(re.fullmatch(r"[а-яё]+(?:у|ю|е|ии)", low)))


def _read_by_others(room: str, place: str, *, mine: bool, doing: bool, themed: bool, attached: bool) -> bool:
    """Комната после «в», «на», «через»: место самого напоминания или часть дела владельца. Неясное — место."""
    if _MESSENGER.fullmatch(room):
        return not mine and not (doing and attached and place != "через" and room[-1] != "е")
    target = place != "через" and bool(_ROOM_TARGET.fullmatch(room))
    if doing:
        return not mine and not (attached and target)  # «заглянуть в группу», но «сдать отчёт в чате»
    return not (mine and themed and place != "через" and not target)  # «напомни мне про встречу в группе»


def _note(raw: str, *, reminder: bool, before: str, mine: bool) -> bool:
    """Содержание записи для себя: незнакомое слово допустимо, похожее на приказ нет.

    `mine` — «напомни мне»: только тогда адресат после дела относится к делу («позвонить маме»).
    В напоминании есть одно дело неопределённой формой, если до него сказано только когда: «завтра оплатить хостинг».
    Напоминание, где названо место с чатом, группой или мессенджером, прочтут другие (`_read_by_others`)."""
    timely, doing, themed = before not in _THEME, False, before in _THEME or before == "что"
    place, attached = before if before in _INTO_PLACE else "", False
    for word in re.findall(r"[\w-]+", raw):
        low = word.casefold()
        mine = mine or low == "мне"
        if place and (_ROOM.fullmatch(low) or _MESSENGER.fullmatch(low)):
            if reminder and _read_by_others(low, place, mine=mine, doing=doing, themed=themed, attached=attached):
                return False
        elif reminder and not (mine and doing) and _addressee(word, before):
            return False
        if low in _INTO_PLACE:
            place, attached = low, _doing(before)
        elif low in _GOVERNS or low == "что" or _doing(low) or TIME.fullmatch(low) or _ROOM.fullmatch(low):
            place = ""  # «в пять про чат», «в пятницу проверить группу»: чат уже не место
        themed = themed or low in _THEME or low == "что"
        if _doing(low):
            if not reminder or doing or not timely:
                return False
            doing = True
        elif _ACTION.fullmatch(low) and low not in PLAIN and not _thing(low):
            if not _after(word, before):
                return False
        elif _ORDERLIKE.fullmatch(low) and not _known(low) and not _KIND.fullmatch(low) and not _after(word, before):
            return False
        timely = timely and low not in _THEME and (low in PLAIN or bool(_WHEN.fullmatch(low) or TIME.fullmatch(low)))
        before = low
    return True


def _detail(low: str, kind: str) -> bool:
    """Часть без своего глагола: «логи и метрики», «молоко и хлеб»."""
    words = low.split()
    return bool(kind) and len(words) <= 3 and all(
        TOPIC.fullmatch(word) or TIME.fullmatch(word) or _KIND.fullmatch(word) or word in ("сегодня", "завтра", "вчера", "за", "на", "по")
        or (kind == "memo" and _thing(word) and not _addressee(word, "")) for word in words) and not (
        kind == "memo" and any(word in _INTO_PLACE and any(map(_ROOM.fullmatch, words[n:])) for n, word in enumerate(words)))


def irreversible_request(instruction: str) -> bool:
    """True, если просьба не целиком состоит из явно безобидных дел."""
    text = " ".join(instruction.split())
    parts = [part.strip() for part in _SPLIT.split(text) if part.strip()]
    if not parts or _SECRET.search(text.casefold()):
        return True
    kind = ""
    for raw in parts:
        low = raw.casefold()
        if match := _MEMO.match(low):
            kind = "memo"
            said = match.group().split()
            if not _note(raw[match.end():], reminder="напомни" in match.group(), before=said[-1], mine="мне" in said):
                return True
        elif match := _READ.match(low) or _TELL.match(low):
            kind = "read"
            if not _all_harmless(raw, match.end()):
                return True
        elif re.fullmatch(_LEAD.replace(") )*", ")(?: |$))+"), low) or _detail(low, kind):
            continue
        elif kind == "read" and _SUBORDINATE.match(low):
            if not _all_harmless(raw):
                return True
        elif kind or not any(map(_TELLS.fullmatch, low.split())) or not _all_harmless(raw):
            return True  # до просьбы допустим только рассказ: «упал деплой, посмотри логи»
    return not kind
