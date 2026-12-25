# Доставка тревог монитора: кому, как и когда. Подключается из vera3-monitor.sh
# (ждёт STATE_DIR, LOG_TAG, THROTTLE_MIN, FAIL_STREAK, OK_STREAK).

OWNER_TZ="${OWNER_TZ:-Asia/Ho_Chi_Minh}"
# Сколько Офис может не принимать тревогу, прежде чем о ней узнает владелец:
# перезапуск бота при выкладке не должен его дёргать.
OFFICE_GRACE_MIN="${OFFICE_GRACE_MIN:-15}"
is_int "$OFFICE_GRACE_MIN" || OFFICE_GRACE_MIN=15

# ─── кому какой ключ ────────────────────────────────────────────────────────
# Владельцу — только то, что без него не решить. Всё, чего здесь нет, и все
# восстановления получает координатор Офиса (dot).
route_of() {   # → REPLY
    case "$1" in
        gmail_reauth) REPLY=owner ;;   # нужен его вход в почту
        disk_critical) REPLY=owner ;;   # диск вот-вот кончится
        llm_cap_warn) REPLY=owner ;;   # деньги: лимит расходов на модели
        cert_expiring) REPLY=owner ;;   # сертификат сам не продлился
        cert_expired) REPLY=owner ;;   # сертификат уже недействителен
        system_down) REPLY=owner ;;   # система лежит и сама не встала
        *) REPLY=office ;;
    esac
}

# Единственные ключи, ради которых владельца можно будить.
wakes_owner() { [[ "$1" == system_down || "$1" == disk_critical ]]; }

