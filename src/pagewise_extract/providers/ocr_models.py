"""Explicit preparation of the pinned RapidOCR ONNX artifacts."""

from __future__ import annotations

import hashlib
import os
import tempfile
import time
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from typing import Callable
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, build_opener

from ..config import ExtractOptions
from ..exceptions import ConfigurationError, DependencyMissingError, ProviderError

RAPIDOCR_VERSION = "3.10.1"
_ROOT_URL = "https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.10.0/onnx/"
_MODEL_LICENSE = "Apache-2.0 (RapidOCR and PaddleOCR model notices apply)"
_CHUNK_SIZE = 1024 * 1024


@dataclass(frozen=True, slots=True)
class Artifact:
    resource: str
    sha256: str
    size: int

    @property
    def url(self) -> str:
        return _ROOT_URL + self.resource


_CLASSIFIER = Artifact("PP-OCRv4/cls/ch_ppocr_mobile_v2.0_cls_mobile.onnx",
                       "e47acedf663230f8863ff1ab0e64dd2d82b838fceb5957146dab185a89d6215c", 585_532)
_MODELS = {
    "pp-ocrv6-small": (
        Artifact("PP-OCRv6/det/PP-OCRv6_det_small.onnx",
                 "090f04abcd9d9a7498bc4ebf677e4cb9bdce1fe4197ddb7e529f1ef44e1ff94f", 9_929_594),
        _CLASSIFIER,
        Artifact("PP-OCRv6/rec/PP-OCRv6_rec_small.onnx",
                 "6f327246b50388f3c176ae304bd95767ea6dc0c9ae92153ef8cbe210b3c14884", 21_234_383),
    ),
    "pp-ocrv6-medium": (
        Artifact("PP-OCRv6/det/PP-OCRv6_det_medium.onnx",
                 "92078b7355007ccfffcd4c8cd441a3afd4538904d06881b29a155e1e679907c2", 62_119_454),
        _CLASSIFIER,
        Artifact("PP-OCRv6/rec/PP-OCRv6_rec_medium.onnx",
                 "eef444829dbbe18d7fea59a3f6eb75647518d2b3a9568d27c92e42940204894b", 76_629_984),
    ),
}


def model_details(options: ExtractOptions) -> dict[str, int | str]:
    """Describe the selected assets without reading the cache or contacting the model host."""
    return {"bytes": sum(asset.size for asset in _MODELS[options.ocr_model]), "license": _MODEL_LICENSE}


def _locations(options: ExtractOptions) -> tuple[tuple[Artifact, Path], ...]:
    if options.model_cache is None:
        try:
            from platformdirs import user_cache_path
        except ImportError:
            raise DependencyMissingError("Install pagewise-extract[ocr] for local OCR.") from None
        cache = user_cache_path("pagewise-extract")
    else:
        cache = Path(options.model_cache)
    try:
        root = cache.expanduser().resolve() / f"rapidocr-{RAPIDOCR_VERSION}"
    except (OSError, RuntimeError, ValueError):
        raise ConfigurationError("The selected model cache path could not be resolved.") from None
    return tuple((asset, root / asset.sha256 / Path(asset.resource).name) for asset in _MODELS[options.ocr_model])


def _matches(path: Path, asset: Artifact) -> bool:
    from ..document import compute_sha256

    return path.is_file() and path.stat().st_size == asset.size and compute_sha256(path) == asset.sha256


def prepared_paths(options: ExtractOptions) -> tuple[Path, ...]:
    paths = []
    for asset, path in _locations(options):
        try:
            exists = path.is_file()
            valid = exists and _matches(path, asset)
        except OSError:
            raise DependencyMissingError("The prepared OCR model cache is unreadable.") from None
        if not valid:
            state = "corrupt" if exists else "missing"
            raise DependencyMissingError(
                f"OCR model {path.name} is {state}. Run pagewise-extract models prepare "
                f"--ocr-model {options.ocr_model} --language {options.language} with the same model cache."
            )
        paths.append(path)
    return tuple(paths)


class _ModelRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        host = target.hostname or ""
        if target.scheme != "https" or not (
            host == "modelscope.cn" or host.endswith(".modelscope.cn") or host.endswith(".aliyuncs.com")
        ):
            raise ProviderError("The OCR model server redirected to an unsupported destination.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download(asset: Artifact, path: Path) -> None:
    digest = hashlib.sha256()
    remaining = asset.size
    deadline = time.monotonic() + 600
    with build_opener(_ModelRedirect).open(asset.url, timeout=30) as source, path.open("xb") as target:
        while True:
            if time.monotonic() >= deadline:
                raise ProviderError("The OCR model download exceeded its time budget.")
            chunk = source.read(min(_CHUNK_SIZE, remaining + 1))
            if not chunk:
                break
            remaining -= len(chunk)
            if remaining < 0:
                raise ProviderError("The OCR model download exceeded its registered size.")
            digest.update(chunk)
            target.write(chunk)
    if remaining or digest.hexdigest() != asset.sha256:
        raise ProviderError("The OCR model download did not match its registered size and SHA-256.")


def prepare_models(options: ExtractOptions, *, announce: Callable[[str], None] = print) -> tuple[Path, ...]:
    """Reuse matching files and atomically publish only verified complete downloads."""
    options.validate()
    locations = _locations(options)
    try:
        for asset, path in locations:
            if _matches(path, asset):
                announce(f"Verified {path}")
                continue
            announce(f"Prepare {asset.url} ({asset.size:,} bytes, {_MODEL_LICENSE}) at {path}")
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=path.parent, prefix=".prepare-") as directory:
                staged = Path(directory) / path.name
                _download(asset, staged)
                if not _matches(path, asset):
                    os.replace(staged, path)
    except (OSError, URLError, HTTPException):
        raise ProviderError("Could not prepare the OCR model. Check network access and cache permissions.") from None
    return tuple(path for _, path in locations)
