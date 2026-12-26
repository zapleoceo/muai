"""Имена говорящих в репликах закрытой сессии.

Часть `Listener` (см. app.py): зовёт её закрытие сессии в потоке
распознавания (`recognition.py`). Опознание голосов — пакет `speakers/`.
"""
from __future__ import annotations

import logging
from typing import Any

from vera_listener.capture import SYSTEM
from vera_listener.counterpart import counterpart
from vera_listener.segmenter import Closed
from vera_listener.speakers import SpeakerSession

log = logging.getLogger("listener")


class SpeakerNaming:
    """`_name_speakers`: разметка реплик дорожки приложения."""

    def _name_speakers(self, utterances: list[dict[str, Any]], closed: Closed,
                       speakers: SpeakerSession | None) -> int:
        """Проставить имена говорящих в репликах. → сколько реплик названо.

        Имена меняются НА МЕСТЕ, потому что разметка говорящих — свойство
        реплики, а не отдельный список: иначе их пришлось бы сводить по
        смещению ещё раз, уже на сервере.
        """
        if speakers is None:
            return 0
        who = counterpart(closed.session.app, closed.session.window_title)
        try:
            names = speakers.resolve(who, app=closed.session.app)
        except Exception as e:                          # noqa: BLE001
            # Разметка говорящих — надстройка над разговором. Текст уже
            # распознан и ценнее её: сбой не имеет права утащить сессию.
            log.warning("имена говорящих не проставились (%s)", type(e).__name__)
            return 0
        # Реплика без отпечатка (слишком короткий срез, сбой модели) осталась
        # бы безымянной среди названных — и один человек выглядел бы как двое:
        # часть его реплик «Вадим», часть «собеседник». Когда голос в разговоре
        # ОДИН, догадываться не о чем: других кандидатов нет. Когда их
        # несколько — оставляем без имени, приписать наугад хуже. Нашло ревью.
        distinct = set(names.values())
        if distinct:
            fallback = next(iter(distinct)) if len(distinct) == 1 else None
        elif who is not None and who.is_direct:
            # Отпечатков не набралось ВООБЩЕ — все реплики короче порога, шум,
            # сбой модели. Но приложение подтвердило личку, и кто на том конце,
            # известно без всякого звука. Промолчать здесь значило бы потерять
            # имя ровно там, где сомнений в нём нет.
            fallback = who.name
            log.info("отпечатков не набралось ни одного — имя берём из "
                     "заголовка подтверждённой лички (%s)", who.name)
        else:
            fallback = None

        # Отброшенный отпечаток и отсутствие отпечатка — разные вещи. У первой
        # реплики вектор БЫЛ и как раз ни с кем не сошёлся; подставить ей
        # единственное оставшееся имя значило бы приписать человеку чужие
        # слова. Исключение — подтверждённая приложением личка: там собеседник
        # известен помимо всякого звука. Нашло ревью.
        blocked: set[float] = (set() if who is not None and who.is_direct
                               else speakers.unconfirmed)

        named = missing = 0
        for utterance in utterances:
            if utterance.get("stream") != SYSTEM:
                continue
            key = round(float(utterance.get("at", 0.0)), 2)
            name = names.get(key) or (None if key in blocked else fallback)
            if name:
                utterance["speaker"] = name
                named += 1
            else:
                missing += 1
        if missing:
            log.info("реплик без опознанного голоса: %d из %d",
                     missing, named + missing)
        return named
