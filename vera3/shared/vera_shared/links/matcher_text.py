"""Текстовые помощники сопоставления имён: слова, падежные окончания, имя целиком, начало предложения."""
from __future__ import annotations

import re

from vera_shared.graph.dupe_keys import word_key
from vera_shared.links.name_forms import name_group

#: Падежное окончание не длиннее этого: «Марк» — не «Маркетинг».
_MAX_ENDING = 2
#: Отчество в ключах `word_key` (ч → k): -ович, -евич, Ильич, -овна, -івна, -инична и только их
#: падежные окончания («Новиков», «Боровикова» — фамилии).
_PATRONYMIC = re.compile(
    r"(?:(?:[oe]vik|^ilik)(?:a|u|e|em|om|i)?|(?:[oei]vn|inikn)(?:a|i|e|u|oi|oiu))$")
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


def full_name_slots(words: list[str]) -> tuple[list[set[str]], bool]:
    """(что должно встретиться, чтобы имя было названо целиком; хватает ли этого вне круга).

    Формы одного имени («Dima … Dmytro») — одно место. Отчество не обязательно, если без него
    остаются две части. В «Имя …ович» отчество от фамилии не отличить: нужны оба слова и круг."""
    slots: dict[object, set[str]] = {}
    for word in words:
        group = name_group(word)
        slots.setdefault(word if group is None else group, set()).add(word)
    parts = list(slots.values())
    needed = parts[:1]
    spare = len(parts) - 2
    for slot in parts[1:]:
        if spare > 0 and _is_patronymic(slot):
            spare -= 1
        else:
            needed.append(slot)
    return needed, len(needed) < len(parts) or not any(map(_is_patronymic, parts))


def _is_patronymic(slot: set[str]) -> bool:
    return any(_PATRONYMIC.search(word) for word in slot)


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
