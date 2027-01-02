"""Optional CPU Docling adapter and independent result normalization."""

from __future__ import annotations

import hashlib
import io
import os
import stat
import threading
import time
from functools import lru_cache
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from ..config import _require_extra_python
from ..exceptions import ConfigurationError, DependencyMissingError, InvalidInputError, ProviderError
from ..models import ProviderCapability
from .base import CONTRACT_VERSION, PDF_MIME_TYPE, has_pdf_header

DOCLING_VERSION = "2.159.2"
_CAPABILITIES = ("text", "layout", "tables")
_LOCK = threading.Lock()

# Heron 8f39ad3c0b4c58e9c2d2c84a38465abf757272d8 (Apache-2.0).
_HERON = "docling-project--docling-layout-heron"
_LAYOUT_FILES = (
    (f"{_HERON}/config.json", 3268, "fdea30805ce2f5666b147fca941dcdd27ad468e27d6ed21902207d3da056a97d"),
    (f"{_HERON}/preprocessor_config.json", 444, "cd38cd59999e7a95d68e487fbe5132df3d4e5c32a0836add57e6126ba0c4eaf1"),
    (f"{_HERON}/model.safetensors", 171658996, "00333a43451945aaf89db8ca9c0a17e75d1537c17db60fdb91aa95f4c7929e0c"),
)
# TableFormer ACCURATE, docling-models fc0f2d45e2218ea24bce5045f58a389aed16dc23.
_TABLE = "docling-project--docling-models/model_artifacts/tableformer/accurate"
_TABLE_FILES = (
    (f"{_TABLE}/tm_config.json", 7060, "984e122ceb8ccf84d84c9d2882f6f2302a44b4f1e577babd6289892c36f3cffd"),
    (f"{_TABLE}/tableformer_accurate.safetensors", 212758388,
     "2a7d6c924b3cd12fb99a09280ca9c33a89c5d60b93253617d2e088c1a40374d9"),
)


@lru_cache(maxsize=16)
def _artifact_digest(path: Path, signature: tuple[int, ...]) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        opened = _signature(os.fstat(stream.fileno()))
        if opened[:4] != signature[:4]:
            raise OSError("Model changed.")
        remaining = signature[2]
        while remaining:
            block = stream.read(min(1024 * 1024, remaining))
            if not block:
                raise OSError("Incomplete model.")
            remaining -= len(block)
            digest.update(block)
        if _signature(os.fstat(stream.fileno())) != opened or _signature(path.stat()) != signature:
            raise OSError("Model changed.")
    return digest.hexdigest()


def _signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _prepared_artifacts(config, tables: bool) -> Path:
    if set(config) - {"artifacts_path"}:
        raise ConfigurationError("Docling provider_config accepts only artifacts_path.")
    path = config.get("artifacts_path")
    if path is None:
        raise DependencyMissingError("Set provider_config.artifacts_path to the prepared local Docling models.")
    if not isinstance(path, (str, Path)) or not str(path).strip() or "\0" in str(path):
        raise ConfigurationError("Docling artifacts_path must be a local directory.")
    files = _LAYOUT_FILES + (_TABLE_FILES if tables else ())
    for relative, expected_size, expected_hash in files:
        try:
            root = Path(path).expanduser().resolve(strict=True)
            artifact = (root / relative).resolve(strict=True)
            info = artifact.stat()
            if (not root.is_dir() or not artifact.is_relative_to(root) or not stat.S_ISREG(info.st_mode)
                    or info.st_size != expected_size or _artifact_digest(artifact, _signature(info)) != expected_hash):
                raise OSError("Invalid model.")
        except (OSError, RuntimeError, ValueError):
            raise DependencyMissingError(f"Prepare or replace the verified Docling model file {relative}.") from None
    return root


def _check_capabilities(requested):
    if "text" not in requested or any(capability not in _CAPABILITIES for capability in requested):
        raise ConfigurationError("Docling requires text and accepts the optional layout and tables capabilities.")


