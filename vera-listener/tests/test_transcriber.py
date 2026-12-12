"""Распознавание на нейропроцессоре: выбор устройства и разбор таймкодов.

Сам вывод модели тестами не проверить — она весит 1.6 ГБ и считает на железе.
Поэтому здесь то, что ломается тихо: порядок попыток по устройствам (на чужом
ноутбуке NPU может не быть вовсе) и превращение ответа пайплайна в реплики со
смещениями. Смещение критично: по нему реплики выстраиваются в хронологию,
и потеря таймкода свалила бы весь разговор в начало.
"""
from __future__ import annotations

import sys
from dataclasses import replace

import numpy as np
import pytest

from vera_listener.config import Config, load_config
from vera_listener.transcriber import (
    MIN_AUDIO_S,
    Segment,
    Transcriber,
    device_chain,
    segments_of,
    slice_seconds,
)


class _Chunk:
    def __init__(self, start_ts, text, end_ts=0.0):
        self.start_ts = start_ts
        self.end_ts = end_ts
        self.text = text


class _Result:
    """Похоже на WhisperDecodedResults: str() даёт текст, chunks — сегменты."""

    def __init__(self, text="", chunks=None, language=""):
        self._text = text
        self.language = language
        if chunks is not None:
            self.chunks = chunks

    def __str__(self):
        return self._text


class TestDeviceChain:
    def test_npu_then_gpu_then_cpu(self):
        assert device_chain("NPU") == ["NPU", "GPU", "CPU"]

    def test_gpu_falls_back_to_cpu(self):
        assert device_chain("GPU") == ["GPU", "CPU"]

    def test_cpu_is_not_duplicated(self):
        assert device_chain("CPU") == ["CPU"]

    def test_case_does_not_matter(self):
        assert device_chain("npu") == ["NPU", "GPU", "CPU"]


class TestSegments:
    def test_timestamps_become_offsets(self):
        got = segments_of(_Result(chunks=[
            _Chunk(0.0, " Давай сверим сроки", end_ts=3.0),
            _Chunk(3.72, " Даша обещала отчёт", end_ts=7.0),
        ]), duration_s=8.0)
        assert [(s.at, s.text) for s in got] == [
            (0.0, "Давай сверим сроки"), (3.72, "Даша обещала отчёт")]

    def test_empty_chunks_are_dropped(self):
        got = segments_of(_Result(chunks=[
            _Chunk(1.0, "   "), _Chunk(2.0, "есть"), _Chunk(3.0, ""),
        ]), duration_s=4.0)
        assert [(s.at, s.text) for s in got] == [(2.0, "есть")]

    def test_no_chunks_but_text_keeps_the_words(self):
        """Текст без таймкодов лучше, чем ничего: он уйдёт с нулевым смещением,
        и об этом пишется предупреждение — молча путать порядок нельзя."""
        got = segments_of(_Result(text="  привет  "), duration_s=5.0)
        assert [(s.at, s.text) for s in got] == [(0.0, "привет")]
        assert got[0].end == 5.0, "конец — длина куска, иначе нечего вырезать"

    def test_nothing_at_all(self):
        assert segments_of(_Result(text="")) == []
        assert segments_of(_Result(text="", chunks=[])) == []

    def test_offsets_are_floats(self):
        got = segments_of(_Result(chunks=[_Chunk(5, "пять")]), duration_s=6.0)
        assert isinstance(got[0].at, float)
        assert isinstance(got[0].end, float)


