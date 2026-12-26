"""The split of the feedback collector keeps the same outside functions, one journal and small modules."""
import importlib
import inspect
from pathlib import Path

from dashboard.console import prompt_feedback, prompt_proposals

# The outside functions of the former single module, each now in exactly one place.
PUBLIC = {
    "prompt_feedback": {"note_edit", "note_accepted"},
    "prompt_feedback_collect": {"collect_feedback"},
    "prompt_feedback_edits": set(),
    "prompt_feedback_effect": {"effect", "effects"},
    "prompt_feedback_inbox": set(),
    "prompt_feedback_refusals": set(),
    "prompt_feedback_rows": set(),
    "prompt_feedback_tasks": set(),
}


def _module(name):
    return importlib.import_module(f"dashboard.console.{name}")


def _own_functions(module):
    return {name for name, value in vars(module).items()
            if inspect.isfunction(value) and value.__module__ == module.__name__ and not name.startswith("_")}


def test_outside_functions_are_the_same_set():
    found = {name: _own_functions(_module(name)) for name in PUBLIC}
    assert found == PUBLIC
    assert set().union(*found.values()) == {"note_edit", "note_accepted", "collect_feedback", "effect", "effects"}


def test_each_module_is_small_and_the_journal_and_flag_live_once():
    for name in PUBLIC:
        module = _module(name)
        assert len(Path(module.__file__).read_text(encoding="utf-8").splitlines()) <= 200, name
        if name != "prompt_feedback":
            assert "AUTOMATIC" not in vars(module), name
            assert vars(module).get("JOURNAL", prompt_feedback.JOURNAL) is prompt_feedback.JOURNAL, name
    assert prompt_feedback.JOURNAL == "prompt_feedback"
    assert prompt_proposals.AUTOMATIC is prompt_feedback.AUTOMATIC
