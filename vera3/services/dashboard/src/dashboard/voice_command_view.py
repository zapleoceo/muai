"""Разметка страницы голосовой просьбы `/voice/commands/{command_id}`."""
from __future__ import annotations

from typing import Any
from urllib.parse import quote

from vera_shared.redact import redact_secrets
from vera_shared.voice_command_audio import VoiceCommandView
from vera_shared.voice_commands import event_text

from dashboard.render import esc, local_dt
from dashboard.ui.components import kv_block

_EVENT_PREFIX = event_text("x")[:-1]
_DELETED_BY = {"owner": "владельцем", "retention": "по сроку хранения"}


def recognized_text(view: VoiceCommandView) -> str:
    """Поручение из очереди, а после ответа (там оно стёрто) — из события."""
    if view.command.instruction:
        return view.command.instruction
    content = (view.event.content_text if view.event is not None else "") or ""
    return content.removeprefix(_EVENT_PREFIX)


def _fragment_html(fragment: list[dict[str, Any]]) -> str:
    if not fragment:
        return '<p class="muted">фрагмента нет</p>'
    lines = "".join(
        f"<li><span class=\"muted\">{float(line.get('start') or 0):.1f}–"
        f"{float(line.get('end') or 0):.1f} с</span> "
        f"{esc(redact_secrets(str(line.get('text') or '')))}</li>"
        for line in fragment)
    return f"<ul>{lines}</ul>"


def _player(command_id: str, view: VoiceCommandView) -> str:
    clip = view.clip
    if clip is None:
        return '<p class="muted">клип ещё не загружен</p>'
    if clip.deleted_at is not None:
        by = _DELETED_BY.get(clip.deleted_reason or "", esc(clip.deleted_reason or "—"))
        return (f'<p class="muted">клип удалён {local_dt(clip.deleted_at, "datetime")} '
                f'({by})</p>')
    base = f"/voice/commands/{esc(quote(command_id, safe=''))}"
    return (f'<audio controls preload="none" src="{base}/audio.wav"></audio>'
            f'<p class="muted">{clip.duration_ms / 1000:.1f} с · {clip.size_bytes} байт</p>'
            f'<form method="post" action="{base}/audio/delete" class="inline">'
            f'<button type="submit" class="secondary">Удалить клип</button></form>')


def voice_command_page(command_id: str, view: VoiceCommandView) -> str:
    meta: dict[str, Any] = (view.event.metadata_ if view.event is not None else None) or {}
    source: dict[str, Any] = view.command.source or {}
    confidence = view.command.confidence
    pairs = [
        ("когда сказано", local_dt(view.command.spoken_at, "datetime")),
        ("guard", esc(f"{source.get('guard') or '—'} (v{source.get('guard_version') or '—'})")),
        ("уверенность", "—" if confidence is None else f"{confidence:.2f}"),
        ("сомнения", esc(", ".join(map(str, source.get("doubts") or [])) or "—")),
        ("приложение", esc(source.get("app") or "—")),
    ]
    event_link = ("" if view.command.event_id is None else
                  f' · <a href="/events/{view.command.event_id}">событие</a>')
    return f"""
        <p class="crumb"><a href="/events">← во входящее</a>{event_link}</p>
        <h2>Голосовая просьба</h2>
        {kv_block(pairs)}
        <h3>Распознано</h3>
        <div class="body-text">{esc(redact_secrets(recognized_text(view)))}</div>
        <h3>Фрагмент</h3>
        {_fragment_html(meta.get("fragment") or [])}
        <h3>Запись</h3>
        {_player(command_id, view)}
    """
