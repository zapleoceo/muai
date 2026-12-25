"""Коды входа и пароли в тексте сообщения. Одно место на все службы: свою копию шаблонов не заводить."""
from __future__ import annotations

import re

from vera_shared.redact_view import redact_view

# A text with a one-time code or a card check value is hidden whole.
CODES = re.compile(r"\b(?:otp|pin|cvv2?|cvc2?|2fa)\b|одноразов|код\w* (?:подтвержд|из смс|доступ)|пин-?код"
                   r"|(?:verification|security|one.time) (?:pass)?code|mã xác thực", re.I)
_WORD = r"(?<!\w)(?:код(?:а|у|ом|ы|ов)?|парол\w{1,3}|code|passcode|password|otp|pin)(?!\w)"
_DIGITS = r"(?<!\d)\d(?:[ -]?\d){3,7}(?!\d)"
_NEAR = re.compile(rf"{_WORD}\D{{0,40}}({_DIGITS})|({_DIGITS})\D{{0,40}}{_WORD}", re.I)
_MIXED = re.compile(rf"{_WORD}[\s:=—–-]{{1,5}}(?=[a-z-]{{0,11}}\d)(?=[\d-]{{0,11}}[a-z])[a-z\d-]{{4,12}}(?!\w)", re.I)


def code_digits(text: str) -> set[str]:
    """Цифры рядом со словом «код», без пробелов и дефисов."""
    return {re.sub(r"\D", "", found) for pair in _NEAR.findall(text) for found in pair if found}


def holds_code(text: str) -> bool:
    """В тексте есть код входа, пароль или ключ."""
    return bool(CODES.search(text) or code_digits(text) or _MIXED.search(text) or redact_view(text) != text)
