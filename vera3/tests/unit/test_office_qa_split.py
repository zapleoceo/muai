"""The review code was split out of `room/qa.py` without changing its outer functions.

Every function that callers used before still exists once, with the same parameters, in the module that owns it.
No module repeats another one's function under the old name.
"""
import importlib
import inspect
import pkgutil

import vera_shared.room as room_package

#: Home module and parameters of the review entry points, including checkout proof.
FUNCTIONS = {
    "qa": {
        "next_hour": "at",
        "system_repo": "project",
        "latest": "async db, row",
        "no_code": "event",
    },
    "qa_switch": {
        "engine_on": "",
        "engine_works": "",
        "engine_owns": "task_id, sha",
        "engine_takes": "task_id, state, data",
    },
    "qa_submit": {
        "may_read_pr": "async *, room, task_id, agent, fencing_token, repo, instance=None",
        "submit": "async *, room, task_id, agent, fencing_token, repo, pr, sha, instance=None",
        "hand_in": "async *, room, task_id, agent, fencing_token, repo, pr, sha, instance=None",
    },
    "qa_checkout": {
        "artifact_matches": "artifact, run",
        "artifacts": "async read, source, run",
        "checked_tree": "async read, source, sha, parts",
        "first_attempt": "async read, item, run, *, historical",
    },
    "qa_take": {
        "take": "async room, task_id, revision, sha, reviewer, instance=None",
        "assignment": "async room, task_id, revision, reviewer, sha, instance=None",
        "start": "async room, task_id, revision, ci, base, tree, *, run=None, session=None, ci_span=None, ci_attempt=None, recover_checkout=False",
        "running": "async room, task_id, run",
        "remember_job": "async room, task_id, revision, job, policy",
        "requires_checkout_receipt": "async db, event",
    },
    "qa_verdict": {
        "missing_checkout": "async room, task_id, revision, base",
        "finish": "async room, task_id, revision, approved, reason, *, reviewer='office-qa', instance=None, "
                  "evidence=None, session=None",
        "note_ci": "async room, task_id, revision, run, conclusion, *, stuck=False",
        "reject_source": "async room, task_id, revision, reason, *, session=None",
    },
    "qa_no_code": {
        "confirm_no_code": "async *, room, task_id, reviewer, reason, instance=None",
    },
    "qa_queue": {
        "pending": "async room, after=0, *, review_only=False, urgent_only=False, reviewer=None, instance=None, "
                   "cutoff=None, reservations=None, recover_checkout=False",
        "prior_verdict": "async room, task_id, repo, sha, developer, *, pr, base, tree, ci, ci_attempt, session=None",
        "prior_landed_pass": "async room, task_id, repo, pr, sha, *, session=None",
        "instructions": "async room, tasks",
    },
    "qa_release": {
        "preserve_review_lease": "async db, row, previous",
        "delivery": "async room, task_id, revision, sha, merge, tree, ci, deploy, probe",
    },
}
CONSTANTS = {
    "qa": {"KINDS", "WORKER", "REPOS", "SHA"},
    "qa_switch": {"TRIAL"},
    "qa_no_code": {"NO_CODE"},
}
#: Review modules that existed before the split and are not part of it.
OTHERS = {"qa_authors", "qa_broker", "qa_coverage", "qa_independence", "qa_landing", "qa_proposal", "qa_source"}


def module(name):
    return importlib.import_module(f"vera_shared.room.{name}")


def shape(function):
    """`async a, b=1, *, c=None`: what a caller relies on, without annotations."""
    out, star = [], False
    for p in inspect.signature(function).parameters.values():
        if p.kind is p.KEYWORD_ONLY and not star:
            out.append("*")
            star = True
        out.append(p.name if p.default is p.empty else f"{p.name}={p.default!r}")
    prefix = "async " if inspect.iscoroutinefunction(function) else ""
    return (prefix + ", ".join(out)).strip()


def own_functions(name):
    m = module(name)
    return {key: value for key, value in vars(m).items()
            if not key.startswith("_") and inspect.isfunction(value) and value.__module__ == m.__name__}


def test_no_review_module_is_missed():
    found = {m.name for m in pkgutil.iter_modules(room_package.__path__) if m.name.startswith("qa")}
    assert found == set(FUNCTIONS) | OTHERS


def test_the_outer_functions_are_the_same_and_each_has_one_home():
    for name, expected in FUNCTIONS.items():
        assert {key: shape(value) for key, value in own_functions(name).items()} == expected, name


def test_the_old_module_keeps_no_adapter_for_moved_names():
    qa = module("qa")
    moved = {key for name, functions in FUNCTIONS.items() if name != "qa" for key in functions}
    moved |= {key for name, constants in CONSTANTS.items() if name != "qa" for key in constants}
    assert not {key for key in moved if hasattr(qa, key)}
    assert not hasattr(qa, "LEASE") and not hasattr(qa, "RESERVE")


def test_the_constants_stay_where_their_users_read_them():
    for name, constants in CONSTANTS.items():
        assert all(hasattr(module(name), key) for key in constants), name
