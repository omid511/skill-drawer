"""Opt-in local MiniLM embeddings; install assets with python -m skill_drawer.encoder."""

from __future__ import annotations

import hashlib
import os
import stat
from functools import lru_cache
from importlib.util import find_spec
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from numpy import ndarray

_REPO = "sentence-transformers/all-MiniLM-L6-v2"
_REVISION = "1110a243fdf4706b3f48f1d95db1a4f5529b4d41"
_TOKENIZER = "tokenizer.json"
_MODEL = "onnx/model_quint8_avx2.onnx"
MODEL_ID: str = f"{_REPO}@{_REVISION}:{_MODEL}"
_ASSETS = {
    _TOKENIZER: "be50c3628f2bf5bb5e3a7f17b1f74611b2561a3a27eeab05e5aa30f411572037",
    _MODEL: "b941bf19f1f1283680f449fa6a7336bb5600bdcd5f84d10ddc5cd72218a0fd21",
}
_MAX_ASSET_BYTES = 64 * 1024 * 1024
_DEPS = ("tokenizers", "onnxruntime", "numpy")


def _asset_dir() -> Path:
    data = os.environ.get("XDG_DATA_HOME")
    root = Path(data) if data else Path.home() / ".local" / "share"
    return root / "skill-drawer" / "minilm"


def _verify(path: Path, actual: str, expected: str) -> None:
    if actual != expected:
        raise RuntimeError(f"MiniLM checksum mismatch: {path.name}")


def _asset_path(directory: Path, asset: str) -> Path:
    return directory / Path(asset).name


def _check_assets(directory: Path) -> bool:
    complete = True
    for asset, expected in _ASSETS.items():
        path = _asset_path(directory, asset)
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            complete = False
            continue
        if not stat.S_ISREG(mode):
            raise RuntimeError(f"MiniLM asset is not a regular file: {path.name}")
        with path.open("rb") as file:
            _verify(path, hashlib.file_digest(file, "sha256").hexdigest(), expected)
    return complete


def available() -> bool:
    """Return whether the pinned assets and optional dependencies are present.

    Raise RuntimeError for damaged assets; never install or download anything.
    """
    return _check_assets(_asset_dir()) and all(find_spec(name) is not None for name in _DEPS)


@lru_cache(maxsize=1)
def _load(directory: Path):
    payloads = {}
    for asset, expected in _ASSETS.items():
        path = _asset_path(directory, asset)
        try:
            if not stat.S_ISREG(path.lstat().st_mode):
                raise RuntimeError(f"MiniLM asset is not a regular file: {path.name}")
            with path.open("rb") as file:
                payload = file.read(_MAX_ASSET_BYTES + 1)
        except FileNotFoundError as exc:
            raise RuntimeError("Install MiniLM assets with python -m skill_drawer.encoder") from exc
        if len(payload) > _MAX_ASSET_BYTES:
            raise RuntimeError(f"MiniLM asset exceeds size limit: {path.name}")
        _verify(path, hashlib.sha256(payload).hexdigest(), expected)
        payloads[asset] = payload

    try:
        import numpy as np
        import onnxruntime as ort
        from tokenizers import Tokenizer
    except ImportError as exc:
        raise RuntimeError("Install the skill-drawer[semantic] extra to encode text") from exc

    # Parse the exact bytes that passed verification, not a reopened path.
    tokenizer = Tokenizer.from_str(payloads[_TOKENIZER].decode("utf-8"))
    tokenizer.enable_truncation(max_length=256)
    tokenizer.no_padding()
    options = ort.SessionOptions()
    options.intra_op_num_threads = 1
    options.inter_op_num_threads = 1
    session = ort.InferenceSession(payloads[_MODEL], sess_options=options, providers=["CPUExecutionProvider"])
    return np, tokenizer, session, tuple(item.name for item in session.get_inputs())


def encode(texts: list[str]) -> ndarray:
    """Encode each text independently into a unit-length float32 row of width 384."""
    np, tokenizer, session, inputs = _load(_asset_dir())
    result = np.empty((len(texts), 384), dtype=np.float32)
    for i, text in enumerate(texts):
        tokens = tokenizer.encode(text)
        values = {"input_ids": tokens.ids, "attention_mask": tokens.attention_mask, "token_type_ids": tokens.type_ids}
        feed = {name: np.asarray([values[name]], dtype=np.int64) for name in inputs}
        # Dynamic quantization can otherwise make a row depend on its batch peers.
        hidden, = session.run(["last_hidden_state"], feed)
        # Attention-mask mean pooling per https://huggingface.co/sentence-transformers/all-MiniLM-L6-v2
        mask = feed["attention_mask"][0]
        row = (mask.astype(hidden.dtype) @ hidden[0]) / mask.sum()
        result[i] = row / np.linalg.norm(row)
    return result


def _download() -> Path:
    import tempfile
    from time import monotonic
    from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener

    class HTTPSRedirect(HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            if not newurl.startswith("https://"):
                raise RuntimeError("Refusing non-HTTPS MiniLM redirect")
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    directory = _asset_dir()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink():
        raise RuntimeError("Refusing to install MiniLM into a symlink")
    try:
        if _check_assets(directory):
            return directory
    except RuntimeError:
        # Explicit installation is also how an invalid local asset is repaired.
        pass

    opener = build_opener(ProxyHandler({}), HTTPSRedirect())
    base = f"https://huggingface.co/{_REPO}/resolve/{_REVISION}"
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        stage = Path(tmp)
        for asset, expected in _ASSETS.items():
            path = _asset_path(stage, asset)
            digest = hashlib.sha256()
            size = 0
            deadline = monotonic() + 120
            with opener.open(f"{base}/{asset}", timeout=15) as response, path.open("xb") as file:
                while chunk := response.read1(128 * 1024):
                    size += len(chunk)
                    if size > _MAX_ASSET_BYTES or monotonic() > deadline:
                        raise RuntimeError(f"MiniLM download exceeded size or time limit: {path.name}")
                    digest.update(chunk)
                    file.write(chunk)
                _verify(path, digest.hexdigest(), expected)
                file.flush()
                os.fsync(file.fileno())
        # Publish only once both assets have passed verification. Each replacement
        # is atomic; the pins are fixed, so concurrent installs publish identical bytes.
        for asset in _ASSETS:
            _asset_path(stage, asset).replace(_asset_path(directory, asset))
    return directory


def main() -> None:
    try:
        directory = _download()
    except (OSError, RuntimeError) as exc:
        raise SystemExit(f"MiniLM installation failed: {exc}") from None
    print(f"MiniLM assets ready in {directory}")


if __name__ == "__main__":
    main()
