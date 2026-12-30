"""Тесты под изменённые файлы: самые связанные первыми, по одному файлу, в пределах времени.

    python affected_tests.py BASE HEAD [--limit СЕКУНД] [--deep]      # из корня репозитория

Код возврата: 0 — всё связанное прошло, 1 — есть новое падение, 3 — падений нет, но часть
не проверена (список напечатан). Тест, который так же падает на BASE, отправку не держит.

--deep — для пакета релиза: связь ищется через любое число импортов, первое падение не прерывает
прогон, а рядом с новым падением назван PR.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter, defaultdict
from collections.abc import Iterable
from pathlib import Path

PROJECT = "vera3"
SOURCE = re.compile(r"^vera3/(?:shared|scripts|services/[^/]+/src|tests(?:/[a-z]+)?)/(.+)\.py$")
TEST = re.compile(r"^vera3/tests/(?:.*/)?test_[^/]+\.py$")
BROWSER = re.compile(r'^\s*(?:from|import) playwright|importorskip\("playwright', re.M)
BASE_LIMIT_S = 25.0
TEST_S = 0.3  # оценка на тест, пока файла нет в замерах
FILE_LIMIT_S = 60.0  # для --deep: один файл шёл 12 минут и закрыл собой 730 других
#: Общие сторожа: обходят весь код или сверяют общие правила, поэтому ломаются от чужих файлов, а по импортам
#: их не найти. Идут первыми, быстрые раньше. Новый такой тест добавляйте сюда. Цепочке миграций нужна база.
GUARDS = tuple(f"vera3/tests/{name}.py" for name in (
    "unit/test_docs_index", "unit/test_graph_boundary", "unit/test_room_transitions", "unit/test_memory_entry",
    "unit/test_crypto", "unit/test_timeutil", "unit/test_prompt_json_builders",
    "unit/test_console_no_dangling_references", "unit/test_flags_registry", "unit/test_room_source_kind",
    "unit/test_console_static_layout", "unit/test_mask_then_cut", "unit/test_office_offer_batches",
    "unit/test_knowledge_candidates", "unit/test_console_library", "unit/test_office_file_barrier",
    "unit/test_supervision_history", "integration/test_migration_chain_pg"))
_FROM = re.compile(r"^[ \t]*from ([\w.]+) import (\([^)]*\)|[^\n#]*)", re.M)
_IMPORT = re.compile(r"^[ \t]*import (\w+)", re.M)
_BY_NAME = re.compile(r"import_module\(\s*['\"](\w+)['\"]")
_CASE = re.compile(r"^\s*(?:async )?def test_", re.M)
_DOTTED = re.compile(r"\w+(?:\.\w+)+")


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True, encoding="utf-8").stdout


def references(text: str) -> set[str]:
    """Модули, которые файл называет: импорты и пути вида `пакет.модуль.имя`."""
    found = {*_IMPORT.findall(text), *_BY_NAME.findall(text)}
    for source, names in _FROM.findall(text):
        found |= {source, *(f"{source}.{name}" for name in re.findall(r"\w+", names))}
    for dotted in set(_DOTTED.findall(text)):
        parts = dotted.split(".")
        found |= {".".join(parts[:n]) for n in range(2, len(parts) + 1)}
    return found


def module_name(path: str) -> str:
    match = SOURCE.match(path)
    return match[1].removesuffix("/__init__").replace("/", ".") if match else ""


def by_file_name(path: str) -> bool:
    """Скрипты и данные тест называет именем файла, а не импортом."""
    return not path.endswith(".md") and (not module_name(path) or path.startswith(f"{PROJECT}/scripts/"))


def ranked(changed: list[str], tests: dict[str, str], timings: dict[str, float]) -> list[str]:
    """Изменённые тесты, затем `test_<имя модуля>.py`, затем самые связанные."""
    modules, files = set(), set()
    for path in changed:
        if TEST.match(path) or path.endswith(".md"):
            continue
        if name := module_name(path):
            modules.add(name)
        if by_file_name(path):
            files.add(path.rsplit("/", 1)[-1])
    own = {f"test_{name.rsplit('.', 1)[-1]}.py" for name in modules}
    score: Counter[str] = Counter()
    for path, text in tests.items():
        score[path] = len(references(text) & modules) + sum(name in text for name in files)
        if path.rsplit("/", 1)[-1] in own:
            score[path] += 100
        if path in changed:
            score[path] += 1000
    return sorted((p for p in tests if score[p]),
                  key=lambda p: (-score[p], timings.get(p.removeprefix(f"{PROJECT}/"), 1.0), p))


def links(sources: dict[str, str], changed: list[str]) -> dict[str, set[str]]:
    """Файл → файлы, которые он использует."""
    modules = {name: path for path in [*sources, *changed] if (name := module_name(path))}
    named = [path for path in changed if by_file_name(path)]
    graph = {}
    for path, text in sources.items():
        used = {modules[name] for name in references(text) if name in modules}
        if TEST.match(path):
            # Миграции тест читает папкой, по имени файла их не найти.
            used |= {other for other in named if other.rsplit("/", 1)[-1] in text
                     or (other.endswith(".sql") and "migrations" in text)}
        graph[path] = used - {path}
    return graph


def distances(start: list[str], graph: dict[str, set[str]]) -> dict[str, int]:
    """Через сколько связей достижим каждый файл."""
    found = dict.fromkeys(start, 0)
    layer, step = set(start), 0
    while layer:
        step += 1
        layer = {other for path in layer for other in graph.get(path, ())} - found.keys()
        found |= dict.fromkeys(layer, step)
    return found


def ranked_deep(changed: list[str], tests: dict[str, str], graph: dict[str, set[str]],
                timings: dict[str, float]) -> list[str]:
    """Общие сторожа, изменённые тесты, затем все, до которых изменение доходит через импорты.

    Внутри двух последних групп первыми те, что на секунду работы вернее поймают поломку: близкие
    к изменённому файлу, если от него зависит мало тестов, и быстрые."""
    users: dict[str, set[str]] = defaultdict(set)
    for path, used in graph.items():
        for other in used:
            users[other].add(path)
    cost = {p: 1 + max(timings.get(p.removeprefix(f"{PROJECT}/"), 0.0), TEST_S * len(_CASE.findall(text)))
            for p, text in tests.items()}
    chance: Counter[str] = Counter()
    for path in changed:
        far = distances([path], users)
        layers: dict[int, list[str]] = defaultdict(list)
        for test in far.keys() & tests.keys():
            layers[far[test]].append(test)
        seen = 0.0
        for step in sorted(layers):
            seen += sum(cost[test] for test in layers[step])
            chance.update(dict.fromkeys(layers[step], 1 / seen))
    guards = [p for p in GUARDS if p in tests]
    rest = sorted((p for p in tests if chance[p] and p not in GUARDS),
                  key=lambda p: (p not in changed, -chance[p] / cost[p], p))
    return guards + rest


def merged_prs(base: str, head: str) -> dict[str, set[str]]:
    """PR пакета и файлы каждого, по коммитам слияния release_train.sh."""
    found = {}
    for line in _git("log", "--first-parent", "--merges", "--format=%H %s", f"{base}..{head}").splitlines():
        if number := re.search(r"#\d+", line):
            sha = line.split()[0]
            found[number[0]] = set(_git("diff", "--name-only", "--no-renames", f"{sha}^1", sha).splitlines())
    return found


def suspects(test: str, graph: dict[str, set[str]], prs: dict[str, set[str]]) -> str:
    """Чьи изменённые файлы использует тест: до трёх PR, ближайшие первыми."""
    far = distances([test], graph)
    near = sorted((min((far[path], path) for path in files & far.keys()), pr)
                  for pr, files in prs.items() if files & far.keys())
    return ", ".join(f"{pr} ({path.removeprefix(f'{PROJECT}/')})" for (_, path), pr in near[:3]) or "PR не определён"


def needs_ci(path: str, text: str) -> bool:
    """Без базы и браузера такие файлы только пропускаются."""
    return ("/integration/" in path and os.environ.get("RUN_INTEGRATION_TESTS") != "1") or (
        (path.endswith("_browser.py") or BROWSER.search(text) is not None) and os.environ.get("CONSOLE_E2E") != "1")


class Watch:
    """Плагин pytest: останавливает по времени и отделяет падения от нехватки библиотек."""

    def __init__(self, deadline: float) -> None:
        self.deadline = deadline
        self.failed: list[str] = []
        self.missing = ""
        self.cut = False

    def pytest_runtest_logstart(self) -> None:
        self.cut = self.cut or time.monotonic() > self.deadline

    def pytest_runtest_protocol(self, item) -> bool | None:
        if self.cut:
            item.session.shouldstop = "время вышло"
            return True
        return None

    def pytest_collectreport(self, report) -> None:
        if report.failed:
            name = re.search(r"No module named '(\w+)", str(report.longrepr))
            if name and not _ours(name[1]):
                self.missing = name[1]
            else:
                self.failed.append(report.nodeid)

    def pytest_runtest_logreport(self, report) -> None:
        if report.failed and report.nodeid not in self.failed:
            self.failed.append(report.nodeid)


def _ours(module: str) -> bool:
    return any(Path().glob(f"shared/{module}")) or any(Path().glob(f"services/*/src/{module}")) \
        or any(Path("tests").rglob(f"{module}.py"))


def _sqlite_without_disk_journal() -> None:
    """Базе теста не нужна защита от сбоя питания, а на занятом диске таблицы создавались до 10 секунд на тест."""
    try:
        from sqlalchemy import event
        from sqlalchemy.engine import Engine
    except ImportError:
        return

    @event.listens_for(Engine, "connect")
    def _quick(connection, _record) -> None:
        if "sqlite" in type(connection).__module__:
            cursor = connection.cursor()
            cursor.execute("PRAGMA synchronous=OFF")
            cursor.execute("PRAGMA journal_mode=MEMORY")
            cursor.close()


def run(paths: list[str], limit: float, *, to_the_end: bool = False) -> tuple[list[str], dict[str, str], list[str]]:
    """Гоняет файлы по очереди, обычно до первого с падением. Возвращает падения, причины «не проверено» и
    файлы, которые дошли до конца."""
    import pytest

    _sqlite_without_disk_journal()
    deadline = time.monotonic() + limit
    failed: list[str] = []
    unchecked: dict[str, str] = {}
    done: list[str] = []
    for path in paths:
        if failed and not to_the_end:
            unchecked[path] = "сначала исправьте упавшее"
            continue
        if time.monotonic() > deadline:
            unchecked[path] = "не хватило времени"
            continue
        watch = Watch(min(deadline, time.monotonic() + FILE_LIMIT_S) if to_the_end else deadline)
        pytest.main(["-q", "--no-header", "--tb=short", "-p", "no:cacheprovider", "-W", "ignore",
                     "-o", "asyncio_mode=strict", path], plugins=[watch])
        failed += watch.failed
        if watch.missing:
            unchecked[path] = f"нет библиотеки {watch.missing}"
        elif watch.cut:
            unchecked[path] = "не хватило времени" if time.monotonic() > deadline else "файл идёт дольше минуты"
        else:
            done.append(path)
    return failed, unchecked, done


def run_apart(project: Path, files: list[str], limit: float) -> tuple[set[str], set[str]]:
    """Те же файлы отдельным процессом в другой копии. Возвращает падения и файлы, до которых не дошло."""
    with tempfile.TemporaryDirectory(prefix="push-report-") as folder:
        report = Path(folder) / "report.json"
        try:
            subprocess.run([sys.executable, str(Path(__file__).resolve()), "--files", *files, "--report", str(report),
                            "--limit", str(limit)], cwd=project, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=limit + 10, check=False)
        except subprocess.TimeoutExpired:
            return set(), set(files)
        if not report.exists():
            return set(), set(files)
        failed, unchecked = json.loads(report.read_text(encoding="utf-8"))
        return set(failed), set(unchecked)


def failing_on_base(base: str, failed: list[str], limit: float) -> tuple[set[str], set[str]]:
    """Какие из упавших тестов падают и без этого изменения, например из-за Windows, и что сверить не успели."""
    folder = Path(tempfile.mkdtemp(prefix="push-base-"))
    try:
        _git("worktree", "add", "-q", "--detach", str(folder / "w"), base)
        project = folder / "w" / PROJECT
        files = [f for f in _files(failed) if (project / f).exists()]
        return run_apart(project, files, limit) if files else (set(), set())
    finally:
        subprocess.run(["git", "worktree", "remove", "--force", str(folder / "w")], capture_output=True, check=False)
        shutil.rmtree(folder, ignore_errors=True)


def _files(tests: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(name.split("::")[0] for name in tests))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("commits", nargs="*", metavar="BASE HEAD")
    parser.add_argument("--limit", type=float, default=40.0)
    parser.add_argument("--deep", action="store_true")
    parser.add_argument("--files", nargs="+", default=[])
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    if args.files:
        failed, skipped, _ = run(args.files, args.limit, to_the_end=True)
        args.report.write_text(json.dumps([failed, list(skipped)]), encoding="utf-8")
        return 0

    base, head = args.commits
    changed = _git("diff", "--name-only", "--no-renames", base, head, "--", PROJECT).splitlines()
    sources = {p: Path(p).read_text(encoding="utf-8", errors="replace")
               for p in _git("ls-files", "--", PROJECT if args.deep else f"{PROJECT}/tests").splitlines()
               if p.endswith(".py") and Path(p).exists()}
    tests = {p: text for p, text in sources.items() if TEST.match(p)}
    timings_file = Path(PROJECT, "tests/ci_shard_timings.json")
    timings = json.loads(timings_file.read_text(encoding="utf-8")) if timings_file.exists() else {}
    graph = links(sources, changed) if args.deep else {}
    order = ranked_deep(changed, tests, graph, timings) if args.deep else ranked(changed, tests, timings)
    if not order:
        print("связанных тестов нет")
        return 0
    if any(importlib.util.find_spec(name) is None for name in ("pytest", "pytest_asyncio")):
        print(f"НЕ ПРОВЕРЕНО: связанных файлов с тестами {len(order)}, но не установлен pytest или pytest-asyncio")
        return 3
    prs = merged_prs(base, head) if args.deep else {}

    unchecked = {p: "нужна база или браузер" for p in order if needs_ci(p, tests[p])}
    local = [p.removeprefix(f"{PROJECT}/") for p in order if p not in unchecked]
    os.chdir(PROJECT)
    failed, skipped, finished = run(local, args.limit, to_the_end=args.deep)
    # Тесты идут из vera3, а списки выше — от корня репозитория
    unchecked |= {f"{PROJECT}/{p}": why for p, why in skipped.items()}
    done = {f"{PROJECT}/{p}" for p in finished}
    spare = max(BASE_LIMIT_S, args.limit / 4)
    known, uncompared = failing_on_base(base, failed, spare) if failed else (set(), set())
    new = [name for name in failed if name not in known]
    # Файл, который проходит отдельно, упал из-за соседей по процессу или нагрузки: пакет в этом не виноват.
    again, unrepeated = run_apart(Path(), _files(new), spare) if args.deep and new else (set(new), set())
    print(f"\nтесты: связанных файлов {len(order)}, проверено {len(done)}")
    if args.deep:
        for title, group in (("общие сторожа", {*GUARDS} & {*order}), ("изменённые тесты", {*changed} - {*GUARDS})):
            files = [p for p in order if p in group]
            print(f"тесты: {title} — проверено {len(done.intersection(files))} из {len(files)}")
        late = sum(why == "не хватило времени" for why in unchecked.values())
        print(f"тесты: не успело файлов {late}. Это не полный CI, он идёт после отправки")
    for reason in dict.fromkeys(unchecked.values()):
        names = [p.rsplit("/", 1)[-1] for p, why in unchecked.items() if why == reason]
        print(f"НЕ ПРОВЕРЕНО ({reason}): {len(names)} — {', '.join(names[:8])}{' …' if len(names) > 8 else ''}")
    guilty = [name for name in new if name in again or name.split("::")[0] in unrepeated]
    for name in failed:
        file = name.split("::")[0]
        if name in known:
            print(f"падало и до изменения: {name}")
        elif name not in guilty:
            print(f"упал один раз, отдельно проходит: {name}")
        else:
            print(f"УПАЛ: {name}" + (" (сравнить с базой не успели)" if file in uncompared else "")
                  + (f" — {suspects(f'{PROJECT}/{file}', graph, prs)}" if args.deep else ""))
    if guilty:
        return 1
    return 3 if unchecked else 0


if __name__ == "__main__":
    sys.exit(main())
