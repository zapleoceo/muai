#!/bin/bash
# vera3-monitor: каждые 5 минут проверяет состояние стека и шлёт алерт в
#                Telegram при поломке. Throttle: один alert per key per 30 min.
#                Расхождение миграций — техническое: идёт в Офис (post_office).
#
# Установка — крон зовёт ЭТОТ файл прямо из развёрнутого дерева:
#   crontab -e → */5 * * * * bash /var/www/vera3/scripts/vera3-monitor.sh >> /var/log/vera3-monitor.log 2>&1
#
# Через `bash <путь>`, а не напрямую: так запуск не зависит от бита +x,
# который легко потерять при переносе дерева, — а потеряв его, крон замолчал
# бы точно так же тихо, как молчал прибитый список контейнеров.
#
# Копии в /usr/local/bin быть не должно. До 28.08.2026 крон запускал именно её,
# а деплой обновлял только /var/www/vera3/scripts/ — то есть правка в
# репозитории на живой монитор не влияла вовсе, и заметить это было нечем.
# Сюда же относится порядок редиректов: `2>&1 >> file` уводит stderr в почту
# крона, а не в лог, поэтому сначала файл, потом `2>&1`.
#
# Конфиг — берётся из /var/www/vera3/infra/.env (TELEGRAM_BOT_TOKEN, OWNER_TELEGRAM_ID).
set -u

ENV_FILE="${ENV_FILE:-/var/www/vera3/infra/.env}"
STATE_DIR="${STATE_DIR:-/var/lib/vera3-monitor}"
LOG_TAG="vera3-monitor"
COMPOSE_DIR="${COMPOSE_DIR:-/var/www/vera3/infra}"

# ─── состав стека: что должно быть поднято ──────────────────────────────────
# Список сервисов берётся из compose, а НЕ из перечня имён в этом файле.
# Прибитый список бьёт дважды, и оба раза молча.
#
# 27.08.2026 деплой оставил снесёнными media-worker, ingestor-trello и
# bot-telegram; поднялись они только через 15 часов.
#   * media-worker и ingestor-trello в списке НЕ ЧИСЛИЛИСЬ — про них монитор
#     не сказал ни слова, распознавание стояло всю ночь, и нашлось это по
#     логу крона доливки, который упирался в мёртвый контейнер.
#   * bot-telegram в списке был, и монитор честно прислал 6 тревог за 15
#     часов. Но в тех же тревогах стоял vera3-ingestor-instagram — сервис,
#     давно снятый и забытый в списке. Сообщение выглядело шумом про
#     instagram, его так и прочли: instagram убрали из списка, тревога
#     позеленела, а мёртвый bot-telegram остался мёртвым.
#
# Отсюда правило: список берётся из compose. Тогда снятый сервис уходит из
# охраны сам, и в тревоге не может оказаться имени, которое нечего чинить.
#
# Функция ничего не решает про алерты — печатает по строке на проблему. Так её
# гоняет тест с подставным docker (`vera3-monitor.sh --check-containers`), не
# поднимая ни env-файла, ни postgres, ни telegram.
# Тело в скобках, а не в фигурных: это подоболочка, поэтому `cd` ниже не
# утекает в остальной скрипт. Заходим в каталог ОДИН раз и падаем громко, если
# не вышло. Прежний вариант делал `cd` в каждой итерации через `&&`: не сработай
# он там, `running` осталось бы ПУСТЫМ, `[ "" -lt 1 ]` ругнулось бы в stderr и
# вернуло ложь — и сервис молча не засчитался бы как проблемный. Ровно тот
# класс тихого «всё хорошо», ради которого вся эта функция и переписана.
# Нашло ревью.
check_containers() (
    local spec svc want running problems=0
    cd "$COMPOSE_DIR" 2>/dev/null || {
        echo "нет каталога $COMPOSE_DIR — проверять состав стека не по чему"
        exit 1
    }
    # Число реплик — из compose, а не из головы: 3 живых из 5 у brain-triage
    # это тихая потеря 40% пропускной способности, и её надо видеть.
    # `// 1` в jq не считает 0 ложью, поэтому осознанный `replicas: 0` не
    # превращается в 1 и не даёт вечную тревогу о выключенном сервисе.
    local filter='.services | to_entries[] | "\(.key) \(.value.deploy.replicas // 1)"'
    spec=$(docker compose config --format json 2>/dev/null | jq -r "$filter" 2>/dev/null)
    if [ -z "$spec" ]; then
        # Пустой ответ — это НЕ «всё хорошо». Так выглядит мёртвый демон docker,
        # сломанный compose-файл или отсутствующий jq. Промолчать здесь значит
        # снять охрану со всего стека ровно тогда, когда она нужнее всего.
        echo "состав стека не читается из $COMPOSE_DIR (docker, compose-файл или jq)"
        exit 1
    fi
    # Через here-string, не через конвейер: `while` за пайпом уходит в
    # подоболочку, и счётчик problems терялся бы вместе с ней.
    while read -r svc want; do
        [ -z "$svc" ] && continue
        running=$(docker compose ps --status running -q "$svc" 2>/dev/null | grep -c .)
        if [ "$running" -lt "$want" ]; then
            echo "$svc: живых контейнеров $running из $want"
            problems=$(( problems + 1 ))
        fi
    done <<< "$spec"
    # Цена всей проверки — 3.3с на 12 сервисов (замер на сервере, 28.08):
    # отдельный вызов `docker compose ps` на сервис по 0.23с. Раз в 5 минут это
    # около процента времени, и ради простоты оно того стоит.
    [ "$problems" -eq 0 ]
)

# Сверка миграций живёт отдельным скриптом: её же зовёт deploy.sh.
check_migrations() { bash "$(dirname "$0")/check_migrations.sh"; }

