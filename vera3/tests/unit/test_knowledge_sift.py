"""vera_shared.knowledge.sift — явные признаки раньше шума, сомнительное не теряется."""
from __future__ import annotations

import time
from typing import Any

import pytest
from vera_shared.knowledge.queue import Change, Mutation, SourceRef
from vera_shared.knowledge.sift import (
    COMPLEX_CHARS,
    Route,
    SeenMutations,
    SiftInput,
    Signal,
    Verdict,
    sift,
)

LONG = "Обсуждали поставку оборудования для филиала, сроки и ответственных за приёмку. "


def _mutation(event_id: str = "1", change: Change = Change.NEW, seq: int = 1) -> Mutation:
    return Mutation(SourceRef("telegram", "dima", event_id, "r1"), change, seq)


def _sift(text: str, change: Change = Change.NEW, **extra: Any) -> Verdict:
    return sift(SiftInput(text, _mutation(change=change), **extra), SeenMutations())


@pytest.mark.parametrize(("text", "extra", "route", "reason"), [
    ("", {}, Route.DROP, "empty"),
    ("!!!", {}, Route.DROP, "empty"),
    ("ок, спасибо!", {}, Route.DROP, "ack"),
    ("👍", {}, Route.DROP, "ack"),
    ("Новое сообщение для вас и ваших друзей", {"sender": "@VerandamyBot"}, Route.DROP, "ignored_source"),
    ("Анкета нового пользователя рядом", {"chat_title": "Дайвінчик"}, Route.DROP, "ignored_source"),
    ("Новости недели для подписчиков", {"list_unsubscribe": True}, Route.DROP, "promo"),
    ("Только сегодня скидка 30% на всё", {}, Route.REVIEW, "promo"),
    ("Да", {}, Route.REVIEW, "yes_no"),
    ("24.12 19:30", {}, Route.REVIEW, "numeric"),
    ("завтра в 9", {}, Route.RULES, "short"),
    ("Your build has finished successfully", {"sender": "no-reply@github.com"}, Route.RULES, "service"),
    ("Давай встретимся завтра у офиса", {}, Route.RULES, "kept"),
])
def test_noise_and_doubtful(text, extra, route, reason):
    verdict = _sift(text, **extra)
    assert (verdict.route, verdict.reason) == (route, reason)
    assert verdict.keep is (route is not Route.DROP)


@pytest.mark.parametrize(("text", "extra", "reason"), [
    ("Списание 156 000 VND, остаток 2 000 000 VND", {"sender": "no-reply@bank.example"}, "money"),
    ("-500k đ", {"sender_is_bot": True}, "money"),
    ("$250", {}, "money"),
    ("156000", {"signal": Signal.FINANCE}, "finance"),
    ("Да", {"answers_question": True}, "answer"),
    ("👍", {"signal": Signal.OWNER_ANSWER}, "owner_answer"),
    ("Договор согласован", {"sender_is_bot": True}, "decision"),
    ("завтра в 9", {"importance": 4}, "important"),
])
def test_explicit_signals_survive_noise_filters(text, extra, reason):
    verdict = _sift(text, **extra)
    assert (verdict.route, verdict.reason) == (Route.RULES, reason)


def test_newsletter_with_price_is_reviewed_not_trusted():
    assert _sift("Скидка 20 %, всего 99 USD", list_unsubscribe=True) == Verdict(Route.REVIEW, "promo_money")


def test_same_text_of_other_event_is_kept_and_same_mutation_is_repeat():
    seen = SeenMutations()
    text = "Договорились: аренда с января"
    assert sift(SiftInput(text, _mutation("1")), seen).decision
    assert sift(SiftInput(text, _mutation("2")), seen).decision
    assert sift(SiftInput(text, _mutation("1")), seen).reason == "repeat"


def test_retraction_and_edit_to_noise_reach_the_facts():
    assert _sift("", Change.RETRACTED, sender="@VerandamyBot") == Verdict(Route.RULES, "retracted")
    assert _sift("", Change.CHANGED) == Verdict(Route.RULES, "changed_empty")


def test_model_only_for_significant_and_complex():
    long_text = LONG * (COMPLEX_CHARS // len(LONG) + 1)
    assert _sift(long_text, importance=1).route is Route.RULES
    assert _sift(long_text, importance=4) == Verdict(Route.MODEL, "important")
    assert _sift("Решили так. " + long_text) == Verdict(Route.MODEL, "decision", decision=True)


@pytest.mark.parametrize("piece", [
    "1", " ", "1 ", "1 ,.", "1k ", "$ ", "$", "руб", "ок ", "👍", "скидка 1", "sale 1 ", "да ", "no-", "решил"])
@pytest.mark.parametrize("tail", ["", "x", "\n!"])
def test_long_hostile_text_does_not_hold_the_worker(piece, tail):
    """До предела длины 8000 цифр разбирались 4–5 с. Обычное время — миллисекунды, предел с запасом на CI."""
    body = piece * (8000 // len(piece)) + tail
    started = time.perf_counter()
    for text in (body, "1" + body):
        _sift(text, sender=text)
    assert time.perf_counter() - started < 2


@pytest.mark.parametrize("text", [
    "1 500 000 ₫", "15 млн. VND", "12345678901234567890123456789012 usd", "100   usd", "от 20 до 30 тыс. руб"])
def test_bounded_amounts_are_still_money(text):
    assert _sift(text).reason == "money"


@pytest.mark.parametrize("text", [
    "курс доллар вырос, встречаемся вечером", "вчера 100 человек, а евро потом", "12 usdx и рядом слова всякие"])
def test_currency_without_an_amount_is_not_money(text):
    assert _sift(text).reason == "kept"


def test_a_batch_of_digit_texts_is_quick():
    """Репетиция на 600 000 событий: 200 таких текстов занимали проход на 10 с при пределе 3."""
    texts = [f"{n * 7919} " * 1400 for n in range(1, 41)]
    started = time.perf_counter()
    for text in texts:
        _sift(text)
    assert time.perf_counter() - started < 0.5
