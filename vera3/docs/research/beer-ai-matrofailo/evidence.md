# Доказательства доработки №1 и передача PM

Карточка `muai-beer-ai-matrofailo-style-research-sol-20261230`, проект **muai**.
Пакет `research-draft-2`, проверка 29.12.2026 UTC.
Документ заменяет отчёт research-draft-1: старые команды с /tmp не запускались
в этой доработке. Предыдущий отчёт доступен в PR #1364 на исходном SHA.

## Версия и границы результата

GitHub чтением подтвердил открытый, не слитый
[PR #1364](https://github.com/zapleoceo/muai/pull/1364),
ветка `office/muai/run-703648`, head
`a211f23d4675a59acdaf39b9c234fa49ed68ecbf`.
Документы предыдущей сдачи были в каталоге, переносить их не требовалось.
Это исходная версия, **не SHA текущих изменений и не production**.
Git не использован; итоговые файлы публикует брокер.
Текущий SHA, CI и выпуск после этих изменений должен вернуть исполнитель Офиса.

Правила прочитаны: CLAUDE.md, VERA.md, conventions.md,
office-access-library.md#muai, coordination-protocol.md,
beer-ai-acceptance.md. Проверены исходники контракта подписи/недели выпуска,
редактора и существующие тесты отправки.
Запрещённые файлы и workflow не изменялись, пакеты не устанавливались.

Изменения: офлайн-скрипт проверки метаданных и расчёта раздельных окон,
13 проверок, корпус 191 строка, таблица всех 47 доступных пар метрик,
ручные решения по 14 текстам; уточнён черновик восьми учебных пар для v8.
Боевой редактор не обновлён, новая конфигурация/расписание не созданы.
0 достойных тем означает skip без картинки/поста в подготовленном дополнении;
исполнение этого правила действующим v8 здесь не проверено.

## Источники и доступ

Прочитан [комментарий 8198831395](https://github.com/zapleoceo/muai/pull/1364#issuecomment-8198831395)
через GitHub fetch_pr_comments; получены 191 строка и семь URL источников.
Отбор 131 — автоматический. Сохранены метаданные, без полных чужих текстов.
Время среза по DOT — 30.12.2026 03:29 ICT, точное время каждого измерения
неизвестно. Округление просмотров не выдаётся за точность платформы.

Локальный PSV (UTF-8, LF, конечный LF) имеет SHA-256
`9a54e4dd80e8a61e0d4718762acabe599ea24e0e40ace0f7e335ede05185f74f`.
В комментарии указан иной SHA CSV:
`e6acbfaed00e0b06f99a2af8f05b7ca98ab1e840bfaaec25a479245e20f7e2ed`.
Он не воспроизведён из опубликованного блока; оригинальный CSV-файл не получен,
его сериализация неизвестна. Совпадение байтов не заявляется.
Первый тест ошибочно ожидал SHA исходного CSV: 1 failed, 6 passed.
После отделения локального PSV от недоступного CSV тест закрепляет
локальные байты; строки данных не менялись ради прохождения проверки.
Полный итоговый набор: 13 passed, 0 failed, 0 skipped.

Веб-чтение начальной страницы
[Telemoon](https://telemoon.app/channel/imatrofai/posts) успешно, кеш «yesterday».
Ручные решения и их ограничения: [manual-review.md](manual-review.md).
Повторные открытия следующих адресов вернули `not accessible via this tool`:

- https://telemoon.app/channel/imatrofai/posts?before=3268
- https://telemoon.app/channel/imatrofai/posts?before=3235
- https://telemoon.app/channel/imatrofai/posts?before=3264
- https://tgchannels.org/channel/imatrofai?lang=all&start=3217
- https://tgchannels.org/channel/imatrofai?lang=all&start=3178
- https://tgchannels.org/channel/imatrofai?lang=all&start=3125
- https://tgchannels.org/channel/imatrofai?lang=all&start=3076
- https://tgchannels.org/channel/imatrofai
- https://t.me/s/imatrofai?before=3218

Это ограничения текущего инструмента; HTTP-статусы первичных сайтов не измерены.
Нельзя переносить HTTP 200 из чтения DOT на этот прогон.
Метрики из кеша не смешивались с исходным срезом; расширение не подтверждено.

Офис: вызов `vera_room_8c7bf0b0504a_task_get` для этой карточки, events=30.
Пульт: вызов `vera_hub_vera__memory__pult_catalog`, search=studio/agents.
Оба вернули `MCP tool call requires approval, but approval policy is never`.
Автоматическая проверка одобрения отклонила чтение карточки и каталога Пульта.
Запрет не обходился. История/решения, назначение Sol, текущий v8/CAS,
привязки, права и расписание не прочитаны. Дубли не связаны.
Запись в карточку и отправка PM через Офис не выполнены;
этот отчёт передаёт исполнитель Офиса.

## Воспроизводимые проверки

Из корня проекта, исходники каталога стоят первыми в PYTHONPATH:

```sh
PYTHONPATH="$PWD/vera3/scripts:$PWD/vera3/shared:$PWD/vera3/tests" \
  /opt/aibroker-test-envs/muai/cf9fa085572a2a94/venv/bin/python -m pytest \
  -p no:cacheprovider --basetemp="$TMP/beer-corpus-pytest" \
  -o tmp_path_retention_policy=none -o tmp_path_retention_count=0 \
  vera3/tests/unit/test_beer_ai_corpus.py
```

**13 passed, 0 failed, 0 skipped.**
Проверены количество/уникальность, локальный digest, раздельные окна,
исключение рекламы, неизвестные и нулевые значения, запрет нулевого знаменателя,
дубли, отрицательные/нечисловые счётчики, неверные колонки и неполные строки.
Сырой лог: `$TMP/beer-corpus-pytest-final.log`.
Первый неуспешный прогон: `$TMP/beer-corpus-pytest.log`.

```sh
PYTHONPATH="$PWD/vera3/scripts:$PWD/vera3/shared:$PWD/vera3/tests:$PWD/vera3/services/dashboard/src:$PWD/vera3/services/mcp/src:$PWD/vera3/services/bot-telegram/src:$PWD/vera3/services/ingestor-telegram/src" \
  /opt/aibroker-test-envs/muai/cf9fa085572a2a94/venv/bin/python -m pytest \
  -p no:cacheprovider --basetemp="$TMP/beer-contract-pytest" \
  -o tmp_path_retention_policy=none -o tmp_path_retention_count=0 \
  vera3/tests/unit/test_editor_public_news.py \
  vera3/tests/unit/test_editor_cover.py \
  vera3/tests/unit/test_editor_media.py \
  vera3/tests/unit/test_beer_ai_standing_post.py \
  vera3/tests/integration/test_editor_post_pg.py
```

**88 passed, 0 failed, 1 skipped**, 101.87 s.
Пропущен PostgreSQL-сценарий `test_parallel_requests_two_loops_and_restart`:
БД здесь нет; проверяется только CI.
Сырой лог: `$TMP/beer-contract-pytest.log`.
Итого двух окончательных прогонов: **101 passed, 0 failed, 1 skipped**.
Это синтетические тесты существующего контракта, не приёмка качества редактора.

```sh
/opt/aibroker-test-envs/muai/cf9fa085572a2a94/venv/bin/python -m ruff check \
  vera3/scripts/beer_ai_corpus.py vera3/tests/unit/test_beer_ai_corpus.py
/opt/aibroker-test-envs/muai/cf9fa085572a2a94/venv/bin/python vera3/scripts/beer_ai_corpus.py
```

Ruff **0.7.4**, All checks passed. Расчёт: 191/131/47/29,
медианы total views 3850 и 24h views 3580, отдельно.
Результат расчёта: [metrics.md](metrics.md).
Временный JSON: `$TMP/beer-corpus-summary.json`.
TMP в этом окружении: `/var/lib/aibroker/executor-workspaces/muai/.agent-home/tmp`.
Сырые логи не включены в документацию проекта и не писались в /tmp.

## Запрос координатору и незавершённые шаги

**Проект:** muai. **Роль:** broker-codex, работа для назначенного Codex Sol;
регистрацию и назначение Sol подтверждает PM.
**Операция:** координатору передать запрос владельцу ресурса Офис/Пульт:
разрешённое чтение этой карточки, её истории/решений и связанных карточек;
чтение существующего staff-beer-ai v8 с актуальным CAS и привязанными документами.
Нужны цель роста, источники, права и расписание; секреты не нужны.
**Среда:** Офис и Пульт muai; сравнение в изолированном прогоне без отправки.
**Срок:** до окончания этой карточки, без бессрочных прав.
Справочник: [доступы muai](../../office-access-library.md#muai).

Вариант без выдачи новых прав: PM/DOT возвращает в эту карточку экспорт
конкретной версии v8/CAS и историю решений без секретов, связывает дубли;
уполномоченный читатель предоставляет доступные оригиналы публичного корпуса
для анализа (не полные копии в репозитории) и оригинальный CSV для сверки digest.
Sol завершает ручной отбор минимум 100, разбор сильных/слабых случаев,
анализ принятой группы и сравнение 3–5 свежих новостей с первоисточниками.
PM/DOT применяет проверенное дополнение только к существующему v8 с новым CAS
при необходимости, читает обратно и подтверждает использование.

**Приёмка не пройдена.** Выпуск, production-версия и обучение не подтверждены.
Нет результатов свежих прогонов до/после и доказательств работы нового правила skip.
Следующий шаг PM — восстановить указанные чтения либо предоставить
операторский экспорт, затем продолжить эту карточку; не закрывать её по пилоту,
метаданным, зелёным тестам или промежуточному PR.
