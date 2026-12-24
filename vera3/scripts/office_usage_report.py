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
PLANS = frozenset({"free", "pro", "max", "max5", "max20", "team", "enterprise"})
HARDWARE_TEXT = ("os", "cpu", "gpu", "npu")


def _stamp(value: Any) -> str | None:
    """resetsAt — ISO-время с поясом; без пояса или нечитаемое — неизвестно."""
    try:
        at = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return at.isoformat() if at.tzinfo else None


def _percent(value: Any) -> float | None:
    """Только число 0–100 (не bool, не NaN); иначе неизвестно."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return value if 0 <= value <= 100 else None


def limits_of(usage: Any, now: datetime) -> list[dict[str, Any]] | None:
    """Известные окна с годным процентом; остальное отбрасывается. Нет годных — None."""
    plan = usage.get("plan") if isinstance(usage, dict) else None
    windows = plan.get("windows") if isinstance(plan, dict) and plan.get("status") == "ok" else None
    out = []
    for w in windows if isinstance(windows, list) else ():
        label = w.get("label") if isinstance(w, dict) else None
        name = WINDOW_NAMES.get(label) if isinstance(label, str) else None
        percent = _percent(w.get("percentUsed")) if name else None
        if percent is not None:
            out.append({"window": name, "percent_used": percent,
                        "resets_at": _stamp(w.get("resetsAt")), "measured_at": now.isoformat()})
    return out or None


def _plan(usage: Any) -> str | None:
    plan = usage.get("plan") if isinstance(usage, dict) else None
    name = str(plan.get("plan", "")).lower() if isinstance(plan, dict) else ""
    return name if name in PLANS else None


def hardware_of(raw: Any) -> dict[str, Any] | None:
    """Только явные поля железа; hostname и прочее произвольное не передаётся."""
    out = {k: raw[k] for k in HARDWARE_TEXT if isinstance(raw, dict)
           and isinstance(raw.get(k), str) and 0 < len(raw[k]) <= 128}
    ram = raw.get("ram_gb") if isinstance(raw, dict) else None
    if isinstance(ram, int | float) and not isinstance(ram, bool) and 0 < ram < 100_000:
        out["ram_gb"] = ram
    return out or None


def build_report(usage: Any, *, instance: str, email: str | None, model: str,
                 effort: str | None = None, work: list[dict[str, Any]] | None = None,
                 hardware: dict[str, Any] | None = None, now: datetime | None = None
                 ) -> dict[str, Any]:
    """Аргументы office_report. Нет годных данных get_usage — limits=None, source=unknown."""
    if email is not None and not EMAIL.fullmatch(email):
        raise ValueError("account label must be an email")
    limits = limits_of(usage, now or datetime.now(UTC))
    return {"instance": instance,
            "limits": limits, "limits_source": "get_usage" if limits else "unknown",
            "model": {"declared": model, "effort": effort},
            "plan": _plan(usage),
            "provider_account": {"provider": PROVIDER, "label": email} if email else None,
            "hardware": hardware_of(hardware if hardware is not None else local_hardware()),
            "work": [{"task_id": str(w["task_id"])[:128], "subagents": int(w.get("subagents", 0))}
                     for w in work or ()][:32]}


def local_hardware() -> dict[str, Any]:
    return {"os": f"{platform.system()} {platform.release()}", "cpu": platform.processor()}


def main() -> int:
    body = build_report(json.load(sys.stdin), instance=os.environ["OFFICE_INSTANCE"],
                        email=os.getenv("OFFICE_ACCOUNT_EMAIL") or None, model=os.environ["OFFICE_MODEL"])
    print(json.dumps(body, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
