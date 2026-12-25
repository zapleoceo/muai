"""Переключатели Входящих и диспетчера."""
from __future__ import annotations

from vera_shared.flags.office import INBOX, OFFICE
from vera_shared.flags.spec import Flag

FLAGS = (
    Flag("INBOX_TRIAGE", "mode", "one", "Один разбор входящих или прежний пакетный", INBOX, ("one", "legacy"),
         strict=True, until="2027-03-31"),
    Flag("INBOX_STORE", "mode", "", "Откуда читать разбор; пусто — таблицы при one, KV при legacy", INBOX, ("kv", "tables"),
         strict=True, until="2027-03-31"),
    Flag("INBOX_LEGACY_TICK", "toggle", "on", "Прежний пакетный разбор работает; важно только при INBOX_TRIAGE=legacy",
         ("dashboard",), until="2027-03-31"),
    Flag("INBOX_OWNER_RULES", "text", "", "Правила владельца, если их нет в Пульте; пусто — правила в коде", OFFICE),
    Flag("GMAIL_MARK_READ", "mode", "off", "Отмечать разобранные рассылки прочитанными в Gmail", (*INBOX, "ingestor-gmail"),
         ("off", "dry_run", "on")),
    Flag("GMAIL_ATTACHMENT_TEXT", "toggle", "off", "Читать текст вложений личных ящиков", ("ingestor-gmail",)),
    Flag("DISPATCHER_MODE", "mode", "off", "Сервер-диспетчер входящих", ("dashboard", "dispatcher"),
         ("off", "shadow", "live")),
    Flag("DISPATCHER_NAME", "mode", "Acer_Dispatcher", "Имя, под которым пишет диспетчер", OFFICE,
         ("Acer_Dispatcher", "Server_Dispatcher")),
    Flag("DISPATCHER_QUEUE", "text", "agent.office", "Очередь Брокера для решения", ("dispatcher",)),
    Flag("DISPATCHER_SECOND_QUEUE", "text", "agent.office.qa", "Очередь второго взгляда; off — без него", ("dispatcher",)),
    Flag("DISPATCHER_MIN_CONFIDENCE", "number", "0.7", "Уверенность, ниже которой нужен второй взгляд, от 0 до 1", OFFICE),
)
