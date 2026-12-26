"""Слова и знаки, по которым разбор писем узнаёт деньги, их направление и статус. Только выражения, без чтения."""
from __future__ import annotations

import re

from vera_shared.money.amounts import CODES

SIGNALS = (
    ("refund", r"возврат средств|вернули деньги|возврат по|refund(?:ed)?|hoàn tiền"),
    ("transfer", r"между (?:своими )?счетами|на свой сч[её]т|between (?:my |own )?accounts|internal transfer"),
    ("receivable", r"мне долж(?:ен|на|ны)|должн(?:ик|ица)|owes me"),
    ("payable", r"я долж(?:ен|на)|мой долг|i owe"),
    ("bill", r"к оплате|оплатить до|сч[её]т на оплату|срок оплаты|payment due|due date|amount due|invoice due"),
    ("income", r"входящий перевод|received (?:a )?transfer|incoming transfer|credit amount|amount credited|зачисл|поступлен|получил[аи]? перевод|credited|payment received|tiền vào|ghi có|nhận tiền"),
    ("expense", r"списан|оплатил|оплачен|потратил|покупка|чек за|плат[её]ж|перев[её]л|перевод|"
                r"paid|receipt|charged|purchase|payment|debited|spent|transaction|thanh toán|ghi nợ|chuyển tiền|giao dịch|debit amount|outgoing transfer|tiền ra"),
    ("unknown", r"[+−-]\s*(?:[0-9]|" + CODES + r")"),
    ("bill", r"invoice|сч[её]т за|надо оплатить"),
    ("expense", r"удержан|холд|заблокирова|отклон[её]н|on hold|authorization|declined|tạm giữ|từ chối"),
)
PATTERNS = [(k, re.compile(p, re.I)) for k, p in SIGNALS]
SENSITIVE = re.compile(r"\b(?:otp|pin|cvv|cvc)\b|одноразов|код подтверждения|verification code|mã xác thực", re.I)
SKIP = re.compile(r"unsubscribe|отписаться|промокод|скидк[аи]|promo code", re.I)
TITLES = {"unknown": "Уточнить направление", "refund": "Возврат", "income": "Поступление", "expense": "Расход", "bill": "К оплате",
          "payable": "Я должен", "receivable": "Мне должны", "transfer": "Перевод"}


DECLINE = re.compile(r"отклон[её]н|не (?:прош[её]л|выполнен|оплачен)|declined|failed payment|payment failed|unsuccessful|từ chối", re.I)
HOLD = re.compile(r"холд|удержан|заблокирова|резерв сумм|в обработке|on hold|authorization|pending|tạm giữ", re.I)
MONTHLY = re.compile(r"ежемесячн|каждый месяц|monthly|per month|hàng tháng", re.I)
REFERENCE = re.compile(r"(?:transaction|операци[яи]|транзакци[яи]|payment|плат[её]ж[а]?)\s*(?:id\b|№|#|номер|ref\b)\s*[:#-]?\s*([a-z0-9_-]{4,64})\b", re.I)
OUTSIDE = re.compile(r"(?<!\w)(?:veranda|веранда)(?!\w)", re.I)
FOREIGN = re.compile(r"чуж(?:ой|ого) сч[её]т|сч[её]т другого|third.party account|another person's account", re.I)
OTHER_PAYER = re.compile(r"оплатил[аи]? (?:другой|за меня)|paid by (?:someone else|another)", re.I)
REASONS = {"declined": "Операция отклонена", "hold": "Удержание, окончательное списание не подтверждено",
           "refund": "Возврат уменьшает расходы", "bill": "Счёт к оплате, подтверждения оплаты нет",
           "transfer": "Проверьте оба своих счёта", "unverified": "Упоминание суммы без подтверждения операции",
           "receipt": "Проверьте сумму, дату и участников операции",
           "offer": "Цена, предложение или условие. Деньги не двигались"}
#: О них владельцу решать нечего: отказ и предложение деньгами не были. Из истории они не удаляются.
SETTLED = ("declined", "offer")
OFFER = re.compile(
    r"\b(?:will|would|may|can) be (?:charged|debited)|\bif you (?:pay|order|book|switch|upgrade|choose|cancel)\b|"
    r"\b(?:starting|starts) (?:at|from)\b|\bsave up to\b|\bspecial (?:offer|price)\b|\bcould (?:get|receive|earn)\b|"
    r"буд[уе]т (?:списан|удержан)|если (?:вы )?(?:оплат|закаж|перейд|отмен)|предлага(?:ем|ю)|стоимость составит|с ценой|với giá", re.I)
OFFERED = re.compile(r"\s*(?:(?:will|would|may|can) be (?:charged|debited)|буд[уе]т (?:списан|удержан))", re.I)
CONFIRM = re.compile(r"списан|оплачен|оплатил|покупка|чек|зачисл|поступлен|paid|charged|receipt|payment received|debited|credited|ghi nợ|thanh toán", re.I)


ISSUED = "issuer:v1:"  # the key names who numbered the payment; older ledger rows have a key without it


BALANCE = re.compile(
    r"(?:balance|остаток|баланс|số dư|so du|лимит|limit|доступно|available funds)"
    r"(?:\s+(?:after transaction|после операции|khả dụng|hiện tại))?\s*[:=]?\s*$", re.I)
CREDIT = re.compile(r"\bcredit(?:ed)?\s+amount\b|\bamount credited\b|ghi có|tiền vào|входящий перевод|incoming transfer", re.I)
DEBIT = re.compile(r"\bdebit(?:ed)?\s+amount\b|\bamount debited\b|ghi nợ|tiền ra|исходящий перевод|outgoing transfer", re.I)
SIGNED = re.compile(r"(?<![\w./:+-])([+−-])[ \t]*$")
GENERIC = re.compile(r"\btransaction\b|giao dịch|\bpayment\b|перевод|плат[её]ж", re.I)
OUT = re.compile(r"списан|покупка|оплатил|оплачен|потратил|перев[её]л|charged|debited|purchase|paid|spent|thanh toán|chuyển tiền", re.I)


REPLY = re.compile(
    r"(?im)^(?:On [^\n]{1,500} wrote:|В [^\n]{1,500} написал[аи]?:)\s*$|^-{2,} ?Original Message ?-{2,}|"
    r"\bOn (?:mon|tue|wed|thu|fri|sat|sun)[a-z]*,? [^\n]{5,200}? wrote:|"  # a flattened HTML letter keeps one line
    r"\b\d{4} ?г?\.?,? [^\n]{0,120}?(?:пишет|написал[аи]?):")


CLOCK = re.compile(r"\b\d\d?:\d\d\b")
MAILBOX = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
RELAYED = re.compile(r"\s*(?:fwd?|re|пересл|отв)\s*:", re.I)
PAYING = re.compile(CONFIRM.pattern + r"|\bоплат|\bзаплат|\bотдал|\bпотрат|\bперев[её]л|\bспис|\bpay(?:ment|ing)?\b", re.I)
CONDITION = re.compile(r"\b(?:if|when|unless|should|если|когда|в случае)\b", re.I)
