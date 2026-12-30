"""One look for the bot's messages: title, fields, quote, the owner's time, one message at most."""
from __future__ import annotations

import re
from datetime import UTC, datetime
from html import unescape
from pathlib import Path

import bot_telegram
from bot_telegram.duet_approval import direct_notice_html, preview_html
from bot_telegram.message_style import Quote, card, clock, link, moment, with_title
from bot_telegram.office_links import numbered_message
from bot_telegram.react_notify import urgent_html
from vera_shared.db.duet_pending import Pending
from vera_shared.telegram_react import settings
from vera_shared.telegram_react.match import Incoming
from vera_shared.telegram_text import MAX_UNITS, clip, utf16_len

EVENING_UTC = datetime(2026, 12, 23, 19, 6)


def _visible(html: str) -> str:
    return unescape(re.sub(r"<[^>]+>", "", html))


def _item(**changes) -> Pending:
    values = {"id": "a", "client_id": "c", "grant_family": "g", "chat_id": -22, "chat_title": "Анна <b>",
              "reply_to": None, "text": "Привет & <i>пока</i>", "payload_hash": "", "status": "pending",
              "expires_at": EVENING_UTC, "notice_message_id": None, "message_id": None,
              "created_at": EVENING_UTC}
    return Pending(**(values | changes))


def test_time_is_the_owners_not_utc():
    assert clock(EVENING_UTC) == "02:06" and moment(EVENING_UTC) == "24.12 02:06"
    assert clock(EVENING_UTC.replace(tzinfo=UTC)) == "02:06"


def test_approval_preview_quotes_the_exact_text():
    assert preview_html(_item()) == (
        "<b>Claude Duet просит отправить от твоего имени</b>\n"
        "Кому — Анна &lt;b&gt;\n\n"
        "<blockquote>Привет &amp; &lt;i&gt;пока&lt;/i&gt;</blockquote>\n"
        "Кнопки действуют до 02:06.")


def test_direct_notice_has_the_owners_time_and_the_reply():
    html = direct_notice_html(_item(reply_to=7))
    assert "\nВ ответ на сообщение — 7\nКогда — 24.12 02:06\n\nНачало текста\n<blockquote>" in html


def test_longest_approval_text_is_shown_whole():
    text = "😀" * 1750
    html = preview_html(_item(text=text, chat_title="😀" * 256, reply_to=2_147_483_647))
    assert text in html and utf16_len(_visible(html)) <= MAX_UNITS


def test_only_quotes_are_cut_to_fit_one_message():
    html = card("Заголовок", [("Чат", None)], ["Пояснение", Quote("&" * 9000, "Текст"), Quote("ещё")],
                note="Итог.")
    visible = _visible(html)
    assert utf16_len(visible) <= MAX_UNITS and visible.endswith("\nИтог.")
    assert "Чат — не указано" in visible and "Пояснение" in visible and "&…" in visible
    assert html.count("<blockquote>") == html.count("</blockquote>") == 1


def test_clip_never_splits_an_emoji():
    assert clip("😀😀", 4) == "😀😀" and clip("😀😀", 3) == "😀…" and clip("😀😀", 2) == "…"
    assert clip("abc", 0) == ""


def test_urgent_notice_keeps_the_lines_the_inbox_recognises():
    item = Incoming(**({name: None for name in Incoming.__dataclass_fields__}
                       | {"sender_name": "Анна", "text": "Позвони срочно"}))
    heading, _, rest = _visible(urgent_html(item, None)).partition("\n")
    assert heading == settings.URGENT_TITLE and rest.startswith("От кого — Анна\n")
    assert "\nВариант ответа\n" in rest and rest.endswith("\nСобеседнику ничего не отправлено.")


def test_bold_title_leaves_the_visible_text_alone():
    body = "✅ Готово <1>\nСделано & проверено"
    assert _visible(with_title(body)) == body and with_title(body).startswith("<b>✅ Готово &lt;1&gt;</b>\n")
    assert with_title("одна строка") == "одна строка"
    html, _, visible = numbered_message(body, "main", "t", 5, "https://example.com/?a=1&b=2")
    assert _visible(html) == visible
    assert link("a<b", 'https://e.com/"') == '<a href="https://e.com/&quot;">a&lt;b</a>'


def test_only_authored_links_are_clickable_and_the_footer_keeps_its_own_destinations():
    body = "✅ 📎 <b> [отчёт <2>](https://example.org/a) и [итоги](https://example.org/b?x=1&y=2)."
    original = "https://t.me/c/123/999"
    html, plain, visible = numbered_message(body, "main", "t", 7, original, authored=True)
    assert _visible(html) == visible == "✅ 📎 <b> отчёт <2> и итоги.\n\n№7 · Исходное сообщение"
    assert "&lt;b&gt;" in html and "отчёт &lt;2&gt;" in html and "<b>" not in html
    assert html.count("<a ") == 4 and "a) и" not in html and "?x=1&amp;y=2" in html
    assert "example.org" not in plain and original in plain and "#task:main:t" in plain
    assert f'<a href="{original}">Исходное сообщение</a>' in html
    other, _, shown = numbered_message(body, "main", "t", 7, original)
    assert other.count("<a ") == 2 and shown.startswith(body)


def test_no_code_blocks_or_utc_in_messages():
    for path in Path(bot_telegram.__file__).parent.glob("*.py"):
        source = path.read_text(encoding="utf-8")
        assert "<pre>" not in source and "<code>" not in source and "%H:%M UTC" not in source, path.name
