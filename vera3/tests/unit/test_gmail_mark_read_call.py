"""The admission rule and the call made after a saved decision."""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import yaml
from dashboard.console.studio_team import state as st
from gmail_mark_read_kit import SECRET, WORK, Gmail, letter, seed_letter, wire
from test_inbox_recovery import lease
from vera_shared.db.engine import get_session
from vera_shared.db.models import EventRow
from vera_shared.inbox import event_repo as repo
from vera_shared.inbox.runtime_rapid import mark_read as caller
from vera_shared.inbox.runtime_rapid import rapid
from vera_shared.inbox.runtime_rapid.mark_read_ci import admitted
from vera_shared.inbox.runtime_rapid.mark_read_gate import may_mark_read
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def secrets(monkeypatch):
    monkeypatch.setenv("TOKEN_SECRET", "t" * 40)
    monkeypatch.setenv("INTERNAL_SECRET", SECRET)
    # SQLite has no trigger of migration 091, so the decision stays in KV here.
    monkeypatch.setenv("INBOX_STORE", "kv")


async def test_quiet_newsletter_is_admitted():
    assert may_mark_read(*letter())
    assert may_mark_read(*letter(receipt__decision="memory", receipt__reaction="ask",
                                 receipt__dispatcher_reaction="no_action"))


async def test_owner_reply_dismissal_is_not_a_general_mark_read_admission():
    row, receipt = letter(receipt__dispatcher_reaction="reply_needed")
    marker = {"by": "owner", "previous_dispatcher_reaction": "reply_needed", "previous_reason": "fixture"}
    resolved = {**receipt, "decision": "memory", "reaction": "memory", "dispatcher_reaction": "no_action",
                "owner_resolved": True, "reply_dismissal": marker}
    assert not await admitted(row, receipt, exact=False)
    assert not await admitted(row, resolved, exact=False)
    assert resolved["reply_dismissal"] == marker
    assert receipt["dispatcher_reaction"] == "reply_needed"
    # A genuine, separate ordinary quiet-news decision is still admitted.
    assert await admitted(*letter(), exact=False)


@pytest.mark.parametrize("changes", [
    # Footers of every mailing speak of passwords, prices and requests: the body is the model's job.
    {"content": "Please do not reply. Forgot your password? Prices from $19, terms until 12.01"},
    {"meta__subject": "New vacancy for you", "triage__topics": ["найм"]},
    {"triage__signals": [{"type": "offer"}]},
    {"triage__signals": [{"type": "event", "date": "2027-01-01"}]},
    {"receipt__importance": None},
    # A letter written to the owner is sorted too, not only mailings.
    {"meta__bulk": None},
    {"meta__bulk": []},
    # Trivial for the triage: the topic of a report or a job advert does not keep it.
    {"importance": 29, "triage__topics": ["финансы"]},
    {"importance": 10, "triage__topics": ["документы"]},
    # Saved to a project by a routing rule, without a doubt about the letter.
    {"receipt__project_rule": "veranda_mail"},
])
async def test_what_a_mailing_may_carry(changes):
    assert may_mark_read(*letter(**changes))


MONEY = {"importance": 35, "triage__topics": ["финансы"], "meta__bulk": None}


@pytest.mark.parametrize("subject", [
    "Your receipt from Example Ads",
    "Payment successful: transfer to a friend",
    "Вы получили кэшбэк за покупки",
    "Квитанция за рекламу",
    "Перевод выполнен",
    "Оплата прошла успешно",
    "Cashback credited",
    "Payment completed $10",
    "Чек об оплате",
])
async def test_receipt_of_a_successful_operation_is_admitted(subject):
    assert may_mark_read(*letter(**MONEY, meta__subject=subject))
    assert may_mark_read(*letter(importance=10, meta__subject=subject, meta__bulk=None))


CONFIRMED_RECEIPTS = (
    "Interbank transfer receipt",
    "Winthin BIDV transfer receipt",
    "Your Meta ads receipt (Account ID: placeholder)",
    "Your OpenCode receipt #123",
    "[Bybit]Your Auto Cashback Have Been Successfully Redeemed!",
    "[Bybit]Внутренний перевод отправлен",
)


@pytest.mark.parametrize("subject", CONFIRMED_RECEIPTS)
async def test_confirmed_receipt_templates_pass_the_full_gate(subject):
    assert may_mark_read(*letter(**MONEY, meta__subject=subject))


@pytest.mark.parametrize("subject", [
    "Interbank transfer receipt requested",
    "Winthin BIDV transfer receipt - pending review",
    "Your Meta ads receipt (Account ID: placeholder) - fraud warning",
    "Your OpenCode receipt #123: reset password",
    "[Bybit]Your Auto Cashback Have Been Successfully Redeemed! claim required",
    "[Bybit]Внутренний перевод отправлен, ожидает проверки",
    "Your unrelated service receipt",
    "Your OpenCode receipt #123 login code",
    "Your Meta ads receipt (Account ID: tax document)",
])
async def test_confirmed_receipt_near_misses_stay_unread(subject):
    for importance in (10, 35):
        assert not may_mark_read(*letter(**{**MONEY, "importance": importance}, meta__subject=subject))


