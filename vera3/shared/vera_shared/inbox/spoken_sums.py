"""A sum without a currency: a number, in digits or words, next to a word about money.

People write "из кассы 20000" and name no currency, so `money.amounts` finds nothing there.
"""
from __future__ import annotations

import re
import unicodedata

# Numbers that are not money: phones, dates, time, tables, guests, orders, weights and pieces.
_OTHER_NUMBERS = re.compile(
    r"\+\d[\d ()-]{7,}\d|\b0\d{8,10}\b|\b(?:тел(?:ефон\w*)?|phone|sđt)\b\.?:?\s*[\d ()+-]{6,}|"
    r"\b\d{1,2}[./-]\d{1,2}[./-]\d{2,4}\b|\b\d{4}-\d\d-\d\d\b|\b\d{1,2}/\d{1,2}\b|\b\d{1,2}:\d\d\b|"
    r"\b(?:дата|от|смен\w*(?: за)?|отч[её]т\w*(?: за)?)\s+\d{1,2}\.(?:0[1-9]|1[0-2])\b(?![.,]?\d)|"
    r"\b\d{1,2}\s+(?:январ|феврал|март|апрел|ма[йя]\b|июн|июл|август|сентябр|октябр|ноябр|декабр)\w*|"
    r"\b(?:стол\w*|table|bàn|гост(?:ь|я|и|ей)|guests?|khách|заказ(?:а|у|ы|ов)?|order)\b\s*(?:№|#|no\.?|:|-)?\s*\d+|"
    r"(?:№|#)\s*\d+|"
    r"\b\d+(?:[.,]\d+)?\s*(?:%|(?:гост(?:ь|я|ей)|человек\w*|чел|стол(?:а|ов|ик\w*)?|guests?|people|tables?|khách|bàn|"
    r"час(?:а|ов)?|ч|мин\w*|hours?|min\w*|am|pm|giờ|кг|гр?|мл|л|литр\w*|шт\w*|упак\w*|пач\w*|ящик\w*|бутыл\w*|порци\w*|"
    r"kg|g|ml|l|pcs|pieces|bottles?|chai|thùng|hộp)\b)", re.I)
_MONEY_WORD = (
    r"\b(?:налич\w*|нал\b|из касс\w*|купи(?:л|ла|ли)\b|куплен\w*|покупк\w*|закуп\w*|расход\w*|потра[тч]\w*|трат\w*|"
    r"долг(?:а|и|у|ом|ов)?\b|задолж\w*|возврат\w*|компенс\w*|чек(?:а|и|у|ов|ом)?\b|итог\w*|сумм\w*|цен[аыу]\b|стои\w*|"
    r"cash|from the (?:till|register)|bought|purchas\w*|expens\w*|spent|debt|owe[sd]?\b|refund\w*|compensat\w*|"
    r"receipt|total|cost\w*|price|"
    r"tiền|từ két|mua|chi phí|chi tiêu|đã chi|nợ|hoàn (?:lại|tiền)|bồi thường|h(?:óa|oá) đơn|tổng|giá\b)")
_NUMBER = (
    r"(?:\d|\b(?:десять|пятнадцать|двадцать|тридцать|сорок|пятьдесят|шестьдесят|семьдесят|восемьдесят|девяносто|"
    r"сто|двести|триста|четыреста|(?:пять|шесть|семь|восемь|девять)сот|тысяч\w*|тыщ\w*|(?:пол)?миллион\w*|"
    r"twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand|million|"
    r"trăm|nghìn|ngàn|triệu|mươi|chục)\b)")
_NEAR = r"(?:(?!\.\s)[^;!?]){0,40}?"  # the same sentence, a list may go on over the line
_SPOKEN = re.compile(f"{_MONEY_WORD}{_NEAR}{_NUMBER}|{_NUMBER}{_NEAR}{_MONEY_WORD}", re.I)
_RECEIPT = re.compile(
    r"\b(?:(?:кассовый )?чек(?:а|и|у|ов|ом)?\b|квитанц\w*|накладн\w*|итог\w*|сумм\w*|касс\w*|"
    r"receipt|invoice|bill|total|amount|cashier|h(?:óa|oá) đơn|biên lai|tổng|thành tiền)", re.I)


def spoken_sum(body: str) -> bool:
    return bool(_SPOKEN.search(_OTHER_NUMBERS.sub(" ", unicodedata.normalize("NFC", body))))


def is_receipt(body: str) -> bool:
    return bool(_RECEIPT.search(unicodedata.normalize("NFC", body)))
