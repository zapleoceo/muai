"""Общая оболочка страниц: `<head>` (наш CSS + htmx), верхнее меню и подвал.
Здесь нет ни `esc`, ни обращений к `render`, чтобы `render` мог импортировать
этот модуль без цикла."""
from __future__ import annotations

from html import escape

from dashboard.ui.favicon import FAVICON_LINKS
from dashboard.ui.theme import CSS_URL, HTMX_SRI, HTMX_URL, JS_URL
from dashboard.ui.tz import DAYS_SCRIPT, TZ_FOOTER, TZ_SCRIPT


def head(title: str) -> str:
    return (
        f'<!DOCTYPE html><html lang="ru" data-theme="dark"><head><meta charset="utf-8">'
        f'<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<meta name="color-scheme" content="dark">'
        f'<title>{escape(title)}</title>{FAVICON_LINKS}'
        f'<link rel="stylesheet" href="{CSS_URL}">'
        f'<script src="{HTMX_URL}" integrity="{HTMX_SRI}" crossorigin="anonymous"></script>'
        f'<script src="{JS_URL}" defer></script></head>'
    )


def nav(active: str) -> str:
    """Меню служебных страниц: ссылка в пульт и выход. Остальные разделы живут в пульте."""
    from dashboard.console.session import console_base_url

    return (f'<nav class="top"><a href="{escape(console_base_url())}/#summary" '
            'rel="noreferrer">В пульт</a><form method="post" action="/api/logout">'
            '<button type="submit" class="out">Выйти</button></form></nav>')

def page(active: str, body: str, wide: bool = False) -> str:
    cls = "container wide" if wide else "container"
    return (head("Vera 3.0") + f'<body><main class="{cls}">' + nav(active)
            + body + TZ_FOOTER + "</main>" + TZ_SCRIPT + DAYS_SCRIPT + "</body></html>")

def standalone_html(title: str, body: str) -> str:
    """Страница без меню (вход, подключение источника) в той же оболочке."""
    return (head(title) + '<body><main class="container narrow"><article>'
            + body + "</article></main></body></html>")