@pytest.mark.parametrize("changes", [
    {"importance": 80},
    {"importance": 50},
    {"triage__needs_action": True},
    {"triage__signals": [{"type": "anomaly"}]},
    {"triage__signals": [{"type": "question"}]},
    {"triage__topics": ["финансы", "документы"], "importance": 10},
    {"meta__attachment_names": ["receipt.pdf"]},
    {"account": WORK},
    {"receipt__task_id": "card"},
    {"meta__direction": "sent"},
])
async def test_confirmed_receipt_still_needs_every_other_gate(changes):
    for subject in CONFIRMED_RECEIPTS:
        assert not may_mark_read(*letter(**{**MONEY, "meta__subject": subject, **changes}))


@pytest.mark.parametrize("changes", [
    {"meta__subject": "Payment failed"},
    {"meta__subject": "Receipt: payment declined"},
    {"meta__subject": "Платёж отклонён, чек не выдан"},
    {"meta__subject": "Не удалось выполнить перевод"},
    {"meta__subject": "Invoice 12 is due, receipt attached"},
    {"meta__subject": "Receipt for your subscription renewal"},
    {"meta__subject": "Receipt: new device signed in"},
    {"meta__subject": "Receipt: tax document"},
    {"meta__subject": "Your invoice 123 is ready"},
    {"meta__subject": "Special price $19"},
    {"importance": 50},
    {"triage__needs_action": True},
    {"triage__signals": [{"type": "task"}]},
    {"triage__topics": ["финансы", "документы"]},
    {"triage__topics": ["должники"]},
    {"meta__attachment_names": ["receipt.pdf"]},
    {"account": WORK},
])
async def test_money_letter_that_is_not_a_receipt_stays_unread(changes):
    subject = {"meta__subject": "Your receipt from Example Ads"}
    assert not may_mark_read(*letter(**{**MONEY, **subject, **changes}))


@pytest.mark.parametrize("subject", [
    "Payment receipt requested",
    "Please send payment receipt",
    "Cashback claim required",
    "Подозрительный перевод выполнен",
    "Payment received: pending review",
    "Unauthorized payment successful",
    "Payment not received",
    "Receipt required before 5 January",
    "Оплата прошла: до 5.01 подтвердите",
    "Кэшбэк начислен, требуется действие",
    "Перевод выполнен, ожидает проверки",
    "Receipt: API whitelist changed",
    "Payment confirmation required",
    "Payment complete but on hold",
    "Receipt until January",
    "Пять точек",
    "Cashback offer",
    "Receipt tariff renewal",
    "Payment received до 5.01",
    "Receipt missing",
    "Your receipt: confirm transfer",
    "Чек: оплатите",
    "Payment scheduled tomorrow",
])
async def test_ambiguous_or_actionable_money_subject_stays_unread(subject):
    assert not may_mark_read(*letter(**MONEY, meta__subject=subject))
    assert not may_mark_read(*letter(**{**MONEY, "importance": 10}, meta__subject=subject))


async def test_receipt_does_not_override_other_sensitive_topics_at_low_importance():
    assert not may_mark_read(*letter(importance=10, triage__topics=["финансы", "документы"],
                                     meta__subject="Your receipt from Example Ads"))


BANK_BODY = ("Reference Number: TEST12345\nDebit account: 0000000000\n"
             "Transaction amount: 100 VND\nCredit amount: 100 VND")
BANK = {**MONEY, "importance": 90, "content": BANK_BODY,
        "meta__subject": "Interbank transfer receipt", "meta__from": "Bank <notice@bidv.com.vn>",
        "meta__sender_verified": "bidv.com.vn", "receipt__dispatcher_reaction": "no_action",
        "receipt__decision": "memory", "receipt__reaction": "memory",
        "triage__signals": [{"type": "event", "summary": "Перевод выполнен", "date": None}]}


@pytest.mark.parametrize("subject", ["Interbank transfer receipt", "Winthin BIDV transfer receipt"])
@pytest.mark.parametrize("topics", [["финансы"], ["финансы", "зарплата"]])
async def test_high_importance_verified_completed_bank_receipt(subject, topics, monkeypatch):
    from gmail_mark_read_kit import MAILBOX
    monkeypatch.setenv("OFFICE_MAIL_ACCOUNTS", MAILBOX)
    row, saved = letter(**{**BANK, "meta__subject": subject, "triage__topics": topics})
    assert may_mark_read(row, saved) and row["importance"] == 90


