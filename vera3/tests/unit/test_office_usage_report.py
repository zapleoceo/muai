"""A2: самоотчёт сессии. Границы доступа, идемпотентность, откат, отсутствие секретов."""
from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import office_usage_report as our

NOW = datetime(2026, 12, 19, 8, 0, tzinfo=UTC)
USAGE = {
    "plan": {"status": "ok", "plan": "Max", "windows": [
        {"label": "5-hour limit", "percentUsed": 72, "resetsAt": "2026-12-19T08:50:00.000Z", "resetsIn": "50m"},
        {"label": "Weekly · all models", "percentUsed": 57, "resetsAt": "2026-12-24T20:00:00.000Z"},
        {"label": "Weekly · Fable", "percentUsed": 4, "resetsAt": "2026-12-24T20:00:00.000Z"}],
        "extraUsage": {"enabled": True, "currency": "USD", "token": "sk-secret"}},
    "context": {"session": "self", "tokensUsed": 5}}
KW = {"instance": "inst-1", "email": "owner@example.com", "model": "claude-sonnet-5-5", "now": NOW}


def test_limits_from_get_usage():
    body = our.build_report(USAGE, **KW)
    assert [w["window"] for w in body["limits"]] == ["5h", "week", "week_fable"]
    assert body["limits"][0] == {"window": "5h", "percent_used": 72, "measured_at": NOW.isoformat(),
                                 "resets_at": "2026-12-19T08:50:00+00:00"}
    assert body["limits_source"] == "get_usage"
    assert body["plan"] == "max"
    assert body["provider_account"] == {"provider": "anthropic", "label": "owner@example.com"}


@pytest.mark.parametrize("usage", [{}, {"plan": {"status": "unavailable"}}, {"plan": {"status": "ok", "windows": []}}])
def test_no_usage_means_unknown(usage):
    body = our.build_report(usage, **KW)
    assert body["limits"] is None and body["limits_source"] == "unknown"


def test_access_and_project_boundaries_not_in_report():
    # отчёт не может ни заявить проекты, ни права: набор полей строго office_report
    body = our.build_report(USAGE, work=[{"task_id": "t1", "subagents": 2}], **KW)
    assert set(body) == {"instance", "limits", "limits_source", "model", "plan",
                         "provider_account", "hardware", "work"}
    assert not {"projects_available", "projects", "access", "status"} & set(body)
    assert body["work"] == [{"task_id": "t1", "subagents": 2}]


def test_idempotent_same_input_same_body():
    hw = {"os": "Windows 11"}
    assert our.build_report(USAGE, hardware=hw, **KW) == our.build_report(USAGE, hardware=hw, **KW)


def test_pure_no_side_effects(tmp_path, monkeypatch):
    # откат = удалить скрипт и навык: модуль ничего не пишет на диск и не ходит в сеть
    monkeypatch.chdir(tmp_path)
    our.build_report(USAGE, **KW)
    assert list(tmp_path.iterdir()) == []


def test_no_secrets_in_body():
    text = json.dumps(our.build_report(USAGE, **KW))
    assert "sk-secret" not in text and "extraUsage" not in text and "token" not in text.lower()


@pytest.mark.parametrize("label", ["", "claude-1", "a b@c.de", "tok_sk-123"])
def test_label_must_be_email(label):
    with pytest.raises(ValueError):
        our.build_report(USAGE, **{**KW, "email": label})


def test_unknown_windows_and_bad_numbers_dropped():
    usage = {"plan": {"status": "ok", "plan": "Max", "windows": [
        {"label": "Surprise", "percentUsed": 5}, {"label": "5-hour limit", "percentUsed": True},
        {"label": "Weekly · all models", "percentUsed": 140}, {"label": "Weekly · Fable", "percentUsed": "9"},
        {"label": "Weekly · Fable", "percentUsed": float("nan")}, "junk", None]}}
    body = our.build_report(usage, **KW)
    assert body["limits"] is None and body["limits_source"] == "unknown"


def test_valid_window_survives_among_bad_and_naive_time_is_unknown():
    usage = {"plan": {"status": "ok", "windows": [
        {"label": "5-hour limit", "percentUsed": 0, "resetsAt": "2026-12-19T08:50:00"},
        {"label": "Weekly · all models", "percentUsed": -1}]}}
    body = our.build_report(usage, **KW)
    assert body["limits"] == [{"window": "5h", "percent_used": 0, "resets_at": None,
                               "measured_at": NOW.isoformat()}]
    assert body["limits_source"] == "get_usage"


@pytest.mark.parametrize("usage", [None, "x", 5, [], {"plan": "x"}, {"plan": {"status": "ok", "windows": "x"}}])
def test_malformed_payload_is_no_data_not_crash(usage):
    body = our.build_report(usage, **KW)
    assert body["limits"] is None and body["limits_source"] == "unknown" and body["plan"] is None


def test_hardware_allow_list_no_hostname_no_extras():
    raw = {"name": "AcerDZ", "hostname": "h", "os": "Windows 11", "cpu": "x" * 129, "gpu": "RTX",
           "ram_gb": True, "extra": "secret", "npu": 7}
    assert our.build_report(USAGE, hardware=raw, **KW)["hardware"] == {"os": "Windows 11", "gpu": "RTX"}
    assert "name" not in our.local_hardware() and "hostname" not in our.local_hardware()


def test_unexpected_plan_name_not_passed():
    usage = {"plan": {"status": "ok", "plan": "sk-leak", "windows": []}}
    assert our.build_report(usage, **KW)["plan"] is None


def test_unhashable_label_skipped_neighbour_kept():
    usage = {"plan": {"status": "ok", "windows": [
        {"label": ["5-hour limit"], "percentUsed": 1}, {"label": {"a": 1}, "percentUsed": 2},
        {"label": "5-hour limit", "percentUsed": 3, "resetsAt": ["x"]}]}}
    body = our.build_report(usage, **KW)
    assert [(w["window"], w["percent_used"], w["resets_at"]) for w in body["limits"]] == [("5h", 3, None)]


def test_unknown_subscription():
    assert our.build_report(USAGE, **{**KW, "email": None})["provider_account"] is None
