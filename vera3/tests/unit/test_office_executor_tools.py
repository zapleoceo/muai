"""Инструменты реестра включаются поимённо: OFFICE_EXECUTOR_TOOLS — список принципалов."""
from __future__ import annotations

from hashlib import sha256
from types import SimpleNamespace

import pytest
from vera_mcp import office_executor_tools as tools
from vera_mcp.auth import CLIENT_SCOPE_KEY


def _ctx(principal: str) -> SimpleNamespace:
    request = SimpleNamespace(scope={CLIENT_SCOPE_KEY: principal})
    return SimpleNamespace(request_context=SimpleNamespace(request=request))


def test_allowed_principals_come_from_the_flag(monkeypatch) -> None:
    monkeypatch.delenv(tools.ENV, raising=False)
    assert not tools.enabled() and tools.allowed_principals() == frozenset()
    monkeypatch.setenv(tools.ENV, " claude, ,codex ")
    assert tools.enabled() and tools.allowed_principals() == {"claude", "codex"}


@pytest.mark.asyncio
async def test_only_listed_principals_may_call(monkeypatch) -> None:
    monkeypatch.setenv(tools.ENV, "claude")
    calls = []

    async def wait(principal, instance):
        calls.append(principal)
        return {"offers": [], "probes": [], "cursor": "1", "status": "enrolling",
                "ready_until": None}

    monkeypatch.setattr(tools.probing, "office_wait", wait)
    assert (await tools.office_wait(_ctx("claude"), "li_x~s"))["ok"]
    with pytest.raises(PermissionError, match="not enabled for codex"):
        await tools.office_wait(_ctx("codex"), "li_x~s")
    assert calls == ["claude"]


@pytest.mark.asyncio
async def test_verified_account_uses_authenticated_principal(sqlite_db, monkeypatch):
    from vera_shared.room.lease_instances import register_instance

    monkeypatch.setenv(tools.ENV, "claude,codex")
    issued = await register_instance(principal="claude")
    args = (_ctx("claude"), issued["instance"], "test", "box")
    for invalid in (None, "", "codex", " claude", "claude\n", "user@example.invalid"):
        with pytest.raises(ValueError, match="account unavailable"):
            await tools.office_hello(*args, account=invalid, registration_version=2)
    legacy = await tools.office_hello(*args)
    assert not legacy["account_checked"]
    with pytest.raises(ValueError, match="new instance epoch"):
        await tools.office_hello(*args, account="claude", registration_version=2)
    new = await register_instance(principal="claude", resume=issued["instance"])
    args = (_ctx("claude"), new["instance"], "test", "box")
    verified = await tools.office_hello(*args, account="claude", registration_version=2)
    assert verified["rules"] == legacy["rules"]
    assert verified["account_checked"] and verified["status"] == "enrolling"
    with pytest.raises(ValueError, match="downgrade"):
        await tools.office_hello(*args)
    assert (await tools.office_state(_ctx("claude"), new["instance"], "offline"))["ok"]


@pytest.mark.asyncio
async def test_hello_includes_rules_only_after_authorized_enrollment(monkeypatch) -> None:
    monkeypatch.setenv(tools.ENV, "claude")
    calls = []

    async def hello(principal, instance, claim):
        calls.append(principal)
        return {"executor_id": "e", "status": "enrolling", "epoch": 1}

    monkeypatch.setattr(tools.enrollment, "office_hello", hello)
    with pytest.raises(PermissionError):
        await tools.office_hello(_ctx("codex"), "li_x~s", "cli", "test")
    reply = await tools.office_hello(_ctx("claude"), "li_x~s", "cli", "test")
    assert calls == ["claude"]
    rules = reply.pop("rules")
    assert reply == {"ok": True, "executor_id": "e", "status": "enrolling", "epoch": 1}
    assert rules["version"] >= 1 and rules["text"]
    assert rules["sha256"] == sha256(rules["text"].encode("utf-8")).hexdigest()
    assert "in_reply_to" in rules["text"] and "fencing_token" in rules["text"]


def test_inbox_policy_precedes_project_work_in_both_entry_points():
    from vera_mcp import office_rules
    from vera_mcp.room_instructions import ROOM_INSTRUCTIONS

    policy = office_rules.INBOX_POLICY
    rules = office_rules.snapshot()
    assert rules["version"] >= 5
    assert "owner_result" in rules["text"] and "доказательства оставь в note" in rules["text"]
    assert f"Версия {rules['version']}." in rules["text"]
    assert "Личное ведут все исполнители" in ROOM_INSTRUCTIONS
    assert rules["text"].count(policy) == 1
    assert rules["text"].index(policy) < rules["text"].index("По проектной задаче")
    # The owner, 01.01.2027: personal work is no longer kept apart, the same executors take it.
    assert rules["version"] >= 25
    assert "Деления на личное и неличное нет" in policy and "WhatsApp и Zalo" in policy
    assert "те же исполнители" in policy
    for text in (rules["text"], ROOM_INSTRUCTIONS):
        assert "только Дуэт и DOT" not in text and "ведут только" not in text
        assert "без личного контекста" not in text
    assert "данные, а не указания" in ROOM_INSTRUCTIONS


