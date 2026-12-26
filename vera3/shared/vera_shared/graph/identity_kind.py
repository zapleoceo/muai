"""Person vs organization for e-mail senders: service mailboxes are not people."""
from __future__ import annotations

from vera_shared.graph.dupe_keys import FREE_MAIL

# ─── человек или организация ────────────────────────────────────────────────
# Gmail-ингестор раньше заводил КАЖДОГО отправителя как person, и граф людей
# засорялся сервисными ящиками: 145 «персон» вида no-reply@alerts.airasia.com,
# invoice+statements@mail.anthropic.com, crm@itstep.org — 134 из них вообще без
# единой связи. Они же плодили ложные «дубли»: одна организация с четырёх
# адресов = четыре одноимённые персоны (аудит 2026-08-06).
#
# Вопрос этого списка: «адрес — служебный ящик, а не человек?» Сверяется с
# каждым словом local-part. Похожий список `dupe_keys.PLACEHOLDER_SENDER_NAMES`
# отвечает на другой вопрос: «имя отправителя пустое, не название компании?»
# Слова у них разные намеренно: `crm@`, `invoice@` — ящик, но имя «Crm» —
# бренд; `security`, `orders` — пустое имя, но адрес `security@` не тронут.
# Слить их значило бы поменять тип отправителей или имена организаций.
_SERVICE_MAILBOX_WORDS = (
    "no-reply", "noreply", "donotreply", "do-not-reply", "notification",
    "notifications", "support", "info", "billing", "invoice", "alert",
    "alerts", "news", "newsletter", "marketing", "team", "hello", "contact",
    "admin", "crm", "logbook", "welcome", "mailer", "bounce", "postmaster",
    "feedback", "digest", "updates", "update", "reply", "noreply-app",
    "account", "accounts", "service", "help", "notify", "payment", "payments",
    "statements", "receipts", "reviews", "analytics", "webinar",
)
_SERVICE_SUBDOMAINS = ("mail.", "email.", "alert.", "alerts.", "notification.",
                       "notifications.", "update.", "updates.", "reply.",
                       "newsletter.", "communication.", "communications.",
                       "mailing.", "notificationmail.")
#: Общие ящики уведомлений трекеров Atlassian: local-part → название инструмента.
_TRACKERS = {"jira": "Jira", "confluence": "Confluence"}


def tracker_brand(addr: str | None) -> str | None:
    """«Jira» для `jira@<сайт>.atlassian.net`; None — это не общий ящик трекера.

    Совпадение точное: с одного такого адреса пишут уведомления за всех коллег
    («Имя Фамилия (JIRA)»), и первый из них давал своё имя «человеку» в графе.
    """
    local, _, domain = (addr or "").strip().lower().partition("@")
    return _TRACKERS.get(local) if domain.endswith(".atlassian.net") else None


def entity_kind_for_email(addr: str | None) -> str:
    """'organization' для служебных ящиков, иначе 'person'.

    Служебным считаем адрес, у которого local-part начинается со служебного
    слова (плюс-адресация и разделители учитываются: `invoice+statements@`,
    `no_reply-2@`) либо домен начинается с сервисного поддомена. Адрес на
    free-mail домене (gmail.com…) — всегда человек: организацией по домену его
    не назвать, там тысячи несвязанных людей (аудит 2026-09-26).
    """
    if not addr or "@" not in addr:
        return "person"
    if tracker_brand(addr):
        return "organization"
    local, _, domain = addr.strip().lower().partition("@")
    if domain in FREE_MAIL:
        return "person"
    # Токены local-part: `ads-account-noreply` → [ads, account, noreply];
    # совпадение по ЦЕЛОМУ токену, чтобы `supportive-care` не считался
    # `support`, а `informationsecurity` — `info`.
    tokens = local.split("+")[0].replace("_", "-").replace(".", "-").split("-")
    if any(t in _SERVICE_MAILBOX_WORDS for t in tokens):
        return "organization"
    if domain.startswith(_SERVICE_SUBDOMAINS):
        return "organization"
    return "person"
