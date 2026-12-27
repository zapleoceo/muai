"""Жизненный цикл карточки разложен по модулям: внешние имена и параметры прежние, модули короткие."""
from __future__ import annotations

import inspect
from pathlib import Path

import pytest
from vera_shared.room import task_lifecycle, task_take, task_update, tasks

HELD = ("room", "task_id", "agent", "fencing_token")
UPDATE_FIELDS = ("status", "note", "extend_seconds", "next_action", "priority", "refs", "project",
                 "depends_on", "auto_pickup", "responsible")
RELEASE_FIELDS = ("status", "note", "owner_result", "instance", "keep_wait", "executor_quota_seconds",
                  "pause_self", "review", "ci")
HELD_RELEASE = tuple(name for name in RELEASE_FIELDS if name != "instance")

SIGNATURES = [
    (task_take, "claim", ("room", "task_id", "agent", "lease_seconds", "title", "paths", "session", "account",
                          "instance", "takeover", "estimate_hours", "estimate_reason")),
    (task_update, "update", (*HELD, *UPDATE_FIELDS, "instance")),
    (task_update, "update_held", ("s", "row", *UPDATE_FIELDS)),
    (task_lifecycle, "release", (*HELD, *RELEASE_FIELDS)),
    (task_lifecycle, "release_held", ("s", "row", *HELD_RELEASE)),
]


@pytest.mark.parametrize(("module", "name", "params"), SIGNATURES, ids=[f"{m.__name__}.{n}" for m, n, _ in SIGNATURES])
def test_the_outer_names_keep_their_parameters(module, name, params) -> None:
    assert tuple(inspect.signature(getattr(module, name)).parameters) == params
    assert inspect.iscoroutinefunction(getattr(module, name))


def test_the_parameters_after_the_star_stay_keyword_only() -> None:
    for module, name, params in SIGNATURES:
        kinds = {p.name: p.kind for p in inspect.signature(getattr(module, name)).parameters.values()}
        first = 2 if name.endswith("_held") else 0
        assert all(kinds[p] is inspect.Parameter.KEYWORD_ONLY for p in params[first:]), name
        assert all(kinds[p] is inspect.Parameter.POSITIONAL_OR_KEYWORD for p in params[:first]), name


def test_the_facade_gives_the_same_functions() -> None:
    assert (tasks.claim, tasks.update, tasks.release) == (
        task_take.claim, task_update.update, task_lifecycle.release)


def test_the_old_module_holds_only_the_release() -> None:
    for name in ("claim", "update", "update_held"):
        assert not hasattr(task_lifecycle, name)


@pytest.mark.parametrize("module", [task_take, task_update, task_lifecycle])
def test_a_module_has_one_purpose_and_at_most_200_lines(module) -> None:
    assert len(Path(module.__file__).read_text(encoding="utf-8").splitlines()) <= 200
    # the module that calls another function of its own chain has to hold it, so a patch of get_session works
    assert hasattr(module, "get_session")
