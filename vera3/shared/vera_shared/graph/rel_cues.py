"""Сказано ли в факте само отношение — чистые функции без базы и без модели.

`fact_mismatch` проверяет, что факт называет оба конца. Этого мало: «Оля и Петя
записались на встречу» называет обоих, но дружбой или подчинением не является.
Здесь проверяется второе — слова, которыми отношение называют, и их порядок.

Правила (аудит Wiki 2026-12-26: из 1817 связей с источником 585 ложных по
источнику, 882 без достаточной опоры):

- у каждого предиката из `_CUES` в факте должно быть слово этого отношения;
  приветствие, упоминание, бронь, приглашение и встреча таким словом не служат;
- строка о деньгах без слова роли не делает `boss_of`/`reports_to`/`client_of`/
  `vendor_of` (платёж и зарплата — не должность и не заказ);
- родство (`parent_of`, `child_of`, `spouse_of`) нужно прямым словом родства;
- `coworker_of` не пишется из текста про поддержку внешнего сервиса;
- направление решается только в однозначном обороте: сразу после первого имени
  тире, «это», «является» и слово роли («A — клиент B») либо глагол роли («A
  подчиняется B», «A руководит B»), и дальше второе имя. Тогда роль принадлежит
  первому имени и обязана совпасть с предикатом. Обороты «у A есть сын B», «A и
  дочь B», «у A начальник B», «под руководством», «нанял подрядчика B»,
  притяжательное («её начальник»), автор («я», «мой») и слово роли до или после
  обоих имён правило не решает — их проверяет модель (`rel_verify`).
"""
from __future__ import annotations

import re

from vera_shared.graph.dupe_keys import word_key
from vera_shared.graph.rel_text import End, Evidence, _keys, _matches, first_mention

REJECT_NO_CUE = "no_relation_cue"
REJECT_MONEY = "money_line"
REJECT_KINSHIP = "kinship_not_stated"
REJECT_SUPPORT = "service_support"
REJECT_DIRECTION = "wrong_direction"


def _rx(*alternatives: str) -> re.Pattern[str]:
    return re.compile(r"(?<!\w)(?:" + "|".join(alternatives) + r")(?!\w)",
                      re.IGNORECASE | re.UNICODE)


_SENIOR = _rx(r"начальни\w*", r"руковод\w*", r"босс\w*", r"шеф(?:а|у|ом|е)?",
              r"директор\w*", r"куратор\w*", r"работодател\w*", r"керівни\w*",
              r"boss\w*", r"supervisor\w*", r"employer\w*", r"ceo")
_JUNIOR = _rx(r"подчин\w*", r"подпорядк\w*", r"підпорядк\w*", r"підлегл\w*",
              r"отчитыва\w*", r"reports?\s+to", r"reporting\s+to", r"subordinate\w*",
              r"reportee\w*")
_CLIENT = _rx(r"клиент\w*", r"заказчик\w*", r"покупател\w*", r"замовник\w*",
              r"клієнт\w*", r"customer\w*", r"client\w*", r"buyer\w*")
_VENDOR = _rx(r"поставщик\w*", r"подрядчик\w*", r"исполнител\w*", r"продав(?:ец|ц\w*)",
              r"постачальник\w*", r"підрядник\w*", r"vendor\w*", r"supplier\w*",
              r"contractor\w*", r"seller\w*")
_PARENT = _rx(r"мам(?:а|ы|е|у|ой|ою)", r"мать", r"матери", r"матерью",
              r"пап(?:а|ы|е|у|ой|ою)", r"отец", r"отц(?:а|у|ом|е)", r"родител\w*",
              r"батьк\w*", r"мати", r"mother\w*", r"father\w*", r"mom", r"dad",
              r"parent\w*", r"ibu", r"ayah", r"bapak", r"orang\s+tua")
_CHILD = _rx(r"сын(?:а|у|ом|е|ы|ов)?", r"сыновь\w*",
             r"доч(?:ь|ка|ки|ке|ку|кой|ери|ерью|ерей)?", r"ребён\w*", r"ребен\w*",
             r"дет(?:и|ей|ям|ьми)", r"син(?:а|у|ом)?", r"донь\w*", r"дитин\w*",
             r"sons?", r"daughter\w*", r"child(?:ren)?", r"kids?", r"anak")
