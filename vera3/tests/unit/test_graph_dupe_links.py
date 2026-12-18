"""Слияние по username из HR-профиля и общие адреса трекеров."""
from __future__ import annotations

from typing import Any

from vera_shared.graph.dupe_detect import build_plan
from vera_shared.graph.dupe_snapshot import snapshot_from_dict
from vera_shared.graph.identity import entity_kind_for_email


def plan(entities: list[tuple], aliases: list[tuple] = ()) -> list[dict[str, Any]]:
    return build_plan(snapshot_from_dict({
        "entities": [{"id": i, "type": "person", "name": n, "attributes": a}
                     for i, n, a in entities],
        "aliases": [{"entity_id": i, "source": s, "identifier": v} for i, s, v in aliases],
    }))


def test_hr_username_only_proposes_a_pair():
    [action] = plan([(1, "Ruslan Kovtiukh", {"tg_username": "@Rusik", "hr_source": "hr_sheet"}),
                     (2, "Русик", {"username": "rusik", "tg_id": 5})])
    assert (action["case"], action["action"], action["keep"], action["drop"]) == (
        6, "candidate", 1, [2])
    assert "tg id 5" in action["reason"] and "hr_sheet" in action["reason"]


def test_overlapping_pairs_are_not_proposed():
    actions = plan([(1, "A", {"tg_username": "u"}), (2, "B", {"username": "u", "tg_id": 1,
                                                          "tg_username": "w"}),
                    (3, "C", {"username": "w", "tg_id": 2})])
    assert [a["action"] for a in actions] == ["skip", "skip"]


def test_username_link_skips_ambiguous_and_own_account():
    two = plan([(1, "A", {"tg_username": "u"}), (2, "B", {"tg_username": "u"}),
                (3, "C", {"username": "u", "tg_id": 3})])
    assert [a["action"] for a in two] == ["skip"]
    own = plan([(1, "A", {"tg_username": "u", "tg_id": 1}), (2, "B", {"username": "u", "tg_id": 2})])
    assert [a["action"] for a in own] == ["skip"]
    same = plan([(1, "A", {"tg_username": "u", "username": "u"})])
    assert same == []


def test_tracker_mailbox_becomes_organization_named_after_tool():
    actions = plan([(1, "Ольга Крячко (JIRA)", {})], [(1, "gmail", "jira@itstep.atlassian.net")])
    assert [(a["case"], a["action"]) for a in actions] == [(5, "retype"), (7, "rename")]
    assert actions[1]["new_name"] == "Jira"


def test_only_confirmed_addresses_become_organizations():
    for addr in ("jira@itstep.atlassian.net", "security@news.synology.com",
                 "mailer-daemon@googlemail.com", "noreplycustsupport@airasia.com",
                 "dvc_bca@noreply.vnpay.vn"):
        assert entity_kind_for_email(addr) == "organization", addr
    for addr in ("jira@corp.com", "security@corp.com", "daemon@corp.com", "ivan@news.corp.com"):
        assert entity_kind_for_email(addr) == "person", addr
