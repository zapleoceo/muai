#!/bin/bash
# vera3-monitor: каждые 5 минут проверяет состояние стека и шлёт алерт в
#                тревожит при поломке. Техническое получает координатор Офиса,
#                владелец — только то, что без него не решить (таблица route_of
#                в vera3-monitor-notify.sh).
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

# Целое без ведущих нулей: только такое безопасно для (( )) и [ -lt ].
is_int() { [[ "$1" =~ ^(0|[1-9][0-9]*)$ ]]; }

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
        if ! is_int "$want"; then
            echo "$svc: число реплик в compose не читается («$want»)"
            problems=$(( problems + 1 ))
            continue
        fi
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
    if [ -z "$v" ]; then
        echo "$def"
    elif is_int "$def" && ! is_int "$v"; then
        logger -t "$LOG_TAG" "setting $key is not a number, using $def"
        echo "$def"
    else
        echo "$v"
    fi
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

# shellcheck source=vera3-monitor-notify.sh
source "$(dirname "${BASH_SOURCE[0]}")/vera3-monitor-notify.sh"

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
        bump_ok disk_critical
        if (( REPLY < OK_STREAK )); then return; fi
        # Начало инцидента переезжает вместе с отметкой.
        mv "$critical" "$warn"
        if [ -s "$critical.incident" ]; then
            mv -f "$critical.incident" "$warn.incident"
        else
            rm -f "$warn.incident" "$critical.incident"
        fi
        rm -f "$critical.full" "$critical.closed" "$warn.closed"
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
    bump_streak migrations_signature
    if (( REPLY >= failures )) && [ -f "$state.history" ] &&
            ! awk -v h="$signature" -v cut="$(($(date +%s) - 43200))" \
                '$1 > cut && $2 == h {seen=1} END {exit !seen}' "$state.history"; then
        limit=0
    fi
    alert migrations_drift "Миграции расходятся с учётом: $issues" "$limit" "$failures"
}

# ─── система лежит ──────────────────────────────────────────────────────────
# Отдельные сбои разбирает Офис. Владельца зовём, когда база, шлюз или сайт не
# отвечали большую часть проходов за последние SYSTEM_DOWN_MIN минут, то есть
# само не поднялось. Редкие одиночные сбои (меньшинство проходов) получает Офис.
# Отсчёт и историю проходов сбрасывают только OK_STREAK удачных проходов подряд.
SYSTEM_DOWN_MIN="${SYSTEM_DOWN_MIN:-30}"
is_int "$SYSTEM_DOWN_MIN" || SYSTEM_DOWN_MIN=30

# Записать проход (1 — не отвечала) и забыть всё старше окна. Задаёт
# down_passes и all_passes вызывающего.
note_pass() {
    local f="$STATE_DIR/system_down.passes" at bad kept=""
    down_passes=0 all_passes=0
    if [ -f "$f" ]; then
        while read -r at bad; do
            is_int "$at" && is_int "$bad" || continue
            (( at > EPOCHSECONDS - SYSTEM_DOWN_MIN * 60 )) || continue
            kept+="$at $bad"$'\n'
            (( all_passes += 1, down_passes += bad ))
        done < "$f"
    fi
    (( all_passes += 1, down_passes += $1 ))
    printf '%s%s %s\n' "$kept" "$EPOCHSECONDS" "$1" > "$f"
}

check_system_down() {
    judge_system "$1"
    # Непринятый сигнал о перебоях ждёт отправки и на удачных проходах: иначе
    # общий сброс забудет его, и при лежащем Офисе о перебоях не узнает никто.
    local f="$STATE_DIR/system_flapping.undelivered" at text
    [ -f "$f" ] && [[ "$FAILED_KEYS" != *" system_flapping "* ]] || return 0
    { read -r at; read -r text; } < "$f"
    alert system_flapping "$text" 720 1
}

