"""Render prepared text once. Extract link_fields before choosing a text-only transport."""
from __future__ import annotations

import re
from collections.abc import Iterator
from html import escape, unescape
from urllib.parse import urlsplit

from vera_shared.outgoing_chart import chart

__all__ = ["chart", "email_parts", "link_fields", "link_parts", "render", "require_linkless"]

_HTML = {"email", "dashboard", "telegram_bot", "telegram_user"}
_MARKDOWN = {"github", "dashboard", "telegram_bot", "telegram_user"}
_BREAKS = {"dashboard", "email"}
_TOKEN = re.compile(
    r'(?P<literal>~~~[\s\S]*?~~~|\x60{3}[\s\S]*?\x60{3}|\x60[^\x60\n]+\x60'
    r'|(?:^|(?<=<br>))(?:>|&gt;)(?:(?!<br>)[^\n])*|«[^»\n]*»|“[^”\n]*”|"[^"\n]*")'
    r'|(?P<code><(?P<name>pre|code)(?: class="language-[\w+-]+")?>(?P<src>[^<]*)</(?P=name)>)'
    r'|(?P<md>\[(?P<words>[^\[\]\n]+)\]\((?P<target>(?:[^\s()]|\([^()\s]*\))+)\))'
    r'|<a\s+href\s*=\s*(?P<q>["\x27])(?P<href>[^"<> \x27]+)(?P=q)\s*>(?P<title>[^<]*)</a>'
    r'|(?P<raw>https?://[^\s<>"«»“”\x60]+)'
    r'|(?P<tag></?(?:b|strong|i|em|u|s|pre|code|blockquote|tg-spoiler|ins|strike|del)>'
    r'|<blockquote expandable>|<span class="tg-spoiler">|</span>|<br\s*/?>)',
    re.I | re.M,
)
_URL = re.compile(r'https?://|www\.', re.I)
_CAPTION = re.compile(r'(?m)^(?P<caption>[\w][\w ,–—-]{2,75}):[ \t]*\Z')
_ENTITY = re.compile(r'&(?!(?:amp|lt|gt|quot|#\d+|#x[0-9a-fA-F]+);)')


def _html(text: str) -> str:
    # Keep entities already emitted by this renderer, including in quoted passages.
    return _ENTITY.sub("&amp;", text).replace("<", "&lt;").replace(">", "&gt;")


def _label(url: str) -> str:
    parts = urlsplit(url)
    if parts.hostname == "my.zapleo.com" and parts.fragment.startswith("task:"):
        return "Карточка Офиса"
    if parts.hostname == "github.com" and "/pull/" in parts.path:
        return "Изменения в коде"
    if parts.hostname == "docs.google.com":
        return {"document": "Документ", "spreadsheets": "Таблица",
                "presentation": "Презентация"}.get(parts.path.lstrip("/").partition("/")[0], "Документ")
    return "Открыть материал"


def _validate(url: str) -> None:
    parts = urlsplit(url)
    if (parts.scheme not in {"https", "http"} or not parts.hostname or parts.username is not None
            or not re.match(r"^https?://", url, re.I)
            or any(ch in "<>\"\\\x60" or ch.isspace() or not ch.isprintable() for ch in url)):
        raise ValueError("Нужна безопасная ссылка HTTP или HTTPS без данных входа.")


def _parts(text: str) -> Iterator[tuple[str, str | None, str]]:
    at = 0
    for match in _TOKEN.finditer(text):
        prefix = text[at:match.start()]
        at = match.end()
        if match["literal"] or match["tag"] or match["code"]:
            yield prefix, None, "text"
            yield match[0], None, match.lastgroup or "literal"
            continue
        if match["raw"]:
            url = match[0].rstrip(".,!;:")
            extra = min(len(url) - len(url.rstrip(")")), max(0, url.count(")") - url.count("(")))
            url = url[:len(url) - extra]
            at -= len(match[0]) - len(url)
            caption = _CAPTION.search(prefix)
            label = caption["caption"] if caption else ""
            if caption:
                prefix = prefix[:caption.start()]
        elif match["md"]:
            url, label = match["target"], match["words"]
        else:
            # html.unescape on the whole URL would silently change query keys like "&copy=2".
            url = re.sub(r"&(?:[A-Za-z]+|#\d+|#x[\da-fA-F]+);",
                         lambda entity: unescape(entity[0]), match["href"])
            label = unescape(match["title"])
        _validate(url)
        if not label.strip() or _URL.search(label):
            label = _label(url)
        elif not any(c.isalpha() for c in label):
            label = f"{_label(url)} {label}"
        yield prefix, None, "text"
        yield label, url, "link"
    yield text[at:], None, "text"


def link_parts(text: str) -> list[tuple[str, str | None]]:
    """Provide visible text and targets separately to DOM and entity-based consumers."""
    return [(value, url) for value, url, _ in _parts(text) if value]


def link_fields(text: str) -> list[dict[str, str]]:
    """Keep every destination in order, including repeated captions with different targets."""
    return [{"label": label, "url": url} for label, url in link_parts(text) if url]


def require_linkless(text: str) -> None:
    """Fail closed for a sender that has neither link entities nor attachments."""
    if _URL.search(text) or link_fields(text):
        raise ValueError("Прикрепите ссылку отдельным полем, кнопкой или вложением до отправки.")


def _whatsapp(text: str) -> str:
    text = re.sub(r"(?m)^([ \t]*)[-*+] (?=\S|\Z)", r"\1• ", text)
    return re.sub(r"\*\*([^*\n]+)\*\*", r"*\1*", text)


def render(text: str, *, channel: str, markup: str = "plain") -> str:
    """Only use this text without separate link fields when the channel embeds the targets."""
    html = channel in _HTML and markup == "html"
    markdown = channel in _MARKDOWN and markup == "markdown"
    telegram = channel in {"telegram_bot", "telegram_user"}
    pieces: list[str] = []
    for value, url, kind in _parts(text):
        if url:
            if html:
                value = f'<a href="{escape(url, quote=True)}">{_html(value)}</a>'
            elif markdown:
                if telegram and not url.startswith("https://"):
                    raise ValueError("Для ссылки Telegram в Markdown нужен адрес HTTPS.")
                if any(c in value for c in "[]\\\n") or url.count("(") != url.count(")"):
                    raise ValueError("Проверьте скобки и подпись ссылки для Markdown.")
                value = f"[{value if telegram else value.replace('<', '&lt;')}]({url})"
        elif markdown and telegram:
            pieces.append(value)
            continue
        elif kind == "code":
            if not html:
                value = value.partition(">")[2].rpartition("<")[0]
        elif kind == "tag":
            if value.lower().startswith("<br"):
                value = "<br>" if html and channel in _BREAKS else "\n"
            elif channel == "whatsapp" and value.lower().strip("</>") in {"b", "strong"}:
                value = "*"
            elif not html:
                value = ""
        elif html:
            value = _html(value)
            if kind == "text":
                value = re.sub(r"\*\*([^*\n]+)\*\*", r"<b>\1</b>", value)
            if channel in _BREAKS:
                value = value.replace("\n", "<br>")
        elif channel == "whatsapp" and kind == "text":
            value = _whatsapp(value)
        elif markdown and kind != "literal":
            value = value.replace("<", "&lt;")
        pieces.append(value)
    return "".join(pieces)


def email_parts(text: str) -> dict[str, str]:
    """Alternative bodies for one message. The HTML part carries the link targets."""
    html = render(text, channel="email", markup="html")
    return {"plain": unescape(render(html, channel="email")), "html": html}
