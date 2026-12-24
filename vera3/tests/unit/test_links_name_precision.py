"""Правило имени: целиком — связь, часть — нет, неоднозначное — кандидат. Данные придуманы."""
from __future__ import annotations

from itertools import combinations, permutations

import pytest
from vera_shared.links.matcher import MentionMatcher, PersonNames
from vera_shared.links.scope import ChatContext

VIKTOR, CHANNEL, SHOP, MARK, PETR, DMYTRO = 1, 2, 3, 4, 5, 6
MATCHER = MentionMatcher([
    PersonNames(VIKTOR, "Виктор Кронов"),
    PersonNames(CHANNEL, "Новости Города Сервис Обновления Сегодня"),
    PersonNames(SHOP, "Доброе Утро"),
    PersonNames(MARK, "Марк Светлый"),
    PersonNames(PETR, "Пётр Ильич Лужин"),
    PersonNames(DMYTRO, "Dima Testenko Dmytro"),
], [])


def confirmed(text: str, *circle: int, known: tuple[int, ...] = ()) -> set[int]:
    ctx = ChatContext(chat_key="telegram:1", participants=frozenset(circle))
    return {m.entity_id for m in MATCHER.find(text, ctx, known=frozenset(known)) if m.scope_ok}


def candidates(text: str) -> set[int]:
    return {m.entity_id for m in MATCHER.find(text, ChatContext()) if not m.scope_ok}


def test_no_part_of_a_long_name_confirms_it_and_the_whole_name_does():
    words = "Новости Города Сервис Обновления Сегодня".split()
    for size in range(1, len(words)):
        for part in combinations(words, size):
            for order in (part, part[::-1]):
                assert confirmed(f"Внимание: {' '.join(order)} вышло") == set(), order
    for order in permutations(words):
        assert confirmed(f"канал {' '.join(order)}") == {CHANNEL}


@pytest.mark.parametrize("text", [
    "Техническое уведомление: сервис обновления перезапущен",
    "Новости: в городе сегодня открыли мост",
    "Кроновы приехали",                              # одно слово — не имя и фамилия сразу
    "Маркетинг Светлый",                             # начало слова — не падеж
    "Анна Кронова, Виктор Павлов",                   # соседи по списку — не одно имя
    "Пришёл Виктор. Кронов ушёл",
])
def test_shared_words_do_not_name_a_person(text):
    assert confirmed(text) == set()


@pytest.mark.parametrize(("text", "person"), [
    ("Встреча с Виктором Кроновым", VIKTOR),
    ("Передай Кронову Виктору", VIKTOR),
    ("Лист від Віктора Кронова", VIKTOR),
    ("Зустріч із Віктором Павловичем Кроновим", VIKTOR),
    ("Договор с Петром Лужиным", PETR),
    ("Письмо Петру Ильичу Лужину", PETR),
    ("Dima Testenko wrote", DMYTRO),
    ("Звонил Dmytro Testenko", DMYTRO),
])
def test_full_name_survives_cases_order_patronymic_and_ukrainian(text, person):
    assert confirmed(text) == {person}


def test_surname_or_lowercase_name_is_a_candidate_until_the_circle_confirms_it():
    for text, person in (("Это сказал Кронов", VIKTOR), ("доброе утро всем", SHOP)):
        assert confirmed(text) == set() and candidates(text) == {person}
        assert confirmed(text, person) == {person}
        assert confirmed(text, known=(person,)) == {person}


def test_first_name_alone_works_only_for_the_one_person_in_the_circle():
    assert confirmed("Вчера Виктор звонил", VIKTOR, MARK) == {VIKTOR}
    assert confirmed("Вчера Виктор звонил", MARK) == set()


def test_namesakes_are_candidates_and_the_circle_picks_one():
    m = MentionMatcher([PersonNames(1, "Лиза Ветрова"), PersonNames(2, "Ветрова Лиза")], [])
    assert {(x.entity_id, x.scope_ok) for x in m.find("Это Лиза Ветрова", ChatContext())} == {
        (1, False), (2, False)}
    inside = m.find("Это Лиза Ветрова", ChatContext(participants=frozenset({2})))
    assert {x.entity_id for x in inside if x.scope_ok} == {2}