class TestTooShort:
    @staticmethod
    def _transcriber(tmp_path) -> Transcriber:
        return Transcriber(Config(root=tmp_path, internal_secret="x"))

    def test_short_audio_never_touches_the_model(self, tmp_path):
        """На обрывке в 64 мс whisper выдаёт выдумку «Спасибо за просмотр».

        `_load` намеренно не подменён: позови его код — тест упал бы на
        отсутствии модели, а значит порог проверяется по-настоящему."""
        t = self._transcriber(tmp_path)
        pcm = np.zeros(int(0.2 * 16_000), dtype=np.int16).tobytes()
        assert t.transcribe(pcm) == []

    def test_empty_pcm(self, tmp_path):
        assert self._transcriber(tmp_path).transcribe(b"") == []

    def test_long_enough_audio_goes_to_the_model(self, tmp_path, monkeypatch):
        t = self._transcriber(tmp_path)
        seen = {}

        class _Pipe:
            def generate(self, audio, **kw):
                seen["samples"] = len(audio)
                seen["kw"] = kw
                return _Result(chunks=[_Chunk(0.5, "слышно")])

        monkeypatch.setattr(t, "_load", lambda: _Pipe())
        pcm = np.zeros(int((MIN_AUDIO_S + 0.5) * 16_000), dtype=np.int16).tobytes()
        assert [(s.at, s.text) for s in t.transcribe(pcm)] == [(0.5, "слышно")]
        assert seen["samples"] == int((MIN_AUDIO_S + 0.5) * 16_000)
        assert seen["kw"]["return_timestamps"] is True


class TestLanguage:
    """Какой язык уходит модели — и уходит ли вообще.

    До 17.09 язык был прибит к `ru`, и это молча портило украинскую речь:
    замер на одном звуке дал 34% совпадения с эталоном при принудительном
    русском против 61% при украинском, а одна фраза выродилась в английский
    мусор. В команде говорят на двух языках, поэтому умолчание — `auto`.
    """

    def _pipe_seeing(self, transcriber, monkeypatch, seen):
        class _Pipe:
            def generate(self, audio, **kw):
                seen.update(kw)
                return _Result(chunks=[_Chunk(0.0, "слышно")], language="uk")

        monkeypatch.setattr(transcriber, "_load", lambda: _Pipe())

    def _audio(self):
        return np.zeros(int((MIN_AUDIO_S + 0.5) * 16_000), dtype=np.int16).tobytes()

    def test_auto_sends_no_language_at_all(self, tmp_path, monkeypatch):
        """Токена быть не должно: с ним модель не выбирает, а подчиняется."""
        t = Transcriber(replace(Config(root=tmp_path, internal_secret="x"),
                                language="auto"))
        seen: dict = {}
        self._pipe_seeing(t, monkeypatch, seen)
        t.transcribe(self._audio())
        assert "language" not in seen

    def test_explicit_language_still_goes_as_a_token(self, tmp_path, monkeypatch):
        """Прибить язык по-прежнему можно, если говорят строго на одном."""
        t = Transcriber(replace(Config(root=tmp_path, internal_secret="x"),
                                language="ru"))
        seen: dict = {}
        self._pipe_seeing(t, monkeypatch, seen)
        t.transcribe(self._audio())
        assert seen["language"] == "<|ru|>"

    def test_chosen_language_is_said_out_loud_once(self, tmp_path, monkeypatch, caplog):
        """При `auto` язык выбирает модель. Молчать об этом нельзя: услышит
        украинскую речь как русскую — единственным следом будет кривой текст.
        И повторять на каждый кусок тоже нельзя."""
        t = Transcriber(replace(Config(root=tmp_path, internal_secret="x"),
                                language="auto"))
        seen: dict = {}
        self._pipe_seeing(t, monkeypatch, seen)
        with caplog.at_level("INFO", logger="listener.stt"):
            t.transcribe(self._audio())
            t.transcribe(self._audio())

        said = [r for r in caplog.records if "язык распознавания" in r.getMessage()]
        assert len(said) == 1
        assert "uk" in said[0].getMessage()

    def test_missing_language_field_is_not_a_crash(self, tmp_path, monkeypatch):
        """Поле у пайплайна есть (проверено вызовом: отдаёт «ru», без обёртки
        из угловых скобок — я это сперва предположил неверно, нашло ревью). Но
        держаться за чужой формат нельзя: версия сменится — распознавание не
        имеет права падать из-за строки в логе."""
        class _Bare:
            chunks = [_Chunk(0.0, "слышно")]

            def __str__(self):
                return "слышно"

        t = Transcriber(replace(Config(root=tmp_path, internal_secret="x"),
                                language="auto"))
        monkeypatch.setattr(t, "_load", lambda: type("P", (), {
            "generate": lambda self, audio, **kw: _Bare()})())
        audio = np.zeros(int((MIN_AUDIO_S + 0.5) * 16_000), dtype=np.int16).tobytes()
        assert [s.text for s in t.transcribe(audio)] == ["слышно"]


