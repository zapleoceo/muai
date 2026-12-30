"""Probe C ABI 10 on the runner only, using a synthetic PCM16 WAV."""

import ctypes as ct
import gzip
import io
import json
import math
import struct
import tempfile
import wave
from pathlib import Path

P, S, N, U, F = ct.c_void_p, ct.c_char_p, ct.c_size_t, ct.c_uint32, ct.POINTER(ct.c_float)
ABI = {
    "tinyasr_version": (U,),
    "tinyasr_load_file": (P, S, S, S, N),
    "tinyasr_free": (None, P),
    "tinyasr_lang_count": (U, P),
    "tinyasr_lang": (S, P, U),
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


def bind(lib) -> None:
    for name, (result, *args) in ABI.items():
        fn = getattr(lib, name)
        fn.restype, fn.argtypes = result, args
    if lib.tinyasr_version() != 10:
        raise ValueError("Expected TinyASR ABI 10")


def synthetic() -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        wav.writeframes(b"".join(struct.pack("<h", round(1800 * math.sin(2 * math.pi * 440 * i / 16000)))
                                 for i in range(16000)) + bytes(32000))
    return buf.getvalue()


def drain(lib, file) -> None:
    while (block := lib.tinyasr_file_next(file)) is not None:
        if not isinstance(json.loads(block), list):
            raise ValueError("Invalid TinyASR response")


def check_dll(path: Path, packs: dict[str, bytes]) -> None:
    lib = ct.CDLL(str(path.resolve()))
    bind(lib)
    with wave.open(io.BytesIO(synthetic())) as wav:
        pcm = (ct.c_float * 32000)(*(v / 32768 for (v,) in struct.iter_unpack("<h", wav.readframes(32000))))
    vad = gzip.decompress(packs["silero_vad.onnx.gz"])
    lid = gzip.decompress(packs["tinylid.bin.gz"])
    detector = lib.tinylid_load(lid, len(lid))
    if not detector:
        raise ValueError("TinyLID load failed")
    try:
        lib.tinylid_set_threads(detector, 1)
        if lib.tinylid_set_vad(detector, vad, len(vad)) != 0:
            raise ValueError("TinyLID VAD failed")
        language = ct.create_string_buffer(32)
        status = lib.tinylid_detect(detector, pcm, len(pcm), b"en,ru,uk", language, 32, ct.byref(ct.c_float()))
        if status not in (0, 1):
            raise ValueError("TinyLID detection failed")
    finally:
        lib.tinylid_free(detector)
    with tempfile.TemporaryDirectory() as folder:
        asr_path, vad_path = Path(folder, "en-ru-uk.tzf"), Path(folder, "silero_vad.onnx")
        asr_path.write_bytes(gzip.decompress(packs["en-ru-uk.tzf.gz"]))
        vad_path.write_bytes(vad)
        err = ct.create_string_buffer(512)
        model = lib.tinyasr_load_file(str(asr_path).encode(), str(vad_path).encode(), err, len(err))
        if not model:
            raise ValueError("TinyASR load failed")
        try:
            lib.tinyasr_set_threads(model, 1)
            if b"ru" not in {lib.tinyasr_lang(model, i) for i in range(lib.tinyasr_lang_count(model))}:
                raise ValueError("Russian unavailable")
            file = lib.tinyasr_file_new(model, b"ru", 0, err, len(err))
            if not file:
                raise ValueError("TinyASR file creation failed")
            try:
                lib.tinyasr_file_push(file, pcm, len(pcm))
                drain(lib, file)
                lib.tinyasr_file_finish(file)
                drain(lib, file)
            finally:
                lib.tinyasr_file_free(file)
        finally:
            lib.tinyasr_free(model)
