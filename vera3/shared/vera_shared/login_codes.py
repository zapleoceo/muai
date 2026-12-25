"""Коды входа и пароли в тексте сообщения. Одно место на все службы: свою копию шаблонов не заводить.

Текст показывают людям — точные `CODES`, `code_digits`, `holds_code`: суммы и телефоны не должны пропадать.
Решают, брать ли событие в базу знаний, — грубая `may_hold_code`: лишний пропуск лучше записанного кода.
"""
from __future__ import annotations

import re
import unicodedata

from vera_shared.redact_view import redact_view

# A text with a one-time code or a card check value is hidden whole.
CODES = re.compile(r"\b(?:otp|pin|cvv2?|cvc2?|2fa)\b|одноразов|код\w* (?:подтвержд|из смс|доступ)|пин-?код"
                   r"|(?:verification|security|one.time) (?:pass)?code|mã xác thực", re.I)
_WORD = r"(?<!\w)(?:код(?:а|у|ом|ы|ов)?|парол\w{1,3}|code|passcode|password|otp|pin)(?!\w)"
_DIGITS = r"(?<!\d)\d(?:[ -]?\d){3,7}(?!\d)"
_NEAR = re.compile(rf"{_WORD}\D{{0,40}}({_DIGITS})|({_DIGITS})\D{{0,40}}{_WORD}", re.I)
_MIXED = re.compile(rf"{_WORD}[\s:=—–-]{{1,5}}(?=[a-z-]{{0,11}}\d)(?=[\d-]{{0,11}}[a-z])[a-z\d-]{{4,12}}(?!\w)", re.I)

_PASSWORD_ROOT = re.compile(r"парол|passw|passcode|pass(?:es)?(?![^\W\d_])|пасс(?:ы|а|у|ом|ворд\w*)?(?![^\W\d_])"
                            r"|mật khẩu|mat khau|mã xác|ma xac|kata sandi", re.I)
_CODE_ROOT = re.compile(r"код|code|kode|(?<!\w)mã(?!\w)|(?<!\w)ma dang nhap|(?<![^\W\d_])(?:otp|pin|пін|пин)(?:s|у|а|и|ы|і|ом|ів|ов)?(?![^\W\d_])", re.I)
_FOUR_DIGITS = re.compile(r"\d(?:[\W_]{0,3}\d){3}")
# Буквы вместе с цифрой, слово латиницей заглавными или значение после двоеточия.
_VALUE = re.compile(r"(?=[^\W_]*\d)(?=\d*[^\W\d_])[^\W_]{4,}|\b[A-Z]{4,}\b|[:=]\s*[A-Za-z]{4,}")

_AMOUNT = r"(?:\d{1,3}(?:[ .,]\d{3})+|\d+)(?:[.,]\d{1,2})?(?!\d)"
_CURRENCY = r"(?:vnd|usdt?|eur|uah|rub|idr|₫|\$|€|₴|₽|฿|донг\w*|доллар\w*|евро|грн|руб\w*)"
_MONTH = r"(?:янв|фев|мар|апр|ма[йя]|июн|июл|авг|сен|окт|ноя|дек|jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-zа-я]*"
_YEAR = r"(?:19|20)\d\d(?!\d)"
_DAY, _MON = r"(?:0?[1-9]|[12]\d|3[01])", r"(?:0?[1-9]|1[0-2])"
# Явно обычные числа: дата с годом, сумма с валютой или словом о ней, телефон с плюсом, номер задачи, версия.
# Число без такого признака остаётся: оно может быть кодом.
_ORDINARY = re.compile(
    rf"(?<!\d)(?:{_DAY}[./-]{_MON}[./-]{_YEAR}|{_YEAR}-{_MON}-{_DAY}(?!\d)|{_DAY}\s+{_MONTH}(?:\s+{_YEAR})?|{_YEAR}\s*год\w*)"
    rf"|{_CURRENCY}\s*{_AMOUNT}|(?<!\d){_AMOUNT}\s*(?:k|к|тыс\.?|млн\.?)?\s*{_CURRENCY}(?!\w)"
    rf"|(?<!\w)(?:сумм|итог|бюджет|total|budget)\w*\s+{_AMOUNT}|\+\d[\d\s()-]{{8,20}}\d"
    r"|(?<!\w)(?:pr|mr|pull request|issue|ticket|jira|задач\w*|тикет\w*)\s*[#№]?\s*(?:[a-z]{2,}-)?\d+(?!\w)"
    r"|(?<!\w)(?:v|верси\w+\s+|version\s+)\d+(?:\.\d+)+(?!\w)", re.I)
# Слова про вход: рядом с ними значение ищется во всём тексте.
_ENTRY = re.compile(
    r"вх[оі]д|войти|увійти|логин|подтвержд|підтвердж|никому|не сообща|нікому|резервн|запасн|log.?in|sign.?in|verif|confirm"
    r"|backup|recovery|(?:not|n't) share|đăng nhập|dang nhap|xác nhận|xac nhan|xác minh|xac minh|xác thực|xac thuc"
    r"|masuk|verifikasi|konfirmasi", re.I)
_NEARBY = 80


def code_digits(text: str) -> set[str]:
    """Цифры рядом со словом «код», без пробелов и дефисов."""
    return {re.sub(r"\D", "", found) for pair in _NEAR.findall(text) for found in pair if found}


def holds_code(text: str) -> bool:
    """В тексте есть код входа, пароль или ключ."""
    return bool(CODES.search(text) or code_digits(text) or _MIXED.search(text) or redact_view(text) != text)


def may_hold_code(text: str) -> bool:
    """Грубо: слово о пароле — уже повод пропустить. Слово о коде — вместе с похожим на код значением рядом, а если
    там же слово про вход, то где угодно. Не мешают только явно обычные числа (`_ORDINARY`)."""
    text = unicodedata.normalize("NFKC", text)
    if _PASSWORD_ROOT.search(text) or CODES.search(text) or redact_view(text) != text:
        return True
    text = _ORDINARY.sub(" … ", text)
    if holds_code(text):
        return True
    around = [text[max(0, m.start() - _NEARBY):m.end() + _NEARBY] for m in _CODE_ROOT.finditer(text)]
    if any(_ENTRY.search(part) for part in around):
        around.append(text)
    return any(_FOUR_DIGITS.search(part) or _VALUE.search(part) for part in around)
