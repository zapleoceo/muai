"""Пороги покрытия ПО ПАКЕТАМ, а не один процент на весь репозиторий.

Гейт `--cov-fail-under=70` считался по двум пакетам из двенадцати
(`vera_shared` и `gateway`), то есть описывал 38.8% продового кода. У
дашборда, триажа, поиска, бота и всех ингесторов пола не было вовсе:
регресс там ворота не останавливали.

Один общий процент это не чинит — сильный пакет маскирует слабый. Поэтому
у каждого свой пол, чуть ниже факта. Это храповик: поднимать цифры можно и
нужно, опускать — только осознанно, отдельной строкой в диффе.

Запуск (после pytest с --cov-report=xml):
    python scripts/check_coverage.py coverage.xml
"""
from __future__ import annotations

import sys
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path

#: пакет → минимальный процент покрытия строк.
#: Пол = факт минус 2 пункта. Справа факт: master 73dee1646, run 51778717803,
#: job test 160078307712 (2026-12-25).
FLOORS: dict[str, int] = {
    "vera_shared":       95,   # 97.2
    "gateway":           94,   # 96.7
    "media-worker":      91,   # 93.7
    "mcp":               93,   # 95.6
    "mcp-hub":           92,   # 94.9
    "dispatcher":        91,   # 93.4
    "brain-triage":      84,   # 86.4
    "ingestor-slack":    80,   # 82.0
    "brain-search":      93,   # 95.1
    "ingestor-trello":   62,   # пакет удаляется (#836), пол не менялся
    "dashboard":         92,   # 94.1
    "bot-telegram":      85,   # 87.9
    "ingestor-gmail":    79,   # 81.4
    "ingestor-telegram": 80,   # 82.8
}

TOTAL_FLOOR = 92               # 94.6


def package_of(filename: str) -> str | None:
    """`shared/vera_shared/...` → vera_shared; `services/<pkg>/src/...` → <pkg>."""
    parts = Path(filename).parts
    if not parts:
        return None
    if parts[0] == "shared":
        return "vera_shared"
    if parts[0] == "services" and len(parts) > 1:
        return parts[1]
    return None


def collect(xml_path: Path) -> dict[str, tuple[int, int]]:
    """пакет → (покрытых строк, всего строк)."""
    root = ET.parse(xml_path).getroot()
    agg: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for cls in root.iter("class"):
        pkg = package_of(cls.get("filename", ""))
        if pkg is None:
            continue
        for line in cls.iter("line"):
            agg[pkg][1] += 1
            if line.get("hits") != "0":
                agg[pkg][0] += 1
    return {k: (v[0], v[1]) for k, v in agg.items()}


def main(argv: list[str]) -> int:
    xml_path = Path(argv[1] if len(argv) > 1 else "coverage.xml")
    if not xml_path.exists():
        print(f"нет {xml_path} — прогони pytest с --cov-report=xml", file=sys.stderr)
        return 2

    got = collect(xml_path)
    failed: list[str] = []
    total_hit = total_all = 0

    print(f"{'пакет':22} {'покрыто':>14}  {'факт':>6}  {'пол':>5}")
    for pkg, floor in sorted(FLOORS.items()):
        hit, all_ = got.get(pkg, (0, 0))
        total_hit += hit
        total_all += all_
        if all_ == 0:
            # Пакет не попал в --cov: гейт бы молча ослаб именно так, как
            # это уже произошло с девятью пакетами.
            failed.append(f"{pkg}: нет данных, пакет не измеряется")
            print(f"{pkg:22} {'—':>14}  {'—':>6}  {floor:4}%  ← НЕ ИЗМЕРЯЕТСЯ")
            continue
        pct = 100 * hit / all_
        mark = "" if pct >= floor else "  ← НИЖЕ ПОЛА"
        print(f"{pkg:22} {hit:6}/{all_:<7} {pct:5.1f}%  {floor:4}%{mark}")
        if pct < floor:
            failed.append(f"{pkg}: {pct:.1f}% < {floor}%")

    total_pct = 100 * total_hit / max(total_all, 1)
    print(f"\n{'ИТОГО':22} {total_hit:6}/{total_all:<7} {total_pct:5.1f}%  {TOTAL_FLOOR:4}%")
    if total_pct < TOTAL_FLOOR:
        failed.append(f"итого: {total_pct:.1f}% < {TOTAL_FLOOR}%")

    if failed:
        print("\nПокрытие упало:", file=sys.stderr)
        for f in failed:
            print(f"  - {f}", file=sys.stderr)
        return 1
    print("\nвсе пороги пройдены")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
