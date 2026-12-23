"""Only anonymous event fixtures, no network calls."""
import pytest
from vera_shared.db.models import EventRow
from vera_shared.inbox.source_link import source_link
from vera_shared.ingest.gmail_ids import event_key

ACCOUNT = "owner+sales@example.invalid"
MID = "18ada64008e549f2"
MAIL_LINK = "https://mail.google.com/mail/?authuser=owner%2Bsales%40example.invalid#all/" + MID
PEER = -1000000000123


def mail(key):
    return EventRow(source="gmail", source_event_id=key, account=ACCOUNT,
                    triage_status="done", metadata_={"url": "https://fake.invalid",
                                                  "message_id": "<fake@example.invalid>"})


def telegram(**meta):
    return EventRow(source="telegram", source_event_id=f"tg:{PEER}:17", account="userbot",
                    triage_status="done", metadata_={"chat_id": PEER, "msg_id": 17,
                                                  "chat_kind": "group", "chat_type": "channel",
                                                  "chat_username": "fake", **meta})


def test_gmail_account_scope_and_legacy():
    assert source_link(mail(event_key(ACCOUNT, MID))) == MAIL_LINK
    assert source_link(mail(MID)) == MAIL_LINK
    assert source_link(mail(event_key("someone@example.invalid", MID))) is None
    event = mail(MID)
    event.account = "owner@example.invalid&bad=true"
    assert source_link(event) is None


@pytest.mark.parametrize("key", ["", "../bad", MID + "#bad", "g:wrong:" + MID, MID + "\n", "abc?"])
def test_mail_does_not_accept_urls_or_injected_ids(key):
    assert source_link(mail(key)) is None


@pytest.mark.parametrize("event", [mail(MID), telegram()])
def test_hidden_and_outgoing_events(event):
    event.triage_status = "hidden"
    assert source_link(event) is None
    event.triage_status = "done"
    event.metadata_["direction"] = "sent"
    assert source_link(event) is None


def test_marked_raw_and_secondary_userbot():
    expected = "https://t.me/c/123/17"
    assert source_link(telegram()) == expected
    raw = telegram(chat_id=123)
    raw.source_event_id = "tg:123:17"
    assert source_link(raw) == expected
    event = telegram(telegram_slot="fedcba0987654321", chat_kind="channel")
    assert source_link(event) is None
    event.account = "tg:fedcba0987654321"
    event.source_event_id = f"{event.account}:{PEER}:17"
    assert source_link(event) == expected


@pytest.mark.parametrize("meta", [
    {"msg_id": 18}, {"chat_id": PEER - 1}, {"chat_kind": "private"},
    {"chat_type": "user"}, {"msg_id": True}, {"msg_id": "17"},
    {"chat_id": 0}, {"telegram_slot": "fake"}, {"telegram_slot": 1},
    {"chat_title": 12}, {"chat_type": "chat"}, {"chat_type": "channel", "chat_id": -123},
])
def test_no_private_or_unverified_telegram_links(meta):
    assert source_link(telegram(**meta)) is None


def test_other_channel_has_no_external_link():
    event = telegram()
    event.source = "whatsapp"
    assert source_link(event) is None
