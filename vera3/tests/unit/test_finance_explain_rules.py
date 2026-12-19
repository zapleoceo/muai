"""F5, шаг 1: правила понимания транзакций — перевод между своими счетами и правила владельца."""
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from vera_shared.finance.explain_rules import (
    OwnerRule,
    Tx,
    explain,
    own_transfer,
    owner_rule,
)

T0 = datetime(2026, 12, 19, 10, 0, tzinfo=UTC)


def tx(n, account, amount, *, minutes=0, currency="USD", cp=None, desc=None):
    return Tx(n, account, T0 + timedelta(minutes=minutes), Decimal(amount), currency, cp, desc)


def test_own_transfer_matches_opposite_sign_within_window():
    out, inn = tx(1, 1, "-100"), tx(2, 2, "100", minutes=90)
    found = own_transfer(out, [out, inn])
    assert found and found.rule == "own_transfer" and found.linked_tx_id == 2 and found.explained_by == "rule"
    assert own_transfer(inn, [out, inn]).linked_tx_id == 1  # симметрично


def test_own_transfer_refuses_when_not_exact():
    out = tx(1, 1, "-100")
    assert own_transfer(out, [tx(2, 2, "100", minutes=121)]) is None  # вне окна
    assert own_transfer(out, [tx(2, 2, "99.99")]) is None  # другая сумма
    assert own_transfer(out, [tx(2, 2, "100", currency="UAH")]) is None  # другая валюта
    assert own_transfer(out, [tx(2, 1, "100")]) is None  # тот же счёт
    assert own_transfer(out, [tx(2, 2, "-100")]) is None  # тот же знак
    assert own_transfer(tx(3, 1, "0"), [tx(4, 2, "0")]) is None


def test_own_transfer_ambiguous_is_not_guessed():
    out = tx(1, 1, "-100")
    assert own_transfer(out, [tx(2, 2, "100"), tx(3, 3, "100", minutes=5)]) is None


def test_owner_rule_matches_by_counterparty_direction_currency():
    rules = [OwnerRule(1, "silpo", "Продукты"), OwnerRule(2, "silpo kyiv", "Продукты, Киев"),
             OwnerRule(3, "silpo", "Возврат", direction="in")]
    spend = tx(1, 1, "-5", currency="UAH", cp="SILPO KYIV 12")
    assert owner_rule(spend, rules).explanation == "Продукты, Киев"  # конкретнее побеждает
    refund = tx(2, 1, "5", currency="UAH", cp="Silpo")
    assert owner_rule(refund, rules).explanation == "Возврат" and owner_rule(refund, rules).rule == "owner_rule:3"
    assert owner_rule(tx(3, 1, "-5", cp="ATB"), rules) is None
    assert owner_rule(spend, [OwnerRule(4, "silpo", "x", currency="USD")]) is None
    assert owner_rule(spend, [OwnerRule(5, "  ", "пусто")]) is None  # пустой шаблон не совпадает со всем


def test_explain_order_and_silence():
    out, inn = tx(1, 1, "-100", cp="silpo"), tx(2, 2, "100")
    assert explain(out, [inn], [OwnerRule(1, "silpo", "Продукты")]).rule == "own_transfer"  # перевод раньше правил
    assert explain(tx(5, 1, "-1", cp="x"), [], []) is None  # неизвестное не угадываем