@pytest.mark.parametrize("change", [
    {"meta__sender_verified": None},
    {"meta__sender_verified": "attacker.example"},
    {"meta__from": "Bank <notice@attacker.example>"},
    {"meta__from": "Bank <notice@bidv.com.vn>, Other <other@attacker.example>"},
    {"meta__subject": "Your Meta ads receipt"},
    {"meta__subject": "Interbank transfer receipt requested"},
    {"meta__subject": "Interbank transfer receipt: login code"},
    {"receipt__urgent": True},
    {"receipt__security": {"system": "bank"}},
    {"receipt__agent_instruction": True},
    {"receipt__dispatcher_reaction": None},
    {"receipt__dispatcher_reaction": "to_finance"},
    {"receipt__task_id": "card"},
    {"receipt__review": True},
    {"triage__needs_action": True},
    {"triage__signals": [{"type": "anomaly"}]},
    {"triage__signals": [{"type": "question"}]},
    {"triage__signals": [{"type": "event", "date": "2099-01-01"}]},
    {"triage__signals": [{"type": "event", "date": "2026-12-01invalid"}]},
    {"triage__topics": ["финансы", "документы"]},
    {"triage__topics": ["зарплата"]},
    {"content": BANK_BODY + "\nSalary payment"},
    {"content": BANK_BODY + "\nOTP 123456"},
    {"content": BANK_BODY + "\nPayment failed"},
    {"content": BANK_BODY + "\nkhông thành công"},
    {"content": BANK_BODY.replace("Credit amount: 100", "Credit amount: 80")},
    {"content": BANK_BODY.replace("Reference Number: TEST12345", "")},
    {"content": "Payment completed"},
    {"meta__attachment_names": ["receipt.pdf"]},
    {"meta__direction": "sent"},
    {"account": WORK},
    {"nature": "my_intent"},
    {"importance": 101},
])
async def test_high_bank_receipt_never_overrides_other_protection(change, monkeypatch):
    from gmail_mark_read_kit import MAILBOX
    monkeypatch.setenv("OFFICE_MAIL_ACCOUNTS", MAILBOX)
    assert not may_mark_read(*letter(**{**BANK, **change}))


async def test_high_bank_receipt_requires_explicitly_trusted_personal_mailbox(monkeypatch):
    monkeypatch.setenv("OFFICE_MAIL_ACCOUNTS", "another@example.test")
    assert not may_mark_read(*letter(**BANK))


CI = {"meta__bulk": None, "meta__from": "Dev <notifications@github.com>",
      "meta__subject": "[zapleoceo/muai] PR run failed: CI - branch (abcdef1)", "importance": 70,
      "triage__needs_action": True, "triage__signals": [{"type": "anomaly"}],
      "receipt__decision": "memory", "receipt__reaction": "ci", "receipt__importance": None}


async def test_failed_run_decided_without_a_card_is_admitted():
    assert may_mark_read(*letter(**CI))
    startup = "[zapleoceo/muai] Run failed at startup: CI - main (abcdef1)"
    assert may_mark_read(*letter(**{**CI, "meta__subject": startup}))
    # A link is not the owner's work, whatever words its address has.
    assert may_mark_read(*letter(**{**CI, "content": "https://example.test/itstep/runs/1"}))


@pytest.mark.parametrize("changes", [
    {"receipt__decision": "action"},
    {"receipt__decision": "pending"},
    {"receipt__task_id": "card"},
    {"receipt__fallback": "TimeoutError"},
    {"meta__from": "GitHub <noreply@github.com>"},
    {"meta__subject": "[GitHub] A fine-grained personal access token has been added"},
    {"meta__subject": "[zapleoceo/muai] Run failed: deploy is broken, can you look? (Issue #12)",
     "triage__signals": [{"type": "question"}]},
    {"meta__direction": "sent"},
    {"project": "itstep"},
])
async def test_doubt_keeps_a_failed_run_unread(changes):
    assert not may_mark_read(*letter(**{**CI, **changes}))


