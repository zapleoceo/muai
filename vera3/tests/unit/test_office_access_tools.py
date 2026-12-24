"""Инструменты проверяющего: флаг OFFICE_ACCESS_TOOLS, фиксированные коды на каждую
причину отказа контракта и строгий разбор привязки с провода."""
from __future__ import annotations

from typing import get_args

import pytest
from vera_mcp import office_access_tools as tools
from vera_mcp.tool_errors import (
    ACCESS_REFUSALS,
    AccessToolsDisabled,
    ToolsDisabled,
    refusal_text,
)
from vera_shared.office.registry.access_contract import (
    AttestationRejected,
    RejectReason,
)

WIRE = {"room": "main", "project_key": "vera", "repo": "zapleoceo/muai", "principal": "claude",
        "workspace_id": "ws", "instance_id": "li_1", "epoch": 3, "grant_version": 2}


def test_tools_exist_only_for_listed_principals(monkeypatch) -> None:
    monkeypatch.delenv(tools.ENV, raising=False)
    assert not tools.enabled()
    monkeypatch.setenv(tools.ENV, " claude, ")
    assert tools.enabled() and tools.allowed_principals() == {"claude"}


def test_every_reject_reason_has_a_fixed_code_and_nothing_else_leaks() -> None:
    assert set(ACCESS_REFUSALS) == set(get_args(RejectReason))
    for reason in get_args(RejectReason):
        assert refusal_text(AttestationRejected(reason)) == f"access_rejected:{reason}"
    odd = AttestationRejected("unknown_nonce")
    odd.reason = "secret detail"  # type: ignore[assignment]
    assert refusal_text(odd) == "access_rejected:unknown"
    assert refusal_text(AccessToolsDisabled("x")).startswith("tools_disabled: office access")


@pytest.mark.parametrize(("kind", "scope"), [
    (AccessToolsDisabled, "рабочей папки"), (ToolsDisabled, "исполнителя v2"),
])
def test_refusal_explains_which_operation_failed(kind, scope):
    message = refusal_text(kind("secret detail"))
    assert message.startswith("tools_disabled:") and scope in message
    assert "secret detail" not in message
    assert "room_executor_register" in message and "room_rules_ack" in message
    assert "room_executor_report" in message and "instance" in message


@pytest.mark.parametrize("raw", [
    {**WIRE, "extra": "x"},
    {k: v for k, v in WIRE.items() if k != "epoch"},
    {**WIRE, "epoch": "3"},
    {**WIRE, "epoch": True},
    {**WIRE, "repo": 1},
])
def test_a_malformed_binding_is_a_mismatch(raw: dict) -> None:
    with pytest.raises(AttestationRejected, match="binding_mismatch"):
        tools.binding_from_wire(raw)


def test_a_well_formed_binding_parses() -> None:
    assert tools.binding_from_wire(WIRE).__dict__ == WIRE
