"""Текстовые помощники сопоставления имён: слова, падежные окончания, имя целиком, начало предложения."""
from __future__ import annotations

import re

from vera_shared.graph.dupe_keys import word_key
from vera_shared.links.name_forms import name_group

#: Падежное окончание не длиннее этого: «Марк» — не «Маркетинг».
_MAX_ENDING = 2
#: Отчество в ключах `word_key` (ч → k), любой падеж: -ович, -евич, Ильич, -овна, -івна, -инична.
_PATRONYMIC = re.compile(r"(?:[oe]vik|^ilik|[oei]vn|inikn)\w{0,3}$")
_BREAK = re.compile(r"[\n,.;:!?()|/]")
WORD = re.compile(r"[^\W\d_]{2,}", re.UNICODE)
USERNAME = re.compile(r"@([A-Za-z0-9_]{4,32})")
#: Перед словом стоит это (или начало текста) — слово открывает предложение: заглавная буква
#: там ничего не говорит о собственном имени.
_SENTENCE_END = frozenset(".!?…:;\n—–-\"«(“")


def name_keys(name: str) -> list[str]:
    return [word_key(w) for w in WORD.findall(name)]


def same_word(key: str, word: str) -> bool:
    """Тот же слово с точностью до падежного окончания."""
    if word == key:
        return True
    return len(key) > 3 and word.startswith(key[:-1]) and len(word) <= len(key) + _MAX_ENDING


def text_words(text: str) -> list[tuple[str, str]]:
    return [(word_key(w), w) for w in WORD.findall(text)]


def sentence_initial(text: str, offset: int) -> bool:
    before = text[:offset].rstrip(" \t")
    return not before or before[-1] in _SENTENCE_END


def full_name_slots(words: list[str]) -> list[set[str]]:
    """Что должно встретиться, чтобы имя было названо целиком: все слова, кроме отчества;
    формы одного имени («Dima … Dmytro») — одно место."""
    slots: dict[object, set[str]] = {}
    for word in words:
        if not _PATRONYMIC.search(word):
            group = name_group(word)
            slots.setdefault(word if group is None else group, set()).add(word)
    return list(slots.values())


def name_end(slots: list[set[str]], words: list[tuple[str, str]], gaps: list[str],
             start: int) -> int | None:
    """Конец имени, начатого словом `start`: все его слова подряд в любом порядке, между ними
    допустимо отчество; запятая, точка или новая строка имя обрывают. None — имени тут нет."""
    left = list(slots)
    for i in range(start, len(words)):
        if i > start and _BREAK.search(gaps[i - 1]):
            return None
        key = words[i][0]
        slot = next((s for s in left if any(same_word(w, key) for w in s)), None)
        if slot is not None:
            left.remove(slot)
            if not left:
                return i + 1
        elif i == start or not _PATRONYMIC.search(key):
            return None
    return None
