"""Коды входа и пароли в тексте сообщения. Одно место на все службы: свою копию шаблонов не заводить.

Текст показывают людям — точные `CODES`, `code_digits`, `holds_code`: суммы и телефоны не должны пропадать.
Решает, брать ли событие в базу знаний, — `may_hold_code`: она шире, лишний пропуск лучше записанного кода.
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

_PASSWORD_ROOT = re.compile(r"парол|passw|passcode|(?:wi-?fi\s+)pass(?:es)?(?![^\W\d_])|(?<![^\W\d_])pass\s*[:=]|пасс(?:ы|а|у|ом|ворд\w*)?(?![^\W\d_])"
                            r"|mật khẩu|mat khau|mã xác|ma xac|kata sandi", re.I)
_CODE_WORD = (r"(?<![^\W_])(?:код(?:а|у|ом|е|ы|ов|ам|ами|ах|и|ів|ові)?|codes?|kode|otps?|pins?|п[иі]н(?:а|у|ом|ы|и|ів|ов)?)"
              r"(?![^\W_])")
_CODE = re.compile(_CODE_WORD, re.I)
# Код программы, товара, ошибки и подобный: рядом стоят обычные числа. Последним — номер записи (UUID и его начало).
_OTHER_CODE = re.compile(
    r"(?:исходн\w*|программн\w*|промо|дресс|штрих|qr|source|exit|status|error|promo|dress|bar|zip|country|postal)[\s-]*"
    + _CODE_WORD.removeprefix(r"(?<![^\W_])")
    + rf"|{_CODE_WORD}\s+(?:завершени|возврат|ошибк|ответ|проект|товар|стран|регион|город|валют|ветк|программ|review)\w*"
    r"|(?<!\w)[0-9a-f]{8}-[0-9a-f]{3,4}-[0-9a-f-]*", re.I)
_MONTH = r"(?:янв|фев|мар|апр|ма[йя]|июн|июл|авг|сен|окт|ноя|дек|jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-zа-я]*"
_MONEY = r"(?:vnd|usdt?|eur|uah|rub|idr|₫|\$|€|₴|₽|฿|донг\w*|доллар\w*|евро|грн|руб\w*)"
_AMOUNT = r"(?:\d{1,3}(?:[ .,]\d{3})+|\d+)(?:[.,]\d{1,2})?(?!\d)"
# Даты, суммы с валютой, телефоны и номера: целиком, чтобы их куски не приняли за код.
_ORDINARY = re.compile(
    r"(?<!\d)\d{1,2}[./-]\d{1,2}[./-](?:\d{4}|\d{2})(?!\d)|(?<!\d)\d{4}-\d{2}-\d{2}"
    rf"|(?<!\d)\d{{1,2}}\s+{_MONTH}(?:\s+\d{{4}})?|{_MONTH}\s+\d{{1,2}},?\s+\d{{4}}|(?<!\w)(?:в|с|за|in|since)\s+(?:19|20)\d\d(?!\d)"
    r"|(?<!\d)(?:19|20)\d\d\s*(?:г\.|год\w*)|\+\d[\d\s()-]{8,20}\d"
    rf"|{_MONEY}\s*{_AMOUNT}|(?<!\d){_AMOUNT}\s*(?:k|к|тыс\.?|млн\.?)?\s*{_MONEY}(?!\w)", re.I)
# Похожее на сумму или номер задачи. Вплотную к слову о коде это всё же код, поэтому убирается позже.
_ROUND = re.compile(r"(?<!\d)\d{1,3}(?:[ .,]\d{3}){2,}(?!\d)|(?<!\d)\d{1,3}[ .,]000(?!\d)|(?<!\w)[A-Z]{3,}-\d+|[#№]\s*\d+",
                    re.I)
_LINK = r"(?:\s*[:=—–-]\s*|\s+)(?:(?:is|are|it's|это|це|là)\s+)?(?:(?:the|your|ваш|твой|мой|my)\s+)?[#№]?\s*"
_TOKEN = r"(?=[^\W\d_-]{0,11}(?:-[^\W\d_]{0,8})?\d)(?=[\d-]{0,11}[^\W\d_])[^\W_]{1,12}(?:-[^\W_]{1,8}){0,3}(?<=[\w-]{4})(?![\w-])"
# Значение вплотную к слову о коде: здесь и круглое число, и год могут быть кодом.
_BESIDE = re.compile(rf"{_CODE_WORD}{_LINK}(?:{_DIGITS}|{_TOKEN})|{_CODE_WORD}\s*[:=]\s*[a-z]{{4,}}"
                     rf"|(?:{_DIGITS}|(?<![\w-]){_TOKEN}){_LINK}{_CODE_WORD}", re.I)
_AROUND = re.compile(rf"{_CODE_WORD}\D{{0,40}}{_DIGITS}|{_DIGITS}\D{{0,40}}{_CODE_WORD}", re.I)
_ENTRY = (r"(?:вх[оі]д|логин|для п[іо]дтвер|никому|не сообща|резервн|запасн|login|log.?in|sign.?in|verif|confirm"
          r"|backup|recovery|(?:not|n't) share|masuk)")
_FOR_ENTRY = re.compile(rf"{_CODE_WORD}.{{0,40}}{_ENTRY}|{_ENTRY}.{{0,40}}{_CODE_WORD}", re.I | re.S)
_FOUR_DIGITS = re.compile(r"\d(?:[\W_]{0,3}\d){3}")
# Буквы вместе с цифрой, слово латиницей заглавными или значение после двоеточия.
_VALUE = re.compile(r"(?=[^\W_]*\d)(?=\d*[^\W\d_])[^\W_]{4,}|\b[A-Z]{4,}\b|[:=]\s*[A-Za-z]{4,}")


def code_digits(text: str) -> set[str]:
    """Цифры рядом со словом «код», без пробелов и дефисов."""
    return {re.sub(r"\D", "", found) for pair in _NEAR.findall(text) for found in pair if found}


def holds_code(text: str) -> bool:
    """В тексте есть код входа, пароль или ключ."""
    return bool(CODES.search(text) or code_digits(text) or _MIXED.search(text) or redact_view(text) != text)


def may_hold_code(text: str) -> bool:
    """Для базы знаний. Слово о пароле — уже повод пропустить. Слово о коде — вместе со значением рядом,
    а если код для входа, то со значением где угодно. Даты, суммы, телефоны и номера значением не считаются."""
    text = unicodedata.normalize("NFKC", text)
    if _PASSWORD_ROOT.search(text) or CODES.search(text) or redact_view(text) != text:
        return True
    text = _ORDINARY.sub(" … ", _OTHER_CODE.sub(" ", text))
    if not _CODE.search(text):
        return False
    if _BESIDE.search(text):
        return True
    text = _ROUND.sub(" … ", text)
    if _AROUND.search(text):
        return True
    return bool(_FOR_ENTRY.search(text) and (_FOUR_DIGITS.search(text) or _VALUE.search(text)))