class TestGlossary:
    """Подсказка именам — best-effort, а не обязательный контракт.

    Замер на синтезированной фразе (2026-08-31): без подсказки whisper пишет
    «LAMAS» как «LAMRS», «Веранда» — латиницей «Veranda». С initial_prompt на
    CPU — оба верно. На NPU initial_prompt/hotwords падает RuntimeError-ом
    независимо от длины подсказки — статический граф не рассчитан на
    добавочные токены. Пайплайн при этом остаётся рабочим: следующий вызов
    без подсказки на том же объекте отрабатывает как обычно.
    """

    @staticmethod
    def _transcriber(tmp_path, glossary=("LAMAS", "Веранда")) -> Transcriber:
        return Transcriber(Config(root=tmp_path, internal_secret="x", glossary=glossary))

    def _pcm(self):
        return np.zeros(int((MIN_AUDIO_S + 0.5) * 16_000), dtype=np.int16).tobytes()

    def test_no_glossary_means_no_prompt_kwarg(self, tmp_path, monkeypatch):
        """Пустой глоссарий — поведение НЕ должно отличаться от прежнего."""
        t = Transcriber(Config(root=tmp_path, internal_secret="x"))
        t._pipe, t._device = object(), "NPU"
        seen = {}

        class _Pipe:
            def generate(self, audio, **kw):
                seen["kw"] = kw
                return _Result(chunks=[_Chunk(0.0, "текст")])

        monkeypatch.setattr(t, "_load", lambda: _Pipe())
        t.transcribe(self._pcm())
        assert "initial_prompt" not in seen["kw"]

    def test_glossary_is_sent_as_comma_joined_prompt(self, tmp_path, monkeypatch):
        t = self._transcriber(tmp_path)
        t._pipe, t._device = object(), "CPU"
        seen = {}

        class _Pipe:
            def generate(self, audio, **kw):
                seen["kw"] = kw
                return _Result(chunks=[_Chunk(0.0, "LAMAS и Веранда")])

        monkeypatch.setattr(t, "_load", lambda: _Pipe())
        assert [s.text for s in t.transcribe(self._pcm())] == ["LAMAS и Веранда"]
        assert seen["kw"]["initial_prompt"] == "LAMAS, Веранда"

    def test_prompt_failure_falls_back_without_prompt_on_the_same_device(
            self, tmp_path, monkeypatch):
        """Ровно случай NPU: подсказка падает, обычный вызов на том же
        пайплайне отрабатывает, устройство НЕ забанено."""
        t = self._transcriber(tmp_path)
        t._pipe, t._device = object(), "NPU"
        calls = []

        class _Pipe:
            def generate(self, audio, **kw):
                calls.append(kw)
                if "initial_prompt" in kw:
                    raise RuntimeError("Check '*roi_end <= *max_dim' failed")
                return _Result(chunks=[_Chunk(0.0, "без подсказки")])

        monkeypatch.setattr(t, "_load", lambda: _Pipe())
        assert [s.text for s in t.transcribe(self._pcm())] == ["без подсказки"]
        assert len(calls) == 2
        assert t._pipe is not None, "пайплайн не должен сбрасываться"
        assert t.device == "NPU", "устройство не должно баниться"
        assert "NPU" not in t._banned

    def test_second_chunk_skips_the_failed_prompt_attempt(self, tmp_path, monkeypatch):
        """Не пробуем подсказку заново на каждом куске — она уже помечена
        неработающей на этом устройстве."""
        t = self._transcriber(tmp_path)
        t._pipe, t._device = object(), "NPU"
        calls = []

        class _Pipe:
            def generate(self, audio, **kw):
                calls.append(kw)
                if "initial_prompt" in kw:
                    raise RuntimeError("падает")
                return _Result(chunks=[_Chunk(0.0, "ок")])

        monkeypatch.setattr(t, "_load", lambda: _Pipe())
        t.transcribe(self._pcm())
        t.transcribe(self._pcm())
        assert len(calls) == 3, "первый кусок: 2 попытки; второй — уже без подсказки, 1"
        assert "initial_prompt" not in calls[-1]

    def test_real_device_failure_still_bans_the_device(self, tmp_path, monkeypatch):
        """Подсказка — не единственная причина сбоя. Настоящий отказ
        устройства (оба вызова падают) обязан забанить его, как раньше."""
        t = self._transcriber(tmp_path)
        t._pipe, t._device = object(), "NPU"

        class _Dead:
            def generate(self, audio, **kw):
                raise RuntimeError("устройство отвалилось")

        monkeypatch.setattr(t, "_load", lambda: _Dead())
        with pytest.raises(RuntimeError, match="отвалилось"):
            t.transcribe(self._pcm())
        assert t._pipe is None
        assert t.device is None
        assert "NPU" in t._banned

    def test_different_devices_track_glossary_support_separately(self, tmp_path, monkeypatch):
        """Откат на CPU после отказа NPU — глоссарий на CPU не должен
        считаться неподдержанным из-за прошлого отказа на NPU."""
        t = self._transcriber(tmp_path)
        t._pipe, t._device = object(), "NPU"
        t._glossary_unsupported.add("NPU")
        seen = {}

        class _Pipe:
            def generate(self, audio, **kw):
                seen["kw"] = kw
                return _Result(chunks=[_Chunk(0.0, "на CPU")])

        # Откат на новое устройство: _load() вернула бы новый пайплайн на CPU.
        t._device = "CPU"
        monkeypatch.setattr(t, "_load", lambda: _Pipe())
        t.transcribe(self._pcm())
        assert seen["kw"]["initial_prompt"] == "LAMAS, Веранда"


