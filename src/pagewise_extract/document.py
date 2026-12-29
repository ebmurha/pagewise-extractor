"""In-memory extraction and provider result normalization."""

from __future__ import annotations

import hashlib
import logging
import mimetypes
import os
import re
import stat
from bisect import bisect_left
from dataclasses import replace
from pathlib import Path
from typing import BinaryIO, Mapping

from .config import IDENTIFIER, MIME_TYPE, ExtractOptions
from .exceptions import (
    ConfigurationError,
    DependencyMissingError,
    InvalidInputError,
    ProviderError,
    UnsupportedCapabilityError,
)
from .models import Diagnostic, DocumentResult, PageReference, ProviderAttempt, ProviderResult
from .providers.base import CONTRACT_VERSION, OCR_IMAGE_TYPES, PDF_MIME_TYPE, Provider, ProviderRequest, has_pdf_header
from .providers.registry import BUILTIN_PROVIDERS, resolve_provider

_CHUNK_SIZE = 1024 * 1024
_OUTCOMES = {"ok", "partial_failure", "quality_unresolved"}
_PAGE_OUTCOMES = {"ok", "blank", "quality_unresolved", "failed"}
_DIAGNOSTIC_MESSAGES = {
    "native_timeout": "The native extraction time budget was reached.",
    "page_read_failed": "PDFium could not read one or more pages.",
    "unresolved_pages": "One or more pages need a different extraction capability.",
    "ocr_unresolved": "Local OCR did not produce reliable text.",
    "ocr_timeout": "The local OCR time budget was reached.",
    "ocr_execution_failed": "RapidOCR could not process the image.",
    "ocr_invalid_result": "RapidOCR returned an invalid recognition result.",
    "ocr_render_limit": "The PDF page exceeds the OCR render pixel limit.",
    "ocr_render_failed": "PDFium could not render the page for OCR.",
}
_IMAGE_SIGNATURES = (
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
    (b"II*\0", "image/tiff"),
    (b"MM\0*", "image/tiff"),
)


