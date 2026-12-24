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
# Вьетнамский. Слово ищется в точном написании, а без диакритики только там, где его не спутать с обычным:
# «ho chieu nay den» это «họ chiều nay đến», а не паспорт. Имя Tien или Toan пишут с заглавной буквы.
_VI_WHO = r"(?:(?:cho|anh|em|chị|cô|chú|bác|bạn|mình|tôi|chi|co|chu|bac|ban|minh|toi)\W+){0,3}"
_VI_SUM = (r"\d[\d.,]{0,20}\s?(?:k|tr|triệu|nghìn|ngàn|tỷ|đồng|đ|trieu|nghin)\b"
           r"(?!\s+(?:lượt|người|dân|ảnh|tin|bước|sao|km|view|follow|run|luot|nguoi|dan|anh chup))")
_VIETNAMESE = (
    r"\b(?:chuyển (?:khoản|tiền)|(?:gửi|trả|nộp|hoàn|nhận|rút|vay|mượn) tiền(?! (?:đạo|vệ|bối|tố|sử|đề)\b)|thanh toán|đặt cọc|h(?:óa|oá) đơn)\b",
    r"\btiền (?:cọc|mặt|lương|thuê|phòng|nhà|điện|nước|phạt|lãi|thưởng)\b|\b(?:số tài khoản|stk|số thẻ|thẻ tín dụng|mã số thuế)\b",
    r"\b(?:chuyen khoan|(?:chuyen|tra|hoan|vay) (?-i:tien)|thanh (?-i:toan)|dat coc|(?-i:tien) coc|so tai khoan|the tin dung|ma so thue)\b",
    r"\d(?:[.,]\d{3}){1,6}\s?(?-i:đ)\b|\d{4,15}(?-i:đ)\b",
    r"(?:\d(?:[.,]\d{3}){1,6}|\d\s?(?:triệu|nghìn|ngàn|tỷ)) (?-i:đồng)\b(?! (?:nghiệp|bào|hồ|chí|đội))",
    rf"\b(?:chuyển|gửi|trả|đưa|nợ|vay|mượn|cọc|(?<!đánh )giá|phí|lương|ck|chuyen)\W+{_VI_WHO}{_VI_SUM}|{_VI_SUM}\W+ck\b",
    r"\b(?:mật khẩu|mã (?:xác nhận|xác thực|bảo mật|truy cập|otp|pin)|cấp quyền|quyền (?:truy cập|quản trị|admin))\b",
    r"\b(?:mat khau|ma (?:xac nhan|xac thuc|bao mat|truy cap|otp)|cap quyen|quyen (?:truy cap|quan tri|admin))\b",
    r"\b(?:hộ chiếu|căn cước|cccd|cmnd|chứng minh nhân dân|giấy khai sinh|bệnh án|kết quả xét nghiệm|chung minh nhan dan|giay khai sinh|ket qua xet nghiem)\b",
    r"\bchẩn đoán (?:bệnh|mắc|ung thư|tiểu đường|viêm|của bác sĩ)|\bbác sĩ\b.{0,20}\bchẩn đoán\b",
)
_OWNER_TOPIC = re.compile("|".join(_MONEY + _ACCESS + _PRIVATE + _VIETNAMESE), re.IGNORECASE)


def owner_topic(text: str) -> bool:
    """Проверки DOT или Дуэта мало: в тексте деньги, реквизиты, доступ, секрет или личные данные."""
    return _OWNER_TOPIC.search(unicodedata.normalize("NFC", text)) is not None
