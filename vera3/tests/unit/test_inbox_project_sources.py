from __future__ import annotations

import pytest
from vera_shared.inbox.runtime_rapid.project_sources import (
    is_veranda_sepay,
    known_inbox_project,
)

_LINK = "https://my.sepay.vn/transactions/details/123456"
_SENDER = {"sender_id": 5683180860, "sender_username": "Autopay_Telebot", "direction": "received"}
_RECEIPT = (
    "- Notification\n- Time: example\n- Reference: example\n- Account: example\n"
    "- Sample memo about a transfer\n" + _LINK
)


@pytest.mark.parametrize("sender_id", [5683180860, "5683180860"])
def test_sepay_recognizes_the_verified_sender_and_routine_receipt(sender_id: int | str) -> None:
    meta = {**_SENDER, "sender_id": sender_id, "chat_id": -1001234, "chat_kind": "group"}
    assert is_veranda_sepay({"source": "telegram", "meta": meta, "content": _RECEIPT})


@pytest.mark.parametrize(("source", "changes"), [
    ("whatsapp", {}),
    ("telegram", {"sender_id": 1}),
    ("telegram", {"sender_id": None}),
    ("telegram", {"sender_username": "another_bot"}),
    ("telegram", {"sender_username": None}),
    ("telegram", {"direction": "sent"}),
])
def test_sender_metadata_cannot_be_replaced_by_receipt_text(source: str, changes: dict) -> None:
    assert not is_veranda_sepay({"source": source, "meta": {**_SENDER, **changes}, "content": _RECEIPT})


@pytest.mark.parametrize("body", [
    "New login\n" + _LINK,
    "- Notification\n- Status: failed\n- Reference: example\n- Account: example\n" + _LINK,
    "- Giao dịch thất bại\n- Reference: example\n- Time: example\n- Account: example\n" + _LINK,
    "Payment received\nhttps://sepay.example/transactions/details/123456",
    "Payment received\n" + _LINK + "?redirect=elsewhere",
    "Payment received\n" + _LINK + "/extra",
    "Payment received\n> " + _LINK,
    "Payment received",
    "- Notification\n" + _LINK,
])
def test_unverified_or_abnormal_receipts_remain_in_normal_routing(body: str) -> None:
    assert not is_veranda_sepay({"source": "telegram", "meta": _SENDER, "content": body})


def test_sepay_accepts_a_known_success_phrase_with_its_transaction_link() -> None:
    row = {"source": "telegram", "meta": _SENDER, "content": "Payment received\n" + _LINK}
    assert is_veranda_sepay(row)


def test_other_verified_sepay_messages_still_receive_the_veranda_project() -> None:
    alert = {"source": "telegram", "meta": _SENDER, "content": "new login", "project": "other"}
    assert not is_veranda_sepay(alert)
    assert known_inbox_project(alert) == "veranda"
    assert known_inbox_project({**alert, "project": "IT STEP"}) == "itstep"
