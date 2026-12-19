"""D2: журнал действий владельца, подсказка к письму и «Это ожидаемо» (без PostgreSQL)."""
from datetime import timedelta

import pytest
from dashboard.console.inbox import api
from fastapi import HTTPException
from vera_shared.db.models_inbox import InboxItemRow
from vera_shared.inbox import owner_actions as oa
from vera_shared.timeutil import utc_naive_now

pytestmark = pytest.mark.asyncio
KEY = {"system": "bybit", "account": "main", "action": "api_settings_changed", "params": {"key_suffix": "ab12"}}
SEC = {"system": "bybit", "account": "main", "action": "api_settings_changed", "params": {"key_suffix": "ab12"},
       "hint": None}


def _at(minutes: int = 0):
    return utc_naive_now() - timedelta(minutes=minutes)


async def _mail(db, ref: str, *, security=SEC, kind="security", reaction="security_alert", ago=0) -> int:
    async with db() as s:
        row = InboxItemRow(source_kind="event", source_ref=ref, status="decided", kind=kind, reaction=reaction,
                           received_at=_at(ago), steps=[], kv_receipt={"decision": "memory", "security": security})
        s.add(row)
        await s.commit()
        return row.id


async def _item(db, ref: str) -> InboxItemRow:
    from sqlalchemy import select
    async with db() as s:
        return await s.scalar(select(InboxItemRow).where(InboxItemRow.source_ref == ref))


# 1. Подсказка: только запись ДО письма, только одному письму, только от людей и пульта.

async def test_hint_is_the_record_before_the_mail(sqlite_db):
    made = await oa.record(**KEY, source="duet", at=_at(5))
    got = await oa.hint_for(event_id=1, **KEY, received_at=_at(0))
    assert got == made.id


async def test_hint_ignores_actions_after_the_mail_and_outside_window(sqlite_db):
    await oa.record(**KEY, source="dot", at=_at(-5))      # через 5 минут после письма
    await oa.record(**KEY, source="dot", at=_at(31))      # за окном
    assert await oa.hint_for(event_id=1, **KEY, received_at=_at(0)) is None


async def test_one_record_hints_only_one_mail_and_repeat_is_stable(sqlite_db):
    made = await oa.record(**KEY, source="duet", at=_at(5))
    assert await oa.hint_for(event_id=1, **KEY, received_at=_at(0)) == made.id
    assert await oa.hint_for(event_id=1, **KEY, received_at=_at(0)) == made.id   # то же письмо
    assert await oa.hint_for(event_id=2, **KEY, received_at=_at(0)) is None       # другое письмо


@pytest.mark.parametrize("change", [{"account": "other"}, {"system": "okx"}, {"action": "login_new_device"},
                                    {"params": {"key_suffix": "zz99"}}, {"params": {}}])
async def test_hint_needs_exact_match(sqlite_db, change):
    await oa.record(**KEY, source="duet", at=_at(5))
    assert await oa.hint_for(event_id=1, **{**KEY, **change}, received_at=_at(0)) is None


async def test_unconfirmed_and_retro_records_give_no_hint(sqlite_db):
    await oa.record(**KEY, source="dot", at=_at(5), confirmed=False)
    mail = await _mail(sqlite_db, "9")
    await oa.mark_expected("9", recorded_by="owner")   # создаёт owner_retro с тем же действием
    assert await oa.hint_for(event_id=3, **KEY, received_at=_at(0) + timedelta(minutes=1)) is None
    assert mail


# 2. «Это ожидаемо»: только security_alert, личность из письма, одна транзакция, идемпотентно.

async def test_expected_takes_identity_from_the_mail_and_closes_it(sqlite_db):
    await _mail(sqlite_db, "10", ago=3)
    made = await oa.mark_expected("10", recorded_by="owner")
    row = await _item(sqlite_db, "10")
    assert (made.system, made.account, made.action, made.params, made.source) == (
        "bybit", "main", "api_settings_changed", {"key_suffix": "ab12"}, oa.RETRO_SOURCE)
    assert made.at == row.received_at
    assert (row.reaction, row.status, row.owner_action_id, row.decided_by) == (
        "expected", "decided", made.id, "owner:owner")


@pytest.mark.parametrize("kw", [{"kind": "message"}, {"reaction": "no_action"}, {"reaction": "expected"}])
async def test_expected_refuses_other_items_and_changes_nothing(sqlite_db, kw):
    await _mail(sqlite_db, "11", **kw)
    with pytest.raises(oa.NotSecurityAlert):
        await oa.mark_expected("11", recorded_by="owner")
    assert await oa.recent() == []
    row = await _item(sqlite_db, "11")
    assert (row.kind, row.reaction, row.owner_action_id) == (kw.get("kind", "security"),
                                                             kw.get("reaction", "security_alert"), None)


