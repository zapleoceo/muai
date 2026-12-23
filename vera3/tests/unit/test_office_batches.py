"""Which ready cards go together and in what order one executor sees them. No database."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from vera_shared.office.batches import (
    MAX_LINKED,
    Card,
    arrange,
    batch_mode,
    clean_path,
    group,
)

START = datetime(2026, 12, 24)
PR = {"kind": "url", "ref": "https://github.com/o/r/pull/1"}


def card(key, priority=2, *, at=0, project="muai", personal=False, **fields) -> Card:
    row = {"paths": [], "refs": [], "depends_on": []} | fields
    return Card.of(SimpleNamespace(task_id=key, priority=priority, project=project, personal=personal,
                                   created_at=START + timedelta(minutes=at), **row))


def ids(cards):
    return [[item.task_id for item in batch] for batch in group(cards)]


@pytest.mark.parametrize(("one", "two"), [
    ({"paths": ["vera3/a.py"]}, {"paths": ["./vera3/a.py"]}),
    ({"paths": ["vera3/office"]}, {"paths": ["vera3/office/a.py"]}),
    ({"paths": ["vera3/office/**"]}, {"paths": ["vera3\\office\\a.py"]}),
    ({"depends_on": ["done"]}, {"depends_on": ["done"]}),
    ({"depends_on": ["b"]}, {}),
    ({"refs": [PR]}, {"refs": [PR | {"ref": PR["ref"] + "/"}]}),
])
def test_related_cards_make_one_batch(one, two) -> None:
    assert ids([card("a", **one), card("b", at=1, **two), card("c", at=2)]) == [["a", "b"], ["c"]]


@pytest.mark.parametrize(("one", "two"), [
    ({}, {}),
    ({"paths": ["vera3/office"]}, {"paths": ["vera3/office_x.py"]}),
    ({"paths": ["."]}, {"paths": ["vera3/a.py"]}),
    ({"refs": [{"kind": "event", "ref": "7"}]}, {"refs": [{"kind": "event", "ref": "7"}]}),
])
def test_the_same_project_alone_is_not_a_relation(one, two) -> None:
    assert ids([card("a", **one), card("b", at=1, **two)]) == [["a"], ["b"]]


@pytest.mark.parametrize("other", [
    {"project": "vera"}, {"project": None}, {"personal": True},
    {"refs": [PR, {"kind": "jira", "ref": "X-1"}]}, {"project": "sintos"},
])
def test_other_access_areas_stay_apart(monkeypatch, other) -> None:
    monkeypatch.setenv("OFFICE_SELF_PICKUP", "muai,vera,sintos")
    same = {"paths": ["a.py"], "refs": [PR]}
    assert ids([card("a", **same), card("b", at=1, **(same | other))]) == [["a"], ["b"]]
    plan = arrange([card("b", **(same | other))], others=[card("a", **same)])
    assert plan.order == ("b",) and not plan.taken and not plan.withheld


def test_two_private_cards_are_never_joined() -> None:
    assert ids([card("a", personal=True, refs=[PR]), card("b", personal=True, refs=[PR])]) == [["a"], ["b"]]


def test_links_stop_growing_and_files_do_not() -> None:
    linked = [card(f"c{n:02}", at=n, refs=[PR]) for n in range(MAX_LINKED + 2)]
    assert [len(batch) for batch in ids(linked)] == [MAX_LINKED, 2]
    files = [card(f"c{n:02}", at=n, paths=["a.py"]) for n in range(MAX_LINKED + 2)]
    assert [len(batch) for batch in ids(files)] == [MAX_LINKED + 2]


def test_a_chain_of_files_never_ends_up_in_two_batches() -> None:
    chain = [card("a", refs=[PR], paths=["x"]), card("b", at=1, paths=["x", "y"]), card("c", at=2, paths=["y"])]
    assert ids(chain) == [["a", "b", "c"]]


def test_a_batch_stands_where_its_most_urgent_card_stands() -> None:
    cards = [card("old", 2), card("mate", 3, at=1, refs=[PR]), card("top", 1, at=9, refs=[PR])]
    assert arrange(cards).order == ("top", "mate", "old")
    assert arrange(cards).batches == (("top", "mate"), ("old",))


def test_own_batch_goes_first_but_an_urgent_card_beats_it() -> None:
    cards = [card("p1", 1), card("mate", 3, refs=[PR]), card("p0", 0, at=9)]
    for own in ({"held": [card("mine", refs=[PR])]}, {"finished": [card("mine", refs=[PR])]}):
        assert arrange(cards, **own).order == ("p0", "mate", "p1")


def test_a_batch_in_work_elsewhere_is_the_last_choice() -> None:
    cards = [card("mate", 1, refs=[PR]), card("free", 3)]
    plan = arrange(cards, others=[card("held", refs=[PR])], finished=[card("mine", refs=[PR])])
    assert plan.order == ("free", "mate") and plan.taken == {"mate"}


def test_files_in_work_hold_the_card() -> None:
    cards = [card("same", 1, paths=["a.py"]), card("free", 3, paths=["b.py"])]
    plan = arrange(cards, others=[card("held", 3, paths=["a.py"])])
    assert plan.order == ("free",) and plan.withheld == {"same"}


def test_an_urgent_card_waits_for_files_only_behind_an_urgent_one() -> None:
    urgent = card("p0", 0, paths=["a.py"])
    assert arrange([urgent], others=[card("held", 1, paths=["a.py"])]).order == ("p0",)
    assert arrange([urgent], others=[card("held", 0, paths=["a.py"])]).withheld == {"p0"}


def test_own_files_are_busy_only_for_parallel_runs() -> None:
    cards, mine = [card("next", paths=["a.py"])], [card("mine", paths=["a.py"])]
    assert arrange(cards, held=mine).order == ("next",)
    assert arrange(cards, held=mine, parallel=True).withheld == {"next"}
    assert arrange(cards, finished=mine, parallel=True).order == ("next",)


def test_paths_that_name_no_place_are_ignored() -> None:
    assert [clean_path(path) for path in ("./a//b/", "a/*.py", "**", ".", " ")] == ["a/b", "a", "", "", ""]


@pytest.mark.parametrize(("value", "mode"), [
    (None, "off"), ("", "off"), ("1", "off"), ("Shadow ", "shadow"), ("on", "on")])
def test_the_rule_is_off_unless_named(monkeypatch, value, mode) -> None:
    monkeypatch.delenv("OFFICE_PM_BATCHES", raising=False)
    if value is not None:
        monkeypatch.setenv("OFFICE_PM_BATCHES", value)
    assert batch_mode() == mode


def test_both_pickup_paths_read_the_same_flag() -> None:
    compose = Path(__file__).resolve().parents[2] / "infra" / "docker-compose.yml"
    services = yaml.safe_load(compose.read_text(encoding="utf-8"))["services"]
    found = {name: cfg["environment"]["OFFICE_PM_BATCHES"] for name, cfg in services.items()
             if "OFFICE_PM_BATCHES" in (cfg.get("environment") or {})}
    assert found == dict.fromkeys(("mcp", "bot-telegram"), "${OFFICE_PM_BATCHES:-off}")
