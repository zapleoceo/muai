"""Имена людей в вопросе → основы слов для поиска сущности.

Без этого поиск не знал, что «Ольгой Крячко» — конкретный человек: совпадал
текст, а надбавка за свежесть поднимала декабрьское, где её нет вовсе. Чистые
функции, без базы: сущности ищет `person_scope`.
"""
from __future__ import annotations

import re

_TOKEN = re.compile(r"[A-Za-zА-Яа-яЁёІіЇїЄєҐґ'-]+")
_CYR = re.compile(r"[а-яёіїєґ]")
_TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "(g|h)", "д": "d", "е": "e", "ё": "e", "ж": "zh",
    "з": "z", "и": "(i|y)", "й": "(y|i)", "к": "k", "л": "l", "м": "m", "н": "n",
    "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "(kh|h)",
    "ц": "(ts|c)", "ч": "ch", "ш": "sh", "щ": "(shch|sch)", "ъ": "", "ы": "y", "ь": "",
    "э": "e", "ю": "(yu|iu)", "я": "(ya|ia)", "і": "i", "ї": "(yi|i)", "є": "(ye|ie)",
    "ґ": "g",
}
MIN_NAME_LEN = 3


def name_tokens(question: str) -> list[str]:
    """Слова с заглавной буквы, кроме первого слова фразы: там заглавная ничего не значит."""
    words = _TOKEN.findall(question)
    return [w for i, w in enumerate(words)
            if i > 0 and w[0].isupper() and len(w) >= MIN_NAME_LEN]


def stem(word: str) -> str:
    """Основа без падежного окончания: «Ольгой» и «Ольга» → «ольг»."""
    w = word.lower().replace("ё", "е")
    if len(w) >= 5:
        return w[: len(w) - 2]
    return w[: len(w) - 1] if len(w) == 4 else w


def stem_pattern(word: str) -> str:
    """Регулярка начала слова для основы: кириллица и её латинская запись."""
    base = stem(word)
    if not _CYR.search(base):
        return re.escape(base)
    latin = "".join(_TRANSLIT.get(ch, re.escape(ch)) for ch in base)
    return f"({re.escape(base)}|{latin})"
