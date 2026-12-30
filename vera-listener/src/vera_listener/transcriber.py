"""Локальное распознавание на нейропроцессоре (OpenVINO GenAI, whisper).

Модель грузится лениво и живёт до конца процесса: в тишине она не нужна.
Распознаём кусками по ходу разговора, а не одним пакетом в конце — иначе
часовой созвон целиком висел бы в оперативке и терялся при падении.

## Почему OpenVINO, а не faster-whisper

Замер на Acer Swift SFG14-75 (Core Ultra 7 258V), 100.3 с русской речи, одна
и та же модель `whisper-small` int8:

| движок / устройство      | время | ×реального | съедено CPU | % ядра |
|--------------------------|-------|-----------|-------------|--------|
| faster-whisper, CPU      | 10.1с | 9.9×      | 19.1с       | 189%   |
| OpenVINO, CPU            |  6.5с | 15.4×     | 20.2с       | 312%   |
| OpenVINO, GPU (Arc 140V) |  3.1с | 32×       |  2.9с       |  94%   |
| OpenVINO, NPU (AI Boost) |  3.8с | 26.7×     |  0.8с       |  22%   |

`faster-whisper` работает на CTranslate2, а тот умеет только CPU и CUDA —
нейропроцессора и Arc для него не существует. Отсюда замена движка.

Освободившийся процессор вложен в модель крупнее: `large-v3-turbo` int8 на NPU
даёт 4.3 с (×23.5) при тех же 22% ядра — то есть модель в шесть раз больше
нынешней работает в 2.3 раза быстрее и жрёт в 19 раз меньше процессора. На том
же образце small написал «Виранда», turbo — «Веранда» и «отчёт».

NPU, а не GPU, хотя GPU быстрее: слушатель работает в фоне сутками, и 22% ядра
против 98% важнее лишних секунд, а Arc остаётся свободным под работу владельца.

## Кэш компиляции обязателен

Первая компиляция turbo под NPU заняла 141 с (small — 37 с). С `CACHE_DIR`
повторный старт — 1.4 с. Без кэша слушатель вставал бы на две минуты при каждом
запуске, а он стартует на каждом логоне и после каждого падения. Обновление
драйвера кэш обесценивает — тогда одна медленная компиляция повторится, и об
этом честно пишется в лог, иначе выглядит как повисание.

## Подсказка именам (глоссарий) не работает на NPU

Whisper умеет `initial_prompt`: список терминов, которые модель учитывает при
расшифровке. Замер на синтезированной фразе с «LAMAS», «Веранда», «Синтегрум»
(2026-08-31): без подсказки — «LAMRS», «Veranda» и «Sintegrum» латиницей; с
подсказкой на CPU — все три написаны верно, без единой ошибки.

На NPU тот же вызов падает: `RuntimeError` из `make_tensor.cpp` ещё до начала
счёта, при ЛЮБОЙ подсказке, даже одном коротком слове — это не про длину,
статический граф NPU просто не рассчитан на добавочные токены. Пайплайн при
этом не портится: следующий вызов без подсказки на том же объекте отрабатывает
как обычно (проверено, не предположено).

Поэтому подсказка — best-effort для устройства: сорвалась один раз, дальше
кванты на нём не пробуем, а не баним устройство целиком. Обычный отказ
устройства (драйвер, память) — другое дело, и его гасит внешний обработчик
ниже.
"""
from __future__ import annotations

import logging
import time
from pathlib import Path

import numpy as np

from vera_listener.config import Config
from vera_listener.language import choose, language_of
from vera_listener.stitch import Segment, merge_continuations

log = logging.getLogger("listener.stt")

SAMPLE_RATE = 16_000

#: Короче этого распознавать нечего: на обрывке в 64 мс whisper выдаёт либо
#: пустоту, либо выдумку («Спасибо за просмотр»). В логе 2026-08-27 таких
#: запусков было шесть за два часа — все на закрытии пустых сессий.
MIN_AUDIO_S = 0.6

#: Значение `VERA_LANGUAGE`, при котором язык выбирает модель, а не мы.
#: Почему это умолчание — в `Config.language`, там же замер.
AUTO_LANGUAGE = "auto"


#: Минимум, без которого пайплайн не соберётся. Проверять по ОДНОМУ файлу
#: нельзя: если загрузка оборвалась (нет сети, кончилось место) после
#: энкодера и до декодера, код решил бы «модель есть», пайплайн падал бы на
#: каждом старте, и так до ручного удаления каталога. Нашло ревью.
REQUIRED_FILES = (
    "openvino_encoder_model.xml", "openvino_encoder_model.bin",
    "openvino_decoder_model.xml", "openvino_decoder_model.bin",
    "config.json", "generation_config.json",
)


def pcm_to_float(pcm: bytes) -> np.ndarray:
    """PCM16 → float32 в [-1, 1]. Одно место на весь слушатель.

    Нужна и распознаванию, и опознанию голоса: обе модели ждут float32, а
    захват отдаёт int16. Две копии этой строки разъехались бы по масштабу —
    и одна из моделей молча получала бы вход не в том диапазоне.
    """
    return np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0


