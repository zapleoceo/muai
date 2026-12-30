"""Produce the Windows ctypes adapter layout from an unmodified upstream checkout."""

import hashlib
import json
import os
import subprocess
import tomllib
import urllib.request
import zipfile
from pathlib import Path

from smoke import check_dll

PIN = "39021c5372df3d311c9968583c60331e03ab097b"
TARGET = "x86_64-pc-windows-msvc"
BUILD = "cargo rustc --lib --offline --release --features c-api -- --crate-type=cdylib"
UP = Path("upstream")
BASE = "https://huggingface.co/TelegramMessenger/TinyASR/resolve/7a22af6ecb5b28aab96afb92be6b528b079a4d7d/models/"
PACKS = {
    "en-ru-uk.tzf.gz": "5215d4e6c90b9c119f1267862d83833ba5b6ea9c28c5df4ebefe4265e26f2f53",
    "silero_vad.onnx.gz": "4f4fd094f7d05a852d037c5c190c91fd2c0b87047f4f788da63ad7322e7fbc13",
    "tinylid.bin.gz": "40237963d6012b31ac8a62a3efe887f0a1a1a07ed6dd99bf0b3e48b739029876",
}


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def download(name: str) -> bytes:
    expected = PACKS[name]
    with urllib.request.urlopen(BASE + name, timeout=90) as stream:
        data = stream.read(64 * 1024 * 1024)
    if digest(data) != expected:
        raise ValueError(f"SHA256 mismatch for {name}")
    return data


def locate_dll(release: Path) -> Path:
    # Cargo may leave the extra rustc output under deps because the upstream
    # manifest only declares rlib and staticlib. Never reuse a previous target.
    direct = release / "tinyasr.dll"
    if direct.is_file():
        return direct
    candidates = list((release / "deps").glob("tinyasr*.dll"))
    if len(candidates) != 1:
        raise ValueError("Expected one newly built TinyASR DLL")
    return candidates[0]


def compile_dll() -> tuple[Path, str]:
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=UP, text=True).strip()
    dirty = subprocess.check_output(["git", "status", "--porcelain"], cwd=UP)
    rust = subprocess.check_output(["rustc", "-vV"], text=True).strip()
    if commit != PIN or dirty or os.environ["CARGO_NET_OFFLINE"] != "true":
        raise ValueError("Expected clean pinned offline checkout")
    if not rust.startswith("rustc 1.95.0 ") or "host: " + TARGET not in rust.splitlines():
        raise ValueError("Expected Rust 1.95.0 for Windows x64 MSVC")
    cargo = tomllib.loads((UP / "Cargo.toml").read_text(encoding="utf-8"))
    if cargo["dependencies"] or "c-api" not in cargo["features"] or cargo["package"]["name"] != "tinyasr":
        raise ValueError("Unexpected TinyASR manifest")
    target = Path(os.environ["CARGO_TARGET_DIR"]).resolve()
    if target.parent != Path(os.environ["RUNNER_TEMP"]).resolve() or target.exists():
        raise ValueError("Expected a new temporary Cargo target")
    subprocess.run(BUILD.split(), cwd=UP, check=True)
    return locate_dll(target / "release"), rust


def archive(dest: Path, files: dict[str, bytes], rust: str) -> None:
    receipt = {"source_commit": PIN, "dll_sha256": digest(files["tinyasr.dll"]), "rustc": rust, "build": BUILD}
    payload = {**files, "build.json": json.dumps(receipt, indent=2).encode()}
    index = {k: {"sha256": digest(v), "bytes": len(v)} for k, v in sorted(payload.items())}
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
        for key, value in sorted(payload.items()):
            z.writestr("tinyasr-prepared/" + key, value)
        z.writestr("tinyasr-prepared/manifest.json", json.dumps(index, indent=2))
    dest.with_suffix(".zip.sha256").write_text(f"{digest(dest.read_bytes())}  {dest.name}\n", encoding="ascii")


def main() -> None:
    dll, rust = compile_dll()
    packs = {name: download(name) for name in PACKS}
    check_dll(dll, packs)
    files = {"tinyasr.dll": dll.read_bytes(), **{"packs/" + k: v for k, v in packs.items()}}
    files["LICENSE"] = (UP / "LICENSE").read_bytes()
    files["LICENSE-SILERO"] = Path("LICENSE-SILERO").read_bytes()
    files["README.md"] = Path("README.md").read_bytes()
    paths = [UP / name for name in ("Cargo.toml", "README.md", "LICENSE")]
    for directory in ("src", "include"):
        paths.extend(p for p in (UP / directory).rglob("*") if p.is_file())
    files.update({"source/" + p.relative_to(UP).as_posix(): p.read_bytes() for p in paths})
    archive(Path(os.environ["RUNNER_TEMP"]) / "tinyasr-windows-x64.zip", files, rust)


if __name__ == "__main__":
    main()
