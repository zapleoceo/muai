"""Общее распознавание кодов входа."""
from __future__ import annotations

import time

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
    "kata sandi wifi melati", "kode 4821", "4821 kode masuk",
    # вплотную к слову кодом бывает и круглое число, и год
    "Код 482 000", "код: 2026", "код у него такой: 4821", "код a1b2-c3d4", "AB12-CD34 — ваш код", "код FB-48213",
    "a1b2c3 is your code", "Ваш код G-482913",
    # код для входа: значение может стоять далеко
    "Код для входа никому не сообщайте, даже сотрудникам банка и службы поддержки гостей. 4821",
    "Login code for the guest cabinet of the hotel, please keep it to yourself today: 48213",
    "Решили 14.12.2026 на 1 200 000 VND, код 4821", "Заказ №12345, код от двери 4821",
    "Код 4821, 500 USD на счёте", "Код 4821 50 грн", "код №4821", "code #4821"])
def test_facts_skip_anything_that_may_be_a_code(text):
    assert may_hold_code(text) and may_hold_code(text.upper())


@pytest.mark.parametrize("text", [
    "", "Решили поднять цену до 1 200 000", "Код написали и проверили", "Дресс-код вечерний", "Shopping 14 December 2026",
    "Звоните +84 90 123 45 67",
    "Passport 4821 is ready", "Passengers: 4821", "Пассажиров 4821",
    # даты
    "Код проверили 14.12.2026 и приняли", "Код переписали в 2026 году", "2026-12-14 код приняли", "14 декабря 2026 код сдали",
    # суммы и телефоны
    "Код купили за 15 000 VND", "Код стоит $4500", "За код отдали 12500 грн", "Код продали, итог 1 200 000",
    "Код согласован, звоните +84 90 123 45 67",
    # номера и чужие «коды»
    "Код смотрите в PR #48213", "Код из SINOS-2451 приняли", "Код ошибки 5023", "завершилась с кодом 137", "exit code 1024",
    "status code 5030", "исходный код занял 4821 строку", "QR-код 4821", "Промокод 4821", "Код товара 48213",
    "Время: 10:20:30 - Код: 1a2b3c4d-5e6f- - Имя", "Кодекс 4821", "Кодирование 4821", "bypass 4821", "UI pass 4821"])
def test_facts_keep_ordinary_text(text):
    assert not may_hold_code(text)


@pytest.mark.parametrize("text", [
    "Коды товаров утвердили сегодня на общем собрании, итоговая сумма 1 200 000",
    "Дресс-код согласован со всеми гостями и ведущими, звоните +84 90 123 45 67"])
def test_sums_and_phones_near_other_codes_stay(text):
    assert not holds_code(text) and not may_hold_code(text)


@pytest.mark.parametrize("text", ["код " * 10000, "1 " * 20000, "a1-" * 15000, "код для " + "4 8 " * 10000])
def test_long_text_is_checked_fast(text):
    started = time.perf_counter()
    may_hold_code(text)
    assert time.perf_counter() - started < 2
