"""vera_shared.knowledge.sift — детерминированный отсев до модели."""
from __future__ import annotations

import pytest
from vera_shared.knowledge.sift import COMPLEX_CHARS, SeenTexts, SiftInput, sift

LONG = "Обсуждали поставку оборудования для филиала, сроки и ответственных за приёмку. "


@pytest.mark.parametrize(("item", "reason"), [
    (SiftInput(""), "empty"),
    (SiftInput("12:30 !!!"), "empty"),
    (SiftInput("ок, спасибо!"), "ack"),
    (SiftInput("👍"), "ack"),
    (SiftInput("Новое сообщение для вас и ваших друзей", sender="@VerandamyBot"), "ignored_source"),
    (SiftInput("Анкета нового пользователя рядом", chat_title="Дайвінчик"), "ignored_source"),
    (SiftInput("Your build has finished successfully", sender="no-reply@github.com"), "service"),
    (SiftInput("Сборка завершена без ошибок сегодня", sender_is_bot=True), "service"),
    (SiftInput("Только сегодня скидка 30% на всё", sender="shop@example.com"), "promo"),
    (SiftInput("Новости недели для подписчиков", list_unsubscribe=True), "promo"),
    (SiftInput("завтра в 9"), "too_short"),
])
def test_noise_dropped_with_reason(item, reason):
    verdict = sift(item, SeenTexts())
    assert (verdict.keep, verdict.reason, verdict.needs_model) == (False, reason, False)


def test_plain_words_starting_like_ack_are_kept():
    assert sift(SiftInput("Давай встретимся завтра у офиса"), SeenTexts()).keep


def test_repeat_dropped_ignoring_case_and_spaces():
    seen = SeenTexts()
    assert sift(SiftInput("Встреча с поставщиком перенесена"), seen).keep
    assert sift(SiftInput("  встреча с   поставщиком ПЕРЕНЕСЕНА "), seen).reason == "repeat"


def test_model_only_for_significant_and_complex():
    long_text = LONG * (COMPLEX_CHARS // len(LONG) + 1)
    plain = sift(SiftInput(long_text, importance=1), SeenTexts())
    assert plain.keep and not plain.needs_model
    important = sift(SiftInput(long_text, importance=4), SeenTexts())
    assert important.needs_model and not important.decision
    decided = sift(SiftInput("Договорились: аренда с января", importance=0), SeenTexts())
    assert decided.keep and decided.decision and not decided.needs_model
    complex_decision = sift(SiftInput("Решили так. " + long_text), SeenTexts())
    assert complex_decision.needs_model and complex_decision.decision
