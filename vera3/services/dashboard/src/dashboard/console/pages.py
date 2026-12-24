"""HTML-страницы пульта: оболочка приложения, вход и приём кода."""
from __future__ import annotations

from pathlib import Path

from dashboard.console.library import has_icons

STATIC_DIR = Path(__file__).parent / "static"

SECURITY_HEADERS = {
    "Content-Security-Policy": ("default-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
                                "connect-src 'self' https://aib.zapleo.com/dashboard/usage; "
                                "form-action 'self'"),
    "X-Content-Type-Options": "nosniff",
}


def shell_page() -> str:
    """`data-icons` разрешает брать значки из библиотеки: без папки браузер её не запрашивает."""
    page = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    return page.replace('<body class="dark">', '<body class="dark" data-icons>') if has_icons() else page


def login_page() -> str:
    return (STATIC_DIR / "login.html").read_text(encoding="utf-8")


def callback_page() -> str:
    return (STATIC_DIR / "callback.html").read_text(encoding="utf-8")
