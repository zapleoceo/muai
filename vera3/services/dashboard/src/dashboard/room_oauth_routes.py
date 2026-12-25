"""Owner-only consent UI for the room MCP OAuth server.

The dashboard already verifies the owner's Telegram session. MCP only sees an
internal call authenticated with INTERNAL_SECRET; it never receives TOKEN_SECRET.
"""
from __future__ import annotations

import html
import os
import re
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from vera_shared import flags
from vera_shared import telegram_duet as duet

from dashboard.auth import COOKIE_NAME, require_owner

router = APIRouter()
ORIGIN = "https://dima.veranda.my"
# Referrer-Policy same-origin, не no-referrer: при no-referrer браузер шлёт POST формы
# этой же страницы с `Origin: null`, и проверка Origin ниже отвергала законное согласие
# владельца (08.10.2026, первое подключение dot). same-origin не отдаёт тикет чужим сайтам.
HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "same-origin",
           "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
           "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
                                      "form-action 'self'; frame-ancestors 'none'"}

# Вид окна входа пульта. Внешних файлов страница не грузит, поэтому стили лежат в ней.
STYLE = """<meta name='viewport' content='width=device-width,initial-scale=1'><style>
:root{color-scheme:dark}*{box-sizing:border-box}
body{height:fit-content;margin:12vh auto 24px;width:min(480px,calc(100% - 24px));padding:24px;border-radius:20px;overflow-wrap:anywhere;
color:#f5f5f7;background:#1e1e22;font:14px/1.43 -apple-system,BlinkMacSystemFont,system-ui,"Segoe UI",Roboto,sans-serif}
html{min-height:100%;background:radial-gradient(ellipse 68% 52% at 90% -9%,#004b88,transparent),
radial-gradient(ellipse 65% 73% at -8% 86%,#007dc4,transparent),#001a44 fixed}
h1{margin:0 0 12px;font-size:22px;line-height:1.27;font-weight:600}p{margin:0 0 8px;color:#c0c0c6}a{color:#7accf8}
form{display:grid;gap:12px;margin-top:16px}
select{display:block;width:100%;min-height:44px;margin-top:4px;padding:0 12px;font:inherit;color:inherit;
background:#2c2c2e;border:1px solid #ffffff33;border-radius:8px}
input{accent-color:#409cff}button{min-height:44px;padding:0 16px;font:inherit;font-weight:500;color:#fff;
background:#007ac0;border:0;border-radius:999px;cursor:pointer}
:focus-visible{outline:2px solid #409cff;outline-offset:2px}</style>"""


_NETLOC = re.compile(r"[A-Za-z0-9.-]+(:[0-9]{1,5})?")


_REALM_TEXT = {
    "memory": ("Allow access to Vera personal memory?",
               "Permissions: read and write ALL personal memory (mail, chats, calls, facts). "
               "No room access.", "Allow memory access"),
    "hub": ("Allow access to the Vera MCP hub?",
            "Permissions: every connector of the hub this agent is granted in /hub "
            "(Duet and DOT: all of them, read and write).", "Allow hub access"),
    "room": ("Allow access to Vera room?",
             "Permissions: room read and write only. No personal memory.", "Allow room access"),
}


def _callback_origin(redirect_uri: str) -> str | None:
    parsed = urlparse(redirect_uri)
    # netloc уходит в заголовок CSP: только хост[:порт], без ';', пробелов и учётных данных
    if parsed.scheme != "https" or not _NETLOC.fullmatch(parsed.netloc):
        return None
    return f"https://{parsed.netloc}"


def _consent_headers(callback_origin: str) -> dict[str, str]:
    # form-action действует и на редирект после отправки формы: с одним 'self' браузер
    # молча блокировал 303 на callback клиента, согласие тратилось, а код до ChatGPT
    # не доходил (08.10.2026). Разрешён только origin callback этого клиента — MCP
    # уже сверил его с ROOM_OAUTH_REDIRECT_HOSTS при регистрации.
    csp = HEADERS["Content-Security-Policy"].replace(
        "form-action 'self'", f"form-action 'self' {callback_origin}")
    return {**HEADERS, "Content-Security-Policy": csp}


def _ready() -> bool:
    return flags.on("ROOM_OAUTH_ENABLED") and bool(
        os.environ.get("INTERNAL_SECRET"))


async def _internal(method: str, *, ticket: str, actor: str | None = None,
                    source_kind: str | None = None, allow_telegram_send: bool = False,
                    allow_telegram_direct: bool = False,
                    allow_telegram_rules: bool = False) -> httpx.Response:
    async with httpx.AsyncClient(
            base_url=os.environ.get("ROOM_OAUTH_INTERNAL_URL", "http://mcp:8000"),
            timeout=8) as client:
        headers = {"X-Internal-Secret": os.environ["INTERNAL_SECRET"]}
        if method == "GET":
            return await client.get("/oauth/internal/consent", params={"ticket": ticket},
                                    headers=headers)
        return await client.post("/oauth/internal/consent",
                                 json={"ticket": ticket, "actor": actor,
                                       "source_kind": source_kind,
                                       "allow_telegram_send": allow_telegram_send,
                                       "allow_telegram_direct": allow_telegram_direct,
                                       "allow_telegram_rules": allow_telegram_rules},
                                 headers=headers)


