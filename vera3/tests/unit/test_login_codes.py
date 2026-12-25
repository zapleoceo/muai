"""Общее распознавание кодов входа."""
from __future__ import annotations

import time
import unicodedata

import pytest
from vera_shared import login_codes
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
    "Коды товаров утвердили сегодня на общем собрании, итоговая сумма 1 200 000",
    "Дресс-код согласован со всеми гостями и ведущими, звоните +84 90 123 45 67",
    # номера задач и версии
    "Код смотрите в PR #48213", "Код из задачи ABC-2451 приняли", "Код собран, версия 48.21.3", "завершилась с кодом 137"])
def test_facts_keep_ordinary_text(text):
    assert not may_hold_code(text)


def _before(text: str) -> bool:
    """Прежнее правило без исключений для обычных чисел. С ним сверяется нынешнее."""
    text = unicodedata.normalize("NFKC", text)
    if login_codes._PASSWORD_ROOT.search(text) or holds_code(text):
        return True
    return bool(login_codes._CODE_ROOT.search(text)
                and (login_codes._FOUR_DIGITS.search(text) or login_codes._VALUE.search(text)))


_SHAPES = ["4821", "48213", "482913", "48 21", "482-913", "48.21", "4 8 2 1", "4_8_2_1", "482 000", "1 482 913", "2026", "14.12.26",
           "AB12", "a1b2c3", "AB12-CD34", "a1b2.c3d4", "G-482913", "ABC-4821", "#4821", "№ 4821", "QWER", "QWER TYUI", "４８２１",
           "1a2b3c4d-5e6f-", "v4821", "alpha42", "42alpha"]
_PHRASES = ["код {}", "код: {}", "{} — ваш код", "код{}", "код комнаты {}", "код у гостя сегодня такой {}", "коди {}",
            "код ошибки {}", "код товара {}", "промокод {}", "QR-код {}", "исходный код {}", "exit code {}", "code {}",
            "your code is {}", "codes for the guest room today: {}", "{} is the code", "pin {}", "OTP {}", "pass {}", "UI pass {}",
            "bypass {}", "пасс {}", "kode masuk {}", "mã xác nhận {}", "код для входа. Никому его не показывайте. {}",
            "error code для входа: {}", "код товара для входа {}", "log in with the code we have sent to you: {}",
            "Код для входа действует недолго, его нельзя передавать другим гостям и сотрудникам дома, вот он наконец: {}"]


@pytest.mark.parametrize("phrase", _PHRASES)
def test_nothing_code_like_is_lost_against_the_previous_rule(phrase):
    lost = [text for shape in _SHAPES for text in (phrase.format(shape), phrase.format(shape).upper())
            if _before(text) and not may_hold_code(text)]
    assert not lost


@pytest.mark.parametrize("text", [
    "mã đăng nhập 4821", "Đăng nhập bằng mã 4821", "ma dang nhap 4821", "mã đăng nhập: a1b2c3", "mã xác minh 48-21",
    "Mã để đăng nhập vào phòng khách, xin đừng đưa cho người khác hoặc nhân viên của khách sạn này nhé: 48213"])
def test_vietnamese_sign_in_codes_are_seen(text):
    assert may_hold_code(text)


@pytest.mark.parametrize("text", ["код " * 10000, "1 " * 20000, "a1-" * 15000, "код для " + "4 8 " * 10000])
def test_long_text_is_checked_fast(text):
    started = time.perf_counter()
    may_hold_code(text)
    assert time.perf_counter() - started < 2
