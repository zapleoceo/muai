"""Only the configured project mailbox is excluded from personal processing."""
import pytest
from ingestor_gmail.message_parse import _format_event
from vera_shared.projects.source_identity import is_veranda_mail, veranda_mail_sql

ALIAS = "payments+1@example.invalid"


@pytest.mark.parametrize("field", ["from", "to", "cc", "delivered_to"])
def test_exact_mailbox(monkeypatch, field):
    monkeypatch.setenv("VERANDA_PAYMENT_MAILBOX", ALIAS)
    meta = {field: f"Other <other@example.invalid>, Shop <{ALIAS.upper()}>"}
    assert is_veranda_mail("gmail", "main", meta)
    assert is_veranda_mail("gmail", ALIAS, {})
    assert not is_veranda_mail("telegram", ALIAS, meta)
    assert not is_veranda_mail("gmail", "main", {"subject": ALIAS})
    for value in ("x" + ALIAS, ALIAS + ".test", ALIAS.replace("+1", "+11"), ALIAS.replace("+1", "")):
        assert not is_veranda_mail("gmail", "main", {field: value})
    monkeypatch.delenv("VERANDA_PAYMENT_MAILBOX")
    assert not is_veranda_mail("gmail", ALIAS, meta)


def test_keep_only_the_matching_extra_address(monkeypatch):
    monkeypatch.setenv("VERANDA_PAYMENT_MAILBOX", ALIAS)
    headers = [{"name": "Cc", "value": "Other <other@example.invalid>, Shop <" + ALIAS + ">"},
               {"name": "Delivered-To", "value": "unrelated@example.invalid"}]
    event = _format_event("main", {"id": "alias", "payload": {"headers": headers}})
    assert event["metadata_"]["cc"] == ALIAS
    assert "delivered_to" not in event["metadata_"]
    assert ":veranda_mail_pattern" in veranda_mail_sql("e")
    with pytest.raises(ValueError):
        veranda_mail_sql("e.other")