class TestConfig:
    def test_model_and_cache_live_under_the_root(self, tmp_path):
        assert Config(root=tmp_path, internal_secret="x").model_dir == tmp_path / "models"

    def test_npu_is_the_default(self):
        assert Config().stt_device == "NPU"

    def test_turbo_is_the_default_model(self):
        assert "turbo" in Config().model_id

    def test_glossary_is_empty_by_default(self):
        """Слушатель не несёт чужие имена в исходниках — список личный."""
        assert Config().glossary == ()

    def test_glossary_from_env_keeps_case(self, monkeypatch):
        """Сквозной путь: env → load_config() → Config.glossary, без
        приведения к нижнему регистру — это отдельная функция от `_split`,
        которая используется для имён приложений и регистр как раз стирает."""
        monkeypatch.setenv("VERA_GLOSSARY", "LAMAS, Веранда, Синтегрум")
        assert load_config().glossary == ("LAMAS", "Веранда", "Синтегрум")

    def test_glossary_trims_and_drops_empty_items(self, monkeypatch):
        monkeypatch.setenv("VERA_GLOSSARY", " LAMAS ,, Веранда ,")
        assert load_config().glossary == ("LAMAS", "Веранда")


class TestLoadFallback:
    @staticmethod
    def _fake_genai(monkeypatch, tried, working="CPU"):
        class _FakeGenai:
            @staticmethod
            def WhisperPipeline(path, device, **kw):  # noqa: N802
                tried.append(device)
                if device != working:
                    raise RuntimeError(f"устройство {device} недоступно")
                return f"пайплайн на {device}"

        monkeypatch.setitem(sys.modules, "openvino_genai", _FakeGenai)

    def test_falls_back_to_cpu_when_npu_fails(self, tmp_path, monkeypatch):
        """Нет нейропроцессора — работаем дороже, но работаем."""
        t = Transcriber(Config(root=tmp_path, internal_secret="x"))
        monkeypatch.setattr(t, "_model_dir", lambda: tmp_path)
        tried: list[str] = []
        self._fake_genai(monkeypatch, tried)

        assert t._load() == "пайплайн на CPU"
        assert tried == ["NPU", "GPU", "CPU"]
        assert t.device == "CPU"

    def test_gpu_takes_over_when_npu_fails(self, tmp_path, monkeypatch):
        t = Transcriber(Config(root=tmp_path, internal_secret="x"))
        monkeypatch.setattr(t, "_model_dir", lambda: tmp_path)
        tried: list[str] = []
        self._fake_genai(monkeypatch, tried, working="GPU")

        assert t._load() == "пайплайн на GPU"
        assert tried == ["NPU", "GPU"]

    def test_npu_is_used_when_it_works(self, tmp_path, monkeypatch):
        t = Transcriber(Config(root=tmp_path, internal_secret="x"))
        monkeypatch.setattr(t, "_model_dir", lambda: tmp_path)
        tried: list[str] = []
        self._fake_genai(monkeypatch, tried, working="NPU")

        assert t._load() == "пайплайн на NPU"
        assert tried == ["NPU"]
        assert t.device == "NPU"

    def test_pipeline_is_built_once(self, tmp_path, monkeypatch):
        """Модель живёт до конца процесса: компиляция стоит секунды, а под NPU
        первая — до двух минут."""
        t = Transcriber(Config(root=tmp_path, internal_secret="x"))
        monkeypatch.setattr(t, "_model_dir", lambda: tmp_path)
        tried: list[str] = []
        self._fake_genai(monkeypatch, tried, working="NPU")

        t._load()
        t._load()
        assert tried == ["NPU"]

    def test_raises_with_all_reasons_when_nothing_works(self, tmp_path, monkeypatch):
        t = Transcriber(Config(root=tmp_path, internal_secret="x"))
        monkeypatch.setattr(t, "_model_dir", lambda: tmp_path)
        tried: list[str] = []
        self._fake_genai(monkeypatch, tried, working="нет такого")

        with pytest.raises(RuntimeError, match="ни одно устройство"):
            t._load()
        assert tried == ["NPU", "GPU", "CPU"]

    def test_device_is_unknown_before_loading(self, tmp_path):
        assert Transcriber(Config(root=tmp_path, internal_secret="x")).device is None

    def test_warm_up_returns_the_device(self, tmp_path, monkeypatch):
        """Публичный вход вместо приватного _load(), который переименуют."""
        t = Transcriber(Config(root=tmp_path, internal_secret="x"))
        monkeypatch.setattr(t, "_model_dir", lambda: tmp_path)
        self._fake_genai(monkeypatch, [], working="NPU")
        assert t.warm_up() == "NPU"