describe_oom() {
    awk '
        tolower($0) ~ /out of memory: killed process/ {
            killed++
            if (tolower($0) ~ /memory cgroup/) limited++
        }
        tolower($0) ~ /oom-kill:/ { diagnostics++ }
        END {
            if (killed) {
                printf "За последний час ядро остановило процессы из-за нехватки памяти (%d).", killed
                if (limited)
                    printf " Из-за лимита памяти группы процессов — %d.", limited
                printf "\nПроверьте перезапуски служб и доступную память.\n"
            } else if (diagnostics) {
                print "За последний час ядро зафиксировало нехватку памяти. В журнале пока нет сведений об остановленных процессах."
            }
        }'
}

if [ "${1:-}" = "--check-oom" ]; then
    describe_oom
    exit
fi

if [ "${1:-}" = "--check-migrations" ]; then
    check_migrations
    exit $?
fi

if [ "${1:-}" = "--check-containers" ]; then
    check_containers
    exit $?
fi

mkdir -p "$STATE_DIR"

if [ ! -f "$ENV_FILE" ]; then
    logger -t "$LOG_TAG" "env file $ENV_FILE missing — aborting"
    exit 1
fi

TELEGRAM_BOT_TOKEN=$(grep ^TELEGRAM_BOT_TOKEN "$ENV_FILE" | cut -d= -f2-)
OWNER_TELEGRAM_ID=$(grep ^OWNER_TELEGRAM_ID "$ENV_FILE" | cut -d= -f2-)

if [ -z "$TELEGRAM_BOT_TOKEN" ] || [ -z "$OWNER_TELEGRAM_ID" ]; then
    logger -t "$LOG_TAG" "TELEGRAM_BOT_TOKEN or OWNER_TELEGRAM_ID empty"
    exit 1
fi

THROTTLE_MIN=30  # дефолт; переопределяется настройкой monitor_throttle_min

# ─── setting(key, default) ──────────────────────────────────────────────────
# Читает значение из app_control (редактируется в дашборде /settings).
# Пусто/ошибка → default. Так пороги и частота алертов меняются без передеплоя.
setting() {
    local key="$1"; local def="$2"; local v
    v=$(docker exec vera3-postgres psql -U vera -d vera -tAc \
        "SELECT value FROM app_control WHERE key='${key}'" 2>/dev/null | tr -d '[:space:]')
    if [ -z "$v" ]; then echo "$def"; else echo "$v"; fi
}

# Глобальная частота повтора алертов — из настройки (дефолт 30 мин).
THROTTLE_MIN=$(setting monitor_throttle_min 30)

# Сколько ПОДРЯД идущих неудачных проверок нужно, чтобы поднять алерт.
# Монитор крутится раз в 5 мин, поэтому 2 = реальная авария заметна через
# ~10 мин, а разовая моргнувшая проверка молчит. Без этого ночью шло по
# паре сообщений в час: пустой час → alert, следующее сообщение → recover,
# и так по кругу (recover стирает state-файл, поэтому throttle не спасал).
FAIL_STREAK=$(setting monitor_fail_streak 2)

# Сколько ПОДРЯД идущих УСПЕШНЫХ проверок нужно, чтобы объявить восстановление.
# Симметрично FAIL_STREAK и по той же причине: 2026-09-02 память скакала
# 31% <-> 95% каждые 10-20 минут (llama-server грузится, ловит OOM, грузится
# снова), и на каждый скачок уходила пара сообщений — 14 штук за 5 часов.
# Одна удачная выборка не значит, что авария кончилась; три подряд (15 мин)
# уже значат.
OK_STREAK=$(setting monitor_ok_streak 3)

# ─── streak-счётчики подряд идущих провалов ─────────────────────────────────
bump_streak() {   # key → печатает новое значение
    local f="$STATE_DIR/${1}.streak" n=0
    [ -f "$f" ] && n=$(cat "$f" 2>/dev/null || echo 0)
    n=$(( n + 1 ))
    echo "$n" > "$f"
    echo "$n"
}
clear_streak() { rm -f "$STATE_DIR/${1}.streak"; }
bump_ok()      { local f="$STATE_DIR/${1}.ok" n=0
                 [ -f "$f" ] && n=$(cat "$f" 2>/dev/null || echo 0)
                 n=$(( n + 1 )); echo "$n" > "$f"; echo "$n"; }
clear_ok()     { rm -f "$STATE_DIR/${1}.ok"; }

# Текст простой, без parse_mode: угловая скобка в имени ящика или контейнера
# роняла бы отправку. Адрес с токеном уходит в curl через stdin (-K -), чтобы
# его не было ни в списке процессов, ни в журнале. Успех — только ok:true.
post_telegram() {
    local title="$1" msg="$2" text reply
    printf -v text '%s\n%s' "$title" "$msg"
    reply=$(printf 'url = "https://api.telegram.org/bot%s/sendMessage"\n' "$TELEGRAM_BOT_TOKEN" |
        curl -s -m 10 -K - \
             --data-urlencode "chat_id=${OWNER_TELEGRAM_ID}" \
             --data-urlencode "text=$text" 2>/dev/null)
    [[ "$reply" == *'"ok":true'* ]]
}

# ─── post_office(key, событие, текст) ───────────────────────────────────────
# Чисто техническое расхождение разбирает координатор, а не владелец: сообщение
# уходит в комнату Офиса для dot (vera_shared.office.monitor_notice). Повтор с тем
# же ключом, событием и часом второго сообщения не создаёт. Не 0 — не доставлено:
# состояние не меняем, следующий запуск монитора повторит.
post_office() {
    docker exec vera3-bot-telegram python -m vera_shared.office.monitor_notice \
        "monitor:$1:$2:$(date -u +%Y%m%d%H)" "$3" >/dev/null 2>&1 && return 0
    logger -t "$LOG_TAG" "OFFICE not delivered ($1), will retry: $3"
    return 1
}

