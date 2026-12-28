"""The PM model split keeps the existing entry points in their owning modules."""
from __future__ import annotations

from inspect import isclass, isfunction

from vera_shared.office import (
    pm_executor_profiles,
    pm_executor_selection,
    pm_lease_refusal,
    pm_model_fit,
    pm_owner_choice,
)


def test_pm_model_entry_points_keep_their_owners() -> None:
    expected = {
        pm_model_fit: {"Verdict", "family", "is_architecture", "judge", "lacking", "model_fit", "shortfall"},
        pm_executor_profiles: {"profiles"},
        pm_executor_selection: {"admitted", "eligible"},
        pm_owner_choice: {"awaits_pick", "executor_binding", "owner_assigned", "owner_chose_other",
                          "policy_for", "room_provenance", "selected_target"},
        pm_lease_refusal: {"private_refusal", "refusal", "waited", "waiting"},
    }
    for module, names in expected.items():
        exported = {name for name, value in vars(module).items()
                    if not name.startswith("_") and (isfunction(value) or isclass(value))
                    and value.__module__ == module.__name__}
        assert exported == names
