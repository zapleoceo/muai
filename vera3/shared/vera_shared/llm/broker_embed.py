"""Векторы через AIbroker (/v1/embed) и модель последнего ответа в процессе."""
from __future__ import annotations

from vera_shared.llm.broker_conn import _client
from vera_shared.llm.broker_post import _post
from vera_shared.llm.broker_usage import _log_usage
from vera_shared.llm.usage_receipts import usage_meter

_embed_model = ""


async def embed_via_broker(texts: str | list[str]) -> list[list[float]]:
    """Drop-in replacement for the legacy embed()."""
    inputs = [texts] if isinstance(texts, str) else list(texts)
    data = await _post(await _client(), "/v1/embed", {"provider": "voyage"},
                       {"input": inputs})
    meta = {
        "provider": "voyage",
        "model": data.get("model"),
        "tokens_in": data.get("tokens_in", 0),
        "tokens_out": 0,
        "cost_usd": data.get("cost_usd") or 0.0,
        "latency_ms": data.get("latency_ms", 0),
        "request_id": data.get("request_id"),
        "key_label": data.get("key_label"),
    }
    global _embed_model
    _embed_model = str(data.get("model") or "")
    meter = usage_meter({"tokens_in": data.get("tokens_in"), "tokens_out": 0,
                         "key_tier": data.get("key_tier"), "billing_type": data.get("billing_type"),
                         "billed_usd": data.get("billed_usd"), "latency_ms": data.get("latency_ms"),
                         "model_served": data.get("model_served")}, agent="embedding")
    await _log_usage({**meta, "meter": meter}, "embed", None, "embedding")
    return data.get("embeddings", [])


def last_embed_model() -> str:
    """Модель последнего ответа /v1/embed в этом процессе ("" — ещё не было)."""
    return _embed_model