_SPOUSE = _rx(r"жен(?:а|ы|е|у|ой|ою)", r"муж(?:а|у|е|ем|ья|ь)?", r"супруг\w*",
              r"дружин\w*", r"чолов(?:ік|іка|ікові|іком)", r"wife", r"husband",
              r"spouse\w*", r"istri", r"suami")
_FRIEND = _rx(r"друг(?:а|у|ом|е|и|ей|ям|ами)?", r"друзь\w*", r"друз(?:і|ів)",
              r"подруг\w*", r"приятел\w*", r"дружб\w*", r"friend\w*", r"buddy",
              r"teman", r"sahabat")
_COWORKER = _rx(r"коллег\w*", r"сотрудни\w*", r"співробітни\w*", r"colleague\w*",
                r"co-?worker\w*", r"teammate\w*", r"rekan\w*", r"работа\w*\s+вместе",
                r"вместе\s+работа\w*", r"працю\w*\s+разом", r"в\s+одной\s+команде",
                r"work\w*\s+together")
_SUPPORT = _rx(r"поддержк\w*", r"техподдержк\w*", r"саппорт\w*", r"support",
               r"help\s*desk")
_MONEY = re.compile(
    r"\d[\d\s.,]*\s?(?:₽|₴|\$|€|руб\w*|грн|usd|eur|idr|rp|тыс\w*|k)(?!\w)|"
    r"(?<!\w)(?:оплат\w*|оплач\w*|перевод\w*|перевёл\w*|перевел\w*|перечисл\w*|"
    r"плат[её]ж\w*|платил\w*|заплат\w*|зарплат\w*|оклад\w*|счёт\w*|счет\w*|"
    r"инвойс\w*|invoice\w*|paid|payment\w*|transfer\w*|salary|bayar\w*|gaji)",
    re.IGNORECASE | re.UNICODE)
# «друг друга», «друг с другом» — взаимность, а не дружба.
_MUTUAL = re.compile(r"друг\s+(?:(?:с|у|от|за|о|к)\s+)?друг\w*", re.IGNORECASE | re.UNICODE)
# Притяжательное между концами: чьё слово роли, из такого факта не видно.
_POSSESSIVE = re.compile(
    r"['’]s\b|(?<!\w)(?:мо[йяёиюе]\w*|тво[йяёиюе]\w*|его|её|ее|их|своего|свою|"
    r"my|his|her|their)(?!\w)",
    re.IGNORECASE | re.UNICODE)

# Связка между первым именем и словом роли: «A — клиент B», «A это клиент B».
_LINK = re.compile(r"(?:[—–:-]\s*)?(?:(?:это|является|являются|была|был|были)(?!\w)\s*)?"
                   r"(?:[—–:-]\s*)?", re.IGNORECASE | re.UNICODE)
# Глагол роли без связки: «A подчиняется B», «A руководит B».
_ROLE_VERB = _rx(r"подчиня\w*", r"подчин[её]н\w*", r"руководит", r"руководят",
                 r"отчитыва\w*", r"reports?\s+to", r"reporting\s+to")
_TAIL = re.compile(r"\s+(?:перед|of)$", re.IGNORECASE | re.UNICODE)

_HIERARCHY = (_SENIOR, _JUNIOR)
_TRADE = (_CLIENT, _VENDOR)
_KIN = (_PARENT, _CHILD)