def slice_seconds(audio: np.ndarray, start: float, end: float) -> np.ndarray:
    """Кусок дорожки по секундам. Границы подрезаются по длине."""
    first = max(0, int(start * SAMPLE_RATE))
    last = min(len(audio), int(end * SAMPLE_RATE))
    return audio[first:last] if last > first else audio[:0]


def model_is_complete(target: Path) -> bool:
    """Все ли файлы модели на месте и не осталось ли обрывков загрузки.

    `huggingface_hub` докачивает во временные файлы с суффиксом `.incomplete` —
    их наличие и есть прямой признак, что качали, но не докачали.
    """
    if not target.is_dir():
        return False
    if any(target.rglob("*.incomplete")):
        return False
    return all((target / name).exists() for name in REQUIRED_FILES)


def device_chain(preferred: str) -> list[str]:
    """Устройства по порядку попыток. CPU в конце всегда.

    Отказавший NPU сначала меняем на GPU: CPU — самый дорогой для владельца
    путь (312% ядра против 94%, замер в докстринге модуля). На другом ноутбуке нейропроцессора может не быть вовсе, и слушатель обязан
    там работать — просто дороже. Молча падать на «нет NPU» он не имеет права.
    """
    chain = [preferred.upper()]
    if chain[0] == "NPU":
        chain.append("GPU")
    if "CPU" not in chain:
        chain.append("CPU")
    return chain


class Transcriber:
    def __init__(self, config: Config):
        if config.stt_backend not in {"tinyasr", "whisper"}:
            raise ValueError(f"Unknown STT backend: {config.stt_backend}")
        self.config = config
        self._pipe = None
        self._device: str | None = None
        # Устройства, отвалившиеся УЖЕ В РАБОТЕ. Второй раз туда не идём: иначе
        # каждый кусок платил бы компиляцией и падением по кругу.
        self._banned: set[str] = set()
        # Устройства, где сорвалась ПОДСКАЗКА (не сам пайплайн — см. докстринг
        # модуля). Отдельно от _banned: устройство рабочее, просто этот приём
        # ему не даётся, и это не повод переставать на нём распознавать вовсе.
        self._glossary_unsupported: set[str] = set()
        #: Последний язык, о котором мы сказали в лог. Не состояние работы —
        #: только чтобы не повторять одну строку на каждый кусок.
        self._language_seen: str = ""

    @property
    def device(self) -> str | None:
        """На чём реально считаем. None — модель ещё не грузили."""
        return self._device

    def warm_up(self) -> str:
        """Скачать и скомпилировать заранее. Возвращает устройство.

        Публичный вход для `--warmup` и тестов: раньше они дёргали `_load()`,
        то есть приватное имя, которое переименовали бы при первом рефакторинге.
        """
        self._load()
        return self._device or "?"

    def _model_dir(self) -> Path:
        """Локальная копия модели. Качаем один раз, дальше живём офлайн."""
        target = self.config.model_dir / self.config.model_id.replace("/", "__")
        if model_is_complete(target):
            return target
        from huggingface_hub import snapshot_download

        log.info("качаю модель %s (это один раз, ~790 МБ)", self.config.model_id)
        snapshot_download(self.config.model_id, local_dir=str(target))
        if not model_is_complete(target):
            raise RuntimeError(f"модель {self.config.model_id} докачалась не полностью")
        return target

    def _load(self):
        if self._pipe is not None:
            return self._pipe
        if self.config.stt_backend == "tinyasr":
            from vera_listener.tinyasr import TinyASR

            self._pipe = TinyASR(self.config.model_dir / "tinyasr-prepared")
            self._device = "CPU"
            log.info("TinyASR ABI 10, CPU, один поток")
            return self._pipe
        import openvino_genai as ov_genai

        model_dir = self._model_dir()
        cache = self.config.model_dir / "ovcache"
        cache.mkdir(parents=True, exist_ok=True)
        errors: list[str] = []
        for device in device_chain(self.config.stt_device):
            if device in self._banned:
                continue
            started = time.monotonic()
            try:
                pipe = ov_genai.WhisperPipeline(str(model_dir), device=device,
                                                CACHE_DIR=str(cache))
            except Exception as e:                      # noqa: BLE001
                # Не «нет устройства» — так же выглядит устаревший драйвер или
                # занятая память. Причину сохраняем и идём дальше, а не падаем.
                errors.append(f"{device}: {type(e).__name__}: {e}")
                log.warning("%s не подошёл (%s) — пробую следующее устройство",
                            device, type(e).__name__)
                continue
            took = time.monotonic() - started
            if took > 20:
                log.info("компиляция под %s заняла %.0fс — это кэшируется, "
                         "следующий старт будет быстрым", device, took)
            log.info("распознавание на %s, модель %s (%.1fс)", device,
                     self.config.model_id, took)
            self._pipe, self._device = pipe, device
            return pipe
        raise RuntimeError("ни одно устройство не поднялось: " + "; ".join(errors))

    def transcribe(self, pcm: bytes, track: str = "") -> list[Segment]:
        """PCM16 16 кГц → реплики со смещением, концом и текстом."""
        audio = pcm_to_float(pcm)
        if len(audio) < MIN_AUDIO_S * SAMPLE_RATE:
            return []
        pipe = self._load()
        if self.config.stt_backend == "tinyasr":
            return pipe.transcribe(audio, self.config.language)
        fixed = self.config.language != AUTO_LANGUAGE
        result = self._generate(pipe, audio, self.config.language if fixed else None)
        if not fixed:
            # Ответу `en` без проверки не верим — почему, в language.py.
            choice = choose(result, lambda lang: self._generate(pipe, audio, lang))
            if choice.reason != "модель":
                log.info("проверка языка: %s, кусок %.0fс — модель сказала %s, беру %s (%s)",
                         track or "?", len(audio) / SAMPLE_RATE, choice.found or "?",
                         choice.chosen, choice.reason)
            result = choice.result
        self._note_language(result)
        return segments_of(result, len(audio) / SAMPLE_RATE)

    def _generate(self, pipe, audio: np.ndarray, language: str | None):
        kwargs = {"task": "transcribe", "return_timestamps": True}
        if language:
            kwargs["language"] = f"<|{language}|>"
        if self.config.glossary and self._device not in self._glossary_unsupported:
            try:
                return pipe.generate(audio, initial_prompt=", ".join(self.config.glossary),
                                     **kwargs)
            except Exception as e:                      # noqa: BLE001
                # НЕ отказ устройства — сам приём подсказки на нём не работает
                # (см. докстринг модуля). Поэтому не трогаем _banned/_pipe:
                # обычный вызов ниже, без подсказки, пойдёт на том же пайплайне.
                self._glossary_unsupported.add(self._device)
                log.warning("подсказка глоссария не работает на %s (%s) — "
                           "дальше без неё на этом устройстве",
                           self._device, type(e).__name__)
        try:
            return pipe.generate(audio, **kwargs)
        except Exception:                              # noqa: BLE001
            # Устройство могло отвалиться уже в работе: драйвер откатился, NPU
            # занят, память кончилась. Пайплайн кэширован, поэтому без сброса
            # ВСЕ дальнейшие куски терялись бы до перезапуска процесса, а он
            # живёт сутками — то есть распознавание умирало бы молча. Нашло
            # ревью. Сбрасываем, помечаем устройство негодным и пробрасываем:
            # этот кусок потерян, следующий поедет на CPU.
            failed, self._pipe, self._device = self._device, None, None
            if failed:
                self._banned.add(failed)
                log.warning("%s отвалился в работе — дальше без него", failed)
            raise

    def _note_language(self, result) -> None:
        """Сказать в лог, на каком языке распознан кусок.

        При `auto` язык выбирает модель, а не мы, и молчать об этом нельзя: если
        украинскую речь она услышит как русскую, единственным следом будет
        покорёженный текст — а так видно причину. Пишем только смену, иначе в
        логе была бы строка на каждый кусок; каждая перепроверка пишется
        отдельно, с дорожкой и причиной.
        """
        found = language_of(result)
        if found and found != self._language_seen:
            self._language_seen = found
            log.info("язык распознавания: %s", found)


