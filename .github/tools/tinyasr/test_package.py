import hashlib
import json
import tempfile
import tomllib
import unittest
import wave
import zipfile
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

import package


class Portable(unittest.TestCase):
    def test_wave_format(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tone.wav"
            package.synthetic(path)
            with wave.open(str(path)) as wav:
                self.assertEqual(wav.getparams()[:4], (1, 2, 16000, 32000))
                self.assertTrue(any(wav.readframes(16000)))
                self.assertEqual(wav.readframes(16000), bytes(32000))

    def test_index_and_sidecar(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "portable.zip"
            files = {"sample.wav": b"fixture", "source/Cargo.lock": b"fixture2"}
            package.archive(path, files, "sample", "rustc 1.95.0")
            self.assertEqual(path.with_suffix(".zip.sha256").read_text().split(),
                             [hashlib.sha256(path.read_bytes()).hexdigest(), path.name])
            with zipfile.ZipFile(path) as z:
                manifest = json.loads(z.read("manifest.json"))
                self.assertEqual(set(z.namelist()), {*files, "manifest.json"})
                self.assertEqual(set(manifest["files"]), set(files))
                for key, data in files.items():
                    self.assertEqual(z.read(key), data)
                    self.assertEqual(manifest["files"][key]["sha256"], hashlib.sha256(data).hexdigest())

    def test_missing_marker_and_wrong_rate_cannot_pass(self):
        good = CompletedProcess([], 0, b"[]\n", b"abi=10 lang=ru samples=32000")
        bad = CompletedProcess([], 1, b"", b"PCM16")
        with tempfile.TemporaryDirectory() as directory, patch("package.subprocess.run") as run:
            root = Path(directory)
            run.side_effect = [good, bad]
            package.smoke(root)
            for replies in ([CompletedProcess([], 0, b"", b"")], [good, good]):
                run.side_effect = replies
                with self.assertRaises(ValueError):
                    package.smoke(root)

    def test_only_pinned_upstream(self):
        root = Path(__file__).resolve().parent
        lock = tomllib.loads((root / "Cargo.lock").read_text())
        self.assertEqual([p["name"] for p in lock["package"]], ["tinyasr", "tinyasr-wav"])
        workflow = (root.parents[2] / ".github/workflows/tinyasr-windows.yml").read_text()
        self.assertIn("ref: " + package.PIN, workflow)
        self.assertIn("on:\n  workflow_dispatch:\n\n", workflow)
        self.assertIn("cargo build --frozen", workflow)
        self.assertIn("TARGET: " + package.TARGET, workflow)
        self.assertIn("RUSTUP_TOOLCHAIN: 1.95.0-" + package.TARGET, workflow)
        self.assertNotIn("secrets.", workflow)
