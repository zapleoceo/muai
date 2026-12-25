"""Общее распознавание кодов входа."""
from __future__ import annotations

import pytest
from vera_shared.login_codes import code_digits, holds_code


@pytest.mark.parametrize("text", [
    "Код 482913", "код для входа: 4829-13", "482 913 is your code", "Пароль 1234", "otp", "код подтверждения придёт",
    "код: AB12CD", "пароль: Qwerty-98765", "mã xác thực"])
def test_codes_are_seen(text):
    assert holds_code(text)


@pytest.mark.parametrize("text", [
    "", "Решили поднять цену до 1 200 000", "Код написали и проверили", "Дресс-код вечерний", "Звоните 14 декабря 2026"])
def test_ordinary_text_is_not_a_code(text):
    assert not holds_code(text)


def test_digits_are_returned_without_separators():
    assert code_digits("код 482 913, а потом 77 человек") == {"482913"}