@router.get("/room/oauth/consent")
async def room_oauth_consent(request: Request) -> Response:
    if not _ready():
        return HTMLResponse("Not enabled", status_code=404, headers=HEADERS)
    try:
        require_owner(request, request.cookies.get(COOKIE_NAME))
    except HTTPException as exc:
        if exc.status_code != 401:
            raise
        return HTMLResponse(
            STYLE + "<h1>Vera owner sign-in required</h1><p><a href='/login'>Sign in</a> "
            "in another tab, then reload this page.</p>", status_code=401,
            headers=HEADERS)
    ticket = request.query_params.get("ticket", "")
    if not ticket:
        return HTMLResponse("Missing authorization request", status_code=400,
                            headers=HEADERS)
    response = await _internal("GET", ticket=ticket)
    if response.status_code != 200:
        return HTMLResponse("Authorization request expired", status_code=400,
                            headers=HEADERS)
    data = response.json()
    callback_origin = _callback_origin(data["redirect_uri"])
    if callback_origin is None:
        return HTMLResponse("Unsupported redirect URI", status_code=400, headers=HEADERS)
    actors = "".join(f"<option value='{html.escape(a)}'>{html.escape(a)}</option>"
                     for a in data["actors"])
    # Род автора событий (079): сервисы и проверки не попадают в исполнители пульта.
    kinds = "".join(f"<option value='{html.escape(k)}'{' selected' if k == 'agent' else ''}>"
                    f"{html.escape(k)}</option>" for k in data.get("source_kinds", ["agent"]))
    title, scope_note, button = _REALM_TEXT.get(data.get("realm"), _REALM_TEXT["room"])
    send_box = ""
    kinds_box = f"<label>Writes as <select name='source_kind'>{kinds}</select></label>"
    if data.get("realm") == duet.TELEGRAM:
        kinds_box = ""
        title, button = "Connect Claude Duet to Telegram?", "Authorize Telegram access"
        scopes = set(data["scopes"])
        permissions = [label for scope, label in ((duet.READ, "list dialogs and read history"),
                                                   (duet.SEARCH, "search messages"))
                       if scope in scopes]
        scope_note = "Telegram permissions: " + (", ".join(permissions) or "sending only") + "."
        if duet.SEND in scopes:
            send_box = ("<label><input type='checkbox' name='allow_telegram_send' value='yes'> "
                        "Also allow sending messages from my Telegram account</label>")
        if duet.DIRECT in scopes:
            send_box += ("<label><input type='checkbox' name='allow_telegram_direct' value='yes'> "
                         "Also allow sending directly, without my confirmation in Vera's bot "
                         "(rate-limited; each send is reported to the bot)</label>")
        if duet.RULES in scopes:
            send_box += ("<label><input type='checkbox' name='allow_telegram_rules' value='yes'> "
                         "Also allow managing Vera's reaction rules for new incoming messages "
                         "(they decide what Vera does with them, including sending their text "
                         "to a model when a rule allows it)</label>")
    return HTMLResponse(
        STYLE + f"<h1>{title}</h1>"
        f"<p>Client: {html.escape(data['client_name'] or '(unnamed)')} "
        f"({html.escape(data['client_id'])})</p>"
        f"<p>Redirect: {html.escape(data['redirect_uri'])}</p>"
        f"<p>{scope_note}</p>"
        "<form method='post'>"
        f"<input type='hidden' name='ticket' value='{html.escape(ticket)}'>"
        f"<label>Agent identity <select name='actor'>{actors}</select></label>"
        f"{kinds_box}{send_box}<button type='submit'>{button}</button></form>",
        headers=_consent_headers(callback_origin))


@router.post("/room/oauth/consent")
async def room_oauth_approve(request: Request) -> Response:
    if not _ready():
        return HTMLResponse("Not enabled", status_code=404, headers=HEADERS)
    require_owner(request, request.cookies.get(COOKIE_NAME))
    if request.headers.get("origin") != ORIGIN:
        return HTMLResponse("Invalid origin", status_code=403, headers=HEADERS)
    form = await request.form()
    send = {key: True for key in ("allow_telegram_send", "allow_telegram_direct",
                                  "allow_telegram_rules")
            if form.get(key) == "yes"}
    response = await _internal("POST", ticket=str(form.get("ticket", "")),
                               actor=str(form.get("actor", "")),
                               source_kind=str(form.get("source_kind") or "agent"), **send)
    if response.status_code != 200:
        return HTMLResponse("Authorization request expired", status_code=400,
                            headers=HEADERS)
    return RedirectResponse(response.json()["redirect_uri"], status_code=303,
                            headers=HEADERS)
