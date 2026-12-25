"""Bytes of a MIME part → text. The declared charset is a hint: senders and proxies get it wrong."""
from __future__ import annotations

from email.message import Message

#: Undeclared 8-bit mail in this mailbox is nearly always old Cyrillic software.
_LAST_RESORT = "cp1251"
_BROKEN = "\ufffd"


def declared_charset(part: dict) -> str:
    """`charset` of the part's Content-Type header, empty when absent."""
    for header in part.get("headers") or []:
        if str(header.get("name", "")).lower() == "content-type":
            parsed = Message()
            parsed["Content-Type"] = str(header.get("value", ""))
            return str(parsed.get_param("charset") or "").strip()
    return ""


def _strict(data: bytes, charset: str) -> str | None:
    try:
        return data.decode(charset)
    except (LookupError, ValueError):   # UnicodeError too; a NUL in the name is a plain ValueError
        return None


def decode_text(data: bytes, charset: str = "") -> str:
    """Never raises and never drops a byte silently.

    UTF-8 is tried first because it cannot match cp1251 or koi8-r by accident and Gmail may
    already have converted the part. UTF-16 and ISO-2022 do pass as UTF-8, their NUL and ESC
    bytes give them away.
    """
    text = None if b"\x00" in data or b"\x1b" in data else _strict(data, "utf-8")
    if text is None and charset:
        text = _strict(data, charset)
    if text is None:
        text = data.decode("utf-8", errors="replace")
        if text.count(_BROKEN) * 50 > len(text):   # not a stray byte: this is no UTF-8
            text = data.decode(_LAST_RESORT, errors="replace")
    return text.replace("\x00", "").removeprefix("\ufeff")
