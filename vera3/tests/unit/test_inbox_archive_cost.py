"""Undecided reads do not hydrate history; compare full responses with the original Office path."""
from datetime import timedelta

import pytest
from dashboard.console.inbox import feed
from inbox_feed_kit import page_view
from sqlalchemy import update
from test_console_queue_cost import NOW, _card, reads
from test_inbox_dispatch import add
from test_inbox_undecided import message
from vera_shared.db.models_room import RoomTaskEventRow, RoomTaskRow
from vera_shared.voice_help.policy import AGENT, help_task_id

pytestmark = pytest.mark.asyncio


async def _compare(monkeypatch, **kwargs):
    async def page():
        with reads() as cost:
            result = await feed.inbox("", "undecided", kwargs.get("q", ""), kwargs.get("before", ""),
                                      project=kwargs.get("project", ""), area=kwargs.get("area", ""),
                                      oldest=kwargs.get("oldest", False), cards=kwargs.get("cards", False))
        return page_view(result), cost

    current, cost = await page()
    office = feed._office

    async def previous(*args, **kw):
        return await office(*args, **{**kw, "undecided_only": False})

    with monkeypatch.context() as patch:
        patch.setattr(feed, "_office", previous)
        baseline, original = await page()
    assert current == baseline
    assert cost["queries"] <= original["queries"]
    return current, cost


async def test_daily_summary_with_old_archive(sqlite_db, monkeypatch):
    monkeypatch.setattr(feed, "utc_naive_now", lambda: NOW)
    await add(sqlite_db, *(_card(f"open-{i}", "open", timedelta(hours=2), project="muai") for i in range(40)),
              *(_card(f"closed-{i}", "done", timedelta(days=4, minutes=i), project="muai") for i in range(500)))
    result, cost = await _compare(monkeypatch)
    assert cost["cards"] == 40 and cost["queries"] <= 28
    assert result["counts"]["open"] == 40 and not result["restricted_work"]


async def test_old_rows_stop_affecting_summary_only_after_all_signals(sqlite_db, monkeypatch):
    monkeypatch.setattr(feed, "utc_naive_now", lambda: NOW)
    day = timedelta(days=1)
    await add(sqlite_db,
              _card("SIN-7", "done", day * 6, updated_at=NOW),
              _card("first", "done", day * 5, updated_at=NOW - timedelta(minutes=1)),
              _card("later", "done", day * 2, updated_at=NOW - timedelta(minutes=2)),
              *(_card(f"archive-{i}", "done", day * 4, updated_at=NOW - timedelta(hours=1)) for i in range(200)))
    original = feed.area_of
    calls = []

    def counted(row, rules):
        calls.append(row.task_id)
        return original(row, rules)

    monkeypatch.setattr(feed, "area_of", counted)
    page, _ = await _compare(monkeypatch)
    assert page["restricted_work"]
    assert ("office", 0, (NOW - day * 2).isoformat() + "Z") in page["sources"]
    # The comparison above runs both the summary and the original full archive path.
    assert calls.count("archive-0") == 1
    assert calls.count("later") == 2


async def test_filters_and_archive_boundary(sqlite_db, monkeypatch):
    monkeypatch.setattr(feed, "utc_naive_now", lambda: NOW)
    day = timedelta(days=1)
    await add(sqlite_db, *(_card(f"new-{i}", "done", timedelta(minutes=i), project="other") for i in range(501)),
              _card("old", "cancelled", day, project="muai"),
              _card("older", "done", day + timedelta(microseconds=1), project="muai"),
              _card("vera-inbox-100", "done", day, project="muai"),
              _card("siN-1", "done", day, project="muai"),
              _card("ſIN-2", "done", day, project="muai"),
              _card("folder", "done", day, project="muai", paths=["D:/src/SintOS/a"]),
              _card("host", "done", day, project="muai", refs=[{"ref": "https://gitlab.example.org/p"}]),
              _card("active", "open", day, project="itstep"))
    for kw in ({}, {"project": "muai"}, {"area": "work"}, {"area": "personal"},
               {"project": "muai", "cards": True}, {"project": "other", "cards": True}):
        result, cost = await _compare(monkeypatch, **kw)
        assert cost["cards"] == 1
        if kw.get("project") == "muai":
            assert result["restricted_work"]
            assert ("office", 1, (NOW - day).isoformat() + "Z") in result["sources"]
            assert result["counts"]["action"] == int(kw.get("cards", False))
    monkeypatch.setenv("CONSOLE_WORK_PROJECTS", "muai")
    await _compare(monkeypatch, project="muai")


