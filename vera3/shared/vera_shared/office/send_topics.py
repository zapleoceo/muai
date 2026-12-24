"""Темы сообщений, которые решает только владелец: деньги, реквизиты, доступы, секреты и личные документы.

Сомнение тоже ведёт к владельцу. Слова не гарантия, поэтому проверяющий всё равно читает текст.
"""
from __future__ import annotations

import re
import unicodedata

_MONEY = (
    r"\b(?:оплат|плат[её]ж|плач[уе]|заплат|доплат|предоплат|выплат|аванс|реквизит|инвойс|возврат\w* (?:денег|средств))",
    r"\b(?:перевед[иуеё]|переведите|перечисл|зачисл|скин(?:ь|у|ьте|ем)\b.{0,30}(?:ден|карт|сч[её]т))",
    r"\bперевод\w*.{0,20}(?:ден|средств|карт|сч[её]т)",
    r"\b(?:деньг|денег|денеж|куп(?:лю|им|ите)\b|покупа[юе]|закаж[уе]м?\b|займ|одолж|в долг\b|крипт|кошел[её]к|usdt\b)",
    r"\bсч[её]т\w* (?:на оплат|к оплат)|\b(?:на|с) (?:ваш |мой |твой |наш )?сч[её]т\b|\bвыстав\w* сч[её]т",
    r"\b(?:pay|paid|payment|invoice|refund|deposit|wire|iban|swift|purchase|bank transfer|transfer (?:the )?(?:money|funds))\b",
    r"[$€£₴₽₫₿₸]",
    r"\d[\d\s.,]{0,20}(?:к|тыс\w*|млн|k|m)?\s?(?:руб\w*|грн|гривн\w*|доллар\w*|бакс\w*|евро|донг\w*|тенге|usd|eur|uah|vnd|rub|kzt|usdt|btc|eth)\b",
    r"(?<!\d)(?:\d[ -]?){16}(?!\d)",
    r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]){11,30}\b",
)
_ACCESS = (
    r"\b(?:парол|логин\w*\b|одноразов\w* код|код\w* (?:подтвержд|доступ|из (?:смс|sms))|пин-?код|cvv|cvc|сид-?фраз|секретн\w* (?:фраз|слов|код)|кодов\w* слов)",
    r"\b(?:api[ -]?key|ключ\w* (?:api|доступа)|private key|token|токен|password|passcode|credential|otp|2fa|seed phrase)",
    r"\bдоступ(?:а|у|ом|ы|ов)?\b",
    r"\b(?:администратор|админ(?:ом|а|у)?\b|прав\w* (?:на|доступа|админ|редактир)|владельц\w* (?:папк|групп|канал|чат))",
    r"\b(?:grant|give|share)\w*\b.{0,30}\baccess\b",
)
_PRIVATE = (
    r"\b(?:диагноз|медкарт|истори\w* болезни|результат\w* анализ|паспорт\w*|снилс|инн\b|свидетельств\w* о рождении)",
    r"\b(?:diagnosis|medical record|passport)\b",
)
# Вьетнамский сверяется без диакритики: так пишут и люди, и телефоны.
_VIETNAMESE = (
    r"\b(?:chuyen (?:khoan|tien)|ck|thanh toan|(?:tra|gui|nop|hoan|nhan|rut|vay|muon|no|ung|tam ung) tien|tien (?:coc|mat|luong|cong|thue|phong|nha)|dat coc|hoa don|ngan hang|(?:so )?tai khoan|stk|so the|the tin dung)\b",
    r"\d\s?(?:trieu|tr|nghin|ngan|ty|dong)\b|\d{1,3}(?:[.,]\d{3})+\s?d\b|\d{4,}\s?d\b",
    r"\b(?:chuyen|gui|tra|dua)\b.{0,30}\d\s?k\b",
    r"\b(?:mat khau|(?:ma|so) (?:xac nhan|xac thuc|xac minh|bao mat|bi mat|truy cap|kich hoat|pin|otp)|khoa (?:api|bi mat)|cum tu khoi phuc|dang nhap|truy cap|quan tri vien|cap quyen|quyen (?:admin|quan tri|chinh sua))\b",
    r"\b(?:ho chieu|can cuoc|cccd|cmnd|chung minh (?:nhan dan|thu)|giay khai sinh|benh an|chan doan|ket qua xet nghiem|ma so thue)\b",
)
# Без диакритики эти слова совпали бы с обычными: tiền и tiện, mua и mưa.
_VIETNAMESE_EXACT = (r"\btiền\b", r"\bmua\b", r"\d\s?đ\b")
_OWNER_TOPIC = re.compile("|".join(_MONEY + _ACCESS + _PRIVATE + _VIETNAMESE_EXACT), re.IGNORECASE)
_OWNER_TOPIC_PLAIN = re.compile("|".join(_VIETNAMESE), re.IGNORECASE)


def _plain(text: str) -> str:
    """Текст без диакритики: «Chuyển khoản» → «chuyen khoan»."""
    letters = unicodedata.normalize("NFD", text.casefold().replace("đ", "d"))
    return "".join(c for c in letters if not unicodedata.combining(c))


def owner_topic(text: str) -> bool:
    """Проверки DOT или Дуэта мало: в тексте деньги, реквизиты, доступ, секрет или личные данные."""
    text = unicodedata.normalize("NFC", text)
    return bool(_OWNER_TOPIC.search(text) or _OWNER_TOPIC_PLAIN.search(_plain(text)))
