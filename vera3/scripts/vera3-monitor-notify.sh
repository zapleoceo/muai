# Доставка тревог монитора: кому, как и когда. Подключается из vera3-monitor.sh
# (ждёт STATE_DIR, LOG_TAG, THROTTLE_MIN, FAIL_STREAK, OK_STREAK).

OWNER_TZ="${OWNER_TZ:-Asia/Ho_Chi_Minh}"
# Сколько Офис может не принимать тревогу, прежде чем о ней узнает владелец:
# перезапуск бота при выкладке не должен его дёргать.
OFFICE_GRACE_MIN="${OFFICE_GRACE_MIN:-15}"

# ─── кому какой ключ ────────────────────────────────────────────────────────
# Владельцу — только то, что без него не решить. Всё, чего здесь нет, и все
# восстановления получает координатор Офиса (dot).
route_of() {
    case "$1" in
        gmail_reauth)  echo owner ;;   # нужен его вход в почту
        disk_critical) echo owner ;;   # диск вот-вот кончится
        llm_cap_warn)  echo owner ;;   # деньги: лимит расходов на модели
        cert_expiring) echo owner ;;   # сертификат сам не продлился
        cert_expired)  echo owner ;;   # сертификат уже недействителен
        system_down)   echo owner ;;   # система лежит и сама не встала
        *)             echo office ;;
    esac
}

# Единственные ключи, ради которых владельца можно будить.
wakes_owner() { [[ "$1" == system_down || "$1" == disk_critical ]]; }

is_night() {
    local hour="${OWNER_HOUR:-$(TZ="$OWNER_TZ" date +%H)}"
    (( 10#$hour >= 22 || 10#$hour < 8 ))
}

# ─── streak-счётчики ────────────────────────────────────────────────────────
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

# Сообщение в комнату Офиса для dot (vera_shared.office.monitor_notice). Повтор
# с тем же ключом, событием и часом второго сообщения не создаёт.
post_office() {
    docker exec vera3-bot-telegram python -m vera_shared.office.monitor_notice \
        "monitor:$1:$2:$(date -u +%Y%m%d%H)" "$3" >/dev/null 2>&1 && return 0
    logger -t "$LOG_TAG" "OFFICE not delivered ($1), will retry: $3"
    return 1
}

deliver() {   # key событие заголовок текст; не 0 — не доставлено, повторить
    local key="$1" event="$2" title="$3" msg="$4"
    if [ "$(route_of "$key")" = office ]; then
        post_office "$key" "$event" "$msg"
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
mark_undelivered() {   # key msg — время первой неудачи сохраняется
    local f="$STATE_DIR/$1.undelivered" since
    since=$(head -n1 "$f" 2>/dev/null)
    printf '%s\n%s\n' "${since:-$(date +%s)}" "$2" > "$f"
}

# Одно сообщение на инцидент. Инцидент открыт, пока хоть одна техническая
# тревога не принята Офисом; новые ключи внутри него владельца не дёргают.
flush_office_fallback() {
    local f since body="" now aged=0 sent="$STATE_DIR/office_fallback"
    now=$(date +%s)
    if ! compgen -G "$STATE_DIR/*.undelivered" >/dev/null; then
        rm -f "$sent"
        return
    fi
    [ -f "$sent" ] && return
    for f in "$STATE_DIR"/*.undelivered; do
        since=$(head -n1 "$f")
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

# ─── alert(key, message, [throttle_min], [min_streak]) ──────────────────────
# Молчит пока провалов подряд меньше min_streak, и пока с прошлой доставки по
# этому key не прошло throttle минут.
alert() {
    local key="$1"
    local msg="$2"
    local throttle="${3:-$THROTTLE_MIN}"   # опц. кастомный throttle в минутах
    local min_streak="${4:-$FAIL_STREAK}"
    local state_file="$STATE_DIR/$key"
    local now streak event=alert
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
    [ "$key" = migrations_drift ] && event=$(head -c 16 "$state_file.signature")
    # Отметки ставятся только после подтверждённой доставки.
    if ! deliver "$key" "$event" "⚠️ Вера" "$msg"; then
        # Пропущенное напоминание об уже принятой тревоге — не повод звать владельца.
        if [[ "$(route_of "$key")" == office && ( ! -f "$state_file" || "$key" == migrations_drift ) ]]; then
            mark_undelivered "$key" "$msg"
        fi
        return
    fi
    rm -f "$state_file.undelivered"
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
    rm -f "$state_file.undelivered"
    [ -f "$state_file" ] || { clear_ok "$key"; return; }
    local ok
    ok=$(bump_ok "$key")
    if [ "$ok" -lt "$OK_STREAK" ]; then
        logger -t "$LOG_TAG" "RECOVER held ($key, ok $ok/$OK_STREAK): $msg"
        return
    fi
    if [ -z "$quiet" ]; then
        post_office "$key" ok "✅ Восстановление: $msg" || return
    fi
    rm -f "$state_file"; clear_ok "$key"
    logger -t "$LOG_TAG" "RECOVER $key: $msg"
}