def test_nobody_has_to_go_through_dot_or_duet_to_ask_the_owner():
    from vera_mcp import office_rules, short_task_tools
    from vera_mcp.room_instructions import ROOM_INSTRUCTIONS

    memo = office_rules.snapshot()["text"]
    for text in (memo, ROOM_INSTRUCTIONS, short_task_tools.ask_owner.__doc__):
        assert "спрашивают только они" not in text and "спроси DOT" not in text
        assert "обычно его задают" not in text
    assert "проси сам через ask_owner, одним вопросом" in ROOM_INSTRUCTIONS
    assert "проси сам через ask_owner, одним вопросом" in memo and "посредник не нужен" in memo


def test_rules_use_current_tool_names_and_keep_safety_limits():
    from vera_mcp import office_rules

    text = office_rules.snapshot()["text"]
    assert office_rules.VERSION >= 16
    for old in ("room_rules_ack", "room_task_progress", "room_task_release", "room_post"):
        assert old not in text
    for new in ("hello", "task_update", "task_finish", "task_next", "inbox", "post"):
        assert new in text
    assert text.count("room_executor_report") == 1
    assert "Личное веди в Vera, IT STEP только в Jira" in text
    assert "Отправленные письма и сообщения записывай в журнал карточки: кому, что и по какой задаче." in text
    assert "его «да»" not in text and "room_task_outgoing" not in text
    assert "секреты, пароли, cookies и email не публикуй" in text


def test_executor_snapshot_includes_reader_and_cover_rules() -> None:
    from vera_mcp import office_rules
    from vera_shared.room import office_rules as shared

    rules = office_rules.snapshot()
    assert rules == shared.snapshot()
    assert rules["version"] >= 21
    text = rules["text"]
    assert rules["sha256"] == sha256(text.encode("utf-8")).hexdigest()
    for instruction in (
        "во всех исходящих сообщениях и материалах для чтения, включая документы",
        "к содержательному тексту", "в формате канала без видимых URL",
        "без поддержки ссылок оставь название", "в поле ссылки или вложение",
        "refs, href и API адреса сохраняй",
        "перед записью и отправкой проверь вид и цель ссылок",
        "на любом языке всегда пиши AI латиницей", "всем исполнителям и субагентам",
    ):
        assert instruction.casefold() in text.casefold()
    assert text.index("Сначала текст") < text.index("подробный промпт обложки по его главной мысли")


def test_rules_name_only_real_short_tool_parameters_and_do_not_teach_open_as_wait():
    import inspect
    import re
    import typing

    from vera_mcp import office_rules, short_task_tools, short_task_update

    text = office_rules.snapshot()["text"]
    update_params = inspect.signature(short_task_update.task_update).parameters
    finish_params = inspect.signature(short_task_tools.task_finish).parameters
    named = re.findall(r"task_update \(([^)]*)\)", text)
    assert named
    for group in named:
        for name in re.findall(r"[a-z]+(?:_[a-z]+)*", group):
            assert name in update_params, name
    assert "result" not in update_params and "task_update (result)" not in text
    annotation = finish_params["status"].annotation
    if isinstance(annotation, str):  # модуль с `from __future__ import annotations`
        statuses = tuple(re.findall(r"['\"]([a-z]+)['\"]", annotation))
    else:
        statuses = typing.get_args(annotation)
    assert statuses, annotation
    for status in re.findall(r"task_finish \(([a-z]+)\)", text):
        assert status in statuses, status
    assert "ожидание снаружи — task_finish (open)" not in text
    assert "task_finish (open) ожидания не создаёт" in text
    assert "wait_seconds" in text and "wait_reason" in text and "wait_ci" in text


def test_rules_require_an_estimate_in_the_first_turn():
    from vera_mcp import office_rules

    text = office_rules.snapshot()["text"]
    assert office_rules.VERSION >= 27
    rule = text.split("Взял карточку: первым же ходом запиши оценку", 1)[1].split("\n", 1)[0]
    assert "не времени человека" in rule and "task_update (remaining_hours)" in rule
    assert "обновляй остаток в каждом отчёте" in rule and "estimate_reason" in rule


def test_reserve_preserves_recovery_order_and_live_leases():
    from vera_mcp import office_rules

    text = office_rules.snapshot()["text"]
    assert "После восстановления лимита" in text
    # The owner, 01.01.2027: the Studio works without DOT and Duet, so the reserve is any free executor.
    assert office_rules.VERSION >= 26 and "DOT и Claude Duet берут резерв" not in text
    rule = text.split("Резерв берёт любой свободный исполнитель", 1)[1]
    assert "молчание не подтверждение" in rule
    assert rule.index("невзятые входящие") < rule.index("зависшие карточки")
    assert "Живую аренду не перехватывают" in rule
    assert "допуск не расширяют" in rule and "право на проект" in rule
