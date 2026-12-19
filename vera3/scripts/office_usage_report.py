"""Самоотчёт сессии Claude Code для Офиса (A2): get_usage → аргументы office_report.

Чистая функция без сети и состояния: сессия вызывает get_usage, этот модуль собирает из
ответа тело office_report, сессия отправляет его через MCP-инструмент office_report.
В тело попадают только числа окон лимитов, ярлык аккаунта (email), модель, тариф, железо
и работа; токены, адреса, extraUsage и прочее из get_usage отбрасываются.

    python vera3/scripts/office_usage_report.py < get_usage.json   # печатает аргументы
Ярлык аккаунта — OFFICE_ACCOUNT_EMAIL (один раз на профиль машины), модель — OFFICE_MODEL.
"""
from __future__ import annotations

import json
import os
import platform
import re
import sys
from datetime import UTC, datetime
from typing import Any

#: подписи окон get_usage → короткие имена §6.1; незнакомые уходят как есть
WINDOW_NAMES = {"5-hour limit": "5h", "Weekly · all models": "week", "Weekly · Fable": "week_fable"}
EMAIL = re.compile(r"[^@\s]{1,64}@[^@\s]{1,100}\.[^@\s]{2,24}")
PROVIDER = "anthropic"


def _stamp(value: str | None) -> str | None:
    """resetsAt из get_usage — ISO-время; нечитаемое не отправляем."""
    try:
        return datetime.fromisoformat(str(value)).isoformat()
    except ValueError:
        return None


def limits_of(usage: dict[str, Any], now: datetime) -> list[dict[str, Any]] | None:
    plan = usage.get("plan") if isinstance(usage, dict) else None
    windows = plan.get("windows") if isinstance(plan, dict) and plan.get("status") == "ok" else None
    out = [{"window": WINDOW_NAMES.get(w.get("label"), str(w.get("label"))[:128]),
            "percent_used": w.get("percentUsed"), "resets_at": _stamp(w.get("resetsAt")),
            "measured_at": now.isoformat()}
           for w in windows or () if isinstance(w, dict) and w.get("label")]
    return out[:16] or None


def build_report(usage: dict[str, Any], *, instance: str, email: str, model: str,
                 effort: str | None = None, work: list[dict[str, Any]] | None = None,
                 hardware: dict[str, Any] | None = None, now: datetime | None = None
                 ) -> dict[str, Any]:
    """Аргументы office_report. Нет данных get_usage — limits=None, limits_source=unknown."""
    if not EMAIL.fullmatch(email or ""):
        raise ValueError("account label must be an email")
    now = now or datetime.now(UTC)
    limits = limits_of(usage, now)
    plan = (usage.get("plan") or {}).get("plan") if isinstance(usage, dict) else None
    return {"instance": instance,
            "limits": limits, "limits_source": "get_usage" if limits else "unknown",
            "model": {"declared": model, "effort": effort},
            "plan": str(plan).lower()[:64] if plan else None,
            "provider_account": {"provider": PROVIDER, "label": email},
            "hardware": hardware or local_hardware(),
            "work": [{"task_id": str(w["task_id"])[:128], "subagents": int(w.get("subagents", 0))}
                     for w in work or ()][:32]}


def local_hardware() -> dict[str, Any]:
    return {"name": platform.node() or None, "os": f"{platform.system()} {platform.release()}",
            "cpu": platform.processor() or None}


def main() -> int:
    body = build_report(json.load(sys.stdin), instance=os.environ["OFFICE_INSTANCE"],
                        email=os.environ["OFFICE_ACCOUNT_EMAIL"], model=os.environ["OFFICE_MODEL"])
    print(json.dumps(body, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
