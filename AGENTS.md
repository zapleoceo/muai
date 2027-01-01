# Vera 3 / muai

Vera помогает Дмитрию вести дела с учётом событий, людей, проектов и целей.
В `vera3/` находятся сервисы Vera, Офис с карточками поручений и Пульт управления.
В `vera-listener/` находится слушатель разговоров.

- **Документация:** [обзор production](VERA.md), [карта документов](vera3/docs/README.md), [стиль и тесты](vera3/docs/conventions.md).
- **Перед push:** из git-корня `bash vera3/scripts/preflight.sh --quick`; дополнительные правила — [проверка перед отправкой](.claude/rules/before-push.md).
- **Затронутые тесты:** из git-корня `bash vera3/scripts/preflight.sh --fast`; полный набор и покрытие проверяет CI.
- **Сторож документации:** `cd vera3 && PYTHONPATH="$PWD" python -m pytest tests/unit/test_docs_index.py -p no:cacheprovider -q`.
- **Каталог брокера без git:** проверь изменённые Python-файлы с параметрами из `vera3/scripts/ci_gate_ruff.sh` и `ci_gate_vulture.sh`. Укажи PM команды, passed/failed/skipped, версию и недоступные проверки. Сырые логи храни в `$TMP`, отчёт верни в карточку.
- **CI и выпуск:** следуй [процедуре выпуска](vera3/docs/coordination-protocol.md#выпуск-порученных-изменений) и [текущему deploy](vera3/docs/deploy-ops.md#auto-deploy); gate-проверки не ослабляй.
- **Production:** сверь `deployed-sha` с SHA слияния и успешный `HTTPS probe` (200 или 303) в задании `deploy`.
- **Документационный gate:** правки `vera3/services/` и `vera3/shared/` сопровождай правкой `vera3/docs/` в том же PR.
