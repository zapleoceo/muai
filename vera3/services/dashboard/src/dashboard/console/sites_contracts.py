"""Типы окна «Сайты» (Cloudflare Web Analytics)."""
from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel

from dashboard.console.contracts import Availability


class Count(BaseModel):
    name: str
    views: int
    visits: int


class Vitals(BaseModel):
    """75-й перцентиль; времена в миллисекундах, CLS безразмерный."""
    lcp_ms: float | None
    inp_ms: float | None
    cls: float | None
    fcp_ms: float | None
    ttfb_ms: float | None


class SitesView(Availability):
    hint: str | None = None
    host: str
    days: int
    hosts: list[str] = []
    views: int = 0
    visits: int = 0
    pages: list[Count] = []
    referrers: list[Count] = []
    countries: list[Count] = []
    vitals: Vitals | None = None
    vitals_error: str | None = None
    fetched_at: datetime | None = None


class CfConnection(BaseModel):
    """Состояние подключения Cloudflare. Сам токен в ответ не попадает никогда."""
    connected: bool
    source: Literal["console", "server"] | None = None
    verified_at: datetime | None = None
    # после «Отключить» анализ продолжится на токене из .env сервера
    server_fallback: bool = False
