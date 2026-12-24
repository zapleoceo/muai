"""Правки по живому QA: обрезка подписи события, единые даты и значки."""
from __future__ import annotations

import base64
import os

os.environ.setdefault("TOKEN_SECRET", base64.urlsafe_b64encode(b"0" * 32).decode())
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "1:test")
os.environ.setdefault("OWNER_TELEGRAM_ID", "169510539")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")

from dashboard.ui.icons import source_icon  # noqa: E402
from vera_shared.graph.panel_events import SNIPPET_CHARS, snippet  # noqa: E402


def test_snippet_ends_with_an_ellipsis_when_cut():
    long = "слово " * 100
    out = snippet("Author: X\n---\n" + long)
    assert out.endswith("…") and len(out) <= SNIPPET_CHARS
    assert snippet("Author: X\n---\nкоротко") == "коротко"


class TestConsistency:
    def test_one_russian_date_format_for_the_whole_dashboard(self):
        from dashboard.ui.tz import TZ_SCRIPT
        assert "'мая'" in TZ_SCRIPT and "'сегодня'" in TZ_SCRIPT
        assert "'Jan'" not in TZ_SCRIPT

    def test_icons_are_svg_and_unknown_source_has_a_fallback(self):
        for key in ("telegram", "gmail", "vera_memory", "unknown-x"):
            assert source_icon(key).startswith("<svg") and "<circle" in source_icon("unknown-x")
