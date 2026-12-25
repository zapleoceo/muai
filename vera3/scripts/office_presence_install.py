"""Ставит сигнал присутствия на этот компьютер: `python vera3/scripts/office_presence_install.py`.

Копирует три файла в ~/.vera/presence и дописывает хуки в ~/.claude/settings.json и в hooks.json каждой папки
Codex. Чужие настройки не трогает, прежний файл кладёт рядом с окончанием .before-vera. Повтор обновляет свои
записи, `--uninstall` убирает их, останавливает наблюдателя и удаляет его папку.
Ключей не спрашивает и не пишет: о сессиях каждой программы сообщает ключ, который в ней уже настроен."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path

from office_presence import STOP, settings_folder, start_watcher
from office_presence_watch import SERVER, access, only_one

SCRIPT = "office_presence.py"
FILES = (SCRIPT, "office_presence_state.py", "office_presence_watch.py")
OFFICE_TOOLS = "mcp__.*__(hello|inbox|post|ask_owner|event_get|room_.*|office_.*|task_.*)"
CLAUDE = ("SessionStart", "UserPromptSubmit", "PostToolUse", "Stop", "SubagentStop", "SessionEnd")
STOP_S = 20  # наблюдатель может ждать ответа сервера и списка процессов
CODEX = ("SessionStart", "UserPromptSubmit", "PostToolUse", "Stop", "Interrupt", "SubagentStop", "SessionEnd")


def interpreter() -> str:
    """Без окна консоли. Заглушка Microsoft Store ничего не запускает."""
    path = Path(sys.executable)
    windowless = path.with_name("pythonw.exe")
    path = windowless if windowless.is_file() else path
    if "windowsapps" in str(path).lower():
        raise SystemExit("Запустите установку настоящим Python, а не заглушкой Microsoft Store")
    return str(path)


def unquoted(path: str) -> str:
    """Codex на Windows не запускает команду с кавычками, поэтому путь с пробелом берётся коротким."""
    if " " not in path:
        return path
    if os.name != "nt":
        return "'" + path + "'"
    import ctypes

    buffer = ctypes.create_unicode_buffer(1024)
    ctypes.windll.kernel32.GetShortPathNameW(path, buffer, len(buffer))
    if not buffer.value or " " in buffer.value:
        raise SystemExit(f"Codex не запустит хук по пути с пробелом: {path}")
    return buffer.value


def claude_hook(script: Path) -> dict:
    # async: сессия хука не ждёт
    return {"type": "command", "command": interpreter(), "args": ["-I", "-S", str(script), "claude"],
            "async": True, "timeout": 10}


def codex_hook(script: Path) -> dict:
    return {"type": "command", "command": f"{unquoted(interpreter())} -I -S {unquoted(str(script))} codex", "timeout": 3}


def merged(settings: dict, events: tuple[str, ...], hook: dict | None) -> dict:
    """Настройки без прежних записей Веры и, если hook задан, с новыми."""
    hooks = {}
    for event, groups in (settings.get("hooks") or {}).items():
        kept = []
        for group in groups:
            rest = [one for one in group.get("hooks", []) if SCRIPT not in json.dumps(one)]
            if rest or not group.get("hooks"):
                kept.append({**group, "hooks": rest} if group.get("hooks") else group)
        if kept:
            hooks[event] = kept
    for event in events if hook else ():
        group = {"matcher": OFFICE_TOOLS} if event == "PostToolUse" else {}
        hooks.setdefault(event, []).append({**group, "hooks": [hook]})
    result = {key: value for key, value in settings.items() if key != "hooks"}
    return {**result, "hooks": hooks} if hooks else result


def update(path: Path, events: tuple[str, ...], hook: dict | None) -> bool:
    before = path.read_text(encoding="utf-8-sig") if path.is_file() else ""
    settings = json.loads(before or "{}")
    if not isinstance(settings, dict):
        raise SystemExit(f"{path}: ожидался объект JSON, файл не изменён")
    after = merged(settings, events, hook)
    if after == settings:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    if before and SCRIPT not in before:  # повтор не затирает файл, каким он был до Веры
        shutil.copy2(path, path.with_name(path.name + ".before-vera"))
    draft = path.with_name(path.name + ".vera-new")
    draft.write_text(json.dumps(after, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    draft.replace(path)
    return True


def stop_watcher(folder: Path) -> bool:
    """Просит наблюдателя выйти и ждёт этого. True: он работал."""
    if not folder.is_dir():
        return False
    if lock := only_one(folder):
        lock.close()
        return False
    until = time.monotonic() + STOP_S
    (folder / STOP).touch()
    try:
        while (lock := only_one(folder)) is None:
            if time.monotonic() > until:
                raise SystemExit(f"Наблюдатель не остановился за {STOP_S} с, повторите команду")
            time.sleep(0.2)
        lock.close()
    finally:
        (folder / STOP).unlink(missing_ok=True)
    return True


def codex_homes(extra: list[str]) -> list[Path]:
    named = [*extra, os.environ.get("CODEX_HOME") or "", str(Path.home() / ".codex")]
    return list(dict.fromkeys(Path(one).resolve() for one in named if one and Path(one).is_dir()))


def warn_without_key(kind: str, folder: Path) -> None:
    if access(kind, folder) is None:
        settings = folder / "config.toml" if kind == "codex" else "~/.claude.json"
        print(f"  Статус будет «Неизвестно», пока вы не добавите в {settings} подключение {SERVER} с ключом: "
              "пример в vera3/docs/agent-room.md, раздел «Подключение».")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--uninstall", action="store_true")
    parser.add_argument("--codex-home", action="append", default=[], help="ещё одна папка Codex")
    options = parser.parse_args(argv)
    target = Path.home() / ".vera" / "presence"
    ran = stop_watcher(target)
    if not options.uninstall:
        target.mkdir(parents=True, exist_ok=True)
        for name in FILES:
            shutil.copyfile(Path(__file__).with_name(name), target / name)
        if ran:  # открытые сессии не должны пропасть до своего следующего события
            start_watcher(target, interpreter())
    script = target / SCRIPT
    claude = settings_folder("claude") / "settings.json"
    changed = update(claude, CLAUDE, None if options.uninstall else claude_hook(script))
    print(f"Claude Code: {'обновлено' if changed else 'без изменений'}, {claude}")
    if not options.uninstall:
        warn_without_key("claude", claude.parent)
    for home in codex_homes(options.codex_home):
        changed = update(home / "hooks.json", CODEX, None if options.uninstall else codex_hook(script))
        print(f"Codex: {'обновлено' if changed else 'без изменений'}, {home / 'hooks.json'}")
        if changed and not options.uninstall:
            print("  Откройте Codex и один раз подтвердите новые хуки: до этого он их не запускает.")
        if not options.uninstall:
            warn_without_key("codex", home)
    if options.uninstall:
        shutil.rmtree(target, ignore_errors=True)
        print(f"Наблюдатель остановлен, папка удалена: {target}")
        print("  Перезапустите открытые Claude Code и Codex: они могут помнить прежние хуки.")


if __name__ == "__main__":
    main()
