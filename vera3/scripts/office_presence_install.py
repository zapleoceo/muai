"""Ставит сигнал присутствия на этот компьютер: `python vera3/scripts/office_presence_install.py`.

Копирует три файла в ~/.vera/presence и дописывает хуки в ~/.claude/settings.json и в hooks.json каждой папки
Codex. Чужие настройки не трогает, прежний файл кладёт рядом с окончанием .before-vera. Повтор обновляет свои
записи, `--uninstall` убирает их. Ключей не спрашивает и не пишет: наблюдатель берёт уже настроенный."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

SCRIPT = "office_presence.py"
FILES = (SCRIPT, "office_presence_state.py", "office_presence_watch.py")
OFFICE_TOOLS = "mcp__.*__(hello|inbox|post|ask_owner|event_get|room_.*|office_.*|task_.*)"
CLAUDE = ("SessionStart", "UserPromptSubmit", "PostToolUse", "Stop", "SubagentStop", "SessionEnd")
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
    if before:
        shutil.copy2(path, path.with_name(path.name + ".before-vera"))
    draft = path.with_name(path.name + ".vera-new")
    draft.write_text(json.dumps(after, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    draft.replace(path)
    return True


def codex_homes(extra: list[str]) -> list[Path]:
    named = [*extra, os.environ.get("CODEX_HOME") or "", str(Path.home() / ".codex")]
    return list(dict.fromkeys(Path(one).resolve() for one in named if one and Path(one).is_dir()))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--uninstall", action="store_true")
    parser.add_argument("--codex-home", action="append", default=[], help="ещё одна папка Codex")
    options = parser.parse_args(argv)
    target = Path.home() / ".vera" / "presence"
    if not options.uninstall:
        target.mkdir(parents=True, exist_ok=True)
        for name in FILES:
            shutil.copyfile(Path(__file__).with_name(name), target / name)
    script = target / SCRIPT
    claude = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "settings.json"
    changed = update(claude, CLAUDE, None if options.uninstall else claude_hook(script))
    print(f"Claude Code: {'обновлено' if changed else 'без изменений'}, {claude}")
    for home in codex_homes(options.codex_home):
        changed = update(home / "hooks.json", CODEX, None if options.uninstall else codex_hook(script))
        print(f"Codex: {'обновлено' if changed else 'без изменений'}, {home / 'hooks.json'}")
        if changed and not options.uninstall:
            print("  Откройте Codex и один раз подтвердите новые хуки: до этого он их не запускает.")


if __name__ == "__main__":
    main()