judge_system() {
    local what="$1" f="$STATE_DIR/system_down.since" since="" down_passes all_passes
    if [ -z "$what" ]; then
        if [ -f "$f" ]; then
            note_pass 0
            bump_ok system_down_since
            (( REPLY < OK_STREAK )) && return
            drop "$f" "$STATE_DIR/system_down.passes"; clear_ok system_down_since
        fi
        local OK_STREAK=1   # спокойствие уже выждано отсчётом
        recover system_down "Система снова отвечает."
        [ -f "$STATE_DIR/system_flapping.undelivered" ] ||
            recover system_flapping "Одиночные сбои прекратились."
        return
    fi
    [ -s "$f" ] || echo "$EPOCHSECONDS" > "$f"
    read -r since < "$f"
    is_int "$since" || since=$EPOCHSECONDS
    note_pass 1
    clear_ok system_down_since
    clear_ok system_down
    (( EPOCHSECONDS - since >= SYSTEM_DOWN_MIN * 60 )) || return
    # Меньше трёх проходов за окно (cron стоял) — судить о большинстве не по чему.
    if (( all_passes >= 3 && down_passes * 2 > all_passes )); then
        alert system_down "Вера не работает уже $(( (EPOCHSECONDS - since) / 60 )) мин и сама не поднялась: не отвечает ${what}." 720 1
    elif (( down_passes >= 2 && down_passes * 2 <= all_passes )) && [ ! -f "$STATE_DIR/system_down" ]; then
        alert system_flapping "Вера отвечает с перебоями: ${down_passes} неудачных проходов из ${all_passes}, сейчас не отвечает ${what}." 720 1
    fi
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
            fail:*) alert "${step#fail:}" "сбой ${step#fail:}" ;;
            ok:*)   recover "${step#ok:}" "норма ${step#ok:}" ;;
            down)   check_system_down "Postgres" ;;
            up)     check_system_down "" ;;
            flush)  flush_office_fallback ;;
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
is_int "$RETAINED_ALERT_THROTTLE_MIN" || RETAINED_ALERT_THROTTLE_MIN=720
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
            local value
            for value in "$pending_bytes" "$retained_bytes" "$missing" "$changed" "$unverified"; do
                is_int "$value" && continue
                mstate=error err="утилита вернула нечисловое значение «${value}»"
                pending_bytes=$(backup_scan_total) retained_bytes=0 missing=0 changed=0 unverified=0
                break
            done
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

# ─── check_backup_freshness: отметки резервных копий ────────────────────────
# После каждой копии vera-backup-mark.sh пишет отметку (время, размер, sha256).
# Отметке больше BACKUP_MARK_MAX_AGE_H часов (26: суточная копия плюс запас),
# её нет или она битая — тревога backup_stale в Офис (route_of: не владельцу).
# Включает проверку список $BACKUP_MARK_DIR/expect; выкладка его не создаёт, без него молчим.
BACKUP_MARK_TOOL="${BACKUP_MARK_TOOL:-$(dirname "$0")/vera-backup-mark.sh}"
check_backup_freshness() {
    local out
    [ -e "${BACKUP_MARK_DIR:-/var/lib/vera-backup/marks}/expect" ] || return 0
    if [ ! -f "$BACKUP_MARK_TOOL" ]; then
        alert "backup_stale" "Монитор не может проверить свежесть копий: нет утилиты ${BACKUP_MARK_TOOL}." 360
        return
    fi
    if out=$(bash "$BACKUP_MARK_TOOL" check 2>&1); then
        recover "backup_stale" "Отметки резервных копий снова свежие."
        return
    fi
    out=$(printf '%s\n' "$out" | head -n 10 | paste -sd ';' - | sed 's/;/; /g')
    alert "backup_stale" "Резервные копии несвежие: ${out}" 360
}

if [ "${1:-}" = "--check-backup-freshness" ]; then
    check_backup_freshness
    exit 0
fi

