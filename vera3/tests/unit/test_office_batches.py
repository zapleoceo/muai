"""Which ready cards go together and in what order one executor sees them. No database."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from vera_shared.flags.office import OFFICE
from vera_shared.office.batches import (
    FREE,
    OWN,
    TAKEN,
    Card,
    ahead,
    batch_mode,
    clean_path,
    new_files,
    place,
    related,
    waits_for_files,
)

START = datetime(2026, 12, 24)
PR = {"kind": "url", "ref": "https://github.com/o/r/pull/1"}


def card(key, priority=2, *, at=0, project="muai", personal=False, **fields) -> Card:
    row = {"paths": [], "refs": [], "depends_on": []} | fields
    return Card.of(SimpleNamespace(task_id=key, priority=priority, project=project, personal=personal,
                                   created_at=START + timedelta(minutes=at), **row))


@pytest.mark.parametrize(("one", "two"), [
    ({"paths": ["vera3/a.py"]}, {"paths": ["./vera3/a.py"]}),
    ({"paths": ["vera3/office"]}, {"paths": ["vera3/office/a.py"]}),
    ({"paths": ["vera3/office/**"]}, {"paths": ["vera3\\office\\a.py"]}),
    ({"depends_on": ["done"]}, {"depends_on": ["done"]}),
    ({"depends_on": ["b"]}, {}),
    ({"refs": [PR]}, {"refs": [PR | {"ref": PR["ref"] + "/"}]}),
])
def test_what_makes_cards_related(one, two) -> None:
    assert related(card("a", **one), card("b", **two)) and related(card("b", **two), card("a", **one))


@pytest.mark.parametrize(("one", "two"), [
    ({}, {}),
    ({"paths": ["vera3/office"]}, {"paths": ["vera3/office_x.py"]}),
    ({"paths": ["."]}, {"paths": ["vera3/a.py"]}),
    ({"refs": [{"kind": "event", "ref": "7"}]}, {"refs": [{"kind": "event", "ref": "7"}]}),
])
def test_the_same_project_alone_is_not_a_relation(one, two) -> None:
    assert not related(card("a", **one), card("b", **two))


@pytest.mark.parametrize("other", [
    {"project": "vera"}, {"project": None}, {"personal": True}, {"project": "sintos"},
    {"refs": [PR, {"kind": "jira", "ref": "X-1"}]},
    {"refs": [PR, {"kind": "url", "ref": "https://x.atlassian.net/browse/AB-12"}]},
])
def test_other_access_areas_stay_apart(monkeypatch, other) -> None:
    monkeypatch.setenv("OFFICE_SELF_PICKUP", "muai,vera,sintos")
    same = {"paths": ["a.py"], "refs": [PR]}
    one, two = card("a", **same), card("b", **(same | other))
    assert not related(one, two)
    # never one batch, but inside one project two writers of a file are two writers
    assert waits_for_files(two, [one]) == ("project" not in other)


def test_two_private_cards_are_never_joined() -> None:
    assert not related(card("a", personal=True, refs=[PR]), card("b", personal=True, refs=[PR]))


def test_place_of_a_card() -> None:
    mate, near = card("mate", refs=[PR]), [card("near", refs=[PR])]
    assert place(mate) == FREE
    assert place(mate, held=near, others=near) == place(mate, finished=near) == OWN
    assert place(mate, others=near, finished=near) == TAKEN


@pytest.mark.parametrize("mine", range(4))
@pytest.mark.parametrize("theirs", range(4))
def test_no_priority_permits_a_second_writer(mine, theirs) -> None:
    assert waits_for_files(card("free", mine, paths=["a.py"]), [card("held", theirs, paths=["a.py"])])


def test_only_places_that_were_not_named_before_are_new() -> None:
    assert new_files({"src/a.py", "docs", "srcs"}, {"src"}) == {"docs", "srcs"}
    assert new_files({"src"}, {"src/a.py"}) == {"src"}


def test_a_waiting_card_keeps_its_files_from_later_ones() -> None:
    work, large = [card("held", 3, paths=["src/a.py"])], card("large", 1, at=5, paths=["src"])
    small, urgent = card("small", 3, paths=["src/b.py"]), card("p0", 0, at=9, paths=["src/b.py"])
    assert list(ahead(small, [small, large], work)) == [large]
    assert not list(ahead(small, [large], []))  # nothing holds the large card, it may go itself
    assert not list(ahead(urgent, [large], work))
    assert not list(ahead(card("earlier", 1, paths=["src/b.py"]), [large], work))
    assert not list(ahead(card("aside", 3, paths=["docs"]), [large], work))


def test_paths_that_name_no_place_are_ignored() -> None:
    assert [clean_path(path) for path in ("./a//b/", "a/*.py", "**", ".", " ")] == ["a/b", "a", "", "", ""]


@pytest.mark.parametrize(("value", "mode"), [
    (None, "off"), ("", "off"), ("2", "off"), ("Shadow ", "shadow"), ("on", "on"), ("1", "on")])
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
    # pult-worker и dashboard-reader берут окружение dashboard целиком
    assert found == dict.fromkeys((*OFFICE, "pult-worker", "dashboard-reader"), "${OFFICE_PM_BATCHES:-off}")
