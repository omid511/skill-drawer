import hashlib
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from skill_drawer import encoder


class EncoderIntegrityTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict("os.environ", {"XDG_DATA_HOME": str(root)}))
        self.directory = root / "skill-drawer" / "minilm"
        self.payloads = {"tokenizer.json": b"tokenizer fixture", "onnx/model_quint8_avx2.onnx": b"onnx fixture"}
        self.enterContext(patch.object(encoder, "_ASSETS", {
            name: hashlib.sha256(data).hexdigest() for name, data in self.payloads.items()
        }))
        self.enterContext(patch.object(encoder, "find_spec", return_value=object()))

    def install_fixture(self):
        self.directory.mkdir(parents=True)
        for name, data in self.payloads.items():
            (self.directory / Path(name).name).write_bytes(data)

    def test_unconfigured_and_tampered_assets_are_distinct(self):
        self.assertFalse(encoder.available())
        self.assertFalse(self.directory.exists())
        self.install_fixture()
        self.assertTrue(encoder.available())
        (self.directory / "model_quint8_avx2.onnx").write_bytes(b"corrupt")
        with self.assertRaisesRegex(RuntimeError, r"checksum mismatch: model_quint8_avx2\.onnx"):
            encoder.available()
        with self.assertRaisesRegex(RuntimeError, r"checksum mismatch: model_quint8_avx2\.onnx"):
            encoder.encode(["local text"])

    def test_bad_second_download_does_not_publish_first_asset(self):
        with patch("urllib.request.OpenerDirector.open", side_effect=[
            io.BytesIO(self.payloads["tokenizer.json"]), io.BytesIO(b"corrupt"),
        ]):
            with self.assertRaisesRegex(SystemExit, r"checksum mismatch: model_quint8_avx2\.onnx"):
                encoder.main()
        self.assertFalse(encoder.available())
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_verified_install_repairs_tampered_asset(self):
        self.install_fixture()
        (self.directory / "tokenizer.json").write_bytes(b"corrupt")
        with patch("urllib.request.OpenerDirector.open", side_effect=[
            io.BytesIO(self.payloads["tokenizer.json"]),
            io.BytesIO(self.payloads["onnx/model_quint8_avx2.onnx"]),
        ]):
            with patch("sys.stdout", new_callable=io.StringIO):
                encoder.main()
        self.assertTrue(encoder.available())
