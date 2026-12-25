"""Общее распознавание кодов входа."""
from __future__ import annotations

import pytest
from vera_shared.login_codes import code_digits, holds_code, may_hold_code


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


@pytest.mark.parametrize("text", [
    # ru
    "код 4821", "коды: 4821, 9912", "4821 — ваш код", "кодами 48-21 и 99-12", "код для входа в кабинет гостя такой: 4 8 2 1",
    "пароль от сети ромашка", "пароли поменяли на qwerty12", "qwerty12 это новый пароль", "пин 4821", "пин-код 48 21",
    # uk
    "код входу 4821", "коди входу 4821 9912", "4821-9912 — коди", "кодів два, 4821 та 9912", "пароль від wifi qwerty12",
    "паролі від wifi sunflower", "пін 4821", "4821 це пін",
    # en
    "code 4821", "codes: 4821", "4821 and 9912 are the codes", "code 48-21", "code AB12CD", "code: sunflower",
    "backup codes ABCD EFGH", "password sunflower", "passwords are sunflower and qwerty12", "passcode 48 21", "pins 4821 9912",
    "OTP 4821", "sunflower is the password",
    "wifi pass sunflower", "pass: qwerty12", "пасс от сети ромашка", "пассы 4821",
    # vi, id
    "mật khẩu wifi là hoahong", "mat khau wifi hoahong", "mã xác nhận 4821", "ma xac thuc 48-21", "4821 là mã xác minh",
    "kata sandi wifi melati", "kode 4821", "4821 kode masuk"])
def test_facts_skip_anything_that_may_be_a_code(text):
    assert may_hold_code(text) and may_hold_code(text.upper())


@pytest.mark.parametrize("text", [
    "", "Решили поднять цену до 1 200 000", "Код написали и проверили", "Дресс-код вечерний", "Shopping 14 December 2026",
    "Звоните +84 90 123 45 67",
    "Passport 4821 is ready", "Passengers: 4821", "Пассажиров 4821"])
def test_facts_keep_ordinary_text(text):
    assert not may_hold_code(text)


@pytest.mark.parametrize("text", [
    "Коды товаров утвердили сегодня на общем собрании, итоговая сумма 1 200 000",
    "Дресс-код согласован со всеми гостями и ведущими, звоните +84 90 123 45 67"])
def test_text_for_people_keeps_sums_and_phones(text):
    """Точная функция такое не трогает, грубая событие пропускает."""
    assert not holds_code(text) and may_hold_code(text)
