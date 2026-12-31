"""Synthetic topic boundaries for links between incoming messages."""
from __future__ import annotations

import pytest
from vera_shared.inbox.runtime_rapid import case_links


def item(message: int, reply: int | None, topics: list[str]) -> dict:
    return {
        "id": message,
        "source": "telegram",
        "account": "synthetic",
        "meta": {
            "chat_id": 100,
            "chat_kind": "private",
            "sender_id": 200,
            "msg_id": message,
            "reply_to_msg_id": reply,
        },
        "triage": {"topics": topics},
    }


def test_a_reply_does_not_merge_known_different_topics() -> None:
    assert not case_links.reply_link(item(1, None, ["ключи"]), item(2, 1, ["отпуск"]))


def test_a_reply_with_consistent_topic_keeps_its_context() -> None:
    assert case_links.reply_link(item(1, None, ["ключи"]), item(2, 1, ["ключи"]))


@pytest.mark.parametrize("left,right", [([], ["ключи"]), (["ключи"], []), ([], [])])
def test_unknown_topic_does_not_confirm_a_reply(left: list[str], right: list[str]) -> None:
    assert not case_links.reply_link(item(1, None, left), item(2, 1, right))


def test_known_topic_conflict_also_blocks_literal_repeat_scope() -> None:
    assert not case_links.same_scope(item(1, None, ["ключи"]), item(2, None, ["отпуск"]))


def test_topic_label_without_reply_is_not_a_case_link() -> None:
    assert not case_links.reply_link(item(1, None, ["ключи"]), item(2, None, ["ключи"]))


def test_topic_order_and_case_do_not_break_a_confirmed_reply() -> None:
    assert case_links.reply_link(
        item(1, None, ["Ключи", "встреча"]), item(2, 1, ["встреча", "ключи"])
    )


@pytest.mark.parametrize("key,value", [
    ("account", "other"), ("sender_id", 201), ("chat_id", 101),
    ("message_thread_id", 4), ("telegram_slot", "other"),
])
def test_scope_wins_over_matching_topic(key: str, value: str | int) -> None:
    left, right = item(1, None, ["ключи"]), item(2, 1, ["ключи"])
    if key == "account":
        right[key] = value
    else:
        right["meta"][key] = value
    assert not case_links.reply_link(left, right)
