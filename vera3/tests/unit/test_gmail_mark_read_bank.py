"""A finished bank transfer receipt is marked read whatever importance the triage gave it."""
from __future__ import annotations

import pytest
from gmail_letter import letter
from vera_shared.inbox.runtime_rapid.mark_read_gate import may_mark_read

STATUS = "Transaction status: Completed"
BODY = ("Debit account: 000111 Transaction amount: 250,000 VND Transaction fee: 0 VND "
        f"Credit amount: 250,000 VND Reference number: ABC12345\n{STATUS}")
SUCCESS_HEADING = "Thông báo giao dịch thành công! / Notice of successful transaction"
RECEIPT = {
    "project": "veranda", "importance": 85, "content": BODY, "meta__bulk": None,
    "meta__subject": "Interbank transfer receipt", "meta__sender_verified": "bidv.com.vn",
    "triage__topics": ["финансы", "бар"],
    "triage__signals": [{"type": "event", "summary": "transfer", "date": "2020-01-01"}],
}


def check(**changes):
    return may_mark_read(*letter(**{**RECEIPT, **changes}))


@pytest.mark.parametrize("importance", [10, 35, 50, 70, 80, 85, 100])
def test_finished_receipt_is_marked_at_any_importance(importance):
    assert check(importance=importance)


@pytest.mark.parametrize("topics", [["финансы"], ["финансы", "бар"], ["финансы", "veranda", "бар"], ["бар"]])
def test_harmless_extra_topic_does_not_matter(topics):
    assert check(triage__topics=topics)


def test_within_bidv_subject_and_fee_are_accepted():
    assert check(meta__subject="Winthin BIDV transfer receipt",
                 content=BODY.replace("Transaction fee: 0 VND", "Transaction fee: 1,000 VND"))


def test_explicit_completed_status_is_accepted():
    assert check(content=BODY.replace(STATUS, "Trạng thái giao dịch: Thành công"))


def test_bilingual_bidv_receipt_with_success_heading_and_no_status_is_marked():
    assert check(content=(f"{SUCCESS_HEADING}\n"
                          "Tài khoản trích nợ / Debit account: TEST-DEBIT\n"
                          "Số tiền giao dịch / Transaction amount: 250,000 VND\n"
                          "Phí giao dịch / Transaction fee: 0 VND\n"
                          "Số tiền ghi có / Credit amount: 250,000 VND\n"
                          "Mã giao dịch / Reference number: TEST12345"))


@pytest.mark.parametrize("topics", [
    ["финансы", "документы"], ["финансы", "безопасность"], ["финансы", "вход в аккаунт"],
    ["финансы", "коды"], ["финансы", "должники"], ["финансы", "виза"], ["финансы", "login"],
    ["финансы", "коды подтверждения"], ["финансы", "проверка кодов"], ["финансы", "зарплата"],
])
def test_held_topics_keep_the_receipt(topics):
    assert not check(triage__topics=topics)


@pytest.mark.parametrize("changes", [
    {"meta__subject": "Interbank transfer unsuccessful"},
    {"meta__subject": "Interbank transfer receipt: disputed"},
    {"meta__subject": "Interbank transfer receipt requested"},
    {"meta__subject": "Please confirm your Interbank transfer receipt"},
    {"meta__subject": "Your verification code"},
    {"meta__subject": "New login to your account"},
    {"meta__subject": "Interbank transfer receipt urgent"},
    {"meta__subject": "Interbank transfer receipt https://example.test/details"},
    {"triage__needs_action": True},
    {"triage__needs_action": None},
    {"meta__sender_verified": "example.test"},
    {"meta__sender_verified": None},
    {"meta__attachment_names": ["receipt.pdf"]},
    {"triage__signals": [{"type": "event", "date": "2999-01-01"}]},
    {"triage__signals": [{"type": "event", "date": None}]},
    {"triage__signals": []},
    {"triage__signals": [{"type": "task", "date": "2020-01-01"}]},
    {"triage__signals": [{"type": "event", "date": "2020-01-01"}, {"type": "question"}]},
    {"content": BODY.replace("Credit amount: 250,000", "Credit amount: 249,000")},
    {"content": BODY.replace(STATUS, "")},
    {"content": BODY.replace(STATUS, f"Quoted heading: {SUCCESS_HEADING}")},
    {"content": SUCCESS_HEADING + "\n" + BODY.replace(STATUS, "Transaction status:")},
    {"content": SUCCESS_HEADING + "\n" + BODY.replace(STATUS, "Transaction status")},
    {"content": f"{SUCCESS_HEADING}\n{BODY}\nTrạng thái giao dịch — Chưa rõ"},
    {"content": SUCCESS_HEADING + "\n" + BODY.replace(STATUS, "Transaction status: Failed")},
    {"content": SUCCESS_HEADING + "\n" + BODY.replace(STATUS, "Transaction status: Pending")},
    {"content": f"{SUCCESS_HEADING}\n{BODY}\nTrạng thái giao dịch: Không thành công"},
    {"content": BODY + "\nThis transaction is disputed"},
    {"content": BODY + "\nPlease confirm this transfer"},
    {"content": BODY + "\nTransfer failed"},
    {"content": BODY + "\nI dispute this transfer"},
    {"content": BODY + "\nPlease urgently confirm this transfer"},
    {"content": "Transfer done. Transaction amount: 250,000 VND"},
    {"content": "Debit account: 1 Transaction amount: 250,000 VND Credit amount: 250,000 VND 9,000 VND"},
    {"receipt__task_id": "card"},
    {"receipt__dispatcher_reaction": "needs_owner"},
    {"meta__direction": "sent"},
    {"importance": 10, "content": BODY.replace(STATUS, "Transaction status: Failed")},
    {"importance": 101},
    {"importance": None},
    {"importance": True},
])
def test_everything_else_stays_unread(changes):
    assert not check(**changes)