class TestRuntimeFailure:
    """Устройство отвалилось УЖЕ В РАБОТЕ — молчать до перезапуска нельзя."""

    @staticmethod
    def _transcriber(tmp_path) -> Transcriber:
        return Transcriber(Config(root=tmp_path, internal_secret="x"))

    def _pcm(self):
        return np.zeros(int(2 * 16_000), dtype=np.int16).tobytes()

    def test_failed_device_is_dropped_and_banned(self, tmp_path, monkeypatch):
        t = self._transcriber(tmp_path)
        t._pipe, t._device = object(), "NPU"

        class _Dead:
            def generate(self, *a, **kw):
                raise RuntimeError("устройство отвалилось")

        monkeypatch.setattr(t, "_load", lambda: _Dead())
        with pytest.raises(RuntimeError, match="отвалилось"):
            t.transcribe(self._pcm())
        # Пайплайн сброшен, устройство в чёрном списке — следующий кусок
        # поедет на запасном устройстве, а не потеряется молча до перезапуска процесса.
        assert t._pipe is None and t.device is None
        assert "NPU" in t._banned

    def test_banned_device_is_skipped_on_reload(self, tmp_path, monkeypatch):
        t = self._transcriber(tmp_path)
        t._banned.add("NPU")
        monkeypatch.setattr(t, "_model_dir", lambda: tmp_path)
        tried: list[str] = []
        TestLoadFallback._fake_genai(monkeypatch, tried, working="CPU")

        t._load()
        assert tried == ["GPU", "CPU"]

    def test_all_devices_banned_says_so(self, tmp_path, monkeypatch):
        t = self._transcriber(tmp_path)
        t._banned.update({"NPU", "GPU", "CPU"})
        monkeypatch.setattr(t, "_model_dir", lambda: tmp_path)
        TestLoadFallback._fake_genai(monkeypatch, [], working="NPU")

        with pytest.raises(RuntimeError, match="ни одно устройство"):
            t._load()


