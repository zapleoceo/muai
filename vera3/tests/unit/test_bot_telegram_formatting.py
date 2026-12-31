"""Тесты форматирования Telegram-ответов — без aiogram (см. formatting.py)."""
from __future__ import annotations

import os
import sys
from html import unescape

sys.path.insert(0, os.path.join(
    os.path.dirname(__file__), "..", "..",
    "services", "bot-telegram", "src"))

from bot_telegram.formatting import (  # noqa: E402
    TELEGRAM_MAX_CHARS,
    format_error,
    format_reply,
    plain_fallback,
)


class TestFormatReplyEscaping:
    def test_incident_2026_07_03_email_header_does_not_break(self):
        # Точное воспроизведение: LLM процитировал заголовок письма с email
        # в угловых скобках — раньше это ломало отправку в Telegram.
        raw = 'Пришло письмо From: IT Step <no-reply@itstep.org> с отчётом.'
        result = format_reply(raw, "cerebras", 0.0, 15, 9)
        assert "<no-reply@itstep.org>" not in result
        assert "&lt;no-reply@itstep.org&gt;" in result

    def test_angle_brackets_escaped(self):
        result = format_reply("текст <script>alert(1)</script>", "p", 0.0, 1, 0)
        assert "<script>" not in result
        assert "&lt;script&gt;" in result

    def test_ampersand_escaped(self):
        result = format_reply("Tom & Jerry", "p", 0.0, 1, 0)
        assert "Tom &amp; Jerry" in result

    def test_provider_escaped_too(self):
        result = format_reply("ok", "prov<x>", 0.0, 1, 0)
        assert "<x>" not in result

    def test_no_service_footer(self):
        result = format_reply("ok", "cerebras", 0.001, 5, 2)
        assert result == "ok"


class TestFormatReplyContent:
    def test_empty_answer_placeholder(self):
        result = format_reply("", "p", 0.0, 0, 0)
        assert "(пустой ответ)" in result

    def test_none_provider_needs_no_placeholder(self):
        result = format_reply("ok", None, 0.0, 1, 0)
        assert result == "ok"

    def test_cost_and_counts_only_in_diagnostics(self, caplog):
        with caplog.at_level("DEBUG", logger="bot_telegram.formatting"):
            result = format_reply("synthetic answer", "cerebras", 0.1234, 15, 9)
        assert result == "synthetic answer" and result not in caplog.text
        assert "provider='cerebras' cost_usd=0.1234 results=15 history=9" in caplog.text


class TestFormatReplyLength:
    def test_never_exceeds_telegram_limit(self):
        long_answer = "а" * 10_000
        result = format_reply(long_answer, "cerebras", 0.0, 1, 0)
        assert len(result) <= TELEGRAM_MAX_CHARS

    def test_short_answer_not_truncated(self):
        result = format_reply("короткий ответ", "p", 0.0, 1, 0)
        assert "короткий ответ" in result
        assert "…" not in result

    def test_truncation_marker_present_for_long(self):
        result = format_reply("а" * 10_000, "cerebras", 0.0, 1, 0)
        assert "…" in result

    def test_escaping_before_truncation_stays_within_limit(self):
        # Telegram counts visible characters after resolving complete entities.
        result = format_reply("<" * 5000, "cerebras", 0.0, 1, 0)
        assert len(unescape(result)) == TELEGRAM_MAX_CHARS
        # И не должно быть "разорванной" сущности вроде "&l" на границе среза
        assert "&l…" not in result and "&lt…" not in result


class TestPlainFallback:
    def test_no_html_tags_in_output(self):
        raw = "текст <b>с тегами</b> & амперсандом"
        assert plain_fallback(format_reply(raw, "cerebras", 0, 1, 0)) == (raw, {})

    def test_truncation_never_splits_link_targets_or_exposes_urls(self):
        target = "https://example.org/doc/(plan)?a=1&b=2"
        body = f"📎 [План]({target}) " + "я" * 9000 + f"[Итог]({target})"
        html = format_reply(body, "p", 0, 0, 0)
        text, options = plain_fallback(html)
        assert html.count("<a ") == html.count("</a>") == 1
        assert text.endswith("…") and "https:" not in text
        assert len(text.encode("utf-16-le")) <= 2 * TELEGRAM_MAX_CHARS
        assert options == {"entities": [{"type": "text_link", "offset": 3, "length": 4, "url": target}]}

    def test_link_at_cutoff_is_atomic(self):
        text, options = plain_fallback(format_reply("x" * 4093 + "[план](https://example.org)", None, 0, 0, 0))
        assert text == "x" * 4093 + "…" and not options

    def test_empty_answer(self):
        assert plain_fallback(format_reply("", "p", 0, 0, 0)) == ("(пустой ответ)", {})


class TestFormatError:
    def test_contains_exception_message(self):
        result = format_error(ValueError("boom"))
        assert "boom" in result
        assert result.startswith("⚠ Ошибка:")

    def test_truncated_to_4000(self):
        result = format_error(ValueError("x" * 10_000))
        assert len(result) <= 4000

    def test_no_html_wrapping(self):
        # format_error всегда шлётся с parse_mode=None у вызывающего —
        # сама функция не обязана экранировать, но не должна добавлять теги
        result = format_error(ValueError("<tag>"))
        assert result.count("<") == 1  # только из текста исключения
