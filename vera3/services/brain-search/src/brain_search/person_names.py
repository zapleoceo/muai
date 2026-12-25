"""Имена людей в вопросе → словарные формы для поиска сущности.

Без этого поиск не знал, что «Ольгой Смячко» — конкретный человек: совпадал
текст, а надбавка за свежесть поднимала декабрьское, где её нет вовсе. Чистые
функции, без базы: сущности ищет `person_scope`.

Имя сравнивается словом целиком, а не началом слова: «Слава» не находит Slack,
«Мария» — Марка. Падеж снимается по таблице: окончание вопроса → окончания, с
которыми то же имя стоит в графе.
"""
from __future__ import annotations

import re

_TOKEN = re.compile(r"[A-Za-zА-Яа-яЁёІіЇїЄєҐґ'-]+")
_CYR = re.compile(r"[а-яёіїєґ]")
_CLUSTER = re.compile(r"[бвгджзйклмнпрстфхцчшщ][бвгджзклмнпрстфхцчшщ]$")
MIN_NAME_LEN = 3
MIN_STEM_LEN = 2

#: Косвенное окончание → окончания именительного падежа, мужские и женские: по форме вопроса
#: «Александра» — это и Александр, и Александра, выбирает уже граф (`person_scope`).
_NOMINATIVE = {
    "а": ("", "о"), "у": ("", "а", "о"), "ы": ("а",), "і": ("", "а", "я", "ь"), "ї": ("я", "й"),
    "е": ("", "а", "я", "й", "ь"), "и": ("а", "я", "ь", "й"), "ю": ("я", "й", "ь"),
    "я": ("", "й", "ь"),
    "ом": ("", "о", "ый", "ой", "ий"), "ем": ("", "й", "ь", "ий"), "єм": ("й",),
    "ой": ("а", "ая"), "ою": ("а", "ая"), "ої": ("а",), "ій": ("а", "я"),
    "ей": ("а", "я", "яя"), "ею": ("а", "я", "яя"), "єю": ("я",),
    "ым": ("", "ый", "ой"), "им": ("ий", "ой"), "ую": ("ая",), "юю": ("яя",), "ью": ("ь",),
    "ого": ("ый", "ой", "ий"), "ому": ("ый", "ой", "ий"), "его": ("ий",), "ему": ("ий",),
    "ові": ("", "о"), "еві": ("й", "ь", ""), "єві": ("й",),
}
#: Одна буква в разных написаниях: ё/е и русская/украинская форма (Сергей — Сергій).
_SAME_LETTER = {"ь": "ь?", "е": "[еёєі]", "и": "[иі]", "і": "[іїие]", "ї": "[їіи]", "є": "[єе]",
                "г": "[гґ]", "ґ": "[гґ]", "'": "'?"}
_TRANSLIT = {
    "а": "a", "б": "b", "в": "(v|w)", "г": "(g|h)", "д": "d", "е": "(e|ye|ie|yo|io|i)",
    "ж": "zh", "з": "z", "и": "(i|y)", "й": "(y|i|j)?", "к": "(k|c)", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f",
    "х": "(kh|h)", "ц": "(ts|tz|c)", "ч": "ch", "ш": "sh", "щ": "(shch|sch)", "ъ": "",
    "ы": "(y|i)", "ь": "(y|i|')?", "э": "e", "ю": "(yu|iu|ju|u)", "я": "(ya|ia|ja|a)",
    "і": "(i|y)", "ї": "(yi|i)", "є": "(ye|ie|e)", "ґ": "g", "'": "'?",
}


def name_tokens(question: str) -> list[str]:
    """Слова с заглавной буквы, кроме первого слова фразы: там заглавная ничего не значит.
    Одно имя в разных падежах — одно слово: «Ольга ответила Ольге» не имя с фамилией."""
    kept: list[str] = []
    seen: set[str] = set()
    for word in _TOKEN.findall(question)[1:]:
        if not word[0].isupper() or len(word) < MIN_NAME_LEN:
            continue
        forms = nominative_forms(word)
        if seen.isdisjoint(forms):
            kept.append(word)
        seen |= forms
    return kept


def nominative_forms(word: str) -> frozenset[str]:
    """Само слово и имена, чьей падежной формой оно может быть: «Марии» → марии, мария…"""
    w = word.lower().replace("ё", "е")
    forms = {w}
    for ending, nominative in _NOMINATIVE.items():
        stem = w.removesuffix(ending)
        if stem == w or len(stem) < MIN_STEM_LEN:
            continue
        forms |= {stem + tail for tail in nominative}
        if "" in nominative and (stem == "льв" or _CLUSTER.search(stem)):
            forms |= _with_vowel(stem)
        if "й" in nominative and stem.endswith("ь"):
            forms.add(stem[:-1] + "ей")     # «Соловью» → Соловей
    return frozenset(forms)


def _with_vowel(stem: str) -> set[str]:
    """Беглая гласная: «Павлом» → Павел, «Львом» → Лев, «Коломойцем» → Коломоец."""
    if stem[-2] in "йь":        # «ь» — только у Льва: «Ольг-у» не Олег
        return {stem[:-2] + "е" + stem[-1]}
    return {stem[:-1] + vowel + stem[-1] for vowel in "ео"}


def _spellings(form: str) -> str:
    if not _CYR.search(form):
        return re.escape(form)
    cyrillic = "".join(_SAME_LETTER.get(ch, ch) for ch in form.replace("ск", "ськ"))
    latin = "".join(_TRANSLIT.get(ch, ch) for ch in form.replace("кс", "x"))
    return f"{cyrillic}|{latin.replace('x', '(ks|x)')}"


def name_pattern(word: str) -> str:
    """Регулярка всех форм имени, кириллицей и латиницей; границы слова ставит вызывающий."""
    return "(" + "|".join(_spellings(f) for f in sorted(nominative_forms(word))) + ")"