# ─── alert(key, message, [throttle_min], [min_streak]) ──────────────────────
# Молчит пока провалов подряд меньше min_streak, и пока с прошлого алерта по
# этому key не прошло throttle минут.
alert() {
    local key="$1"
    local msg="$2"
    local throttle="${3:-$THROTTLE_MIN}"   # опц. кастомный throttle в минутах
    local min_streak="${4:-$FAIL_STREAK}"
    local state_file="$STATE_DIR/$key"
    local now streak
    streak=$(bump_streak "$key")
    clear_ok "$key"           # авария продолжается — серия успехов прервана
    if [ "$streak" -lt "$min_streak" ]; then
        logger -t "$LOG_TAG" "ALERT held ($key, streak $streak/$min_streak): $msg"
        return
    fi
    now=$(date +%s)
    if [ -f "$state_file" ]; then
        local last
        last=$(cat "$state_file")
        local diff=$(( (now - last) / 60 ))
        if [ "$diff" -lt "$throttle" ]; then
            logger -t "$LOG_TAG" "ALERT throttled ($key, $diff min ago): $msg"
            return
        fi
    fi
    # Brief return to normal must not reset the non-critical reminder clock.
    if [[ "$key" == disk_warn || "$key" == migrations_drift ]]; then
        if [[ "$throttle" -gt 0 && ! -f "$state_file" && -f "$state_file.last" ]]; then
            local sent_at
            read -r sent_at < "$state_file.last"
            if [[ "$sent_at" =~ ^[0-9]+$ ]] && (( now - sent_at < 3600 )); then return; fi
        fi
    fi
    # Отметки ставятся только после подтверждённой доставки, иначе повтор на
    # следующем проходе.
    if [ "$key" = migrations_drift ]; then
        post_office "$key" "$(head -c 16 "$state_file.signature")" "$msg" || return
    elif ! post_telegram "⚠️ Вера" "$msg"; then
        logger -t "$LOG_TAG" "OWNER not delivered ($key), will retry: $msg"
        return
    fi
    if [[ "$key" == disk_warn || "$key" == migrations_drift ]]; then
        echo "$now" > "$state_file.last"
    fi
    echo "$now" > "$state_file"
    if [ "$key" = migrations_drift ]; then
        # A -> B -> A during one deploy must not send a third notice.
        printf '%s %s\n' "$now" "$(cat "$state_file.signature")" >> "$state_file.history"
        awk -v cut="$((now - 43200))" '$1 > cut' "$state_file.history" > "$state_file.history.tmp" &&
            mv "$state_file.history.tmp" "$state_file.history"
    fi
    logger -t "$LOG_TAG" "ALERT $key: $msg"
}

# ─── recover(key) ────────────────────────────────────────────────────────────
# Если когда-то был алерт по key, а сейчас всё OK — шлём recovery и чистим.
# `quiet` = не слать сообщение, только погасить алерт: для парных ключей
# (mem_warn + mem_critical), где иначе уходят два одинаковых «recovered».
recover() {
    local key="$1"
    local msg="$2"
    local quiet="${3:-}"
    local state_file="$STATE_DIR/$key"
    clear_streak "$key"       # проверка прошла — серия провалов прервана
    [ -f "$state_file" ] || { clear_ok "$key"; return; }
    local ok
    ok=$(bump_ok "$key")
    if [ "$ok" -lt "$OK_STREAK" ]; then
        logger -t "$LOG_TAG" "RECOVER held ($key, ok $ok/$OK_STREAK): $msg"
        return
    fi
    if [ "$key" = migrations_drift ]; then
        post_office "$key" ok "$msg" || return
    elif [ -z "$quiet" ] && ! post_telegram "✅ Вера · восстановление" "$msg"; then
        logger -t "$LOG_TAG" "OWNER not delivered ($key recovery), will retry: $msg"
        return
    fi
    rm -f "$state_file"; clear_ok "$key"
    logger -t "$LOG_TAG" "RECOVER $key: $msg"
}

# Usage and projected runway describe one disk incident. Keep the previous
# timestamps across deployments so an active incident is not announced again.
check_disk_pressure() {
    local pct="$1" days="$2" threshold="$3"
    local warn="$STATE_DIR/disk_warn" critical="$STATE_DIR/disk_critical"
    local ok_min="$OK_STREAK" warn_min="$FAIL_STREAK"
    (( warn_min < 3 )) && warn_min=3
    (( ok_min < 6 )) && ok_min=6
    if [ -f "$STATE_DIR/disk_runway" ]; then
        if [ ! -f "$warn" ] || [ "$STATE_DIR/disk_runway" -nt "$warn" ]; then
            mv "$STATE_DIR/disk_runway" "$warn"
        else
            rm -f "$STATE_DIR/disk_runway"
        fi
        clear_ok disk_warn
    fi
    if (( pct >= 92 )); then
        clear_ok disk_warn
        # A first critical reading and escalation to near-full bypass warning cooldown.
        local repeat="$THROTTLE_MIN"
        (( repeat < 180 )) && repeat=180
        if (( pct >= 97 )) && [ ! -f "$critical.full" ]; then
            repeat=0
        fi
        alert disk_critical "Диск / заполнен на $pct%. Критически мало места." "$repeat" 1
        if (( pct >= 97 )) && [ -f "$critical" ]; then touch "$critical.full"; fi
        return
    fi
    if [ -f "$critical" ]; then
        if (( pct >= 90 )); then
            clear_ok disk_critical
            return
        fi
        # Downgrade only after a stable drop. Never report recovery twice.
        if (( $(bump_ok disk_critical) < OK_STREAK )); then return; fi
        mv "$critical" "$warn"
        rm -f "$critical.full"
        clear_streak disk_critical
        clear_ok disk_critical
        clear_ok disk_warn
    fi
    if (( pct >= 85 || days < threshold )); then
        local repeat="$THROTTLE_MIN"
        (( repeat < 360 )) && repeat=360
        alert disk_warn "Диск / заполнен на $pct%. До порога 92% по текущему темпу роста примерно $days дн." "$repeat" "$warn_min"
    elif (( pct <= 82 && days >= threshold + 2 )); then
        local OK_STREAK="$ok_min"
        recover disk_warn "Диск / заполнен на $pct%. Прогноз вернулся в безопасный диапазон."
    else
        clear_ok disk_warn
        clear_streak disk_warn
    fi
}

