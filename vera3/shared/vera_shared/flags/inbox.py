"""Переключатели Входящих и диспетчера."""
from __future__ import annotations

from vera_shared.flags.office import INBOX, OFFICE
from vera_shared.flags.spec import Flag

FLAGS = (
    Flag("INBOX_STORE", "mode", "", "Откуда читать разбор; пусто — таблицы", INBOX, ("kv", "tables"),
         strict=True, until="2027-03-31"),
    Flag("INBOX_OWNER_RULES", "text", "", "Правила владельца, если их нет в Пульте; пусто — правила в коде", OFFICE),
    Flag("GMAIL_MARK_READ", "mode", "off", "Отмечать разобранные неважные письма прочитанными в Gmail", (*INBOX, "ingestor-gmail"),
         ("off", "dry_run", "on")),
    Flag("GMAIL_MARK_READ_EXACT", "text", "",
         "Пилот по точным парам ящик/письмо; не задан — прежний режим, пустой — никого",
         (*INBOX, "ingestor-gmail")),
    Flag("GMAIL_ATTACHMENT_TEXT", "toggle", "off", "Читать текст вложений личных ящиков", ("ingestor-gmail",)),
    Flag("DISPATCHER_MODE", "mode", "off", "Сервер-диспетчер входящих", ("dashboard", "dispatcher"),
         ("off", "live")),
    Flag("DISPATCHER_NAME", "mode", "Acer_Dispatcher", "Имя, под которым пишет диспетчер", OFFICE,
         ("Acer_Dispatcher", "Server_Dispatcher")),
    Flag("DISPATCHER_QUEUE", "text", "agent.office", "Очередь Брокера для решения", ("dispatcher",)),
    Flag("DISPATCHER_SECOND_QUEUE", "text", "agent.office.qa", "Очередь второго взгляда; off — без него", ("dispatcher",)),
    Flag("DISPATCHER_MIN_CONFIDENCE", "number", "0.7", "Уверенность, ниже которой нужен второй взгляд, от 0 до 1", OFFICE),
)
