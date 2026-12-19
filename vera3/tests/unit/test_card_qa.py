"""Правки по живому QA: журнал без «#None», карточка без лишних запросов, один «Разорвать» на
связь, единые даты и значки, подписи дублей, строки-карточки на телефоне."""
from __future__ import annotations

import base64
import os
from datetime import datetime
from types import SimpleNamespace

os.environ.setdefault("TOKEN_SECRET", base64.urlsafe_b64encode(b"0" * 32).decode())
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "1:test")
os.environ.setdefault("OWNER_TELEGRAM_ID", "169510539")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")

from dashboard.app import app  # noqa: E402
from dashboard.auth import COOKIE_NAME  # noqa: E402
from dashboard.event_text import parse_content  # noqa: E402
from dashboard.event_view import header_pairs  # noqa: E402
from dashboard.journal_view import describe_entry, relationship_ids  # noqa: E402
from dashboard.ui.icons import source_icon  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from vera_shared.graph.panel_events import SNIPPET_CHARS, snippet  # noqa: E402

client = TestClient(app)


def _cookie() -> dict[str, str]:
    from dashboard.auth_routes import _set_session_cookie
    from starlette.responses import Response
    resp = Response()
    _set_session_cookie(resp)
    return {COOKIE_NAME: resp.headers["set-cookie"].split(";")[0].split("=", 1)[1]}


def _row(**kw):
    base = {"id": 1, "client": "sql", "tool": "relationship_retire", "args": {}, "status": "applied",
            "target_kind": "relationship", "target_id": 7, "undo_of": None,
            "created_at": datetime(2026, 10, 4), "before": None, "after": None}
    return SimpleNamespace(**{**base, **kw})


class TestJournalNeverShowsNone:
    def test_entry_without_snapshot_uses_the_relationship_row(self):
        row = _row(args={"relationship_id": 7})
        assert relationship_ids([row]) == [7]
        text = describe_entry(row, {1: "Анна", 2: "Дима"}, {7: (1, "boss_of", 2)})
        assert text == "Связь погашена: Анна — начальник — Дима"

    def test_args_with_subject_and_object_are_enough(self):
        row = _row(tool="relationship_set", args={"subject_id": 1, "object_id": 2, "predicate": "friend_of"})
        assert relationship_ids([row]) == []
        assert "Анна — дружит с — Дима" in describe_entry(row, {1: "Анна", 2: "Дима"})

    def test_unresolvable_entry_names_the_record_not_none(self):
        text = describe_entry(_row(), {}, {})
        assert "None" not in text and "#" not in text and "запись №7" in text

    def test_unknown_person_id_is_not_hash_none(self):
        row = _row(args={"subject_id": 5, "object_id": 6, "predicate": "friend_of"})
        text = describe_entry(row, {}, {})
        assert "None" not in text and "человек №5" in text




def test_snippet_ends_with_an_ellipsis_when_cut():
    long = "слово " * 100
    out = snippet("Author: X\n---\n" + long)
    assert out.endswith("…") and len(out) <= SNIPPET_CHARS
    assert snippet("Author: X\n---\nкоротко") == "коротко"




class TestConsistency:
    def test_one_russian_date_format_for_the_whole_dashboard(self):
        from dashboard.ui.tz import TZ_SCRIPT
        assert "'мая'" in TZ_SCRIPT and "'сегодня'" in TZ_SCRIPT and "window.__fmtDate" in TZ_SCRIPT
        assert "'Jan'" not in TZ_SCRIPT

    def test_icons_are_svg_and_unknown_source_has_a_fallback(self):
        for key in ("telegram", "gmail", "vera_memory", "unknown-x"):
            assert source_icon(key).startswith("<svg") and "<circle" in source_icon("unknown-x")


    def test_mobile_events_are_stacked_cards_with_text_first(self):
        from dashboard.ui.theme import VERA_CSS
        assert 'grid-template-areas:"text text text text" "src who time st"' in VERA_CSS
        assert "table.data thead{display:none}" in VERA_CSS and "min-height:44px" in VERA_CSS


class TestEventPageHeader:
    def test_who_is_not_repeated_next_to_from(self):
        parsed = parse_content("From: Анна <a@x.example>\nTo: Я <me@x.example>\n---\nтекст")
        labels = [k for k, _ in header_pairs(parsed, "Анна", {})]
        assert "Кто" not in labels and "От" in labels


    def test_names_from_the_database_are_escaped(self):
        parsed = parse_content("From: <script>x</script> <a@x.example>\n---\nтекст")
        assert "<script>" not in dict(header_pairs(parsed, "", {}))["От"]


