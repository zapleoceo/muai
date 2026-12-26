"""Отправка готовых сессий в gateway. Нет сети — очередь просто ждёт.

Правило отказа одно на сессии и поручения (`is_poison`): в failed/ уезжает
только негодное тело — 400, 413, 422. 401, 403 и 404 — не тело, а доступ или
ещё не выкаченная ручка шлюза (ключ сменили, ключ на ноутбуке раньше сервера):
сессия ждёт и уходит повторно. До VOI-10 404 у сессий тоже уезжал в failed/
навсегда, а 401 останавливал всю очередь.

Любой ответ шлюза, кроме негодного тела, ставит паузу ТОЛЬКО этой сессии:
остальные идут мимо, к ней отправщик вернётся после её паузы. Сбой сети (ответа
нет вовсе, таймаут, `http.client.BadStatusLine`) — тоже пауза этой сессии, но
проход на нём кончается: следующим досталось бы то же самое. Сессии берутся по
сроку повтора, новые первыми, а срок считается от момента сбоя: одна тяжёлая
сессия с таймаутом не держит остальные. 2xx с `accepted` без
`event_id`/`deduped` — тоже повтор (сессия ещё обрабатывается). Повреждённый
файл уезжает в failed/ с причиной; файл, который не прочитать (занят), ждёт
своей паузы — ни то, ни другое проход не останавливает.
"""
from __future__ import annotations

import http.client
import json
import logging
import re
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import Path

from vera_listener.config import Config
from vera_listener.outbox import BrokenQueueFile, Outbox, load_payload

log = logging.getLogger("listener.sender")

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
    """Только код или тип ошибки. Тело ответа — не для WARNING: pydantic в 422
    цитирует присланное поле, то есть сам текст поручения или реплики."""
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


class Sender:
    def __init__(self, config: Config, outbox: Outbox):
        self.config = config
        self.outbox = outbox
        self.backoff_s = 0.0
        #: Файл, который не ушёл → (когда можно снова, текущая пауза).
        self._retry: dict[str, tuple[float, float]] = {}
        #: Сколько сессий шлюз отверг как негодное тело с запуска и последний код.
        self.rejected = 0
        self.rejected_kind = ""

    @property
    def endpoint(self) -> str:
        return f"{self.config.gateway_url}/v1/voice/session"

    def post(self, payload: dict) -> tuple[bool, bool, str]:
        """→ (успех, годное ли тело, пояснение).

        «Принято, свёртка идёт» — не успех: файл остаётся в очереди и уходит
        повторно с обычной паузой, пока шлюз не ответит event_id или deduped.
        Иначе падение фоновой свёртки на сервере теряло бы сессию.
        """
        ok, retryable, info, body = post_json_body(
            self.endpoint, self.config.gateway_auth, payload)
        if ok and still_pending(body):
            return (False, True, f"{info} accepted — шлюз ещё обрабатывает")
        return (ok, retryable, info)

    def flush(self) -> tuple[int, int]:
        """Отправить всё готовое. → (отправлено, осталось).

        Порядок — по сроку повтора: сначала новые (ещё не пробованные), потом
        те, чья пауза истекла раньше. Срок считается от момента сбоя, а не от
        начала прохода: минутный таймаут иначе съедал бы паузу, и сбойная
        сессия к следующему проходу снова оказывалась бы первой.
        """
        sent = 0
        offline = False
        order = sorted(self.outbox.ready(),
                       key=lambda p: (self._retry.get(p.name, (0.0, 0.0))[0], p.name))
        for path in order:
            due, delay = self._retry.get(path.name, (0.0, 0.0))
            if due > time.monotonic():
                continue
            try:
                outcome = self._send_one(path, delay)
            except Exception as e:                          # noqa: BLE001
                # Файл, который не удалось ни прочитать, ни отложить (занят,
                # нет прав), ждёт своей паузы; остальные идут дальше.
                self._pause(path, delay, type(e).__name__)
                continue
            if outcome == "sent":
                sent += 1
            elif outcome == "offline":
                # Ответа нет вовсе — сеть. Остальным сейчас достанется то же.
                offline = True
                break

        now = time.monotonic()
        ready = self.outbox.ready()
        left = len(ready)
        names = {path.name for path in ready}
        self._retry = {k: v for k, v in self._retry.items() if k in names}
        if sent:
            log.info("отправлено сессий: %d, в очереди: %d", sent, left)
        if offline:
            self.backoff_s = self._next_pause(self.backoff_s)
        elif any(path.name not in self._retry for path in ready):
            self.backoff_s = 0.0
        else:
            # Все оставшиеся ждут своих пауз: проснуться к ближайшей.
            self.backoff_s = max(0.0, min(
                (due for due, _ in self._retry.values()), default=now) - now)
        return sent, left

    def _send_one(self, path: Path, delay: float) -> str:
        """Одна сессия. → "sent", "parked", "paused" или "offline"."""
        try:
            payload = load_payload(path)
        except BrokenQueueFile as e:
            self._retry.pop(path.name, None)
            self.outbox.park(path, f"файл повреждён ({e})")
            return "parked"
        if payload is None:
            self._retry.pop(path.name, None)
            self.outbox.park(path, "файл пуст")
            return "parked"
        ok, _retryable, info = self.post(payload)
        if ok:
            self._retry.pop(path.name, None)
            self.outbox.drop(path)
            return "sent"
        if is_poison(info):
            self._retry.pop(path.name, None)
            self.outbox.park(path, info, code=http_code(info))
            self.rejected += 1
            self.rejected_kind = reply_kind(info)
            return "parked"
        self._pause(path, delay, reply_kind(info))
        log.debug("сессия %s: ответ шлюза %s", path.name, info)
        return "offline" if http_code(info) is None else "paused"

    def _pause(self, path: Path, delay: float, kind: str) -> None:
        """Пауза только этой сессии — от момента сбоя, а не от начала прохода."""
        delay = self._next_pause(delay)
        self._retry[path.name] = (time.monotonic() + delay, delay)
        log.warning("сессия %s не ушла (%s) — повторю через %.0fс",
                    path.name, kind, delay)

    def _next_pause(self, pause_s: float) -> float:
        return min(max(self.config.send_interval_s, pause_s * 2),
                   self.config.send_backoff_max_s)
