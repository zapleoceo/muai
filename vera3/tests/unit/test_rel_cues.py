"""vera_shared.graph.rel_cues — факт должен называть само отношение.

Все имена и факты выдуманы. Каждый «ложный» случай повторяет класс, найденный
аудитом Wiki 2026-12-26: приветствие, бронь, приглашение, строка о деньгах,
родство без слова родства, поддержка сервиса, перевёрнутое направление.
"""
from __future__ import annotations

from pathlib import Path

import pytest
from vera_shared.graph.rel_cues import (
    REJECT_DIRECTION,
    REJECT_KINSHIP,
    REJECT_MONEY,
    REJECT_NO_CUE,
    REJECT_SUPPORT,
    cue_reject_reason,
)
from vera_shared.graph.rel_text import End, Evidence, first_mention
from vera_shared.graph.rel_validate import relationship_reject_reason

ANNA, BORIS = ("Анна Орлова",), ("Борис Лем",)
VERA_ROOT = Path(__file__).resolve().parents[2]


def ev(fact, subject=ANNA, obj=BORIS, *, author=False):
    return Evidence(fact, End(subject, strong=True, author=author), End(obj, strong=True))


@pytest.mark.parametrize(("predicate", "fact", "why"), [
    # приветствие, упоминание, бронь, приглашение, встреча — не отношение
    ("friend_of", "Привет, Борис Лем! Анна Орлова передаёт привет", REJECT_NO_CUE),
    ("friend_of", "Анна Орлова и Борис Лем записаны на встречу в пятницу", REJECT_NO_CUE),
    ("friend_of", "Анна Орлова забронировала стол, Борис Лем приглашён", REJECT_NO_CUE),
    ("coworker_of", "Анна Орлова упомянула Бориса Лема в чате", REJECT_NO_CUE),
    ("boss_of", "Анна Орлова пригласила Бориса Лема на встречу", REJECT_NO_CUE),
    ("friend_of", "Анна Орлова и Борис Лем помогают друг другу", REJECT_NO_CUE),
    ("friend_of", "Анна Орлова встретила другой вариант с Борисом Лемом", REJECT_NO_CUE),
    # деньги — не должность и не заказ
    ("boss_of", "Борис Лем перевёл Анне Орловой 500 $ за заказ", REJECT_MONEY),
    ("client_of", "Анна Орлова оплатила счёт Бориса Лема, 1200 руб.", REJECT_MONEY),
    ("vendor_of", "Борис Лем получил оплату от Анны Орловой", REJECT_MONEY),
    ("reports_to", "Анна Орлова: зарплата от Бориса Лема пришла", REJECT_MONEY),
    # родство без прямого слова
    ("spouse_of", "Анна Орлова и Борис Лем сидели рядом на встрече", REJECT_KINSHIP),
    ("parent_of", "Борис Лем поздравил Анну Орлову с днём рождения", REJECT_KINSHIP),
    ("child_of", "Анна Орлова написала Борису Лему", REJECT_KINSHIP),
    # поддержка внешнего сервиса
    ("coworker_of", "Служба поддержки сервиса ответила Анне Орловой, оператор Борис Лем",
     REJECT_SUPPORT),
    ("coworker_of", "Анна Орлова написала в support, Борис Лем ответил", REJECT_SUPPORT),
    # перевёрнутое направление (subject — Анна, object — Борис)
    ("client_of", "Борис Лем — клиент Анны Орловой", REJECT_DIRECTION),
    ("vendor_of", "Анна Орлова — клиент Бориса Лема", REJECT_DIRECTION),
    ("boss_of", "Анна Орлова подчиняется Борису Лему", REJECT_DIRECTION),
    ("reports_to", "Анна Орлова — начальник Бориса Лема", REJECT_DIRECTION),
    ("parent_of", "Анна Орлова — дочь Бориса Лема", REJECT_DIRECTION),
    ("child_of", "Анна Орлова — мама Бориса Лема", REJECT_DIRECTION),
])
def test_false_link_is_rejected(predicate, fact, why):
    assert cue_reject_reason(predicate, ev(fact)) == why