check_schema_drift() {
    local issues="$1" signature previous="" limit=720
    local state="$STATE_DIR/migrations_drift" failures="$FAIL_STREAK"
    if [ -z "$issues" ]; then
        local OK_STREAK="$OK_STREAK"
        (( OK_STREAK < 6 )) && OK_STREAK=6
        clear_streak migrations_signature
        recover migrations_drift "Учёт миграций сходится с репозиторием."
        return
    fi
    # A new set of missing migrations must not wait out another issue's 12h timer.
    # Match a signature on consecutive ticks to avoid following a moving deploy.
    signature=$(printf '%s\n' "$issues" | LC_ALL=C sort -u | sha256sum | cut -d' ' -f1)
    if [ -f "$state.signature" ]; then read -r previous < "$state.signature"; fi
    if [ "$previous" != "$signature" ]; then
        clear_streak migrations_signature
        echo "$signature" > "$state.signature"
    fi
    case "$issues" in
        *"не читается"*|*"нет каталога"*|*"частично"*) ;;
        *) (( failures < 3 )) && failures=3 ;;
    esac
    # Keep counting uninterrupted failures even if the reported set oscillates.
    if (( $(bump_streak migrations_signature) >= failures )) && [ -f "$state.history" ] &&
            ! awk -v h="$signature" -v cut="$(($(date +%s) - 43200))" \
                '$1 > cut && $2 == h {seen=1} END {exit !seen}' "$state.history"; then
        limit=0
    fi
    alert migrations_drift "Миграции расходятся с учётом: $issues" "$limit" "$failures"
}

# Тестовый вход, как и --check-containers: прогнать последовательность
# проверок («fail»/«ok») через alert/recover и выйти. Антифлаппинг — это
# конечный автомат на файлах состояния, и проверять его пересказом на Python
# так же бессмысленно, как и подсчёт контейнеров.
if [ "${1:-}" = "--selftest-notify" ]; then
    shift
    for step in "$@"; do
        case "$step" in
            disk-*) input="${step#disk-}"; check_disk_pressure "${input%-*}" "${input#*-}" 7 ;;
            drift-*) check_schema_drift "${step#drift-}" ;;
            fail) alert   "selftest" "RAM 95%" ;;
            ok)   recover "selftest" "RAM back to 31%" ;;
        esac
    done
    exit 0
fi

# ─── check_backup_pending: неподтверждённые бэкапы на диске ──────────────────
# vera-backup-prune.sh удаляет дамп только по явному подтверждению NAS; пока его
# нет, дампы копятся до ротации. Объём остаётся диагностикой, без Telegram-алерта.
# Удерживаемый архив (RETAINED.manifest, см. vera-retained-manifest.sh) — ожидаемый
# объём: файл из манифеста с тем же размером и mtime в порог не входит, но в лог
# идёт отдельным retained_bytes. Новые файлы и изменившиеся файлы манифеста
# считаются как обычно. sha256 здесь НЕ считается (5 ГБ каждые 5 минут): файл
# архива — только если его текущая идентичность (dev:inode:size:mtime_ns:ctime_ns)
# есть в кэше, который пишет полный `vera-retained-manifest.sh verify` (ежедневно).
# Нет в кэше / не совпало — файл идёт в объём и в алерт «changed/unverified». Манифест есть, но невалиден — это
# «неизвестно», а не «норма»: алерт, объём считается целиком. Защищённый режим
# RETAINED_REQUIRED=1 (дефолт): отсутствие манифеста — тоже «неизвестно» (потерян
# или не поставлен), а не откат к старому счёту; прежнее поведение — только при
# RETAINED_REQUIRED=0. Изменение удерживаемого файла (CHANGED) и пропажа (MISSING)
# — отдельные алерты с путями и длинным throttle (RETAINED_ALERT_THROTTLE_MIN, 720),
# чтобы не спамить; их объём при этом остаётся в учёте порога. Проверки диска/запаса (3a, disk_*) от этого не зависят.
BACKUP_ROOT="${BACKUP_ROOT:-/var/backups/vera}"
BACKUP_PENDING_ALERT_GB="${BACKUP_PENDING_ALERT_GB:-3}"
RETAINED_MANIFEST="${RETAINED_MANIFEST:-$BACKUP_ROOT/RETAINED.manifest}"
RETAINED_TOOL="${RETAINED_TOOL:-$(dirname "$0")/vera-retained-manifest.sh}"
RETAINED_REQUIRED="${RETAINED_REQUIRED:-1}"
RETAINED_ALERT_THROTTLE_MIN="${RETAINED_ALERT_THROTTLE_MIN:-720}"
RETAINED_CACHE="${RETAINED_CACHE:-$STATE_DIR/retained.verified}"
export RETAINED_MANIFEST RETAINED_CACHE

backup_scan_total() {
    find "$BACKUP_ROOT" -type f \( -name '*.dump' -o -name '*.tar.gz' \) -printf '%s\n' 2>/dev/null | awk '{s+=$1} END {printf "%d", s}'
}
kv() { printf '%s\n' "$2" | head -n1 | tr ' ' '\n' | sed -n "s/^$1=//p"; }
paths_of() { printf '%s\n' "$2" | sed -n "s/^$1"$'\t'"//p" | head -n5 | tr '\n' ' ' | tr -d '<>&'; }

