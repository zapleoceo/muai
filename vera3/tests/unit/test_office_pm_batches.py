"""PM packages: grouping, conflicts, dependencies, partial acceptance, shared quota, capacity."""
from __future__ import annotations

from datetime import datetime, timedelta

from vera_shared.office.pm_batch_assign import Executor, accept, assign, board, quota_ok
from vera_shared.office.pm_batches import Card, component, group_cards, package_id

NOW = datetime(2026, 12, 23, 12, 0)
OFFICE = "vera3/shared/vera_shared/office/"
LISTENER = "vera-listener/src/vera_listener/"
QUOTA = {"acc": {"5h": 0.5, "week": 0.3}}


def card(task_id: str, *paths: str, project: str = "muai", **kw) -> Card:
    return Card(task_id=task_id, project=project, paths=tuple(paths), **kw)


def ex(executor_id: str, *projects: str, account: str = "acc", **kw) -> Executor:
    return Executor(executor_id=executor_id, account=account,
                    projects=frozenset(projects or ("muai",)), **kw)


def ids(grouping) -> list[set[str]]:
    return [set(p.task_ids) for p in grouping.packages]


def test_component_names():
    assert component(OFFICE + "x.py") == "vera3/shared/vera_shared"
    assert component("vera3/services/dashboard/src/a.py") == "vera3/services/dashboard"
    assert component(LISTENER + "a.py") == "vera-listener/src"


def test_two_independent_packages_go_to_two_executors_in_parallel():
    g = group_cards([card("a1", OFFICE + "x.py"), card("a2", OFFICE + "y.py"),
                     card("b1", LISTENER + "p.py"), card("b2", LISTENER + "q.py")], now=NOW)
    assert sorted(ids(g), key=sorted) == [{"a1", "a2"}, {"b1", "b2"}]
    assert not any(p.sequential for p in g.packages)
    plan = assign(g, [ex("e1"), ex("e2")], quotas=QUOTA, host_slots=4)
    assert {e for _, e in plan.assigned} == {"e1", "e2"}
    assert not plan.waiting_packages


def test_shared_file_makes_one_sequential_package():
    g = group_cards([card("c1", "vera3/docs/x.md"), card("c2", "vera3/docs/x.md")], now=NOW)
    assert ids(g) == [{"c1", "c2"}]
    assert g.packages[0].sequential


def test_shared_file_across_projects_needs_both_grants():
    g = group_cards([card("m", "vera3/docs/x.md"),
                     card("v", "vera3/docs/x.md", project="vera")], now=NOW)
    assert ids(g) == [{"m", "v"}]
    only_muai = assign(g, [ex("e1", "muai")], quotas=QUOTA, host_slots=2)
    assert not only_muai.assigned
    assert "допуском" in only_muai.waiting_packages[g.packages[0].package_id]
    both = assign(g, [ex("e1", "muai", "vera")], quotas=QUOTA, host_slots=2)
    assert [e for _, e in both.assigned] == ["e1"]


def test_conflicting_overflow_waits_for_first_package():
    g = group_cards([card(f"s{i}", "vera3/docs/x.md") for i in range(6)], now=NOW)
    assert len(g.packages) == 1 and len(g.packages[0].cards) == 5
    assert g.waiting["s5"] == f"общие файлы: после пакета {g.packages[0].package_id}"


def test_independent_overflow_splits_and_big_card_goes_alone():
    small = [card(f"t{i}", OFFICE + f"f{i}.py") for i in range(6)]
    g = group_cards(small + [card("big", OFFICE + "big.py", estimate_hours=6)], now=NOW)
    assert sorted(len(p.cards) for p in g.packages) == [1, 1, 5]
    assert {"big"} in ids(g)


def test_unmet_dependency_waits_and_met_dependency_joins():
    waiting = group_cards([card("d", OFFICE + "x.py", depends_on=("x",))], now=NOW)
    assert waiting.waiting == {"d": "ждёт зависимости: x"}
    assert not waiting.packages
    outside = group_cards([card("d", OFFICE + "x.py", depends_on=("x",))], now=NOW, done={"x"})
    assert ids(outside) == [{"d"}]
    listed = group_cards([card("x", status="done"),
                          card("d", OFFICE + "x.py", depends_on=("x",))], now=NOW)
    assert ids(listed) == [{"d"}]


def test_live_lease_is_not_taken_over_and_expired_one_is_free():
    live = card("l", OFFICE + "x.py", lease_holder="claude-a", lease_until=NOW + timedelta(hours=1))
    old = card("o", OFFICE + "y.py", lease_holder="claude-b", lease_until=NOW - timedelta(seconds=1))
    g = group_cards([live, old], now=NOW)
    assert g.waiting == {"l": "живая аренда у claude-a"}
    assert ids(g) == [{"o"}]