def segments_of(result, duration_s: float = 0.0) -> list[Segment]:
    """Ответ пайплайна → реплики со смещением, концом и текстом.

    Таймкоды нужны буквально: смещение внутри куска складывается со смещением
    куска в сессии, и по этой сумме реплики выстраиваются в хронологию. Если
    `chunks` не пришли, отдавать текст без времени нельзя — он ляжет в начало
    разговора и перепутает порядок.

    Конец реплики нужен опознанию говорящего: по паре (начало, конец) из
    куска вырезается именно та речь, отпечаток которой снимаем. `duration_s`
    — длина всего куска, ею закрывается конец последней реплики и случай без
    таймкодов.

    Куски одного предложения, разрезанного по запятой, склеиваются обратно —
    см. `stitch`: это и читаемость расшифровки, и длина вырезки под отпечаток.
    """
    chunks = getattr(result, "chunks", None)
    if not chunks:
        text = str(result).strip()
        if text:
            log.warning("таймкодов нет — реплика уходит с нулевым смещением")
            return [Segment(at=0.0, end=duration_s, text=text)]
        return []

    raw = [(float(c.start_ts), _end_of(c), (c.text or "").strip()) for c in chunks]
    out: list[Segment] = []
    for index, (start, end, text) in enumerate(raw):
        if not text:
            continue
        # Конца может не быть или он может быть нулевым: закрываем началом
        # следующей реплики, а последнюю — длиной куска. Без этого вырезка
        # звука для отпечатка была бы пустой.
        if end <= start:
            end = raw[index + 1][0] if index + 1 < len(raw) else duration_s
        out.append(Segment(at=start, end=max(end, start), text=text))
    return merge_continuations(out)


def _end_of(chunk) -> float:
    value = getattr(chunk, "end_ts", 0.0)
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0
