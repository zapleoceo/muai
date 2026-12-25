"""LLM circuit breaker — не долбить брокер запросами, обречёнными на отказ.

Найдено в логах брокера (2026-07-16): 75% chat:fast-джобов Веры за 48ч
умирали об «daily budget cap reached», и каждая ретраилась брокером 8-9 раз
— тысячи мусорных джобов, из-за которых живые ждали в очереди по 4-5 минут.

Механика: при фатальном классе ошибки (кап бюджета / нет провайдера)
записываем в app_control кулдаун per-capability; до его истечения chat()/
chat_async() отказывают МГНОВЕННО (LLMCoolingDown), не создавая джобу.
Воркеры (триаж, media) проверяют кулдаун перед claim'ом и спят — очередь
брокера остаётся чистой для тех, у кого бюджет есть.

- «daily budget cap reached» → короткий кулдаун-проба BUDGET_CAP_COOLDOWN_MIN
  (настройка /settings, дефолт 30 мин), но не дальше следующего 00:00 UTC,
  когда брокер сбрасывает дневной кап.
- «no provider available» → кулдаун NO_PROVIDER_COOLDOWN_MIN (настройка
  /settings, дефолт 30 мин) — пул может ожить (ключ выйдет из cooldown).

ПОЧЕМУ кап тоже короткий (инцидент 2026-07-31): раньше budget_cap ставил
блокировку до полуночи UTC. Ошибка прилетела в 00:25 — и vision встал на
23.5 часа, хотя это был разовый отказ одной минуты (свободные gemini-ключи
были в минутном кулдауне, платный резерв упёрся в свой кап, openrouter
отдал RateLimitError). Через несколько минут пул ожил, но Вера уже не
слала запросов и очередь стояла полсуток при простаивающем брокере.
Сообщение брокера «retry after 00:00 UTC» относится к КОНКРЕТНОМУ ключу,
а не ко всей capability, поэтому доверять ему как сроку блокировки нельзя.
Проба раз в 30 мин — это ~48 лишних джоб в сутки в худшем случае (против
тысяч, ради чего брейкер и делался), зато потолок простоя 30 мин, а не 24ч.
"""
from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta

from vera_shared.control import (
    BUDGET_CAP_COOLDOWN_MIN,
    NO_PROVIDER_COOLDOWN_MIN,
    get_control,
    get_int_setting,
    set_control,
)
from vera_shared.llm.outage import (
    is_outage_error,
    note_broker_ok,
    note_broker_outage,
    outage_remaining_s,
)

log = logging.getLogger(__name__)

_KEY_PREFIX = "llm_cooldown:"

# Кулдаун читается ДВАЖДЫ на каждый LLM-вызов (precheck до, reset после), а в
# триаже ещё и третий раз — resolve_triage_capability проверяет ту же ёмкость
# перед вызовом. Каждое чтение — своя сессия, pool_pre_ping, SELECT и COMMIT.
# Запросы дешёвые (app_control.key — первичный ключ), но на 5 репликах × 10
# одновременных вызовов это лишний трафик к БД без единого шанса что-то
# изменить: кулдаун меняется раз в десятки минут, а не раз в запрос.
#
# Кэшируем МОМЕНТ окончания, а не остаток: в пределах TTL остаток продолжает
# честно убывать. Кулдаун, поставленный другой репликой, виден с задержкой до
# TTL — для паузы в 30 минут это ничто.
_CACHE_TTL_S = 5.0
_cooldown_cache: dict[str, tuple[datetime | None, float]] = {}


def _remember(capability: str, until: datetime | None) -> None:
    _cooldown_cache[capability] = (until, time.monotonic())


def _cached(capability: str) -> tuple[datetime | None, bool]:
    """(момент окончания, попали ли в кэш)."""
    hit = _cooldown_cache.get(capability)
    if hit is None or time.monotonic() - hit[1] >= _CACHE_TTL_S:
        return None, False
    return hit[0], True


def forget_cooldowns() -> None:
    """Сбросить кэш. Для тестов и для скриптов, меняющих app_control мимо API."""
    _cooldown_cache.clear()


def _parse_until(raw: str) -> datetime | None:
    if not raw:
        return None
    try:
        until = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return until.replace(tzinfo=UTC) if until.tzinfo is None else until


# Машинный код отказа Брокера (`error_code` джобы, `error.code`/`error.type` HTTP-отказа) → класс.
# Код из этого словаря решает сам; неизвестный или пустой — разбор текста, как раньше.
# budget_exhausted — из словаря кодов Брокера (AIbroker docs/api.md, см. department/role_worker.py).
BROKER_CODE_KINDS = {"budget_exhausted": "budget_cap"}


def classify_broker_error(message: str, code: str | None = None) -> str:
    """'budget_cap' | 'no_provider' | 'other' — по коду Брокера, без кода — по тексту ошибки джобы."""
    if code in BROKER_CODE_KINDS:
        return BROKER_CODE_KINDS[code]
    m = (message or "").lower()
    if "daily budget cap reached" in m:
        return "budget_cap"
    if "no provider available" in m:
        return "no_provider"
    return "other"


def next_utc_midnight(now: datetime) -> datetime:
    """Брокер сбрасывает дневной кап в 00:00 UTC."""
    base = now.astimezone(UTC) if now.tzinfo else now.replace(tzinfo=UTC)
    return (base + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)


async def note_llm_failure(capability: str, error_message: str, *, code: str | None = None,
                           status: int | None = None) -> str:
    """Записать кулдаун, если ошибка фатального класса. Возвращает класс.

    `code` и `status` — из BrokerCallFailed: причина по ним, текст — запасной путь."""
    kind = classify_broker_error(error_message, code)
    now = datetime.now(UTC)
    if kind == "budget_cap":
        # Короткая проба, но не дальше сброса капа в 00:00 UTC (если полночь
        # ближе, чем интервал пробы — ждём ровно до неё).
        minutes = await get_int_setting(BUDGET_CAP_COOLDOWN_MIN, 30)
        until = min(next_utc_midnight(now), now + timedelta(minutes=minutes))
    elif kind == "no_provider":
        minutes = await get_int_setting(NO_PROVIDER_COOLDOWN_MIN, 30)
        until = now + timedelta(minutes=minutes)
    else:
        if is_outage_error(error_message, code=code, status=status):
            note_broker_outage(error_message)
            return "outage"
        return kind
    await set_control(f"{_KEY_PREFIX}{capability}", until.isoformat())
    _remember(capability, until)
    log.warning("LLM circuit OPEN for %s until %s (%s)", capability, until, kind)
    return kind


async def llm_cooldown_remaining_s(capability: str) -> float:
    """Секунд до конца кулдауна capability (или паузы при сбое брокера); 0 — можно звонить."""
    outage = outage_remaining_s()
    until, hit = _cached(capability)
    if not hit:
        until = _parse_until(await get_control(f"{_KEY_PREFIX}{capability}", ""))
        _remember(capability, until)
    if until is None:
        return outage
    return max(outage, (until - datetime.now(UTC)).total_seconds())


async def reset_llm_cooldown(capability: str) -> None:
    """Успешный вызов закрывает circuit досрочно (пул ожил раньше срока)."""
    note_broker_ok()
    until, hit = _cached(capability)
    if hit and until is None:
        return   # только что видели: кулдауна нет — читать нечего и стирать нечего
    raw = await get_control(f"{_KEY_PREFIX}{capability}", "")
    if raw:
        await set_control(f"{_KEY_PREFIX}{capability}", "")
        log.info("LLM circuit CLOSED for %s (successful call)", capability)
    _remember(capability, None)
