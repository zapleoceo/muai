"""Bytes of a MIME part → text. The declared charset is a hint: senders and proxies get it wrong."""
from __future__ import annotations

import codecs
from email.message import Message

#: Undeclared 8-bit mail in this mailbox is nearly always old Cyrillic software.
_LAST_RESORT = "cp1251"
_BROKEN = "\ufffd"
#: Python codec names. A broken letter that declares one of these, or a bare default, may well be cp1251.
_CYRILLIC_OR_DEFAULT = frozenset({
    "ascii", "utf-8", "utf-8-sig", "cp1251", "koi8-r", "koi8-u", "koi8-t", "kz1048", "ptcp154",
    "iso8859-5", "cp855", "cp866", "cp1125", "mac-cyrillic"})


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


def _foreign(data: bytes, charset: str) -> str | None:
    """By the declared non-Cyrillic charset, with marks in place of broken bytes."""
    try:
        if codecs.lookup(charset).name in _CYRILLIC_OR_DEFAULT:
            return None
        return data.decode(charset, errors="replace")
    except (LookupError, ValueError):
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
        foreign = _foreign(data, charset)
        # NUL and ESC: not UTF-8, see above. Otherwise the header may be outdated, fewer marks win.
        if foreign is not None and (b"\x00" in data or b"\x1b" in data
                                    or foreign.count(_BROKEN) <= text.count(_BROKEN)):
            text = foreign
        elif text.count(_BROKEN) * 50 > len(text):   # not a stray byte: this is no UTF-8
            text = data.decode(_LAST_RESORT, errors="replace")
    return text.replace("\x00", "").removeprefix("\ufeff")
