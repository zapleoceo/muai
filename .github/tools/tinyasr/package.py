"""Build a self-contained artifact only after a local synthetic recognition pass."""

import gzip
import hashlib
import json
import math
import os
import struct
import subprocess
import wave
import zipfile
from pathlib import Path

PIN = "39021c5372df3d311c9968583c60331e03ab097b"
TARGET = "x86_64-pc-windows-msvc"
EXE = "tinyasr-wav.exe"
UP = Path("upstream")
MODELS = ("en-ru-uk.tzf", "silero_vad.onnx")


def synthetic(path: Path, rate: int = 16000) -> None:
    with wave.open(str(path), "wb") as stream:
        stream.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        stream.writeframes(b"".join(
            struct.pack("<h", round(1800 * math.sin(2 * math.pi * 440 * i / rate)))
            for i in range(rate)
        ) + bytes(2 * rate))


def smoke(folder: Path) -> None:
    wav = folder / "synthetic.wav"
    exe = folder / EXE
    synthetic(wav)
    run = subprocess.run([exe, wav], capture_output=True, timeout=90, check=True)
    if b"abi=10 lang=ru samples=32000" not in run.stderr:
        raise ValueError("Missing TinyASR completion marker")
    for line in run.stdout.splitlines():
        if not isinstance(json.loads(line), list):
            raise ValueError("Unexpected TinyASR response")
    bad = folder / "bad-rate.wav"
    synthetic(bad, 8000)
    rejected = subprocess.run([exe, bad], capture_output=True, timeout=15)
    if not rejected.returncode or b"PCM16" not in rejected.stderr:
        raise ValueError("Invalid WAV accepted or unexpected failure")


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def archive(dest: Path, files: dict[str, bytes], revision: str, rust: str) -> None:
    manifest = {
        "source": "https://github.com/dkaraush/tinyasr", "commit": PIN, "wrapper": revision,
        "target": TARGET, "rust": rust, "language": "ru", "abi": 10, "license": "GPL-3.0-or-later",
        "files": {k: {"sha256": digest(v), "bytes": len(v)} for k, v in sorted(files.items())},
    }
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
        for key, value in sorted(files.items()):
            z.writestr(key, value)
        z.writestr("manifest.json", json.dumps(manifest, indent=2))
    dest.with_suffix(".zip.sha256").write_text(f"{digest(dest.read_bytes())}  {dest.name}\n", encoding="ascii")


def main() -> None:
    commit = subprocess.check_output(["git", "-C", UP, "rev-parse", "HEAD"], text=True).strip()
    rust = subprocess.check_output(["rustc", "--version"], text=True).strip()
    if commit != PIN or not rust.startswith("rustc 1.95.0 "):
        raise ValueError("Unexpected source or Rust version")
    folder = Path("target", TARGET, "release").resolve()
    for model in MODELS:
        (folder / model).write_bytes(gzip.decompress((UP / "models" / (model + ".gz")).read_bytes()))
    smoke(folder)
    files = {name: (folder / name).read_bytes() for name in (EXE, *MODELS, "synthetic.wav")}
    files["LICENSE"] = (UP / "LICENSE").read_bytes()
    files["LICENSE-SILERO"] = Path("LICENSE-SILERO").read_bytes()
    files["README.md"] = Path("README.md").read_bytes()
    paths = [Path(name) for name in ("src/main.rs", "Cargo.toml", "Cargo.lock", "package.py", "test_package.py")]
    paths.extend(UP / name for name in ("Cargo.toml", "README.md", "LICENSE"))
    for directory in ("src", "include"):
        paths.extend(p for p in (UP / directory).rglob("*") if p.is_file())
    files.update({"source/" + path.as_posix(): path.read_bytes() for path in paths})
    dest = Path(os.environ["RUNNER_TEMP"]) / "tinyasr-windows-x64.zip"
    archive(dest, files, os.environ["GITHUB_SHA"], rust)


if __name__ == "__main__":
    main()