check_backup_pending() {
    [ -d "$BACKUP_ROOT" ] || return 0
    local pending_bytes retained_bytes=0 missing=0 changed=0 unverified=0 cstate=none mstate=none out="" err="" pending_gb
    local changed_list="" missing_list="" unverified_list=""
    if [ -e "$RETAINED_MANIFEST" ] || [ -L "$RETAINED_MANIFEST" ]; then
        if [ -f "$RETAINED_TOOL" ] && out=$(bash "$RETAINED_TOOL" pending --root "$BACKUP_ROOT" --manifest "$RETAINED_MANIFEST" 2>&1) \
           && [ "$(kv status "$out")" = ok ]; then
            mstate=ok
            pending_bytes=$(kv other_bytes "$out"); retained_bytes=$(kv retained_bytes "$out")
            missing=$(kv missing_files "$out"); changed=$(kv changed_files "$out")
            unverified=$(kv unverified_files "$out"); cstate=$(kv cache "$out")
            changed_list=$(paths_of CHANGED "$out"); missing_list=$(paths_of MISSING "$out")
            unverified_list=$(paths_of UNVERIFIED "$out")
        else
            mstate=error
            if [ -f "$RETAINED_TOOL" ]; then err=$(printf '%s' "$out" | head -c 200); else err="нет утилиты $RETAINED_TOOL"; fi
            err=$(printf '%s' "$err" | tr -d '<>&' | tr '\n' ' ')
            pending_bytes=$(backup_scan_total)
        fi
    elif [ "$RETAINED_REQUIRED" != 0 ]; then
        mstate=error
        err="manifest MISSING (RETAINED_REQUIRED=${RETAINED_REQUIRED}): lost or not installed"
        pending_bytes=$(backup_scan_total)
    else
        pending_bytes=$(backup_scan_total)
    fi
    pending_gb=$(( pending_bytes / 1073741824 ))
    echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) backup_pending bytes=${pending_bytes} threshold_gb=${BACKUP_PENDING_ALERT_GB} retained_bytes=${retained_bytes} changed_files=${changed} unverified_files=${unverified} missing_files=${missing} manifest=${mstate} cache=${cstate}"
    # The legacy key mixed volume-only noise with manifest failures. Retire it
    # silently; use a separate key so only verified manifest recovery is sent.
    recover "backup_pending" "Legacy combined backup alert retired." quiet
    if [ "$mstate" = error ]; then
        alert "backup_manifest" "Backup manifest unreadable/invalid (${RETAINED_MANIFEST}: ${err}). Pending volume UNKNOWN, retained archive not verified; all files on disk: ${pending_gb} GB in ${BACKUP_ROOT}."
    elif [ "$mstate" = ok ]; then
        recover "backup_manifest" "Backup manifest is readable and valid again."
    fi
    if [ "$mstate" = ok ] && [ "$missing" -gt 0 ]; then
        alert "backup_retained_missing" "Retained backup archive: ${missing} file(s) listed in ${RETAINED_MANIFEST} are missing on disk: ${missing_list}" "$RETAINED_ALERT_THROTTLE_MIN"
    else
        recover "backup_retained_missing" "Retained archive: no missing files."
    fi
    if [ "$mstate" = ok ] && [ $(( changed + unverified )) -gt 0 ]; then
        alert "backup_retained_changed" "Retained file changed/unverified: ${changed} differ from ${RETAINED_MANIFEST} in size/mtime (${changed_list}); ${unverified} not verified by full sha256 (${unverified_list}; verify cache: ${cstate}). Counted as pending until vera-retained-manifest.sh verify passes." "$RETAINED_ALERT_THROTTLE_MIN"
    else
        recover "backup_retained_changed" "Retained archive: no changed files."
    fi
}

# Тестовый вход (подставные curl/logger): один прогон проверки 3a2 и выход.
if [ "${1:-}" = "--check-backup-pending" ]; then
    check_backup_pending
    exit 0
fi

# Прогноз «через сколько дней df покажет 92%» (ceil, т.е. рубеж 91%+). Темп роста берётся из истории
# замеров (файл "epoch used_kb"): самый старый замер vs текущий, если разброс
# ≥ 1 суток и рост положителен; иначе фиксированный DISK_GROWTH_GB_DAY (0.45 —
# замеренный темп 2026-10). Ротация бэкапов даёт пилу, поэтому окно длинное.
DISK_GROWTH_GB_DAY="${DISK_GROWTH_GB_DAY:-0.45}"
DISK_RUNWAY_ALERT_DAYS="${DISK_RUNWAY_ALERT_DAYS:-7}"
project_days() { # $1 history, $2 now, $3 used_kb, $4 total_kb → целые дни до 92%
    local first
    first=$(head -n1 "$1" 2>/dev/null || true)
    awk -v now="$2" -v used="$3" -v total="$4" -v dflt="$DISK_GROWTH_GB_DAY" -v first="$first" '
        BEGIN {
            split(first, f, " "); rate = dflt * 1048576
            if (f[1] != "" && now - f[1] >= 86400 && used > f[2])
                rate = (used - f[2]) * 86400 / (now - f[1])
            room = total * 0.91 - used  # df показывает ceil(%): 92% видно при used/total > 91%
            if (room <= 0) { print 0; exit }
            printf "%d\n", room / rate
        }'
}

if [ "${1:-}" = "--project-days" ]; then
    project_days "$2" "$3" "$4" "$5"
    exit 0
fi

