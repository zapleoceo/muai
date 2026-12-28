# Значки и портреты Пульта

Рисунки не хранятся в git: репозиторий публичный. Они лежат в папке на сервере, а в коде есть только имена. Без папки Пульт работает и показывает нарисованные значки из `js/kit.js`.

Для раздела «Автоматизация» имя значка в библиотеке — `automation`. Если файла нет, Пульт рисует значок сам.

## Адрес

`GET /console/library/{kind}/{name}.webp`, где `kind` — `graphite`, `aluminum` или `avatars`, а `name` состоит из `a-z`, `0-9`, `_` и `-`. Нужен вход в Пульт, как для остальных страниц (`library_file` в `console/library.py`). Нет файла, другой `kind` или другие знаки в имени — ответ 404. Ссылка вместо файла или папки вида тоже даёт 404: файл отдаётся только из самой папки. Значки браузер хранит сутки (`private, max-age=86400`), портреты и отказы не хранит (`no-store`), поэтому после выхода портретов в кэше нет.

## Папка

| Где | Путь |
|---|---|
| Сервер | `/var/www/vera3-library`, меняется переменной `CONSOLE_LIBRARY_HOST_DIR` в окружении compose |
| Контейнер `dashboard` | `/run/library`, только чтение, переменная `CONSOLE_LIBRARY_DIR`, читает `library_dir` |

- `graphite/` и `aluminum/` — значки тёмной и светлой темы: `{значок}-{sm-24,sm-48,sm-64,64,128,256}.webp`. Файлы `sm-*` — упрощённый рисунок для мелких мест.
- `avatars/` — портреты агентов: `{portrait}-{64,128,256}.webp`, где `portrait` — `stik` (DOT), `mentor` (Duet) или `face-{семейство}` по таблице `FAMILIES` из `static/js/faces.js`. Пульт запрашивает размер 128. Адрес в коде страниц относительный (`library/…`): на `my.zapleo.com` Пульт открыт в корне сайта, и путь с `/console/` там отвечает 404.

Права: каталоги 0755, файлы 0644. Процесс в контейнере работает не от root и только читает.

Функция `has_icons` проверяет папки `graphite` и `aluminum` при каждой выдаче страницы и ставит на `<body>` атрибут `data-icons`. Без него браузер за значками не ходит. Новые файлы видны после обновления страницы, перезапуск не нужен.

## Лица моделей

Портреты нарисованы нейросетью для ИИ-агентов SinOS, это не фото людей и не логотипы. Исходники лежат в закрытом репозитории SinOS `web`, коммит `b71c72616`, папка `public/assets/ai-avatars`:

| Файл в библиотеке | Исходник |
|---|---|
| `face-opus` | `marketer.webp` |
| `face-sonnet` | `call_reviewer.webp` |
| `face-haiku` | `crm_importer.webp` |
| `face-fable` | `seller.webp` |
| `face-sol` | `automation.webp` |
| `face-astra` | `manager_assistant.webp` |
| `face-gpt` | `proofreader.webp` |
| `face-gemini` | `translator.webp` |

Подготовить размеры (нужен Pillow), `SINOS_WEB` — локальная копия репозитория, `OUT` — пустая папка вне git:

```bash
while read -r face source; do
  git -C "$SINOS_WEB" show "b71c72616:public/assets/ai-avatars/$source.webp" > "$OUT/$face.src"
  python -c "import sys; from PIL import Image; p = sys.argv[1]; im = Image.open(p + '.src').convert('RGB')
for s in (64, 128, 256): im.resize((s, s), Image.LANCZOS).save(f'{p}-{s}.webp', quality=88)" "$OUT/$face" && rm "$OUT/$face.src"
done <<'LIST'
face-opus marketer
face-sonnet call_reviewer
face-haiku crm_importer
face-fable seller
face-sol automation
face-astra manager_assistant
face-gpt proofreader
face-gemini translator
LIST
```

Перенести и проверить права:

```bash
scp "$OUT"/face-*.webp SERVER:/var/www/vera3-library/avatars/
ssh SERVER 'chmod 0644 /var/www/vera3-library/avatars/face-*.webp && ls /var/www/vera3-library/avatars/face-*-128.webp | wc -l'
```

Должно быть 8. Перезапуск не нужен, лица появятся после обновления страницы. Порядок с выкладкой любой: без файлов стоят буквы семейства.

Остальные портреты папки, кроме `stik` и `mentor`, Пульт больше не запрашивает.

## Какой значок где

Единственный список — `ICONS` в `static/js/library.js`: ключ раздела, приложения (`app:…`) или действия меню (`do:…`) и имя значка. Одно имя используется один раз, это проверяет тест. Новый раздел без строки в списке получит нарисованный значок.

`icon(name, size, art)` из `kit.js` рисует значок `art` из библиотеки, а при его отсутствии — `name`. Если файл не загрузился, пара «набор и имя» запоминается и повторно не запрашивается. Кнопка темы меняет набор без перезагрузки и забывает неудачи: незагруженные файлы запрашиваются снова. Ошибка в одном наборе не отключает другой.

Проверка: `tests/unit/test_console_library.py`, в браузере `tests/unit/test_console_library_browser.py`.