# Прогноз «через сколько дней df покажет 92%» (ceil, т.е. рубеж 91%+). Темп роста берётся из истории
# замеров (файл "epoch used_kb"): самый старый замер vs текущий, если разброс
# ≥ 1 суток и рост положителен; иначе фиксированный DISK_GROWTH_GB_DAY (0.45 —
# замеренный темп 2026-10). Ротация бэкапов даёт пилу, поэтому окно длинное.
DISK_GROWTH_GB_DAY="${DISK_GROWTH_GB_DAY:-0.45}"
DISK_RUNWAY_ALERT_DAYS="${DISK_RUNWAY_ALERT_DAYS:-7}"
is_int "$DISK_RUNWAY_ALERT_DAYS" || DISK_RUNWAY_ALERT_DAYS=7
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
system_dead=""
for svc in gateway brain-search dashboard mcp; do
    if ! docker exec "vera3-$svc" python -c "import urllib.request,sys;sys.exit(0 if urllib.request.urlopen('http://localhost:8000/healthz',timeout=5).status==200 else 1)" 2>/dev/null; then
        alert "healthz_$svc" "/healthz failed for vera3-$svc"
        [ "$svc" = gateway ] && system_dead+=" шлюз"
    else
        recover "healthz_$svc" "vera3-$svc /healthz OK."
    fi
done

# HTTPS dashboard через CloudFlare
http_code=$(curl -sf -o /dev/null -w "%{http_code}" -m 10 https://dima.veranda.my/login || echo "000")
if ! echo "$http_code" | grep -qE "^(200|303)$"; then
    alert "https_dashboard" "https://dima.veranda.my/login returned HTTP $http_code"
    system_dead+=" сайт"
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
if ! is_int "$used_kb"; then
    :   # в историю роста мусор не пишем
elif ! is_int "${last_ts:-}" || [ $(( now_ts - last_ts )) -ge 3300 ]; then
    echo "$now_ts $used_kb" >> "$hist"
    awk -v cut=$(( now_ts - 14*86400 )) '$1 >= cut' "$hist" > "$hist.tmp" && mv "$hist.tmp" "$hist"
fi
runway_days=$(project_days "$hist" "$now_ts" "$used_kb" "$total_kb")
echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) disk_runway days_to_92pct=${runway_days} threshold_days=${DISK_RUNWAY_ALERT_DAYS}"
readable disk "занятость диска" "$disk_pct" "$used_kb" "$total_kb" "$runway_days"
# Без прогноза процент всё равно судим; «дней = порог» не тревожит и не гасит.
is_int "$runway_days" || runway_days=$DISK_RUNWAY_ALERT_DAYS
if is_int "$disk_pct"; then
    check_disk_pressure "$disk_pct" "$runway_days" "$DISK_RUNWAY_ALERT_DAYS"
fi

# ─── 3a2. Неподтверждённые бэкапы на диске ───────────────────────────────────
check_backup_pending

# ─── 3a3. Свежесть резервных копий ──────────────────────────────────────────
check_backup_freshness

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

MEMINFO="${MEMINFO:-/proc/meminfo}"
mem_total=$(awk '/^MemTotal:/ {print $2}' "$MEMINFO")
mem_avail=$(awk '/^MemAvailable:/ {print $2}' "$MEMINFO")
if readable memory "память хоста" "$mem_total" "$mem_avail" && [ "$mem_total" -gt 0 ]; then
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
swap_total=$(awk '/^SwapTotal:/ {print $2}' "$MEMINFO")
swap_free=$(awk '/^SwapFree:/ {print $2}' "$MEMINFO")
if readable swap "подкачку хоста" "$swap_total" "$swap_free" && [ "$swap_total" -gt 0 ]; then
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
db_up=1
if ! docker exec vera3-postgres pg_isready -U vera -d vera -q 2>/dev/null; then
    db_up=""
    system_dead+=" база"
    alert "postgres_down" "Postgres pg_isready failed."
else
    recover "postgres_down" "Postgres OK."
fi
check_system_down "${system_dead# }"

# Проверки 5–7 читают базу. Без неё пустой ответ выглядел бы как «всё
# переподключено» или «событий нет», поэтому они пропускаются.
if [ -n "$db_up" ]; then