@pytest.mark.parametrize(("predicate", "fact"), [
    ("friend_of", "Анна Орлова и Борис Лем — друзья"),
    ("coworker_of", "Анна Орлова и Борис Лем — коллеги"),
    ("coworker_of", "Борис Лем — сотрудник поддержки и коллега Анны Орловой"),
    ("boss_of", "Анна Орлова — начальник Бориса Лема"),
    ("boss_of", "Анна Орлова руководит Борисом Лемом"),
    ("reports_to", "Анна Орлова подчиняется Борису Лему"),
    ("boss_of", "Анна Орлова — начальник Бориса Лема, платит ему 500 $"),
    ("client_of", "Анна Орлова — клиент Бориса Лема"),
    ("vendor_of", "Борис Лем — клиент Анны Орловой"),     # Борис клиент → Анна поставщик
    ("vendor_of", "Анна Орлова — поставщик Бориса Лема"),
    ("parent_of", "Анна Орлова — мама Бориса Лема"),
    ("child_of", "Анна Орлова — дочь Бориса Лема"),
    ("spouse_of", "Анна Орлова — жена Бориса Лема"),
    # притяжательное: чьё слово роли, правило не определяет и молчит (направление
    # такого факта проверяет модель `rel_verify`)
    ("boss_of", "Анна Орлова и её начальник Борис Лем"),
    # неоднозначные обороты: роль не первого имени — правило молчит, проверит rel_verify
    ("parent_of", "У Анны Орловой есть сын Борис Лем"),
    ("child_of", "У Анны Орловой есть сын Борис Лем"),
    ("parent_of", "Анна Орлова и дочь Борис Лем"),
    ("child_of", "Анна Орлова и дочь Борис Лем"),
    ("reports_to", "У Анны Орловой начальник Борис Лем"),
    ("boss_of", "У Анны Орловой начальник Борис Лем"),
    ("reports_to", "Анна Орлова работает под руководством Бориса Лема"),
    ("boss_of", "Анна Орлова работает под руководством Бориса Лема"),
    ("client_of", "Анна Орлова наняла подрядчика Бориса Лема"),
    ("vendor_of", "Анна Орлова наняла подрядчика Бориса Лема"),
    # слово роли вне пространства между концами направления не решает
    ("reports_to", "Начальник Анны Орловой — Борис Лем"),
    # предикаты вне таблицы правила не проверяют
    ("works_at", "Анна Орлова упомянула Бориса Лема"),
    ("lives_in", "Анна Орлова упомянула Бориса Лема"),
])
def test_stated_link_passes(predicate, fact):
    assert cue_reject_reason(predicate, ev(fact)) is None


def test_client_of_passes_when_subject_is_named_first():
    """Субъект — Борис: «Борис Лем — клиент Анны Орловой» верно для client_of."""
    assert cue_reject_reason("client_of", ev("Борис Лем — клиент Анны Орловой",
                                             subject=BORIS, obj=ANNA)) is None


def test_author_ends_are_not_direction_checked():
    """«Моя дочь Катя»: конец «я» назван местоимением, направление проверит модель."""
    fact = "Моя дочь Анна Орлова"
    assert cue_reject_reason("parent_of", ev(fact, subject=BORIS, author=True)) is None


def test_empty_fact_is_not_this_rules_business():
    assert cue_reject_reason("friend_of", ev(None)) is None
    assert cue_reject_reason("friend_of", ev("")) is None


def test_first_mention_positions():
    fact = "Борис Лем — клиент Анны Орловой"
    assert first_mention(fact, End(BORIS)) == 0
    # «Анны» ключ короткого имени «Анна» не ловит (падеж меняет основу), фамилия ловит
    assert first_mention(fact, End(ANNA)) == fact.casefold().index("орловой")
    assert first_mention(fact, End(("Игорь Тестов",))) is None
    assert first_mention(None, End(BORIS)) is None
    assert first_mention("Я знаю Анну Орлову", End(("Борис",), author=True)) == 0


def _validate(predicate, fact, **kw):
    return relationship_reject_reason(
        subject_name=ANNA[0], subject_type="person", predicate=predicate,
        object_name=BORIS[0], object_type="person", confidence=0.9,
        evidence=ev(fact), **kw)


def test_validate_applies_cues_to_new_links_only_when_asked():
    fact = "Анна Орлова и Борис Лем записаны на встречу"
    assert _validate("friend_of", fact) == REJECT_NO_CUE
    # чистка накопленного правило не включает: решение о старых строках за владельцем
    assert _validate("friend_of", fact, check_cues=False) is None


def test_validate_keeps_good_link():
    assert _validate("friend_of", "Анна Орлова и Борис Лем — друзья") is None


def test_fact_mismatch_still_wins_over_cues():
    assert _validate("friend_of", "они друзья") == "fact_mismatch"


def test_services_do_not_show_first_seen_at_as_fact_date():
    """`relationships.first_seen_at` — день записи в граф, не дата сообщения (у 1627 из
    1817 связей расходится больше чем на неделю). Ни один сервис его не читает и не
    показывает; дату факта берут из `events.occurred_at` по `derived_from_event_id`."""
    sources = [p for p in (VERA_ROOT / "services").rglob("*")
               if p.suffix in {".py", ".js", ".html"}]
    offenders = [str(p.relative_to(VERA_ROOT)) for p in sources
                 if "first_seen_at" in p.read_text("utf-8", errors="ignore")]
    assert sources and offenders == []