def test_pause_forbidden_area_and_status_are_not_grouped():
    g = group_cards([card("p", paused=True), card("f", area_allowed=False),
                     card("b", status="blocked"), card("z", status="cancelled")], now=NOW)
    assert not g.packages
    assert set(g.waiting) == {"p", "f", "b", "z"}


def test_card_in_unconfirmed_package_is_not_duplicated():
    g = group_cards([card("a", OFFICE + "x.py"), card("b", OFFICE + "y.py")], now=NOW,
                    pending={"a": "pkg-old"})
    assert ids(g) == [{"b"}]
    assert "pkg-old" in g.waiting["a"]


def test_package_id_is_stable_and_cards_are_unique():
    assert package_id(["b", "a"]) == package_id(["a", "b"])
    g = group_cards([card(f"u{i}", OFFICE + f"{i}.py") for i in range(9)], now=NOW)
    seen = [t for p in g.packages for t in p.task_ids]
    assert len(seen) == len(set(seen)) == 9
    assert len(g.packages) == 2


def test_quota_keeps_ten_percent_of_every_window():
    assert quota_ok({"5h": 0.10, "week": 0.9})
    assert not quota_ok({"5h": 0.09, "week": 0.9})
    assert not quota_ok(None) and not quota_ok({})
    g = group_cards([card("a", OFFICE + "x.py")], now=NOW)
    low = assign(g, [ex("e1")], quotas={"acc": {"5h": 0.09}}, host_slots=2)
    assert not low.assigned and "квота" in low.waiting_packages[g.packages[0].package_id]
    unknown = assign(g, [ex("e1")], quotas={}, host_slots=2)
    assert not unknown.assigned


def test_shared_account_quota_blocks_all_its_executors():
    g = group_cards([card("a", OFFICE + "x.py"), card("b", LISTENER + "x.py")], now=NOW)
    quotas = {"low": {"5h": 0.05}, "ok": {"5h": 0.5}}
    plan = assign(g, [ex("e1", account="low"), ex("e2", account="low"), ex("e3", account="ok")],
                  quotas=quotas, host_slots=4)
    assert [e for _, e in plan.assigned] == ["e3"]
    assert len(plan.waiting_packages) == 1


def test_host_capacity_limits_parallel_packages_and_priority_goes_first():
    g = group_cards([card("low", OFFICE + "x.py", priority=3),
                     card("urgent", LISTENER + "x.py", priority=0)], now=NOW)
    plan = assign(g, [ex("e1"), ex("e2")], quotas=QUOTA, host_slots=1)
    assert [p.task_ids for p, _ in plan.assigned] == [("urgent",)]
    assert list(plan.waiting_packages.values()) == ["нет свободной ёмкости CPU/RAM"]


def test_one_release_slot():
    g = group_cards([card("r1", OFFICE + "x.py", release=True),
                     card("r2", LISTENER + "x.py", release=True)], now=NOW)
    plan = assign(g, [ex("e1"), ex("e2")], quotas=QUOTA, host_slots=4)
    assert len(plan.assigned) == 1
    assert list(plan.waiting_packages.values()) == ["слот выпуска занят"]
    busy = assign(g, [ex("e1"), ex("e2")], quotas=QUOTA, host_slots=4, release_busy=True)
    assert not busy.assigned


def test_not_ready_and_busy_executors_are_skipped():
    g = group_cards([card("a", OFFICE + "x.py"), card("b", LISTENER + "x.py")], now=NOW)
    plan = assign(g, [ex("off", ready=False), ex("e1", free_slots=1)], quotas=QUOTA, host_slots=4)
    assert [e for _, e in plan.assigned] == ["e1"]
    assert list(plan.waiting_packages.values()) == ["все подходящие исполнители заняты"]


def test_partial_acceptance_keeps_each_card_fencing():
    g = group_cards([card(t, OFFICE + f"{t}.py", acceptance=f"критерий {t}") for t in "abc"],
                    now=NOW)
    plan = assign(g, [ex("e1")], quotas=QUOTA, host_slots=2)
    package, executor = plan.assigned[0]
    partial = accept(package, executor, {"a": 7, "b": None})
    assert partial.taken
    assert partial.accepted == (("a", 7),)
    assert [t for t, _ in partial.returned] == ["b", "c"]
    view = board(plan, {package.package_id: partial})
    row = view["packages"][0]
    assert row["state"] == "taken" and row["executor"] == "e1"
    assert row["accepted"] == [{"task_id": "a", "fencing_token": 7}]
    assert [c["acceptance"] for c in row["cards"]] == ["критерий a", "критерий b", "критерий c"]


def test_package_without_confirmation_is_only_proposed():
    g = group_cards([card("a", OFFICE + "x.py")], now=NOW)
    plan = assign(g, [ex("e1")], quotas=QUOTA, host_slots=2)
    package, executor = plan.assigned[0]
    none = accept(package, executor, {})
    assert not none.taken
    assert board(plan, {package.package_id: none})["packages"][0]["state"] == "proposed"
    assert board(plan)["packages"][0]["state"] == "proposed"
