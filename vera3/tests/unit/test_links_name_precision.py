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
    m = MentionMatcher([PersonNames(1, "Соня Ветрова"), PersonNames(2, "Ветрова Соня")], [])
    assert {(x.entity_id, x.scope_ok) for x in m.find("Это Соня Ветрова", ChatContext())} == {
        (1, False), (2, False)}
    inside = m.find("Это Соня Ветрова", ChatContext(participants=frozenset({2})))
    assert {x.entity_id for x in inside if x.scope_ok} == {2}


SHORT_NAMES = {
    ("Юра", "Кронов"): "Юра Кронов|Юры Кронова|Юре Кронову|Юру Кронова|Юрой Кроновым|Юре Кронове",
    ("Ольга", "Лужина"): "Ольга Лужина|Ольги Лужиной|Ольге Лужиной|Ольгу Лужину|Ольгой Лужиной",
    ("Вера", "Кронова"): "Вера Кронова|Веры Кроновой|Вере Кроновой|Веру Кронову|Верой Кроновой",
    ("Віра", "Лужина"): "Віра Лужина|Віри Лужиної|Вірі Лужиній|Віру Лужину|Вірою Лужиною",
    ("Виктор", "Новиков"): "Виктор Новиков|Виктора Новикова|Виктору Новикову|Виктором Новиковым|Викторе Новикове",
    ("Марк", "Боровиков"): "Марк Боровиков|Марка Боровикова|Марку Боровикову|Марком Боровиковым|Марке Боровикове",
}


@pytest.mark.parametrize(("name", "forms"), SHORT_NAMES.items())
def test_every_case_and_order_of_a_full_name_is_a_link(name, forms):
    m = MentionMatcher([PersonNames(1, " ".join(name))], [])
    for form in forms.split("|"):
        first, last = form.split()
        for text in (f"Вчера {first} {last} был", f"Вчера {last} {first} был"):
            assert [(x.entity_id, x.scope_ok) for x in m.find(text, ChatContext())] == [(1, True)], text


@pytest.mark.parametrize(("name", "forms"), [
    ("Марк Абрамович", "Марк Абрамович|Марка Абрамовича|Марку Абрамовичу|Марком Абрамовичем|Марке Абрамовиче"),
    ("Вера Павловна", "Вера Павловна|Веры Павловны|Вере Павловне|Веру Павловну|Верой Павловной"),
])
def test_a_name_with_only_a_patronymic_shaped_word_needs_the_circle(name, forms):
    m = MentionMatcher([PersonNames(1, name)], [])
    circle = ChatContext(participants=frozenset({1}))
    for form in forms.split("|"):
        for order in (form.split(), form.split()[::-1]):
            text = f"Вчера {' '.join(order)} был"
            assert [x.scope_ok for x in m.find(text, ChatContext())] == [False], text
            assert any(x.scope_ok and x.confidence == 0.95 for x in m.find(text, circle)), text
    assert m.find(f"Вчера {name.split()[0]} был", ChatContext()) == []


def test_patronymic_is_dropped_but_the_surname_that_looks_like_one_is_not():
    for name in ("Вера Павловна Абрамович", "Абрамович Вера Павловна"):
        m = MentionMatcher([PersonNames(1, name)], [])
        for text in ("Это Вера Абрамович", "Это Вера Павловна Абрамович"):
            assert [x.scope_ok for x in m.find(text, ChatContext())] == [True], (name, text)
        assert not [x for x in m.find("Это Вера Павловна", ChatContext()) if x.scope_ok]
