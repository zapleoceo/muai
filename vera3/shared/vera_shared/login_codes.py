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
_CODE_ROOT = re.compile(r"код|code|kode|(?<!\w)mã(?!\w)|đăng nhập|dang nhap|xác (?:nhận|minh)|xac (?:nhan|minh)"
                        r"|(?<![^\W\d_])(?:otp|pin|пін|пин)(?:s|у|а|и|ы|і|ом|ів|ов)?(?![^\W\d_])", re.I)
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
    """Грубо: слово о пароле — уже повод пропустить, слово о коде — вместе с похожим на код значением где угодно."""
    text = unicodedata.normalize("NFKC", text)
    if _PASSWORD_ROOT.search(text) or holds_code(text):
        return True
    return bool(_CODE_ROOT.search(text) and (_FOUR_DIGITS.search(text) or _VALUE.search(text)))
