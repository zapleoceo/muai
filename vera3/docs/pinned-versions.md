# Закреплённые версии библиотек

Образы и CI ставят одни и те же версии, включая транзитивные. `pyproject.toml` говорит, что службе нужно,
файлы ниже говорят, какая именно версия ставится.

| Файл | Что в нём |
|---|---|
| `shared/constraints/base.txt` | Все пакеты служб, кроме pydantic. Сам по себе не используется |
| `shared/constraints/default.txt` | `base.txt` и pydantic 2.14.4: все службы, кроме двух ниже |
| `shared/constraints/instagrapi.txt` | `base.txt` и pydantic 2.13.5: `dashboard` и `dispatcher` |
| `scripts/ci_constraints.txt` | Пакеты только для тестов и проверок CI, в образы не попадают |

Начальный набор снят 25.12.2026 с работающих контейнеров, версии тестовых пакетов взяты из журнала CI того же дня.

**Почему pydantic двух версий.** instagrapi 3.1.0 требует `pydantic<2.14`. Он нужен пульту, а образ диспетчера
ставит пакет пульта. Уйдёт instagrapi из зависимостей пульта: переведите оба Dockerfile и CI на `default.txt`
отдельной правкой и удалите `instagrapi.txt`.

Job'ы `test-shard` и `console-e2e` держат все службы в одном окружении, поэтому берут `instagrapi.txt`.
С pydantic 2.14.4 в CI проверяются типы и собираются образы, но полный набор тестов на нём не идёт.

## Что проверяет CI

- `scripts/ci_check_pins.py` запускается после установки в `ci_install.sh` и сверяет каждый установленный пакет
  с файлами. Нет закреплённой версии или стоит другая: установка падает с именем пакета.
- `tests/unit/test_pinned_versions.py` проверяет, что закреплены все зависимости из `pyproject.toml`,
  а Dockerfile ставят пакеты со своим файлом.

## Как обновить

Обновление идёт отдельным PR, без другой работы: первый выпуск пересобирает все образы на Python.

1. Поменяйте версию в `base.txt`. pydantic и pydantic-core меняются вместе: каждая версия pydantic требует свою core.
2. Проверьте, что набор ставится на Linux, из папки `vera3`, для каждой затронутой службы:

   ```bash
   uv pip compile shared/pyproject.toml -c shared/constraints/default.txt \
     --python-platform x86_64-manylinux_2_28 --python-version 3.12
   ```

   У остальных служб уберите строку `vera-shared` из списка: этого пакета нет в PyPI.
3. Новый пакет, в том числе транзитивный, допишите туда же. Его имя и версию назовёт упавшая установка в CI.
4. После выпуска сравните с контейнером: `docker exec vera3-gateway pip freeze`.

## Что не закреплено

- Базовые образы `python:3.12-slim` и `node:24-bookworm-slim`, пакеты apt.
- Сборщики пакетов hatchling и setuptools: pip ставит их во временное окружение на время сборки, в образе их нет.
- `ingestor-trello` и `ingestor-instagram`: выключены и удаляются.

`ingestor-whatsapp` и `ingestor-zalo` написаны на Node. `npm ci` ставит точные версии из `package-lock.json`,
файлы этой страницы им не нужны.
