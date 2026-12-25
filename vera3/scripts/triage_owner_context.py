"""Личный контекст разбора: занести в базу до выката и проверить, что код его не содержит.

Порядок (подробно — docs/brain.md, «Личный контекст разбора в базе»):

1. До выката, на сервере Веры, взять прежний `prompts.py` из истории и сверить:
   `python scripts/triage_owner_context.py --legacy /tmp/prompts_legacy.py`
   — промпт с значениями из файла совпадает с прежним побайтно.
2. Тем же вызовом с `--apply` записать значения в базу.
3. Без `--legacy` скрипт читает значения из базы и проверяет, что ни одно имя
   и ни один адрес оттуда не встречается в коде правил разбора.

Значения, имена и адреса скрипт не печатает: только состояние и число совпадений.
"""
from __future__ import annotations

import argparse
import ast
import asyncio
import re
import sys
from pathlib import Path

VERA3 = Path(__file__).resolve().parents[1]
for _src in (VERA3 / "shared", VERA3 / "services" / "brain-triage" / "src"):
    if str(_src) not in sys.path:
        sys.path.insert(0, str(_src))

from brain_triage import prompts  # noqa: E402
from brain_triage.owner_context import (  # noqa: E402
    OwnerContext,
    load_owner_context,
    parse_owner_context,
    save_owner_context,
)
from vera_shared.db.engine import close_engine  # noqa: E402

# Код правил разбора входящих: здесь не должно быть ни одного значения из базы.
RULE_FILES = (
    "services/brain-triage/src/brain_triage/prompts.py",
    "services/brain-triage/src/brain_triage/project_override.py",
    "services/brain-triage/src/brain_triage/owner_context.py",
    "services/brain-triage/src/brain_triage/postprocess.py",
    "shared/vera_shared/llm/templates_core.py",
    "shared/vera_shared/projects/rules.py",
    "shared/vera_shared/projects/source_identity.py",
    "shared/vera_shared/inbox/policy.py",
)
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_NAME = re.compile(r"\b[A-ZА-ЯЁ][a-zа-яё]{2,}\b")
_FAMILY = re.compile(r"family — ([^;]*);")


def legacy_owner_context(source: str) -> tuple[OwnerContext, str]:
    """Прежний prompts.py → (значения владельца, прежний блок «контекст + правила»)."""
    consts: dict[str, str] = {}
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            if name in ("_TRIAGE_CONTEXT", "_TRIAGE_RULES"):
                value = ast.literal_eval(node.value)
                if isinstance(value, str):
                    consts[name] = value
    if consts.keys() != {"_TRIAGE_CONTEXT", "_TRIAGE_RULES"}:
        raise ValueError("legacy file has no literal _TRIAGE_CONTEXT/_TRIAGE_RULES")
    family = _FAMILY.findall(consts["_TRIAGE_RULES"])
    if len(family) != 1:
        raise ValueError("legacy rules must name the family exactly once")
    owner = parse_owner_context({"context": consts["_TRIAGE_CONTEXT"], "family": family[0]})
    return owner, consts["_TRIAGE_CONTEXT"] + "\n" + consts["_TRIAGE_RULES"]


def same_as_legacy(owner: OwnerContext, legacy_block: str) -> bool:
    """Новый общий блок с значениями владельца == прежний блок, побайтно, в обоих шаблонах."""
    block = prompts._TRIAGE_CONTEXT + "\n" + prompts._TRIAGE_RULES
    templates = (prompts.TRIAGE_PROMPT_TEMPLATE, prompts.VOICE_TRIAGE_PROMPT_TEMPLATE,
                 prompts.TRIAGE_BATCH_PROMPT_HEADER)
    return prompts.personalize_prompt(block, owner) == legacy_block and all(
        prompts.personalize_prompt(t, owner) == t.replace(block, legacy_block, 1) for t in templates)


def personal_terms(owner: OwnerContext) -> set[str]:
    """Адреса и имена из значений владельца, которых нет в общем тексте кода."""
    generic = prompts._TRIAGE_CONTEXT + "\n" + prompts._TRIAGE_RULES
    text = owner.context + "\n" + owner.family
    emails = set(_EMAIL.findall(text))
    names = {w for w in _NAME.findall(_EMAIL.sub(" ", text)) if not re.search(rf"\b{w}\b", generic)}
    return emails | names


def leaks(terms: set[str], root: Path = VERA3) -> dict[str, int]:
    """Файл правил → сколько значений владельца в нём найдено."""
    found = {}
    for rel in RULE_FILES:
        body = (root / rel).read_text(encoding="utf-8")
        hits = sum(1 for t in terms if re.search(rf"(?<![\w@.]){re.escape(t)}(?![\w@])", body))
        if hits:
            found[rel] = hits
    return found


async def run(legacy: Path | None, *, apply: bool) -> int:
    if legacy is not None:
        owner, block = legacy_owner_context(legacy.read_text(encoding="utf-8"))
        if not same_as_legacy(owner, block):
            print("legacy: prompt differs, nothing written")
            return 1
        print("legacy: prompt identical")
        current = await load_owner_context()
        state = "absent" if current is None else ("same" if current == owner else "differs")
        print("database:", state)
        if apply and state != "same":
            await save_owner_context(owner)
            print("database: written")
    else:
        owner = await load_owner_context()
        if owner is None:
            print("database: absent")
            return 1
        print("database: present")
    terms = personal_terms(owner)
    found = leaks(terms)
    print("terms:", len(terms))
    for rel, hits in found.items():
        print("leak:", rel, hits)
    print("rule files clean" if not found else "rule files contain owner values")
    return 1 if found else 0


async def _main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--legacy", type=Path, help="prompts.py до переноса (из истории)")
    parser.add_argument("--apply", action="store_true", help="записать значения из --legacy в базу")
    args = parser.parse_args()
    if args.apply and args.legacy is None:
        parser.error("--apply needs --legacy")
    try:
        code = await run(args.legacy, apply=args.apply)
    except Exception as exc:
        raise SystemExit(f"Aborted ({type(exc).__name__}).") from None
    finally:
        await close_engine()
    raise SystemExit(code)


if __name__ == "__main__":
    asyncio.run(_main())
