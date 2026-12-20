"""Presentation groups. Never use these labels for permissions or delivery."""
from __future__ import annotations

from dataclasses import dataclass

from dashboard.console.areas import PERSONAL, WORK, Area


@dataclass(frozen=True)
class Group:
    key: str
    label: str
    description: str
    area: Area = PERSONAL
    aliases: tuple[str, ...] = ()


GROUPS = (
    Group("itstep", "IT STEP", "Академия и её рабочие проекты. Обучение, студенты, команда и продукты IT STEP.",
          WORK, ("it step", "it-step", "ит степ", "step", "sin", "sintos", "sinos", "sintegrum",
                 "sinregrum", "sinhrm", "stepan", "stepan2", "ии-звонилка")),
    Group("sim", "SIM", "Отдельный рабочий проект SIM. Задачи команды и материалы проекта.", WORK),
    Group("lamas", "Lamas", "Рабочие задачи и материалы Lamas.", WORK),
    Group("personal", "Личные дела", "Личные поручения, поездки, бытовые вопросы и собственные устройства.",
          aliases=("личное", "личные проекты", "личные интеграции", "устройства", "personal-travel", "dot-pc")),
    Group("family", "Семья", "Семейные дела, родственные связи и источники семейной истории.", aliases=("семья",)),
    Group("veranda", "Веранда", "Бар во Вьетнаме. Смены, поставки, выручка и сообщения команды.",
          aliases=("веранда",)),
    Group("vera", "Вера", "Личный помощник, память, сбор событий и голосовые сервисы Веры.",
          aliases=("вера", "muai", "vera3", "vera-listener", "vera-memory")),
    Group("office", "Офис", "Пульт, диспетчер, управление задачами и команда агентов.", aliases=("офис",)),
    Group("aibroker", "Брокер", "Маршруты моделей, подписки, использование ресурсов и очереди Брокера.",
          aliases=("broker",)),
    Group("sniffer", "Sniffer", "Агент Sniffer, его коннекторы и обработка входящих.", aliases=("snifferbot",)),
    Group("academy", "Финансовая академия", "Личный проект обучения финансовой грамотности."),
    Group("news", "Каналы и рассылки", "Публикации каналов без привязки к бизнесу или личным поручениям.",
          aliases=("новости",)),
)
BY_KEY = {group.key: group for group in GROUPS}
