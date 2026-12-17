"""HTML страницы «Локации»: без внешних карт и тайлов, координаты никуда не уходят."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from dashboard.render import esc, local_dt

SVG_W, SVG_H, PAD = 520, 260, 14


def track_svg(points: list[tuple[datetime, float, float]]) -> str:
    """Схема маршрута за сутки в рамке точек (не карта): север сверху."""
    if not points:
        return '<p class="muted">за сутки точек нет</p>'
    lats, lons = [p[1] for p in points], [p[2] for p in points]
    lo_lat, hi_lat, lo_lon, hi_lon = min(lats), max(lats), min(lons), max(lons)
    span_lat, span_lon = (hi_lat - lo_lat) or 1e-6, (hi_lon - lo_lon) or 1e-6

    def xy(lat: float, lon: float) -> tuple[float, float]:
        return (PAD + (lon - lo_lon) / span_lon * (SVG_W - 2 * PAD),
                SVG_H - PAD - (lat - lo_lat) / span_lat * (SVG_H - 2 * PAD))

    coords = [xy(p[1], p[2]) for p in points]
    line = " ".join(f"{x:.1f},{y:.1f}" for x, y in coords)
    ex, ey = coords[-1]
    return (f'<svg viewBox="0 0 {SVG_W} {SVG_H}" width="100%" role="img" '
            f'aria-label="маршрут за сутки"><polyline points="{line}" fill="none" '
            f'stroke="currentColor" stroke-width="2"/><circle cx="{ex:.1f}" cy="{ey:.1f}" r="5"/></svg>')


def _state(d: dict[str, Any]) -> str:
    if d["revoked"]:
        return "отозвано"
    return "включено" if d["enabled"] else "выключено"


def _last(d: dict[str, Any]) -> str:
    if d["last"] is None:
        return "—"
    ts, lat, lon, acc = d["last"]
    tail = "" if acc is None else f", ±{acc:.0f} м"
    return f"{local_dt(ts)} · {lat:.5f}, {lon:.5f}{tail}"


def locations_body(devices: list[dict[str, Any]],
                   tracks: dict[str, list[tuple[datetime, float, float]]]) -> str:
    if not devices:
        return "<h1>Локации</h1><p class=\"muted\">Устройств нет. Сбор выключен, пока владелец не подключит устройство.</p>"
    cards = []
    for d in devices:
        cards.append(
            f'<section class="card"><h2>{esc(d["label"] or d["device_id"])}</h2>'
            f'<p class="muted">{esc(d["kind"])} · {_state(d)}</p>'
            f'<p>Последняя точка: {_last(d)}</p>'
            f'{track_svg(tracks.get(d["device_id"], []))}</section>')
    return "<h1>Локации</h1>" + "".join(cards)
