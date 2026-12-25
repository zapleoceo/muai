"""Escape, local time and auth-gate helpers shared by the dashboard service pages."""
from __future__ import annotations

from datetime import datetime
from html import escape as _esc

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from dashboard.auth import COOKIE_NAME, require_owner
from dashboard.ui.favicon import FAVICON_LINKS, FAVICON_SVG  # noqa: F401
from dashboard.ui.shell import page, standalone_html


def esc(v) -> str:
    """HTML-escape для значений из БД/Telegram. Защита от XSS.

    Telethon тащит user-controlled chat_title/sender_username/usernames в БД —
    они идут в рендеринг как-есть. Любой пользователь может назвать чат
    `<script>...</script>` и получить XSS в дашборде.
    """
    if v is None:
        return "—"
    return _esc(str(v), quote=True)


# ─── Local-timezone timestamps ─────────────────────────────────────────────
# Дашборд рендерится на сервере (UTC), но смотрит его Дима из своего часового
# пояса. Вместо strftime на сервере эмитим <time data-utc="...Z"> с UTC-меткой
# и форматируем в браузере под его TZ (см. _TZ_SCRIPT в подвале). Фолбэк-текст
# (UTC) виден если JS выключен. Относительные показы ("N мин назад") НЕ трогаем
# — там разница двух UTC, она одинакова в любом поясе.
_FMT_FALLBACK: dict[str, str] = {
    "datetime": "%Y-%m-%d %H:%M",
    "datetime_sec": "%Y-%m-%d %H:%M:%S",
    "date": "%Y-%m-%d",
    "date_human": "%d %b %Y",
    "time": "%H:%M",
}


def local_dt(dt: datetime | None, fmt: str = "datetime", empty: str = "—") -> str:
    """UTC-метку → `<time>`, который JS переведёт в часовой пояс браузера.

    `fmt` — один из ключей `_FMT_FALLBACK`. `empty` — что показать для None.
    """
    if dt is None:
        return empty
    strf = _FMT_FALLBACK.get(fmt, _FMT_FALLBACK["datetime"])
    iso = dt.isoformat()
    # datetime-колонки в БД — наивный UTC (vera_shared.timeutil.utc_naive_now).
    # Помечаем 'Z', иначе new Date(iso) в браузере распарсит их как ЛОКАЛЬНОЕ
    # время.
    if dt.tzinfo is None:
        iso += "Z"
    return f'<time data-utc="{esc(iso)}" data-fmt="{esc(fmt)}">{dt.strftime(strf)}</time>'


_AVATAR_COLORS = [
    "#4dabf7", "#f783ac", "#69db7c", "#ffa94d", "#9775fa",
    "#3bc9db", "#ffd43b", "#ff8787", "#63e6be", "#b197fc",
]


def initials_avatar_svg(name: str | None, seed: int = 0) -> str:
    """Deterministic initials-on-color-disc SVG — фолбэк, когда реального
    фото профиля нет. Цвет стабилен по seed (entity id), чтобы у одной
    сущности он не прыгал между запросами."""
    name = (name or "?").strip()
    initials = "".join(w[0] for w in name.split()[:2] if w).upper() or "?"
    color = _AVATAR_COLORS[seed % len(_AVATAR_COLORS)]
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
        f'<circle cx="32" cy="32" r="32" fill="{color}"/>'
        f'<text x="32" y="41" font-size="26" font-family="sans-serif" '
        f'font-weight="600" fill="#0f1115" text-anchor="middle">{esc(initials)}</text>'
        '</svg>'
    )


# ─── Auth-gate shortcuts ──────────────────────────────────────────────────
# Every owner-only route repeats `try: require_owner(...) except HTTPException:
# <some failure response>` — only the failure response shape differs. These
# return None on success (caller proceeds) or a ready-to-return response.


def owner_or_redirect(request: Request) -> RedirectResponse | None:
    try:
        require_owner(request, request.cookies.get(COOKIE_NAME))
    except HTTPException:
        return RedirectResponse("/login", status_code=303)
    return None


def owner_or_blank_401(request: Request) -> HTMLResponse | None:
    try:
        require_owner(request, request.cookies.get(COOKIE_NAME))
    except HTTPException:
        return HTMLResponse("", status_code=401)
    return None


def owner_or_auth_error(request: Request) -> HTMLResponse | None:
    try:
        require_owner(request, request.cookies.get(COOKIE_NAME))
    except HTTPException as e:
        return HTMLResponse(
            _AUTH_ERROR.replace("__MSG__", esc(e.detail)).replace("__FAVICON__", FAVICON_LINKS),
            status_code=e.status_code,
        )
    return None


# ─── Page chrome ────────────────────────────────────────────────────────────


def _render(active: str, body: str, wide: bool = False) -> str:
    return page(active, body, wide)


_LOGIN_HTML = standalone_html("Vera 3.0 — вход", """
<h1>Vera 3.0</h1>
<p class="muted">Авторизация через Telegram</p>
<div style="display:flex;justify-content:center;margin-top:12px">
<script async src="https://telegram.org/js/telegram-widget.js?22"
        data-telegram-login="__BOT__"
        data-size="large"
        data-radius="10"
        data-auth-url="/api/tg_login"
        data-request-access="write"></script>
</div>""")

_AUTH_ERROR = standalone_html("Доступ запрещён", """
<h1 class="err">Доступ запрещён</h1><p>__MSG__</p>
<p><a href="/login">← вернуться</a></p>""")
_NOTICE = standalone_html("Vera 3.0", """
<h1>__TITLE__</h1><p>__MSG__</p><p><a href="/">В Пульт</a></p>""")
_LOGOUT_ALL = standalone_html("Выйти везде", """
<h1>Выйти везде?</h1>
<p>Закроются все входы в Пульт и на этот сайт, на всех устройствах и в этом браузере тоже.
Потом нужно будет войти заново через Telegram. Агенты продолжат работать.</p>
<form method="post" action="/api/logout-all" class="inline">
<button type="submit" class="danger-solid">Выйти везде</button> <a href="/">Отмена</a>
</form>""")
_LOGIN_REFUSED = standalone_html("Вход не выполнен", """
<h1>Вход не выполнен</h1><p>__MSG__</p>
<p><a role="button" href="/login">Войти ещё раз</a></p>""")
