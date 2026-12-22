"""Деньги, реквизиты и доступы решает владелец, обычная переписка проходит после проверки."""
from __future__ import annotations

import pytest
from vera_shared.office.send_topics import owner_topic


@pytest.mark.parametrize("text", [
    "Переведи мне 500 долларов до вечера",
    "Оплатим завтра",
    "Скинь на карту, пожалуйста",
    "Номер 4111 1111 1111 1111",
    "GB29 NWBK 6016 1331 9268 19",
    "С вас 1 200 000 VND",
    "Цена $40",
    "Please pay the invoice",
    "Выставь счёт на компанию",
    "Пароль от почты пришлю позже",
    "Код из смс 482913",
    "Дай ему доступ к папке",
    "Here is the API key",
    "ОПЛАТА ПРОШЛА",
])
def test_the_owner_decides(text):
    assert owner_topic(text)


@pytest.mark.parametrize("text", [
    "Иван, встреча в пять",
    "Посылка у соседей, забери после 18:00",
    "Перевод статьи готов, посмотри",
    "Номер рейса VN 123, вылет 25.12.2026",
    "Спасибо за счёт времени, созвонимся",
    "Мой телефон +84 90 123 45 67",
    "See you at the meeting",
])
def test_a_check_is_enough(text):
    assert not owner_topic(text)
