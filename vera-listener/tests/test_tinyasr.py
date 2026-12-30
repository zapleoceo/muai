from __future__ import annotations

from unittest.mock import Mock, patch

import numpy as np
import pytest

from vera_listener.config import Config
from vera_listener.stitch import Segment
from vera_listener.tinyasr import TinyASR
from vera_listener.transcriber import Transcriber


def test_tiny_backend_exclusive(tmp_path):
    transcriber = Transcriber(Config(root=tmp_path, stt_backend="tinyasr"))
    with patch("vera_listener.tinyasr.TinyASR", autospec=True) as backend:
        assert transcriber.warm_up() == "CPU"
        pcm = bytes(32_000)
        transcriber.transcribe(pcm)
        backend.assert_called_once_with(tmp_path / "models" / "tinyasr-prepared")
        audio, language = backend.return_value.transcribe.call_args.args
        assert language == "auto"
        assert audio.dtype == np.float32
        assert audio.size == 16_000


def test_wrong_dll_rejected_before_native_load(tmp_path):
    (tmp_path / "tinyasr.dll").write_bytes(b"wrong")
    with pytest.raises(ValueError, match="SHA256"), patch("ctypes.CDLL") as load:
        TinyASR(tmp_path)
    load.assert_not_called()


@pytest.mark.parametrize("language", ["en", "ru", "uk"])
def test_one_stream_for_detected_language(language):
    engine = object.__new__(TinyASR)
    engine.lib = Mock()
    engine.model, engine.detector = 1, 2

    def detect(detector, pcm, count, candidates, output, size, probability):
        assert candidates == b"en,ru,uk"
        output.value = language.encode()
        return 1

    engine.lib.tinylid_detect.side_effect = detect
    engine.lib.tinyasr_file_next.side_effect = [
        None, b'[{"start":0.2,"end":0.8,"text":"Test."}]', None,
    ]
    assert engine.transcribe(np.zeros(16000, np.float32), "auto") == [
        Segment(0.2, 0.8, "Test."),
    ]
    engine.lib.tinyasr_file_new.assert_called_once()
    assert engine.lib.tinyasr_file_new.call_args.args[1] == language.encode()
    engine.lib.tinyasr_file_free.assert_called_once()


def test_detector_failure_never_decodes():
    engine = object.__new__(TinyASR)
    engine.lib, engine.detector = Mock(), 1
    engine.lib.tinylid_detect.return_value = -1
    with pytest.raises(RuntimeError, match="detection"):
        engine.transcribe(np.zeros(16000, np.float32), "auto")
    engine.lib.tinyasr_file_new.assert_not_called()
