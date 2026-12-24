"""Что из ответа Брокера уходит агенту: без ключей и секретов, длинное — частями.

Брокер сам не отдаёт хабу ни ключей провайдеров, ни ключей проектов. Здесь вторая граница:
поля с секретом выбрасываются по имени, а строка, похожая на ключ, заменяется отметкой.
"""
from __future__ import annotations

import json
import re
from typing import Any

MAX_PART = 60_000  # символов JSON в одном ответе
MAX_ERROR = 600
_SECRET_FIELDS = frozenset({
    "project_key", "project_key_prefix", "project_key_hash", "token", "token_encrypted", "api_key",
    "key", "secret", "password", "authorization", "access_token", "refresh_token", "id_token"})
_SECRET_TEXT = re.compile(
    r"\baib_prj_[A-Za-z0-9_-]+|\b(?:sk|pk|rk|gsk|csk|xai|nvapi|hf|sess)[-_][A-Za-z0-9_-]{16,}"
    r"|\b(?:gh[pousr]_|github_pat_|r8_)[A-Za-z0-9_]{16,}|\bAQ\.[A-Za-z0-9_-]{16,}"
    r"|\bAIza[A-Za-z0-9_-]{20,}|(?i:\bbearer\s+[A-Za-z0-9._-]{16,})"
    r"|\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
HIDDEN = "[hidden]"


def clean(value: Any, own_key: str = "") -> Any:
    """Тот же ответ без секретов; `own_key` — ключ самого коннектора."""
    if isinstance(value, dict):
        return {clean(k, own_key): clean(v, own_key) for k, v in value.items()
                if str(k).lower() not in _SECRET_FIELDS}
    if isinstance(value, list):
        return [clean(v, own_key) for v in value]
    if isinstance(value, str):
        if own_key:
            value = value.replace(own_key, HIDDEN)
        return _SECRET_TEXT.sub(HIDDEN, value)
    return value


def shape(body: Any, offset: int = 0, own_key: str = "") -> dict[str, Any]:
    """Очищенный ответ целиком или кусок его JSON с `next_offset` для следующего вызова."""
    data = clean(body, own_key)
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    if offset == 0 and len(text) <= MAX_PART:
        return {"data": data}
    end = offset + MAX_PART
    out: dict[str, Any] = {"json_part": text[offset:end], "length": len(text)}
    if end < len(text):
        out["next_offset"] = end
    return out


def reason(body: Any, own_key: str = "") -> Any:
    """Причина отказа словами Брокера. Из проверки полей — место и правило, без введённого."""
    if not isinstance(body, dict):
        return None
    detail = body.get("detail", {k: v for k, v in body.items() if k in ("error", "message")})
    if isinstance(detail, list):
        detail = [{"field": ".".join(str(p) for p in item.get("loc", ())[1:]),
                   "problem": str(item.get("msg", ""))[:200]}
                  for item in detail[:20] if isinstance(item, dict)]
    detail = clean(detail, own_key)
    if isinstance(detail, str):
        return detail[:MAX_ERROR] or None
    if len(json.dumps(detail, ensure_ascii=False)) > 10 * MAX_ERROR:
        return None
    return detail or None
