"""Две HTML-страницы пульта: оболочка приложения и вход."""
from __future__ import annotations

from html import escape
from pathlib import Path

STATIC_DIR = Path(__file__).parent / "static"

SECURITY_HEADERS = {
    "Content-Security-Policy": ("default-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
                                "form-action 'self'"),
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-store",
}


def shell_page() -> str:
    return (STATIC_DIR / "index.html").read_text(encoding="utf-8")


def login_page(message: str = "", base: str = "") -> str:
    """`base` — путь до корня пульта: ссылки относительные и под `/console/`, и на my.zapleo.com."""
    template = (STATIC_DIR / "login.html").read_text(encoding="utf-8")
    return template.replace("__BASE__", base).replace("__MSG__", escape(message))