class TestModelCompleteness:
    """Проверять по одному файлу нельзя: обрыв загрузки ломал бы каждый старт."""

    @staticmethod
    def _full(target):
        from vera_listener.transcriber import REQUIRED_FILES
        target.mkdir(parents=True, exist_ok=True)
        for name in REQUIRED_FILES:
            (target / name).write_text("x", encoding="utf-8")

    def test_complete_model(self, tmp_path):
        from vera_listener.transcriber import model_is_complete
        self._full(tmp_path / "m")
        assert model_is_complete(tmp_path / "m") is True

    def test_missing_directory(self, tmp_path):
        from vera_listener.transcriber import model_is_complete
        assert model_is_complete(tmp_path / "нет") is False

    def test_encoder_alone_is_not_enough(self, tmp_path):
        """Ровно тот случай: энкодер докачался, декодер нет."""
        from vera_listener.transcriber import model_is_complete
        target = tmp_path / "m"
        target.mkdir()
        (target / "openvino_encoder_model.xml").write_text("x", encoding="utf-8")
        assert model_is_complete(target) is False

    def test_leftover_incomplete_file_means_not_complete(self, tmp_path):
        """huggingface_hub оставляет .incomplete — прямой признак обрыва."""
        from vera_listener.transcriber import model_is_complete
        target = tmp_path / "m"
        self._full(target)
        (target / "openvino_decoder_model.bin.incomplete").write_text("x", encoding="utf-8")
        assert model_is_complete(target) is False


class TestSegmentBoundaries:
    """Конец реплики нужен опознанию говорящего: по паре (начало, конец) из
    куска вырезается речь, отпечаток которой снимаем. Пустая вырезка означала
    бы реплику без имени."""

    def test_end_comes_from_the_model(self):
        got = segments_of(_Result(chunks=[_Chunk(1.0, "речь", end_ts=4.5)]),
                          duration_s=10.0)
        assert got[0].end == 4.5

    def test_missing_end_falls_back_to_next_start(self):
        """Модель не всегда проставляет конец; следующая реплика знает, где
        закончилась предыдущая.

        Предложения нарочно закрыты точкой: незакрытую первую склеило бы со
        второй (`stitch`), и проверять было бы уже нечего."""
        got = segments_of(_Result(chunks=[
            _Chunk(1.0, "первая.", end_ts=0.0),
            _Chunk(4.0, "вторая.", end_ts=6.0),
        ]), duration_s=8.0)
        assert got[0].end == 4.0

    def test_missing_end_on_last_falls_back_to_chunk_length(self):
        got = segments_of(_Result(chunks=[_Chunk(1.0, "последняя", end_ts=0.0)]),
                          duration_s=7.0)
        assert got[0].end == 7.0

    def test_end_never_precedes_start(self):
        """Отрицательная длительность дала бы пустую вырезку — молча, без
        единого признака в логе."""
        got = segments_of(_Result(chunks=[_Chunk(5.0, "речь", end_ts=2.0)]),
                          duration_s=3.0)
        assert got[0].end >= got[0].at

    def test_duration_property(self):
        assert Segment(at=1.0, end=3.5, text="х").duration == 2.5

    def test_duration_is_never_negative(self):
        assert Segment(at=5.0, end=1.0, text="х").duration == 0.0


class TestSliceSeconds:
    """Вырезка звука по секундам — то, чем кормят опознание голоса."""

    def _audio(self, seconds: float) -> np.ndarray:
        return np.arange(int(seconds * 16_000), dtype=np.float32)

    def test_takes_the_requested_span(self):
        got = slice_seconds(self._audio(3.0), 1.0, 2.0)
        assert len(got) == 16_000

    def test_clamps_beyond_the_end(self):
        """Конец реплики может выйти за кусок из-за округления таймкодов."""
        got = slice_seconds(self._audio(1.0), 0.5, 99.0)
        assert len(got) == 8_000

    def test_clamps_before_the_start(self):
        got = slice_seconds(self._audio(1.0), -5.0, 0.5)
        assert len(got) == 8_000

    def test_reversed_span_is_empty_not_an_error(self):
        assert len(slice_seconds(self._audio(1.0), 0.8, 0.2)) == 0
