"""Общее распознавание кодов входа."""
from __future__ import annotations

import re
import unicodedata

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


_WAS_PASSWORD_ROOT = re.compile(r"парол|passw|passcode|pass(?:es)?(?![^\W\d_])|пасс(?:ы|а|у|ом|ворд\w*)?(?![^\W\d_])"
                            r"|mật khẩu|mat khau|mã xác|ma xac|kata sandi", re.I)
_WAS_CODE_ROOT = re.compile(r"код|code|kode|(?<![^\W\d_])(?:otp|pin|пін|пин)(?:s|у|а|и|ы|і|ом|ів|ов)?(?![^\W\d_])", re.I)
_WAS_FOUR_DIGITS = re.compile(r"\d(?:[\W_]{0,3}\d){3}")
_WAS_VALUE = re.compile(r"(?=[^\W_]*\d)(?=\d*[^\W\d_])[^\W_]{4,}|\b[A-Z]{4,}\b|[:=]\s*[A-Za-z]{4,}")


def _before(text: str) -> bool:
    """Правило, каким оно было: списано сюда, чтобы нынешнее нельзя было сузить незаметно."""
    text = unicodedata.normalize("NFKC", text)
    return bool(_WAS_PASSWORD_ROOT.search(text) or holds_code(text)
                or _WAS_CODE_ROOT.search(text) and (_WAS_FOUR_DIGITS.search(text) or _WAS_VALUE.search(text)))


_SHAPES = ["4821", "48213", "482913", "48 21", "482-913", "48.21", "4 8 2 1", "4_8_2_1", "482 000", "1 482 913", "2026", "14.12.26", "14.12.2026", "2026-12-14", "12 05 2026", "+48 21 99 12 35", "4821 VND",
           "AB12", "a1b2c3", "AB12-CD34", "a1b2.c3d4", "G-482913", "ABC-4821", "#4821", "№ 4821", "QWER", "QWER TYUI", "４８２１",
           "1a2b3c4d-5e6f-", "v4821", "alpha42", "42alpha"]
_PHRASES = ["код {}", "код: {}", "{} — ваш код", "код{}", "код комнаты {}", "код у гостя сегодня такой {}", "коди {}",
            "код ошибки {}", "код товара {}", "промокод {}", "QR-код {}", "исходный код {}", "exit code {}", "code {}",
            "your code is {}", "codes for the guest room today: {}", "{} is the code", "pin {}", "OTP {}", "pass {}", "UI pass {}",
            "bypass {}", "пасс {}", "kode masuk {}", "mã xác nhận {}", "код для входа. Никому его не показывайте. {}",
            "error code для входа: {}", "код товара для входа {}", "log in with the code we have sent to you: {}",
            "Код для входа действует недолго, его нельзя передавать другим гостям и сотрудникам дома, вот он наконец: {}",
            "код лежит в конверте. " + "Гости приедут вечером, встретьте их у ворот. " * 5 + "{}",
            "{}. " + "Гости приедут вечером, встретьте их у ворот. " * 5 + "Это код"]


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
