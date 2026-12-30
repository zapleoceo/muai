"""Иконка в системном трее: видно, что слушатель жив, и чем он сейчас занят.

Без неё слушатель — невидимый процесс: понять, работает он или тихо умер,
можно было только по логу. Цвет иконки отвечает на этот вопрос сразу:

| цвет | что значит |
|---|---|
| серый | тишина, слушает |
| зелёный | идёт разговор, дорожки пишутся |
| жёлтый | сеть недоступна, разговоры копятся в очереди |
| красный | устройства не слышны — чужая сессия Windows или выдернули наушники |

Трей необязателен. Нет pystray или Pillow, нет самого трея (сервер, RDP без
оболочки) — слушатель работает как раньше, просто без иконки: писать в мозг
важнее, чем показывать картинку.
"""
from __future__ import annotations

import logging
import os
import subprocess
import threading
from pathlib import Path

from vera_listener import screen
from vera_listener.pause import CHOICES
from vera_listener.status import DEAF, IDLE, OFFLINE, PAUSED, PTT, TALKING, Status

log = logging.getLogger("listener.tray")

REFRESH_S = 2.0
#: Подсказка Windows — 128 знаков вместе с нулём; длиннее pystray не принимает.
TOOLTIP_MAX = 127

_COLORS = {
    PTT: (235, 48, 125),
    IDLE: (110, 118, 129),      # серый — жив, тишина
    TALKING: (109, 214, 135),   # зелёный — идёт разговор
    OFFLINE: (255, 200, 100),   # жёлтый — очередь копится
    DEAF: (255, 120, 120),      # красный — не слышит
    PAUSED: (90, 140, 230),     # синий — запись выключена владельцем
}


def _icon_image(state: str):
    """Иконка рисуется кодом, а не файлом: один PNG в пакете — это ещё один
    путь, который ломается при упаковке, а нужен всего кружок."""
    from PIL import Image, ImageDraw

    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    color = _COLORS.get(state, _COLORS[IDLE])
    draw.ellipse((6, 6, size - 6, size - 6), fill=(*color, 255))
    # Две «волны» — узнаваемо про звук и отличает от любого другого кружка.
    draw.arc((18, 18, size - 18, size - 18), 300, 60, fill=(15, 17, 21, 255), width=5)
    draw.arc((26, 26, size - 26, size - 26), 300, 60, fill=(15, 17, 21, 255), width=4)
    return img


def write_ico(path) -> None:
    """Иконка приложения из того же кода, что рисует трей.

    Один источник правды: иначе картинка в трее и картинка в Проводнике
    разъезжаются при первой же правке. Серый вариант — «жив, тишина».
    """
    _icon_image(IDLE).save(str(path), format="ICO",
                          sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (256, 256)])


