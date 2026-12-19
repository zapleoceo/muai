"""Правки связей и журнал в дашборде: доступ, защита от чужих сайтов, перевод ошибок,
экранирование журнала, структура новой темы и графа."""
from __future__ import annotations

import base64
import os
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

os.environ.setdefault("TOKEN_SECRET", base64.urlsafe_b64encode(b"0" * 32).decode())
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "1:test")
os.environ.setdefault("OWNER_TELEGRAM_ID", "169510539")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")

import pytest  # noqa: E402
from dashboard.app import app  # noqa: E402
from dashboard.auth import COOKIE_NAME  # noqa: E402
from dashboard.journal_view import describe_entry, entry_html  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from vera_shared.journal.undo import UndoRefused  # noqa: E402

client = TestClient(app)
SAME_ORIGIN = {"Sec-Fetch-Site": "same-origin"}


def _cookie() -> dict[str, str]:
    from dashboard.auth_routes import _set_session_cookie
    from starlette.responses import Response
    resp = Response()
    _set_session_cookie(resp)
    return {COOKIE_NAME: resp.headers["set-cookie"].split(";")[0].split("=", 1)[1]}


class TestAccess:
    @pytest.mark.parametrize("url,body", [
        ("/api/journal/undo", {"audit_ids": [1]})])
    def test_edits_need_the_owner(self, url, body):
        assert client.post(url, json=body, headers=SAME_ORIGIN).status_code == 401





    def test_journal_page_needs_the_owner(self):
        assert client.get("/journal", follow_redirects=False).status_code in (303, 401, 403)


class TestEdits:




    def test_undo_runs_each_entry_and_reports_a_refusal(self):
        undo = AsyncMock(side_effect=[{"ok": True}, UndoRefused("already undone")])
        with patch("dashboard.connection_routes.undo_entry", undo):
            r = client.post("/api/journal/undo", json={"audit_ids": [3, 4]},
                            cookies=_cookie(), headers=SAME_ORIGIN)
        assert r.status_code == 409
        assert r.json()["undone"] == [3] and "already undone" in r.json()["error"]
        assert [c.args[1] for c in undo.await_args_list] == [3, 4]
        assert all(c.kwargs["force"] is False for c in undo.await_args_list)


def _row(**kw):
    base = {"id": 9, "client": "dashboard", "tool": "relationship_retire", "args": {}, "status": "applied",
                "target_kind": "relationship", "target_id": 7, "undo_of": None,
                "created_at": datetime(2026, 10, 4, 12, 0),
                "before": {"subject_entity_id": 1, "object_entity_id": 2, "predicate": "spouse_of",
                        "is_current": True}, "after": None}
    return SimpleNamespace(**{**base, **kw})


class TestJournalView:
    def test_entry_names_the_pair_and_offers_undo(self):
        html = entry_html(_row(), {1: "Дима", 2: "Ли"})
        assert "Связь погашена: Дима — супруг(а) — Ли" in html
        assert 'data-undo="9"' in html and "дашборд" in html

    def test_names_from_the_database_are_escaped(self):
        html = entry_html(_row(), {1: "<script>alert(1)</script>", 2: '"><img src=x>'})
        assert "<script>alert" not in html and "<img" not in html and "&lt;script&gt;" in html

    def test_undone_and_undo_entries_have_no_button(self):
        assert "data-undo" not in entry_html(_row(status="undone"), {})
        assert "data-undo" not in entry_html(_row(undo_of=3, tool="undo"), {})
        assert "Откат записи №3" in describe_entry(_row(undo_of=3), {})

    def test_suppression_entry_reads_as_a_sentence(self):
        row = _row(target_kind="suppression", tool="connection_suppress", before=None,
                   after={"entity_a": 1, "entity_b": 2})
        assert describe_entry(row, {1: "А", 2: "Б"}) == "«Работает с» отвергнуто: А — Б"



UI = Path(__file__).resolve().parents[2] / "services" / "dashboard" / "src" / "dashboard"


class TestDesignSystemStructure:
    def test_assets_are_served_with_a_forever_cache(self):
        from dashboard.ui.theme import CSS_URL, JS_URL
        css, js = client.get(CSS_URL), client.get(JS_URL)
        assert css.status_code == js.status_code == 200
        assert "immutable" in css.headers["cache-control"]
        assert "prefers-reduced-motion" in css.text and "dialog.dlg" in css.text
        assert "window.VeraUI" in js.text




    def test_new_modules_stay_small(self):
        names = ["ui/css_base.py", "ui/css_controls.py", "ui/css_pages.py", "ui/js_core.py",
                 "journal_view.py"]
        for name in names:
            assert len((UI / name).read_text(encoding="utf-8").splitlines()) <= 200, name
