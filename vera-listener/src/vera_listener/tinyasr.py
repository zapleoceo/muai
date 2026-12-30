"""One local CPU recognizer for the verified Acer Windows bundle."""
from __future__ import annotations

import ctypes as ct
import gzip
import hashlib
import json
from pathlib import Path
from weakref import finalize

import numpy as np

from vera_listener.stitch import Segment, merge_continuations

DLL_SHA = "51bea1ecebcec8ba4682cc67327ccc2805ace9fce1075aea009228b1046b9f48"
PACKS = {
    "en-ru-uk.tzf.gz": "5215d4e6c90b9c119f1267862d83833ba5b6ea9c28c5df4ebefe4265e26f2f53",
    "silero_vad.onnx.gz": "4f4fd094f7d05a852d037c5c190c91fd2c0b87047f4f788da63ad7322e7fbc13",
    "tinylid.bin.gz": "40237963d6012b31ac8a62a3efe887f0a1a1a07ed6dd99bf0b3e48b739029876",
}
P, S, N, U = ct.c_void_p, ct.c_char_p, ct.c_size_t, ct.c_uint32
F = ct.POINTER(ct.c_float)
ABI = {
    "tinyasr_version": (U,),
    "tinyasr_load": (P, P, N, P, N, S, N),
    "tinyasr_free": (None, P),
    "tinyasr_set_threads": (None, P, U),
    "tinyasr_file_new": (P, P, S, U, S, N),
    "tinyasr_file_push": (None, P, F, N),
    "tinyasr_file_finish": (None, P),
    "tinyasr_file_next": (S, P),
    "tinyasr_file_free": (None, P),
    "tinylid_load": (P, P, N),
    "tinylid_free": (None, P),
    "tinylid_set_vad": (ct.c_int32, P, P, N),
    "tinylid_detect": (ct.c_int32, P, F, N, S, S, N, F),
    "tinylid_set_threads": (None, P, U),
}


def verified(path: Path, expected: str) -> bytes:
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != expected:
        raise ValueError(f"SHA256 mismatch: {path.name}")
    return data


class TinyASR:
    def __init__(self, directory: Path) -> None:
        dll = (directory / "tinyasr.dll").resolve()
        verified(dll, DLL_SHA)
        self.lib = lib = ct.CDLL(str(dll))
        for name, (result, *args) in ABI.items():
            fn = getattr(lib, name)
            fn.restype, fn.argtypes = result, args
        if lib.tinyasr_version() != 10:
            raise ValueError("Expected TinyASR ABI 10")

        def model(name: str) -> bytes:
            return gzip.decompress(verified(directory / "packs" / name, PACKS[name]))

        vad = model("silero_vad.onnx.gz")
        lid = model("tinylid.bin.gz")
        self.detector = lib.tinylid_load(lid, len(lid))
        if not self.detector:
            raise RuntimeError("TinyLID load failed")
        release_detector = finalize(self, lib.tinylid_free, self.detector)
        try:
            lib.tinylid_set_threads(self.detector, 1)
            if lib.tinylid_set_vad(self.detector, vad, len(vad)) != 0:
                raise RuntimeError("TinyLID VAD load failed")
            weights = model("en-ru-uk.tzf.gz")
            err = ct.create_string_buffer(512)
            self.model = lib.tinyasr_load(weights, len(weights), vad, len(vad), err, len(err))
            if not self.model:
                raise RuntimeError(f"TinyASR load failed: {err.value!r}")
            finalize(self, lib.tinyasr_free, self.model)
            lib.tinyasr_set_threads(self.model, 1)
        except Exception:
            release_detector()
            raise

    def transcribe(self, audio: np.ndarray, language: str) -> list[Segment]:
        pcm = audio.ctypes.data_as(F)
        if language == "auto":
            detected = ct.create_string_buffer(32)
            status = self.lib.tinylid_detect(
                self.detector, pcm, len(audio), b"en,ru,uk", detected, len(detected), None,
            )
            if status == 0:
                return []
            if status != 1:
                raise RuntimeError("TinyLID detection failed")
            language = detected.value.decode("ascii")
        if language not in {"ru", "uk", "en"}:
            raise ValueError(f"Unsupported TinyASR language: {language}")
        err = ct.create_string_buffer(512)
        stream = self.lib.tinyasr_file_new(self.model, language.encode(), 0, err, len(err))
        if not stream:
            raise RuntimeError(f"TinyASR stream failed: {err.value!r}")
        segments: list[Segment] = []

        def drain() -> None:
            while (block := self.lib.tinyasr_file_next(stream)) is not None:
                for word in json.loads(block):
                    segments.append(Segment(word["start"], word["end"], word["text"]))

        try:
            self.lib.tinyasr_file_push(stream, pcm, len(audio))
            drain()
            self.lib.tinyasr_file_finish(stream)
            drain()
            return merge_continuations(segments)
        finally:
            self.lib.tinyasr_file_free(stream)
