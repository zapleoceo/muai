"""Synthetic examples for all output transports. No calls to providers."""
from __future__ import annotations

import pytest
from vera_shared.outgoing_format import (
    chart,
    email_parts,
    link_fields,
    link_parts,
    render,
    require_linkless,
)

URL = "https://example.org/one_(two)?a=%2B&b=6#ref"
LINK = f"[Данные за июнь]({URL})"
HEAD = "Счёт 17.50, 3 < 4 & 7 > 2, AI не изменён."


@pytest.mark.parametrize("channel", ["telegram_bot", "telegram_user", "email", "dashboard"])
def test_html_transports_preserve_facts_and_link(channel: str) -> None:
    source = f"{HEAD}\n{LINK}."
    html = render(source, channel=channel, markup="html")
    assert "17.50, 3 &lt; 4 &amp; 7 &gt; 2" in html
    assert '<a href="https://example.org/one_(two)?a=%2B&amp;b=6#ref">Данные за июнь</a>.' in html
    assert ("<br>" in html) == (channel in {"email", "dashboard"})
    assert link_fields(html) == link_fields(source) == [{"label": "Данные за июнь", "url": URL}]
    assert html == render(html, channel=channel, markup="html")


@pytest.mark.parametrize("channel", ["telegram_bot", "telegram_user", "github", "dashboard"])
def test_markdown_links_preserve_targets(channel: str) -> None:
    assert render(LINK, channel=channel, markup="markdown") == LINK
    rendered = render(f'<a href="{URL}">Сравнение</a>', channel=channel, markup="markdown")
    assert rendered == f"[Сравнение]({URL})"
    assert render(rendered, channel=channel, markup="markdown") == rendered


@pytest.mark.parametrize("channel", ["whatsapp", "zalo", "threads", "instagram", "plain"])
@pytest.mark.parametrize("markup", ["plain", "html", "markdown"])
def test_attachment_required_for_text_channels(channel: str, markup: str) -> None:
    source = f"{HEAD}\n{LINK} и [Данные за июнь](https://example.org/daily)."
    output = render(source, channel=channel, markup=markup)
    assert output == f"{HEAD}\nДанные за июнь и Данные за июнь."
    assert link_parts(source) == [(HEAD + "\n", None), ("Данные за июнь", URL), (" и ", None),
                                  ("Данные за июнь", "https://example.org/daily"), (".", None)]
    assert render(output, channel=channel, markup=markup) == output
    with pytest.raises(ValueError, match="вложением"):
        require_linkless(source)
    require_linkless(output)


def test_raw_links_get_labels_and_keep_sentence_punctuation() -> None:
    source = f"Отчёт за июнь: {URL}.\n(https://example.org)."
    assert render(source, channel="github", markup="markdown") == (
        f"[Отчёт за июнь]({URL}).\n([Открыть материал](https://example.org)).")
    assert link_fields("https://docs.google.com/spreadsheets/d/1")[0]["label"] == "Таблица"
    assert link_fields("https://my.zapleo.com/#task:main:sample")[0]["label"] == "Карточка Офиса"
    assert link_fields("https://github.com/example/repo/pull/3")[0]["label"] == "Изменения в коде"
    assert link_fields(f"[{URL}]({URL})") == [{"label": "Открыть материал", "url": URL}]


@pytest.mark.parametrize("text", ["«www.example.com»", "“https://example.com”", "> https://example.com",
                                  "\x60send('https://example.com')\x60", "\x60\x60\x60\nhttps://example.com\n\x60\x60\x60"])
def test_literal_text_is_not_rewritten_or_sent_by_linkless_sender(text: str) -> None:
    assert render(text, channel="whatsapp") == text
    assert link_fields(text) == []
    with pytest.raises(ValueError):
        require_linkless(text)