# Какие слова должны быть в факте у предиката. Нет в таблице (works_at,
# co_founder_of, lives_in) — эти правила предикат не проверяют.
_CUES: dict[str, tuple[re.Pattern[str], ...]] = {
    "boss_of": _HIERARCHY, "reports_to": _HIERARCHY,
    "client_of": _TRADE, "vendor_of": _TRADE,
    "friend_of": (_FRIEND,), "coworker_of": (_COWORKER,),
    "spouse_of": (_SPOUSE,),
    "parent_of": _KIN, "child_of": _KIN,
}
_MONEY_PREDICATES = frozenset({"boss_of", "reports_to", "client_of", "vendor_of"})
_KINSHIP_PREDICATES = frozenset({"parent_of", "child_of", "spouse_of"})
# Слово роли → предикат, которым владеет названный раньше конец.
_ROLE_WORDS = (
    ((_SENIOR, "boss_of"), (_JUNIOR, "reports_to")),
    ((_CLIENT, "client_of"), (_VENDOR, "vendor_of")),
    ((_PARENT, "parent_of"), (_CHILD, "child_of")),
)
_INVERSE = {"boss_of": "reports_to", "reports_to": "boss_of",
            "client_of": "vendor_of", "vendor_of": "client_of",
            "parent_of": "child_of", "child_of": "parent_of"}


def _has(patterns: tuple[re.Pattern[str], ...], text: str) -> bool:
    return any(p.search(text) for p in patterns)


def _role_of_first(between: str, first_end: End) -> str | None:
    """Предикат, которым владеет первое имя, — только в однозначном обороте.

    `between` начинается с первого имени и кончается перед вторым. После имени
    должно стоять либо связка (тире, «это», «является») и слово роли, либо глагол
    роли («подчиняется», «руководит»); больше ничего. Любой другой оборот («у A есть
    сын B», «A и дочь B», «под руководством», «нанял подрядчика B») — None."""
    keys = _keys(first_end.names)
    pos = 0
    for m in re.finditer(r"[^\W\d_]{2,}", between):
        if m.start() - pos > 2 or not any(_matches(k, word_key(m.group(0))) for k in keys):
            break
        pos = m.end()
    if pos == 0:
        return None
    rest = between[pos:].strip()
    link = _LINK.match(rest)
    linked = link is not None and link.end() > 0
    rest = _TAIL.sub("", rest[link.end():] if linked else rest).strip()
    # Второе имя начинается позже своего первого совпавшего слова («анны» перед
    # «орловой»): хвост из одного-двух слов после роли — часть этого имени.
    words = rest.split()
    if not words or len(words) > 3:
        return None
    rest = " ".join(words[:2]) if len(words) > 1 and _ROLE_VERB.fullmatch(
        " ".join(words[:2])) else words[0]
    if not linked and not _ROLE_VERB.fullmatch(rest):
        return None
    held = {name for group in _ROLE_WORDS for pattern, name in group
            if pattern.fullmatch(rest)}
    return held.pop() if len(held) == 1 else None


def _direction_conflict(predicate: str, evidence: Evidence) -> bool:
    if predicate not in _INVERSE or evidence.subject.author or evidence.object.author:
        return False
    first = first_mention(evidence.fact, evidence.subject)
    second = first_mention(evidence.fact, evidence.object)
    if first is None or second is None or first == second:
        return False
    subject_first = first < second
    between = (evidence.fact or "").casefold()[min(first, second):max(first, second)]
    if _POSSESSIVE.search(between):
        return False
    first_end = evidence.subject if subject_first else evidence.object
    held = _role_of_first(between, first_end)
    if held is None:
        return False   # оборот не однозначен — решает rel_verify
    expected = predicate if subject_first else _INVERSE[predicate]
    return held != expected


def cue_reject_reason(predicate: str, evidence: Evidence) -> str | None:
    """Почему факт не подтверждает предикат. None — подтверждает или не проверяется.

    Нужен факт: без него (`evidence.fact` пуст) правило молчит — это дело
    `fact_mismatch`."""
    cues = _CUES.get(predicate)
    if cues is None or not evidence.fact:
        return None
    text = _MUTUAL.sub(lambda m: " " * len(m.group(0)), evidence.fact)
    if not _has(cues, text):
        if predicate == "coworker_of" and _SUPPORT.search(text):
            return REJECT_SUPPORT
        if predicate in _MONEY_PREDICATES and _MONEY.search(text):
            return REJECT_MONEY
        return REJECT_KINSHIP if predicate in _KINSHIP_PREDICATES else REJECT_NO_CUE
    if _direction_conflict(predicate, Evidence(text, evidence.subject, evidence.object)):
        return REJECT_DIRECTION
    return None
