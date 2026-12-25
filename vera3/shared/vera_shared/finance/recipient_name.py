"""Называет ли поле получателя кого-то. Чистые функции: ничего не читают и не пишут.

Номер карты или счёта и слова о самом платеже («карта», «перевод», «Card purchase») получателя не называют:
под ними стоят операции с разными людьми и магазинами. В сомнении ответ «нет», тогда об операциях спрашивают отдельно.
"""

from __future__ import annotations

import re
import unicodedata

_MASK = "*•●∙#"
_SPLIT = re.compile(r"[\s/\\|,;:()\[\]«»\"]+")
_WORD = re.compile(r"[^\W\d_]+")
_IBAN = re.compile(rf"\b[a-z]{{2}}\d{{2}} ?(?:[a-z]{{4}})?(?: ?[\d{_MASK}]){{6,}}")
_HIDDEN = re.compile(rf"[{_MASK}]{{2,}}|[*•●∙]\d|\d[*•●∙]|\.{{2,}}\d|[xх]{{2,}}\d|\d[xх]{{2,}}")
_NUMBER = re.compile(r"\d{4,}")
_LONG_CODE = 5  # столько цифр вместе с буквами: номер документа, а не имя


# Facebook ставит после звёздочки новый код при каждом списании. У других (PAYPAL *SHOP) там стоит сам магазин.
_CHARGE_CODE = re.compile(r"(facebk) ?\* ?(?=[a-z]*\d)[a-z\d]{8,12}")


def recipient(name: str | None) -> str:
    """Получатель для сравнения целиком: без различия регистра и пробелов и без кода отдельного списания.

    Одна функция и для правил владельца, и для групп похожих у Финансиста."""
    said = " ".join((name or "").split()).casefold()
    charge = _CHARGE_CODE.fullmatch(said)
    return charge[1] if charge else said


# Эти продавцы ставят после звёздочки номер заказа. Чужих магазинов они там не пишут, в отличие от PAYPAL и XDT.
_ORDER = re.compile(r"(grab|airbnb|ebay o) ?\* ?(?=[a-z-]*\d)[a-z\d-]{8,}")


def numbered(name: str | None) -> bool:
    """Продавец назван вместе с номером заказа: операции с ним похожи, но ответ об одной других не объясняет."""
    return _ORDER.fullmatch(recipient(name)) is not None


def seller(name: str | None) -> str:
    """Продавец для группы вопросов: `recipient` без номера заказа. Правила владельца сравнивают `recipient`."""
    said = recipient(name)
    order = _ORDER.fullmatch(said)
    return order[1] if order else said


def seller_name(name: str) -> str:
    """Продавец для показа, без номера заказа или списания."""
    said = " ".join(name.split())
    return said if seller(said) == said.casefold() else said.partition("*")[0].strip()


def _fold(said: str) -> str:
    """Без надстрочных знаков: «платёж» и «платеж», «thẻ» и «the» пишут по-разному."""
    plain = unicodedata.normalize("NFKD", said).casefold().replace("đ", "d")
    return "".join(sign for sign in plain if not unicodedata.combining(sign))


# Вьетнамские слова поодиночке бывают именами, поэтому общими считаются только целые выражения.
_PHRASES = re.compile(r"\b(?:" + _fold(
    "thanh toán|chuyển khoản|chuyển tiền|giao dịch|tài khoản|mua hàng|mua sắm|rút tiền|nạp tiền|hoàn tiền|ngân hàng"
    "|ghi nợ|tín dụng|hóa đơn|hàng hóa|dịch vụ|khách hàng|american express|diners club"
    "|фізична особа|фізичної особи|физическое лицо|физического лица|заробітна плата|заработная плата") + r")\b")
# Рядом с номером такое слово значит, что поле описывает карту или счёт, что бы ни стояло между ними.
_ACCOUNT = frozenset(_fold("""
карта карты карте карту картой карт картка картки картці картку карткою карток card cards
счет счета счету счетом счете рахунок рахунку рахунка рахунком account acct acc iban stk
""").split())
_GENERIC = _ACCOUNT | frozenset(_fold("""
visa mastercard maestro amex unionpay jcb napas номер номера number num no
перевод перевода переводу переводом переводе переводы переказ переказу переказом перекази transfer transfers
перечисление зачисление списание зарахування списання оплата оплаты оплату оплате оплатой оплати оплатою
платеж платежа платежу платежом платежи платіж платежі payment payments pay paid
покупка покупки покупку покупке покупкой покупок купівля купівлі купівлю purchase purchases
пополнение пополнения поповнення topup снятие зняття наличных готівки cash withdrawal atm банкомат
возврат возврата повернення refund операция операции операцию операций операція операції операцію transaction transactions
средства средств средствами кошти коштів деньги денег гроші грошей funds money зарплата зарплаты зарплату зарплати salary payroll
клиент клиента клиенту клієнт клієнта клієнту customer client фоп ооо тов ltd llc
debit credit дебетовая дебетовой кредитная кредитной дебетова кредитна дебет кредит
qr pos code код терминал термінал terminal online онлайн интернет інтернет internet
банк банка банку bank банковская банковский банковской банківська банківський банківської
товар товара товары товаров товарів товари услуга услуги услуг послуга послуги послуг goods services
получатель получателя отримувач отримувача recipient unknown thẻ số qua cho từ đến bằng
на с со з із зі из в во у за от від до для по к и й та і to from for of by via with and the your my
""").split())
_CARD_KINDS = frozenset(_fold(
    "мир mir diners discover gold platinum classic standard black white world infinite virtual digital золотая золота виртуальная віртуальна").split())


def _names_account(name: str | None) -> bool:
    said = unicodedata.normalize("NFC", recipient(name))
    return (not _ACCOUNT.isdisjoint(_WORD.findall(_fold(said))) or "tai khoan" in _fold(said)
            or "thẻ" in _WORD.findall(said))  # без знаков это английское «the»


def _kind_of_card(word: str) -> bool:
    return word in _CARD_KINDS or word.endswith(("bank", "банк"))


def identifies(name: str | None) -> bool:
    """Есть ли в поле получателя имя. «Іван 4441****1234» и «PAYPAL *SHOP 12» называют, «Debit card *1234» и «Перевод» нет."""
    said = _fold(recipient(name))
    rest = _IBAN.sub(" ", said)
    hidden, words = rest != said, list[str]()
    for token in _SPLIT.split(rest):
        if _HIDDEN.search(token):
            hidden = True
        elif not (_WORD.search(token) and sum(sign.isdigit() for sign in token) >= _LONG_CODE):
            words += _WORD.findall(token)
    if (hidden or _NUMBER.search(said)) and _names_account(name):
        return False
    left = [word for word in _PHRASES.sub(" ", " ".join(words)).split()
            if word not in _GENERIC and not re.fullmatch("[xх]{2,}", word)]
    if said in ("n/a", "none", "null", "н/д"):
        return False
    if hidden:
        left = [word for word in left if not _kind_of_card(word)]
    if hidden or any(sign.isdigit() or sign in _MASK for sign in said):
        return any(len(word) > 2 for word in left)
    return bool(left)
