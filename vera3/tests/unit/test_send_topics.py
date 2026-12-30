"""Деньги и отправка человеку больше не требуют согласия по ключевым словам."""
from __future__ import annotations

import pytest
from vera_shared.office import pm_consent
from vera_shared.office.decision_kind import for_owner


@pytest.mark.parametrize("text", [
    "Оплатить счёт?", "Перевести Ивану 500 долларов?", "Отправить письмо заказчику?",
    "Написать ему?", "Отправляем?", "Send it?", "Please pay the invoice", "Gửi báo cáo cho khách?",
])
def test_money_and_messages_do_not_require_owner_consent(text):
    assert not pm_consent.needs_owner(text)
    assert not pm_consent.owner_decides(text, None, None)
    assert not pm_consent.asks_approval(text)


@pytest.mark.parametrize("kind", ["payment", "new_person", "work"])
def test_legacy_matter_labels_do_not_require_consent(kind):
    assert not for_owner([kind])


@pytest.mark.parametrize("text", ["Выдать Ивану доступ?", "Удалить базу клиентов?"])
def test_other_owner_decisions_stay_with_the_owner(text):
    assert pm_consent.owner_decides(text, None, None)


def test_office_rules_version_23_has_no_outgoing_or_money_confirmation():
    from vera_mcp.room_instructions import ROOM_INSTRUCTIONS
    from vera_shared.room import office_rules

    assert office_rules.VERSION >= 23
    assert "Личное веди в Vera" in office_rules.TEXT
    assert "Личное ведут только DOT и Claude Duet" in ROOM_INSTRUCTIONS
    for text in (office_rules.TEXT, ROOM_INSTRUCTIONS):
        assert "Деньги только после" not in text
        assert "после room_task_outgoing" not in text
        assert "Отправку наружу по задаче владельца проверяет" not in text
        assert "журнал" in text
