"""F5, шаг 1: правила понимания транзакций — перевод между своими счетами и правила владельца."""
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from vera_shared.finance.explain_rules import (
    OwnerRule,
    Tx,
    explain,
    own_transfer,
    owner_rule,
    transfer_candidate,
)

T0 = datetime(2026, 12, 19, 10, 0, tzinfo=UTC)


def tx(n, account, amount, *, minutes=0, currency="USD", cp=None, desc=None):
    return Tx(n, account, T0 + timedelta(minutes=minutes), Decimal(amount), currency, cp, desc)


def test_matching_pair_is_only_a_candidate_not_an_explanation():
    out, inn = tx(1, 1, "-100"), tx(2, 2, "100", minutes=90)  # могут быть независимыми приходом и расходом
    assert own_transfer(out, [out, inn]) is None
    found = transfer_candidate(out, [out, inn])
    assert found and found.linked_tx_id == 2 and not hasattr(found, "confidence")
    assert explain(out, [inn], []) is None


def test_confirmed_pair_is_explained_symmetrically():
    out, inn = tx(1, 1, "-100"), tx(2, 2, "100", minutes=90)
    pair = [frozenset((1, 2))]
    found = own_transfer(out, [out, inn], pair)
    assert found and found.rule == "own_transfer" and found.linked_tx_id == 2 and found.explained_by == "rule"
    assert own_transfer(inn, [out, inn], pair).linked_tx_id == 1
    assert own_transfer(out, [out, inn], [frozenset((1, 3))]) is None  # подтверждена другая пара


def test_candidate_refuses_when_not_matching():
    out = tx(1, 1, "-100")
    assert transfer_candidate(out, [tx(2, 2, "100", minutes=121)]) is None  # вне окна
    assert transfer_candidate(out, [tx(2, 2, "99.99")]) is None  # другая сумма
    assert transfer_candidate(out, [tx(2, 2, "100", currency="UAH")]) is None  # другая валюта
    assert transfer_candidate(out, [tx(2, 1, "100")]) is None  # тот же счёт
    assert transfer_candidate(out, [tx(2, 2, "-100")]) is None  # тот же знак
    assert transfer_candidate(tx(3, 1, "0"), [tx(4, 2, "0")]) is None


def test_ambiguous_candidate_is_not_guessed():
    out = tx(1, 1, "-100")
    assert transfer_candidate(out, [tx(2, 2, "100"), tx(3, 3, "100", minutes=5)]) is None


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


def test_owner_rule_wins_over_transfer_candidate_and_confirmed_pair():
    out, inn = tx(1, 1, "-100", cp="silpo"), tx(2, 2, "100")
    rules = [OwnerRule(1, "silpo", "Продукты")]
    assert explain(out, [inn], rules).rule == "owner_rule:1"  # кандидат правило владельца не перекрывает
    assert explain(out, [inn], rules, [frozenset((1, 2))]).rule == "owner_rule:1"
    assert explain(tx(5, 1, "-1", cp="x"), [], []) is None  # неизвестное не угадываем
