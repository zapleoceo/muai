"""Финансист: секрет в контрагенте и названии платежа до модели не доходит, обычные данные целы. Всё придумано."""
from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

import pytest
from dashboard.console.department import role_worker
from dashboard.console.financier import agent, deps_ledger, engine_role, event_review
from dashboard.console.financier.minimal import plan_fields, tx_fields
from vera_shared.llm.redact_boundary import masked_json
from vera_shared.redact_view import MASK, redact_view

C = "CANARY"
DIRTY = f'Кафе "Ромашка"\n{"gh" + "p_" + C * 4}'
TX = {"id": 4930118822771, "amount": Decimal("-1250000.50"), "currency": "VND", "day": date(2026, 12, 20),
      "account_id": 17}
PLAN = {"id": 5, "obligation_id": 9, "direction": "out", "due_on": date(2026, 12, 31), "due_latest": None,
        "amount": Decimal("999.90"), "amount_is_estimate": False, "currency": "USD", "status": "planned"}
NAMES = ["Иванова Мария", 'ООО "Ромашка"', "CARD *1234 GRAB", "Счёт 0071001234567", "+84 901 234 567",
         "Инвойс INV-2026/118", "Токен-маркет", "Аренда, декабрь (1/2)"]


def _user(messages: list[dict]) -> dict:
    return json.loads(messages[-1]["content"].partition("{")[1] + messages[-1]["content"].partition("{")[2])


def _data(name: str, title: str) -> dict:
    return {"tx": tx_fields({**TX, "counterparty_raw": name}), "plan": plan_fields({**PLAN, "title": title})}


def test_secret_in_a_name_is_hidden_and_the_rest_stays():
    data = json.loads(json.dumps(_data(DIRTY, DIRTY), default=str))
    for messages in (agent.build_messages(data), agent.exchange("{}", "tx.get", data)):
        assert C not in json.dumps(messages, ensure_ascii=False)
        sent = _user(messages)
        sent = sent.get("result", sent)
        assert sent["tx"]["counterparty"] == sent["plan"]["title"] == redact_view(DIRTY)
        assert sent["tx"]["id"] == TX["id"] and sent["tx"]["amount"] == "-1250000.50"


@pytest.mark.parametrize("name", NAMES)
def test_ordinary_names_sums_and_numbers_are_the_same(name):
    data = json.loads(json.dumps(_data(name, name), default=str))
    assert _user(agent.exchange("{}", "tx.get", data)) == {"tool": "tx.get", "result": data}
    assert _user(agent.build_messages(data)) == data


@pytest.mark.asyncio
async def test_broker_gets_messages_through_the_boundary(sqlite_db):
    """Запрос роли движка: событие и ответы инструментов закрыты до движка, он их не меняет."""
    data = json.loads(json.dumps(_data(DIRTY, DIRTY), default=str))
    turns = [*agent.build_messages(data), *agent.exchange("{}", "tx.get", data)]
    request = engine_role._request({"data": {"payload": {"backlog": False}}}, turns, {})
    post = await role_worker.payload(engine_role.ROLE, {"priority": "batch"}, request, "t")
    assert C not in json.dumps(post, ensure_ascii=False)
    assert post["messages"][1:] == turns[1:], "готовый JSON второй раз не маскируется"


@pytest.mark.asyncio
async def test_event_review_masks_the_counterparty(monkeypatch):
    async def transactions(_refs, **_):
        return [{**TX, "counterparty_raw": DIRTY}]

    async def no_answer(_event_id):
        return {}

    monkeypatch.setattr(deps_ledger, "transactions", transactions)
    monkeypatch.setattr(event_review, "read_answer", no_answer)
    policy = type("P", (), {"allowed": True, "prompt": "правила"})()
    row = {"tx_id": TX["id"], "event_id": 1, "project": "personal", "source": "gmail", "money": []}
    messages = await event_review.question(row, policy, type("X", (), {"refs": set()})())
    tx = json.loads(messages[1]["content"])["transaction"]
    assert tx["counterparty"] == redact_view(DIRTY) and tx["amount"] == "-1250000.50"


@pytest.mark.parametrize("key", ["пароль", "токен", "wifi password", "секрет", "password", "DB_PASSWORD"])
@pytest.mark.parametrize("value", [C + "-1", 12345678])
def test_value_under_a_secret_key_is_hidden_as_before(key, value):
    """Прежний проход по готовому JSON видел ключ рядом со значением."""
    old = redact_view(json.dumps({key: value}, ensure_ascii=False, separators=(",", ":")))
    assert C not in old and "12345678" not in old
    assert json.loads(masked_json({"a": [{key: value, "имя": "Мария"}]})) == {"a": [{key: MASK, "имя": "Мария"}]}


@pytest.mark.parametrize("data", [
    {"max_tokens": 4096, "token_count": 12, "tokens": "много"}, {"пароль": None, "секрет": True},
    {"пароль": "нет"}, {"token limit": 4096, "title": "Аренда", "amount": 12345678},
])
def test_other_keys_are_left_as_before(data):
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    assert masked_json(data) == redact_view(text) == text


def test_a_secret_used_as_a_key_is_hidden_as_before():
    assert C not in masked_json({"gh" + "p_" + C * 4: 1})


def test_statement_source_routes_to_record_before_owner_confirmation():
    event = json.loads(json.dumps({"task": "explain_transaction", "transaction": tx_fields(TX)}, default=str))
    messages = agent.build_messages(event)
    instruction = messages[0]["content"]
    assert "самостоятельный источник её назначения" in instruction
    assert "отсутствие чека или платежа плана само по себе не требует подтверждения" in instruction
    assert "При неоднозначности или противоречии проверь доступные источники" in instruction
    assert agent.ASK_ONLY in instruction
    assert "текст банка" in instruction
    assert "только если его нельзя вывести из данных и доступных источников" in instruction
    assert set(_user(messages)) == {"task", "transaction"}, "no extra JSON evidence payload"
