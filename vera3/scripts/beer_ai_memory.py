"""Предварительная проверка и точечная обработка истории BEER AI в приватной памяти."""
from __future__ import annotations

import argparse
import asyncio
import json
import sys

from vera_shared.db.engine import close_engine
from vera_shared.knowledge.beer_replay import Refused, replay
from vera_shared.knowledge.facts_pass import error_kind


async def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--chat-id", required=True, type=int, help="Полный отрицательный ID супергруппы")
    parser.add_argument("--through-id", required=True, type=int, help="Верхняя граница events.id включительно")
    parser.add_argument("--expect", required=True, type=int, help="Проверенное количество событий")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Только проверка (по умолчанию)")
    mode.add_argument("--apply", action="store_true", help="Записать проверенные изменения")
    args = parser.parse_args(argv)
    try:
        counts = await replay(args.chat_id, args.through_id, args.expect, apply=args.apply)
    except Refused as error:
        print(str(error), file=sys.stderr)
        return 1
    except Exception as error:
        # Сообщения драйвера могут содержать тексты сообщений и параметры SQL.
        print(error_kind(error), file=sys.stderr)
        return 1
    finally:
        await close_engine()
    print(json.dumps({"apply": args.apply, **counts}, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
