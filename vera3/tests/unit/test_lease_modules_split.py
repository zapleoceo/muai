"""Разделение room/lease_instances: внешние имена прежние, у каждого одно место, ссылок через старый модуль нет."""
from __future__ import annotations

import inspect
import re
from pathlib import Path

import pytest
from vera_shared.room import (
    lease_check,
    lease_instances,
    lease_keys,
    lease_names,
    lease_recovery,
)

VERA3 = Path(__file__).resolve().parents[2]
ROOM = VERA3 / "shared" / "vera_shared" / "room"
MODULES = (lease_check, lease_instances, lease_keys, lease_names, lease_recovery)

#: Внешние имена прежнего модуля lease_instances и модуль, где каждое теперь определено.
HOME = {
    "SEPARATOR": lease_check, "StaleInstance": lease_check, "LeaseIdentity": lease_check,
    "forgotten": lease_check, "handle_owner": lease_check, "verified_for_update": lease_check,
    "resolve_instance": lease_check, "instance_profile": lease_check,
    "SESSION_KEY": lease_keys, "RECOVERY_KEY": lease_keys, "MAX_CLIENT_INFO_KEYS": lease_keys,
    "OAUTH_CLIENT_KEY": lease_keys,
    "NAME_FREED": lease_names, "RegistrationConflict": lease_names, "lock_names": lease_names,
    "RECOVERY_AUDIT": lease_recovery, "REVOKED_KEY": lease_recovery,
    "recovery_digest": lease_recovery, "revoke_key": lease_recovery,
    "register_instance": lease_instances, "name_instance": lease_instances,
}

#: Параметры и async прежних внешних функций; «*» — начало только именованных.
SIGNATURES = {
    "forgotten": (True, ("handle",)),
    "handle_owner": (False, ("principal", "handle")),
    "verified_for_update": (True, ("s", "principal", "handle")),
    "resolve_instance": (True, ("s", "principal", "handle")),
    "instance_profile": (True, ("principal", "handle", "*", "acknowledgement")),
    "lock_names": (True, ("s", "principal", "session", "label")),
    "recovery_digest": (False, ("value",)),
    "revoke_key": (True, ("s", "info")),
    "register_instance": (True, ("*", "principal", "label", "client_info", "resume", "check_display_name",
                                 "session", "recovery", "recovery_sha256", "issue_recovery", "oauth_client",
                                 "attested")),
    "name_instance": (True, ("s", "principal", "handle", "name", "session")),
}

VALUES = {
    "SEPARATOR": "~", "SESSION_KEY": "session", "RECOVERY_KEY": "_recovery", "NAME_FREED": "session_freed",
    "MAX_CLIENT_INFO_KEYS": 20, "RECOVERY_AUDIT": "session_recovered", "REVOKED_KEY": "recovery_key_revoked",
    "OAUTH_CLIENT_KEY": "_oauth_client",
}

IMPORT = re.compile(r"vera_shared\.room\.lease_instances import (\([^)]*\)|[^\n]*)")
ATTRIBUTE = re.compile(r"(?<!\w)lease_instances\.(\w+)")


def _params(fn) -> tuple[str, ...]:
    out: list[str] = []
    for p in inspect.signature(fn).parameters.values():
        if p.kind is p.KEYWORD_ONLY and "*" not in out:
            out.append("*")
        out.append(p.name)
    return tuple(out)


def _imported(names: str) -> list[str]:
    names = re.sub(r"#[^\n]*", "", names).strip().strip("()")
    return [part.split()[0] for part in names.split(",") if part.split()]


@pytest.mark.parametrize("name", sorted(HOME))
def test_each_external_name_lives_in_one_module(name):
    value = getattr(HOME[name], name)
    if inspect.isclass(value) or inspect.isfunction(value):
        assert value.__module__ == HOME[name].__name__


def test_the_external_functions_are_the_same():
    defined = {name for module in MODULES for name, value in vars(module).items()
               if not name.startswith("_") and (inspect.isfunction(value) or inspect.isclass(value))
               and value.__module__ == module.__name__}
    assert defined == {name for name in HOME if name not in VALUES}
    for name, (is_async, params) in SIGNATURES.items():
        fn = getattr(HOME[name], name)
        assert (inspect.iscoroutinefunction(fn), _params(fn)) == (is_async, params), name
    assert {name: getattr(HOME[name], name) for name in VALUES} == VALUES


def test_no_caller_takes_a_moved_name_through_lease_instances():
    own = {"register_instance", "name_instance"}
    found = []
    for path in (p for top in ("services", "shared", "tests", "scripts") for p in (VERA3 / top).rglob("*.py")):
        text = path.read_text(encoding="utf-8", errors="replace")
        names = [n for m in IMPORT.finditer(text) for n in _imported(m.group(1))]
        names += ATTRIBUTE.findall(text)
        found += [f"{path.relative_to(VERA3)}: {name}" for name in names if name not in own]
    assert found == []


@pytest.mark.parametrize("module", MODULES, ids=lambda m: m.__name__.rsplit(".", 1)[1])
def test_a_module_stays_small(module):
    assert len(Path(module.__file__).read_text(encoding="utf-8").splitlines()) <= 200
