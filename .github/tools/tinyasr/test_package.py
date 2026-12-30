import hashlib
import io
import json
import tempfile
import unittest
import wave
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

import package
import smoke


class Portable(unittest.TestCase):
    def test_extra_cdylib_output(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "deps").mkdir()
            with self.assertRaises(ValueError):
                package.locate_dll(root)
            dll = root / "deps/tinyasr-a1b2.dll"
            dll.touch()
            self.assertEqual(package.locate_dll(root), dll)
            (root / "deps/tinyasr-c3d4.dll").touch()
            with self.assertRaises(ValueError):
                package.locate_dll(root)

    def test_wave_format(self):
        with wave.open(io.BytesIO(smoke.synthetic())) as wav:
            self.assertEqual(wav.getparams()[:4], (1, 2, 16000, 32000))
            self.assertTrue(any(wav.readframes(16000)))
            self.assertEqual(wav.readframes(16000), bytes(32000))

    def test_adapter_layout(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "portable.zip"
            files = {"tinyasr.dll": b"fixture", **{"packs/" + k: b"pack" for k in package.PACKS}}
            rust = "rustc 1.95.0 (fixture)\nhost: x86_64-pc-windows-msvc"
            package.archive(path, files, rust)
            self.assertEqual(path.with_suffix(".zip.sha256").read_text().split(),
                             [hashlib.sha256(path.read_bytes()).hexdigest(), path.name])
            with zipfile.ZipFile(path) as z:
                prefix = "tinyasr-prepared/"
                index = json.loads(z.read(prefix + "manifest.json"))
                self.assertEqual(set(index), {*files, "build.json"})
                for key in index:
                    self.assertEqual(index[key]["sha256"], hashlib.sha256(z.read(prefix + key)).hexdigest())
                receipt = json.loads(z.read(prefix + "build.json"))
                self.assertEqual(receipt, {
                    "source_commit": package.PIN, "dll_sha256": hashlib.sha256(b"fixture").hexdigest(),
                    "rustc": rust, "build": "cargo rustc --lib --offline --release --features c-api -- --crate-type=cdylib",
                })

    def test_bad_archive_is_never_used(self):
        for name in package.PACKS:
            with patch("urllib.request.urlopen", return_value=io.BytesIO(b"tampered")), self.assertRaises(ValueError):
                package.download(name)

    def test_reject_version_and_missing_exports(self):
        lib = Mock(spec=list(smoke.ABI))
        lib.tinyasr_version.return_value = 9
        with self.assertRaises(ValueError):
            smoke.bind(lib)
        lib.tinyasr_version.return_value = 10
        smoke.bind(lib)
        del lib.tinylid_detect
        with self.assertRaises(AttributeError):
            smoke.bind(lib)

    def test_only_pinned_upstream(self):
        root = Path(__file__).resolve().parent
        workflow = (root.parents[2] / ".github/workflows/tinyasr-windows.yml").read_text()
        self.assertIn("ref: " + package.PIN, workflow)
        self.assertIn("on:\n  workflow_dispatch:\n\n", workflow)
        self.assertIn('CARGO_NET_OFFLINE: "true"', workflow)
        self.assertIn("RUSTUP_TOOLCHAIN: 1.95.0-" + package.TARGET, workflow)
        self.assertNotIn("secrets.", workflow)
        self.assertNotIn("RUSTFLAGS", workflow)