# ─── 1. Весь состав стека поднят ────────────────────────────────────────────
# Сравнение идёт с объявленным числом реплик, поэтому отдельная проверка
# «хотя бы одна реплика brain-triage» больше не нужна — она входит сюда.
containers_bad=$(check_containers | paste -sd ';' - | sed 's/;/; /g')
if [ -n "$containers_bad" ]; then
    alert "containers_down" "Контейнеры: ${containers_bad}"
else
    recover "containers_down" "Весь состав стека поднят."
fi

# ─── 2. Health endpoints ─────────────────────────────────────────────────────
for svc in gateway brain-search dashboard mcp; do
    if ! docker exec "vera3-$svc" python -c "import urllib.request,sys;sys.exit(0 if urllib.request.urlopen('http://localhost:8000/healthz',timeout=5).status==200 else 1)" 2>/dev/null; then
        alert "healthz_$svc" "/healthz failed for vera3-$svc"
    else
        recover "healthz_$svc" "vera3-$svc /healthz OK."
    fi
done

# HTTPS dashboard через CloudFlare
http_code=$(curl -sf -o /dev/null -w "%{http_code}" -m 10 https://dima.veranda.my/login || echo "000")
if ! echo "$http_code" | grep -qE "^(200|303)$"; then
    alert "https_dashboard" "https://dima.veranda.my/login returned HTTP $http_code"
else
    recover "https_dashboard" "HTTPS dashboard reachable ($http_code)."
fi

# ─── 3. Диск ─────────────────────────────────────────────────────────────────
disk_pct=$(df / | awk 'NR==2 {gsub("%",""); print $5}')
# Одна строка на запуск — кривая роста диска. Лог крона иначе пуст: алерты
# уходят в syslog через logger, а stdout скрипт не трогал.
df -P / | awk -v ts="$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    'NR==2 {gsub("%","",$5); printf "%s disk / used=%.0fG avail=%.0fG pct=%s\n", ts, $3/1048576, $4/1048576, $5}'
# ─── 3a. Запас по диску: дней до 92% ─────────────────────────────────────────
mkdir -p "$STATE_DIR"
hist="$STATE_DIR/disk_history"
now_ts=$(date +%s)
read -r used_kb total_kb < <(df -Pk / | awk 'NR==2 {print $3, $3+$4}')
last_ts=$(tail -n1 "$hist" 2>/dev/null | awk '{print $1}')
if [ -z "${last_ts:-}" ] || [ $(( now_ts - last_ts )) -ge 3300 ]; then
    echo "$now_ts $used_kb" >> "$hist"
    awk -v cut=$(( now_ts - 14*86400 )) '$1 >= cut' "$hist" > "$hist.tmp" && mv "$hist.tmp" "$hist"
fi
runway_days=$(project_days "$hist" "$now_ts" "$used_kb" "$total_kb")
echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) disk_runway days_to_92pct=${runway_days} threshold_days=${DISK_RUNWAY_ALERT_DAYS}"
check_disk_pressure "$disk_pct" "$runway_days" "$DISK_RUNWAY_ALERT_DAYS"

# ─── 3a2. Неподтверждённые бэкапы на диске ───────────────────────────────────
check_backup_pending

# ─── 3b. Память хоста ────────────────────────────────────────────────────────
# Бокс — 3.7 ГиБ на ТРИ стека (vera3, aibroker, stepan2). До 2026-09-01 у
# контейнеров не было лимитов памяти вообще, и монитор память не смотрел ни в
# каком виде: авария всплывала задним числом, когда OOM-killer уже выбрал
# жертву и она попадала в проверку 1 (счёт контейнеров) или 10 (рестарт-петля).
# Считаем available, а не free: страничный кэш отдаётся под нагрузкой и в
# free не виден.
# 03.09.2026 пороги подняты с 87/93 на 94/97, и вот почему это НЕ глушение.
# 31.08 на брокере появился локальный анализатор картинок (llama.cpp,
# Qwen3-VL-4B): пока модель в работе, он законно держит 4–5 ГБ, и бокс
# штатно уходит на 88–91%. Прежние пороги били по нормальной работе — за
# 5 часов владелец получил 14 сообщений «занято 91%» / «RAM back to 81%».
#
# Опасным этот процент был, пока контейнеру была разрешена подкачка: он
# оставался внутри своего лимита ОЗУ, добирал разницу из свопа хоста, выел
# все 4 ГБ, и дальше память кончалась у ХОСТА — ядро выбирало жертву по всей
# машине (global_oom, 27 убийств 02–03.09; postgres был кандидатом).
# 03.09 в aibroker/docker-compose.yml добавлен memswap_limit == mem_limit:
# подкачка контейнеру запрещена, и превышение теперь убивает его внутри
# своего cgroup — одна картинка не распознана, остальное не задето.
#
# Поэтому высокий процент сам по себе перестал быть предвестником беды, а
# то, что бедой было, ловится теперь двумя другими проверками: 3c (факт
# OOM-kill за час) и 3d (подкачка, добавлена тем же числом).
MEM_WARN_PCT=$(setting monitor_mem_warn_pct 94)
MEM_CRIT_PCT=$(setting monitor_mem_crit_pct 97)

mem_total=$(awk '/^MemTotal:/ {print $2}' /proc/meminfo)
mem_avail=$(awk '/^MemAvailable:/ {print $2}' /proc/meminfo)
if [ -n "$mem_total" ] && [ "$mem_total" -gt 0 ]; then
    mem_used_pct=$(( (mem_total - mem_avail) * 100 / mem_total ))
    mem_avail_mb=$(( mem_avail / 1024 ))
    if [ "$mem_used_pct" -ge "$MEM_CRIT_PCT" ]; then
        alert "mem_critical" "RAM ${mem_used_pct}% занято, свободно ${mem_avail_mb} МБ. OOM-killer близко."
    elif [ "$mem_used_pct" -ge "$MEM_WARN_PCT" ]; then
        alert "mem_warn" "RAM ${mem_used_pct}% занято, свободно ${mem_avail_mb} МБ."
    else
        # Один ключ говорит, второй молчит: пороги парные, авария одна.
        recover "mem_critical" "RAM back to ${mem_used_pct}%." quiet
        recover "mem_warn" "RAM back to ${mem_used_pct}%."
    fi
