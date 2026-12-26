"""HTTP до шлюза и одно правило отказа для сессий, поручений и клипов.

Правило отказа одно на сессии и поручения (`is_poison`): в failed/ уезжает
только негодное тело — 400, 413, 422. 401, 403 и 404 — не тело, а доступ или
ещё не выкаченная ручка шлюза (ключ сменили, ключ на ноутбуке раньше сервера):
запись ждёт и уходит повторно. До VOI-10 404 у сессий тоже уезжал в failed/
навсегда, а 401 останавливал всю очередь.
"""
from __future__ import annotations

import http.client
import json
import re
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping

#: «Ядовитые» ответы — само тело негодно, повтор ничего не даст. Общие для
#: сессий и поручений. 401/403/404 сюда НЕ входят: шлюз без новой ручки отдаёт
#: 404 (слушатель выкатили раньше сервера), ротация ключа — 401/403. Это
#: поправимо на сервере, и запись должна дождаться, а не пропасть.
POISON_CODES = frozenset({400, 413, 422})

#: Отказы доступа, которые раньше уводили сессию в failed/ навсегда. Такие
#: файлы при запуске один раз возвращаются в очередь (`Outbox.requeue_failed`).
ACCESS_CODES = frozenset({401, 403, 404})

_HTTP = re.compile(r"^HTTP (\d{3})\b")


def reply_kind(info: str) -> str:
    """Только код или тип ошибки — единственное, что идёт из ответа в журнал,
    на любом уровне: pydantic в 422 цитирует присланное поле, то есть сам
    текст поручения или реплики."""
    return info.split(":", 1)[0]


def http_code(info: str) -> int | None:
    """Код ответа шлюза из пояснения; None — ответа не было (сеть, таймаут)."""
    match = _HTTP.match(info)
    return int(match.group(1)) if match else None


def is_poison(info: str) -> bool:
    """Негодное тело: повтор не поможет, запись уезжает в failed."""
    return http_code(info) in POISON_CODES

TIMEOUT_S = 60

#: Байты тела → заголовки с подписью установки (`device.command_proof`).
Proof = Callable[[bytes], dict[str, str]]

#: Cloudflare перед шлюзом режет запросы по подписи клиента: с
#: User-Agent «Python-urllib/3.12» он отдаёт 403 error code 1010 («banned
#: based on your browser signature»). Поймано вживую — синк claude не работал с
#: самого начала именно из-за этого, а curl проходил, потому что у него
#: другой UA. Своё имя честнее подделки под браузер и проходит.
USER_AGENT = "vera-listener/1.0 (+https://dima.veranda.my)"


#: Заголовок доступа (`Config.gateway_auth`) или, по-старому, строка общего секрета.
Auth = str | Mapping[str, str]


def auth_headers(auth: Auth) -> dict[str, str]:
    """Строка — прежний X-Internal-Secret; словарь — готовый заголовок доступа."""
    return {"X-Internal-Secret": auth} if isinstance(auth, str) else dict(auth)


def post_json(url: str, auth: Auth, payload: dict, *,
              proof: Proof | None = None) -> tuple[bool, bool, str]:
    """→ (успех, годное ли тело, пояснение). Общая для сессий и поручений."""
    ok, retryable, info, _body = post_json_body(url, auth, payload, proof=proof)
    return ok, retryable, info


def still_pending(body: str) -> bool:
    """Шлюз принял сессию, но события ещё нет (`accepted`) — файл держим.

    Не-JSON ответ — старый шлюз: считаем окончательным, как раньше.
    """
    try:
        reply = json.loads(body)
    except ValueError:
        return False
    if not isinstance(reply, dict):
        return False
    return bool(reply.get("accepted")) and not reply.get("event_id")         and not reply.get("deduped")


def post_json_body(url: str, auth: Auth,
                   payload: dict, *,
                   proof: Proof | None = None) -> tuple[bool, bool, str, str]:
    """Как `post_json`, плюс тело успешного ответа.

    Годность тела решает `is_poison`: 401/403/404 — не негодное тело, а ключ
    или ручка шлюза, файл ждёт, а не уезжает в failed/.
    """
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        url, data=data, method="POST",
        headers={"Content-Type": "application/json",
                 **auth_headers(auth),
                 "User-Agent": USER_AGENT,
                 **(proof(data) if proof else {})},
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:
            body = response.read().decode("utf-8", errors="ignore")
            return (200 <= response.status < 300, True, f"HTTP {response.status}", body)
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="ignore")[:200]
        return (False, e.code not in POISON_CODES, f"HTTP {e.code}: {body}", body)
    except (OSError, http.client.HTTPException) as e:
        # BadStatusLine и прочие обрывы ответа — сеть, а не отказ шлюза.
        return (False, True, f"{type(e).__name__}: {e}", "")


def put_bytes(url: str, token: str, body: bytes,
              content_type: str) -> tuple[bool, bool, str]:
    """PUT готовых байтов (клип поручения) со своим токеном. → как у `post_json`."""
    request = urllib.request.Request(
        url, data=body, method="PUT",
        headers={"Content-Type": content_type,
                 "Authorization": f"Bearer {token}",
                 "User-Agent": USER_AGENT},
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_S) as response:
            return (200 <= response.status < 300, True, f"HTTP {response.status}")
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="ignore")[:200]
        poison = 400 <= e.code < 500 and e.code not in (404, 408, 429)
        return (False, not poison, f"HTTP {e.code}: {detail}")
    except (OSError, http.client.HTTPException) as e:
        return (False, True, f"{type(e).__name__}: {e}")