def _human(seconds: float | None) -> str:
    if seconds is None:
        return "ещё ничего"
    minutes = int(seconds // 60)
    if minutes < 1:
        return "только что"
    if minutes < 90:
        return f"{minutes} мин назад"
    return f"{minutes // 60} ч назад"


def tooltip(snap: dict) -> str:
    """Всё главное — в подсказке: трей показывает её на наведении.

    Неисправность — сразу после счётчиков, чтобы её не отрезал предел длины;
    целиком она в меню."""
    head = {
        PTT: "Вера записывает поручение • F23",
        IDLE: "Вера слушает",
        TALKING: "Вера пишет разговор",
        OFFLINE: "Вера слушает (нет сети)",
        DEAF: "Вера не слышит устройства",
        PAUSED: "Вера " + (snap.get("pause_label") or "на паузе"),
    }.get(snap["state"], "Вера слушает")
    lines = [head,
             f"отправлено: {snap['sent']}, в очереди: {snap['queued']}",
             *(f"внимание: {problem}" for problem in snap.get("problems") or ()),
             f"последняя отправка: {_human(snap['since_sent_s'])}"]
    if snap["dropped"]:
        lines.append(f"отсеяно как «не разговор»: {snap['dropped']}")
    if snap["last_error"]:
        lines.append(f"последняя ошибка: {snap['last_error'][:80]}")
    # Windows считает знаки в UTF-16: эмодзи занимает два.
    raw = "\n".join(lines).encode("utf-16-le")[:TOOLTIP_MAX * 2]
    return raw.decode("utf-16-le", errors="ignore")


def _open(path: Path) -> None:
    try:
        if os.name == "nt":
            os.startfile(str(path))  # noqa: S606 — открыть свой лог в блокноте
        else:
            subprocess.Popen(["xdg-open", str(path)])  # noqa: S603,S607
    except OSError as e:
        log.warning("не открыл %s: %s", path, e)


def _pause_action(status: Status, seconds: float | None):
    return lambda: status.pause.set(seconds)


def run(status: Status, *, log_file: Path, queue_dir: Path,
        on_quit) -> bool:
    """Показать иконку и держать её до выхода. → удалось ли вообще.

    Блокирует поток: pystray под Windows хочет свой цикл сообщений, поэтому в
    `__main__` трей живёт в ГЛАВНОМ потоке, а слушатель — в фоновом.
    """
    try:
        import pystray
    except ImportError:
        log.info("pystray не установлен — работаю без иконки в трее")
        return False

    try:
        from PIL import Image  # noqa: F401
    except ImportError:
        log.info("Pillow не установлен — работаю без иконки в трее")
        return False

    icon = pystray.Icon("vera-listener", _icon_image(IDLE), "Вера слушает")

    def _status_text(_item=None) -> str:
        lines = tooltip(status.snapshot()).split("\n")
        return lines[0] if status.pause.active() else lines[1]

    cursor = screen.create()
    screen_items = [] if cursor is None else [pystray.MenuItem(
        "Экран", lambda: cursor.set_enabled(not cursor.enabled),
        checked=lambda _item: cursor.enabled)]

    def _screen_off() -> None:
        if cursor is not None:
            cursor.set_enabled(False)

    def _problem_text(_item=None) -> str:
        # Подсказка обрезается (TOOLTIP_MAX), пункт меню — нет.
        return "внимание: " + "; ".join(status.snapshot()["problems"])

    icon.menu = pystray.Menu(
        pystray.MenuItem(_status_text, None, enabled=False),
        pystray.MenuItem(_problem_text, None, enabled=False,
                         visible=lambda _item: bool(status.snapshot()["problems"])),
        *screen_items,
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Пауза", pystray.Menu(*[
            pystray.MenuItem(label, _pause_action(status, seconds)) for label, seconds in CHOICES
        ])),
        pystray.MenuItem("Продолжить слушать", lambda: status.pause.clear(),
                         visible=lambda _item: status.pause.active()),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Открыть лог", lambda: _open(log_file)),
        pystray.MenuItem("Открыть очередь", lambda: _open(queue_dir)),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Выход", lambda: (_screen_off(), on_quit(), icon.stop())),
    )

    stop = threading.Event()

    def _refresh() -> None:
        previous = shown = None
        while not stop.wait(0.2 if status.ptt_enabled else REFRESH_S):
            snap = status.snapshot()
            try:
                if shown is None or snap["state"] != previous:
                    icon.icon = _icon_image(snap["state"])
                    previous = snap["state"]
                title = tooltip(snap)
                if icon.title != title:
                    icon.title = title
                # Меню собирается заранее; пересобираем, только когда текст сменился:
                # иначе открытое меню портилось бы каждые две секунды.
                texts = (_status_text(), _problem_text())
                if texts != shown:
                    icon.update_menu()
                    shown = texts
            except Exception as e:  # noqa: BLE001 — трей не должен ронять слушателя
                log.debug("иконка не обновилась: %s", e)
            if cursor is not None:
                try:
                    cursor.poll()
                except Exception as e:  # noqa: BLE001 — «Экран» не должен ронять трей
                    log.warning("«Экран» выключен после ошибки: %s", e)
                    _screen_off()

    threading.Thread(target=_refresh, name="tray-refresh", daemon=True).start()
    try:
        # Строка в логе — единственный способ узнать снаружи, что иконка
        # действительно поднялась: живой процесс сам по себе этого не значит,
        # без трея слушатель работает точно так же.
        log.info("иконка в трее показана")
        icon.run()
    except Exception as e:  # noqa: BLE001 — трея может не быть вовсе
        log.info("трей недоступен (%s) — работаю без иконки", e)
        return False
    finally:
        stop.set()
        _screen_off()
    return True