async def test_item_without_security_marker_is_refused(sqlite_db):
    await _mail(sqlite_db, "12", security=None)
    with pytest.raises(oa.NotSecurityAlert):
        await oa.mark_expected("12", recorded_by="owner")


async def test_repeat_click_adds_nothing(sqlite_db):
    await _mail(sqlite_db, "13")
    first = await oa.mark_expected("13", recorded_by="owner")
    again = await oa.mark_expected("13", recorded_by="owner")
    assert again.id == first.id and len(await oa.recent()) == 1


async def test_later_decision_is_not_overwritten(sqlite_db):
    await _mail(sqlite_db, "14")
    async with sqlite_db() as s:
        row = await _item(sqlite_db, "14")
        row = await s.get(InboxItemRow, row.id)
        row.reaction, row.decided_by = "no_action", "owner:other"
        await s.commit()
    with pytest.raises(oa.NotSecurityAlert):
        await oa.mark_expected("14", recorded_by="owner")
    assert (await _item(sqlite_db, "14")).reaction == "no_action" and await oa.recent() == []


async def test_unknown_mail_is_404_material(sqlite_db):
    with pytest.raises(LookupError):
        await oa.mark_expected("999", recorded_by="owner")


# 3. Значения: закрытые наборы, формат, без секретов, без эха имён полей.

@pytest.mark.parametrize("params", [
    {"key_label": "aB3dEf6hIj9LmNoPqR"},                 # ключ Bybit, 18 символов
    {"key_label": "a1b2c3d4e5f6a7b8"},                   # 16 символов подряд
    {"key_suffix": "ABCDEFGHIJKLMNOPQRSTUVWXYZ012345"}, {"key_suffix": "ab"}, {"key_suffix": "ab 12"},
    {"api_secret": "x"}, {"ip": "not-an-ip"}, {"ip": "999.1.1.1"}, {"device": "free text"},
    {"key_suffix": ["a"]}, {f"k{n}": "1" for n in range(9)},
])
async def test_params_reject_secret_like_values(sqlite_db, params):
    with pytest.raises(ValueError) as err:
        await oa.record(**{**KEY, "params": params}, source="duet")
    assert not any(str(v) in str(err.value) for v in [*params, *params.values()] if len(str(v)) > 3)
    assert await oa.recent() == []


async def test_valid_values_roundtrip(sqlite_db):
    made = await oa.record(**{**KEY, "params": {"ip": "203.0.113.7", "key_suffix": "ab12", "key_label": "main_1"}},
                           source="dot")
    assert (await oa.recent())[0].params == made.params


@pytest.mark.parametrize("change", [{"system": "github"}, {"action": "free text"}, {"account": "a b"},
                                    {"account": ""}, {"source": "owner_retro"}, {"source": "x"}])
async def test_identity_and_source_are_closed_sets(sqlite_db, change):
    with pytest.raises(ValueError):
        await oa.record(**{"source": "duet", **KEY, **change})
    assert await oa.recent() == []


# 4. Ручки: коды ответов.

async def test_http_codes(sqlite_db):
    await _mail(sqlite_db, "20")
    bad = [({"system": "github", "account": "a", "action": "login_new_device"}, 422),
           ({"system": "bybit", "account": "a", "action": "login_new_device", "params": {"token": "x"}}, 422)]
    for body, code in bad:
        with pytest.raises(HTTPException) as err:
            await api.post_owner_action(body)
        assert err.value.status_code == code and "token" not in str(err.value.detail)
    assert (await api.post_owner_action({**KEY, "params": {"key_suffix": "ab12"}}))["id"]
    with pytest.raises(HTTPException) as err:
        await api.mark_expected(404)
    assert err.value.status_code == 404
    async with sqlite_db() as s:
        s.add(InboxItemRow(source_kind="event", source_ref="21", status="decided", kind="message", steps=[]))
        await s.commit()
    with pytest.raises(HTTPException) as err:
        await api.mark_expected(21)
    assert err.value.status_code == 409
    assert (await api.mark_expected(20))["owner_action_id"]
    assert sorted(a["source"] for a in (await api.get_owner_actions(10))["items"]) == ["console", oa.RETRO_SOURCE]


async def test_http_503_when_journal_is_missing(sqlite_db):
    from sqlalchemy import text
    async with sqlite_db() as s:
        await s.execute(text("DROP TABLE owner_actions"))
        await s.commit()
    for call in (api.get_owner_actions(10), api.post_owner_action(KEY), api.mark_expected(5)):
        with pytest.raises(HTTPException) as err:
            await call
        assert err.value.status_code == 503