fi

# ─── 3d. Подкачка ────────────────────────────────────────────────────────────
# Пробел, найденный 03.09.2026: свопа не смотрели ВООБЩЕ. А именно он и был
# настоящим предвестником — 27 убийств OOM случились после того, как все 4 ГБ
# подкачки ушли в ноль. Процент ОЗУ в тот момент выглядел так же, как при
# обычной работе анализатора, и отличить одно от другого было нечем.
#
# Забитая подкачка опасна сама по себе: ядру некуда вытеснять страницы, и
# следующий же скачок идёт сразу в OOM, минуя торможение.
SWAP_WARN_PCT=$(setting monitor_swap_warn_pct 90)
swap_total=$(awk '/^SwapTotal:/ {print $2}' /proc/meminfo)
swap_free=$(awk '/^SwapFree:/ {print $2}' /proc/meminfo)
if [ -n "$swap_total" ] && [ "$swap_total" -gt 0 ]; then
    swap_used_pct=$(( (swap_total - swap_free) * 100 / swap_total ))
    swap_used_mb=$(( (swap_total - swap_free) / 1024 ))
    if [ "$swap_used_pct" -ge "$SWAP_WARN_PCT" ]; then
        alert "swap_full" "Подкачка ${swap_used_pct}% занята (${swap_used_mb} МБ из $(( swap_total / 1024 ))). Ядру некуда вытеснять — следующий скачок пойдёт сразу в OOM."
    else
        recover "swap_full" "Подкачка ${swap_used_pct}%."
    fi
fi

# ─── 3c. OOM-kill за последний час ───────────────────────────────────────────
# Отдельно от 3b: убийство уже случилось, память к моменту проверки свободна,
# и по одному лишь проценту это не видно никогда.
if command -v journalctl >/dev/null 2>&1; then
    if oom_log=$(journalctl -k --since '-1h' --no-pager -o cat 2>/dev/null); then
        oom_summary=$(describe_oom <<< "$oom_log")
        if [ -n "$oom_summary" ]; then
            alert "oom_kill" "$oom_summary"
        else
            recover "oom_kill" "За последний час ядро не останавливало процессы из-за нехватки памяти."
        fi
    else
        logger -t "$LOG_TAG" "OOM check unavailable: cannot read kernel journal"
    fi
fi

# ─── 4. Postgres reachable ───────────────────────────────────────────────────
if ! docker exec vera3-postgres pg_isready -U vera -d vera -q 2>/dev/null; then
    alert "postgres_down" "Postgres pg_isready failed."
else
    recover "postgres_down" "Postgres OK."
fi

# ─── 5a. Gmail polling freshness — только живые ящики ───────────────────────
# needs_reauth исключаем: это известное состояние (см. 5b), не «поллинг сломан».
stale_gmail=$(docker exec vera3-postgres psql -U vera -d vera -tAc \
    "SELECT email FROM gmail_accounts WHERE is_active AND NOT needs_reauth AND (last_polled_at IS NULL OR last_polled_at < now() - interval '30 minutes')" \
    2>/dev/null | tr '\n' ',' | sed 's/,$//' )
if [ -n "$stale_gmail" ]; then
    alert "gmail_stale" "Gmail accounts not polled >30 min: $stale_gmail"
else
    recover "gmail_stale" "Gmail polling fresh."
fi

# ─── 5b. Gmail re-auth needed — мягкое напоминание раз в 12ч ─────────────────
# Отдельный класс: токен отозван/без scope. Действие — кнопка в дашборде.
# Throttle 720 мин чтобы не спамить (Дима уже знает, чинит по кнопке).
reauth_gmail=$(docker exec vera3-postgres psql -U vera -d vera -tAc \
    "SELECT email FROM gmail_accounts WHERE is_active AND needs_reauth" \
    2>/dev/null | tr '\n' ',' | sed 's/,$//' )
if [ -n "$reauth_gmail" ]; then
    alert "gmail_reauth" "Gmail ящики ждут переподключения: ${reauth_gmail}
Открой https://dima.veranda.my/sources → «Переподключить Gmail» (оставь все галки)." 720
else
    recover "gmail_reauth" "Все Gmail ящики переподключены."
fi

# ─── 6. Telegram userbot — события льются ────────────────────────────────────
# Нет ни одного нового telegram-события за окно — userbot заглох.
# Окно 3ч, а не 1ч: ночью поток падает до 1-6 сообщений в час, и полностью
# пустой ЧАС — норма (замеряно 05.08: 22:00 UTC ровно 0 при 2-5 в соседних).
# Пустых трёх часов подряд в измерениях не было ни разу, так что сигнал
# остаётся честным, а ложные ночные срабатывания уходят.
TG_SILENCE_H=$(setting monitor_tg_silence_h 3)
tg_count=$(docker exec vera3-postgres psql -U vera -d vera -tAc \
    "SELECT COUNT(*) FROM events WHERE source='telegram' AND received_at > now() - interval '${TG_SILENCE_H} hours'" \
    2>/dev/null || echo "0")
if [ "${tg_count:-0}" -eq 0 ]; then
    alert "telegram_silent" "No new telegram events in last ${TG_SILENCE_H}h. Userbot possibly disconnected."
else
    recover "telegram_silent" "Telegram events flowing ($tg_count in last ${TG_SILENCE_H}h)."
fi

