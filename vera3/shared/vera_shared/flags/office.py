"""Переключатели Офиса: карточки, выдача работы, исполнители Брокера, приём почты."""
from __future__ import annotations

from vera_shared.flags.spec import Flag

#: службы, где работает общий код Офиса; у всех одно значение из якоря compose `x-office-env`
OFFICE = ("dashboard", "dispatcher", "mcp", "bot-telegram", "finance")
#: службы с кодом Входящих; якорь `x-inbox-env`
INBOX = ("dashboard", "dispatcher", "finance")
_BOT = ("bot-telegram",)
_PULT = ("dashboard",)

FLAGS = (
    Flag("OFFICE_ROOM", "text", "main", "Комната карточек Офиса", (*OFFICE, "ingestor-telegram", "brain-triage")),
    Flag("OFFICE_AUTO_PICKUP", "toggle", "on", "Новые карточки можно брать из общей очереди", OFFICE),
    Flag("OFFICE_SELF_PICKUP", "text", "muai",
         "Проекты через запятую, где исполнители берут карточки сами; пусто возвращает прежнюю раздачу", OFFICE),
    Flag("OFFICE_DISPATCH_CANARY", "text", "", "Проекты через запятую, где диспетчер рассылает предложения", OFFICE),
    Flag("OFFICE_EXECUTOR_TIERS", "text", "", "Очередность исполнителей: `имя:primary` через запятую", OFFICE),
    Flag("OFFICE_PM_BATCHES", "mode", "off", "Смежные готовые карточки выдаются пачкой", OFFICE,
         ("off", "shadow", "on"), until="2027-03-31"),
    Flag("OFFICE_BROKER_RUN_QUOTA", "text", "", "Оценка расхода одной карточки, `5h:10,week:2`; пусто — оценка кода", OFFICE),
    Flag("STALL_EXCLUDE_PROJECTS", "text", "Lamas,Sintegrum,SinHRM,ИИ-звонилка",
         "Проекты, которые не считаются зависшими; пусто — считаются все", OFFICE),
    Flag("CONSOLE_WORK_PROJECTS", "text", "", "Рабочие проекты через запятую; пусто — список в коде", OFFICE),
    Flag("CONSOLE_WORK_HOSTS", "text", "", "Рабочие хосты через запятую; пусто — список в коде", OFFICE),
    Flag("PM_ENGINE", "mode", "off", "PM как роль движка: работает, доделывает начатое или выключен",
         ("dashboard", "dispatcher", "mcp", "bot-telegram"), ("off", "on", "drain"), until="2027-03-31"),
    Flag("OFFICE_QA_ENGINE", "mode", "off", "ОТК: цикл в mcp, роль движка в dashboard или одна проба",
         ("dashboard", "mcp", "bot-telegram"), ("off", "on"), pattern=r"\S+@[0-9a-f]{40}", until="2027-03-31"),
    Flag("OFFICE_DISPATCH", "mode", "old", "Диспетчер раундов; new пока останавливает запуск", _BOT,
         ("old", "shadow", "new"), until="2027-03-31"),
    Flag("OFFICE_OFFER_MISSED", "toggle", "off", "Предлагать старые карточки, которых исполнителям не предлагали", _BOT),
    Flag("OFFICE_BROKER_PROJECT_ACCESS", "mode", "none", "Как серверный исполнитель доказывает доступ к проекту", _BOT,
         ("none", "attested")),
    Flag("OFFICE_BROKER_AUTOSCALE", "mode", "off", "Число серверных исполнителей по ресурсам и лимитам", _BOT,
         ("off", "shadow", "on"), until="2027-03-31"),
    Flag("OFFICE_BROKER_SCALE_MAX", "text", "4", "Потолок серверных исполнителей, целое от 1 до 10", _BOT),
    Flag("OFFICE_BROKER_RUN_PEAK_MB", "text", "", "Оценка пика памяти одного прогона, МБ; пусто — оценка кода", _BOT),
    Flag("OFFICE_BROKER_HOST_RESERVE_MB", "text", "", "Запас памяти сервера, МБ; пусто — запас в коде", _BOT),
    Flag("OFFICE_BROKER_GITHUB_REPOS", "text", "", "Репозитории проектов для PR, `проект=владелец/имя`", _BOT),
    Flag("OFFICE_BROKER_RELEASE_OWNER", "text", "", "Кто получает просьбу выпустить PR исполнителя", _BOT),
    Flag("OFFICE_AUTO_RELEASE", "text", "",
         "Где сервер сам выпускает PR по зелёному CI: репозитории или `репозиторий#PR` через запятую",
         ("mcp", "bot-telegram")),
    Flag("OFFICE_NOTICE_CUTOVER_UTC", "text", "", "С какого времени бот шлёт отчёты о закрытии; пусто — не шлёт",
         ("mcp", "bot-telegram")),
    Flag("OFFICE_NOTICE_ROOM_PERMITS", "toggle", "off", "Разрешение на личный отчёт о закрытии из комнаты", ("mcp",)),
    Flag("OFFICE_OWNER_DISPATCH_CHATS", "text", "", "Чаты, где слова владельца принимаются как поручение",
         ("mcp", "bot-telegram", "ingestor-telegram"), deployed="-1002884053196"),
    Flag("OFFICE_OWNER_VOICE_PRINCIPALS", "text", "sim", "Кто передаёт голос владельца", ("mcp",)),
    Flag("OFFICE_EXECUTOR_TOOLS", "text", "", "Кому открыты инструменты исполнителя; пусто — никому", ("mcp",)),
    Flag("OFFICE_ACCESS_TOOLS", "text", "", "Кому открыты инструменты проверки доступа; пусто — никому", ("mcp",)),
    Flag("OFFICE_FORGET_SESSIONS", "mode", "off", "Удаление давно молчащих регистраций", _PULT, ("off", "dry_run", "on")),
    Flag("OFFICE_DASHBOARD_FIXED_FILE_PROBE", "toggle", "off", "Проба передачи встроенного файла", _PULT, until="2027-03-31"),
    Flag("OFFICE_DASHBOARD_FILE_UPLOADS", "toggle", "off", "Загрузка своих файлов в Офис", (),
         gaps={"dashboard": "выключено намеренно, пока не все отдающие файлы службы проверяют получателя"}),
    Flag("OFFICE_ACTIVE_WINDOW_HOURS", "number", "72", "Сколько часов видна карточка проекта «только активные»", _PULT),
    Flag("OFFICE_EXCLUDE_PREFIXES", "text", "SIN-,STEP-", "Карточки с этими префиксами не входят в отчёт Офиса", _PULT),
    Flag("OFFICE_EXCLUDE_PROJECTS", "text", "Sintegrum,ИИ-звонилка,SIN,STEP", "Проекты вне отчёта Офиса", _PULT),
    Flag("OFFICE_ACTIVE_ONLY_PROJECTS", "text", "Orchestra,Lamas,SinHRM", "Проекты, где в отчёте только активные карточки", _PULT),
    Flag("OFFICE_JANITOR_REPOS", "text", "", "Репозитории, чьи PR проверяет сторож карточек; пусто — список в коде", OFFICE),
    Flag("OFFICE_MAIL_INTAKE", "mode", "off", "Письма GitHub о падении CI становятся событиями Офиса", INBOX,
         ("off", "dry", "on")),
    Flag("OFFICE_MAIL_ACCOUNTS", "text", "", "Ящики приёма почты; пусто — приём ничего не берёт", INBOX),
    Flag("OFFICE_MAIL_REPOS", "text", "", "Репозитории приёма почты; пусто — список в коде", INBOX),
)