def test_telegram_markup_and_literal_text_survive() -> None:
    html = ('<blockquote expandable>Две строки\n<tg-spoiler>Точно 42</tg-spoiler></blockquote>'
            '<pre><code class="language-python">if x &lt; 1: show("https://example.com")</code></pre>')
    assert render(html, channel="telegram_bot", markup="html") == html
    for channel in ("telegram_user", "telegram_bot"):
        raw = f"AI <b>4</b> & A < B\n{LINK}"
        assert render(raw, channel=channel, markup="markdown") == raw
        with pytest.raises(ValueError, match="HTTPS"):
            render("Файл: http://example.com", channel=channel, markup="markdown")


def test_whatsapp_style_only_outside_quotes_and_code() -> None:
    raw = "**Итог**\n- тесты 5/5\n* <b>Ещё не выпущено</b>\n«**дословно**»\n\x60x ** 2\x60"
    expected = "*Итог*\n• тесты 5/5\n• *Ещё не выпущено*\n«**дословно**»\n\x60x ** 2\x60"
    assert render(raw, channel="whatsapp") == expected
    assert render(expected, channel="whatsapp") == expected


def test_email_preserves_visible_facts_and_escapes_markup() -> None:
    source = f"**Важно**\n{HEAD}\n> цитата\n<img src=x onerror=bad()>\n{LINK}"
    mail = email_parts(source)
    assert mail["plain"] == f"Важно\n{HEAD}\n> цитата\n<img src=x onerror=bad()>\nДанные за июнь"
    assert "<img" not in mail["html"]
    assert "<b>Важно</b><br>" in mail["html"]
    assert email_parts(mail["html"]) == mail


@pytest.mark.parametrize("source", ['<a href="javascript:bad()">Данные</a>',
                                    "[Данные](data:text/html,body)", "[Вход](https://me@example.com)",
                                    "[Файл](file:///a.txt)", "[Отчёт](https://example.com/\\test)"])
def test_unsafe_targets_never_become_links(source: str) -> None:
    with pytest.raises(ValueError):
        email_parts(source)


@pytest.mark.parametrize("channel", ["email", "dashboard"])
def test_html_chart_is_responsive_and_escapes_untrusted_labels(channel: str) -> None:
    result = chart([("<img>", -2.5), ("Пока нет", 0), ("Оплачено", 5)], channel=channel, markup="html")
    assert result.startswith("<table") and 'width="100%"' in result and "max-width" in result
    assert "<img>" not in result and "&lt;img&gt;" in result
    assert 'width="50.000%"' in result and 'width="100.000%"' in result
    assert 'align="right"' in result and 'align="left"' in result
    assert ">-2.5</td>" in result and ">0</td>" in result and ">5</td>" in result
    assert "█" not in result and "·" not in result


def test_chart_keeps_zero_sign_and_exact_values() -> None:
    assert chart([], channel="email", markup="html") == ""
    assert "█" not in chart([("Ноль", 0)], channel="whatsapp")
    first, second = chart([("Расход", -1), ("Доход", 2)], channel="plain").splitlines()
    assert first.startswith("Расход") and first.endswith("-1") and "█│" in first
    assert second.endswith("2") and "│█" in second and second.count("█") == 2 * first.count("█")
    assert "&lt;x&gt;  <code>" in chart([("<x>", 0.001)], channel="telegram_bot", markup="html")


@pytest.mark.parametrize("row", [("\n", 0), ("", 0), ("A", float("nan")), ("B", float("inf")), ("C", True)])
def test_invalid_chart_data(row: tuple[str, float]) -> None:
    with pytest.raises(ValueError):
        chart([row], channel="dashboard")


def test_html_link_preserves_query_keys_and_numeric_label() -> None:
    target = "https://example.org/?a=1&copy=2&not=3"
    source = f'<a href="{target}">42</a>'
    result = email_parts(source)
    assert "42" in result["plain"]
    assert link_fields(result["html"]) == [{"label": result["plain"], "url": target}]
    assert email_parts(result["html"]) == result


def test_markdown_label_cannot_inject_link() -> None:
    label = "[Нажми](javascript:bad()) <img>"
    safe = chart([(label, 1)], channel="github", markup="markdown")
    assert "<img>" not in safe and "](" not in safe
    with pytest.raises(ValueError, match="ссылки"):
        chart([(label, 1)], channel="telegram_user", markup="markdown")