def compute_sha256(source: Path | bytes, chunk_size: int = _CHUNK_SIZE) -> str:
    if isinstance(source, bytes):
        return hashlib.sha256(source).hexdigest()
    digest = hashlib.sha256()
    with source.open("rb") as stream:
        for chunk in iter(lambda: stream.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_binary(stream: BinaryIO, limit: int) -> bytes:
    chunks = bytearray()
    while len(chunks) <= limit:
        size = min(_CHUNK_SIZE, limit + 1 - len(chunks))
        chunk = stream.read(size)
        if not isinstance(chunk, bytes) or len(chunk) > size:
            raise InvalidInputError("Input must be a readable binary source.")
        if not chunk:
            break
        chunks.extend(chunk)
    return bytes(chunks)


def _read_source(source: str | os.PathLike[str] | bytes | BinaryIO, limit: int) -> bytes:
    try:
        if isinstance(source, bytes):
            content = source
        elif isinstance(source, (str, os.PathLike)):
            path = Path(source)
            info = path.stat()
            if not stat.S_ISREG(info.st_mode):
                raise InvalidInputError("Input must be a regular local file.")
            if info.st_size > limit:
                raise InvalidInputError("Input exceeds max_input_bytes.")
            with path.open("rb") as stream:
                content = _read_binary(stream, limit)
        else:
            if not source.readable() or not source.seekable():
                raise InvalidInputError("Input must be a readable, seekable binary stream.")
            position = source.tell()
            try:
                source.seek(0)
                content = _read_binary(source, limit)
            finally:
                source.seek(position)
    except (AttributeError, OSError, ValueError, TypeError, OverflowError):
        raise InvalidInputError("The input could not be read as a local file or seekable binary stream.") from None
    if len(content) > limit:
        raise InvalidInputError("Input exceeds max_input_bytes.")
    if not content:
        raise InvalidInputError("Input is empty.")
    return content


def _source_type(source, content: bytes, declared: str | None) -> str:
    detected = next((mime for signature, mime in _IMAGE_SIGNATURES if content.startswith(signature)), None)
    if content.startswith(b"RIFF") and content[8:12] == b"WEBP":
        detected = "image/webp"
    # Image metadata can contain a PDF header line. Prefer the leading signature.
    if detected is None and has_pdf_header(content):
        detected = PDF_MIME_TYPE
    if declared and detected and declared != detected:
        raise InvalidInputError("The declared source_type conflicts with the input signature.")
    if declared or detected:
        return declared or detected
    if isinstance(source, (str, os.PathLike)):
        guessed, _ = mimetypes.guess_type(os.fspath(source), strict=False)
        if guessed:
            return guessed
    return "application/octet-stream"


def extract(
    source: str | os.PathLike[str] | bytes | BinaryIO,
    *,
    options: ExtractOptions | None = None,
    providers: Mapping[str, Provider] | None = None,
    logger: logging.Logger | logging.LoggerAdapter | None = None,
) -> DocumentResult:
    """Extract with the selected provider and return an in-memory document."""
    options = ExtractOptions() if options is None else options
    if not isinstance(options, ExtractOptions):
        raise ConfigurationError("options must be an ExtractOptions instance.")
    if providers is not None and not isinstance(providers, Mapping):
        raise ConfigurationError("providers must be a mapping of provider IDs to adapters.")
    options.validate()
    content = _read_source(source, options.max_input_bytes)
    source_type = _source_type(source, content, options.source_type)
    if options.provider == "pdfium" and source_type != PDF_MIME_TYPE:
        if source_type in OCR_IMAGE_TYPES:
            if options.ocr == "never":
                raise UnsupportedCapabilityError("Enable OCR with ocr='auto' or ocr='always' for a JPEG or PNG.")
            options = replace(options, provider=options.ocr_provider)
        else:
            raise InvalidInputError("Select a provider that supports this source format.")
    if options.provider == "rapidocr":
        if source_type not in OCR_IMAGE_TYPES or options.ocr == "never":
            raise UnsupportedCapabilityError("Select PDFium for PDFs or enable OCR for a standalone JPEG or PNG.")
    elif options.provider != "pdfium" and options.ocr != "never":
        raise UnsupportedCapabilityError("Select PDFium or RapidOCR to use the local OCR policy.")
    if options.pagewise and source_type != PDF_MIME_TYPE:
        raise UnsupportedCapabilityError("Physical page grouping requires a PDF source.")
    provider = resolve_provider(options, providers)
    if source_type not in provider.input_types:
        raise InvalidInputError(f"The selected provider does not accept {source_type}.")
    requested = tuple(options.capabilities)
    if not set(requested).issubset(provider.capabilities):
        raise UnsupportedCapabilityError("Select a provider that supports the requested capabilities.")
    source_sha256 = compute_sha256(content)
    logger = logger if logger is not None else logging.getLogger(__name__)
    reported = set()

    def report_page(page: int, total: int, status: str, provider_id: str | None = None) -> None:
        name = provider_id if provider_id in BUILTIN_PROVIDERS else options.provider
        if (type(page) is int and type(total) is int and 1 <= page <= total
                and isinstance(status, str) and status in _PAGE_OUTCOMES):
            logger.info(
                "page %d/%d provider=%s outcome=%s", page, total, name, status,
                extra={"page_number": page, "total_pages": total, "provider_id": name, "outcome": status},
            )
            reported.add(page)

    request = ProviderRequest(content, source_sha256, source_type, requested, options, report_page)
    try:
        output = provider.extract(request)
    except (ConfigurationError, DependencyMissingError, InvalidInputError, ProviderError) as exc:
        from .providers.command import CommandProvider

        if options.provider in BUILTIN_PROVIDERS or isinstance(provider, CommandProvider):
            raise
        raise _public_error_type(exc)("The selected provider rejected or failed to process the input.") from None
    except Exception:
        raise ProviderError("The selected provider failed to process the input.") from None
    result = normalize_result(
        output, source_sha256=source_sha256, source_type=source_type, provider_id=options.provider,
        provider_version=provider.version, requested_capabilities=requested, pagewise=options.pagewise,
        max_pdf_pages=options.max_pdf_pages,
    )
    if options.ocr != "never":
        result.ocr = {
            "policy": options.ocr, "provider": options.ocr_provider, "model": options.ocr_model,
            "language": options.language, "used": output.ocr_used,
        }
    if result.page_refs:
        for ref in result.page_refs:
            if ref.page_number not in reported:
                # A whole-document provider may supply page references without a total.
                logger.info(
                    "page %d provider=%s outcome=%s", ref.page_number, options.provider, ref.status,
                    extra={"page_number": ref.page_number, "total_pages": None,
                           "provider_id": options.provider, "outcome": ref.status},
                )
    else:
        logger.info(
            "document provider=%s outcome=%s", options.provider, result.status,
            extra={"provider_id": options.provider, "outcome": result.status},
        )
    return result


def _public_error_type(exc):
    for error_type in (ConfigurationError, InvalidInputError, DependencyMissingError, UnsupportedCapabilityError):
        if isinstance(exc, error_type):
            return error_type
    return ProviderError


def _diagnostics(items: list[Diagnostic]) -> list[Diagnostic]:
    if not isinstance(items, list) or len(items) > 100:
        raise ProviderError("Provider diagnostics must be a bounded list.")
    diagnostics = []
    for item in items:
        if not isinstance(item, Diagnostic) or not isinstance(item.code, str) or not IDENTIFIER.fullmatch(item.code):
            raise ProviderError("The provider returned an invalid diagnostic code.")
        if not isinstance(item.message, str) or len(item.message) > 300 or not item.message.isprintable():
            raise ProviderError("The provider returned an invalid diagnostic message.")
        # Provider message text can contain source content. Retain the machine code.
        diagnostics.append(Diagnostic(item.code, _DIAGNOSTIC_MESSAGES.get(
            item.code, "The selected provider reported a diagnostic."
        )))
    return diagnostics


def _valid_reasons(reasons: list[str]) -> bool:
    return isinstance(reasons, list) and len(reasons) <= 32 and all(
        isinstance(reason, str) and IDENTIFIER.fullmatch(reason) for reason in reasons
    )


def _attempts(items: list[ProviderAttempt], refs: list[PageReference], status: str) -> list[ProviderAttempt]:
    if not isinstance(items, list) or not 0 < len(items) <= 2 * max(1, len(refs)):
        raise ProviderError("The provider returned an invalid attempt list.")
    normalized, outcomes = [], {}
    previous_page = 0
    for item in items:
        if not isinstance(item, ProviderAttempt) or not all(
            isinstance(value, str) and IDENTIFIER.fullmatch(value) for value in (item.provider, item.version)
        ) or not isinstance(item.status, str) or item.status not in _PAGE_OUTCOMES or not _valid_reasons(item.reasons):
            raise ProviderError("The provider returned invalid attempt metadata.")
        if refs:
            if type(item.page_number) is not int or not max(1, previous_page) <= item.page_number <= len(refs):
                raise ProviderError("The provider returned an invalid attempt page number.")
            previous_page = item.page_number
        elif item.page_number is not None:
            raise ProviderError("A non-PDF attempt cannot identify a physical page.")
        confidence = item.confidence
        if confidence is not None and (type(confidence) not in (int, float) or not 0 <= confidence <= 1):
            raise ProviderError("The provider returned invalid OCR confidence.")
        outcomes[item.page_number] = item.status
        normalized.append(ProviderAttempt(
            item.provider, item.status, version=item.version, page_number=item.page_number,
            reasons=list(item.reasons), confidence=confidence,
        ))
    expected = {ref.page_number: ref.status for ref in refs} if refs else {None: status}
    if outcomes != expected:
        raise ProviderError("The provider attempts do not match the final extraction outcomes.")
    return normalized


def _normalized_refs(
    refs: list[PageReference], text: str, source_type: str, max_pages: int
) -> tuple[str, list[PageReference]]:
    if not isinstance(refs, list) or len(refs) > max_pages:
        raise ProviderError("The provider returned too many or invalid page references.")
    if source_type != PDF_MIME_TYPE and refs:
        raise ProviderError("Physical PDF page references require a PDF source.")
    if source_type == PDF_MIME_TYPE and not refs:
        raise UnsupportedCapabilityError("Select a PDF provider that supplies physical page references.")
    removed = [match.start() for match in re.finditer(r"\r(?=\n)", text)]
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    previous_page = previous_end = 0
    output = []
    for ref in refs:
        if not isinstance(ref, PageReference) or any(
            type(value) is not int for value in (ref.page_number, ref.start, ref.end)
        ) or not (previous_page < ref.page_number <= max_pages and previous_end <= ref.start <= ref.end <= len(text)):
            raise ProviderError("The provider returned invalid page numbers or text offsets.")
        if ref.page_number != previous_page + 1:
            raise ProviderError("PDF page references must be consecutive from page 1. Use empty spans for unresolved pages.")
        start = ref.start - bisect_left(removed, ref.start)
        end = ref.end - bisect_left(removed, ref.end)
        gap = normalized[output[-1].end if output else 0:start]
        if gap != ("\n\n" if output else ""):
            raise ProviderError("Provider text must join physical page spans with two line feeds.")
        if not isinstance(ref.status, str) or ref.status not in _PAGE_OUTCOMES or not _valid_reasons(ref.reasons):
            raise ProviderError("The provider returned invalid page status or reasons.")
        if (ref.status == "ok" and not normalized[start:end].strip()) or (ref.status != "ok" and start != end):
            raise ProviderError("Provider text does not match the page status.")
        output.append(PageReference(ref.page_number, start, end, ref.status, list(ref.reasons)))
        previous_page, previous_end = ref.page_number, ref.end
    if output and previous_end != len(text):
        raise ProviderError("Provider text after the last physical page has no page reference.")
    return normalized, output


def normalize_result(
    result: ProviderResult,
    *,
    source_sha256: str,
    source_type: str,
    provider_id: str,
    provider_version: str,
    requested_capabilities: tuple[str, ...] = ("text",),
    pagewise: bool = False,
    max_pdf_pages: int = 1000,
) -> DocumentResult:
    """Validate and normalize a provider result without opening the source."""
    if not isinstance(source_sha256, str) or not re.fullmatch(r"[a-f0-9]{64}", source_sha256):
        raise ConfigurationError("source_sha256 must be a lowercase SHA-256 hex digest.")
    options = ExtractOptions(provider=provider_id, source_type=source_type, pagewise=pagewise,
                             capabilities=requested_capabilities, max_pdf_pages=max_pdf_pages)
    options.validate()
    if not isinstance(provider_version, str) or not IDENTIFIER.fullmatch(provider_version):
        raise ConfigurationError("Specify a valid provider version.")
    if not isinstance(result, ProviderResult) or result.contract_version != CONTRACT_VERSION:
        raise ProviderError("The result must use provider contract version 1.")
    if not isinstance(source_type, str):
        raise ConfigurationError("Specify the source MIME type.")
    if pagewise and source_type != PDF_MIME_TYPE:
        raise UnsupportedCapabilityError("Physical page grouping requires a PDF source.")
    if not isinstance(result.status, str) or result.status not in _OUTCOMES or not isinstance(result.text, str):
        raise ProviderError("The provider returned an invalid document status or text.")
    if re.search(r"[\ud800-\udfff]", result.text):
        raise ProviderError("Provider text must contain valid Unicode characters.")
    warnings, errors = _diagnostics(result.warnings), _diagnostics(result.errors)
    text, refs = _normalized_refs(result.page_refs, result.text, source_type, max_pdf_pages)
    usable = bool(text.strip())
    unresolved = any(ref.status in ("quality_unresolved", "failed") for ref in refs)
    if usable != (result.status != "quality_unresolved") or (result.status == "ok" and (unresolved or errors)):
        raise ProviderError("The provider's document status is inconsistent with its output.")
    if not usable and (errors or any(ref.status == "failed" for ref in refs)):
        raise ProviderError("The provider failed without usable output.")
    requested = list(requested_capabilities)
    # Text is directly evidenced by the output. Other capabilities require an explicit claim.
    capabilities = result.used_capabilities
    if capabilities is None:
        capabilities = ("text",) if usable and "text" in requested else ()
    if not isinstance(capabilities, (tuple, list)) or any(
        not isinstance(cap, str) or cap not in requested for cap in capabilities
    ):
        raise ProviderError("The provider returned invalid capability evidence.")
    used = [cap for cap in requested if cap in capabilities]
    if result.status == "ok" and used != requested:
        raise UnsupportedCapabilityError("The provider did not supply all requested capabilities.")
    attempts = [
        ProviderAttempt(provider_id, ref.status, version=provider_version, page_number=ref.page_number,
                        reasons=list(ref.reasons))
        for ref in refs
    ] if refs else [ProviderAttempt(provider_id, result.status, version=provider_version)]
    if result.attempts is not None:
        attempts = _attempts(result.attempts, refs, result.status)
    pages = [
        {"page_number": ref.page_number, "status": ref.status, "reasons": list(ref.reasons),
         "text": text[ref.start:ref.end]}
        for ref in refs
    ] if pagewise else None
    return DocumentResult(
        source_sha256, source_type, result.status, text, refs, attempts, warnings, errors, requested, used, pages
    )