@pytest.mark.parametrize("changes", [
    {"meta__attachment_names": ["a.pdf"]},
    {"meta__direction": "sent"},
    {"source": "telegram"},
    {"account": WORK},
    {"meta__subject": "New sign-in to your account"},
    {"meta__subject": "Your invoice 123 is ready"},
    {"meta__subject": "Special price $19"},
    {"meta__subject": "Ваш код - 557963"},
    {"meta__subject": "Новый вход в Instagram"},
    {"meta__subject": "Unrecognized device signed in to your account"},
    {"meta__subject": "Договор продлён"},
    {"importance": 30, "triage__topics": ["документы"]},
    {"importance": 40, "triage__topics": ["финансы"]},
    {"importance": 10, "meta__subject": "Your invoice 123 is ready"},
    {"importance": 35, "meta__subject": "Payment due tomorrow"},
    {"receipt__project_rule": "veranda_sepay"},
    {"triage__needs_action": True},
    {"triage__needs_action": None},
    {"triage__signals": [{"type": "task"}]},
    {"triage__signals": [{"type": "decision"}]},
    {"triage__signals": [{}]},
    {"triage__signals": [{"type": "anomaly"}]},
    {"triage__signals": [{"type": "question"}]},
    {"triage__signals": [{"type": "security_alert"}]},
    {"triage__signals": None},
    {"triage__topics": None},
    {"triage": None},
    {"meta": None},
    {"content": ""},
    {"status": "pending"},
    {"importance": None},
    {"importance": -1},
    {"importance": True},
    {"importance": "10"},
    {"importance": 50},
    {"receipt__decision": "pending"},
    {"receipt__decision": "action"},
    {"receipt__task_id": "card"},
    {"receipt__question": "?"},
    {"receipt__review": True},
    {"receipt__fallback": "TimeoutError"},
    {"receipt__reaction": "verify_after_triage"},
    {"receipt__reaction": "finance"},
    {"receipt__dispatcher_reaction": "needs_owner"},
    {"receipt__dispatcher_reaction": "reply_needed"},
    {"receipt__security": {"system": "x"}},
])
async def test_doubt_keeps_the_letter_unread(changes):
    assert not may_mark_read(*letter(**changes))


async def test_missing_receipt():
    assert not may_mark_read(letter()[0], None)


async def decide_and_wait():
    agent = AsyncMock(return_value={"route": "noise", "importance": 10})
    await rapid.process_event(await lease(1), agent=agent)
    for task in list(caller._running):
        await task


def spy(monkeypatch, transport):
    calls = []

    def client():
        calls.append(1)
        return httpx.AsyncClient(transport=transport)

    monkeypatch.setattr(caller, "_client", client)
    return calls


@pytest.mark.parametrize("mode,writes", [("off", 0), ("dry_run", 0), ("on", 1)])
async def test_call_follows_the_saved_decision(sqlite_db, monkeypatch, mode, writes):
    google = Gmail()
    calls = spy(monkeypatch, await wire(monkeypatch, google, mode))
    await seed_letter(sqlite_db)
    await decide_and_wait()
    assert (await st.find(repo.RECEIPT, "1"))["decision"] == "noise"
    assert len(calls) == (mode != "off") and len(google.writes) == writes
    assert bool(google.requests) == (mode != "off")


async def test_old_and_repeated_inputs_are_not_marked(monkeypatch):
    monkeypatch.setenv("GMAIL_MARK_READ", "on")
    now = utc_naive_now()
    row = {"id": 1, "source": "gmail", "at": now, "received_at": now}
    assert caller.after_decision({}, {**row, "at": now - timedelta(days=1)}) is None
    for key in ("tail", "manual_retry", "clarification", "revisit"):
        assert caller.after_decision({key: True}, row) is None


async def test_failed_call_keeps_the_decision(sqlite_db, monkeypatch):
    monkeypatch.setenv("GMAIL_MARK_READ", "on")

    def broken(request):
        raise httpx.ConnectError("synthetic")

    spy(monkeypatch, httpx.MockTransport(broken))
    await seed_letter(sqlite_db)
    await decide_and_wait()
    assert (await st.find(repo.RECEIPT, "1"))["decision"] == "noise"


@pytest.mark.parametrize("final,writes", [("done", 1), ("processing", 0), ("error", 0)])
async def test_letter_decided_before_triage_waits_for_it(sqlite_db, monkeypatch, final, writes):
    google = Gmail()
    spy(monkeypatch, await wire(monkeypatch, google, "on"))
    monkeypatch.setattr(caller, "TRIAGE_WAITS", (0, 0, 0))
    await seed_letter(sqlite_db, status="pending")
    reads = []
    events = repo.events

    async def triage_ends_between_reads(**kwargs):
        rows = await events(**kwargs)
        if kwargs.get("detail") and caller._running:
            reads.append(rows[0]["status"])
            async with get_session() as db:
                (await db.get(EventRow, 1)).triage_status = final
        return rows

    monkeypatch.setattr(repo, "events", triage_ends_between_reads)
    await decide_and_wait()
    assert reads[:2] == ["pending", final] and len(google.writes) == writes


async def test_every_service_of_the_path_gets_the_switch():
    compose = yaml.safe_load((Path(__file__).parents[2] / "infra/docker-compose.yml").read_text(encoding="utf-8"))
    for service in ("ingestor-gmail", "dashboard", "dispatcher"):
        environment = compose["services"][service]["environment"]
        assert environment["GMAIL_MARK_READ"] == "${GMAIL_MARK_READ:-off}"
        assert "INTERNAL_SECRET" in environment
