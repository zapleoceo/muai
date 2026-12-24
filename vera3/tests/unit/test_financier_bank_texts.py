"""Банк сам назвал платёж: совпадает вся фраза или точный код, похожие слова не считаются. Данные выдуманы."""
import pytest
from dashboard.console.financier.bank_texts import cancelled_merchant, recognise


def _kind(party=None, description=None, amount="-5"):
    found = recognise({"amount": amount, "counterparty_raw": party, "description": description})
    return found and found.kind


@pytest.mark.parametrize("text,kind", [
    ("За просрочення по кредиту", "late_loan"), ("за  прострочення кредиту", "late_loan"),
    ("Штраф за прострочення обов'язкового платежу.", "late_loan"), ("Пеня за просрочку платежа по кредиту", "late_loan"),
    ("За прострочення по кредиту згідно з договором № А-1 від 01.02.2026", "late_loan"), ("Пеня по кредиту", "late_loan"),
    ("За порушення зобов’язання", "breach"), ("Штраф за нарушение обязательств", "breach"),
    ("Штраф за прострочення виконання зобов'язань", "breach"), ("Порушення грошових зобов'язань", "breach"),
    ("Відповідальність за порушення грошового зобов’язання", "breach"),
    ("Відповідальність за порушення грошового зобовʼязання", "breach"),
    ("Відповідальність за порушення грошового зобов`язання", "breach"),
    ("Штраф за порушення погашення заборгованості", "breach"),
    ("Списання відсотків Кредит До завтра на 14 днів", "interest"), ("Списання відсотків за сiчень", "interest"),
    ("Cпиcaння вiдcоткiв зa бepeзeнь", "interest"),  # похожие латинские буквы внутри слов
    ("За перевищення кредитного ліміту", "over_limit"), ("Плата за превышение кредитного лимита", "over_limit"),
    ("Списання MONO_percent", "interest"),
    ("Late payment fee", "late_fee"), ("Credit card late charge", "late_fee"),
    ("Відсотки за користування кредитним лімітом", "interest"), ("Проценты по кредиту", "interest"),
    ("Нараховані відсотки за кредитом за 01.2026", "interest"), ("Interest charged", "interest"),
])
def test_charges_of_the_bank(text, kind):
    assert _kind(description=text) == _kind(party=text) == _kind(text, text) == kind
    assert _kind("АТ «ЗРАЗОК БАНК»", text) == kind
    assert _kind(description=text, amount="5") is None  # возврат или доход: прежний путь


@pytest.mark.parametrize("party,text", [
    (None, "Погашення простроченої заборгованості за кредитом"), (None, "Штраф за паркування"),
    (None, "Книга «За просрочення по кредиту»"), (None, "Погашення кредиту"), (None, "Відсотки"),
    (None, "Відсотки за депозитом"), (None, "Просрочені продукти"), (None, "Interesting books"),
    (None, None), ("Зразок Іван", "За просрочення по кредиту"), ("На банку", "За просрочення по кредиту"),
])
def test_similar_words_stay_on_the_old_path(party, text):
    assert _kind(party, text) is None


@pytest.mark.parametrize("party,kind", [
    ("ГУК у Зразковій обл/Зразок/18050400", "tax_18050400"), ("ГУ ДПС у Зразковій обл/71040000", "tax_71040000"),
    ("гук зразок/11011700", "tax_11011700"), ("ГУК/18050400", "tax_18050400"),
    ("ГУК у Зразковій обл/22090100", None), ("ГУК у Зразковій обл", None), ("ГУК/18050400/Зразок", None),
    ("ГУК/118050400", None), ("ТОВ Зразок/18050400", None), ("Гукало Зразок/18050400", None),
])
def test_budget_codes_count_only_at_the_end_of_a_treasury_name(party, kind):
    assert _kind(party) == _kind(description=party) == kind
    assert _kind(party, amount="5") is None
    assert _kind("ТОВ Зразок", party) is None


@pytest.mark.parametrize("text,kind", [
    ("ГУК у Зразковій обл/Зразок/18050400", "tax_18050400"), ("ГУК у  Зразковій обл", "tax_18050400"),
    ("Штраф за несвоєчасну сплату", None), ("Пеня", None), ("Подарунок", None), ("АТ «ЗРАЗОК БАНК»", None),
    ("ГУК у Зразковій обл/Зразок/11011700", None),
])
def test_a_tax_needs_a_second_field_that_says_nothing_else(text, kind):
    assert _kind("ГУК у Зразковій обл/Зразок/18050400", text) == kind


MONTHS = ("січень", "лютий", "березень", "квітень", "травень", "червень", "липень", "серпень", "вересень",
          "жовтень", "листопад", "грудень")


def test_interest_of_every_month_is_one_kind():
    assert {_kind(description=f"Списання відсотків за {month}") for month in MONTHS} == {"interest"}
    assert {_kind(description=f"Списання відсотків за {month}", amount="5") for month in MONTHS} == {None}


@pytest.mark.parametrize("party,text", [
    (None, "За березень"), (None, "Переказ за березень"), (None, "Книга Списання відсотків за березень"),
    (None, "Списання відсотків за березень та подарунок"), (None, "Списання відсотків"),
    (None, "Кредит До завтра на 14 днів"), (None, "Штраф за порушення правил"),
    (None, "За перевищення швидкості"), (None, "За перевищення ліміту"), (None, "MONO_percent подарунок"),
    (None, "Відповідальність за порушення правил"), (None, "Погашення заборгованості"),
    ("Зразок Іван", "Списання відсотків за березень"),
])
def test_near_misses_of_the_bank_phrases(party, text):
    assert _kind(party, text) is None


@pytest.mark.parametrize("party,text,kind", [
    (None, "Часткове зняття банки «Зразок»", "jar"), (None, "Частичное снятие банки «Мой «второй» пример»", "jar"),
    (None, "Скасування. Кава Зразок", "cancelled"), ("Кава Зразок", "Скасування. Кава Зразок", "cancelled"),
    (None, "Часткове зняття готівки", None), (None, "Зняття банки", None), ("Зразок Іван", "Зняття банки «Зразок»", None),
    (None, "Скасування.", None), ("Зразок Іван", "Скасування. Кава Зразок", None), (None, "Кава. Скасування. Зразок", None),
])
def test_credits_the_bank_names(party, text, kind):
    assert _kind(party, text, amount="5") == kind
    assert _kind(party, text) is None and _kind(party, text, amount="0") is None


def test_the_merchant_of_a_cancellation():
    assert cancelled_merchant({"amount": 5, "description": "Скасування. Кава  Зразок"}) == "кава зразок"
    assert cancelled_merchant({"amount": -5, "description": "Скасування. Кава"}) is None
    assert cancelled_merchant({"amount": 5, "description": "Кава"}) is None


def test_a_tax_claims_neither_the_period_nor_the_payer():
    found = recognise({"amount": -5, "counterparty_raw": "ГУК/18050400"})
    assert found.explanation == "Единый налог" and "не указаны" in found.note