class DoclingProvider:
    id = "docling"
    version = DOCLING_VERSION
    contract_version = CONTRACT_VERSION
    input_types = (PDF_MIME_TYPE,)
    capabilities = _CAPABILITIES

    def validate(self, options):
        _check_capabilities(options.capabilities)
        _require_extra_python("docling")
        try:
            installed = version("docling-slim")
        except PackageNotFoundError:
            installed = None
        if installed != DOCLING_VERSION:
            raise DependencyMissingError("Install pagewise-extract[docling] with its CPU runtime.")
        self.artifacts_path = _prepared_artifacts(options.provider_config, "tables" in options.capabilities)
        try:
            import cv2  # noqa: F401
            import torch  # noqa: F401
            import torchvision  # noqa: F401
            from docling.document_converter import DocumentConverter  # noqa: F401
        except (ImportError, OSError, RuntimeError):
            raise DependencyMissingError("The Docling CPU runtime could not load. Check its CPU wheels.") from None
        return ProviderCapability(self.id, True)

    def extract(self, request):
        from docling.datamodel.base_models import DocumentStream

        from ._docling_result import map_docling

        if not has_pdf_header(request.content):
            raise InvalidInputError("Input is missing a PDF header.")
        options = request.options
        tables = "tables" in request.capabilities
        deadline = time.monotonic() + options.native_timeout
        if not _LOCK.acquire(timeout=min(options.native_timeout, threading.TIMEOUT_MAX)):
            raise ProviderError("The Docling conversion time budget was reached.")
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ProviderError("The Docling conversion time budget was reached.")
            # Reuse the warmed converter when the requested budget was available in full.
            timeout = options.native_timeout if remaining + 0.05 >= options.native_timeout else remaining
            converter = _converter(self.artifacts_path, tables, timeout)
            with io.BytesIO(request.content) as content:
                converted = converter.convert(
                    DocumentStream(name="document.pdf", stream=content), raises_on_error=False,
                    max_num_pages=options.max_pdf_pages, max_file_size=options.max_input_bytes,
                )
        except (ImportError, OSError):
            raise DependencyMissingError("Docling could not initialize its local CPU runtime or models.") from None
        finally:
            _LOCK.release()
        return map_docling(
            converted, source_sha256=request.source_sha256, provider_version=self.version,
            requested=request.capabilities, max_pdf_pages=options.max_pdf_pages, analyzed_tables=tables,
            analyzed_layout=True, live=True,
        )


@lru_cache(maxsize=1)
def _converter(artifacts_path, tables, timeout):
    from docling.datamodel.accelerator_options import AcceleratorOptions
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions, TableFormerMode
    from docling.document_converter import DocumentConverter, PdfFormatOption

    pipeline = PdfPipelineOptions(
        artifacts_path=artifacts_path, accelerator_options=AcceleratorOptions(device="cpu", num_threads=2),
        do_ocr=False, do_table_structure=tables, document_timeout=timeout,
        generate_page_images=False, generate_picture_images=False, generate_table_images=False,
        use_embedded_picture_images=False, do_picture_classification=False, do_picture_description=False,
        do_chart_extraction=False, do_code_enrichment=False, do_formula_enrichment=False,
        extract_form_fields=False, enable_remote_services=False, allow_external_plugins=False,
        ocr_batch_size=1, layout_batch_size=1, table_batch_size=1, queue_max_size=2,
        max_pages_in_flight=2,
    )
    pipeline.table_structure_options.mode = TableFormerMode.ACCURATE
    return DocumentConverter(allowed_formats=[InputFormat.PDF],
                             format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=pipeline)})


def normalize_docling(
    result, *, source_sha256: str, provider_version: str, requested_capabilities=_CAPABILITIES,
    pagewise: bool = False, max_pdf_pages: int = 1000,
):
    """Normalize a supplied Docling result without opening a PDF or loading a converter."""
    _require_extra_python("docling")
    from ..config import ExtractOptions
    from ..document import normalize_result
    from ._docling_result import map_docling

    options = ExtractOptions(provider="docling", capabilities=requested_capabilities,
                             pagewise=pagewise, max_pdf_pages=max_pdf_pages)
    options.validate()
    _check_capabilities(requested_capabilities)
    mapped = map_docling(
        result, source_sha256=source_sha256, provider_version=provider_version,
        requested=requested_capabilities, max_pdf_pages=max_pdf_pages,
    )
    return normalize_result(
        mapped, source_sha256=source_sha256, source_type=PDF_MIME_TYPE, provider_id="docling",
        provider_version=provider_version, requested_capabilities=requested_capabilities,
        pagewise=pagewise, max_pdf_pages=max_pdf_pages,
    )