# ─── 7. Triage queue (пороги + частота настраиваются в дашборде) ─────────────
BACKLOG_ENABLED=$(setting monitor_backlog_enabled 1)
BACKLOG_WARN=$(setting triage_backlog_warn 5000)
BACKLOG_HUGE=$(setting triage_backlog_huge 10000)
pending=$(docker exec vera3-postgres psql -U vera -d vera -tAc \
    "SELECT COUNT(*) FROM events WHERE triage_status='pending'" 2>/dev/null || echo "0")
if [ "$BACKLOG_ENABLED" = "1" ]; then
    if [ "${pending:-0}" -gt "$BACKLOG_HUGE" ]; then
        alert "triage_backlog" "Triage backlog HUGE: ${pending} pending events."
    elif [ "${pending:-0}" -gt "$BACKLOG_WARN" ]; then
        alert "triage_warn" "Triage backlog ${pending} pending."
    else
        recover "triage_backlog" "Triage backlog OK (${pending})."
        recover "triage_warn" "Triage backlog OK (${pending})."
    fi
fi

# ─── 8. AIbroker reachable ──────────────────────────────────────────────────
# Vera работает только через брокер: если он лёг — встаёт триаж, бот и поиск.
# Алертим если ДВА тика подряд не получили /healthz (= ~10 мин при cron */5).
# State: $STATE_DIR/broker_fail_streak (счётчик consecutive 'down' тиков).
BROKER_URL_VAL=$(grep ^BROKER_URL "$ENV_FILE" 2>/dev/null | cut -d= -f2- | tr -d '\r' | sed 's:/*$::')
if [ -z "$BROKER_URL_VAL" ]; then
    alert "broker_not_configured" "BROKER_URL не задан в .env — Vera не сможет звонить LLM."
else
    streak_file="$STATE_DIR/broker_fail_streak"
    if curl -sf -m 7 -o /dev/null "${BROKER_URL_VAL}/healthz"; then
        # success — сброс счётчика + recover-alert если был сбой
        if [ -f "$streak_file" ] && [ "$(cat "$streak_file")" -gt 0 ]; then
            echo 0 > "$streak_file"
            recover "broker_offline" "AIbroker (${BROKER_URL_VAL}) снова отвечает."
        else
            echo 0 > "$streak_file"
        fi
    else
        prev=$(cat "$streak_file" 2>/dev/null || echo 0)
        streak=$(( prev + 1 ))
        echo "$streak" > "$streak_file"
        # Первый промах — молча; со второго подряд (=≥10 мин при cron */5) — алерт.
        if [ "$streak" -ge 2 ]; then
            mins=$(( streak * 5 ))
            # throttle 60 мин чтобы Telegram не звенел каждые 5 минут
            alert "broker_offline" "AIbroker (${BROKER_URL_VAL}) не отвечает ${mins} мин — triage/бот/поиск встали." 60
        fi
    fi
fi

# ─── 9. Container restart loop detection ────────────────────────────────────
restarting=$(docker ps --filter 'status=restarting' --filter 'name=vera3' --format '{{.Names}}')
if [ -n "$restarting" ]; then
    alert "containers_restarting" "Containers in restart loop: $restarting"
else
    recover "containers_restarting" "No restart loops."
fi

# ─── 10. SSL cert expiry на dima.veranda.my (origin cert) ────────────────────
if [ -f /etc/ssl/vera/cert.pem ]; then
    end_date=$(openssl x509 -in /etc/ssl/vera/cert.pem -noout -enddate 2>/dev/null | cut -d= -f2)
    if [ -n "$end_date" ]; then
        end_epoch=$(date -d "$end_date" +%s 2>/dev/null || echo "0")
        now_epoch=$(date +%s)
        days_left=$(( (end_epoch - now_epoch) / 86400 ))
        if [ "$days_left" -lt 14 ] && [ "$days_left" -gt 0 ]; then
            alert "cert_expiring" "Vera Origin cert expires in ${days_left} days."
        elif [ "$days_left" -lt 0 ]; then
            alert "cert_expired" "Vera Origin cert EXPIRED ${days_left} days ago."
        else
            recover "cert_expiring" "Cert OK (${days_left} days)."
            recover "cert_expired" "Cert OK."
        fi
    fi
fi

# ─── 11. Daily LLM spend cap warning ────────────────────────────────────────
spent_today=$(docker exec vera3-postgres psql -U vera -d vera -tAc \
    "SELECT COALESCE(ROUND(SUM(cost_usd)::numeric, 2), 0) FROM usage_log WHERE created_at::date = current_date" \
    2>/dev/null || echo "0")
global_cap=$(grep ^VERA_DAILY_GLOBAL_CAP_USD "$ENV_FILE" 2>/dev/null | cut -d= -f2- || echo "2.0")
# alert at 90% of cap
threshold=$(echo "$global_cap * 0.9" | bc 2>/dev/null || echo "1.8")
if awk "BEGIN { exit !($spent_today >= $threshold) }"; then
    alert "llm_cap_warn" "LLM spend today: \$${spent_today} (cap \$${global_cap})."
fi

# ─── 12. Учёт миграций сходится с репозиторием ─────────────────────────────
# 13.09.2026 учёт кончался на 025 при файлах до 030, и две миграции, нужные
# уже работающему коду, не были накатаны вовсе. Деплой миграции не катит
# (см. docs/deploy-ops.md), поэтому расхождение обязано быть громким.
# Throttle 720 мин: это не авария минуты, а долг, который напоминает о себе
# дважды в сутки, пока его не закроют.
migrations_bad=$(check_migrations)
if [ "$?" -ne 0 ] && [ -z "$migrations_bad" ]; then
    migrations_bad="Проверка не читается: scripts/check_migrations.sh"
fi
check_schema_drift "$migrations_bad"

exit 0
