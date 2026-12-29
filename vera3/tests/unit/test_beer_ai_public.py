"""Reply previews must never stand in for the publication being researched."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "beer_ai_public.py"
_SPEC = importlib.util.spec_from_file_location("beer_ai_public", _SCRIPT)
assert _SPEC is not None and _SPEC.loader is not None
public = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(public)


def test_body_excludes_reply_and_sums_displayed_reactions() -> None:
    page = '''<div data-post="imatrofAI/3304">
    <div class="tgme_widget_message_text js-message_reply_text">Old story</div>
    <div class="tgme_widget_message_text js-message_text">New <b>update</b><br/>
    A &amp; B</div><span class="tgme_widget_message_views">3.54K</span>
    <span class="tgme_reaction"><i><b>🔥</b></i>35</span>
    <span class="tgme_reaction"><i><b>❤</b></i>5</span></div>'''
    row = public.parse_public_posts(page)["3304"]
    assert row == {"text": "New update\n\n    A & B", "views_display": "3.54K",
                   "reactions": 40}


def test_missing_counters_and_media_only_are_unknown() -> None:
    rows = public.parse_public_posts(
        '<div data-post="imatrofAI/1"><video></video></div>'
        '<div data-post="imatrofAI/2"><div class="js-message_text">Two</div></div>'
    )
    assert rows["1"] == {"text": "", "views_display": None, "reactions": None}
    assert rows["2"]["text"] == "Two"


def test_duplicate_post_rejected() -> None:
    with pytest.raises(ValueError, match="Duplicate"):
        public.parse_public_posts('<div data-post="c/1"></div><div data-post="c/1">')


def test_unknown_reaction_format_rejected() -> None:
    with pytest.raises(ValueError, match="reaction count"):
        public.parse_public_posts(
            '<div data-post="c/1"><span class="tgme_reaction">1.2K</span></div>'
        )
