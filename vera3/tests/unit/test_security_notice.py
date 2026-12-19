"""D2: разбор письма безопасности и решение живого маршрута (без PostgreSQL)."""
import importlib

import pytest
from dashboard.console.inbox import rapid, security
from vera_shared.inbox import owner_actions as oa
from vera_shared.timeutil import utc_naive_now

importlib.import_module("vera_shared.db.models_office_registry")  # FK office_offers → office_executors

pytestmark = pytest.mark.asyncio


def mail(sender="Bybit <noreply@bybit.com>", subject="API settings changed", account="Main@Mail.com",
         source="gmail", content="Login from 203.0.113.7", auth="bybit.com"):
    now = utc_naive_now()
    return {"id": 7, "source": source, "account": account, "content": content, "project": None,
            "at": now, "received_at": now, "nature": None, "importance": 0, "triage": {}, "receipt": None,
            "meta": {"from": sender, "subject": subject, **({"auth_from": auth} if auth else {})}}


@pytest.mark.parametrize("row", [
    mail(sender="Bybit <noreply@bybit.com.evil.io>"), mail(sender="x@notbybit.com"),
    mail(subject="Weekly newsletter"), mail(source="telegram"), mail(account=None),
])
def test_untrusted_or_unrelated_mail_is_not_a_notice(row):
    assert security.notice(row) is None


def test_trusted_mail_is_parsed():
    found = security.notice(mail())
    assert found.authenticated
    assert (found.system, found.account, found.action) == ("bybit", "main@mail.com", "api_settings_changed")
    assert found.params == {"ip": "203.0.113.7"}
    assert security.notice(mail(sender="a@mail.bybit.com", subject="New device sign-in")).action == "login_new_device"


async def test_flag_off_authenticated_notice_stays_alert(sqlite_db, monkeypatch):
    async def no_existing(ids):
        return {}
    monkeypatch.setattr(rapid.repo, "existing", no_existing)
    await oa.record(system="bybit", account="main@mail.com", action="api_settings_changed",
                    params={"ip": "203.0.113.7"}, source="duet")
    for value in (None, "", "0", "off"):
        if value is None:
            monkeypatch.delenv("OWNER_ACTIONS_AUTO_EXPECTED", raising=False)
        else:
            monkeypatch.setenv("OWNER_ACTIONS_AUTO_EXPECTED", value)
        res = await rapid._reaction(mail(), 6.0)  # подтверждён и есть совпадающее действие
        assert (res["reaction"], res["owner_action_id"]) == ("security_alert", None)
        assert "выключено" in res["reason"]


async def test_live_decision_mismatch_and_match(sqlite_db, monkeypatch):
    monkeypatch.setenv("OWNER_ACTIONS_AUTO_EXPECTED", "1")
    async def no_existing(ids):
        return {}
    monkeypatch.setattr(rapid.repo, "existing", no_existing)
    row = mail()
    bad = await rapid._reaction(row, 6.0)
    assert (bad["route"], bad["reaction"], bad["owner_action_id"]) == ("memory", "security_alert", None)
    made = await oa.record(system="bybit", account="main@mail.com", action="api_settings_changed",
                           params={"ip": "203.0.113.7"}, source="duet")
    good = await rapid._reaction(row, 6.0)
    assert (good["reaction"], good["owner_action_id"]) == ("expected", made.id)
    # Другие параметры — это другое действие.
    other = await rapid._reaction(mail(content="Login from 198.51.100.9"), 6.0)
    assert other["reaction"] == "security_alert"
    # То же письмо без подтверждения провайдера и с чужим подтверждённым доменом — не гасится.
    for forged in (mail(auth=None), mail(auth="evil.io")):
        res = await rapid._reaction(forged, 6.0)
        assert (res["reaction"], res["owner_action_id"]) == ("security_alert", None)
        assert "не подтверждён" in res["reason"]