async def test_undelivered_results_use_closing_event_and_room(sqlite_db, monkeypatch):
    monkeypatch.setenv("VOICE_HELP_ROOM", "voice-test")
    key = help_task_id("pending")
    async with sqlite_db() as db:
        for room in ("voice-test", "other"):
            db.add(_card(key, "done", timedelta(days=4), room=room, created_by=AGENT,
                         refs=[{"kind": "voice_command", "ref": "pending"}]))
            db.add(RoomTaskEventRow(room=room, task_id=key, kind="done", at=NOW - timedelta(days=1)))
    for now, expected in ((NOW, 1), (NOW + timedelta(microseconds=1), 0)):
        monkeypatch.setattr(feed, "utc_naive_now", lambda now=now: now)
        page, cost = await _compare(monkeypatch)
        assert page["counts"]["waiting"] == expected
        assert cost["cards"] == expected


async def test_message_search_and_cursor(sqlite_db, monkeypatch):
    monkeypatch.setattr(feed, "utc_naive_now", lambda: NOW)
    for number in range(1, 37):
        await add(sqlite_db, *message(number, at=NOW))
    await add(sqlite_db, _card("vera-inbox-1", "done", timedelta(days=4)))
    page, _ = await _compare(monkeypatch)
    assert page["next"]
    await _compare(monkeypatch, before=page["next"])
    await _compare(monkeypatch, oldest=True, q="private")
    await _compare(monkeypatch, q="#12")


@pytest.mark.parametrize("change_fields", [
    {"status": "open"}, {"status": "cancelled"},
    {"project": "new", "refs": [{"kind": "voice_command", "ref": "race"}, {"kind": "jira", "ref": "SYN-1"}]},
    {"created_by": "another"}, {"refs": []},
])
async def test_delivery_changes_between_reads(sqlite_db, monkeypatch, change_fields):
    monkeypatch.setenv("VOICE_HELP_ROOM", "voice-test")
    monkeypatch.setattr(feed, "utc_naive_now", lambda: NOW)
    key = help_task_id("race")
    await add(sqlite_db, _card(key, "done", timedelta(hours=1), room="voice-test", created_by=AGENT,
                               refs=[{"kind": "voice_command", "ref": "race"}]),
              RoomTaskEventRow(room="voice-test", task_id=key, kind="done", at=NOW))
    hydrate = feed.tasks_repo.tasks_by_keys

    async def change(db, keys):
        assert keys == [("voice-test", key)]
        await db.execute(update(RoomTaskRow).where(RoomTaskRow.task_id == key).values(**change_fields))
        return await hydrate(db, keys)

    with monkeypatch.context() as patch:
        patch.setattr(feed.tasks_repo, "tasks_by_keys", change)
        first = page_view(await feed.inbox("", "undecided", "", "", cards=True))
    second = page_view(await feed.inbox("", "undecided", "", "", cards=True))
    assert first == second
    assert first["counts"]["open"] == int(change_fields.get("status") == "open")
    assert first["counts"]["action"] == 1 and not first["counts"]["waiting"]


async def test_archive_link_and_visibility_after_rule_change(sqlite_db, monkeypatch):
    monkeypatch.setattr(feed, "utc_naive_now", lambda: NOW)
    key = "linked-task"
    await add(sqlite_db, *message(1, task=key, at=NOW),
              _card(key, "done", timedelta(days=4), project="synthetic", title="linked title"))
    initial = await feed.inbox("", "undecided", "", "", cards=False)
    assert not initial["restricted_work"]
    linked = await feed.inbox("", "history", "#1", "", cards=False)
    assert linked["items"][0]["task"]["title"] == "linked title"
    archive = await feed.inbox("office", "action", "linked title", "")
    assert [item["task"]["task_id"] for item in archive["items"]] == [key]
    monkeypatch.setenv("CONSOLE_WORK_PROJECTS", "synthetic")
    restricted = await feed.inbox("", "undecided", "", "", cards=False)
    assert restricted["restricted_work"]
    assert not (await feed.inbox("office", "action", "linked title", ""))["items"]


async def test_desk_brief_equals_the_full_page_and_costs_less(sqlite_db, monkeypatch):
    monkeypatch.setattr(feed, "utc_naive_now", lambda: NOW)
    for number in range(1, 37):
        await add(sqlite_db, *message(number, at=NOW))
    await add(sqlite_db, _card("vera-inbox-1", "done", timedelta(days=4)),
              *(_card(f"open-{i}", "open", timedelta(hours=2), project="muai") for i in range(40)))
    with reads() as page_cost:
        full = await feed.inbox("", "undecided", "", "", cards=False)
    with reads() as cost:
        brief = await feed.undecided_brief()
    assert brief["counts"] == {key: full["counts"][key] for key in brief["counts"]}
    assert brief["counts"]["undecided"] == 35 and len(brief["items"]) == feed.PAGE
    assert brief["items"] == [{key: item[key] for key in feed.BRIEF} for item in full["items"]]
    assert (brief["undecided_more"], brief["sla"]) == (full["undecided_more"], full["sla"])
    # Открытые карточки читаются один раз: по ним видно, что сообщение уже в работе.
    assert cost["cards"] == 41 < page_cost["cards"] and cost["queries"] < page_cost["queries"] / 2