# ─── 5a. Gmail polling freshness — только живые ящики ───────────────────────
# needs_reauth исключаем: это известное состояние (см. 5b), не «поллинг сломан».
# Неудачный запрос — не пустой ответ: иначе он выглядел бы восстановлением.
query() { docker exec vera3-postgres psql -U vera -d vera -tAc "$1" 2>/dev/null; }
sql_failed() {   # имя чего
    alert "check_$1" "Монитор не может прочитать ${2}: запрос к базе не выполнился."
}
if stale_gmail=$(query "SELECT email FROM gmail_accounts WHERE is_active AND NOT needs_reauth AND (last_polled_at IS NULL OR last_polled_at < now() - interval '30 minutes')"); then
    recover "check_gmail_poll" "Монитор снова читает опрос почты."
    stale_gmail=${stale_gmail//$'\n'/,}
    if [ -n "$stale_gmail" ]; then
        alert "gmail_stale" "Gmail accounts not polled >30 min: $stale_gmail"
    else
        recover "gmail_stale" "Gmail polling fresh."
    fi
else
    sql_failed gmail_poll "опрос почты"
fi

# ─── 5b. Gmail re-auth needed — мягкое напоминание раз в 12ч ─────────────────
# Отдельный класс: токен отозван/без scope. Действие — кнопка в дашборде.
# Throttle 720 мин чтобы не спамить (Дима уже знает, чинит по кнопке).
if reauth_gmail=$(query "SELECT email FROM gmail_accounts WHERE is_active AND needs_reauth"); then
    recover "check_gmail_auth" "Монитор снова читает состояние входа в почту."
    reauth_gmail=${reauth_gmail//$'\n'/,}
    if [ -n "$reauth_gmail" ]; then
        alert "gmail_reauth" "Почта ждёт повторного входа: ${reauth_gmail}
Откройте https://dima.veranda.my/sources → «Переподключить Gmail» (все галки оставить)." 720
    else
        recover "gmail_reauth" "Все Gmail ящики переподключены."
    fi
else
    sql_failed gmail_auth "состояние входа в почту"
fi

# ─── 6. Telegram userbot — события льются ────────────────────────────────────
# Нет ни одного нового telegram-события за окно — userbot заглох.
# Окно 3ч, а не 1ч: ночью поток падает до 1-6 сообщений в час, и полностью
# пустой ЧАС — норма (замеряно 05.08: 22:00 UTC ровно 0 при 2-5 в соседних).
# Пустых трёх часов подряд в измерениях не было ни разу, так что сигнал
# остаётся честным, а ложные ночные срабатывания уходят.
TG_SILENCE_H=$(setting monitor_tg_silence_h 3)
tg_count=$(query "SELECT COUNT(*) FROM events WHERE source='telegram' AND received_at > now() - interval '${TG_SILENCE_H} hours'")
if readable telegram "поток Telegram" "$tg_count"; then
    if [ "$tg_count" -eq 0 ]; then
        alert "telegram_silent" "No new telegram events in last ${TG_SILENCE_H}h. Userbot possibly disconnected."
    else
        recover "telegram_silent" "Telegram events flowing ($tg_count in last ${TG_SILENCE_H}h)."
    fi
fi

# ─── 7. Triage queue (пороги + частота настраиваются в дашборде) ─────────────
BACKLOG_ENABLED=$(setting monitor_backlog_enabled 1)
BACKLOG_WARN=$(setting triage_backlog_warn 5000)
BACKLOG_HUGE=$(setting triage_backlog_huge 10000)
pending=$(query "SELECT COUNT(*) FROM events WHERE triage_status='pending'")
if [ "$BACKLOG_ENABLED" = "1" ] && readable backlog "очередь разбора" "$pending"; then
    if [ "$pending" -gt "$BACKLOG_HUGE" ]; then
        alert "triage_backlog" "Triage backlog HUGE: ${pending} pending events."
    elif [ "$pending" -gt "$BACKLOG_WARN" ]; then
        alert "triage_warn" "Triage backlog ${pending} pending."
    else
        recover "triage_backlog" "Triage backlog OK (${pending})."
        recover "triage_warn" "Triage backlog OK (${pending})."
    fi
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
        echo 0 > "$streak_file"
        recover "broker_offline" "AIbroker (${BROKER_URL_VAL}) снова отвечает."
    else
        prev=$(cat "$streak_file" 2>/dev/null || echo 0)
        is_int "$prev" || prev=0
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
if restarting=$(docker ps --filter 'status=restarting' --filter 'name=vera3' --format '{{.Names}}'); then
    recover "check_restarts" "Монитор снова читает список перезапусков."
    if [ -n "$restarting" ]; then
        alert "containers_restarting" "Containers in restart loop: $restarting"
    else
        recover "containers_restarting" "No restart loops."
    fi
else
    alert "check_restarts" "Монитор не может прочитать список перезапусков: docker ps не выполнился."
fi

# ─── 10. SSL cert expiry на dima.veranda.my (origin cert) ────────────────────
CERT_FILE="${CERT_FILE:-/etc/ssl/vera/cert.pem}"
if [ -f "$CERT_FILE" ]; then
    end_date=$(openssl x509 -in "$CERT_FILE" -noout -enddate 2>/dev/null | cut -d= -f2)
    end_epoch=""   # date -d "" отдал бы сегодняшнюю полночь
    [ -n "$end_date" ] && end_epoch=$(date -d "$end_date" +%s 2>/dev/null)
    if readable cert "срок сертификата" "$end_epoch"; then
        now_epoch=$EPOCHSECONDS
        days_left=$(( (end_epoch - now_epoch) / 86400 ))
        if (( end_epoch <= now_epoch )); then
            alert "cert_expired" "Сертификат сайта (Vera Origin) истёк: сам не продлился, нужен новый." 1440
        elif [ "$days_left" -lt 14 ]; then
            alert "cert_expiring" "Сертификат сайта (Vera Origin) истекает через ${days_left} дн. и сам не продлился." 1440
        else
            recover "cert_expiring" "Cert OK (${days_left} days)."
            recover "cert_expired" "Cert OK."
        fi
    fi
fi

# ─── 11. Daily LLM spend cap warning ────────────────────────────────────────
# Нет лимита в .env — действует 2.0. Считает awk: пустой ввод bc давал пустой
# порог, и проверка падала с синтаксической ошибкой, выглядя как «в пределах».
if [ -n "$db_up" ]; then
    spent_today=$(query "SELECT COALESCE(ROUND(SUM(cost_usd)::numeric, 2), 0) FROM usage_log WHERE created_at >= current_date AND created_at < current_date + interval '1 day'")
    global_cap=$(grep ^VERA_DAILY_GLOBAL_CAP_USD= "$ENV_FILE" 2>/dev/null | cut -d= -f2- | tr -d '\r "'"'"'')
    global_cap="${global_cap:-2.0}"
    money='^[0-9]+([.][0-9]+)?$'
    if [[ "$spent_today" =~ $money && "$global_cap" =~ $money ]]; then
        recover "check_llm" "Монитор снова читает расход на модели."
        if awk -v spent="$spent_today" -v cap="$global_cap" 'BEGIN { exit !(spent >= cap * 0.9) }'; then
            alert "llm_cap_warn" "Расход на модели сегодня \$${spent_today} из лимита \$${global_cap}." 1440
        else
            recover "llm_cap_warn" "Расход на модели в пределах лимита (\$${spent_today})." quiet
        fi
    else
        alert "check_llm" "Монитор не может прочитать расход на модели: расход «${spent_today}», лимит «${global_cap}»."
    fi
fi

# ─── 12. Учёт миграций сходится с репозиторием ─────────────────────────────
# 13.09.2026 учёт кончался на 025 при файлах до 030, и две миграции, нужные
# уже работающему коду, не были накатаны вовсе. Выкладка тогда не катила
# (см. docs/deploy-ops.md), поэтому расхождение обязано быть громким.
# Throttle 720 мин: это не авария минуты, а долг, который напоминает о себе
# дважды в сутки, пока его не закроют.
migrations_bad=$(check_migrations)
if [ "$?" -ne 0 ] && [ -z "$migrations_bad" ]; then
    migrations_bad="Проверка не читается: scripts/check_migrations.sh"
fi
check_schema_drift "$migrations_bad"

flush_office_fallback

exit 0
