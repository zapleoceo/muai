"""X1: новое имя диспетчера, прежнее принимается; откат старого цикла одним флагом."""
from __future__ import annotations

import importlib

from vera_shared.inbox.delivery import delivery_issue
from vera_shared.office import dispatcher_names as names
from vera_shared.office import task_intake


def test_new_records_keep_old_name_until_switch_both_deliverable():
    assert task_intake.TRIAGE == names.DISPATCHER == "Acer_Dispatcher"
    assert {names.LEGACY_DISPATCHER, names.SERVER_DISPATCHER} <= set(delivery_issue.PRINCIPALS)
    assert delivery_issue.PRINCIPALS["Acer_Dispatcher"] == delivery_issue.PRINCIPALS["Server_Dispatcher"]


def test_switch_by_setting_and_unknown_value_falls_back(monkeypatch):
    for value, expected in (("Server_Dispatcher", "Server_Dispatcher"), ("evil", "Acer_Dispatcher")):
        monkeypatch.setenv("DISPATCHER_NAME", value)
        assert expected == importlib.reload(names).DISPATCHER
    monkeypatch.delenv("DISPATCHER_NAME")
    assert importlib.reload(names).DISPATCHER == "Acer_Dispatcher"