is_night() {
    local hour="${OWNER_HOUR:-$(TZ="$OWNER_TZ" date +%H)}"
    (( 10#$hour >= 22 || 10#$hour < 8 ))
}

# ─── streak-счётчики ────────────────────────────────────────────────────────
# Прочитать проверку не вышло — это не «норма»: Офис узнаёт, а значения не
# участвуют в сравнениях (пустое в (( )) равно нулю, слово роняет set -u).
readable() {   # имя чего значения… ; не 0 — проверку пропустить
    local name="$1" what="$2" value
    shift 2
    for value; do
        if ! is_int "$value"; then
            alert "check_$name" "Монитор не может прочитать ${what}: получено «${value}», проверка пропущена."
            return 1
        fi
    done
    recover "check_$name" "Монитор снова читает ${what}."
}

bump() {   # файл счётчика → REPLY = новое значение
    local n=0
    [ -f "$1" ] && read -r n < "$1"
    is_int "$n" || n=0
    REPLY=$(( n + 1 ))
    echo "$REPLY" > "$1"
}
bump_streak()  { bump "$STATE_DIR/$1.streak"; }
bump_ok()      { bump "$STATE_DIR/$1.ok"; }
# rm — отдельный процесс; несуществующий файл не стоит его запуска.
drop()         { local f; for f; do [ -e "$f" ] && rm -f "$f"; done; return 0; }
clear_streak() { drop "$STATE_DIR/$1.streak"; }
clear_ok()     { drop "$STATE_DIR/$1.ok"; }

# ─── доставка ───────────────────────────────────────────────────────────────
# Текст простой, без parse_mode: угловая скобка в имени ящика или контейнера
# роняла бы отправку. Адрес с токеном уходит в curl через stdin (-K -), чтобы
# его не было ни в списке процессов, ни в журнале. Успех — только ok:true.
post_telegram() {
    local title="$1" msg="$2" text reply
    printf -v text '%s\n%s' "$title" "$msg"
    reply=$(printf 'url = "https://api.telegram.org/bot%s/sendMessage"\n' "${TELEGRAM_BOT_TOKEN:-}" |
        curl -s -m 10 -K - \
             --data-urlencode "chat_id=${OWNER_TELEGRAM_ID:-}" \
             --data-urlencode "text=$text" 2>/dev/null)
    [[ "$reply" == *'"ok":true'* ]]
}

# Сообщение в комнату Офиса для dot (vera_shared.office.monitor_notice). Ключ
# привязан к инциденту, а не к часам: повтор той же отправки дубля не создаёт,
# а новая авария или напоминание получают новый ключ.
post_office() {   # key событие отправка текст
    docker exec vera3-bot-telegram python -m vera_shared.office.monitor_notice \
        "monitor:$1:$2:$3" "$4" >/dev/null 2>&1 && return 0
    logger -t "$LOG_TAG" "OFFICE not delivered ($1), will retry: $4"
    return 1
}

deliver() {   # key событие отправка заголовок текст; не 0 — повторить
    local key="$1" event="$2" send="$3" title="$4" msg="$5"
    route_of "$key"
    if [ "$REPLY" = office ]; then
        post_office "$key" "$event" "$send" "$msg"
        return
    fi
    if is_night && ! wakes_owner "$key"; then
        logger -t "$LOG_TAG" "OWNER waits for morning ($key): $msg"
        return 1
    fi
    post_telegram "$title" "$msg" && return 0
    logger -t "$LOG_TAG" "OWNER not delivered ($key), will retry: $msg"
    return 1
}

# ─── запасной путь: Офис не принимает ───────────────────────────────────────
# Ключи, чью новую тревогу Офис не принял в этом проходе. Всё, что не
# подтверждено заново (причина ушла, сменился ключ, проверка пропущена), сброс
# перед сводкой забывает: отдельных «гашений» по веткам проверок не нужно.
FAILED_KEYS=" "

mark_undelivered() {   # key msg — время первой неудачи сохраняется
    local f="$STATE_DIR/$1.undelivered" since=""
    [ -f "$f" ] && read -r since < "$f"
    is_int "$since" || since=""
    printf '%s\n%s\n' "${since:-$EPOCHSECONDS}" "$2" > "$f"
    FAILED_KEYS+="$1 "
}

drop_unconfirmed() {
    local f key
    for f in "$STATE_DIR"/*.undelivered; do
        key="${f##*/}"
        [[ "$FAILED_KEYS" == *" ${key%.undelivered} "* ]] || drop "$f"
    done
    FAILED_KEYS=" "
}

# Одно сообщение на инцидент. Инцидент открыт, пока хоть одна техническая
# тревога не принята Офисом; новые ключи внутри него владельца не дёргают.
flush_office_fallback() {
    local f since body="" now aged=0 sent="$STATE_DIR/office_fallback"
    now=$EPOCHSECONDS
    drop_unconfirmed
    if ! compgen -G "$STATE_DIR/*.undelivered" >/dev/null; then
        rm -f "$sent"
        return
    fi
    [ -f "$sent" ] && return
    for f in "$STATE_DIR"/*.undelivered; do
        read -r since < "$f"
        is_int "$since" || since=0
        (( now - since >= OFFICE_GRACE_MIN * 60 )) && aged=1
        body+=$'\n'"— $(tail -n +2 "$f")"
    done
    (( aged )) || return
    if is_night; then return; fi
    if post_telegram "⚠️ Вера" "Офис не принимает технические тревоги, поэтому пишу вам:${body:0:3000}"; then
        echo "$now" > "$sent"
        logger -t "$LOG_TAG" "OFFICE fallback sent to owner"
    fi
}

# Начало инцидента → REPLY. Файл бывает пуст или отсутствует (полный диск,
# перенос отметки): тогда берётся отметка прошлой доставки или текущее время —
# постоянного значения быть не должно, иначе Офис отбросит сообщение как дубль.
incident_of() {   # файл состояния
    local id=""
    [ -s "$1.incident" ] && read -r id < "$1.incident"
    if [ -z "$id" ]; then
        [ -s "$1" ] && read -r id < "$1"
        [ -n "$id" ] || id="${EPOCHREALTIME//[!0-9]/}"
        echo "$id" > "$1.incident"
    fi
    REPLY="$id"
}

# ─── alert(key, message, [throttle_min], [min_streak]) ──────────────────────
# Молчит пока провалов подряд меньше min_streak, и пока с прошлой доставки по
# этому key не прошло throttle минут.
alert() {
    local key="$1"
    local msg="$2"
    local throttle="${3:-$THROTTLE_MIN}"   # опц. кастомный throttle в минутах
    local min_streak="${4:-$FAIL_STREAK}"
    local state_file="$STATE_DIR/$key"
    local now streak event=alert incident previous=0
    bump_streak "$key"; streak=$REPLY
    clear_ok "$key"           # авария продолжается — серия успехов прервана
    if [ "$streak" -lt "$min_streak" ]; then
        logger -t "$LOG_TAG" "ALERT held ($key, streak $streak/$min_streak): $msg"
        return
    fi
    now=$EPOCHSECONDS
    # Прошлый инцидент кончился, но Офис не принял восстановление: новая авария
    # не должна молчать из-за его паузы между напоминаниями.
    if [ -f "$state_file.closed" ]; then
        drop "$state_file" "$state_file.closed" "$state_file.incident"
    fi
    if [ -f "$state_file" ]; then
        local last
        read -r last < "$state_file"
        is_int "$last" || last=0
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
    [ "$key" = migrations_drift ] && event=$(head -c 16 "$state_file.signature")
    incident_of "$state_file"; incident=$REPLY
    [ -f "$state_file" ] && read -r previous < "$state_file"
    previous="${previous:-0}"
    # Отметки ставятся только после подтверждённой доставки.
    if ! deliver "$key" "$event" "$incident-$previous" "⚠️ Вера" "$msg"; then
        # Пропущенное напоминание об уже принятой тревоге — не повод звать владельца.
        route_of "$key"
        if [[ "$REPLY" == office && ( ! -f "$state_file" || "$key" == migrations_drift ) ]]; then
            mark_undelivered "$key" "$msg"
        fi
        return
    fi
    drop "$state_file.undelivered"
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

# ─── recover(key, message, [quiet]) ─────────────────────────────────────────
# Если был алерт по key, а сейчас всё OK — сообщаем в Офис и чистим.
# `quiet` = не слать сообщение, только погасить алерт: для парных ключей
# (mem_warn + mem_critical), где иначе уходят два одинаковых «recovered».
recover() {
    local key="$1"
    local msg="$2"
    local quiet="${3:-}"
    local state_file="$STATE_DIR/$key"
    clear_streak "$key"       # проверка прошла — серия провалов прервана
    drop "$state_file.undelivered"
    [ -f "$state_file" ] || { clear_ok "$key"; drop "$state_file.incident" "$state_file.closed"; return; }
    local ok
    bump_ok "$key"; ok=$REPLY
    if [ "$ok" -lt "$OK_STREAK" ]; then
        logger -t "$LOG_TAG" "RECOVER held ($key, ok $ok/$OK_STREAK): $msg"
        return
    fi
    if [ -z "$quiet" ]; then
        incident_of "$state_file"
        post_office "$key" ok "$REPLY" "✅ Восстановление: $msg" ||
            { : > "$state_file.closed"; return; }
    fi
    drop "$state_file" "$state_file.incident" "$state_file.closed"; clear_ok "$key"
    logger -t "$LOG_TAG" "RECOVER $key: $msg"
}
